"""Kafka worker: TransferCreated -> EventStoreDB history -> GATv2 -> output + training."""

import logging
from dataclasses import replace

from prometheus_client import Counter, Gauge, Histogram

from .contracts import ContractError, build_risk_event
from .events import InputError, select_trigger_event
from .history import EventStoreHistory
from .paysim_model import PaySimBundlePredictor, bundle_family
from .predictor import LocalBundlePredictor
from .publisher import KafkaOutputPublisher
from .timeutil import microseconds
from .training import TrainingDataSink

log = logging.getLogger(__name__)

MESSAGES_TOTAL = Counter("ml_messages_total", "Kafka messages received", ["result"])
PREDICTIONS_TOTAL = Counter("ml_predictions_total", "Predictions published")
PROCESSING_SECONDS = Histogram("ml_processing_seconds", "Message processing time")
LAST_SUCCESS = Gauge("ml_last_success_timestamp_seconds", "Unix time of last successful message")


def handle_message(raw, predictor, output_publisher, training_sink):
    event = select_trigger_event(raw)
    if event is None:
        return None
    result = predictor.predict(event.event_id)
    prediction = result.prediction
    if prediction.transaction_id != event.transaction_id:
        raise ContractError("model response transaction_id differs from the Kafka trigger")
    raw_transaction_id = result.request.get("transactionId") or result.request.get("transaction_id")
    if raw_transaction_id and raw_transaction_id != event.transaction_id:
        raise ContractError("raw request transactionId differs from the Kafka trigger")
    # Training metadata uses canonical business time, not relay persistence time.
    occurred_at = result.request.get("occurredAt")
    event = replace(event, occurred_at=occurred_at, occurred_at_us=microseconds(occurred_at))
    risk_event = build_risk_event(
        event, prediction, factors=result.factors, scenarios=result.scenarios
    )
    output_publisher.publish(risk_event)
    training_sink.record(event, result.request, prediction)
    log.info(
        "scored transaction=%s risk_score=%.4f scenarios=%s",
        event.transaction_id,
        prediction.risk_score,
        ",".join(item["code"] for item in result.scenarios) or "-",
    )
    return risk_event


def run(config, *, consumer=None, predictor=None, output=None, training=None):
    producer = None
    if predictor is None:
        history = EventStoreHistory.from_uri(config.eventstore_uri, config.eventstore_stream)
        if bundle_family(config.model_bundle_path) == "paysim-tabular":
            predictor = PaySimBundlePredictor(config.model_bundle_path, history)
        else:
            predictor = LocalBundlePredictor(
                config.model_bundle_path,
                history,
                gatv2_src_path=config.gatv2_src_path,
                device=config.model_device,
            )
    if (output is None or training is None) and consumer is None:
        from kafka import KafkaProducer

        producer = KafkaProducer(
            bootstrap_servers=list(config.kafka_brokers),
            acks="all",
            retries=3,
        )
    if consumer is None:
        from kafka import KafkaConsumer

        consumer = KafkaConsumer(
            config.input_topic,
            bootstrap_servers=list(config.kafka_brokers),
            group_id=config.consumer_group,
            enable_auto_commit=False,
            auto_offset_reset=config.auto_offset_reset,
            max_poll_records=1,
            max_poll_interval_ms=900_000,
        )
    if output is None:
        output = KafkaOutputPublisher(
            producer, config.output_topic,
            signing_key=config.risk_decision_signing_key,
            timeout=config.delivery_timeout_seconds,
        )
    if training is None:
        training = TrainingDataSink(
            config.training_data_path,
            topic=config.training_topic,
            fsync=config.training_data_fsync,
            producer=producer,
            timeout=config.delivery_timeout_seconds,
            max_bytes=config.training_data_max_bytes,
            backup_count=config.training_data_backup_count,
        )
    log.info(
        "ML publisher started brokers=%s input=%s output=%s training=%s bundle=%s",
        config.kafka_brokers,
        config.input_topic,
        config.output_topic,
        config.training_topic,
        config.model_bundle_path,
    )
    try:
        for message in consumer:
            try:
                result = handle_message(message.value, predictor, output, training)
            except InputError as exc:
                offset = getattr(message, "offset", None)
                partition = getattr(message, "partition", None)
                log.exception(
                    "discarding malformed trigger offset=%s partition=%s error=%s",
                    offset,
                    partition,
                    exc,
                )
                result = None
            except Exception:
                # Stop before polling another record: committing a later offset could
                # also acknowledge this failed record from the same partition.
                log.exception("processing failed; leaving offset uncommitted for retry")
                raise
            consumer.commit()
            if result is not None:
                log.info(
                    "assessment published transaction_id=%s score=%.6f label=%s",
                    result["transaction_id"],
                    result["risk_score"],
                    result["predicted_label"],
                )
    finally:
        if getattr(consumer, "close", None) is not None:
            consumer.close()
        if producer is not None and getattr(producer, "close", None) is not None:
            producer.close()
        if getattr(predictor, "close", None) is not None:
            predictor.close()
        log.info("ML publisher stopped")

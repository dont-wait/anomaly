import app.worker as worker
from app.paysim_model import PaySimBundlePredictor


def test_worker_uses_the_paysim_predictor_for_a_paysim_bundle(monkeypatch, tmp_path):
    chosen = {}
    monkeypatch.setattr(worker, "bundle_family", lambda path: "paysim-tabular")
    monkeypatch.setattr(
        worker.EventStoreHistory, "from_uri", classmethod(lambda cls, uri, stream: object())
    )

    class Stop(Exception):
        pass

    def fake_predictor(path, history):
        chosen["path"] = path
        raise Stop

    monkeypatch.setattr(worker, "PaySimBundlePredictor", fake_predictor)

    class Cfg:
        eventstore_uri = "esdb://x"
        eventstore_stream = "banking"
        model_bundle_path = str(tmp_path)

    try:
        worker.run(Cfg())
    except Stop:
        pass
    assert chosen["path"] == str(tmp_path)
    assert PaySimBundlePredictor is not None

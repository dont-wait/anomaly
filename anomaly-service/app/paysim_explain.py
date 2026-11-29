"""Trace-only factors and scenarios for the PaySim tabular model.

Same wire format as the GATv2 path (top_factors, scenarios), built from this model's own inputs:
amount, hour of day and the history of the destination account. Rules are starting points taken
from the PaySim training scale, not tuned on labelled fraud, and are never signed or used for
decisions. Counts are of prior requests; the current transfer is not included.
"""

import logging
import math

from .reasons import describe_factor, fmt_amount
from .signals import Signals

log = logging.getLogger(__name__)

TOP_FACTOR_COUNT = 3
BIG_AMOUNT_Z = 2.0
BIG_MULTIPLE = 5.0
HUGE_MULTIPLE = 10.0
BURST_1H = 3
BURST_24H = 8
NIGHT_HOURS = range(2, 6)  # local hours 02:00-05:59, where PaySim concentrates its fraud
CODES = ("RECEIVER_BURST", "AMOUNT_SPIKE_VS_RECEIVER", "LARGE_TO_NEW_RECEIVER", "LARGE_AT_NIGHT")
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}


def make_signals(bundle, x):
    names = bundle.names
    numeric = [i for i, name in enumerate(names) if name in bundle.scaler]
    mean = [bundle.scaler[names[i]]["mean"] for i in numeric]
    scale = [bundle.scaler[names[i]]["std"] for i in numeric]
    return Signals(names, x, numeric, mean, scale)


def top_factors(signals):
    ranked = sorted(
        (
            (signals.z(name), name)
            for name in signals.names
            if signals.is_numeric(name) and not math.isnan(signals.z(name))
        ),
        key=lambda item: -abs(item[0]),
    )
    factors = [{"feature": name, "z_score": round(z, 3)} for z, name in ranked[:TOP_FACTOR_COUNT]]
    return tuple({**f, "reason": describe_factor(f, signals)} for f in factors)


def _scenario(code, severity, title, reason, evidence):
    return {
        "code": code,
        "severity": severity,
        "title": title,
        "reason": reason,
        "evidence": list(evidence),
    }


def _hour(signals):
    sin, cos = signals.raw("hour_sin"), signals.raw("hour_cos")
    if math.isnan(sin) or math.isnan(cos):
        return None
    return round(math.atan2(sin, cos) * 24 / (2 * math.pi)) % 24


def _big_amount(signals):
    z = signals.z("log_amount")
    return not math.isnan(z) and z >= BIG_AMOUNT_Z


def detect(signals):
    found = []
    n1, n24 = signals.qty("log_dst_count_1h"), signals.qty("log_dst_count_24h")
    if not math.isnan(n1) and round(n1) >= BURST_1H:
        found.append(
            _scenario(
                "RECEIVER_BURST",
                "high",
                "Tài khoản nhận được chuyển tiền dồn dập",
                f"Trước giao dịch này, tài khoản nhận đã nhận {round(n1)} yêu cầu trong 1 giờ"
                f" và {round(n24)} trong 24 giờ.",
                ["log_dst_count_1h", "log_dst_count_24h"],
            )
        )
    elif not math.isnan(n24) and round(n24) >= BURST_24H:
        found.append(
            _scenario(
                "RECEIVER_BURST",
                "medium",
                "Tài khoản nhận được chuyển tiền nhiều lần",
                f"Trước giao dịch này, tài khoản nhận đã nhận {round(n24)} yêu cầu trong 24 giờ.",
                ["log_dst_count_24h"],
            )
        )
    multiple = signals.qty("log_amount_to_dst_mean")
    if not math.isnan(multiple) and multiple >= BIG_MULTIPLE:
        found.append(
            _scenario(
                "AMOUNT_SPIKE_VS_RECEIVER",
                "high" if multiple >= HUGE_MULTIPLE else "medium",
                "Số tiền vượt xa mức thường chuyển tới người nhận",
                f"Số tiền gấp {multiple:.1f} lần mức trung bình các khoản đã chuyển tới "
                "tài khoản nhận.",
                ["log_amount_to_dst_mean", "log_amount"],
            )
        )
    if _big_amount(signals) and not signals.flag("has_dst_history"):
        amount = fmt_amount(signals.qty("log_amount"))
        found.append(
            _scenario(
                "LARGE_TO_NEW_RECEIVER",
                "medium",
                "Số tiền lớn tới tài khoản nhận chưa có lịch sử",
                f"Số tiền {amount} cao hơn mức thông thường và tài khoản nhận chưa nhận "
                "giao dịch nào ở các giờ trước.",
                ["log_amount", "has_dst_history"],
            )
        )
    hour = _hour(signals)
    if hour in NIGHT_HOURS and _big_amount(signals):
        found.append(
            _scenario(
                "LARGE_AT_NIGHT",
                "low",
                "Số tiền lớn vào ban đêm",
                f"Giao dịch lúc {hour:02d} giờ với số tiền {fmt_amount(signals.qty('log_amount'))},"
                " cao hơn mức thông thường.",
                ["log_amount", "hour_sin", "hour_cos"],
            )
        )
    found.sort(key=lambda item: SEVERITY_ORDER[item["severity"]])
    return found


def explain(bundle, x):
    """(factors, scenarios); never raises because scoring must not depend on it."""
    try:
        signals = make_signals(bundle, x)
        return top_factors(signals), tuple(detect(signals))
    except Exception:
        log.warning("explanation skipped", exc_info=True)
        return (), ()

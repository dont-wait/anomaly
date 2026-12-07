#!/usr/bin/env python3
"""Generate the small fixture used to demo the PaySim anomaly model.

Stdlib only. Like generate.py it only writes a local JSON file; import it with
`make -C server seed-paysim-demo`.

Accounts:
  demo.sender        customer who logs in and makes the demo transfers
  demo.regular       receiver with 8 completed incoming transfers (known receiver)
  demo.newreceiver   receiver without any history (new receiver)

Demo: a normal-sized transfer to demo.regular scores low (ALLOW); a large
transfer to demo.newreceiver is blocked.
"""

from __future__ import annotations

import argparse
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

NAMESPACE = uuid.UUID("5b1c7a0e-3d5f-4a0e-9a53-6c1f0c3d9a11")
PASSWORD = "DemoLocal@123"
DATASET_ID = "paysim-demo-v1"
STARTING_BALANCE = 500_000_000
# (hours before the reference time, amount in VND); the destination is demo.regular.
HISTORY = [
    (96, 2_000_000), (80, 3_500_000), (68, 1_500_000), (52, 5_000_000),
    (44, 2_500_000), (30, 4_000_000), (20, 3_000_000), (9, 6_000_000),
]


def stable_uuid(*parts: str) -> str:
    return str(uuid.uuid5(NAMESPACE, ":".join(parts)))


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def build_dataset(reference_time: datetime) -> dict:
    sender_id, regular_id, new_id = "demo-sender", "demo-regular", "demo-newreceiver"
    history = []
    for index, (hours_ago, amount) in enumerate(HISTORY):
        occurred_at = reference_time - timedelta(hours=hours_ago)
        transfer_id = stable_uuid("history", str(index))
        history.append({
            "id": transfer_id,
            "idempotency_key": stable_uuid("idempotency", transfer_id),
            "source_account": sender_id,
            "destination_account": regular_id,
            "amount": amount,
            "currency": "VND",
            "bank_code": "ANOMALY",
            "note": f"demo history {index + 1:02d}",
            "device_id": stable_uuid("device", "demo-sender"),
            "platform": "mobile",
            "status": "success",
            "occurred_at": iso(occurred_at),
            "completed_at": iso(occurred_at + timedelta(seconds=10)),
        })
    total = sum(item["amount"] for item in history)

    def account(account_id, kind, username, full_name, cccd, password, **extra):
        return {
            "id": account_id, "alias": account_id, "kind": kind, "case": None,
            "username": username, "full_name": full_name, "cccd": cccd,
            "email": f"{account_id}@example.test", "password": password,
            "status": "active", "kyc_verified": True, "known_device_id": None,
            "starting_balance": 0, "history": [], **extra,
        }

    sender = account(
        sender_id, "source", "demo.sender", "Demo Sender", "079300000001", PASSWORD,
        known_device_id=stable_uuid("device", "demo-sender"),
        starting_balance=STARTING_BALANCE,
        expected_balance_after_history=STARTING_BALANCE - total,
        history=history,
    )
    regular = account(
        regular_id, "receiver", "demo.regular", "Demo Regular Receiver", "079300000002", PASSWORD,
        expected_balance_after_history=total,
    )
    new_receiver = account(
        new_id, "receiver", "demo.newreceiver", "Demo New Receiver", "079300000003", PASSWORD,
        expected_balance_after_history=0,
    )
    return {
        "schema_version": 1,
        "dataset_id": DATASET_ID,
        "reference_time": iso(reference_time),
        "notes": ["History ends one hour before generation; run the demo soon after importing."],
        "accounts": [sender, regular, new_receiver],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("tools/test-data/output/paysim-demo.json"))
    parser.add_argument("--reference-time", help="end of the history window (RFC3339); default: one hour ago")
    args = parser.parse_args()
    if args.reference_time:
        reference_time = datetime.fromisoformat(args.reference_time.replace("Z", "+00:00"))
    else:
        reference_time = datetime.now(timezone.utc) - timedelta(hours=1)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(build_dataset(reference_time), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

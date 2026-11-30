"""PaySim CSV loading, row validation and the 70/15/15 split by step."""

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

TYPES = ["TRANSFER", "CASH_IN", "CASH_OUT", "PAYMENT", "DEBIT"]
COLUMNS = ["step", "type", "amount", "nameOrig", "nameDest", "isFraud"]
SPLITS = ("train", "validation", "test")


@dataclass
class Dataset:
    step: np.ndarray  # int32
    type_id: np.ndarray  # int8, index into TYPES
    amount: np.ndarray  # float64
    src: np.ndarray  # int64 account code
    dst: np.ndarray  # int64 account code
    is_merchant: np.ndarray  # bool, destination name starts with M
    label: np.ndarray  # int8
    split: np.ndarray  # int8 index into SPLITS
    bounds: dict
    rejected: dict
    sha256: str

    def __len__(self):
        return len(self.step)


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def boundaries(step_max, train=0.70, validation=0.15):
    """Whole steps: train 1..a, validation a+1..c, test c+1..max."""
    a = int(math.floor(step_max * train))
    c = int(math.floor(step_max * (train + validation)))
    return {"train": (1, a), "validation": (a + 1, c), "test": (c + 1, step_max)}


def load(csv_path, expected_sha256=None, train=0.70, validation=0.15):
    csv_path = Path(csv_path)
    digest = sha256(csv_path)
    if expected_sha256 and digest != expected_sha256:
        raise ValueError(f"{csv_path} sha256 {digest} != expected {expected_sha256}")
    raw = pd.read_csv(
        csv_path,
        usecols=COLUMNS,
        dtype={
            "step": "int32",
            "type": "string",
            "amount": "float64",
            "nameOrig": "string",
            "nameDest": "string",
            "isFraud": "int8",
        },
    )
    valid = (
        (raw.step >= 1)
        & (raw.amount >= 0)
        & raw.type.isin(TYPES)
        & raw.isFraud.isin([0, 1])
        & raw.nameOrig.notna()
        & raw.nameDest.notna()
    )
    rejected = {"rows_in": int(len(raw)), "rejected": int((~valid).sum())}
    raw = raw[valid].reset_index(drop=True)
    codes, _ = pd.factorize(pd.concat([raw.nameOrig, raw.nameDest], ignore_index=True))
    n = len(raw)
    step = raw.step.to_numpy(np.int32)
    bounds = boundaries(int(step.max()), train, validation)
    split = np.full(n, 2, dtype=np.int8)
    split[step <= bounds["validation"][1]] = 1
    split[step <= bounds["train"][1]] = 0
    return Dataset(
        step=step,
        type_id=raw.type.map({t: i for i, t in enumerate(TYPES)}).to_numpy(np.int8),
        amount=raw.amount.to_numpy(np.float64, copy=True),
        src=codes[:n].astype(np.int64),
        dst=codes[n:].astype(np.int64),
        is_merchant=raw.nameDest.str.startswith("M").to_numpy(bool),
        label=raw.isFraud.to_numpy(np.int8),
        split=split,
        bounds=bounds,
        rejected=rejected,
        sha256=digest,
    )

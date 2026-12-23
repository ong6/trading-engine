"""Is the frozen size-aware spread still right? Compare it with later public Rule 605 files.

Run by hand once two later months are public (about a month after each month ends):

    accept_spreads({"202610": (rule605_half_spreads(october_files), october_mdv60),
                    "202611": (rule605_half_spreads(november_files), november_mdv60)})

Store the outcome with ``record_acceptance`` and commit the file. Until a result for the current
profile is recorded, every registration and report using it says so. The outcome never changes a
closed verdict.
"""
from __future__ import annotations

import io
import json
import math
import zipfile
from pathlib import Path
from typing import Iterable, Mapping

import numpy as np

from engine.lib.resources import write_text_atomic
from sim.costs.ibkr_size_v1 import (
    CALIBRATION_MONTH,
    IBKR_SIZE_V1,
    MIDPOINT_BPS,
    TIERS,
    tier_index,
)

TOLERANCE = 0.25
MIN_NAMES = 30
MONTHS = 2
RECORD = Path(__file__).with_name("cost_acceptance.json")
NOT_ACCEPTED = "cost profile not yet accepted"
# Market orders and marketable limit orders without special handling.
_ORDER_TYPES = frozenset({"MXXNN", "LYNNN"})


def _lines(path: Path) -> Iterable[str]:
    if path.suffix != ".zip":
        with path.open(encoding="latin1") as handle:
            yield from handle
        return
    with zipfile.ZipFile(path) as archive:
        with archive.open(archive.infolist()[0]) as raw:
            yield from io.TextIOWrapper(raw, "latin1")


def rule605_half_spreads(paths: Iterable[str | Path]) -> dict[str, tuple[float, float]]:
    """Per symbol: executed-notional-weighted effective and quoted half-spread in bp."""
    totals: dict[str, list[float]] = {}
    for path in paths:
        lines = iter(_lines(Path(path)))
        column = {name: index for index, name in enumerate(next(lines).strip().split("|"))}
        for line in lines:
            row = line.rstrip("\n").split("|")
            if len(row) < len(column) or row[column["OrderType"]] not in _ORDER_TYPES:
                continue
            number = {name: float(row[column[name]] or 0) for name in (
                "CvrdOrderExctdQty", "CvrdOrderExctdAwayQty", "ExctdOrderMidPtAvg",
                "ExctdOrderAvgQuotSprd")}
            effective = row[column["AvgEffctvSprdPct"]]
            shares = number["CvrdOrderExctdQty"] + number["CvrdOrderExctdAwayQty"]
            value = shares * number["ExctdOrderMidPtAvg"]
            # Outside this range the published average is a data error, not a spread.
            if value <= 0 or not effective or not -0.02 <= float(effective) <= 0.2:
                continue
            total = totals.setdefault(row[column["Symbol"]].replace("/", "."), [0.0, 0.0, 0.0])
            total[0] += value
            total[1] += value * float(effective)
            total[2] += shares * number["ExctdOrderAvgQuotSprd"]
    return {ticker: (effective / value * 5_000, quoted / value * 5_000)
            for ticker, (value, effective, quoted) in sorted(totals.items())}


def accept_spreads(months: Mapping[str, tuple[Mapping[str, tuple[float, float]],
                                              Mapping[str, float]]]) -> dict:
    """The model must be within 25% of each of two later months in every tier above USD 1M.

    ``months`` maps YYYYMM to per-symbol half-spreads and that month's median dollar volume for
    common stocks at USD 5 or more; a symbol missing from either is ignored. The statistic is the
    one that was frozen: the midpoint of the tier's median effective and median quoted spread.
    """
    if len(months) != MONTHS or any(month <= CALIBRATION_MONTH for month in months):
        raise ValueError(f"acceptance needs exactly {MONTHS} months after {CALIBRATION_MONTH}")
    rows = []
    for month, (spreads, mdv60) in sorted(months.items()):
        by_tier: list[list[tuple[float, float]]] = [[] for _ in TIERS]
        for ticker in sorted(set(spreads) & set(mdv60)):
            by_tier[tier_index(mdv60[ticker])].append(spreads[ticker])
        for index, observed in enumerate(by_tier[1:], 1):
            enough = len(observed) >= MIN_NAMES
            effective, quoted = (np.median(np.asarray(observed), axis=0).tolist() if enough
                                 else (math.nan, math.nan))
            ratio = MIDPOINT_BPS[index] / ((effective + quoted) / 2)
            rows.append({"month": month, "tier": TIERS[index], "names": len(observed),
                         "effective_bps": effective if enough else None,
                         "quoted_bps": quoted if enough else None,
                         "model_bps": MIDPOINT_BPS[index],
                         "model_over_observed": ratio if enough else None,
                         "passes": bool(enough and abs(ratio - 1) <= TOLERANCE)})
    return {"accepted": all(row["passes"] for row in rows), "tolerance": TOLERANCE, "rows": rows}


def record_acceptance(result: Mapping, path: Path | None = None) -> Path:
    """Store an ``accept_spreads`` result, bound to the profile it judged."""
    target = path or RECORD
    write_text_atomic(target, json.dumps(
        {**result, "profile_sha256": IBKR_SIZE_V1.sha256}, indent=2, sort_keys=True,
        allow_nan=False) + "\n")
    return target


def acceptance_status(path: Path | None = None) -> str:
    """What a registration or report prints about the size-aware profile's acceptance check."""
    target = path or RECORD
    record = json.loads(target.read_text()) if target.exists() else {}
    if record.get("profile_sha256") != IBKR_SIZE_V1.sha256:
        return NOT_ACCEPTED
    months = ", ".join(sorted({row["month"] for row in record["rows"]}))
    return (f"cost profile accepted on {months}" if record["accepted"]
            else f"{NOT_ACCEPTED}: it failed the check on {months}")

"""The research gate for new studies: a family history screen, then a sequential clean-data test.

Its false-pass rate and power are known before a study runs (``simulate_gate``); the numbers and
the reasons are in ``docs/plans/p28-research-gate-v2.md``. The rule functions here are the ones
the simulation runs, so what was measured is what decides. Nothing here re-judges a study
registered under the older deflated-Sharpe rule.
"""
from __future__ import annotations

import calendar
import json
import math
from dataclasses import asdict, dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Mapping

import numpy as np

from engine.lib.resources import write_text_atomic
from farm.stats import inference

from .cost_acceptance import acceptance_status
from .costs import CostSelection
from .stats import _t_stat, fold_statistics

HISTORY_T = 1.75
MAX_VARIANTS = 5
MAX_FAMILIES_PER_YEAR = 4
CLEAN_YEARS = (2.0, 2.5, 3.0, 3.5, 4.0)
CLEAN_Z = (3.30, 2.95, 2.70, 2.50, 2.33)
MIN_POWER = 0.50
MIN_SESSIONS_PER_YEAR = 240
CANNOT_PASS = "CAN KILL, CANNOT PASS"

# The simulated world, fixed by the evidence before this module existed: yearly folds, variants
# correlated 0.6, and siblings carrying 0.6 of the best variant's information ratio (IR).
VARIANT_CORRELATION = 0.6
SIBLING_SHARE = 0.6
POWER_SEED = 28
POWER_FAMILIES = 200_000
_BATCH = 50_000


def screen_passes(best_t, last_three_folds):
    """History screen on the best variant: t and the sum of its last three folds."""
    return (np.asarray(best_t) >= HISTORY_T) & (np.asarray(last_three_folds) > 0)


def clean_decisions(z) -> np.ndarray:
    """Look at which each row of ``z`` (looks on the last axis) ends: +k pass, -k stop, 0 neither."""
    values = np.atleast_2d(np.asarray(z, dtype=float))
    looks = values.shape[-1]
    if not 1 <= looks <= len(CLEAN_Z) or not np.all(np.isfinite(values)):
        raise ValueError("the clean test takes one to five finite looks, in order")
    passed, stopped = values >= np.asarray(CLEAN_Z[:looks]), values < 0
    ended = passed | stopped
    first = ended.argmax(axis=-1)
    rows = np.arange(len(values))
    sign = np.where(passed[rows, first], 1, -1)
    return np.where(ended.any(axis=-1), sign * (first + 1), 0)


def simulate_gate(true_ir: float, *, families: int, seed: int, variants: int = MAX_VARIANTS,
                  history_years: int = 15, artefact_share: float = 0.0,
                  artefact_ir: float = 1.0) -> dict:
    """Share of simulated families passing each stage, with Monte Carlo standard errors.

    ``artefact_share`` of the families carry a false ``artefact_ir`` in history only, as survivor
    or fill bias would. Clean data is unbiased.
    """
    if not 1 <= variants <= MAX_VARIANTS or history_years < 6 or families < 1:
        raise ValueError("need one to five variants, six history years and a family")
    if not math.isfinite(true_ir) or not 0 <= artefact_share <= 1:
        raise ValueError("invalid information ratio or artefact share")
    rng = np.random.default_rng(seed)
    ir = np.full(variants, SIBLING_SHARE * true_ir)
    ir[0] = true_ir
    looks = np.asarray(CLEAN_YEARS)
    steps = np.diff(np.r_[0.0, looks])
    passes = np.zeros(3)
    for start in range(0, families, _BATCH):
        count = min(_BATCH, families - start)
        rows = np.arange(count)
        artefact = artefact_ir * (rng.random((count, 1, 1)) < artefact_share)
        years = (ir + artefact
                 + math.sqrt(VARIANT_CORRELATION) * rng.standard_normal((count, history_years, 1))
                 + math.sqrt(1 - VARIANT_CORRELATION)
                 * rng.standard_normal((count, history_years, variants)))
        t = years.sum(axis=1) / math.sqrt(history_years)
        best = t.argmax(axis=1)
        screened = screen_passes(t[rows, best], years[rows, -3:, best].sum(axis=1))
        path = ir[best][:, None] * steps + np.sqrt(steps) * rng.standard_normal((count, len(looks)))
        clean = clean_decisions(path.cumsum(axis=1) / np.sqrt(looks)) > 0
        passes += [screened.sum(), clean.sum(), (screened & clean).sum()]
    rates = passes / families
    errors = np.sqrt(rates * (1 - rates) / families)
    return {"true_ir": true_ir, "families": families, "seed": seed,
            **{name: float(rate) for name, rate in zip(("history", "clean", "gate"), rates, strict=True)},
            **{f"{name}_se": float(error)
               for name, error in zip(("history", "clean", "gate"), errors, strict=True)}}


@lru_cache(maxsize=64)
def gate_power(plausible_ir: float, variants: int = MAX_VARIANTS, history_years: int = 15) -> float:
    """Chance that a real edge of this IR passes the whole gate, without help from any artefact."""
    return simulate_gate(plausible_ir, families=POWER_FAMILIES, seed=POWER_SEED,
                         variants=variants, history_years=history_years)["gate"]


def history_screen(dates: list[date], excess_by_variant: Mapping[str, Iterable[float]],
                   folds: Iterable[object], *, census_n: int) -> dict:
    """Pick the best variant by calendar-day net excess t; DSR is reported and does not gate."""
    folds = tuple(folds)
    if not 1 <= len(excess_by_variant) <= MAX_VARIANTS:
        raise ValueError(f"a family has one to {MAX_VARIANTS} variants")
    if len(folds) < 6:
        raise ValueError("at least six development folds are required")
    rows = {}
    for name in sorted(excess_by_variant):
        values = np.asarray(tuple(excess_by_variant[name]), dtype=float)
        if len(values) != len(dates) or not np.all(np.isfinite(values)):
            raise ValueError("daily excess must be finite and calendar-aligned")
        recent = fold_statistics(dates, values, folds)["recency"]
        if any(row["n"] == 0 for row in recent):
            raise ValueError("the last three folds need sessions")
        rows[name] = {"one_sided_t": _t_stat(values)[2],
                      "last_three_folds": float(sum(row["mean"] * row["n"] for row in recent)),
                      "deflated_sharpe": inference.deflated_sharpe(values, census_n)[0]}
    if any(not math.isfinite(row["one_sided_t"]) for row in rows.values()):
        raise ValueError("every variant needs a finite t")
    best = max(rows, key=lambda name: rows[name]["one_sided_t"])
    return {"best_variant": best, "variants": rows, "census_n": census_n,
            "passes": bool(screen_passes(rows[best]["one_sided_t"], rows[best]["last_three_folds"]))}


def _after(start: date, years: float) -> date:
    index = start.month - 1 + round(years * 12)
    year, month = start.year + index // 12, index % 12 + 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def clean_test(dates: list[date], excess: Iterable[float], *, clean_start: date,
               looks: int) -> dict:
    """The frozen variant's sequential test after ``looks`` looks: pass, stop, continue or fail."""
    values = np.asarray(tuple(excess), dtype=float)
    if len(values) != len(dates) or list(dates) != sorted(set(dates)):
        raise ValueError("clean dates must be sorted, unique and aligned with the excess")
    if not 1 <= looks <= len(CLEAN_YEARS):
        raise ValueError("the clean test has five looks")
    days, z = np.asarray(dates, dtype="datetime64[D]"), []
    for years in CLEAN_YEARS[:looks]:
        end = _after(clean_start, years)
        sample = values[(days >= np.datetime64(clean_start)) & (days < np.datetime64(end))]
        # A session on or after the end proves the window is complete, so this z never changes.
        if not len(days) or days[-1] < np.datetime64(end):
            raise ValueError(f"this look needs {years} clean years and a session from {end}")
        if len(sample) < MIN_SESSIONS_PER_YEAR * years:
            raise ValueError(f"too few sessions for {years} clean years: {len(sample)}")
        z.append(_t_stat(sample)[2])
    decision = int(clean_decisions(z)[0])
    status = ("pass" if decision > 0 else "stop" if decision < 0
              else "fail" if looks == len(CLEAN_YEARS) else "continue")
    return {"status": status, "decided_at_look": abs(decision) or None, "z": z,
            "required_z": list(CLEAN_Z[:looks]), "clean_start": clean_start.isoformat()}


@dataclass(frozen=True)
class Registration:
    """What a study states before it runs. A family is one mechanism on one data source."""
    family: str
    mechanism: str
    data_source: str
    variants: tuple[str, ...]
    plausible_ir: float
    ir_reason: str
    registered_on: date
    clean_start: date
    costs: CostSelection
    long_only: bool
    history_years: int = 15
    window_already_opened: bool = False
    tried_before: int = 0  # variants of this family tried before the ledger began

    def __post_init__(self) -> None:
        texts = (self.family, self.mechanism, self.data_source, self.ir_reason, *self.variants)
        if any(not isinstance(text, str) or not text.strip() for text in texts):
            raise ValueError("family, mechanism, data source, IR reason and variants need text")
        if not self.variants or len(set(self.variants)) != len(self.variants):
            raise ValueError("variants must be named and unique")
        if type(self.tried_before) is not int or self.tried_before < 0:
            raise ValueError("tried_before counts variants")
        self.costs.require_registered(self.registered_on)
        if self.window_already_opened and self.clean_start < self.registered_on:
            raise ValueError("a family that opened its window starts from forward data only")

    @property
    def key(self) -> tuple[str, str]:
        return tuple(" ".join(text.lower().split())  # type: ignore[return-value]
                     for text in (self.mechanism, self.data_source))

    def as_dict(self) -> dict:
        row = asdict(self) | {"registered_on": self.registered_on.isoformat(),
                              "clean_start": self.clean_start.isoformat(),
                              "variants": list(self.variants), "key": list(self.key)}
        row["costs"] = {"primary": self.costs.primary,
                        "sensitivities": list(self.costs.sensitivities), "sha256": self.costs.hashes}
        return row


def register(path: str | Path, registration: Registration) -> dict:
    """Append one registration to the study-owned ledger (JSON lines), or refuse it.

    Refused: a sixth variant in a family, a fifth new family in a calendar year, a known
    mechanism and data source under a new family name, and power below one half. Prints and stores
    whether a size-aware cost profile has passed its acceptance check, which does not block.
    """
    target = Path(path)
    rows = ([json.loads(line) for line in target.read_text().splitlines() if line]
            if target.exists() else [])
    key, year = list(registration.key), registration.registered_on.year
    same = [row for row in rows if row["key"] == key]
    if any(row["family"] != registration.family for row in same):
        raise ValueError(f"this mechanism and data source belong to family {same[0]['family']!r}")
    if any(row["family"] == registration.family and row["key"] != key for row in rows):
        raise ValueError("this family name is taken by another mechanism or data source")
    if rows and registration.registered_on.isoformat() < rows[-1]["registered_on"]:
        raise ValueError("registrations are appended in date order")
    known = [name for row in same for name in row["variants"]]
    if set(known) & set(registration.variants):
        raise ValueError("a variant is registered once")
    before = max([registration.tried_before, *(row["tried_before"] for row in same)])
    total = before + len(known) + len(registration.variants)
    if total > MAX_VARIANTS:
        raise ValueError(f"a family has at most {MAX_VARIANTS} variants; this makes {total}")
    opened = {row["family"]: row["registered_on"][:4] for row in reversed(rows)}
    if not same and list(opened.values()).count(str(year)) >= MAX_FAMILIES_PER_YEAR:
        raise ValueError(f"{year} already has {MAX_FAMILIES_PER_YEAR} families")
    power = gate_power(float(registration.plausible_ir), total, registration.history_years)
    if power < MIN_POWER:
        raise ValueError(f"the whole gate has {power:.1%} power at IR {registration.plausible_ir}; "
                         f"{MIN_POWER:.0%} is required")
    row = registration.as_dict() | {"gate_power": power}
    if registration.costs.size_aware:
        row["cost_acceptance"] = acceptance_status()
        print(f"{registration.family}: {row['cost_acceptance']}")
    target.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(target, "".join(json.dumps(item, sort_keys=True, allow_nan=False) + "\n"
                                      for item in (*rows, row)))
    return row

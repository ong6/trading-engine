"""Fixed, atomic Markdown and JSON reports for shared study runs."""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Iterable, Mapping

import numpy as np

from engine.lib.resources import write_text_atomic

from .benchmark import Benchmark
from .cost_acceptance import acceptance_status
from .costs import CostSelection, resolve
from .data import DataDeclaration, MarketData
from .gate import CANNOT_PASS, Registration
from .protocol import RunIdentity
from .universe import SURVIVOR_WARNING


@dataclass(frozen=True)
class CrossCheckTrade:
    ticker: str
    side: str
    entry_session: date
    entry_field: str
    exit_session: date
    exit_field: str
    estimated_primary_exit: bool = False

    def __post_init__(self) -> None:
        if not self.ticker or self.side not in {"long", "short"}:
            raise ValueError("cross-check trade needs a ticker and long/short side")
        if self.exit_session < self.entry_session:
            raise ValueError("cross-check exit cannot precede entry")
        if type(self.estimated_primary_exit) is not bool or (
                self.estimated_primary_exit and self.exit_field != "close"):
            raise ValueError("only a delisting close can be a modelled exit")


def _distribution(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "mean": None, "median": None, "p5": None, "p95": None,
                "share_beyond_0_5pct": None}
    array = np.asarray(values, dtype=float)
    return {"n": len(array), "mean": float(array.mean()),
            "median": float(np.median(array)), "p5": float(np.percentile(array, 5)),
            "p95": float(np.percentile(array, 95)),
            "share_beyond_0_5pct": float(np.mean(np.abs(array) > 0.005))}


def price_cross_check(data: MarketData, trades: Iterable[CrossCheckTrade], *,
                      hard_max_date: date) -> dict:
    observations = tuple(trades)
    fields = sorted({field for trade in observations
                     for field in (trade.entry_field, trade.exit_field)})
    ratios = {field: [] for field in fields}
    rows, covered_days = [], set()
    by_day: dict[date, list[bool]] = {}
    for trade in observations:
        entry = data.fill_prices(trade.ticker, trade.entry_session, trade.entry_field,
                                 hard_max_date=hard_max_date)
        if trade.estimated_primary_exit:
            primary_exit, secondary_exit = data.observed_fill_prices(
                trade.ticker, trade.exit_session, trade.exit_field, hard_max_date=hard_max_date)
            if primary_exit is not None:
                raise ValueError("a delisting estimate conflicts with the supplied primary close")
        else:
            exit_ = data.fill_prices(trade.ticker, trade.exit_session, trade.exit_field,
                                     hard_max_date=hard_max_date)
            primary_exit, secondary_exit = exit_.primary, exit_.secondary
        pairs = ((trade.entry_field, entry.primary, entry.secondary),
                 (trade.exit_field, primary_exit, secondary_exit))
        for index, (field, primary, secondary) in enumerate(pairs):
            for value in (primary, secondary):
                if value is not None and (not math.isfinite(value) or value < 0
                                          or (index == 0 and value == 0)):
                    raise ValueError("cross-check entry prices must be positive; exits nonnegative")
            # A terminal-zero exit is a complete loss for a long. Its return remains
            # measurable, but a price ratio with a zero denominator is undefined.
            if primary is not None and secondary is not None and secondary > 0:
                ratios[field].append(primary / secondary - 1)
        covered = entry.secondary is not None and secondary_exit is not None
        by_day.setdefault(trade.entry_session, []).append(covered)
        direction = 1 if trade.side == "long" else -1
        primary_result = None if primary_exit is None else direction * (primary_exit / entry.primary - 1)
        secondary_result = None
        if covered:
            secondary_result = direction * (secondary_exit / entry.secondary - 1)
        rows.append({"ticker": trade.ticker, "entry_session": trade.entry_session.isoformat(),
                     "exit_session": trade.exit_session.isoformat(), "side": trade.side,
                     "primary_result": primary_result,
                     "secondary_result": secondary_result, "covered": covered})
        if trade.estimated_primary_exit:
            rows[-1]["estimated_primary_exit"] = True
    covered_days = {day for day, coverage in by_day.items() if all(coverage)}
    trade_days = len(by_day)
    covered = sum(row["covered"] for row in rows)
    secondary_values = [row["secondary_result"] for row in rows if row["covered"]]
    return {
        "status": "available" if data.secondary is not None else "unavailable",
        "trade_days": trade_days, "covered_trade_days": len(covered_days),
        "trade_day_coverage": len(covered_days) / trade_days if trade_days else None,
        "trades": len(rows), "covered_trades": covered,
        "uncovered_trades": len(rows) - covered,
        "fill_field_distributions": {field: _distribution(ratios[field]) for field in fields},
        "secondary_trade_result": _distribution(secondary_values),
        "per_trade": rows,
    }


def _declaration(value: DataDeclaration) -> dict:
    return {"source": value.source, "snapshot_sha256": value.snapshot_sha256,
            "point_in_time": value.point_in_time, "survivor_status": value.survivor_status,
            "timezone": value.timezone, "session_open": value.session_open,
            "session_close": value.session_close,
            "daily_bar_lag_seconds": value.daily_bar_lag.total_seconds()}


def _variant_line(row: Mapping) -> str:
    sign = "positive" if row["absolute_net_positive"] else "not positive"
    return (f"{row['variant']}: net return {row['net_return']:.2%}, excess return "
            f"{row['excess_return']:.2%}, and absolute net return was {sign}.")


def gross_cost_net(ledger: object) -> dict[str, float]:
    """A ledger's gross, cost and net return on capital, summed without compounding."""
    if hasattr(ledger, "trades"):
        gross = sum(row.gross_return * row.notional for row in ledger.trades) / ledger.capital
        net = sum(row.net_return * row.notional for row in ledger.trades) / ledger.capital
        return {"gross_return": gross, "cost_return": gross - net, "net_return": net}
    cost, nav = 0.0, ledger.initial_capital  # type: ignore[attr-defined]
    for row in ledger.days:  # type: ignore[attr-defined]
        cost, nav = cost + row.costs_by_profile[ledger.primary_cost] / nav, row.nav
    net = float(sum(row.net_return for row in ledger.days))  # type: ignore[attr-defined]
    return {"gross_return": net + cost, "cost_return": cost, "net_return": net}


def _gate_section(registration: Registration, variants: list[dict], survivor_free: bool,
                  history: Mapping | None, clean: Mapping | None) -> dict:
    if any(not {"gross_return", "cost_return"} <= row.keys() or not math.isclose(
            row["gross_return"] - row["cost_return"], row["net_return"], abs_tol=1e-9)
            for row in variants):
        raise ValueError("a registered study reports gross, cost and net for every trial")
    if not {row["variant"] for row in variants} <= set(registration.variants):
        raise ValueError("the report holds a variant the registration does not name")
    can_pass = survivor_free or not registration.long_only
    if clean is not None and not can_pass:
        raise ValueError("a long-only clean test needs survivor-free data")
    if clean is not None and not (history or {}).get("passes"):
        raise ValueError("the clean test needs a passed history screen")
    if history is None:
        verdict = "not screened"
    elif not history["passes"]:
        verdict = "failed the history screen"
    elif clean is None:
        verdict = "passed the history screen; no clean evidence yet"
    else:
        verdict = f"clean test: {clean['status']}"
    return {"registration": registration.as_dict(),
            "history": history, "clean": clean, "verdict": verdict,
            "cost_acceptance": acceptance_status() if registration.costs.size_aware else None,
            "label": None if can_pass else CANNOT_PASS}


def build_report(*, identity: RunIdentity | str, data: MarketData, costs: CostSelection,
                 benchmark: Benchmark, variants: Iterable[Mapping], folds: Iterable[Mapping],
                 cross_check_trades: Iterable[CrossCheckTrade] = (),
                 hard_max_date: date, holdout: Mapping | None = None,
                 open_as_indication: bool = False, close_as_indication: bool = False,
                 ledger: object | None = None, runtime_seconds: float,
                 worker_count: int, job_count: int, serial_parallel_identical: bool | None,
                 cpu_count: int | None = None, delisting_fallback_count: int | None = None,
                 registration: Registration | None = None, history: Mapping | None = None,
                 clean: Mapping | None = None) -> dict:
    """The fixed report; ``registration`` adds the P28 gate and is required by size-aware costs."""
    variant_rows = [dict(row) for row in variants]
    required = {"variant", "net_return", "benchmark_return", "excess_return",
                "absolute_net_positive", "trades", "one_sided_t"}
    if not variant_rows or any(not required <= row.keys() for row in variant_rows):
        raise ValueError("every report variant needs the fixed result fields")
    if (not math.isfinite(runtime_seconds) or runtime_seconds < 0 or worker_count < 1
            or job_count < 1):
        raise ValueError("runtime, worker count, and job count must be valid")
    costs.require_registered(registration.registered_on if registration else None)
    if registration is None and (history is not None or clean is not None):
        raise ValueError("gate results need their registration")
    if registration is not None and registration.costs != costs:
        raise ValueError("the report's costs differ from the registered ones")
    selected = [resolve(name) for name in (costs.primary, *costs.sensitivities)]
    caveats = []
    if open_as_indication or getattr(ledger, "open_as_indication", False):
        caveats.append("open_as_indication: official opens stand in for pre-market indications.")
    if close_as_indication or getattr(ledger, "close_as_indication", False):
        caveats.append("close_as_indication: official closes stand in for closing indications.")
    if getattr(ledger, "exit_cost_basis", "market_value") == "entry_notional":
        caveats.append("exit costs on entry notional (registered approximation)")
    if data.primary.declaration.survivor_status != "point_in_time":
        caveats.append(SURVIVOR_WARNING)
    caveats.extend(f"Unverified cost profile: {profile.id}."
                   for profile in selected if not profile.verified_against_fills)
    caveats.extend(f"Fewer than 100 trades: {row['variant']} ({row['trades']})."
                   for row in variant_rows if row["trades"] < 100)
    ledger_trades = tuple(getattr(ledger, "cross_check_trades", ()))
    selected_trades = tuple(cross_check_trades) or ledger_trades
    execution = {"unfilled_orders": getattr(ledger, "unfilled_counts", {}),
                 "rejected_orders": getattr(ledger, "rejected_counts", {}),
                 "exit_reasons": getattr(ledger, "exit_reason_counts", {})}
    report = {
        "schema_version": 1,
        "run_identity": identity.sha256 if isinstance(identity, RunIdentity) else identity,
        "runtime_seconds": runtime_seconds, "worker_count": worker_count,
        "job_count": job_count, "cpu_count": cpu_count or (os.cpu_count() or 1),
        "serial_parallel_identical": serial_parallel_identical,
        "delisting_fallback_count": (getattr(ledger, "delisting_fallback_count", 0)
                                     if delisting_fallback_count is None else delisting_fallback_count),
        "data": {"primary": _declaration(data.primary.declaration),
                 "secondary": (_declaration(data.secondary.declaration)
                               if data.secondary is not None else None),
                 "derived_inputs": [{"name": item.name,
                                     "available_at_column": item.available_at_column,
                                     "declaration": dict(item.declaration)}
                                    for item in data.derived_inputs]},
        "costs": {"primary": costs.primary, "sensitivities": list(costs.sensitivities),
                  "profiles": [{"id": profile.id, "sha256": profile.sha256,
                                "verified_against_fills": profile.verified_against_fills}
                               for profile in selected]},
        "benchmark": benchmark.as_dict(),
        "independent_price_cross_check": price_cross_check(
            data, selected_trades, hard_max_date=hard_max_date),
        "execution": execution,
        "variants": variant_rows, "folds": [dict(row) for row in folds],
        "holdout": dict(holdout) if holdout is not None else None,
        "caveats": caveats,
        "variant_interpretations": [_variant_line(row) for row in variant_rows],
    }
    dividend_rows = tuple(getattr(ledger, "trades", getattr(ledger, "days", ())))
    if getattr(ledger, "dividend_withholding", 0.0) or any(
            getattr(row, "dividend_cash", 0.0) for row in dividend_rows):
        report["dividends"] = {
            "withholding_rate": getattr(ledger, "dividend_withholding", 0.0),
            "gross_of_withholding_cash": sum(
                getattr(row, "gross_dividend_cash", 0.0) for row in dividend_rows),
            "net_cash": sum(getattr(row, "dividend_cash", 0.0) for row in dividend_rows)}
    report["recency_folds"] = report["folds"][-3:]
    if registration is not None:
        report["gate"] = _gate_section(
            registration, variant_rows,
            data.primary.declaration.survivor_status == "point_in_time", history, clean)
    return report


def _gate_lines(report: Mapping) -> list[str]:
    gate = report["gate"]
    row = gate["registration"]
    lines = ["## Gate", ""] + ([f"**{gate['label']}**", ""] if gate["label"] else [])
    lines += [f"**{gate['cost_acceptance']}**", ""] if gate["cost_acceptance"] else []
    lines += [f"Family `{row['family']}`, registered {row['registered_on']}; plausible IR "
              f"{_fmt(row['plausible_ir'])}. Verdict: {gate['verdict']}.", "",
              "| Trial | Gross | Cost | Net |", "|---|---:|---:|---:|"]
    lines += [f"| {item['variant']} | {_fmt(item['gross_return'])} | {_fmt(item['cost_return'])} | "
              f"{_fmt(item['net_return'])} |" for item in report["variants"]]
    if gate["history"] or gate["clean"]:
        lines += ["", "```json", json.dumps({"history": gate["history"], "clean": gate["clean"]},
                                             indent=2, sort_keys=True, allow_nan=False), "```"]
    return [*lines, ""]


def _fmt(value: object) -> str:
    if value is None:
        return "·"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def markdown(report: Mapping) -> str:
    primary, secondary = report["data"]["primary"], report["data"]["secondary"]
    lines = ["# Study report", "", f"Run identity: `{report['run_identity']}`  ",
             f"Runtime: {_fmt(report['runtime_seconds'])} seconds; {report['job_count']} jobs; "
             f"{report['worker_count']} worker(s) of {report['cpu_count']} CPUs; serial/parallel "
             f"identity: {_fmt(report['serial_parallel_identical'])}.", "",
             "## Data declaration", "",
             f"Primary: `{primary['source']}`; point-in-time: {_fmt(primary['point_in_time'])}; "
             f"survivor status: `{primary['survivor_status']}`; snapshot "
             f"`{primary['snapshot_sha256']}`.",
             (f"Secondary: `{secondary['source']}`; snapshot "
              f"`{secondary['snapshot_sha256']}`." if secondary else "Secondary: not supplied."),
             ("Derived inputs: " + ", ".join(
                 f"`{item['name']}` ({item['available_at_column']})"
                 for item in report["data"]["derived_inputs"]) + "."
              if report["data"]["derived_inputs"] else "Derived inputs: none."),
             "", "## Costs", "", f"Primary: `{report['costs']['primary']}`.  ",
             "Sensitivities: " + ", ".join(
                 f"`{value}`" for value in report["costs"]["sensitivities"]) + ".", "",
             "## Benchmark", "", f"Kind: `{report['benchmark']['kind']}`; mode: "
             f"`{report['benchmark']['mode']}`; ticker: "
             f"`{report['benchmark'].get('ticker') or 'none'}`.", "",
             "## Independent-price cross-check", ""]
    check = report["independent_price_cross_check"]
    lines.append(f"Trade-day coverage: {check['covered_trade_days']}/{check['trade_days']} "
                 f"({_fmt(check['trade_day_coverage'])}); uncovered trades: "
                 f"{check['uncovered_trades']}.")
    lines += ["", "| Fill field | N | Mean | Median | P5 | P95 | Share beyond 0.5% |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    for field, row in check["fill_field_distributions"].items():
        lines.append(f"| `{field}` | {row['n']} | {_fmt(row['mean'])} | "
                     f"{_fmt(row['median'])} | {_fmt(row['p5'])} | {_fmt(row['p95'])} | "
                     f"{_fmt(row['share_beyond_0_5pct'])} |")
    lines += ["", "Secondary-price per-trade results use only trades with both independent "
              "entry and exit prices; uncovered trades remain missing.", "", "## Execution", "",
              "Unfilled orders: " + json.dumps(report["execution"]["unfilled_orders"],
                                                sort_keys=True) + ".  ",
              "Rejected orders: " + json.dumps(report["execution"]["rejected_orders"],
                                                sort_keys=True) + ".  ",
              "Exit reasons: " + json.dumps(report["execution"]["exit_reasons"],
                                             sort_keys=True) + ".", "", "## Variants", "",
              "| Variant | Net | Benchmark | Excess | Absolute net > 0 | Trades | One-sided t |",
              "|---|---:|---:|---:|:---:|---:|---:|"]
    if "dividends" in report:
        row = report["dividends"]
        lines[lines.index("## Variants"):lines.index("## Variants")] = [
            "Dividends: withholding " + _fmt(row["withholding_rate"]) +
            "; gross-of-withholding cash " + _fmt(row["gross_of_withholding_cash"]) +
            "; net cash " + _fmt(row["net_cash"]) + ".", ""]
    for row in report["variants"]:
        lines.append(f"| {row['variant']} | {_fmt(row['net_return'])} | "
                     f"{_fmt(row['benchmark_return'])} | {_fmt(row['excess_return'])} | "
                     f"{_fmt(row['absolute_net_positive'])} | {row['trades']} | "
                     f"{_fmt(row['one_sided_t'])} |")
    if "gate" in report:
        lines += ["", *_gate_lines(report)[:-1]]
    lines += ["", "## Folds", "", "```json",
              json.dumps(report["folds"], indent=2, sort_keys=True, allow_nan=False), "```",
              "", "Last-three-fold recency:", "", "```json",
              json.dumps(report["recency_folds"], indent=2, sort_keys=True, allow_nan=False),
              "```"]
    if report["holdout"] is not None:
        lines += ["", "## Holdout", "", "```json",
                  json.dumps(report["holdout"], indent=2, sort_keys=True, allow_nan=False), "```"]
    lines += ["", "## Caveats", ""]
    lines.extend(f"- {item}" for item in report["caveats"] or ["None."])
    lines += ["", "## Plain-English results", ""]
    lines.extend(report["variant_interpretations"])
    return "\n".join(lines) + "\n"


def write_report(output_dir: str | Path, report: Mapping) -> tuple[Path, Path]:
    target = Path(output_dir)
    json_path, markdown_path = target / "report.json", target / "report.md"
    encoded = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"
    write_text_atomic(json_path, encoded)
    write_text_atomic(markdown_path, markdown(report))
    return markdown_path, json_path

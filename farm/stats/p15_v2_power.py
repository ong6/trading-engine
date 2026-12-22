"""Power and false-pass study behind plan P27 (P15 successor evaluation).

``measure`` reads a published snapshot strictly read-only and prints the spread and
autocorrelation of the daily paired rank-IC difference (champion minus rule). It never prints
a mean, a sign or an IC level, so the design cannot lean on v1 performance. ``simulate`` needs
no store: it turns the frozen calibration below into detectable differences, power and
false-pass rates. Research script only; nothing in production imports it.

    python -m farm.stats.p15_v2_power measure --snapshot PATH [--scale 1|2|4]
    python -m farm.stats.p15_v2_power simulate [--draws 20000]
"""
from __future__ import annotations

import argparse
import json
import warnings
from dataclasses import dataclass

import numpy as np

from engine.lib import db

HORIZON = 5
LAGS = 10
BLOCK = 10
EFFECTS = (0.02, 0.03, 0.05, 0.10)
# Planning autocorrelation of d at lags 1-4 (labels overlap; zero from lag 5), rounded up from
# the 2023-2026 history measurement.
RAW_ACF = (0.45, 0.29, 0.14, 0.02)
NEUTRAL_ACF = (0.38, 0.25, 0.12, 0.06)


@dataclass(frozen=True)
class Design:
    name: str
    sd: float
    acf: tuple[float, ...]
    looks: tuple[tuple[int, float], ...]  # (sessions, critical t)
    block: int = BLOCK
    futility: int | None = None  # stop without a pass if the mean here is <= 0


# v1 and A keep v1's Bonferroni t values. The single-look designs use one fixed critical value,
# 2.0 rather than the nominal 1.71, so that the false-pass rate stays at or under 5% even with
# the 5% AR(1) stress below; E splits the same budget over two pass looks.
FINAL_CRITICAL = 2.0
D_NAME = "D: C with 120 names, futility at 120"
DESIGNS = (
    Design("v1: 12/18/24 non-overlapping origins, 60 names, raw labels", 0.27, (),
           ((12, 2.4313), (18, 2.3156), (24, 2.2637)), block=1),
    Design("A: v1 looks, every session used", 0.27, RAW_ACF,
           ((60, 2.9117), (90, 2.5660), (120, 2.4313))),
    Design("B: one look at 250, 60 names, raw labels", 0.27, RAW_ACF, ((250, FINAL_CRITICAL),)),
    Design("C: B with beta/volatility-neutral labels", 0.19, NEUTRAL_ACF,
           ((250, FINAL_CRITICAL),)),
    Design(D_NAME, 0.155, NEUTRAL_ACF, ((250, FINAL_CRITICAL),), futility=120),
    Design("D with the spread 16% worse than planned", 0.18, NEUTRAL_ACF,
           ((250, FINAL_CRITICAL),), futility=120),
    Design("E: D with an extra pass look at 120", 0.155, NEUTRAL_ACF,
           ((120, 3.0), (250, 2.07)), futility=120),
    Design("F: D with 240 names", 0.13, NEUTRAL_ACF, ((250, FINAL_CRITICAL),), futility=120),
    Design("G: D with the final look at 370", 0.155, NEUTRAL_ACF, ((370, FINAL_CRITICAL),),
           futility=120),
)


def ranks(values: np.ndarray) -> np.ndarray:
    _, inverse, counts = np.unique(values, return_inverse=True, return_counts=True)
    ends = np.cumsum(counts)
    return ((ends - counts + 1 + ends) / 2)[inverse]


def rank_ic(left: np.ndarray, right: np.ndarray) -> float:
    return float(np.corrcoef(ranks(left), ranks(right))[0, 1])


def neutral(outcome: np.ndarray, *exposures: np.ndarray) -> np.ndarray:
    """Residual of the outcome on winsorised, standardised exposures and an intercept."""
    columns = [np.ones(len(outcome))]
    for exposure in exposures:
        clipped = np.clip(exposure, *np.quantile(exposure, [0.01, 0.99]))
        columns.append((clipped - clipped.mean()) / (clipped.std() + 1e-12))
    design = np.column_stack(columns)
    return outcome - design @ np.linalg.lstsq(design, outcome, rcond=None)[0]


def spread(index: list[int], values: list[float]) -> dict:
    """Standard deviation and autocorrelation by session distance; the mean is not returned."""
    x = np.asarray(values)
    centred = dict(zip(index, x - x.mean(), strict=True))
    variance = float(np.mean((x - x.mean()) ** 2))
    acf = []
    for lag in range(1, LAGS + 1):
        pairs = [centred[i] * centred[i + lag] for i in centred if i + lag in centred]
        acf.append(round(float(np.mean(pairs)) / variance, 2))
    return {"sessions": len(x), "sd": round(float(x.std(ddof=1)), 3), "acf": acf,
            "variance_inflation_lag4": round(1 + 2 * sum(acf[:4]), 2)}


# --- simulation -------------------------------------------------------------------------------

def noise(rng, draws: int, sessions: int, sd: float, acf: tuple[float, ...], *,
          persistent: float = 0.0, phi: float = 0.9, heavy: bool = False) -> np.ndarray:
    """Zero-mean series with the given overlap autocorrelation, plus an optional AR(1) share."""
    lag = np.abs(np.subtract.outer(np.arange(sessions), np.arange(sessions)))
    overlap = np.zeros(sessions)
    overlap[: len(acf) + 1] = (1.0, *acf)
    covariance = (1 - persistent) * overlap[lag] + persistent * phi ** lag
    root = np.linalg.cholesky(covariance + 1e-9 * np.eye(sessions))
    shocks = (rng.standard_t(5, (draws, sessions)) / np.sqrt(5 / 3) if heavy
              else rng.standard_normal((draws, sessions)))
    return sd * shocks @ root.T


def t_statistic(values: np.ndarray, block: int) -> np.ndarray:
    """Student t over means of consecutive blocks (block=1 is the plain t)."""
    count = values.shape[1] // block
    means = values[:, : count * block].reshape(len(values), count, block).mean(axis=2)
    return means.mean(axis=1) / (means.std(axis=1, ddof=1) / np.sqrt(count))


def passes(design: Design, draws: np.ndarray, effect: float) -> np.ndarray:
    """Per-draw matrix of passes by look, honouring the futility stop."""
    values = draws + effect
    alive = np.ones(len(values), dtype=bool)
    result = np.zeros((len(values), len(design.looks)), dtype=bool)
    for column, (sessions, critical) in enumerate(design.looks):
        crossed = t_statistic(values[:, :sessions], design.block) > critical
        if design.futility is not None and sessions > design.futility:
            alive &= values[:, : design.futility].mean(axis=1) > 0
        result[:, column] = crossed & alive
        alive &= ~crossed
    return result


def detectable(design: Design, draws: np.ndarray, look: int | None = None) -> float:
    """Smallest true difference with 80% power (one look alone, or the whole design)."""
    chosen = design if look is None else Design(
        design.name, design.sd, design.acf, (design.looks[look],), design.block)
    low, high = 0.0, 1.0
    for _ in range(20):
        middle = (low + high) / 2
        if passes(chosen, draws, middle).any(axis=1).mean() < 0.8:
            low = middle
        else:
            high = middle
    return round(high, 3)


def simulate(draw_count: int, seed: int = 20261222) -> list[dict]:
    rows = []
    for number, design in enumerate(DESIGNS):
        rng = np.random.default_rng([seed, number])
        sessions = design.looks[-1][0]
        base = noise(rng, draw_count, sessions, design.sd, design.acf)
        stress = {
            "null": base,
            "null_heavy_tails": noise(rng, draw_count, sessions, design.sd, design.acf,
                                      heavy=True),
            "null_5pct_ar1_0.9": noise(rng, draw_count, sessions, design.sd, design.acf,
                                       persistent=0.05),
            "null_10pct_ar1_0.95": noise(rng, draw_count, sessions, design.sd, design.acf,
                                         persistent=0.10, phi=0.95),
        }
        row = {
            "design": design.name,
            "detectable_by_look": {str(size): detectable(design, base, index)
                                   for index, (size, _) in enumerate(design.looks)},
            "detectable_overall": detectable(design, base),
            "power": {str(effect): round(float(passes(design, base, effect).any(axis=1).mean()), 3)
                      for effect in EFFECTS},
            "power_by_look": {str(effect): [round(float(value), 3) for value in
                                            passes(design, base, effect).mean(axis=0)]
                              for effect in EFFECTS},
            "false_pass": {name: round(float(passes(design, series, 0.0).any(axis=1).mean()), 4)
                           for name, series in stress.items()},
        }
        if design.futility is not None:
            half = base[:, : design.futility].mean(axis=1)
            row["stopped_at_futility"] = {str(effect): round(float((half + effect <= 0).mean()), 3)
                                          for effect in (0.0, *EFFECTS)}
        rows.append(row)
    return rows


# --- measurement (read-only) ------------------------------------------------------------------

def _panel(con):
    frame = con.execute(
        "WITH p AS (SELECT ticker,date,open,close,volume FROM prices WHERE date>='2022-06-01' "
        "AND close>0 AND open>0), k AS (SELECT ticker FROM p GROUP BY 1 "
        "HAVING MAX(close*volume)>=2e7 AND COUNT(*)>=60) SELECT p.* FROM p JOIN k USING(ticker)"
    ).fetchdf()
    close = frame.pivot(index="date", columns="ticker", values="close")
    fields = {name: frame.pivot(index="date", columns="ticker", values=name).reindex_like(close)
              .to_numpy(float) for name in ("open", "volume")}
    return ([str(day)[:10] for day in close.index], list(close.columns),
            close.to_numpy(float), fields["open"], fields["volume"])


class Panel:
    """Settled bars on one split basis; labels and trailing exposures by session index."""

    def __init__(self, con):
        self.dates, self.tickers, self.close, self.open, self.volume = _panel(con)
        self.column = {ticker: i for i, ticker in enumerate(self.tickers)}
        self.spy = self.column["SPY"]
        self.returns = np.full_like(self.close, np.nan)
        self.returns[1:] = self.close[1:] / self.close[:-1] - 1

    def label(self, day: int, names: np.ndarray) -> np.ndarray:
        last, first = self.close[day + HORIZON], self.open[day + 1]
        return last[names] / first[names] - last[self.spy] / first[self.spy]

    def risk(self, day: int, names: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        window = np.nan_to_num(self.returns[day - 59: day + 1][:, names])
        market = self.returns[day - 59: day + 1, self.spy]
        market = market - market.mean()
        return ((window * market[:, None]).sum(axis=0) / (market ** 2).sum(),
                np.log(window.std(axis=0) + 1e-6))


def measure_v1(con, panel: Panel) -> dict:
    """Spread of the v1 statistic, relabelled from settled bars."""
    decisions: dict[str, list] = {}
    for day, ticker, score, rank in con.execute(
        "SELECT t.market_date,d.ticker,"
        "CAST(json_extract_string(d.decision_payload,'$.expected_excess_bp_5') AS DOUBLE),"
        "CAST(json_extract_string(d.decision_payload,'$.baseline_rank') AS DOUBLE) "
        "FROM agent_evaluation_traces t JOIN agent_evaluation_decisions d ON d.trace_id=t.id "
        "WHERE t.policy_id='p15-scoring-v1' "
        "AND json_extract_string(d.decision_payload,'$.scoring_status')='available' "
        "AND json_extract_string(d.decision_payload,'$.stratum') IN ('mover','trend') ORDER BY 1,2"
    ).fetchall():
        decisions.setdefault(str(day), []).append((ticker, score, -rank))
    position = {day: i for i, day in enumerate(panel.dates)}
    result = {}
    for minimum in (20, 40):
        index, raw, adjusted, similarity, dispersion = [], [], [], [], []
        for day, rows in sorted(decisions.items()):
            i = position[day]
            if i + HORIZON >= len(panel.dates):
                continue
            rows = [row for row in rows if row[0] in panel.column]
            names = np.array([panel.column[row[0]] for row in rows])
            outcome = panel.label(i, names)
            keep = np.isfinite(outcome)
            if keep.sum() < minimum:
                continue
            names, outcome = names[keep], outcome[keep]
            model, rule = np.array([row[1:] for row in rows])[keep].T
            residual = neutral(outcome, *panel.risk(i, names))
            index.append(i)
            raw.append(rank_ic(model, outcome) - rank_ic(rule, outcome))
            adjusted.append(rank_ic(model, residual) - rank_ic(rule, residual))
            similarity.append(rank_ic(model, rule))
            dispersion.append(float(outcome.std()))
        result[f"minimum_{minimum}_pairs"] = {
            "raw": spread(index, raw), "neutral": spread(index, adjusted),
            "median_score_rule_rank_correlation": round(float(np.median(similarity)), 2),
            "median_cross_sectional_sd_of_label": round(float(np.median(dispersion)), 3)}
    return result


def _universe(panel: Panel, day: int, scale: int) -> tuple[np.ndarray, np.ndarray]:
    """Price-only stand-in for the P15 universe: top movers plus trend names, scaled."""
    close, dollars = panel.close, panel.close[day - 20: day] * panel.volume[day - 20: day]
    usable = (np.isfinite(close[day - 252]) & np.isfinite(panel.returns[day]) & (close[day] >= 3)
              & (np.abs(panel.returns[day]) <= 0.8) & (np.nanmedian(dollars, axis=0) >= 2e7))
    usable[panel.spy] = False
    names = np.flatnonzero(usable)
    momentum = sum(weight * np.nan_to_num(close[day, names] / close[day - back, names])
                   for weight, back in ((0.4, 63), (0.2, 126), (0.2, 189), (0.2, 252)))
    strength = ranks(momentum) / len(names)
    active = panel.volume[day, names] / np.nanmedian(panel.volume[day - 20: day, names], axis=0)
    standout = 20 * np.abs(panel.returns[day, names]) + np.log(np.maximum(active, 0.1)) + strength
    movers = [i for i in np.argsort(-standout) if panel.returns[day, names[i]] > 0][: 40 * scale]
    trending = ((close[day, names] > np.nanmean(close[day - 149: day + 1, names], axis=0))
                & (close[day, names] >= 0.75 * np.nanmax(close[day - 251: day + 1, names], axis=0)))
    chosen = set(movers)
    trend = [i for i in np.argsort(-strength) if trending[i] and i not in chosen][: 20 * scale]
    picked = np.array(movers + trend)
    return names[picked], strength[picked]


def measure_history(panel: Panel, scale: int, placebos: int = 200, seed: int = 7) -> dict:
    """Longer autocorrelation sample, and design D's false-pass rate on real returns.

    The champion stand-ins carry no model output: a random score with v1's similarity to the
    rule and day-to-day persistence, and two price tilts. The placebo pairs are two random
    persistent scores, so their true difference is exactly zero.
    """
    rng = np.random.default_rng(seed)
    count = len(panel.tickers)
    state = rng.standard_normal(count)
    left, right = rng.standard_normal((2, placebos, count))
    index, series, null, sizes = [], {}, [], []
    for day in range(270, len(panel.dates) - HORIZON):
        names, strength = _universe(panel, day, scale)
        state = 0.33 * state + np.sqrt(1 - 0.33 ** 2) * rng.standard_normal(count)
        left = 0.33 * left + np.sqrt(1 - 0.33 ** 2) * rng.standard_normal(left.shape)
        right = 0.98 * right + np.sqrt(1 - 0.98 ** 2) * rng.standard_normal(right.shape)
        outcome = panel.label(day, names)
        keep = np.isfinite(outcome) & (np.abs(outcome) < 1.5)
        names, strength, outcome = names[keep], strength[keep], outcome[keep]
        if len(names) < 40:
            continue
        beta, volatility = panel.risk(day, names)
        residual = neutral(outcome, beta, volatility)
        rule = ranks(strength)
        rule = (rule - rule.mean()) / rule.std()
        champions = {
            "placebo": 0.255 * rule + np.sqrt(1 - 0.255 ** 2) * state[names],
            "reversal_tilt": -np.nan_to_num(panel.close[day, names] / panel.close[day - 5, names]),
            "size_tilt": np.nan_to_num(np.log(np.nanmedian(
                panel.close[day - 19: day + 1, names] * panel.volume[day - 19: day + 1, names],
                axis=0))),
        }
        index.append(day)
        sizes.append(len(names))
        for basis, target in (("raw", outcome), ("neutral", residual)):
            for name, score in champions.items():
                series.setdefault(f"{basis}/{name}", []).append(
                    rank_ic(score, target) - rank_ic(strength, target))
        goal = ranks(residual)
        goal = (goal - goal.mean()) / goal.std() / len(goal)
        order = [np.argsort(np.argsort(side[:, names], axis=1), axis=1) for side in (left, right)]
        first, second = ((o - (len(goal) - 1) / 2) / np.sqrt((len(goal) ** 2 - 1) / 12) @ goal
                         for o in order)
        null.append(first - second)
    draws = np.array(null).T
    chosen = next(design for design in DESIGNS if design.name == D_NAME)
    windows = [draws[:, start: start + 250] for start in range(0, draws.shape[1] - 249, 250)]
    return {"scale": scale, "names_per_session": [int(min(sizes)), int(np.median(sizes))],
            "spread": {key: spread(index, value) for key, value in series.items()},
            "placebo_pairs": {
                "windows": len(windows), "pairs": placebos,
                "false_pass": round(float(np.mean([passes(chosen, window, 0.0).mean()
                                                   for window in windows])), 4)}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    simulated = commands.add_parser("simulate")
    simulated.add_argument("--draws", type=int, default=20_000)
    measured = commands.add_parser("measure")
    measured.add_argument("--snapshot", required=True)
    measured.add_argument("--scale", type=int, choices=(1, 2, 4), default=1)
    args = parser.parse_args(argv)
    if args.command == "simulate":
        result = simulate(args.draws)
    else:
        np.seterr(all="ignore")
        warnings.filterwarnings("ignore", "All-NaN slice|Mean of empty slice", RuntimeWarning)
        con = db.connect(args.snapshot, read_only=True)
        try:
            panel = Panel(con)
            result = {"v1": measure_v1(con, panel), "history": measure_history(panel, args.scale)}
        finally:
            con.close()
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

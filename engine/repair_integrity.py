#!/usr/bin/env python
"""Repair price-integrity defects already stored (P24, snapshot-invariant findings).

Dry-run is the default: it opens the store read-only, asks the source for the
evidence and reports what --apply would change. Every step is idempotent (a second
run finds nothing to do) and never invents a number: a bar changes only to the
source's own settled bar, or by the reconciler's own split arithmetic (or its exact
inverse) where the source's current history proves which scale each stored bar is
on. Every change appends the replaced originals to `price_observation_rejects` and
an `audit_log` row (actor `repair_integrity`; a restatement also writes the
reconciler's own `split_restated` row).

Steps (--steps, default all, in this order):

  double      bars an applied split restatement divided twice (WLFC 2026-07-15
              under 3:1): a new-scale island in the pre-break window whose stored
              bar times the ratio equals the source's current bar, with every
              neighbour equal to the source, is multiplied back.
  unrecorded  split-sized breaks with no split row (invariant
              `split_recorded_vs_restated`), plus any --names: record those names'
              corporate actions through the nightly actions path. --names covers a
              split the monitor's volume test misses (MNST 2:1, ex 2026-08-11: no
              split row, every bar before 08-10 still at twice the source). A new split whose verdict cannot
              restate is recorded as the nightly reconcile would (`decide_split`);
              one that could goes through the evidence below instead.
  splits      splits whose stored break the reconciler skipped (`skipped_already_
              adjusted`: ETHA 1:3, CRWU 1:10, whose rule-3 stamps were rewritten by
              the 5d re-fetch before first_fetched_at was preserved; `skipped_
              sanity`: a real move on the break day; `skipped_no_bars`: post-ex
              bars were unavailable at the first reconcile) or that a new split row would
              restate. Restated through `actions._restate` only when the source's
              current history classifies EVERY stored bar before the break as old
              scale (stored/source = ratio) or already new scale (= 1, kept, e.g.
              RUSHA's glitch bars 08-05 and 08-10), and every bar after it as 1.
              A new split whose evidence fails is recorded
              `skipped_source_mismatch` so no reconcile restates it blind.
  stale       never-settled same-night bars and the holes their removal left
              (DDS, SUNC 2026-10-12; CIB 2026-10-16): ask the source again for each
              key since --since, store its settled bar, retire what is still
              inadmissible (`collect.settle_stale_provisional`, the nightly path).
              Last, so a re-fetched bar meets a series already on one basis.

Usage (never while the nightly or a queue job runs; --apply takes the writer):

    .venv/bin/python -m engine.repair_integrity --db <copy>                  # dry-run
    .venv/bin/python -m engine.repair_integrity --db <copy> --apply --report out.json
"""
from __future__ import annotations

import argparse
import json
import math
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path

from engine import actions, collect
from engine.lib import db
from engine.lib.data_quality import never_settled_sql, observation_reasons
from engine.lib.log import get_logger
from engine.lib.resources import write_text_atomic
from engine.lib.util import table_exists

log = get_logger("repair-integrity")

ACTOR = "repair_integrity"
STEPS = ("double", "unrecorded", "splits", "stale")
DEFAULT_SINCE = date(2026, 7, 16)   # the post-backfill era of restamped fetch stamps
# Stored and source bars come from the same source and parameters, so a bar on a
# known scale sits within 1% (log) of the expected factor.
EVIDENCE_TOL_LOG = math.log(1.01)
MIN_EVIDENCE_BARS = 3
POST_BREAK_SESSIONS = 10
MAX_HISTORY_START = "1970-01-01"
SOURCE_RETRY_S = 10
SKIPPED_OUTCOMES = ("skipped_already_adjusted", "skipped_sanity", "skipped_no_bars")
RESTATABLE = ("applied_pending", *SKIPPED_OUTCOMES)
MISMATCH = "skipped_source_mismatch"


def source_closes(yf_ticker: str, canon: str, start: date | None) -> dict[date, float]:
    """The source's current closes (full history when `start` is None)."""
    raw = collect._download([yf_ticker], period=None if start else "max",
                            start=start.isoformat() if start else None)
    df, _got = collect._extract_long(raw, {yf_ticker: canon})
    if df.empty and start is None:
        # period="max" can ask for a 1927 start and get nothing back (WLFC).
        raw = collect._download([yf_ticker], period=None, start=MAX_HISTORY_START)
        df, _got = collect._extract_long(raw, {yf_ticker: canon})
    if df.empty:
        return {}
    df = df.dropna(subset=["close"])
    return {day: float(close) for day, close in zip(df.date, df.close, strict=True)
            if close > 0}


def _yf(con, ticker: str) -> str:
    row = con.execute("SELECT yf_ticker FROM universe WHERE ticker = ?", [ticker]).fetchone()
    return row[0] if row and row[0] else ticker


def _at(ratio: float, factor: float) -> bool:
    return ratio > 0 and abs(math.log(ratio) - math.log(factor)) <= EVIDENCE_TOL_LOG


def _audit(con, action: str, payload: dict) -> None:
    con.execute("INSERT INTO audit_log (ts, actor, action, payload) VALUES (?, ?, ?, ?)",
                [datetime.now(timezone.utc), ACTOR, action,
                 json.dumps(payload, sort_keys=True, default=str)])


def _closes(con, ticker: str) -> list[tuple[date, float]]:
    return con.execute("SELECT date, close FROM prices WHERE ticker = ? AND close > 0 "
                       "ORDER BY date", [ticker]).fetchall()


# --------------------------------------------------------------------------- double
def double_candidates(con, since: date) -> list[dict]:
    """Applied splits whose pre-break bars still hold a new-scale island anywhere
    (inside the reconciler's window, as WLFC 07-15, or before it, as RUSHA's
    08-05 and 08-10 would be after a restatement that missed them)."""
    if not table_exists(con, "split_adjustments"):
        return []
    out = []
    for ticker, ex, ratio, brk in con.execute(
        "SELECT ticker, ex_date, ratio, break_date FROM split_adjustments "
        "WHERE outcome = 'applied' AND ex_date >= ? AND break_date IS NOT NULL "
        "ORDER BY ex_date, ticker", [since]).fetchall():
        pre = [(d, c) for d, c in _closes(con, ticker) if d < brk]
        islands = actions.new_scale_islands(pre, float(ratio))
        if islands:
            first = next(i for i, (d, _c) in enumerate(pre) if d == islands[0])
            out.append({"kind": "double", "ticker": ticker, "ex_date": ex,
                        "ratio": float(ratio), "break_date": brk, "dates": islands,
                        "window": [d for d, _c in pre[max(0, first - 5):]]})
    return out


def double_evidence(con, cand: dict, source: dict[date, float]) -> dict:
    """Each island bar times the ratio equals the source's bar, and so do the
    stored bars on either side of it as stored; only proven dates are restored."""
    stored = [(d, c) for d, c in _closes(con, cand["ticker"])
              if cand["window"][0] <= d < cand["break_date"]]
    index = {d: i for i, (d, _c) in enumerate(stored)}
    islands = set(cand["dates"])
    proven, checked = [], {}
    for day in cand["dates"]:
        i = index.get(day)
        if i is None or day not in source:
            continue
        restored = stored[i][1] * cand["ratio"] / source[day]
        checked[str(day)] = round(restored, 6)
        before = [row for row in stored[:i] if row[0] not in islands][-1:]
        after = [row for row in stored[i + 1:] if row[0] not in islands][:1]
        sides = before + after
        if _at(restored, 1.0) and len(sides) == 2 and all(
                d in source and _at(c / source[d], 1.0) for d, c in sides):
            proven.append(day)
    return {"proven": bool(proven), "dates": proven,
            "island_restored_over_source": checked}


def apply_double(con, cand: dict, evidence: dict) -> int:
    if not evidence["proven"]:
        return 0
    dates, ratio = evidence["dates"], cand["ratio"]
    marks = ",".join("?" * len(dates))
    with db.transaction(con):
        previous = db.observation_rows(con.execute(
            f"SELECT * FROM prices WHERE ticker = ? AND date IN ({marks})",
            [cand["ticker"], *dates]))
        for bar in previous:
            restored = {**bar, **{f: bar[f] * ratio for f in ("open", "high", "low", "close")},
                        "volume": round(bar["volume"] / ratio)}
            if observation_reasons(restored):
                raise ValueError(f"invalid restored bar: {cand['ticker']} {bar['date']}")
        db.append_price_observations(
            con, previous, reason="split_restatement_predecessor",
            batch_id=f"{ACTOR}:double:{cand['ticker']}:{cand['ex_date']}")
        n = len(con.execute(
            "UPDATE prices SET open = open * ?, high = high * ?, low = low * ?, "
            "close = close * ?, volume = CAST(ROUND(volume / ?) AS BIGINT) "
            f"WHERE ticker = ? AND date IN ({marks}) RETURNING ticker",
            [ratio] * 5 + [cand["ticker"], *dates]).fetchall())
        _audit(con, "split_double_restatement_reverted", {
            "ticker": cand["ticker"], "ex_date": cand["ex_date"], "ratio": ratio,
            "break_date": cand["break_date"], "dates": dates, "rows": n, **evidence})
    return n


# --------------------------------------------------------------------------- splits
def split_candidate(con, ticker: str, ex: date, ratio: float, *, new: bool) -> dict | None:
    """A split the stored series could be restated for, with the reconciler's verdict."""
    verdict = actions._adjudicate(con, ticker, ex, ratio)
    if verdict["outcome"] not in RESTATABLE:
        return None
    win = [d for d, *_rest in actions._session_window(con, ticker, ex)]
    return {"kind": "splits", "ticker": ticker, "ex_date": ex, "ratio": ratio, "new": new,
            "verdict": verdict["outcome"], "break_date": verdict["break_date"],
            "window": win}


def recorded_skips(con, since: date) -> list[dict]:
    if not table_exists(con, "split_adjustments"):
        return []
    rows = con.execute(
        "SELECT s.ticker, s.ex_date, s.ratio FROM split_adjustments s "
        "JOIN universe u ON u.ticker = s.ticker AND u.liquid "
        f"WHERE s.outcome IN ({','.join('?' * len(SKIPPED_OUTCOMES))}) AND s.ex_date >= ? "
        "ORDER BY s.ex_date, s.ticker", [*SKIPPED_OUTCOMES, since]).fetchall()
    found = (split_candidate(con, t, ex, float(r), new=False) for t, ex, r in rows)
    return [cand for cand in found if cand is not None]


def _source_flip(ratios: list[tuple[date, float | None]], ratio: float,
                 window: set[date]) -> date | None:
    """The window bar whose predecessor sits at stored/source = `ratio` while it
    and the next POST_BREAK_SESSIONS bars sit at 1. Only these bars are read: a
    newer bar can still be a same-night provisional one that differs from the
    settled source (QBTX and SMU on 2026-10-22: their 10-21 closes)."""
    def at(k: int, factor: float) -> bool:
        return ratios[k][1] is not None and _at(ratios[k][1], factor)

    for k in range(1, len(ratios)):
        after = range(k, min(k + POST_BREAK_SESSIONS, len(ratios)))
        if ratios[k][0] in window and at(k - 1, ratio) and all(at(j, 1.0) for j in after):
            return ratios[k][0]
    return None


def split_evidence(con, cand: dict, source: dict[date, float]) -> dict:
    """Classify every stored bar against the source's current, restated history.

    The break is the reconciler's when it found one, else (a real move on the
    break day) the first window bar from which every stored bar equals the source.
    """
    stored = _closes(con, cand["ticker"])
    ratios = [(d, c / source[d] if d in source else None) for d, c in stored]
    brk = cand["break_date"]
    if brk is None:
        brk = _source_flip(ratios, cand["ratio"], set(cand["window"]))
    report = {"proven": False, "break_date": str(brk) if brk else None}
    if brk is None:
        return {**report, "reason": "no break where the source flips to the stored scale"}
    pre = [(d, r) for d, r in ratios if d < brk]
    post = [(d, r) for d, r in ratios if d >= brk][:POST_BREAK_SESSIONS]
    old = [d for d, r in pre if r is not None and _at(r, cand["ratio"])]
    kept = [d for d, r in pre if r is not None and _at(r, 1.0)]
    other = [str(d) for d, r in pre if r is None or not (_at(r, cand["ratio"]) or _at(r, 1.0))]
    post_off = [str(d) for d, r in post if r is None or not _at(r, 1.0)]
    proven = len(old) >= MIN_EVIDENCE_BARS and len(post) >= MIN_EVIDENCE_BARS \
        and not other and not post_off
    return {**report, "proven": proven, "break": brk, "keep": kept,
            "pre_stored": len(pre), "pre_old_scale": len(old),
            "pre_new_scale": [str(d) for d in kept], "pre_unproven": other[:20],
            "post_compared": len(post), "post_off": post_off[:20]}


def apply_split(con, cand: dict, evidence: dict) -> int:
    if not evidence["proven"]:
        # An empty source answer is not evidence either way: recording the split as
        # a mismatch would keep every later run from planning it, so it stays
        # unrecorded and the next run asks again.
        if cand["new"] and not evidence.get("source_unavailable"):
            actions._mark(con, cand["ticker"], cand["ex_date"], cand["ratio"],
                          {"outcome": MISMATCH, "observed": None, "break_date": None})
            _audit(con, f"split_{MISMATCH}", {
                "ticker": cand["ticker"], "ex_date": cand["ex_date"],
                "ratio": cand["ratio"], **_public(evidence)})
        return 0
    n = actions._restate(con, cand["ticker"], cand["ex_date"], cand["ratio"],
                         evidence["break"], keep=evidence["keep"])
    actions._resolve_split_quarantine(con, cand["ticker"], cand["ex_date"])
    _audit(con, "split_restated_with_source_evidence", {
        "ticker": cand["ticker"], "ex_date": cand["ex_date"], "ratio": cand["ratio"],
        "rows_restated": n, "replaces_outcome": None if cand["new"] else cand["verdict"],
        **_public(evidence)})
    return n


def _source_scale(con, ticker: str, splits: list[tuple[date, float]],
                  history: dict[date, float]) -> list[date] | None:
    """The stored bars already on the new scale, when the source's current history proves the
    scale of EVERY stored bar: its older bars differ by exactly the splits still to come.
    None when it does not (a split the source has recorded but not restated yet, say). A
    same-night bar no later night settled may differ; the caller stores its settled values."""
    old, new = 0, []
    for day, close, provisional in con.execute(
            f"SELECT date, close, {never_settled_sql()} FROM prices WHERE ticker=? AND close>0 "
            "ORDER BY date", [ticker]).fetchall():
        due = math.prod(ratio for ex, ratio in splits if day < ex)
        seen = close / history[day] if day in history else 0.0
        if due != 1 and _at(seen, due):
            old += 1
        elif _at(seen, 1.0):
            new += [day] if due != 1 else []
        elif not provisional:
            return None
    return new if old >= MIN_EVIDENCE_BARS else None


class _Unsettled(Exception):
    pass


def admit_with_splits(con, ticker: str, frame, start: date, splits: list[tuple[date, float]],
                      history: dict[date, float]) -> bool:
    """Admit refused bars of a name a book is exposed to together with its recorded splits,
    or keep both out.

    A new-scale price beside old-scale shares marks the book wrong by the split ratio, and a
    run that dies between the two leaves a series that no longer shows the split. Until every
    split is settled the book keeps its last admitted close, on the scale of its shares. The
    source's own restated history settles a split whatever the market did that day, and `frame`
    then enters from its first bar; without that proof only the bars from `start` do, and the
    reconciler's close-to-close rule must settle the split.
    """
    try:
        with db.transaction(con):
            keep = _source_scale(con, ticker, splits, history)
            for ex, ratio in splits if keep is not None else ():
                rows = actions._restate(con, ticker, ex, ratio, ex, keep=keep)
                actions._resolve_split_quarantine(con, ticker, ex)
                _audit(con, "split_restated_with_source_evidence", {
                    "ticker": ticker, "ex_date": ex, "ratio": ratio, "rows_restated": rows})
            newest = max(day for day, _close in _closes(con, ticker))
            # Shared bars first, so the new ones meet the source's own values. A bar the source
            # left blank is refused on its own; none admitted means the scale was refused.
            for part in ((frame[frame.date <= newest].copy(), frame.copy()) if keep is not None
                         else (frame[frame.date >= start].copy(),)):
                if not db.upsert_prices(con, part):
                    raise _Unsettled("the source's bars still do not join the stored ones")
            for ex, ratio in splits if keep is None else ():
                outcome, _rows, _todo = actions.decide_split(con, ticker, ex, ratio)
                if outcome.startswith("skipped") and outcome != "skipped_ambiguous":
                    raise _Unsettled(f"split {ratio:g}:1 ex {ex} is {outcome}")
        return True
    except (_Unsettled, ValueError) as exc:
        log.warning(f"[recheck] {ticker} stays at its last admitted close: {exc}")
        return False


def _public(evidence: dict) -> dict:
    return {k: v for k, v in evidence.items() if k not in ("break", "keep")}


# --------------------------------------------------------------------------- unrecorded
def unrecorded_breaks(con) -> list[dict]:
    from tools.invariants import market_data, registry

    ctx = registry.Context(con=con, snapshot_as_of=datetime.now(timezone.utc),
                           engine_root=Path("."))
    _facts, found = market_data.split_recorded_vs_restated(ctx)
    return [{"ticker": item["subject"].split(" ")[0], "date": item["detail"]["date"],
             "ratio": item["detail"]["ratio"]} for item in found]


def _unadjudicated(con, tickers: list[str]) -> list[tuple[str, date, float]]:
    if not tickers:
        return []
    return [(t, ex, float(r)) for t, ex, r in con.execute(
        "SELECT c.ticker, c.ex_date, c.value FROM corporate_actions c "
        "LEFT JOIN split_adjustments s ON s.ticker = c.ticker AND s.ex_date = c.ex_date "
        "WHERE c.kind = 'split' AND s.ticker IS NULL "
        "AND c.ex_date <= (SELECT MAX(date) FROM prices) AND c.ticker IN "
        f"({','.join('?' * len(tickers))}) ORDER BY c.ex_date, c.ticker", tickers).fetchall()]


def record_unrecorded(db_path: Path, names: list[str], *, apply: bool, since: date,
                      fetch_actions) -> tuple[dict, list[dict], dict[str, str]]:
    """Record the flagged names' splits; return (report, split candidates, the
    per-name actions fetch outcome)."""
    found: dict[str, list[dict]] = {name: [] for name in names}
    fetch: dict[str, str] = {}
    if apply and names:
        meta = Path(tempfile.mkdtemp(prefix="repair-integrity-")) / "_meta.json"
        actions.run_connection_narrowed(
            {"mode": "incremental", "tickers": ",".join(names), "top_n": 0,
             "rolling_slices": 0, "resume": False}, db_path=db_path, meta_path=meta)
    con = db.connect(db_path, read_only=not apply)
    try:
        if apply:
            pending = _unadjudicated(con, names)
            fetch = {name: status for name, status in con.execute(
                "SELECT ticker, arg_max(status, attempted_at) FROM actions_fetch_log "
                f"WHERE ticker IN ({','.join('?' * len(names))}) GROUP BY ticker",
                names).fetchall()} if names else {}
        else:
            pending = []
            for name in names:
                # A failed or empty answer is said so: a dry-run that silently
                # lists no split for a name (IESC, RUSHA on 2026-10-21 11:45) under-
                # reports what --apply, which asks again, will restate.
                answer = fetch_actions(_yf(con, name))
                rows = actions._rows_from_actions(name, answer)
                fetch[name] = ("failed" if answer is None else
                               "empty" if not rows else "ok")
                pending += [(name, row["ex_date"], row["value"]) for row in rows
                            if row["kind"] == "split" and row["ex_date"] >= since
                            and not con.execute(
                                "SELECT 1 FROM split_adjustments WHERE ticker = ? "
                                "AND ex_date = ?", [name, row["ex_date"]]).fetchone()]
        cands = []
        for ticker, ex, ratio in pending:
            cand = split_candidate(con, ticker, ex, ratio, new=True)
            item = {"ex_date": ex.isoformat(), "ratio": ratio}
            if cand is not None:
                cands.append(cand)
                item["verdict"] = cand["verdict"]
            elif apply:
                item["outcome"] = actions.decide_split(con, ticker, ex, ratio)[0]
            else:
                item["verdict"] = actions._adjudicate(con, ticker, ex, ratio)["outcome"]
            found[ticker].append(item)
    finally:
        con.close()
    return found, cands, fetch


# --------------------------------------------------------------------------- driver
def planned_rows(cand: dict, evidence: dict) -> int:
    """Rows --apply changes for this candidate: the proven island dates, or every
    old-scale bar before the break (`_restate` keeps the already-restated ones)."""
    if not evidence["proven"]:
        return 0
    return len(evidence["dates"]) if cand["kind"] == "double" else evidence["pre_old_scale"]


def _action(cand: dict, evidence: dict) -> str:
    if cand["kind"] == "double":
        return "restore" if evidence["proven"] else "none"
    if evidence["proven"]:
        return "restate"
    return (f"record_{MISMATCH}" if cand["new"] and not evidence.get("source_unavailable")
            else "none")


def _item(cand: dict, evidence: dict, rows: int) -> dict:
    """`reconciler_verdict` is what the reconciler alone says (the input this step
    overrides with source evidence); `action` and `rows_planned` are what --apply
    does; `rows_changed` is what it did (always 0 in a dry-run)."""
    keep = ("ticker", "ex_date", "ratio", "break_date", "dates", "new")
    out = {k: (str(v) if isinstance(v, date) else v) for k, v in cand.items() if k in keep}
    if "dates" in out:
        out["dates"] = [str(d) for d in out["dates"]]
    if "verdict" in cand:
        out["reconciler_verdict"] = cand["verdict"]
    return {**out, "evidence": _public(evidence), "action": _action(cand, evidence),
            "rows_planned": planned_rows(cand, evidence), "rows_changed": rows}


class RepairRefused(ValueError):
    """The request names something the store does not know; nothing was written."""


def run(db_path: Path, *, apply: bool, steps: tuple[str, ...] = STEPS,
        since: date = DEFAULT_SINCE, today: date | None = None,
        source=source_closes, fetch_actions=actions._fetch_actions,
        breaks=None, names: tuple[str, ...] = ()) -> dict:
    today = today or datetime.now(timezone.utc).date()
    report: dict = {"db": Path(db_path).name, "apply": apply, "since": since.isoformat(),
                    "steps": list(steps)}
    named = sorted({name.strip().upper() for name in names})
    con = db.connect(db_path, read_only=True)
    try:
        # A typo would otherwise have the actions fetch write a split row for a
        # name the store has never held.
        known = {t for (t,) in con.execute(
            "SELECT ticker FROM universe WHERE ticker IN "
            f"({','.join('?' * len(named))})", named).fetchall()} if named else set()
        if set(named) - known:
            raise RepairRefused(
                f"--names not in the universe: {', '.join(sorted(set(named) - known))}")
        breaks = (breaks or unrecorded_breaks)(con) if "unrecorded" in steps else []
        double = double_candidates(con, since) if "double" in steps else []
    finally:
        con.close()
    names = sorted({b["ticker"] for b in breaks} | set(named))
    if "unrecorded" in steps:
        report["unrecorded"] = {"breaks": breaks, "named": named}

    new_splits: list[dict] = []
    if "unrecorded" in steps:
        report["unrecorded"]["splits"], new_splits, report["unrecorded"]["fetch"] = \
            record_unrecorded(db_path, names, apply=apply, since=since,
                              fetch_actions=fetch_actions)

    con = db.connect(db_path, read_only=True)
    try:
        splits = recorded_skips(con, since) if "splits" in steps else []
        splits += new_splits if "splits" in steps else []
        evidence = {}
        for cand in (*double, *splits):
            start = cand["window"][0] if cand["kind"] == "double" else None
            history = source(_yf(con, cand["ticker"]), cand["ticker"], start)
            if not history:
                time.sleep(SOURCE_RETRY_S)
                history = source(_yf(con, cand["ticker"]), cand["ticker"], start)
            check = double_evidence if cand["kind"] == "double" else split_evidence
            # A source that answers nothing is not evidence either way: said so, so a
            # dry-run never reads as "no break" when the history was unavailable
            # (QBTX, SMU on 2026-10-22 05:2x; IESC, RUSHA actions on 10-21).
            evidence[id(cand)] = check(con, cand, history) if history else {
                "proven": False, "dates": [], "source_unavailable": True,
                "reason": "the source returned no history"}
    finally:
        con.close()

    con = db.connect(db_path, read_only=not apply)
    try:
        for name, cands, apply_one in (("double", double, apply_double),
                                       ("splits", splits, apply_split)):
            if name in steps:
                report[name] = [_item(c, evidence[id(c)], apply_one(con, c, evidence[id(c)])
                                      if apply else 0) for c in cands]
    finally:
        con.close()

    # Last, so a re-fetched bar meets a series already on one basis (a bar the
    # source has since restated would otherwise be held as basis_unverified).
    if "stale" in steps:
        report["stale"] = collect.settle_stale_provisional(
            db_path, today=today, lookback_days=(today - since).days, dry_run=not apply)
    report["summary"] = _summary(report)
    return report


def _summary(report: dict) -> dict:
    """Totals per step. In a dry-run every `changed` is 0 by design; `planned` is
    what --apply would change (stale: bars the source has for the wanted keys,
    which admission may still hold back)."""
    out = {"mode": "apply" if report["apply"] else "dry-run"}
    for name in ("double", "splits"):
        if name in report:
            out[name] = {"candidates": len(report[name]),
                         "proven": sum(i["evidence"]["proven"] for i in report[name]),
                         "source_unavailable": sorted(
                             i["ticker"] for i in report[name]
                             if i["evidence"].get("source_unavailable")),
                         "rows_planned": sum(i["rows_planned"] for i in report[name]),
                         "rows_changed": sum(i["rows_changed"] for i in report[name])}
    if "unrecorded" in report:
        fetch = report["unrecorded"].get("fetch", {})
        out["unrecorded"] = {"names": len(fetch), "fetch_failed": sorted(
            name for name, status in fetch.items() if status == "failed")}
    if "stale" in report:
        out["stale"] = {"keys": report["stale"]["stale"],
                        "rows_planned": report["stale"]["source_bars"],
                        "rows_changed": report["stale"]["refetched"],
                        "retired": report["stale"]["retired"]}
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", default=str(db.DEFAULT_DB))
    ap.add_argument("--apply", action="store_true", help="write (default: dry-run)")
    ap.add_argument("--steps", default=",".join(STEPS),
                    help=f"comma list from {','.join(STEPS)}")
    ap.add_argument("--since", type=date.fromisoformat, default=DEFAULT_SINCE,
                    help="earliest bar date / ex-date the steps consider")
    ap.add_argument("--names", default="",
                    help="comma list of tickers the unrecorded step also asks about")
    ap.add_argument("--report", type=Path, help="also write the JSON report here")
    args = ap.parse_args()
    steps = tuple(s for s in args.steps.split(",") if s)
    if set(steps) - set(STEPS):
        ap.error(f"unknown steps: {sorted(set(steps) - set(STEPS))}")
    names = tuple(n.strip() for n in args.names.split(",") if n.strip())
    if names and "unrecorded" not in steps:
        ap.error("--names needs the unrecorded step")
    try:
        report = run(Path(args.db), apply=args.apply, steps=steps, since=args.since,
                     names=names)
    except RepairRefused as exc:
        ap.error(str(exc))
    text = json.dumps(report, indent=1, sort_keys=True, default=str)
    if args.report:
        write_text_atomic(args.report, text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

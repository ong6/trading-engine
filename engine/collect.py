#!/usr/bin/env python
"""Collect EOD bars from yfinance into DuckDB.

Four modes:
  --bootstrap-floor  fetch ~90d for every active name, then compute the
                     liquidity floor from our own stored prices.
  --backfill         fetch max history for liquid names not yet backfilled
                     (resumable via universe.backfill_done + jobs table).
  --refresh-liquid   WEEKLY: re-pull ~90d for active names currently NOT liquid,
                     recompute `universe.liquid` for everyone from the trailing
                     63-session median dollar volume (same floor as bootstrap),
                     admit newly qualifying names, drain every pending liquid
                     max-history backfill via --backfill's resumable path, and
                     demote names that no longer qualify — flag only, never a
                     row. `--dry-run` reports.
  (default)          incremental daily pull of the last few sessions for active
                     liquid names, gated on the NYSE trading calendar.

`liquid` is owned HERE (not universe.py): universe.py mirrors the Nasdaq symbol
directory — membership and `active` — and never looks at a price; the liquidity
floor is a statement about OUR stored bars, and both consumers of the flag
(--backfill, incremental) live in this file. Until 2026-09-02 the flag was
written exactly once, by --bootstrap-floor on 2026-07-16: 336 names added since
sat at liquid=FALSE forever and every universe_snapshot row repeated the 07-16
verdict — the forward record could never admit a newly liquid name (inverse
survivorship). --refresh-liquid is the fix.

Guardrails: never fabricate a bar (NaN closes are dropped upstream), polite
pulls (batched, sleeps, one backoff retry), only yfinance + nasdaqtrader.com.
"""

from __future__ import annotations

import argparse
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import duckdb
import pandas as pd
import yfinance as yf
from yfinance.exceptions import YFPricesMissingError

from engine import liquid_history
from engine.lib import db
from engine.lib import resources as rsc
from engine.lib.log import get_logger
from engine.lib.settings import META_PATH, REPO_ROOT
from sim import nyse

log = get_logger("collect")

_YF_FIELDS = {"Open": "open", "High": "high", "Low": "low", "Close": "close", "Volume": "volume"}

# The liquidity floor. ONE rule, used by --bootstrap-floor (2026-07-16),
# --refresh-liquid, and mirrored by farm/backtest/hist_screen.py's `prices`
# membership (LIQ_MIN_CLOSE / LIQ_MIN_MDV / LIQ_BARS there — keep in sync):
# last close >= $3 and median(close * volume) >= $5M over the trailing window.
# Bootstrap's window was "the ~90 calendar days we had", i.e. ~63 sessions;
# the refresh pins it to the last LIQ_BARS sessions present in `prices`.
LIQ_MIN_CLOSE = 3.0
LIQ_MIN_MDV = 5_000_000.0
LIQ_BARS = 63
# ...and a bar inside the newest LIQ_FRESH_SESSIONS sessions: a name more than
# three sessions stale (the `stale_tickers` rule in write_meta) has stopped
# receiving bars and cannot stay liquid on the old ones still in the window.
LIQ_FRESH_SESSIONS = 4

# yfinance's answers that the source HAS no bars for a name: Yahoo's own reason,
# or no reason at all ("possibly delisted; no price data found"). Either is a
# completed request with a missing outcome; an HTTP status or any other error is
# a failed request. Case-folded.
NO_DATA_REASONS = frozenset({
    "no data found, symbol may be delisted",
    "not found, no data found, symbol may be delisted",
})
# Per-name re-asks for names a batch returned nothing for (a few delisted names
# a night); past this many, or after one failed re-ask, the rest count as failed.
MAX_ABSENT_PROBES = 40
# A never-settled bar this many calendar days old or newer is asked for again.
STALE_PROVISIONAL_DAYS = 31
# Incremental basis-recovery ignores ancient historical-backfill rejects older than
# this many calendar days before the store's latest bar; --backfill owns deep history.
BASIS_RECOVERY_MAX_DAYS = 90
# Generous 2x safety floor for local free-sources.duckdb pre-filtering in
# --refresh-liquid (actual admission floor is LIQ_MIN_CLOSE=$3 / LIQ_MIN_MDV=$5M).
PREFILTER_MIN_CLOSE = 2.0
PREFILTER_MIN_MDV = 2_500_000.0
PREFILTER_MAX_STALE_DAYS = 10


# --------------------------------------------------------------------------- #
# yfinance download + parsing
# --------------------------------------------------------------------------- #
def _frame_from_sub(sub: pd.DataFrame, canon: str) -> pd.DataFrame | None:
    """Turn a single ticker's OHLCV sub-frame into our long schema."""
    sub = sub.reset_index()
    sub = sub.rename(columns={sub.columns[0]: "date"})
    out = sub.reindex(columns=["date", "Open", "High", "Low", "Close", "Volume"]).rename(columns=_YF_FIELDS)
    # yf.download aligns every ticker to the batch's union of dates. An all-null
    # OHLCV tuple is padding, not a source observation (including pre-listing dates).
    # Partially missing or otherwise invalid bars still reach the admission gate.
    out = out.dropna(subset=list(_YF_FIELDS.values()), how="all")
    out["ticker"] = canon
    out["date"] = pd.to_datetime(out["date"]).dt.date
    if out.empty:
        return None
    return out[["ticker", "date", "open", "high", "low", "close", "volume"]]


def _extract_long(raw: pd.DataFrame, yf_to_canon: dict[str, str]) -> tuple[pd.DataFrame, set[str]]:
    """Flatten a yf.download result into long form. Returns (df, set of yf
    tickers that returned observations)."""
    if raw is None or raw.empty:
        return pd.DataFrame(), set()

    frames: list[pd.DataFrame] = []
    got: set[str] = set()

    if isinstance(raw.columns, pd.MultiIndex):
        available = set(raw.columns.get_level_values(0))
        for yft, canon in yf_to_canon.items():
            if yft not in available:
                continue
            f = _frame_from_sub(raw[yft], canon)
            if f is not None:
                frames.append(f)
                got.add(yft)
    elif len(yf_to_canon) == 1:
        ((yft, canon),) = yf_to_canon.items()
        f = _frame_from_sub(raw, canon)
        if f is not None:
            frames.append(f)
            got.add(yft)

    if not frames:
        return pd.DataFrame(), got
    return pd.concat(frames, ignore_index=True), got


def _download(
    yf_tickers: list[str], *, period: str | None, start: str | None, retry_sleep: int = 30
) -> pd.DataFrame:
    """One yf.download call with a single backoff retry on exception."""
    kwargs = dict(group_by="ticker", auto_adjust=False, threads=True, progress=False)
    if period:
        kwargs["period"] = period
    if start:
        kwargs["start"] = start
    try:
        return yf.download(yf_tickers, **kwargs)
    except Exception as exc:  # noqa: BLE001 - be resilient, retry once
        log.warning(f"[collect] batch download failed ({exc}); retry in {retry_sleep}s")
        time.sleep(retry_sleep)
        try:
            return yf.download(yf_tickers, **kwargs)
        except Exception as exc2:  # noqa: BLE001
            log.warning(f"[collect] batch retry failed ({exc2}); marking batch failed")
            return pd.DataFrame()


def is_no_data(exc: BaseException) -> bool:
    """True when the source answered that it has no bars, not that it failed."""
    if not isinstance(exc, YFPricesMissingError):
        return False
    if exc.yahoo_reason is not None:
        return exc.yahoo_reason.strip().casefold() in NO_DATA_REASONS
    return "status_code" not in str(exc.debug_info)


def _probe_history(yf_ticker: str) -> pd.DataFrame:
    """One name's 5-session pull, raising the source's own error instead of logging it."""
    return yf.Ticker(yf_ticker).history(
        period="5d", interval="1d", auto_adjust=False, actions=False,
        timeout=30, raise_errors=True,
    )


def _probe_absent(yf_ticker: str, canon: str) -> tuple[str, pd.DataFrame | None]:
    """Re-ask the source about a name its batch returned nothing for.

    Returns ("data", frame) when the source has bars after all, ("no_data", None)
    when it says it has none, and ("failed", None) for anything else, including
    an empty answer with no reason (ambiguous, never counted as an absence).
    """
    try:
        raw = _probe_history(yf_ticker)
    except Exception as exc:  # noqa: BLE001 - classify, never raise mid-collection
        return ("no_data" if is_no_data(exc) else "failed"), None
    frame = _frame_from_sub(raw, canon) if raw is not None and not raw.empty else None
    return ("data", frame) if frame is not None else ("failed", None)


def _batches(seq: list, size: int):
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _limited(rows: list[tuple], limit: int | None) -> list[tuple]:
    """Apply a CLI limit without making zero mean "unlimited"."""
    if limit is None:
        return rows
    if limit < 0:
        raise ValueError("limit must be non-negative")
    return rows[:limit]


def _universe_map(
    db_path: str | Path,
    where: str,
    limit: int | None,
) -> dict[str, str]:
    """Resolve a yfinance-to-canonical map under one short read lease."""
    con = db.connect(db_path, read_only=True)
    try:
        rows = con.execute(
            f"SELECT ticker, yf_ticker FROM universe WHERE {where} ORDER BY ticker"
        ).fetchall()
    finally:
        con.close()
    return {yft: ticker for ticker, yft in _limited(rows, limit)}


def _upsert_batch(db_path: str | Path, frame: pd.DataFrame) -> int:
    """Persist one completed network batch under a bounded writer lease.

    A stored bar the batch rewrites by a split-sized ratio is recorded first
    (engine.actions: the nightly actions fetch then asks about that name and the
    reconciler back-adjusts through its audited path), in the same transaction.
    """
    if frame is None or frame.empty:
        return 0
    con = db.connect(db_path)
    try:
        with db.transaction(con):
            return db.upsert_prices(con, frame)
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# jobs bookkeeping (backfill resumability)
# --------------------------------------------------------------------------- #
def _start_job(con, kind: str, params: str, total: int) -> int:
    nid = con.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM jobs").fetchone()[0]
    now = datetime.now(timezone.utc)
    con.execute(
        "INSERT INTO jobs (id, kind, params, state, progress, created_at, updated_at) "
        "VALUES (?, ?, ?, 'running', ?, ?, ?)",
        [nid, kind, params, f"0/{total}", now, now],
    )
    return nid


def _update_job(con, jid: int, progress: str, state: str = "running") -> None:
    con.execute(
        "UPDATE jobs SET progress = ?, state = ?, updated_at = ? WHERE id = ?",
        [progress, state, datetime.now(timezone.utc), jid],
    )


# --------------------------------------------------------------------------- #
# modes
# --------------------------------------------------------------------------- #
def mode_bootstrap_floor(db_path: str | Path, limit: int | None) -> tuple[int, int]:
    """Fetch ~90d for active names, then set universe.liquid from our own data.
    Returns (requested, failed). DuckDB is not retained during HTTP or sleeps."""
    yf_to_canon = _universe_map(db_path, "active = TRUE", limit)
    all_yf = list(yf_to_canon)
    start = (datetime.now(timezone.utc).date() - timedelta(days=90)).isoformat()

    got_all: set[str] = set()
    for batch in _batches(all_yf, 200):
        sub_map = {y: yf_to_canon[y] for y in batch}
        raw = _download(batch, period=None, start=start)
        df, got = _extract_long(raw, sub_map)
        n = _upsert_batch(db_path, df)
        got -= {y for y, canon in sub_map.items() if canon in df.attrs.get("rejected_tickers", set())}
        got_all |= got
        log.info(f"[bootstrap] batch {len(batch)} tickers -> {n} rows ({len(got)} with data)")
        time.sleep(2)

    # Compute and apply the liquidity floor atomically after all network work.
    con = db.connect(db_path)
    try:
        with db.transaction(con):
            con.execute(
                """
                CREATE OR REPLACE TEMP TABLE _liq AS
                SELECT ticker,
                       arg_max(close, date)    AS last_close,
                       median(close * volume)  AS med_dollar_vol
                FROM prices GROUP BY ticker
                """
            )
            con.execute("UPDATE universe SET liquid = FALSE")
            con.execute(
                """
                UPDATE universe u SET liquid = TRUE
                FROM _liq l
                WHERE u.ticker = l.ticker
                  AND l.last_close >= ?
                  AND l.med_dollar_vol >= ?
                """,
                [LIQ_MIN_CLOSE, LIQ_MIN_MDV],
            )
            active = con.execute(
                "SELECT COUNT(*) FROM universe WHERE active = TRUE"
            ).fetchone()[0]
            priced = con.execute(
                "SELECT COUNT(DISTINCT ticker) FROM prices"
            ).fetchone()[0]
            liquid = con.execute(
                "SELECT COUNT(*) FROM universe WHERE liquid = TRUE"
            ).fetchone()[0]
    finally:
        con.close()
    failed = len(all_yf) - len(got_all)
    log.info(f"[bootstrap] active={active} priced={priced} liquid={liquid} failed={failed}")
    return len(all_yf), failed


def mode_backfill(db_path: str | Path, limit: int | None) -> tuple[int, int]:
    """Max-history backfill for liquid, not-yet-done names. Resumable: the
    WHERE backfill_done = FALSE query IS the resume mechanism. Each completed
    batch checkpoints prices, ticker state, and job progress transactionally."""
    yf_to_canon = _universe_map(db_path, "liquid = TRUE AND backfill_done = FALSE", limit)
    yf_to_canon, suppressed = liquid_history.exclude_absences(db_path, yf_to_canon, mode="backfill")
    if suppressed:
        log.info(f"[backfill] no-history cooldown: {' '.join(suppressed)}")
    all_yf = list(yf_to_canon)
    total = len(all_yf)
    if total == 0:
        log.info("[backfill] nothing pending")
        return 0, 0

    con = db.connect(db_path)
    try:
        jid = _start_job(con, "backfill", f"limit={limit}", total)
    finally:
        con.close()
    n_done = 0
    got_all: set[str] = set()
    no_data: dict[str, str] = {}
    failures: dict[str, str] = {}
    probes_left = MAX_ABSENT_PROBES

    for batch in _batches(all_yf, 50):
        sub_map = {y: yf_to_canon[y] for y in batch}
        raw = _download(batch, period="max", start=None)
        df, got = _extract_long(raw, sub_map)
        df, got, absent, errors, probes_left = _weekly_absent(
            df, got, sub_map, probes_left,
        )
        no_data.update(absent)
        failures.update(errors)
        n_done += len(batch)
        con = db.connect(db_path)
        try:
            with db.transaction(con):
                n = db.upsert_prices(con, df)
                got -= {y for y, canon in sub_map.items() if canon in df.attrs.get("rejected_tickers", set())}
                failures.update({sub_map[y]: "price_admission" for y in sub_map
                                 if sub_map[y] in df.attrs.get("rejected_tickers", set())})
                if got:
                    done_canon = [sub_map[y] for y in got]
                    con.executemany(
                        "UPDATE universe SET backfill_done = TRUE WHERE ticker = ?",
                        [[c] for c in done_canon],
                    )
                state = "done" if n_done == total else "running"
                _update_job(con, jid, f"{n_done}/{total}", state=state)
                liquid_history.record(con, jid, with_data={yf_to_canon[y] for y in got_all | got},
                                      no_data=no_data, failed=failures)
        finally:
            con.close()
        got_all |= got
        log.info(
            f"[backfill] batch {len(batch)} -> {n} rows ({len(got)} done); progress {n_done}/{total}"
        )
        time.sleep(2)

    failed = total - len(got_all) - len(no_data)
    log.info(f"[backfill] processed={total} with_data={len(got_all)} failed={failed} no_data={len(no_data)}")
    _log_weekly_outcomes("backfill", no_data, failures)
    return total, failed


def _weekly_absent(df, got, mapping, probes_left, *, start=None):
    """Resolve only missing batch names, with paced, bounded max-history re-asks."""
    absent, errors, found = {}, {}, []
    for yft, canon in mapping.items():
        if yft in got:
            continue
        if probes_left <= 0:
            errors[canon] = "probe_limit"
            continue
        probes_left -= 1
        time.sleep(1)
        reason, response = liquid_history.probe(yft)
        if reason == "no_data":
            absent[canon] = "no_fetchable_history"
        elif reason == "data":
            frame = _frame_from_sub(response, canon)
            if frame is not None and start is not None:
                frame = frame[frame.date >= date.fromisoformat(start)]
                if frame.empty:
                    absent[canon] = "no_recent_history"
                    continue
            if frame is not None and not frame.empty:
                got.add(yft)
                found.append(frame)
            else:
                errors[canon] = "empty_response"
        else:
            errors[canon] = reason
    if found:
        df = pd.concat([f for f in (df, *found) if not f.empty], ignore_index=True)
    return df, got, absent, errors, probes_left


def _log_weekly_outcomes(mode, no_data, failures):
    if no_data:
        for reason in sorted(set(no_data.values())):
            log.info(f"[{mode}] {reason}: {' '.join(sorted(t for t, r in no_data.items() if r == reason))}")
    for reason in sorted(set(failures.values())):
        names = sorted(t for t, r in failures.items() if r == reason)
        log.info(f"[{mode}] failed ({reason}): {' '.join(names)}")


# --------------------------------------------------------------------------- #
# liquidity refresh (weekly)
# --------------------------------------------------------------------------- #
def liquid_flags(con, as_of: date | None = None) -> pd.DataFrame:
    """Per-ticker liquidity verdict over the trailing LIQ_BARS sessions ending
    at `as_of` (default: MAX(date) in prices). Columns: ticker, last_close,
    med_dollar_vol, nbars, last_date, qualifies. Sessions are the distinct dates
    present in `prices`. A name with no bar inside the newest LIQ_FRESH_SESSIONS
    sessions does not qualify (and a name with no bars in the window has no row
    at all) — a name we stopped receiving bars for cannot stay liquid on the
    strength of old data."""
    if as_of is None:
        as_of = con.execute("SELECT MAX(date) FROM prices").fetchone()[0]
    if as_of is None:
        return pd.DataFrame(
            columns=["ticker", "last_close", "med_dollar_vol", "nbars", "qualifies"]
        )
    days = con.execute(
        "SELECT DISTINCT date FROM prices WHERE date <= ? ORDER BY date DESC LIMIT ?",
        [as_of, LIQ_BARS],
    ).fetchall()
    window_start = days[-1][0]
    fresh_from = days[min(LIQ_FRESH_SESSIONS, len(days)) - 1][0]
    df = con.execute(
        """
        SELECT ticker,
               arg_max(close, date)   AS last_close,
               median(close * volume) AS med_dollar_vol,
               COUNT(*)               AS nbars,
               MAX(date)              AS last_date
        FROM prices
        WHERE date >= ? AND date <= ?
        GROUP BY ticker
        ORDER BY ticker
        """,
        [window_start, as_of],
    ).fetch_df()
    df["qualifies"] = (
        (df["last_close"] >= LIQ_MIN_CLOSE)
        & (df["med_dollar_vol"] >= LIQ_MIN_MDV)
        & (pd.to_datetime(df["last_date"]) >= pd.Timestamp(fresh_from))
    )
    return df


def _held_tickers(con) -> set[str]:
    """Names any active league book currently holds (empty without sim tables)."""
    has = con.execute(
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'sim_positions'"
    ).fetchone()[0]
    if not has:
        return set()
    return {
        r[0]
        for r in con.execute(
            "SELECT DISTINCT p.ticker FROM sim_positions p "
            "JOIN portfolios pf ON pf.id = p.portfolio_id "
            "WHERE pf.active AND p.qty > 0"
        ).fetchall()
    }


def apply_liquid_flags(con, flags: pd.DataFrame, *, dry_run: bool) -> dict:
    """Reconcile universe.liquid with `flags`. Admits ACTIVE names that qualify;
    demotes liquid names that don't (active or not). Flag-only: no universe or
    price row is ever deleted, and universe_snapshot is untouched (universe.py
    appends the next snapshot from the refreshed flag, so the forward record
    starts moving). Names an active league book HOLDS are never demoted: the incremental
    pull only fetches active liquid names, so demoting a held name would freeze its
    mark — they are reported under `kept_held` instead."""
    qualifying = set(flags.loc[flags["qualifies"], "ticker"])
    rows = con.execute("SELECT ticker, active, liquid FROM universe").fetchall()
    held = _held_tickers(con)
    admit, demote, kept_held = [], [], []
    for tk, active, liquid in rows:
        if not liquid and active and tk in qualifying:
            admit.append(tk)
        elif liquid and tk not in qualifying:
            (kept_held if tk in held else demote).append(tk)
    admit.sort()
    demote.sort()
    kept_held.sort()
    liquid_before = sum(bool(liquid) for _tk, _active, liquid in rows)
    projected_liquid = liquid_before + len(admit) - len(demote)
    if not dry_run:
        if admit:
            con.executemany(
                "UPDATE universe SET liquid = TRUE WHERE ticker = ?", [[t] for t in admit]
            )
        if demote:
            con.executemany(
                "UPDATE universe SET liquid = FALSE WHERE ticker = ?", [[t] for t in demote]
            )
        liquid_after = con.execute("SELECT COUNT(*) FROM universe WHERE liquid = TRUE").fetchone()[
            0
        ]
        if liquid_after != projected_liquid:
            raise RuntimeError("liquidity reconciliation count mismatch")
    else:
        liquid_after = projected_liquid
    return {
        "admitted": admit,
        "demoted": demote,
        "kept_held": kept_held,
        "liquid_before": liquid_before,
        "liquid_after": int(liquid_after),
        "dry_run": dry_run,
    }


def _free_sources_db_path(db_path: str | Path) -> Path:
    """Resolve the sibling free-sources.duckdb (or explicit env override)."""
    raw = os.environ.get("TRADING_ENGINE_FREE_SOURCES_DB")
    if raw:
        candidate = Path(raw).expanduser()
        return candidate if candidate.is_absolute() else REPO_ROOT / candidate
    return Path(db_path).resolve().parent / "pit" / "free-sources.duckdb"


def _prefilter_non_liquid_with_free_sources(
    db_path: str | Path,
    yf_to_canon: dict[str, str],
    *,
    today: date | None = None,
) -> tuple[dict[str, str], int]:
    """Use fresh local free_daily_bars to drop obvious illiquid names before Yahoo pulls.

    Keeps (tickers passing generous 2x safety floor) UNION (tickers missing from
    free_daily_bars). Falls back transparently to the full map if free-sources.duckdb
    is absent, unreadable, empty, or stale.
    """
    if not yf_to_canon:
        return yf_to_canon, 0
    free_db = _free_sources_db_path(db_path)
    if not free_db.exists():
        return yf_to_canon, 0
    today = today or datetime.now(timezone.utc).date()
    fcon = None
    try:
        fcon = db.connect(free_db, read_only=True)
        has_bars = fcon.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_name='free_daily_bars'"
        ).fetchone()
        if not has_bars:
            return yf_to_canon, 0
        max_date = fcon.execute("SELECT MAX(date) FROM free_daily_bars").fetchone()[0]
        if max_date is None or (today - max_date).days > PREFILTER_MAX_STALE_DAYS:
            log.info(
                f"[refresh-liquid] free-sources prefilter skipped (max_date={max_date}, "
                f"today={today})"
            )
            return yf_to_canon, 0
        cand_df = pd.DataFrame({"ticker": list(yf_to_canon.values())})
        with db.registered_frame(fcon, "_prefilter_cand", cand_df):
            rows = fcon.execute(
                """
                WITH dates AS (
                    SELECT DISTINCT date FROM free_daily_bars ORDER BY date DESC LIMIT ?
                ),
                recent AS (
                    SELECT b.ticker, b.date, b.c, b.volume
                    FROM free_daily_bars b
                    JOIN _prefilter_cand n USING(ticker)
                    WHERE b.date >= (SELECT MIN(date) FROM dates) AND b.c > 0 AND b.volume >= 0
                    QUALIFY ROW_NUMBER() OVER (
                        PARTITION BY b.ticker, b.date
                        ORDER BY b.fetched_at DESC, b.source_sha256 DESC
                    ) = 1
                )
                SELECT ticker,
                       arg_max(c, date) AS last_close,
                       median(c * volume) AS mdv
                FROM recent
                GROUP BY ticker
                """,
                [LIQ_BARS],
            ).fetchall()
    except (duckdb.Error, OSError) as exc:
        log.warning(f"[refresh-liquid] free-sources prefilter unavailable ({exc}); using full universe")
        return yf_to_canon, 0
    finally:
        if fcon is not None:
            fcon.close()

    present = {r[0] for r in rows}
    passing = {
        r[0] for r in rows
        if r[1] is not None and r[2] is not None
        and r[1] >= PREFILTER_MIN_CLOSE and r[2] >= PREFILTER_MIN_MDV
    }
    filtered = {
        y: canon for y, canon in yf_to_canon.items()
        if canon not in present or canon in passing
    }
    skipped = len(yf_to_canon) - len(filtered)
    missing = sum(1 for canon in filtered.values() if canon not in present)
    log.info(
        f"[refresh-liquid] free-sources prefilter (as_of {max_date}): "
        f"{len(yf_to_canon)} -> {len(filtered)} candidates "
        f"(passing={len(filtered) - missing}, missing={missing}, skipped={skipped})"
    )
    return filtered, skipped


def _replace_restated_histories(db_path: str | Path, held: dict[str, str]) -> set[str]:
    """Ask once more, for the whole history, about names the admission gate refused.

    After a split the source restates everything, so a 90-day pull always disagrees with
    the older stored bars at its first session and is refused every week. The complete
    history has no such edge. The gate still decides; this only offers it a coherent
    series. Splits are asked for first: a demoted name left the nightly actions fetch, and
    without its split on record the gate has nothing to check the new scale against. A name
    any book holds or has an order in is left to actions.reconcile, which restates shares
    and prices together. Returns the provider tickers admitted.
    """
    from engine import actions

    con = db.connect(db_path, read_only=True)
    try:
        owned = actions.exposed_tickers(con)
    finally:
        con.close()
    names = {y: canon for y, canon in held.items() if canon not in owned}
    if not names:
        return set()
    action_rows, fetch_rows = [], []
    for y, canon in names.items():
        found = actions._fetch_actions(y)
        rows = actions._rows_from_actions(canon, found)
        action_rows += rows
        fetch_rows.append({"ticker": canon,
                           "n_splits": sum(r["kind"] == "split" for r in rows),
                           "n_dividends": sum(r["kind"] == "dividend" for r in rows),
                           "status": "failed" if found is None else "ok" if rows else "empty"})
        time.sleep(actions.PER_NAME_SLEEP)
    df, got = _extract_long(_download(list(names), period="max", start=None), names)
    con = db.connect(db_path)
    try:
        db.init_actions_schema(con)
        actions._write_checkpoint(con, action_rows, fetch_rows, datetime.now(timezone.utc).date())
        if df.empty:
            return set()
        with db.transaction(con):
            db.upsert_prices(con, df)
            admitted = {y for y in got if names[y] not in df.attrs["rejected_tickers"]}
            if admitted:
                # The stored series now matches the source: nothing is left to restate.
                con.executemany(
                    "UPDATE split_adjustments SET outcome='superseded_by_refetch' WHERE ticker=? "
                    "AND outcome IN ('skipped_no_bars', 'skipped_sanity')",
                    [[names[y]] for y in sorted(admitted)])
    finally:
        con.close()
    log.info(f"[refresh-liquid] whole-history retry: {len(admitted)} of {len(names)} admitted: "
             f"{' '.join(sorted(names[y] for y in admitted))}")
    return admitted


def mode_refresh_liquid(
    db_path: str | Path,
    limit: int | None,
    dry_run: bool,
) -> tuple[int, int, dict]:
    """Weekly liquidity refresh. Returns (requested, failed, summary).

    1. ~90d pull for ACTIVE names that are NOT liquid today (liquid names are
       already current from the nightly incremental; non-liquid names have had
       no bars since bootstrap, so without this step they could never qualify).
       Real bars are upserted even under --dry-run — they are market data, not
       a decision.
       A name refused for its price basis, here or in the nightly pull, is asked
       for its whole history once (_replace_restated_histories).
    2. Recompute the flag for everyone (liquid_flags) and reconcile
       (apply_liquid_flags).
    3. Every non-dry-run refresh drains the existing --backfill path. Newly
       admitted names carry backfill_done = FALSE, and any older partial
       failure remains eligible, so a later zero-admission refresh retries it.
       Skipped under --dry-run.
    """
    yf_to_canon = _universe_map(db_path, "active = TRUE AND liquid = FALSE", limit)
    yf_to_canon, suppressed = liquid_history.exclude_absences(db_path, yf_to_canon)
    yf_to_canon, prefiltered = _prefilter_non_liquid_with_free_sources(db_path, yf_to_canon)
    all_yf = list(yf_to_canon)
    start = (datetime.now(timezone.utc).date() - timedelta(days=90)).isoformat()
    got_all: set[str] = set()
    no_data: dict[str, str] = {}
    failures: dict[str, str] = {}
    probes_left = MAX_ABSENT_PROBES
    if not dry_run:
        con = db.connect(db_path)
        try:
            jid = _start_job(con, "refresh-liquid", "{}", len(all_yf))
        finally:
            con.close()
    for i, batch in enumerate(_batches(all_yf, 200), 1):
        sub_map = {y: yf_to_canon[y] for y in batch}
        raw = _download(batch, period=None, start=start)
        df, got = _extract_long(raw, sub_map)
        df, got, absent, errors, probes_left = _weekly_absent(
            df, got, sub_map, probes_left, start=start,
        )
        no_data.update(absent)
        failures.update(errors)
        n = _upsert_batch(db_path, df)
        got -= {y for y, canon in sub_map.items() if canon in df.attrs.get("rejected_tickers", set())}
        failures.update({sub_map[y]: "price_admission" for y in sub_map
                         if sub_map[y] in df.attrs.get("rejected_tickers", set())})
        got_all |= got
        log.info(
            f"[refresh-liquid] candidates batch {i} ({len(batch)} tickers) -> {n} rows ({len(got)} with data)"
        )
        time.sleep(2)
    refused = {y: yf_to_canon[y] for y in all_yf if failures.get(yf_to_canon[y]) == "price_admission"}
    stale = _universe_map(db_path, "active = TRUE AND liquid = TRUE", None)
    con = db.connect(db_path, read_only=True)
    try:
        waiting = basis_recovery_starts(con, list(stale.values()))
    finally:
        con.close()
    recovered = set() if dry_run else _replace_restated_histories(
        db_path, {**refused, **{y: c for y, c in stale.items() if c in waiting}})
    got_all |= recovered & refused.keys()
    for y in recovered & refused.keys():
        del failures[yf_to_canon[y]]
    failed = len(all_yf) - len(got_all) - len(no_data)
    _log_weekly_outcomes("refresh-liquid", no_data, failures)
    if not dry_run:
        con = db.connect(db_path)
        try:
            with db.transaction(con):
                liquid_history.record(con, jid, with_data={yf_to_canon[y] for y in got_all},
                                      no_data=no_data, failed=failures)
                _update_job(con, jid, f"{len(all_yf)}/{len(all_yf)}", state="done")
        finally:
            con.close()

    con = db.connect(db_path, read_only=dry_run)
    try:
        if dry_run:
            flags = liquid_flags(con)
            summary = apply_liquid_flags(con, flags, dry_run=True)
        else:
            with db.transaction(con):
                flags = liquid_flags(con)
                summary = apply_liquid_flags(con, flags, dry_run=False)
        summary.update(
            {
                "as_of": str(con.execute("SELECT MAX(date) FROM prices").fetchone()[0]),
                "candidates_pulled": len(all_yf),
                "candidates_failed": failed,
                "candidates_no_data": len(no_data),
                "candidates_suppressed": len(suppressed),
                "candidates_prefiltered": prefiltered,
                "rule": f"last_close >= {LIQ_MIN_CLOSE:g} AND median(close*volume) >= "
                f"{LIQ_MIN_MDV:g} over trailing {LIQ_BARS} sessions",
            }
        )
    finally:
        con.close()
    tag = "DRY-RUN would" if dry_run else "did"
    log.info(
        f"[refresh-liquid] {tag} admit={len(summary['admitted'])} "
        f"demote={len(summary['demoted'])} kept_held={len(summary['kept_held'])} "
        f"liquid_after={summary['liquid_after']} (as_of {summary['as_of']})"
    )
    for key in ("admitted", "demoted", "kept_held"):
        if summary[key]:
            log.info(f"[refresh-liquid]   {key}: {' '.join(summary[key])}")

    if not dry_run:
        log.info("[refresh-liquid] draining pending liquid backfills (max history)")
        bf_total, bf_failed = mode_backfill(db_path, None)
        summary["backfill"] = {"processed": bf_total, "failed": bf_failed}
    return len(all_yf), failed, summary


def _is_trading_day(day: date) -> bool:
    import pandas_market_calendars as mcal

    calendar = mcal.get_calendar("NYSE")
    sched = calendar.schedule(start_date=day.isoformat(), end_date=day.isoformat())
    return not sched.empty


def _last_session_missing(db_path: str | Path, day: date) -> bool:
    """The store is one session short on a day without one, such as 25 December when the
    source left the 24 December closes blank that night. The holiday's nightly is the last
    run that can still step the books in order; the next one meets two new sessions."""
    con = db.connect(db_path, read_only=True)
    try:
        last = db.latest_operational_market_date(con)
    finally:
        con.close()
    return last is not None and nyse.next_session(last) < day


def basis_recovery_starts(con, tickers: list[str]) -> dict[str, date]:
    """History bounds for unresolved basis rejects, including twenty prior stored sessions.

    A later accepted fetch (or an applied split restatement covering pre-ex dates)
    supersedes a hold for that key. Rejects older than BASIS_RECOVERY_MAX_DAYS
    before the store's latest bar belong to --backfill, not nightly incremental.
    When an unapplied split sits inside the held range, recovery starts at its ex_date, or
    at the last bar stored since: post-ex bars enter and actions.reconcile restates the
    older ones. Reaching further back would mix restated bars into a stored history that
    begins earlier, which the gate refuses. Selecting context grants no admission: the
    returned source history still goes through db.upsert_prices.
    """
    if not tickers or not con.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name='price_observation_rejects'"
    ).fetchone():
        return {}
    tables = {
        r[0] for r in con.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_name IN ('corporate_actions', 'split_adjustments')"
        ).fetchall()
    }
    store_latest = con.execute("SELECT MAX(date) FROM prices").fetchone()[0]
    date_filter = ""
    params: list[object] = []
    if store_latest is not None:
        date_filter = " AND r.date >= ?"
        params.append(store_latest - timedelta(days=BASIS_RECOVERY_MAX_DAYS))
    applied_filter = ""
    if "split_adjustments" in tables:
        applied_filter = """
          AND NOT EXISTS (
              SELECT 1 FROM split_adjustments s
              WHERE s.ticker = r.ticker AND s.outcome = 'applied'
                AND r.date < s.ex_date AND s.applied_at >= r.recorded_at
          )"""
    with db.registered_frame(con, "_recovery_names", pd.DataFrame({"ticker": tickers})):
        rows = con.execute(f"""
            WITH held AS (
                SELECT r.ticker, MIN(r.date) AS first_day, MAX(r.date) AS last_day
                FROM price_observation_rejects r JOIN _recovery_names n USING(ticker)
                LEFT JOIN prices p ON p.ticker=r.ticker AND p.date=r.date
                WHERE r.reason='basis_unverified' AND r.interval='1d'
                  AND (p.ticker IS NULL OR p.fetched_at IS NULL OR p.fetched_at < r.recorded_at)
                  {date_filter}
                  {applied_filter}
                GROUP BY r.ticker),
            prior AS (
                SELECT p.ticker, p.date FROM prices p JOIN held h USING(ticker)
                WHERE p.date < h.first_day
                QUALIFY ROW_NUMBER() OVER (PARTITION BY p.ticker ORDER BY p.date DESC) <= 20)
            SELECT h.ticker, h.first_day, h.last_day, COALESCE(MIN(p.date), h.first_day)
            FROM held h LEFT JOIN prior p USING(ticker)
            GROUP BY h.ticker, h.first_day, h.last_day
        """, params).fetchall()
    if not rows:
        return {}
    starts = {tk: start_day for tk, _first, _last, start_day in rows}
    if "corporate_actions" in tables:
        held_df = pd.DataFrame(
            [(tk, first, last) for tk, first, last, _s in rows],
            columns=["ticker", "first_day", "last_day"],
        )
        split_join = (
            "LEFT JOIN split_adjustments s ON s.ticker = c.ticker AND s.ex_date = c.ex_date "
            "WHERE c.kind = 'split' AND (s.outcome IS NULL "
            "OR s.outcome IN ('skipped_no_bars', 'skipped_sanity'))"
            if "split_adjustments" in tables
            else "WHERE c.kind = 'split'"
        )
        with db.registered_frame(con, "_recovery_held", held_df):
            for tk, ex_date, last_stored in con.execute(f"""
                SELECT c.ticker, MIN(c.ex_date),
                       (SELECT MAX(p.date) FROM prices p WHERE p.ticker = c.ticker)
                FROM corporate_actions c
                JOIN _recovery_held h USING(ticker)
                {split_join}
                  AND c.ex_date BETWEEN h.first_day AND h.last_day
                GROUP BY c.ticker
            """).fetchall():
                # Bars already stored since the split are on the new scale: continue from
                # the last one, which also re-checks that scale.
                starts[tk] = max(ex_date, last_stored) if last_stored else ex_date
    return starts


def outage_start(con, today: date) -> date | None:
    """The newest qualified session when it is further back than a five-day frame can reach.

    That frame covers the store's newest session and the four after it. After a longer
    outage the sessions in between would never be asked for again.
    """
    last = db.latest_operational_market_date(con)
    if last is None:
        return None
    day = last
    for _ in range(4):
        day = nyse.next_session(day)
    return last if nyse.next_session(day) <= today else None


def mode_incremental(
    db_path: str | Path,
    force: bool,
    limit: int | None = None,
) -> tuple[int, int]:
    """Daily pull of active liquid names, no DuckDB handle retained during HTTP or sleeps.

    Returns (requested, failed). A name its batch returned nothing for is asked
    again on its own: if the source says it has no bars (delisted), the request
    completed with a missing outcome and is not a failure. A batch that returned
    nothing at all is a failed call, so its names are failures, not absences.
    """
    today = datetime.now(timezone.utc).date()
    if not force and not _is_trading_day(today) and not _last_session_missing(db_path, today):
        log.warning(
            f"[incremental] {today} is not an NYSE trading day; skipping (use --force to override)"
        )
        return 0, 0

    yf_to_canon = _universe_map(db_path, "active = TRUE AND liquid = TRUE", limit)
    all_yf = list(yf_to_canon)
    con = db.connect(db_path, read_only=True)
    try:
        recovery = basis_recovery_starts(con, list(yf_to_canon.values()))
        behind = outage_start(con, today)
    finally:
        con.close()
    if behind is not None:
        log.warning(f"[incremental] store is behind since {behind}: asking for every session after it")
        recovery = {name: min(start, behind) for name, start in recovery.items()}
    ordinary = [y for y in all_yf if yf_to_canon[y] not in recovery]
    held = [y for y in all_yf if yf_to_canon[y] in recovery]
    batches = [(batch, behind and behind.isoformat()) for batch in _batches(ordinary, 200)]
    by_start: dict[date, list[str]] = {}
    for y in held:
        by_start.setdefault(recovery[yf_to_canon[y]], []).append(y)
    for start_day in sorted(by_start):
        for batch in _batches(by_start[start_day], 200):
            batches.append((batch, start_day.isoformat()))

    got_all: set[str] = set()
    no_data: list[str] = []
    probes_left = MAX_ABSENT_PROBES
    for batch, start in batches:
        sub_map = {y: yf_to_canon[y] for y in batch}
        raw = _download(batch, period=None if start else "5d", start=start)
        df, got = _extract_long(raw, sub_map)
        # Columns mean the source answered per name; none means the call failed.
        answered = bool(got) or (raw is not None and len(raw.columns) > 0)
        found = []
        for yft in [y for y in batch if y not in got] if answered else []:
            if probes_left <= 0:
                break
            probes_left -= 1
            outcome, frame = _probe_absent(yft, sub_map[yft])
            if outcome == "data":
                found.append(frame)
                got.add(yft)
            elif outcome == "no_data":
                no_data.append(sub_map[yft])
            else:
                # One failure already withholds the night's fetch record, so
                # further re-asks cannot change it; stop rather than wait out timeouts.
                probes_left = 0
        if found:
            df = pd.concat([f for f in (df, *found) if not f.empty], ignore_index=True)
        n = _upsert_batch(db_path, df)
        got -= {y for y, canon in sub_map.items() if canon in df.attrs.get("rejected_tickers", set())}
        got_all |= got
        log.info(f"[incremental] batch {len(batch)} -> {n} rows ({len(got)} with data)")
        time.sleep(2)

    failed = len(all_yf) - len(got_all) - len(no_data)
    log.info(
        f"[incremental] active_liquid={len(all_yf)} with_data={len(got_all)} "
        f"no_data={len(no_data)} failed={failed}"
    )
    if no_data:
        log.info(f"[incremental]   no_data (source has no bars): {' '.join(sorted(no_data))}")
    if limit is None:
        # Best-effort: a failed retry leaves the bars for the next night and never
        # changes this night's fetch record.
        try:
            settled = settle_stale_provisional(db_path, today=today)
            if settled["stale"]:
                log.info(f"[incremental] stale provisional bars={settled['stale']} "
                         f"refetched={settled['refetched']} retired={settled['retired']} "
                         f"{' '.join(settled['retired_keys'][:20])}")
        except Exception as exc:  # noqa: BLE001 - never fails the fetch stage
            log.warning(f"[incremental] stale provisional retry failed ({exc})")
    return len(all_yf), failed


def mode_recheck_refused(db_path: str | Path) -> tuple[int, int]:
    """Ask again, with twenty prior sessions, about liquid names the gate still refuses.

    Prices are collected before corporate actions, so a move near a split ratio is refused
    until an actions answer from a later night says whether a split explains it; books mark at
    the old price meanwhile. Run after the actions fetch and before reconcile, the longer frame
    and tonight's answer let the same gate decide. A name a book is exposed to gets its bars and
    its recorded split in one commit, or neither. Returns (asked, still refused).
    """
    from engine import actions
    from engine import repair_integrity as repair

    yf_to_canon = _universe_map(db_path, "active = TRUE AND liquid = TRUE", None)
    con = db.connect(db_path, read_only=True)
    try:
        starts = basis_recovery_starts(con, list(yf_to_canon.values()))
        splits = actions.unsettled_splits(con, actions.exposed_tickers(con) & starts.keys())
        join = dict(starts)  # where new bars may meet the stored ones while a split is unsettled
        for canon in splits:
            starts[canon] = con.execute(
                "SELECT MIN(date) FROM (SELECT date FROM prices WHERE ticker=? AND date<? "
                "ORDER BY date DESC LIMIT 20)", [canon, starts[canon]]).fetchone()[0] or starts[canon]
    finally:
        con.close()
    by_start: dict[date, dict[str, str]] = {}
    for y, canon in yf_to_canon.items():
        if canon in starts:
            by_start.setdefault(starts[canon], {})[y] = canon
    refused: set[str] = set()
    for start_day, names in sorted(by_start.items()):
        df, got = _extract_long(
            _download(list(names), period=None, start=start_day.isoformat()), names)
        refused |= {names[y] for y in names.keys() - got}
        plain = df[~df.ticker.isin(splits)].copy() if splits and not df.empty else df
        _upsert_batch(db_path, plain)
        refused |= plain.attrs.get("rejected_tickers", set())
        for y in sorted(y for y in got if names[y] in splits):
            canon = names[y]
            try:
                history = repair.source_closes(y, canon, None)
            except Exception as exc:  # noqa: BLE001 - without it only the close-to-close proof is left
                log.warning(f"[recheck] {canon}: full history unavailable: {exc}")
                history = {}
            con = db.connect(db_path)
            try:
                if not repair.admit_with_splits(con, canon, df[df.ticker == canon].copy(),
                                                join[canon], splits[canon], history):
                    refused.add(canon)
            finally:
                con.close()
    if starts:
        log.info(f"[recheck] asked={len(starts)} admitted={len(starts) - len(refused)} "
                 f"still refused: {' '.join(sorted(refused))}")
    return len(starts), len(refused)


def stale_provisional_keys(con, since: date) -> list[tuple[str, str, date]]:
    """(ticker, yf_ticker, date) from `since`, dated before the newest stored session,
    whose bar was never settled: stored with its last fetch on or before its own
    session, or absent with only rejected geometry-fault observations (a bar the
    revision-15 cleanup or `retire_stale_provisional` moved, or ingest refused).

    The next night's 5d re-fetch normally settles a same-night bar. It never did
    for DDS and SUNC 2026-10-12 (the source answered NaN for that session on every
    later night) or CIB 2026-10-16 (deactivated the next night, so never asked).
    """
    from engine.lib.data_quality import never_settled_sql

    holes = ""
    if con.execute("SELECT 1 FROM information_schema.tables "
                   "WHERE table_name = 'price_observation_rejects'").fetchone():
        holes = (
            " UNION SELECT r.ticker, r.date FROM price_observation_rejects r "
            "WHERE r.interval = '1d' AND r.date >= ? AND r.date < (SELECT MAX(date) FROM prices) "
            "AND r.reason LIKE '%geometry%' AND NOT EXISTS (SELECT 1 FROM prices p "
            "WHERE p.ticker = r.ticker AND p.date = r.date)")
    return con.execute(
        "WITH keys AS (SELECT p.ticker, p.date FROM prices p "
        "WHERE p.date >= ? AND p.date < (SELECT MAX(date) FROM prices) "
        f"AND {never_settled_sql('p')}{holes}) "
        "SELECT k.ticker, COALESCE(u.yf_ticker, k.ticker), k.date FROM keys k "
        "LEFT JOIN universe u USING (ticker) ORDER BY k.ticker, k.date",
        [since, *([since] if holes else [])],
    ).fetchall()


def settle_stale_provisional(db_path: str | Path, *, today: date | None = None,
                             lookback_days: int = STALE_PROVISIONAL_DAYS,
                             dry_run: bool = False) -> dict:
    """Ask again for never-settled bars, then retire the ones still inadmissible.

    Only the stale keys themselves are upserted (through the normal admission
    path, which retains every rejected observation), never a session the source
    has no bar for; no DuckDB handle is held during HTTP. A bar the source still does not settle and whose geometry fails
    admission is moved to the rejected observations
    (`price_quarantine.retire_stale_provisional`); a stale bar with valid geometry
    stays and is asked for again the next night.
    """
    from engine import actions, price_quarantine

    since = (today or datetime.now(timezone.utc).date()) - timedelta(days=lookback_days)
    con = db.connect(db_path, read_only=True)
    try:
        # A name a book holds waits for `mode_recheck_refused` while a split is unsettled: one
        # restated bar beside old-scale shares would mark it wrong by the ratio.
        waiting = actions.unsettled_splits(con, actions.exposed_tickers(con))
        keys = [key for key in stale_provisional_keys(con, since) if key[0] not in waiting]
    finally:
        con.close()
    report = {"stale": len(keys), "source_bars": 0, "refetched": 0, "retired": 0,
              "keys": [f"{ticker} {day}" for ticker, _yf, day in keys]}
    if not keys:
        return report
    wanted = {(ticker, day) for ticker, _yf, day in keys}
    yf_to_canon = {yft: ticker for ticker, yft, _day in keys}
    start = min(day for _ticker, _yf, day in keys).isoformat()
    for batch in _batches(sorted(yf_to_canon), 200):
        raw = _download(batch, period=None, start=start)
        df, _got = _extract_long(raw, {y: yf_to_canon[y] for y in batch})
        if df.empty:
            continue
        # Only the wanted keys, and only bars the source has: an all-NaN row is
        # the source saying it has no bar for that session, not an observation.
        df = df[[(ticker, day) in wanted
                 for ticker, day in zip(df.ticker, df.date, strict=True)]]
        df = df[df[["open", "high", "low", "close"]].notna().any(axis=1)]
        report["source_bars"] += len(df)
        if not dry_run:
            report["refetched"] += _upsert_batch(db_path, df)
    con = db.connect(db_path, read_only=dry_run)
    try:
        retired = price_quarantine.retire_stale_provisional(con, since=since, dry_run=dry_run)
    finally:
        con.close()
    report["retired"] = retired["moved"] if not dry_run else retired["stale_invalid"]
    report["retired_keys"] = retired["keys"]
    return report


# --------------------------------------------------------------------------- #
# health metadata
# --------------------------------------------------------------------------- #
def _stale_cutoff(n: int = 3) -> date:
    """Date such that a latest bar older than it is >n trading days stale."""
    import pandas_market_calendars as mcal

    today = datetime.now(timezone.utc).date()
    nyse = mcal.get_calendar("NYSE")
    days = [
        d.date()
        for d in nyse.valid_days(
            start_date=(today - timedelta(days=40)).isoformat(), end_date=today.isoformat()
        )
    ]
    days = [d for d in days if d <= today]
    if len(days) > n:
        return days[-(n + 1)]
    return days[0] if days else today


def write_meta(
    db_path: str | Path,
    mode: str,
    requested: int,
    failed: int,
    meta_path: str | Path = META_PATH,
) -> None:
    """Materialize collection counters and merge them into shared metadata."""
    con = db.connect(db_path, read_only=True)
    try:
        universe_size = con.execute("SELECT COUNT(*) FROM universe").fetchone()[0]
        active_count = con.execute("SELECT COUNT(*) FROM universe WHERE active = TRUE").fetchone()[
            0
        ]
        liquid_count = con.execute("SELECT COUNT(*) FROM universe WHERE liquid = TRUE").fetchone()[
            0
        ]
        prices_rows = con.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
        tickers_with_data = con.execute("SELECT COUNT(DISTINCT ticker) FROM prices").fetchone()[0]

        # Keyed on the last bar that actually TRADED (db.REAL_BAR_SQL), the rule
        # league.md uses for stale marks — yfinance keeps emitting zero-volume dead
        # quotes after a name stops trading, and MAX(date) counted them as fresh.
        cutoff = _stale_cutoff(3)
        stale = con.execute(
            f"""
            SELECT u.ticker
            FROM universe u
            LEFT JOIN (SELECT ticker, MAX(date) FILTER (WHERE {db.REAL_BAR_SQL}) md
                       FROM prices GROUP BY ticker) p
                   ON u.ticker = p.ticker
            WHERE u.liquid = TRUE AND (p.md IS NULL OR p.md < ?)
            ORDER BY u.ticker
            """,
            [cutoff],
        ).fetchall()
    finally:
        con.close()
    stale_list = [r[0] for r in stale]

    degraded = requested > 0 and (failed / requested) > 0.10
    collection = {
        "last_run": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "universe_size": universe_size,
        "active_count": active_count,
        "liquid_count": liquid_count,
        "prices_rows": prices_rows,
        "tickers_with_data": tickers_with_data,
        "stale_tickers": {"count": len(stale_list), "list": stale_list[:50]},
        "failed_this_run": failed,
        "sources": {"stooq": "blocked", "yfinance": "degraded" if degraded else "ok"},
    }
    rsc.merge_meta(meta_path, collection)
    log.info(
        f"[meta] updated {meta_path} "
        f"(prices_rows={prices_rows}, liquid={liquid_count}, stale={len(stale_list)})"
    )


def update_meta(**updates) -> None:
    """Merge weekly-refresh accounting into the shared metadata snapshot."""
    rsc.merge_meta(META_PATH, updates)


def main() -> int:
    ap = argparse.ArgumentParser(description="Collect EOD bars from yfinance into DuckDB.")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--bootstrap-floor", action="store_true", help="90d pull + liquidity floor")
    g.add_argument("--backfill", action="store_true", help="max-history backfill of liquid names")
    g.add_argument(
        "--refresh-liquid",
        action="store_true",
        help="weekly: recompute universe.liquid from the trailing 63-session "
        "median dollar volume, admit + backfill new names, demote (flag only)",
    )
    g.add_argument("--recheck-refused", action="store_true",
                   help="nightly, after the actions fetch: retry names held by the basis gate")
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="with --refresh-liquid: report admit/demote, write no flags, "
        "no backfill, no _meta.json (the ~90d candidate pull still lands)",
    )
    ap.add_argument("--db", default=str(db.DEFAULT_DB), help="DuckDB path (default: the store)")
    ap.add_argument(
        "--limit", type=int, default=None, help="process only first N names (smoke tests)"
    )
    ap.add_argument(
        "--force", action="store_true", help="run incremental even on a non-trading day"
    )
    args = ap.parse_args()

    if args.limit is not None and args.limit < 0:
        ap.error("--limit must be non-negative")

    db_path = Path(args.db)
    con = db.connect(db_path)
    try:
        db.init_schema(con)
    finally:
        con.close()

    if args.recheck_refused:
        mode_recheck_refused(db_path)
        return 0
    if args.bootstrap_floor:
        mode = "bootstrap-floor"
        requested, failed = mode_bootstrap_floor(db_path, args.limit)
    elif args.backfill:
        mode = "backfill"
        requested, failed = mode_backfill(db_path, args.limit)
    elif args.refresh_liquid:
        requested, failed, summary = mode_refresh_liquid(db_path, args.limit, args.dry_run)
        if not args.dry_run:
            summary["last_run"] = datetime.now(timezone.utc).isoformat()
            update_meta(liquid_refresh=summary)
            log.info(f"[meta] updated liquid_refresh in {META_PATH}")
        return 0
    else:
        mode = "incremental"
        requested, failed = mode_incremental(db_path, args.force, args.limit)

    write_meta(db_path, mode, requested, failed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

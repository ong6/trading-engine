#!/usr/bin/env python
"""M1 screener — rank the liquid universe and apply Minervini's trend template.

Reads EOD bars from DuckDB (never fabricates one), computes a relative-strength
rank and the 8 trend-template checks for every eligible name as of a screen
date, then writes:
  - screen_results rows into the DB (append-only per run_date),
  - data/screens/<date>.md  (human report: passing + near-miss tables),
  - data/screens/<date>.csv (every screen_results column for the run),
  - data/screens/latest.md  (copy of the newest report),
  - data/eod/<TICKER>.csv   (last 250 bars for watchlist ∪ passing),
  - data/_meta.json         (regime + run counts, read-modify-write).

Eligibility (per active & liquid name, using bars up to and including the
screen date): the latest TRADED bar is within 3 trading days of the screen
session, the as-of bar (the latest bar on file) IS that traded bar — volume > 0
and not an o=h=l=c dead quote (lib/db.REAL_BAR_SQL; TALK passed on 2026-08-17
at rs_rank 85 on a zero-volume phantom whose last real trade was 08-14) — AND
there are >= 252 daily bars (needed for the 252-day return, the 200-day SMA and
the 52-week range). Names that fail are reported honestly as stale vs phantom
vs short (`skipped_stale` / `skipped_phantom` / `skipped_short` in _meta.json).

Universe policy (`--universe-policy`, default `all`). `ex-leveraged` drops
leveraged/inverse ETPs (see engine/lib/leverage.py) from the eligible set
BEFORE anything is ranked. It is OFF by default on purpose: the passing set
defines `ew_benchmark`, which is the yardstick every other book is scored
against, so flipping it is a versioned decision, not a default. Whichever
policy ran is stamped on every screen_results row, in the report header and in
_meta.json, so two screens built under different policies can never be
compared by accident.

Append-only discipline: if screen_results already holds rows for the screen
date the run ABORTS. `--rerun` deletes that date's rows first, then rewrites —
this is a same-day correction only, never a way to rewrite history.
"""
from __future__ import annotations

import argparse
import math
import re
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from engine.lib import db
from engine.lib import leverage as lev
from engine.lib import resources as rsc
from engine.lib.log import get_logger
from engine.lib.session_inputs import use_session_directory
from engine.lib.settings import DATA_DIR as DEFAULT_DATA_DIR
from engine.lib.settings import REPO_ROOT, WATCHLIST_PATH  # noqa: F401

log = get_logger("screen")

# Watchlist lives in the owner's personal-data-store, outside this repo
# (settings.WATCHLIST_PATH, env TRADING_ENGINE_WATCHLIST); when unset or absent
# the screen runs without a watchlist (eod exports then cover passing names only).

MIN_BARS = 253          # 52-week window / 200d SMA / 252d return needs 253 bars
                        # (ret(252) reads close 252 positions back → 253rd bar)
WINDOW_BARS = 400       # bars pulled per name (all lookbacks fit in this)
STALE_TRADING_DAYS = 3  # latest bar must be within this many sessions
TABLE_CAP = 100         # max rows per md table

# Short labels for the 8 trend-template checks, listed on near-miss failures.
CHECK_LABELS = [
    "px>150/200d",   # 1 close above SMA150 and SMA200
    "150d>200d",     # 2 SMA150 above SMA200
    "200d-rising",   # 3 SMA200 today above SMA200 21 sessions ago
    "50>150>200d",   # 4 SMA50 > SMA150 > SMA200
    "px>50d",        # 5 close above SMA50
    "30%>low",       # 6 close >= 1.30 x 52-week low
    "25%<high",      # 7 close >= 0.75 x 52-week high (within 25% of high)
    "RS<70",         # 8 rs_rank >= 70
]


# --------------------------------------------------------------------------- #
# per-ticker computations
# --------------------------------------------------------------------------- #
def _compute_ticker(ticker: str, g: pd.DataFrame) -> dict:
    """Compute one name's metrics from its ascending-by-date OHLCV frame.

    Checks 1-7 are computed here; check 8 (RS>=70) is applied later once the
    cross-sectional rs_rank is known. `close` is the latest bar's close.
    """
    closes = g["close"].to_numpy(dtype=float)
    highs = g["high"].to_numpy(dtype=float)
    lows = g["low"].to_numpy(dtype=float)
    vols = g["volume"].to_numpy(dtype=float)
    n = len(closes)
    last = closes[-1]

    def ret(k: int) -> float:
        # close / close k bars ago - 1 (pandas .shift(k) semantics). Needs a bar
        # k positions back; k == n (exactly 252 bars for ret252) yields NaN.
        return last / closes[n - 1 - k] - 1 if k < n else math.nan

    r63, r126, r189, r252 = ret(63), ret(126), ret(189), ret(252)
    rs_raw = 2 * r63 + r126 + r189 + r252

    sma50 = closes[-50:].mean()
    sma150 = closes[-150:].mean()
    sma200 = closes[-200:].mean()
    sma200_21ago = closes[-221:-21].mean()  # 200-window ending 21 sessions back
    low52 = lows[-252:].min()
    high52 = highs[-252:].max()

    # base_tight: the last-20-close range (as a fraction of price) has contracted
    # to under half the prior-20-close range — i.e. the base is tightening.
    #   recent = (max-min of closes[-20:]) / close
    #   prior  = (max-min of closes[-40:-20]) / close
    #   base_tight := recent < 0.5 * prior     (the /close cancels, kept for clarity)
    recent_range = (closes[-20:].max() - closes[-20:].min()) / last
    prior_range = (closes[-40:-20].max() - closes[-40:-20].min()) / last
    base_tight = bool(recent_range < 0.5 * prior_range)

    vol_dryup = bool(vols[-10:].mean() < vols[-50:].mean())

    return {
        "ticker": ticker,
        "close": float(last),
        "rs_raw": float(rs_raw),
        "dist_50d": float(last / sma50 - 1),
        "dist_200d": float(last / sma200 - 1),
        "off_52w_low": float(last / low52 - 1),
        "off_52w_high": float(last / high52 - 1),
        "base_tight": base_tight,
        "vol_dryup": vol_dryup,
        # checks 1-7 (booleans)
        "c1": bool(last > sma150 and last > sma200),
        "c2": bool(sma150 > sma200),
        "c3": bool(sma200 > sma200_21ago),
        "c4": bool(sma50 > sma150 > sma200),
        "c5": bool(last > sma50),
        "c6": bool(last >= 1.30 * low52),
        "c7": bool(last >= 0.75 * high52),
    }


# --------------------------------------------------------------------------- #
# eligibility / data pulls
# --------------------------------------------------------------------------- #
def resolve_screen_date(con, requested: str | None) -> date:
    if requested:
        return date.fromisoformat(requested)
    row = con.execute("SELECT MAX(date) FROM prices").fetchone()[0]
    if row is None:
        raise SystemExit("[screen] prices table is empty — nothing to screen")
    return row


def stale_cutoff(con, screen_date: date) -> date:
    """The trading day STALE_TRADING_DAYS sessions before the most recent
    session on/before the screen date. A name is stale if its latest bar is
    older than this. Trading days are taken from the dates present in prices, so
    the definition is self-contained (no external calendar needed)."""
    days = [
        r[0]
        for r in con.execute(
            "SELECT DISTINCT date FROM prices WHERE date <= ? ORDER BY date",
            [screen_date],
        ).fetchall()
    ]
    if not days:
        return screen_date
    anchor = len(days) - 1
    return days[max(0, anchor - STALE_TRADING_DAYS)]


def classify_universe(con, screen_date: date, cutoff: date):
    """Split active & liquid names into eligible / stale / phantom / short.
    Returns (eligible_tickers, n_stale, n_short, n_phantom).

    Staleness is keyed on the last bar that actually TRADED (db.REAL_BAR_SQL),
    the same rule as the league's stale-mark table, not on MAX(date). A name
    whose last traded bar is fresh but whose as-of bar (MAX(date)) is a dead
    quote is `phantom`: we do not fall back to the older real bar, because the
    screen date's close would then be a price nobody traded at that day.
    """
    rows = con.execute(
        f"""
        SELECT u.ticker, p.md AS max_date, p.lt AS last_traded,
               COALESCE(p.nbars, 0) AS nbars
        FROM universe u
        LEFT JOIN (
            SELECT ticker,
                   MAX(date)                                  AS md,
                   MAX(date) FILTER (WHERE {db.REAL_BAR_SQL}) AS lt,
                   COUNT(*)                                   AS nbars
            FROM prices WHERE date <= ? GROUP BY ticker
        ) p ON u.ticker = p.ticker
        WHERE u.active = TRUE AND u.liquid = TRUE
        """,
        [screen_date],
    ).fetch_df()

    cutoff_ts = pd.Timestamp(cutoff)
    eligible, n_stale, n_short, n_phantom = [], 0, 0, 0
    for tk, md, lt, nbars in zip(
        rows["ticker"], rows["max_date"], rows["last_traded"], rows["nbars"], strict=True
    ):
        if pd.isna(lt) or pd.Timestamp(lt) < cutoff_ts:
            n_stale += 1
        elif pd.Timestamp(lt) != pd.Timestamp(md):
            n_phantom += 1
        elif int(nbars) < MIN_BARS:
            n_short += 1
        else:
            eligible.append(tk)
    return eligible, n_stale, n_short, n_phantom


def pull_bars(con, screen_date: date, eligible: list[str]) -> pd.DataFrame:
    """Last WINDOW_BARS bars per eligible name in one query (ascending)."""
    with db.registered_frame(con, "_elig", pd.DataFrame({"ticker": eligible})):
        bars = con.execute(
            """
            SELECT ticker, date, open, high, low, close, volume
            FROM (
                SELECT p.ticker, p.date, p.open, p.high, p.low, p.close, p.volume,
                       ROW_NUMBER() OVER (PARTITION BY p.ticker ORDER BY p.date DESC) rn
                FROM prices p JOIN _elig e ON p.ticker = e.ticker
                WHERE p.date <= ?
            ) WHERE rn <= ?
            ORDER BY ticker, date
            """,
            [screen_date, WINDOW_BARS],
        ).fetch_df()
    return bars


def compute_regime(con, screen_date: date) -> str:
    """SPY close vs its SMA200 → 'risk-on' / 'risk-off'. 'unknown' if SPY is
    absent or has < 200 bars (never guessed)."""
    spy = con.execute(
        "SELECT close FROM prices WHERE ticker = 'SPY' AND date <= ? "
        "ORDER BY date DESC LIMIT 200",
        [screen_date],
    ).fetch_df()
    if len(spy) < 200:
        return "unknown"
    closes = spy["close"].to_numpy(dtype=float)
    return "risk-on" if closes[0] > closes.mean() else "risk-off"


# --------------------------------------------------------------------------- #
# formatting
# --------------------------------------------------------------------------- #
def fmt_pct(v: float) -> str:
    """Signed 0dp percent with a unicode minus, e.g. +71% / −8%."""
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "·"
    n = int(round(v * 100))
    sign = "+" if n >= 0 else "−"
    return f"{sign}{abs(n)}%"


def render_md(screen_date, eligible_n, passing, near, regime, new_n, truncated,
              policy: str, n_excluded: int) -> str:
    # The policy is in the H1, not a footnote: this file gets pasted into
    # chats and diffed against other days, and a reader must not have to know
    # that a universe policy exists in order to notice one was applied.
    lines = [
        f"# Screen — {screen_date.isoformat()}  "
        f"(universe: {eligible_n} · passing: {len(passing)} · "
        f"new today: {new_n} · regime: {regime} · policy: {policy})",
        "",
        (f"_Universe policy `{policy}`: {n_excluded} leveraged/inverse ETP"
         f"{'s' if n_excluded != 1 else ''} removed before ranking._"
         if policy != lev.POLICY_ALL else
         "_Universe policy `all`: no names excluded._"),
        "",
        "## ✅ Passing (template 8/8, RS ≥ 70) — RS-ranked",
        "| Ticker | Close | RS | 50d | 200d | off low | off high | base | vol | new |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in passing[:TABLE_CAP]:
        lines.append(
            f"| {r['ticker']} | {r['close']:.2f} | {int(r['rs_rank'])} | "
            f"{fmt_pct(r['dist_50d'])} | {fmt_pct(r['dist_200d'])} | "
            f"{fmt_pct(r['off_52w_low'])} | {fmt_pct(r['off_52w_high'])} | "
            f"{'tight' if r['base_tight'] else '·'} | "
            f"{'dry' if r['vol_dryup'] else '·'} | "
            f"{'★' if r['new_today'] else '·'} |"
        )
    if not passing:
        lines.append("| _none_ | | | | | | | | | |")
    if truncated.get("passing"):
        lines.append(f"\n_… truncated to {TABLE_CAP} of {len(passing)} passing rows._")

    lines += [
        "",
        "## 👀 Near-miss (6–7/8) — one/two checks from passing",
        "| Ticker | Score | Failing checks | RS |",
        "|---|---|---|---|",
    ]
    for r in near[:TABLE_CAP]:
        lines.append(
            f"| {r['ticker']} | {int(r['template_score'])}/8 | "
            f"{r['failing']} | {int(r['rs_rank'])} |"
        )
    if not near:
        lines.append("| _none_ | | | |")
    if truncated.get("near"):
        lines.append(f"\n_… truncated to {TABLE_CAP} of {len(near)} near-miss rows._")

    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# watchlist
# --------------------------------------------------------------------------- #
_TICKER_RE = re.compile(r"^[A-Z][A-Z.\-]{0,4}$")
_SCREEN_HEADER_RE = re.compile(
    r"^# Screen — (?P<date>\d{4}-\d{2}-\d{2})  "
    r"\(universe: (?P<screened>\d+) · passing: (?P<passing>\d+) · "
    r"new today: (?P<new>\d+) · regime: (?P<regime>[^ ]+) · "
    r"policy: (?P<policy>[^)]+)\)$"
)


def parse_watchlist(path: Path) -> list[str]:
    """Tickers from any markdown table row whose first cell is 1–5 uppercase
    letters/dots/hyphens (starting with a letter, so '---' separators and the
    '_—_' placeholder are skipped)."""
    if not path.exists():
        return []
    out: list[str] = []
    for line in path.read_text().splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        first = s.strip("|").split("|")[0].strip()
        if _TICKER_RE.match(first) and first not in out:
            out.append(first)
    return out


# --------------------------------------------------------------------------- #
# outputs
# --------------------------------------------------------------------------- #
def write_eod(con, screen_date, tickers, eod_dir: Path) -> list[str]:
    """Write last 250 bars per ticker. Returns tickers skipped (not in DB)."""
    eod_dir.mkdir(parents=True, exist_ok=True)
    missing = []
    for tk in tickers:
        df = con.execute(
            "SELECT date, open, high, low, close, volume FROM prices "
            "WHERE ticker = ? AND date <= ? ORDER BY date DESC LIMIT 250",
            [tk, screen_date],
        ).fetch_df()
        if df.empty:
            missing.append(tk)
            continue
        df = df.sort_values("date")
        rsc.write_text_atomic(eod_dir / f"{tk}.csv", df.to_csv(index=False))
    return missing


def republish_existing_summary(con, screen_date: date, data_dir: Path) -> None:
    """Restore derivable artifacts from an already-published append-only screen."""
    report_path = data_dir / "screens" / f"{screen_date.isoformat()}.md"
    try:
        report_text = report_path.read_text()
        match = _SCREEN_HEADER_RE.fullmatch(report_text.splitlines()[0])
    except (OSError, IndexError) as exc:
        raise ValueError("existing screen report is unreadable") from exc
    if match is None:
        raise ValueError("existing screen report header is invalid")

    row = con.execute(
        """
        SELECT COUNT(*),
               SUM(CASE WHEN passes_template THEN 1 ELSE 0 END),
               SUM(CASE WHEN new_today THEN 1 ELSE 0 END),
               COUNT(DISTINCT COALESCE(universe_policy, 'all')),
               MIN(COALESCE(universe_policy, 'all'))
        FROM screen_results WHERE run_date = ?
        """,
        [screen_date],
    ).fetchone()
    stored = {
        "date": screen_date.isoformat(),
        "screened": int(row[0]),
        "passing": int(row[1] or 0),
        "new": int(row[2] or 0),
        "policy_count": int(row[3]),
        "policy": row[4],
    }
    reported = {
        "date": match["date"],
        "screened": int(match["screened"]),
        "passing": int(match["passing"]),
        "new": int(match["new"]),
        "policy": match["policy"],
    }
    if stored["policy_count"] != 1 or any(
        stored[key] != reported[key] for key in reported
    ):
        raise ValueError("existing screen report does not match stored rows")

    rsc.write_text_atomic(data_dir / "screens" / "latest.md", report_text)
    csv_df = con.execute(
        "SELECT * FROM screen_results WHERE run_date = ? "
        "ORDER BY passes_template DESC, rs_rank DESC",
        [screen_date],
    ).fetch_df()
    rsc.write_text_atomic(
        data_dir / "screens" / f"{screen_date.isoformat()}.csv",
        csv_df.to_csv(index=False),
    )
    passing = [
        row[0]
        for row in con.execute(
            "SELECT ticker FROM screen_results "
            "WHERE run_date = ? AND passes_template "
            "ORDER BY rs_rank DESC, ticker LIMIT ?",
            [screen_date, TABLE_CAP],
        ).fetchall()
    ]
    eod_tickers = list(dict.fromkeys(parse_watchlist(WATCHLIST_PATH) + passing))
    write_eod(con, screen_date, eod_tickers, data_dir / "eod")
    rsc.merge_meta(
        data_dir / "_meta.json",
        {
            "screen_date": screen_date.isoformat(),
            "last_screen": None,
            "regime": match["regime"],
            "passing_count": stored["passing"],
            "new_today_count": stored["new"],
            "screened": stored["screened"],
            "skipped_stale": None,
            "skipped_phantom": None,
            "skipped_short": None,
            "universe_policy": stored["policy"],
            "excluded_leveraged": None,
            "screen_metadata_source": "existing-artifacts",
        },
    )


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def _run(con, data_dir: Path, requested_date: str | None, rerun: bool,
         skip_if_done: bool = False, universe_policy: str | None = None) -> int:
    policy = lev.resolve_policy(universe_policy)
    log.info(f"[screen] universe policy = {policy}")

    screen_date = resolve_screen_date(con, requested_date)
    log.info(f"[screen] screen date = {screen_date.isoformat()}")

    screens_dir = data_dir / "screens"
    md_path = screens_dir / f"{screen_date.isoformat()}.md"
    pending = md_path.with_suffix(".md.pending")
    for path in screens_dir.glob("*.md.pending"):
        if path != pending or not rerun:
            log.error(f"[screen] ABORT: interrupted correction {path.name}; "
                      "retry that date with --rerun and its original inputs")
            return 1

    # Append-only guard (fail fast before any heavy compute).
    existing, latest = con.execute(
        "SELECT COUNT(*) FILTER (WHERE run_date=?), MAX(run_date) "
        "FROM screen_results WHERE run_date>=?", [screen_date, screen_date]
    ).fetchone()
    if latest is not None and latest > screen_date:
        log.error(f"[screen] ABORT: a later screen exists; refusing to publish {screen_date}")
        return 1
    if existing:
        if not rerun:
            if skip_if_done and md_path.exists():
                # Benign no-op for the unattended nightly: on a weekend/holiday run
                # collect no-ops and MAX(date) doesn't advance, so the latest date is
                # already screened AND its report file is present. Exit 0 (not 1) so
                # the nightly proceeds to the league step; a genuine failure below
                # still returns 1.
                republish_existing_summary(con, screen_date, data_dir)
                log.info(
                    f"[screen] {screen_date} already screened ({existing} rows); "
                    f"--skip-if-done → restored artifacts, exit 0"
                )
                return 0
            if skip_if_done:
                # The dated report carries regime and exclusion context that is not
                # derivable from screen_results alone. Never delete committed rows or
                # reconstruct that context from later runtime/data on an unattended
                # retry. New runs publish this recovery anchor before inserting rows;
                # this branch is therefore a legacy/corrupt state requiring review.
                log.error(
                    f"[screen] ABORT: {screen_date} has {existing} append-only "
                    f"screen_results rows but {md_path.name} is missing — "
                    "refusing unattended historical recomputation"
                )
                return 1
            else:
                # Name the STORED policy too: a rerun request under a different
                # policy is the case where "just pass --rerun" is exactly the
                # wrong advice, and the operator needs to see the mismatch.
                stored = con.execute(
                    "SELECT DISTINCT COALESCE(universe_policy, 'all') "
                    "FROM screen_results WHERE run_date = ?", [screen_date]
                ).fetchall()
                stored_s = ", ".join(sorted(r[0] for r in stored)) or "unknown"
                log.error(
                    f"[screen] ABORT: {existing} rows already exist for {screen_date} "
                    f"(policy: {stored_s}; this run: {policy}) "
                    f"— screen_results is append-only. Pass --rerun to overwrite this "
                    f"date (same-day correction only)."
                )
                return 1

    cutoff = stale_cutoff(con, screen_date)
    eligible, n_stale, n_short, n_phantom = classify_universe(con, screen_date, cutoff)
    # Universe policy applies HERE — before any ranking. It has to: rs_rank is a
    # cross-sectional percentile, so dropping names after the rank is computed
    # would leave every survivor holding a rank that was scored against a
    # universe it is no longer in.
    n_excluded = 0
    if policy == lev.POLICY_EX_LEVERAGED:
        flagged = lev.flagged_tickers(con)
        before = len(eligible)
        eligible = [t for t in eligible if t not in flagged]
        n_excluded = before - len(eligible)
        log.info(f"[screen] policy {policy}: excluded {n_excluded} leveraged/inverse "
              f"ETPs from the eligible set ({before} → {len(eligible)})")
    log.info(
        f"[screen] active&liquid → screened={len(eligible)} "
        f"skipped_stale={n_stale} skipped_phantom={n_phantom} skipped_short={n_short}"
    )
    if not eligible:
        log.info("[screen] no eligible names — nothing to screen")
        return 1

    bars = pull_bars(con, screen_date, eligible)
    records = [
        _compute_ticker(tk, g) for tk, g in bars.groupby("ticker", sort=False)
    ]
    res = pd.DataFrame.from_records(records)

    # RS rank: cross-sectional percentile of rs_raw scaled to 1..99 (integer).
    pct = res["rs_raw"].rank(method="average", pct=True)
    res["rs_rank"] = np.clip(np.round(pct * 99), 1, 99).fillna(1).astype(int)

    # Check 8 + template score / pass flag.
    res["c8"] = res["rs_rank"] >= 70
    cols = ["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"]
    res["template_score"] = res[cols].sum(axis=1).astype(int)
    res["passes_template"] = res["template_score"] == 8

    # new_today: passes today but not in the passing set of the most recent
    # prior run_date. First run → all False.
    prior_run = con.execute(
        "SELECT MAX(run_date) FROM screen_results WHERE run_date < ?", [screen_date]
    ).fetchone()[0]
    first_run = prior_run is None
    prior_pass: set[str] = set()
    if not first_run:
        prior_pass = {
            r[0]
            for r in con.execute(
                "SELECT ticker FROM screen_results "
                "WHERE run_date = ? AND passes_template = TRUE",
                [prior_run],
            ).fetchall()
        }
    res["new_today"] = res["passes_template"] & ~res["ticker"].isin(prior_pass)
    if first_run:
        res["new_today"] = False

    regime = compute_regime(con, screen_date)

    passing_n = int(res["passes_template"].sum())
    new_n = int(res["new_today"].sum())
    log.info(
        f"[screen] passing={passing_n} new_today={new_n} regime={regime}"
        + (" (first run)" if first_run else "")
    )

    # ----- build md tables -----
    passing = (
        res[res["passes_template"]]
        .sort_values(["rs_rank", "ticker"], ascending=[False, True])
        .to_dict("records")
    )
    near_df = res[res["template_score"].isin([6, 7])].copy()

    def failing(row) -> str:
        return ", ".join(
            CHECK_LABELS[i] for i in range(8) if not row[cols[i]]
        )

    near_df["failing"] = near_df.apply(failing, axis=1)
    near = (
        near_df.sort_values(
            ["template_score", "rs_rank", "ticker"], ascending=[False, False, True]
        ).to_dict("records")
    )
    truncated = {"passing": len(passing) > TABLE_CAP, "near": len(near) > TABLE_CAP}

    md = render_md(
        screen_date, len(eligible), passing, near, regime, new_n, truncated,
        policy, n_excluded
    )

    # Publish the non-derivable recovery anchor before committing append-only
    # rows. Once rows exist, --skip-if-done can validate this dated report and
    # reconstruct every other companion artifact without recomputing history.
    # A crash before the INSERT can leave only an orphan report, which a normal
    # retry safely overwrites because no committed screen evidence exists yet.
    screens_dir.mkdir(parents=True, exist_ok=True)
    if not existing:
        rsc.write_text_atomic(md_path, md)

    res["run_date"] = screen_date
    res["universe_policy"] = policy
    out_cols = [
        "run_date", "ticker", "close", "rs_rank", "template_score",
        "passes_template", "dist_50d", "dist_200d", "off_52w_low",
        "off_52w_high", "base_tight", "vol_dryup", "new_today",
        "universe_policy",
    ]
    with db.registered_frame(con, "_res", res[out_cols]), db.transaction(con):
        if existing:
            con.execute("DELETE FROM screen_results WHERE run_date = ?", [screen_date])
        con.execute(f"INSERT INTO screen_results SELECT {', '.join(out_cols)} FROM _res")
        if existing:
            # A kill on either side of COMMIT must not publish the wrong recovery anchor.
            rsc.write_text_atomic(pending, md)
    if existing:
        pending.replace(md_path)

    rsc.write_text_atomic(screens_dir / "latest.md", md)

    # CSV: every screen_results column for this run.
    csv_df = con.execute(
        "SELECT * FROM screen_results WHERE run_date = ? "
        "ORDER BY passes_template DESC, rs_rank DESC",
        [screen_date],
    ).fetch_df()
    rsc.write_text_atomic(
        screens_dir / f"{screen_date.isoformat()}.csv",
        csv_df.to_csv(index=False),
    )

    # ----- eod files: watchlist ∪ top-100-by-RS passing -----
    watchlist = parse_watchlist(WATCHLIST_PATH)
    top_pass = [r["ticker"] for r in passing[:TABLE_CAP]]
    eod_set: list[str] = []
    for tk in watchlist + top_pass:
        if tk not in eod_set:
            eod_set.append(tk)
    missing = write_eod(con, screen_date, eod_set, data_dir / "eod")
    if missing:
        log.info(f"[screen] eod: skipped {len(missing)} watchlist names not in DB: "
              f"{', '.join(missing)}")

    # ----- _meta.json -----
    rsc.merge_meta(
        data_dir / "_meta.json",
        {
            "screen_date": screen_date.isoformat(),
            "regime": regime,
            "last_screen": datetime.now(timezone.utc).isoformat(),
            "passing_count": passing_n,
            "new_today_count": new_n,
            "screened": len(eligible),
            "skipped_stale": n_stale,
            "skipped_phantom": n_phantom,
            "skipped_short": n_short,
            "universe_policy": policy,
            "excluded_leveraged": n_excluded,
            "screen_metadata_source": "fresh-run",
        },
    )

    log.info(f"[screen] wrote {md_path} (+ latest.md, csv, {len(eod_set) - len(missing)} eod files)")
    return 0


def run(db_path: str, data_dir: Path, requested_date: str | None, rerun: bool,
        skip_if_done: bool = False, universe_policy: str | None = None) -> int:
    con = db.connect(db_path)
    try:
        db.init_schema(con)
        db.init_screen_policy_schema(con)
        screen_date = resolve_screen_date(con, requested_date)
        use_session_directory(con, screen_date, nightly_retry=skip_if_done)
        return _run(
            con,
            data_dir,
            screen_date.isoformat(),
            rerun,
            skip_if_done=skip_if_done,
            universe_policy=universe_policy,
        )
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="M1 trend-template screener.")
    ap.add_argument("--db", default=str(db.DEFAULT_DB), help="DuckDB path")
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR), help="output dir")
    ap.add_argument("--date", default=None, help="screen date YYYY-MM-DD (default: latest bar)")
    ap.add_argument("--skip-if-done", action="store_true",
                    help="exit 0 (not 1) if the date is already screened — for the "
                         "unattended nightly, where a weekend/holiday run re-sees the "
                         "same MAX(date). Real failures still return 1.")
    ap.add_argument("--rerun", action="store_true",
                    help="overwrite an existing run_date (same-day correction only)")
    ap.add_argument("--universe-policy", default=None, choices=list(lev.POLICIES),
                    help="'all' (DEFAULT — no exclusions, what every stored screen "
                         "was built with) or 'ex-leveraged' to drop leveraged/inverse "
                         f"ETPs before ranking. Env: {lev.POLICY_ENV}. Turning this on "
                         "changes ew_benchmark and therefore every book's excess — "
                         "a versioned decision, not a default.")
    args = ap.parse_args()
    return run(args.db, Path(args.data_dir), args.date, args.rerun,
               skip_if_done=args.skip_if_done,
               universe_policy=args.universe_policy)


if __name__ == "__main__":
    raise SystemExit(main())

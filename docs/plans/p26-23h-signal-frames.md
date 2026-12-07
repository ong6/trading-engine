---
plan: P26
title: Extended-hours data and session-frame prototype
status: approved
opened: 2026-12-07
owner_decision: approved by the owner's 2026-12-07 request to build a bounded paper-only 23-hour data and session-frame prototype
---

## Goal

Make the available New York trading day inspectable without changing execution:
premarket, regular and afterhours bars are captured into host-only partitions,
and a pure reader returns one date's session frame. The 20:00--04:00 overnight
tape is not available from this source; the overnight gap is derived from
adjacent closes. The existing next-open fill contract stays the only fill path.

## Why now

The live intraday archiver intentionally admits only regular-session bars. That
is correct for fills, but it leaves the engine unable to study the liquidity and
price discovery that happens outside 09:30--16:00 New York. Free yfinance data
already exposes 7 days of 1-minute and 60 days of 5-minute bars with
`prepost=True`, but only for 04:00--20:00 New York. A bounded prototype can
measure whether that tape is useful before any strategy authority is requested.

## Scope

- `engine/extended_hours.py`: read the published snapshot read-only, freeze
  SPY, QQQ, IWM, DIA plus the top 40 liquid ETFs and top 40 liquid large caps by
  20-session median dollar volume, pull yfinance 1m/5m bars with `prepost=True`,
  classify bars with the NYSE calendar, and write host-only Parquet partitions.
- Large cap means a non-ETF with latest `fundamentals.market_cap` of at least USD
  10 billion. The frozen snapshot date, ticker list and SHA-256 are recorded in
  every manifest.
- `store/extended-hours/<date>.parquet` holds one New York calendar date's
  bars. `data/reports/extended-hours/<date>.json` records per-ticker/session
  coverage, missing tickers, request use and the frozen universe. It marks
  `overnight` as `unsupported_source_window`; weekend and holiday bars are
  labelled `unsupported_calendar` and cannot be consumed as a normal session.
- `overnight_gap(day)` derives the gap from the prior session's last regular
  close and this session's first premarket or regular open. It does not create
  an overnight bar.
- Every bar records `fetched_at` and `available_at`. `load_session_frame`
  accepts an explicit `as_of`; `as_of="live"` uses 08:30 America/New_York, not
  09:25, so the P15 pre-open and the 09:30 next-open fill cannot consume a bar
  that was not yet available.
- `tests/test_extended_hours.py`: synthetic coverage for session classification,
  DST, early closes, missing bars, partition reads and the no-same-bar-fill
  availability rule.
- Ignore the host-only manifest directory in Git; raw bars and manifests never
  enter the repository.

## Data source and cost

Yahoo Finance via `yfinance`, free and already used by the engine. The capture
is bounded to 7 days of 1-minute bars and 60 days of 5-minute bars, in batches
of 40 tickers with a hard budget of 8 download calls per run. A run is expected
to use 6 calls for the frozen universe; two calls remain for one retry. Missing
or failed batches are reported, never filled synthetically.

## Not in scope

- Overnight fills, extended-hours order admission, broker code, credentials or
  real money.
- Changes to the live intraday admission rule, the nightly producer schedule or
  the next-open fill simulator.
- Claims of true 20:00--04:00 overnight coverage, or treating weekend/holiday
  bars as an ordinary `overnight` session.
- Reuse of `engine.intraday` or `db.insert_intraday`; their admission rule
  correctly rejects every bar outside `market_open <= ts < market_close`.
- Dependence on the locked `store/pit/massive-minute.duckdb` capture.
- Paid data, new API keys, strategy authority or a claim that extended-hours
  liquidity is profitable.

## Done when

`ruff check engine/extended_hours.py tests/test_extended_hours.py` passes and
`~/trading-engine/.venv/bin/python -m pytest -q tests/test_extended_hours.py`
passes from the lane. A live capture writes at least one dated Parquet file and
manifest, `load_session_frame(date)` returns the documented columns, and the
manifest names every ticker with no source bars.

## Budget

One logical commit, under the repository's 1,500 inserted-line limit outside
`data/`. No new service, timer, endpoint, migration or tracked raw data.

## Risks

Yahoo's free intraday window is short and can revise or omit bars. The prototype
records coverage and never fabricates a bar, but it is not a point-in-time
provider receipt. Extended-hours prints are thin, wide and easy to overfit;
this plan only creates the frame for later pre-registered research. The rollback
is deleting the ignored host-only partitions and reverting this one module,
test and plan row.

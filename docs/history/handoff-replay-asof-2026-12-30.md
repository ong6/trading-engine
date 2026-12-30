# January session replay: evidence required before advancing the books

**Decision before shutdown:** arrange independent decision-time captures during the
outage, or plan to stop the forward records at the last verified close. The December
backup and a late-January download alone do **not** determine the missed nightlies.
Two histories can end with exactly the same directory, bars and dividend quote but
have different December screen rows, fills and cash. There is no safe ordering of
`run_daily.sh`, a current directory refresh and a bulk price fetch that recovers that
missing information. Do not describe a retrospective approximation as forward evidence.

## Inputs traced

| Reader | Already dated | What otherwise comes from the time of execution |
|---|---|---|
| `engine.screen` | Bar dates, stale cutoff, SPY regime window, previous screen strictly before D, persisted D ranks. | `universe.active/liquid`, and ETF flag/name for the optional leverage exclusion. Prices are a mutable split-adjusted cache, including corrected closes and volume. A symbol backfill may precede its listing under that symbol. Watchlist affects exports only; `_meta.json` time is not a decision. |
| `sim.league`: selection | Screen rank and ties come from the latest screen through D. Low-vol/sector caps use the fundamentals snapshot through D; earnings entries require `as_of <= D`; macro also checks `fetch_as_of`. Sector momentum itself uses a fixed instrument list. | XS momentum/reversal, high-52-week, low-vol and earnings reactions use mutable active/liquid/ETF flags. Absolute price floors and sizing use the stored price basis. Fundamental/earnings mining **after** the screen can add same-date rows; a calendar date alone is not the nightly input cut. Extended history with a later hole can even change a weekly/monthly cadence that consults the next stored session. |
| `sim.league`: money | First eligible open strictly after signal and no later than D; liquidity at fill is the *prior* median dollar volume, not the weekly universe flag. Marks use the latest eligible close through D. Delisting uses dated inactive snapshots and silence in traded bars, not a guessed exchange ratio or rename mapping. | Corrected/provisional opens, predecessor prices, per-share dividends and their fetch basis, applied split verdicts, positions, average cost, pending quantities/status, cash, quarantine and sourced settlement terms. Dividend `ex_date <= D` is **not** a first-seen test: refetch replaces `value` and `fetched_at`. January reconciliation can already have moved the December book into new shares. External account sources are not in a market capture. |
| Other league state | Agent-gate files, if enabled, are named for D. A dated cost break can select the earlier fee profile. | Active portfolios, configs, book/account settings, book breaks and discretionary orders must come from the verified preceding checkpoint. Use the same code, controls and screen policy. An unavailable external agent gate or an intervening operator action is not a reproducible zero. The shutdown snapshot has no account-engine books or active file-gated strategies. |
| Both forward reviews | Validate registrations and the prior published JSON, frozen boundary rows, ordered equity prefix, ledger evidence and the registered clock. XS distinguishes stored initial membership/screen hashes from derived signal ranks. | Neither standalone review takes `--date`. They use the latest shared equity, current registration and break, mutable order statuses, and stored historical close values at the frozen boundary. XS's execution audit counts current orders; sector validates terminal states. Do **not** run a historical review against a book already stepped past D. Run both immediately after D's league step, before D+1. |
| Caches and artifacts | A fresh CLI connection scopes schema/metadata caches. The dated Markdown screen is the append-only retry anchor. | The optional research `ReplayCache` preloads market arrays, dividends, splits and current quarantines. It is not used for operational replay. Do not use a research replay, splice today's sector map, or use today's `latest.md` or a later forward report as the starting checkpoint. |

## Replay procedure

This is a **single-writer, offline** procedure on the new host. Do not run the
nightly, sync, publish, run missed AI windows or modify the original recovery
bundle. Preserve E1 separately; the four-stage replay does not run the experiment
producer or mint observations. The current branch intentionally cannot publish a
forward review under the old runtime pins.

1. Verify the final shutdown recovery bundle with `python -m tools.backup_database verify "$BUNDLE"`.
   Restore a disposable writable **book checkpoint** and its matching `data/` into
   `$WORK`, including both prior `reports/forward/*.json` and the dated screen anchors.
   Its output directories must not link into the operational checkout.
   Set `D0` to the last **verified** shared close (expected December 30, not assumed).
   No market collection or split reconciliation may have run against this book copy.
2. Each missed XNYS session needs `$CAPTURES/YYYY-MM-DD.duckdb`: an immutable,
   independently authenticated capture of the **actual operational market immediately
   after that night's reconcile and before screen**, or a proven byte-equivalent
   source. It must include all `MARKET_TABLES` in `sim/session_replay.py`, the full
   split watermarks and producer rewrite/audit evidence. Keep referenced generation
   parts with it. No forward orders or ranks are imported from it. Check completeness,
   original collector timing and source identity before accepting the digest list.
   Weekly liquidity changes, failed fetches, and collection driven by the evolving
   held and pending names matter; an unchanged December watchlist is not equivalent.
   End-of-night snapshots taken after enrichment need an equivalence proof; a cut made
   by trimming or backdating January rows is not a capture. If an input is absent,
   a control changed, or external tickets, gates, breaks or settlements intervened,
   **stop**. This branch does not acquire or synthesize missed captures.
3. After the orchestrator has authorized the runtime on the **new** host, set `THROUGH`
   to the last fully captured closed session. Set `WORK`, `CAPTURES`, `D0` and `THROUGH`
   in the environment; the paths below are private, outside the operational checkout.
   Use the released project's Python. Run this entire block again after an interruption:

```bash
set -euo pipefail
: "${WORK:?}" "${CAPTURES:?}" "${D0:?}" "${THROUGH:?}"
export WORK CAPTURES D0 THROUGH TZ=UTC
python -m tools.registration_identity
(cd "$CAPTURES" && sha256sum --check --strict SHA256SUMS)
flock -n "$WORK/.replay.lock" nice -n 10 python - <<'PY'
import os, re, subprocess, sys
from datetime import date
from pathlib import Path
from engine.lib import db
from sim import nyse
from engine.market_date import P15_BOOK_IDS, validate_league_continuity

root, captures = (Path(os.environ[k]).resolve(strict=True) for k in ("WORK", "CAPTURES"))
store, data = root / "market.duckdb", root / "data"
d0, end = (date.fromisoformat(os.environ[k]) for k in ("D0", "THROUGH"))
verified = set(re.findall(r"(?m)^[0-9a-f]{64} [ *](\d{4}-\d{2}-\d{2}\.duckdb)$",
                          (captures / "SHA256SUMS").read_text()))
with db.connect(store, read_only=True) as con:
    last = con.execute("SELECT max(e.date) FROM sim_equity e JOIN portfolios p "
                       "ON p.id=e.portfolio_id WHERE p.active AND p.id NOT IN "
                       "(SELECT unnest(?::VARCHAR[]))", [list(P15_BOOK_IDS)]).fetchone()[0]
    if not last or not d0 <= last <= end or not nyse.is_session(end):
        raise SystemExit("invalid restored checkpoint or target")
    validate_league_continuity(con, last)
days, d = [], nyse.next_session(d0)
while d <= end:
    capture = captures / f"{d}.duckdb"
    if not capture.is_file() or capture.name not in verified:
        raise SystemExit(f"missing decision-time capture: {d}; no session started")
    if d >= last:  # retry the last replay day, including either forward report
        days.append((d, capture))
    d = nyse.next_session(d)
for d, capture in days:
    subprocess.run([sys.executable, "-m", "sim.league", "--db", str(store),
                    "--data-dir", str(data), "--date", str(d),
                    "--replay-inputs", str(capture)], check=True)
PY
```

The manifest must list **every** named capture (bare filename) and referenced part; verify its
provenance separately and keep the set read-only for the entire replay and all retries.
The runner checks the exact directory and price date, observation dates, breadth,
calendar and book/report checkpoints. It refuses an amended split watermark rather
than guessing a repair. The existing screen anchor, split watermark and league
transaction make retries idempotent. An unrecoverable refusal leaves the original
backup untouched: preserve the failing copy. Do not use `--rerun`, jump a day,
rewrite an `INVALID` report or relax a comparison.

**Do not activate the replay database as the primary.** The read-side market tables
are connection-local views of each capture. The working DB contains the advancing
book state, not a restoration of January's complete producer store. A coherent final
market-and-book recovery and independent prefix/invariant verification are required
before enabling a producer. No such cutover or forward-record migration was performed.

## Verification

- On base `e199e86b`, the later directory changed the synthetic screen from five
  names to three and the month-end book from four intents to three. Independently
  changing a price basis, dividend, or quarantine also broke exact equality. The
  backward, holiday and skipped-date requests all exited zero on that code.
- `python -m pytest -q -W error tests/test_replay_asof.py tests/test_split_night_books.py`:
  all 42 final cases passed in both timezones. Covers delisting/rename/new listing, liquidity, the leverage
  exclusion, a held lot and pending order over both kinds of split, dated market
  refusal, and 16 consecutive sessions with interruption and retry. The long
  comparison exercises screen and books; it does not bypass either monitor pin.
- Same-night x86 proof: execute [`repro_replay_asof.py`](repro_replay_asof.py) twice
  with the same published snapshot and Python, once with base code on `PYTHONPATH`,
  once with the branch. Use a different nonexistent output directory each time:
  `PYTHONPATH="$CHECKOUT" python docs/history/repro_replay_asof.py "$SNAPSHOT" "$OUT"`.
  `cmp "$OLD/decisions.json" "$NEW/decisions.json"` exited zero: 888,724 identical
  bytes over six consecutive sessions, December 21 through 29. This is a bounded
  snapshot-derived universe and funded empty starting books, **not** a reconstruction
  of the live portfolios on those nights. Both unmodified registered monitors evaluated
  the December 29 immutable snapshot to exactly their published JSON. Retain generation
  `market-20261229T224849403379Z.duckdb`, its manifest/parts and the x86 decision bytes
  in private storage before retirement. Neither the database nor decisions are in Git.
- The actual replay CLI on a private checkpoint slice refused the unchanged sector pin
  before recording any order or split transition. Both prior report files remained
  byte-identical. Aggregate code-size change: product +237 lines, tests +271.

### Suite and pin evidence

`TZ=UTC python -m pytest -q -W error -n 4` and the same command with
`TZ=Asia/Singapore` each ran 7,040 cases on `8168ef7f`: **6,938 passed,
102 failed**, with identical failing IDs. All 102 passed on the unmodified
`e199e86b`. Two were real branch issues, not pins: the store-path audit and the
ticket-only book's first fill. Both were corrected in `49166831`. The final
146-case recheck per timezone (every failure, complete replay/split and store-path
tests) had **46 passed, 100 failed**, no errors or skips. Neither full suite was
repeated after the correction. `tools.metrics_snapshot --check-budget` passed.

| Remaining cases, identical in both zones | Evidence from the failures |
|---:|---|
| 93 | The exception lines in the JUnit tracebacks report `forward strategy/execution source changed` or `XS forward strategy/execution source changed`, including tests expecting a different, later validation error. |
| 2 | `test_runtime_contract_hash_covers_true_dependency` and `test_runtime_contract_hash_covers_selection_dependency` directly compare the source digest to the unchanged registered literal. |
| 3 | `test_forward_review_status_projects_safe_fields`, `test_xs_forward_status_projects_pre_signal_waiting`, `test_xs_forward_status_matches_live_pre_signal_report`: the status adapter translates the runtime hash refusal into `INVALID`. Tracing each projection reached `forward_contracts.validate_monitor_runtime`'s digest check. |
| 1 | `test_p15_registered_file_hashes_match_checkout`: the dependency closure includes the two new reader files not yet in the registration. |
| 1 | `test_registration_identity_holds_in_this_checkout`: the three pinned file contents and latest pinned-source commit differ. `python -m tools.registration_identity` lists them. |

The lane's private verification output contains `pin-failures.tsv` (one row per
test, baseline and both timezone outcomes), the JUnit reports and parity bytes.
No pin was bypassed to obtain these results.

## ARM and landing

`uv sync --frozen --extra dev --no-build --no-install-project --python-platform
aarch64-unknown-linux-gnu` in a separate target environment **installed 57 packages**
without a source build. The installed DuckDB library is aarch64 ELF.
A CPython 3.12 wheel-tag check of all **58** registry entries in
`uv.lock` (including the Windows-only dependency) found a compatible wheel on glibc
2.27 or newer; DuckDB and NumPy do not match glibc 2.24. The UI lock contains Linux
arm64 SWC, image optimization and sharp/libvips binaries and no nonoptional CPU/OS
restriction. On a private copy of the lock, `npm ci --os=linux --cpu=arm64 --libc=glibc
--ignore-scripts` installed 23 packages; both SWC and sharp were aarch64 ELF.
These were **cross-installs on x86**, not native import, build or execution tests.

An adjacent representable double changes the canonical JSON digest. Screen
means/strict trend comparisons, return rank ties and absolute floors, SQL
`SUM`/`AVG`/standard deviation, proportional buy scaling, fee/dust thresholds,
drawdown and bootstrap CI boundaries can turn a last-bit difference into a decision.
Even without a changed order, an equity float can change the frozen equity/ledger or
signal-row digest. Hashes of identical source/config bytes do not depend on the CPU.
No architecture-specific decision defect was reproduced: no rounding, thresholds,
tolerances, pins or frozen values were changed to make a comparison pass.

Before landing, reproduce the six-session byte comparison on the actual arm64 VM
against the x86 reference, with the same snapshot generation, locked CPython stack
and thread limits. Use `uv sync --frozen --extra dev` in a fresh private environment
and run the two timezone suites. Review the changed pinned files `engine/actions.py`,
`engine/screen.py`, `sim/league.py`; include the new decision readers
`engine/lib/session_inputs.py` and `sim/session_replay.py` in the applicable
identity closures. The replay refuses an unapproved forward runtime. The orchestrator
owns the combined re-pin and any authorized exact predecessor checks on the new host.
Do not merge to the retiring host or transplant a staged ledger into the official record.

# Second-wave integration | 2026-12-30

**Hold.** Integration starts from `3496a294`, the [first-wave handoff](handoff-integration-2026-12-30.md).
No active re-pin belongs on this branch. A merge records reviewed history, not release approval.

| Order | Lane and fetched tip | Disposition |
|---|---|---|
| 1 | [Landing](handoff-landing-2026-12-30.md) `0c9a691d` | `30ebf951`: additive manifest planning, final peer bytes, syntax-aware hygiene and offline rehearsal. 7,087 passed, 115 failed. Pinned source: `farm/experiment_runner.py`. |
| 2 | [Money](handoff-audit-money-2026-12-30.md) `facf4d50` | All three commits. Combined both log tails and index links. Settlement clock, book-specific actions, executed size and observable financing; no frozen fee change. |
| 3 | [Evidence](handoff-audit-evidence-2026-12-30.md) `3636bf0a` | Two commits: bounded study exits, prospective native study version, observable screen and label inputs, and synthetic invariance tests. Combined both log tails. Hold the reported flat-position checksum discrepancy for an explicit revert. |
| 4 | [Platform](handoff-audit-platform-2026-12-30.md) `8ab7873a` | Four commits: restart handling, freshness and work status, provider admission and public-read membership. Both history indexes and log entries kept. The deployer restart and provider projection diagnostics are open, not repairs. |
| 5 | [Free data](handoff-data-free-2026-12-30.md) `59397125` | Six commits: resumable SEC ZIP loading, split coverage, filing clocks, headline matching, dated listings and offline price comparison. Both log tails and indexes retained. No source activated, no price updated and no existing pin changed. |
| 6 | [Rebuild](handoff-rebuild-2026-12-30.md) `35c0574c` | Both commits: recovery evidence and fixture/smoke tooling, no pinned file. Combined log tails and indexes. Full export table checks did not establish a complete catalog, published generation or parity; the successful HTTP check used a separate fixture. |
| 7 | [Trim](handoff-trim-2026-12-30.md) `f467daaa` | Six commits: inventory, removal of inactive writers, duplicate tests, operator guides and equivalent receipt checks. Both log tails and indexes kept. No P15 membership or registered value changed. |

Of landing's failures, 114 already failed in the first wave. The new failure
`tests/test_affected_tests.py::test_only_the_reviewed_files_import_computed_names`
identified `docs/history/rehearse_landing_records.py` as an untracked dependency
in the test selector. The script alone is left out; its exact version and the
original rehearsal remain on the landing tip. The selector and its gate are unchanged.
After `35a7d930` the same selector test passed.
Landing's intermediate refresh of the already published December 30 metrics
snapshot and its index was also left out. All tracked `data/` bytes match
`3496a294`; the integration budget is checked separately.

Money: a fresh parent/tip test pair for each commit failed/passed. Before the
fixes, a fold accepted 15:59:59; a date-only delisting chose the later receipt
(31 instead of 30.94); a two-stock short understated maintenance (3,300 instead
of 3,500). These are synthetic checks, not verification of historical vendor terms.
P15 files: `engine/accounts/actions.py`, `engine/accounts/settle.py`,
`engine/actions.py`, `sim/league.py`, `sim/ledger.py`, `sim/margin.py`,
`sim/portfolio.py`, `sim/settle.py` and `sim/shorts.py`.

The same-day ambiguity check also broke the existing **four-column** legacy
ledger contract (`test_credit_dividends_pays_held_qty_times_dps`: expected 5,
raised `ValueError`). Its parent passed. The partial revert is specific to
that schema; a current captured split/dividend still refuses. All 18 targeted
dividend tests passed. This is compatibility, not verification of historical units.

Evidence pins: `engine/screen.py` (P15, XS) and `server/agent_evaluation.py`
(P15). Its out-of-suite research runner checksum is a protected test output,
not a registration pin. `test_scan_panel_cache_preserves_digest_and_is_faster`
failed on the lane tip. Reverting the removal of flat holdings from the daily
mark check restored the checksum without treating those holdings as orders:
the same test and 69 study safeguards passed. The expected digest was not
edited. Fixtures are synthetic; three public registration phases
have no executor, and the lane documents six outstanding input counterexamples.

Two concurrent-writer tests expected a label from an undated synthetic bar.
`fetched_at` was NULL, not available at the fixture's 15:05:01 cutoff. Both
cases passed before the evidence merge and failed afterward. Giving the writer
a 15:05:00 receipt kept the assertions intact and passed both; moving just that
receipt to 15:05:02 withheld both labels again. No production guard changed.

Platform P15 files: `engine/lib/driver.sh`, `engine/lib/resources.py`,
`engine/lib/snapshots.py`, `engine/run_daily.sh`, `tools/backup_database.py`,
`tools/publish_snapshot.py`. Two runtime contract tests traced three unrecognized
calls to the lane's placement of `checked_drain` outside the audited shell
directory. The unchanged helper now lives at `engine/queue_status.sh`; the
same two contracts and 100 driver, timing and unit tests passed. This shell
input of the registered nightly driver is not in the landing lane's seed patch.

Rebuild's `tools/rebuild_smoke.py` introduced direct `starlette` and `uvicorn`
imports that failed `test_direct_third_party_imports_are_declared_runtime_dependencies`.
The probe, its dedicated test/fixture and its runbook invocation are held out;
the exporter, restore instructions, lane evidence and packaging gate remain.

## Unmerged WIP

Each is one unreviewed child of the corresponding official tip:

- `landing-wip` `ad3094b9`: proposed P15/XS clocks, re-pin changes and prefix verification.
- `audit-money-wip` `c988bc75`: ledger projection, correction, conservation and cache tests.
- `audit-evidence-wip` `c3315bd9`: statistical deflation, cross-section and monthly walk-forward changes.
- `rebuild-wip` `df653e48`: resumable host, source and recovery tools with runbook and tests.
- `trim-wip` `4d8ec494`: route-byte comparison helper, inventory and expanded handoff.

# Second-wave integration | 2026-12-30

**Hold.** Integration starts from `3496a294`, the [first-wave handoff](handoff-integration-2026-12-30.md).
No active re-pin belongs on this branch. A merge records reviewed history, not release approval.

All seven tips were fetched in order, merged with two parents, tested with
`python -m tools.affected_tests --run --workers 8` and pushed separately.
The counts are the raw merge results before subsequent reversions. All seven
passed lint and compile checks. No lane status files were present; the linked
handoffs describe their own tips, not the disposition on this branch.

| Order | Lane and fetched tip | Merge | Passed / failed / skipped | Disposition |
|---|---|---|---|---|
| 1 | [Landing](handoff-landing-2026-12-30.md) `0c9a691d` | `30ebf951` | 7,087 / 115 / 0 | Additive manifest planning, final peer bytes and syntax-aware hygiene. One rehearsal script held out. Pinned: `farm/experiment_runner.py`. |
| 2 | [Money](handoff-audit-money-2026-12-30.md) `facf4d50` | `e12c0d7f` | 7,191 / 119 / 0 | Settlement clock, book-specific actions, executed size and observable financing. Legacy dividend behavior retained. |
| 3 | [Evidence](handoff-audit-evidence-2026-12-30.md) `3636bf0a` | `ab8eb42e` | 7,287 / 121 / 0 | Bounded study exits and observable screen/label inputs. Flat-position diagnostics retained. |
| 4 | [Platform](handoff-audit-platform-2026-12-30.md) `8ab7873a` | `b70d5dcb` | 7,341 / 120 / 15 | Restart handling, freshness, provider admission and public-read membership. Deployer restart and provider projection findings are not repairs. |
| 5 | [Free data](handoff-data-free-2026-12-30.md) `59397125` | `7e87792b` | 7,405 / 119 / 15 | Six offline ingestion and audit items. No source activated, no price updated and no existing pin changed. |
| 6 | [Rebuild](handoff-rebuild-2026-12-30.md) `35c0574c` | `94f2ff0d` | 7,414 / 120 / 15 | Restore evidence and fixture exporter. The HTTP probe is held out. Verified table contents did not establish a complete catalog or production parity. |
| 7 | [Trim](handoff-trim-2026-12-30.md) `f467daaa` | `67497782` | 7,399 / 120 / 15 | Inactive writers and duplicate tests removed. Retained filing validators change release bytes, not manifest membership. |

Merge conflicts were append-only BUILDLOG and history index entries; both sides
were kept. All 114 inherited failing IDs occurred in every affected run.
Four extra failures on money and evidence (one on platform) came from a linked
checkout missing its `.venv` path. All four passed unchanged at the money
merge with that path present. The 15 skips need a filesystem with user xattrs.
The code/fixture regressions are accounted for below.

## Dispositions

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

## Decision comparison

At `b9812742`, run the [six-session comparison](repro_replay_asof.py) with
`PYTHONPATH` set to that checkout, the published snapshot opened read-only,
and a new private output directory. The generation was
`market-20261229T224849403379Z`. `cmp` against the supplied
`final-nightly/decisions.json` exited 0: **888,724 identical bytes**,
SHA-256 `4fd373136fe4287d74176b5163723f8d50d816dbe22f845eafa122993b13e2fc`.
No differing field, row, table or session. This is the funded-empty-book x86
fixture, not a missing-night reconstruction or parity from a restored store.

## Single local re-pin

Starting at `b9812742` on a branch with no remote, stage the landing lane's
P15 and forward closure patches together (`3f460b89`). The deployer-recorded
predecessor remained `e199e86b`, revision 38. `tools.repin --deployed e199e86b
--check` exited 2 before applying. One `--reason-file` invocation, with the
landing rehearsal's reason, wrote source identities `24e5705e`, then revision
39 `8c8c3573`. The next check said `registration is current`;
`tools.registration_identity --base e199e86b` passed. These are local receipt
IDs only, not deployable refs. No data file changed and no runtime migration ran.

The 181-file registration differs only in `code_identity`, `revision_reason`,
`registration_revision` and `registration_sha256`. The explicit shell input
`engine/queue_status.sh` is **still outside it**. Identity success does not
approve that omission. All 181 listed digests match the checkout and their
cited source commit. The public branch has none of the local trial commits.

The second wave changes 18 existing P15 files, listed by lane above. Across
both waves, 31 existing P15 file digests differ from revision 38 before the
re-pin. In this wave E1's existing closure changes in `engine/lib/resources.py`
and `farm/experiment_runner.py`; sector changes in the nine money files, and
XS in those nine plus `engine/lib/resources.py` and `engine/screen.py`.

## Full-suite accounting

For **each tree and timezone**, run both file shards with `python -m pytest
-W error -n 8 --test-shards=2 --test-shard=N` (`N=0,1`) and separately run
`farm/research/tests`. The disjoint shards contain 3,537 and 3,990 cases;
the additional research suite contains 99. Fifteen backup tests skipped on
the RAM filesystem. Disk-backed runs with user xattrs exercised all fifteen
plus two already-counted controls. The table counts each node once.

| Tree | Timezone | Passed | Failed | What failed |
|---|---|---:|---:|---|
| Unpinned `b9812742` | UTC | 7,512 | 114 | Exactly the [first-wave failed IDs](integration-test-outcomes-2026-12-30.csv). |
| Unpinned `b9812742` | Asia/Singapore | 7,510 | 116 | Same 114, plus two disk-backed restore cases. An unchanged five-case retry passed all five. |
| Local revision 39 `8c8c3573` | UTC | 7,623 | 3 | The three cases below. |
| Local revision 39 `8c8c3573` | Asia/Singapore | 7,623 | 3 | Identical node IDs and outcomes. |

**Remaining after re-pin:**

- `tests/test_p15_registration.py::test_p15_registered_file_hashes_match_checkout`:
  the dependency closure has one extra member, `engine/queue_status.sh`. The
  recorded hashes are correct; the landing packet's file list is incomplete.
- `tests/test_p15_cleanup_rulings.py::test_holiday_reject_does_not_mature_a_session_horizon`:
  the synthetic New Year's Day rejection matures the horizon (`True`, expected
  `False`). This is the frozen clock, not an identity failure.
- `tests/test_xs_forward_review.py::test_order_after_last_shared_mark_cannot_change_verdict`:
  a later rejected order changes `ACCUMULATING` to `REVIEW-KILL` at the same
  shared mark. The unpinned failure had masked this frozen-rule disagreement.

**Intermittent, not waived:** on unpinned Singapore the disk-backed cases
`tests/test_backup_database.py::test_remote_restore_drill_restart_after_sigkill[add]`
and `[checkout]` refused a missing manifest-listed anchor in a synthetic
checkout. All five interruption points passed on a fresh disk-backed rerun;
both zones on the local trial passed all 17 disk checks. Deliberately leaving
the named file out of a separate synthetic Git commit produced the same
refusal. The original failed directories were not retained: their cause is
unproven. A passing retry is not proof of remote recovery.

## January landing order

1. Preserve the public integration ref and, independently, the private reference
   decisions, immutable comparison generation, manifest, native parts, cohort,
   verified recovery bundle and private compact-restore changes. Verify the
   copies off-host. A table-only export is not a replacement for the catalog,
   sequences and complete evidence cohort.
2. On the replacement host leave producers, scheduler and deployer off. Stage
   `origin/lane/integration-2` against the actual deployed predecessor; install
   the locked native environment. Restore to an empty destination with the disk
   reserve intact. Reverify receipt identities after transfer, retain failing
   scratch for inspection, and require publication and a read of the **restored**
   generation. Repeat the decision comparison there.
3. Hold for a reviewed P15 membership decision on the new shell input and
   prospective decisions on the P15 and XS clocks. Do not change existing
   verdicts, horizons, thresholds or trials to pass tests; do not take a WIP
   branch as an approval. Missing January observations need authentic
   decision-time inputs or the forward records stop at their last verified close.
4. Only on an authorized new-host staging branch, prepare the complete
   membership packet and perform one re-pin against the verified predecessor.
   Require a current plan, complete dependency closure, both green timezone
   suites, parity and a disposable predecessor migration rehearsal. Resolve the
   documented deployer/recovery holds before unattended operation. Only then
   use the [landing procedure](../change/deploy.md) on the replacement host.

Not verified here: native ARM, a complete production restore/publication,
private off-host transfer, actual missed-session inputs, the held-out HTTP
probe, live providers, remote CI or deployment. No sealed material, stored
verdict or live producer was used to manufacture a result.

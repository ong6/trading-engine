# BUILDLOG — trading-engine

Implementation log in the v2 format defined in [`AGENTS.md`](AGENTS.md), newest entries at the
bottom. Older entries are archived in [`docs/history/`](docs/history/README.md):
[`buildlog-archive.md`](docs/history/buildlog-archive.md) (2026-09-18 to 2026-10-31) and the
earlier logs listed in that index.

<!-- buildlog-format-v2 -->
## 2026-11-01 — Try the Nasdaq ETF route when the stock route has no data

- **Why:** the issue-batch reproduction `pytest tests/test_verify_prices.py::test_stock_no_data_tries_etf_with_same_comparison_rules` fails: only the stocks route is called. Real BAR, DGP, FNGD and VXX requests return traded histories on the ETF route.
- **What:** try the ETF route after an explicit empty stocks answer; retain both exact responses and preserve the original named gap when both routes are empty.
  Apply the existing comparison and indicative-series rules to the fallback; no share-class alias or tolerance changes.
- **Evidence:** `pytest -q -W error tests/test_verify_prices.py tests/test_tradingview_history_archive.py` exits 0 at `[100%]`; real BAR, DGP, FNGD and VXX agree over five sessions each. Required tiers report only the two expected P15 hash and registration-identity failures.
- **Metrics:** product +19 LOC; server/tools unchanged (session snapshot).
- **Next:** orchestrator acceptance after the post-r21 registration.

## 2026-11-01 — Retry proven TradingView mappings with append-only attempts

- **Why:** `pytest tests/test_tradingview_history_archive.py::test_corrected_provider_retries_refused_window_without_editing_cohort` fails with `assert 0 == 1`; a terminal original prefix blocks a proven corrected route.
- **What:** use nine proven provider corrections while keeping frozen symbols and prior attempts; partition refusal retries by the requested provider symbol.
  Retain the standard receipt and require overlapping valid closes within the verifier's existing bands before retaining corrected facts. A failed proof appends a refusal.
- **Evidence:** `pytest -q -W error tests/test_verify_prices.py tests/test_tradingview_history_archive.py` exits 0 at `[100%]`; nine real corrected requests retain receipts and append attempts with all prior rows identical. Required tiers report only the two expected P15 hash and registration-identity failures.
- **Metrics:** product +84 LOC; server/tools unchanged (session snapshot).
- **Next:** orchestrator acceptance after the post-r21 registration.

## 2026-11-01 — Wait for scoring store locks through the registered deadline

- **Why:** P15 lock lane; reproduction: `.venv/bin/python -m pytest -q -W error tests/test_p15_scoring_locks.py -k waits_past_sixty` fails all four phases with a real writer held for 65 fake-clock seconds; a valid response becomes unavailable after the 60-second write wait expires.
  The same test's `finalization-65` case also reproduces a completed run after a final store wait reaches noon.
- **What:** Apply one monotonic budget ending at the unchanged 12:00 UTC deadline to scoring's advisory locks and store opens, including response retention and finalization.
  Keep the registered 60-second retry floor, completed-sample replay and interrupted-sample refusal unchanged; no registration re-pin or unit change.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 8` has 6,653 passes; only the expected `test_p15_registered_file_hashes_match_checkout` and `test_registration_identity_holds_in_this_checkout` fail on the un-re-pinned scoring source. All eight lock cases pass, including no late finalization trace.
- **Metrics:** server +19 LOC; tools/product unchanged; tests +159 LOC (session snapshot).
- **Next:** orchestrator acceptance and the post-r21 registration revision.

## 2026-11-01 — Isolate operations digest tests from checkout receipts

- **Why:** demonstrated defect: `TRADING_ENGINE_DB=<temporary store>/market.duckdb .venv/bin/python -m pytest -q -W error tests/test_ops_digest.py::test_report_lists_every_run_and_stage_against_the_schedules` passes without a snapshot, but with the published October 15 pre-open receipt fails `assert '- trading-engine-p15-preopen: due 10-15 13:05Z' in missing`. Reproduced before the fix.
- **What:** all report tests pass their temporary database path instead of reading a checkout's published snapshot.
  The direct snapshot-receipt test also passes its temporary log directory.
  The completed October 15 receipt correctly satisfies the due window; the digest needs no change.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -o addopts=--dist=worksteal tests/test_ops_digest.py::test_report_lists_every_run_and_stage_against_the_schedules` → `1 passed` with and without the temporary published snapshot after the fix.
- **Metrics:** server/tools/product unchanged for this session.
- **Next:** nothing admitted.
## 2026-11-01 — Report new TradingView refusals without calling them failures

- **Why:** the issue-batch monitor reproduction, `pytest -q tests/test_miner_monitor.py::test_tradingview_new_refusals_degrade_status_without_claiming_failure`, reports `assert 'current' == 'issues'` after 19 newly refused windows and no failures.
- **What:** degrade the miner status when a slice adds terminal provider refusals, with a distinct refusal reason. Keep settled cumulative refusals visible without degrading a clean later slice.
  Give real failed attempts and unresolved windows precedence over refusals; retain the existing response fields and verification tolerances.
- **Evidence:** `.venv/bin/python -m tools.affected_tests --run` and `.venv/bin/python -m pytest -q -W error -n 8` both exit 0 at `[100%]`; regressions cover new refusals, clean later slices, failures and unresolved windows.
- **Metrics:** server +6 LOC; tools/product unchanged (session snapshot).
- **Next:** orchestrator review of provider mapping defects in the pinned archive and verifier.
## 2026-11-01 — Distinguish a spin-off and an offering from share splits

- **Why:** split-data lane; `tools.check_invariants --snapshot latest --only one_split_basis_per_ticker --only split_recorded_vs_restated` reproduces CTVA 2026-10-01 `skipped_already_adjusted` and GRML 2026-08-26 `unrecorded`, one regression each. SEC filings describe a Vylor share distribution and GRML's $5 offering.
- **What:** accept only GRML's offering-day false positive, with an owner and expiry; its break-day bars equal the provider and the five-session volume medians explain the flag.
  The orchestrator accepts the existing split repair for CTVA: `outcome='applied'`, ratio 6.665 is a provider history factor for a spin-off, not a share split; no spin-off action kind exists, and Vylor shares are not modelled. There are no CTVA fills, orders or positions; share effects act on nothing. No live store or registered source is changed.
- **Evidence:** `tools.check_invariants --snapshot <repaired-copy> --only one_split_basis_per_ticker --only split_recorded_vs_restated --gate` → both pass, zero regressions; copy apply changed 1,848 CTVA rows and preserved every original. Fast tier and full suite pass; the three pre-existing October 28 publication-order regressions remain in the handoff.
  Fresh-copy E1, sector and XS read paths and published-prior continuity results are identical; all stay ACCUMULATING. CTVA's current XS rank improves from 2,620 to 730, outside the top 50; no active book newly selects it. Walk-forward evidence stays current, although the database checksum changes.
- **Metrics:** server/tools/product unchanged.
- **Next:** orchestrator applies the reviewed repair after the live dry run confirms 1,848 CTVA rows.

## 2026-11-01 — Disclose the lost October 28 P15 scoring evidence

- **Why:** reproduced on the published November 1 snapshot: `tools.check_invariants --gate` reports `publication_order: regression (3 regression(s), 0 baselined)`, one October 28 window per P15 book without completed scoring. The daily-opportunity restart loop held the store; run 22 ended `deadline_start_refusal`.
- **What:** baseline only those three subjects, owned by the orchestrator and expiring 2027-04-20. The gap is real: all 66 aggregate candidate decisions and their evaluation evidence were lost; seven completed samples survive orphaned, and two returned responses lost their durable payload and usage. Actual charges are unverified.
  October 28's six fills and all three cash/close marks reconcile; October 29 has no new entries or AI exits from this scoring run. Its AI book stayed unchanged; control/hybrid executed three deterministic exits with intents written after the open. Pre-open reviewed older intents; three event windows are absent and one call was interrupted.
  Rank evaluation excludes the missing decisions (`decision_unavailable`, origin 21); book metrics include both sessions. The published evaluation report does not disclose this gap. No evidence, prices, store rows, invariant or registered value changed.
- **Evidence:** `tools.check_invariants --snapshot <published snapshot> --gate` after disclosure reports `publication_order: pass (0 regression(s), 3 baselined)`; comparison preserves every invariant's facts and every other finding. The two existing market-data regressions remain.
- **Metrics:** server/tools/product unchanged.
- **Next:** orchestrator acceptance; evaluation disclosure and late-intent review are deferred.

## 2026-11-03 — Release price moves backed by unchanged history and completed actions

- **Why:** basis-release ruling; `.venv/bin/python -m pytest -q -W error -n 0 tests/test_basis_release.py` reproduces INTC and IOVA at `assert 0 == 22` and `assert 0 == 23`, despite twenty unchanged prior closes and completed action fetches.
- **What:** release only consecutive-close holds with twenty unchanged stored sessions in incoming history, no nearby captured corporate action and an action fetch completed successfully on or after the break. Keep existing revision tolerance, split-factor bands, scalar admission and split-revision holds.
  A split neither restated nor reported by its provider can pass this rule; `split_recorded_vs_restated` and `repair_integrity` remain the backstop. The source is stacked on the held revision 21 and is not deployed.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 0 tests/test_basis_release.py tests/test_price_admission.py` exits 0 at `[100%]`; recorded-history replay releases 68/163 candidate holds and 0/6 backfill holds, using the published action snapshot.
- **Metrics:** product/engine +25 LOC; server/tools unchanged; tests +156 LOC against the branch base.
- **Next:** orchestrator acceptance and revision-21 deployment.

## 2026-11-03 — Audit the historical walk-forward timeouts without rewriting failures

- **Why:** P24 failure audit: the published snapshot and `/meta` still count 16 actionable jobs from October 19, each with `timeout: killed after 14400s`, after later weekly cohorts completed.
- **What:** Trace all 16 to the post-v2 replay slowdown and the inherited four-hour ceiling, already fixed by the queue isolation and offline dividend-projection changes.
  Eight have successful later book jobs; eight are obsolete after October 21 book retirements. Later anchors and runtime identities do not prove the original folds completed.
  Deliver per-job evidence and exact existing `engine.job_resolutions --kind cancelled` commands for the orchestrator to retire stale retries, retaining every failed row; no producer or read-model change is needed.
- **Evidence:** `PYTHONPATH=. .venv/bin/python "$WF_AUDIT_OUT/audit.py"` on the published snapshot and a jobs-only rehearsal: actionable 16 -> 0, historical 4 -> 20, failed=20 unchanged; all 1,005 job rows unchanged. The rehearsal database is removed.
- **Metrics:** server/tools/product unchanged.
- **Next:** orchestrator reviews and records the sixteen cancellation dispositions under the normal single-writer window; this lane makes no live-store write.
## 2026-11-03 — Trace pending fills to price-basis holds and provisional opens

- **Why:** stale-exposure lane; retained Yahoo bars checked against Nasdaq reproduce INTC and IOVA batches rejected despite unchanged historical prices: `admitted=0/5`, `basis_unverified` for both.
- **What:** identified the consecutive-close split-factor test as the hold: INTC fell 28.5761% on October 30; IOVA fell 35.4490% on October 29. Both match the existing band around 2/3, with no captured split action.
  ARX, BWET, IBTA, OGN and THG have November 2 bars stored with provisional open faults; Yahoo now supplies settled geometry. LXP and RAMP left the directory on November 2 and have no later provider bars; the existing five-session delisting rule first qualifies on November 6 if silence continues.
  No source or store changed. The defective admission rule is in pinned `engine/lib/db.py`, outside this lane's allowed paths; correction needs an orchestrator scope and release-rule ruling.
- **Evidence:** `PYTHONPATH=. .venv/bin/python -m pytest -q -s -W error -n 0 <session-output>/test_basis_hold_reproduction.py` → `2 failed in 0.77s`, each `assert 0 == 5`; all source bars pass scalar admission and the independent price comparison.
- **Metrics:** server/tools/product unchanged.
- **Next:** orchestrator admits the price-basis correction and its evidence-based release rule.

## 2026-11-11 — Keep schema-1 price readers on the generation hot file

- **Why:** the admitted revision-21 unblock; the new same-directory schema-1 reader test fails with `AssertionError: assert None == 1` because publication omits `schema_version`.
- **What:** publish schema-1 compatibility fields in the authenticated schema-2 manifest, pointing at the existing hot file; accept only a complete, matching compatibility pair.
  Keep generation byte verification, cold tables, lifetime pins and older schema-2 manifests working without another store copy.
- **Evidence:** `.venv/bin/python -m pytest -q -W error tests/test_publish_snapshot.py -k 'schema_one or compatibility'` → nine tests passed; the opened file's hash matches both manifest identities.
- **Metrics:** server unchanged; tools +3; product +9.
- **Next:** merge the three admitted stacked fixes, then one integrated re-pin.

## 2026-11-11 — Integrate and rehearse the revision-21 schema-1 unblock

- **Why:** the orchestrator admitted the November 3 schema-1 unblock proposal and the three stacked fixes; the new reader test reproduced the missing manifest field before the fix.
- **What:** merged current main and the P15 lock, ETF verifier/provider mapping and basis-release fixes, preserving their tests and log entries.
  Re-pinned revision 21 once through the existing runtime-then-registration sequence; all 169 P15 source files and E1/sector/XS digests agree, with registered rules unchanged.
  Published from a reduced real-data copy; the frozen reader accepted 59 latest-session rows and complete feature histories, and the opened hot file and generation hashes verified. Deleted the sandbox.
  Corrected the checklist's monthly confirmation gate and recorded both its layout and frozen-client refusals, the deploy disk shortfall, and the wider-history/expired-order operator steps.
- **Evidence:** `TZ=UTC .venv/bin/python -m pytest -q -W error -n 8` and the same command under `TZ=Asia/Singapore` → 6,700 passed each (270.42 s / 272.77 s); affected tests, Ruff, job audit and static schedule check pass.
- **Metrics:** session snapshot: server +19 LOC, tools +3, product +137.
- **Next:** orchestrator acceptance; before deploy, resolve the 44.49 GiB reserve shortfall and the separately disclosed confirmation dependency/reader amendment.
## 2026-11-12 — Continue minute capture after an invalid chunk

- **Why:** demonstrated defect: `.venv/bin/python -m pytest -q -W error -n 0 tests/test_free_massive_minute.py::test_invalid_middle_chunk_preserves_evidence_and_allows_later_chunks` fails before the fix with `engine.free_sources.FreeSourceError: Massive minute open is invalid`; the middle chunk aborts the manifest.
- **What:** preserve rejected raw responses before parsing, retain chunk failure context and reasons, and continue to later chunks without loading rejected bars.
  Retry a failed chunk at most once per run, no sooner than one hour after its last failure, using the shared provider limiter. Finished failures exit 1 with an incomplete summary and no completion marker.
  Read successful-load keys once and skip those chunks with one resume summary, avoiding repeated raw-page parsing and per-chunk resume logs.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 8` → `[100%]`, exit 0 (6378 tests); the fast tier also exits 0. The rate-limited VIDA probe returns three bars with zero OHLC, correctly rejected.
- **Metrics:** tools +71 LOC; server/product unchanged (session snapshot).
- **Next:** nothing admitted.

## 2026-11-12 — Repair splits skipped before post-ex-date bars arrived

- **Why:** `.venv/bin/python -m pytest -q -W error -n 0 tests/test_repair_integrity.py::test_skipped_split_is_restated_only_with_source_evidence` fails for `skipped_no_bars`: `assert [] == [('AAA', True), ('BBB', False)]`; a retained no-bars adjustment hides repairable history.
- **What:** Admit that recorded outcome to the existing split repair selection.
  Keep the complete source-history proof, mismatch refusal, audit trail and idempotence.
  On a published-snapshot copy, all six ETFs are repaired, five quarantines resolve and invariant regressions fall from six to zero. No touched file is P15-pinned.
- **Evidence:** `.venv/bin/python -m engine.repair_integrity --db <private-copy> --steps splits --since 2026-11-01 --apply` reports `candidates: 6, proven: 6, rows_changed: 28958`; affected tests and the full suite pass.
- **Metrics:** server 0, tools 0, product +1 LOC; tests +5 LOC.
- **Next:** nothing admitted.

## 2026-11-12 — Merge current main into storage revision 21

- **Why:** the orchestrator admits current main, including minute-capture recovery and no-bars split repair, into the undeployed revision 21.
- **What:** merge both fixes and current data; retain both sides' BUILDLOG entries in date order.
  Combine minute failure recovery with revision-21 raw-payload sealing; its inherited plain-file assertion fails with FileNotFoundError on a converted store, so read the preserved bytes through the payload reader.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 0 tests/test_free_massive_minute.py tests/test_repair_integrity.py` → 26 passed.
- **Metrics:** merge includes upstream deltas; integration adaptation unchanged in code LOC.
- **Next:** archive capacity amendment and bounded no-bars split retry.

## 2026-11-12 — Give archives a volume-sized cap and recovery reserve

- **Why:** admitted revision-21 capacity amendment; the new dispatch tests reproduce a 90 GiB archive refusal and dispatch with one byte less than the store reserve plus two primary files; the warning still trips at 60 GiB.
- **What:** raise the total archive hard cap to 120 GiB and the live-store soft warning to 90 GiB, preserving the former 60:80 proportion.
  Before archive dispatch require 70 GiB plus twice the primary and WAL on their own filesystem; keep the root check and leave refused jobs pending with the reason logged.
  These are operational capacity settings, disclosed with revision 21; no statistical registered value changes.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 0 tests/test_queue_runner.py` → dispatch boundaries, pending state and volume/WAL accounting pass.
- **Metrics:** final session snapshot: server 0, tools 0, product +59 LOC (both code fixes and runtime file-set additions).
- **Next:** bounded nightly retry for no-bars split skips.

## 2026-11-12 — Retry no-bars split skips after accepted bars arrive

- **Why:** admitted revision-21 retry; `.venv/bin/python -m pytest -q -W error -n 0 tests/test_actions.py -k 'nightly_retries_no_bars or nightly_no_bars_source'` fails: proven history leaves `rows_restated=0`, and the retry source-call list is empty.
- **What:** retry at most three recorded no-bars splits per reconciliation, only after accepted post-ex-date bars exist.
  Reuse repair-integrity candidate, full-history proof and application helpers; mismatch, empty history or source failure keeps the skip and quarantine and logs the refusal. No outer provider retry loop.
  Successful restatement resolves the split quarantine and preserves originals; later reconciliation is idempotent.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 0 tests/test_actions.py tests/test_repair_integrity.py` → proof, refusal, no-post-bar, bound and idempotence cases pass.
- **Metrics:** final session snapshot: server 0, tools 0, product +59 LOC (both code fixes and runtime file-set additions).
- **Next:** correct the deploy checklist and re-pin the integrated revision once.

## 2026-11-12 — Correct revision-21 capacity and consumer deploy gates

- **Why:** orchestrator-admitted checklist corrections, backed by the capacity and private-consumer audits.
- **What:** confirmation 287 is closed by the October 30 commitment on its November 3 PENDING epoch; its timer was disabled today and its frozen code is preserved.
  Record live-287 compatibility and its diagnostic exception-name change, with read-only window checks; express the deploy reserve as primary plus WAL, and require a new pre-image after today's live split repair.
  Add the parent-queue archive drain and earnings/Friday evidence verification; expose the TradingView pause as an explicit orchestrator yes/no sign-off.
- **Evidence:** `git diff --check` → clean; the documented postflight command's help confirms read-only verification and the parent queue command retains normal admission.
- **Metrics:** code unchanged.
- **Next:** finalize the single runtime-then-P15 re-pin and repeat rehearsal and acceptance checks.

## 2026-11-12 — Finish the revision-21 capacity and retry integration

- **Why:** the orchestrator admits the capacity setting, source-proven nightly retry and checklist corrections into the undeployed revision-21 re-pin.
- **What:** merge current main, retain both fixes and log histories, and freeze P15's complete 175-file import closure plus E1/sector/XS runtime identities with their deployed predecessors unchanged.
  The new reduced real-data generation passes the unchanged T4 reader and exact file verification; its sandbox is deleted. Confirmation 287 remains closed and frozen; live-287 compatibility and post-deploy archive recovery are documented.
  Record today's eight deploy pre-flights; the 70 GiB plus three-primary reserve guard now passes, while merge, quiescence and TradingView yes/no remain with the orchestrator.
- **Evidence:** `TZ=UTC .venv/bin/python -m pytest -q -W error -n 8` and `TZ=Asia/Singapore .venv/bin/python -m pytest -q -W error -n 8` → 6,717 passed each (316.97 s / 306.79 s); required affected, lint, audit and identity checks pass.
- **Metrics:** session server 0, tools 0, product +59 LOC; relative to the prior published snapshot, merged upstream adds tools +69 and product +1.
- **Next:** orchestrator acceptance, main merge and deployment after the documented window pre-flights.

## 2026-11-12 — Finish minute capture with evidenced terminal rejections

- **Why:** `.venv/bin/python -m pytest -q -W error -n 0 tests/test_free_massive_minute.py -k 'cooldown or identical_parser or changed_response or terminal_marker'` fails before the fix: cooldown returns exit 1 (`assert 1 == 75`), and repeated parser rejections never become terminal (five failing cases).
- **What:** wait for the earliest failed-chunk cooldown when it fits the runtime bound; otherwise pause with exit 75.
  Three byte-identical responses rejected by the parser for the same reason over at least 48 hours become terminal, with immutable attempt evidence and an explicit operator retry.
  Complete loaded-or-terminal manifests with a rejection count/list and distinct marker status; clean-capture identity reads exclude those markers. No touched file is P15-pinned.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 8` → `[100%]`, exit 0; affected tests and all 21 minute-capture tests pass.
- **Metrics:** tools +118 LOC; server/product unchanged; tests +181 LOC (session snapshot).
- **Next:** nothing admitted.

## 2026-11-12 — Rotate and expire automatic no-bars split retries

- **Why:** orchestrator round-two review; `.venv/bin/python -m pytest -q -W error -n 0 tests/test_actions.py -k 'rotates_past_permanent or ages_out_without'` reproduces starvation (`NEW` is absent from the source calls) and fetches for two 61-day-old skips; a 21-row fixture also exposes weekend starvation in a calendar-day rotation.
- **What:** rotate three-candidate groups by a UTC weekday index, matching the Monday–Friday nightly; every member of a fixed eligible set gets its turn within ceil(count/3) scheduled nights while eligible.
  Retry only ex-dates from today minus 60 days through today; older skips remain available to manual repair and count once in the run summary without individual age-out logs.
  Keep the three-history bound, complete source proof, refusal watermark/quarantine and successful-restatement idempotence.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 0 tests/test_actions.py tests/test_repair_integrity.py` → fairness, expiry, source-proof and existing action tests pass.
- **Metrics:** round-two snapshot: server 0, tools 0, product/engine +22 LOC; tests +91.
- **Next:** the single runtime-then-P15 re-pin, followed by all requested acceptance checks and reduced rehearsal.

## 2026-11-12 — Finish revision-21 retry fairness acceptance

- **Why:** the orchestrator's round-two starvation and infinite-retry defect is reproduced and admitted into the undeployed revision-21 re-pin.
- **What:** verify that five permanent refusals cannot hide the provable sixth split, that every member of a 21-row fixed eligible set gets a weekday turn, and that aged-out skips produce no provider fetch or individual age-out log.
  Re-pin sector/XS and the complete 175-file P15 closure once; E1's recomputed digest and all deployed predecessors stay unchanged. The same reduced real-data rehearsal passes with 122.9156 GiB minimum sampled free space; its sandbox is deleted.
  Update the checklist's pins and evidence, with the deployment gates still owned by the orchestrator.
- **Evidence:** `TZ=UTC .venv/bin/python -m pytest -q -W error -n 8` and `TZ=Asia/Singapore .venv/bin/python -m pytest -q -W error -n 8` → 6,728 passed each (317.32 s / 313.58 s); affected, Ruff, job/static schedule audits and identity checks pass.
- **Metrics:** round-two server 0, tools 0, product +22 LOC; the supplied upstream merge also adds tools +118 and tests +181 versus the round-one snapshot.
- **Next:** orchestrator acceptance and the documented merge/deploy window pre-flights.

## 2026-11-13 — Restore TradingView collection through the deployment lifecycle

- **Why:** owner collection decision and orchestrator revision-21 admission; `.venv/bin/python -m pytest -q -W error -n 0 tests/test_storage_r21_ops.py tests/test_schedule_contract.py tests/test_queue_runner.py tests/test_install_automation.py -k 'host_tradingview or host_accepts_active or schedule_state_follows or pending_job_1006 or stage_installs'` fails five cases: enabled release is skipped/refused, schedule and staging stay disabled, and job 1006 sees collection disabled.
- **What:** restore the collection flag and revision-20 timer/service registration; schedule, staging and release follow the one flag.
  Quiesce TradingView with every managed producer and resume it at release; preserve explicit pause tests and parent-queue dispatch for job 1006.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 0 tests/test_storage_r21_ops.py tests/test_schedule_contract.py tests/test_install_automation.py tests/test_miner_monitor.py tests/test_tradingview_history_archive.py tests/test_stage_timings.py tests/test_service_units.py` → `[100%]`, exit 0; the corrected parent-queue suite also passes.
- **Metrics:** server +14 LOC, tools -1 LOC, product unchanged; final snapshot follows acceptance.
- **Next:** restore the retained option and macro collection flags.

## 2026-11-13 — Retain revision-20 option and macro collection

- **Why:** owner collection decision and orchestrator revision-21 admission; `.venv/bin/python -m pytest -q -W error -n 0 tests/test_signals.py tests/test_free_massive_options.py -k 'registered_config or unread_macro'` fails both cases with `assert False is True` before the flag changes.
- **What:** turn on the existing Massive options switch and the five-series macro switch; retained readers, parsers and storage paths need no restoration.
  Preserve explicit pause coverage and verify enabled collection through recorded-response option tests and macro parser fixtures.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 0 tests/test_queue_runner.py tests/test_signals.py tests/test_free_massive_options.py` → `[100%]`, exit 0; all five macro parsers and recorded option responses pass.
- **Metrics:** server/tools/product unchanged; tests add enabled and paused parser coverage.
- **Next:** correct the checklist and perform the single revision-21 re-pin.

## 2026-11-13 — Apply the owner collection decision to the revision-21 checklist

- **Why:** owner decision at about 03:40 UTC: "why pause trading view? just get data as much as you need"; the orchestrator admits retaining all three revision-20 collection paths.
- **What:** remove TradingView YES/NO sign-off while preserving every window rule; document TradingView quiescence and release plus normal parent-queue dispatch for job 1006.
  Retain publish-on-change and its weekend rules; record the owner decision in feedback, product and scope, with the existing options timer hold unchanged.
- **Evidence:** `git diff --check` → clean; static schedule check reports `schedule contract: ok (static)`.
- **Metrics:** code unchanged.
- **Next:** the single P15 revision-21 re-pin, then required acceptance checks.

## 2026-11-13 — Re-pin revision 21 over the retained collection paths

- **Why:** owner-directed collection amendment to undeployed revision 21; pre-pin registration identity fails because committed `engine/signals.py` differs from the previous closure.
- **What:** hash the same 175-file P15 closure once, bind its last source change and rewrite collection/schedule disclosure with the November 13 owner decision.
  E1 v8, sector v12 and XS v23 keep their prior digests, file sets and deployed predecessors because none of their pinned files changed.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 0 tests/test_p15_registration.py tests/test_registration_identity.py tests/test_experiment_runner.py tests/test_forward_review.py tests/test_xs_forward_review.py` → `[100%]`, exit 0.
- **Metrics:** code unchanged.
- **Next:** run affected tests, both full timezone suites and the remaining rehearsal/audit commands.

## 2026-11-13 — Finish revision-21 collection acceptance

- **Why:** the owner rejects all collection loss relative to revision 20; the orchestrator admits the retained flags, deploy lifecycle and single undeployed revision-21 re-pin.
- **What:** verify normal TradingView parent dispatch, deploy quiescence/release, retained option capture and all five macro parser paths; preserve each pause switch and publish-on-change.
  Record both full timezone suites and ten stub deploy/rollback cases; the disposable-home installer audit has no errors and proposes no TradingView stop/disable. The direct worktree context refusal is retained verbatim.
- **Evidence:** `TZ=UTC .venv/bin/python -m pytest -q -W error -n 8` → 6,740 passed (279.61 s); Asia/Singapore also 6,740 passed (279.59 s), zero failures/errors/skips; affected, Ruff, job/schedule and identity checks pass.
- **Metrics:** session server +14 LOC, tools -1 LOC, product unchanged; tests +193 LOC.
- **Next:** orchestrator acceptance and the documented merge/deploy window pre-flights.

## 2026-11-13 — Repair revision-21 predecessor migration and prove readers before release

- **Why:** the orchestrator reproduced XS rejecting the deployed report because only `runtime_contract_files` differs; the sector closure differs the same way, and deploy omitted the checklist's pre-release reader proofs.
- **What:** pin literal deployed sector/XS file lists independently, retaining the exact digest and every published-evidence comparison; migrate to the current closure and refuse added, missing or reordered predecessor files.
  Copy deployed frozen-runtime fixture blocks and verify continuity on disposable databases; E1's deployed file list and recomputed digest already match, so its source is unchanged.
  Run both unchanged read-only checklist proof blocks after reader verification, save their output and keep producers quiesced on either failure; all 13 deploy/rollback rehearsal cases pass.
  Re-pin sector/XS and the same 175-file P15 closure once, preserving every frozen setting. The published reports pass their metadata guards; `con=None` then reaches database evidence evaluation and cannot return a migrated report.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 8 tests/test_forward_review.py tests/test_xs_forward_review.py tests/test_experiment_runner.py tests/test_forward_cost_break_continuity.py tests/test_r15_integration.py tests/test_sector_forward_status.py tests/test_xs_forward_status.py tests/test_storage_r21_ops.py` → 162 passed; Ruff, job/static schedule and registration identity pass. Full/affected gates remain incomplete at 99%; diagnostic stacks show generated account-delivery tests in DuckDB operations, and a one-thread standalone seed passes.
- **Metrics:** server 0, tools 0, product +96 LOC; tests +210 LOC.
- **Next:** blocked: orchestrator selects a permitted runner for the unfinished full/affected gates and clarifies the database-dependent published-report proof; merge/deploy gates remain closed.

## 2026-11-13 — Name the orchestrating setup without a model version

- **Why:** owner feedback of 2026-11-13 (`docs/feedback.md`), after a prompt audit of the agent docs.
- **What:** `AGENTS.md` says Claude directing Codex or other sessions, and the closing heading drops
  "(unchanged)". No rule, gate or registered file changes.
- **Evidence:** `.venv/bin/python -m pytest -q tests/test_operating_contract.py tests/test_public_hygiene.py` passes.
- **Metrics:** unchanged.
- **Next:** nothing admitted.

## 2026-11-13 — Accept revision 21 and record the closed confirmation timer as disabled

- **Why:** revision-21 deploy (owner, 2026-11-13: deploy without holding); reproduction: with this
  branch `python -m tools.schedule_contract_check --live` reported `not-enabled: confirm-287.timer`,
  which the deploy's before-release schedule gate refuses.
- **What:** the orchestrator ran both timezone suites outside the writer's sandbox (green) and
  replayed the sector and XS runtime migrations on the latest published snapshot against the live
  published reports (both migrate). The schedule contract now lists the closed trial-287
  confirmation timer and service as disabled, matching the host since 2026-11-12.
- **Evidence:** `python -m tools.schedule_contract_check --live` → only `not-installed:
  trading-engine-publish-on-change.timer`, which the deploy installs before its gate.
- **Metrics:** unchanged.
- **Next:** merge to main and deploy revision 21 by its checklist.

## 2026-11-13 — Deploy revision 21 (storage generations, capacity, retained collection)

- **Why:** owner direction of 2026-11-13 to deploy without holding; the old 80 GiB cap had refused
  four archive jobs nightly since 2 Nov.
- **What:** merged `72d4459b` and ran `ops/storage-r21/deploy.sh` from 05:48 UTC: backup, schema
  migration, E1/sector/XS runtime migrations, first generation and the trial-375 reader proof passed.
  The live-287 import proof stopped the script: its block resolves `massive_287` from
  `trading-alpha/live`, but the module is in `trading-alpha/research`. The orchestrator reran that
  proof with the path corrected (pass), ran the schedule gate and released at 07:02 UTC. Release
  dropped the two news-scraper cron lines the contract requires; they were restored from the
  pre-deploy crontab before the released check passed. Receipts: `~/.local/state/r21-deploy/`.
- **Evidence:** every command in the checklist's "Verify after release" block exits zero;
  `/health` serves `x-generation-stale: false`; registration identity passes.
- **Metrics:** unchanged since the merge snapshot.
- **Next:** drain archive jobs 1006/1007/1009/1014; fix the proof path and the crontab release defect.

## 2026-11-13 — Recover basis-held history before nightly and exact-label retries

- **Why:** retained XP gap reproduction on deployed main: `pytest -q tests/test_basis_recovery.py`
  fails all five cases; five-day and exact-day requests cannot supply the required prior overlap.
- **What:** select history for unresolved basis holds from twenty stored sessions before the
  earliest held date; admit it through the unchanged proof, then retry exact labels.
  Context requests share the existing twenty-request label budget and run once per ticker.
  XS accepts the literal deployed revision-21 predecessor; revision-22 expectations and release index updated.
- **Evidence:** `pytest -q tests/test_basis_recovery.py` passes five cases; retained replay
  releases 0/34 nightly names and XP (five exact dates); SGRY lacks successful action evidence.
- **Metrics:** server +29, tools unchanged, product +39 LOC.
- **Next:** orchestrator deploys revision 22 with the explicit XS runtime migration.

## 2026-11-13 — Preserve external cron entries at automation release

- **Why:** `pytest -q tests/test_install_automation.py::test_release_preserves_external_lines_inside_the_managed_block`
  fails on deployed main: both news-scraper lines inside the managed markers disappear.
- **What:** replace only installer-owned entries and generated comments; retain external lines
  even when they were inserted inside the old managed block.
- **Evidence:** `pytest -q tests/test_install_automation.py` passes, including preservation at
  the release mutation boundary and idempotence after rendering the retained external lines.
- **Metrics:** server unchanged, tools +7, product unchanged LOC.
- **Next:** orchestrator deploys revision 22 with the explicit XS runtime migration.

## 2026-11-13 — Use the supported yfinance exception setting

- **Why:** `pytest -q tests/test_incremental_history.py` reproduces the installed provider's
  deprecated argument warning in both prior debug states and the unscoped exception setting.
- **What:** scope the provider's supported hide-exceptions setting to each exact history call
  and restore it on success or error; keep the request arguments and bounded retry unchanged.
- **Evidence:** `pytest -q -W error tests/test_incremental_history.py` passes four cases using
  installed yfinance: no deprecated warning, errors raise, one retry, both settings restored.
- **Metrics:** server +7, tools unchanged, product unchanged LOC.
- **Next:** orchestrator deploys revision 22 with the explicit XS runtime migration.

## 2026-11-13 — Revision 22 deployed

- **Why:** the revision 22 release note (`docs/revision-22-basis-recovery.md`) asks for a
  deploy in a release window with producers idle; the archive queue drain had finished.
- **What:** merged revision 22 to main, pulled it into the live checkout, ran the XS runtime
  contract migration (now v23, verdict still `REVIEW-KILL`) and re-applied the installer.
  Both external news-scraper cron lines survived beside the six engine lines.
- **Evidence:** `python -m tools.check_invariants --snapshot latest` exits 0; `/health` is 200
  and `/meta` shows no `INVALID` forward record. `tools.schedule_contract_check --live` still
  reports one violation that predates the deploy: the 07:42 UTC TradingView history run
  failed while the queue drain held the store.
- **Metrics:** unchanged.
- **Next:** nothing admitted; the next scheduled incremental and label run performs recovery.

## 2026-11-19 — Revision 23: unblock the nightly and recover stalled drivers

- **Why:** reproduced defects. The 2026-11-13 nightly hung in `server.p15_incremental_collect`
  for five days holding the store (stack: `_basis_unverified`, DuckDB workers idle); the same
  run on a store copy hung at the same statement within four minutes. Massive daily capture
  has failed since 11-17 on a `DELAYED` envelope. Owner asked for self-recovery.
- **What:** the basis-hold query runs as two statements instead of one UNION ALL over the
  registered frame; Massive grouped-daily accepts `DELAYED`; a ten-minute driver watchdog
  terminates a cron run idle past its runtime on two passes (never lock waiters) and starts a
  bounded catch-up nightly. P15 revision 23; E1, sector and XS accept their published
  revision-22 digests for an explicit migration (rehearsed on a store copy: digest-only diff).
- **Evidence:** the fixed collector on the same store copy finished (`market_date 2026-11-18`).
- **Metrics:** tools +1 module (`tools/driver_watchdog.py`); production otherwise unchanged.
- **Next:** deploy, run the three runtime migrations, then a catch-up nightly before 14:05 UTC.

## 2026-11-19 — Revision 24: keep the league and the P15 window on one session

- **Why:** reproduced on the live store. After the stalled nightly was terminated, P15
  scoring ran first and marked the P15 books for 2026-11-13; the catch-up nightly then stopped
  at market-date (`active portfolio checkpoints disagree: 2026-11-12, 2026-11-13`), and the
  league step treated those P15 marks as 11-13 being stepped for every book.
- **What:** outside a rerun the league's done-guard ignores P15 marks; the P15 window waits
  (`waiting_for_league`) until every active league book has stepped the session; the watchdog
  starts P15 scoring after a finished catch-up. Sector and XS re-pinned for migration.
- **Evidence:** store-copy rehearsal: P15 book rows identical across the 11-13 league step;
  13, 16, 17 and 18 Nov stepped; market-date `2026-11-18`.
- **Metrics:** unchanged.
- **Next:** deploy, migrate, replay 13–18 Nov on the live store, then the nightly stages.

## 2026-11-20 — Record the twelve lost November P15 scoring windows

- **Why:** R25 integrity reproduction: the November 20 snapshot reports 19 regressions;
  revisions 23 and 24 explain the irrecoverable November 13, 16, 17 and 18 scoring loss.
- **What:** accept only those four dates for the three named P15 books, under the existing
  `window_without_scoring_run` class. No scoring backfill or invariant rule changed.
  The six unrecorded-split alerts retain identical fetched closes on both sides of their moves.
  EMBJ's recorded 4:1 split has post-ex bars now; the bounded retry selects it on November 20.
  Split alerts remain visible: current source history is unavailable for the repair proof.
- **Evidence:** `python -m tools.check_invariants --snapshot store/snapshots/market-20261120T074859716512Z.duckdb --engine-root .`
  reports 7 regressions, down from 19; publication order has 0 regressions and 15 baselined rows.
- **Metrics:** server/tools/product LOC unchanged.
- **Next:** obtain current source history, rehearse EMBJ's existing evidence-gated repair and
  adjudicate the six remaining split-sized moves before deployment.

## 2026-11-20 — Accept six source-confirmed market moves in the split baseline

- **Why:** R25 round-two orchestrator adjudication: fresh Yahoo/yfinance history agrees
  with the stored closes and reports no splits since September 1 for the six flagged names.
- **What:** accept only NVEC October 22, AMUU/KORU/MUU/UVXY November 5 and APPS November 10
  under `split_recorded_vs_restated` / `unrecorded`, expiring January 20, 2027.
  Each reason records the provider check and unchanged retained observations, with no nearby
  split row or rewrite audit. The supplied table is retained in lane output as
  `provider-check-2026-11-20.md`; the invariant rule and all prices are unchanged.
- **Evidence:** `python -m tools.check_invariants --snapshot store/snapshots/market-20261120T074859716512Z.duckdb --engine-root .`
  reports 1 regression (EMBJ), down from 7; `split_recorded_vs_restated` has 0 regressions.
- **Metrics:** server/tools/product LOC unchanged.
- **Next:** EMBJ is expected to clear through the bounded source-proven retry after the
  2026-11-20 nightly; the orchestrator will verify the newly published snapshot. No EMBJ exception.

## 2026-11-20 — Scope hourly operations findings to the engine

- **Why:** owner-directed digest repair; four regression tests on the unchanged source fail:
  unrelated services fail the digest/contract, expected off-hours publication warns, and old
  noise returns as a daily chronic reminder.
- **What:** share engine ownership between the schedule check and digest; retain declared
  dependencies, engine commands and every store-holder check. Exclude expected off-hours
  publication from warning counts and remove its old chronic reminders.
  Replay the captured hour: five contract violations become zero, warnings 29 become 27;
  WARN remains for settlement retries and TradingView failures. Weekend receipts replace old
  failures; the two unchecked held names correctly keep price verification partial.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 0 tests/test_ops_digest.py tests/test_schedule_contract.py`
  → 207 pass. Both timezone suites: 6,762 pass, 27 fail; baseline reproduces six watchdog
  lock failures and a representative API hang. Full acceptance remains blocked.
- **Metrics:** session server +36, tools +63, product unchanged LOC; snapshot budget passes.
- **Next:** orchestrator verifies full acceptance in its runner, then merges and deploys.

## 2026-11-20 — Restore workspace ownership in the hourly digest

- **Why:** orchestrator round 2; the current head fails restored workspace/overlay checks,
  loses command-owned warning history, hides ignored wrappers and silently degrades discovery.
- **What:** use every declared workspace marker and slice, restore strict overlay assertions,
  and carry observed command/stop/timer ownership into history and reports.
  Name ignored units and loaded overlay dependencies; failed or incomplete discovery keeps WARN.
  Render the same metrics with the actual overlay: 23 runs, 27 warnings, no contract violations;
  prepare removal of the unrelated notes-sync declarations for the orchestrator.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 0 tests/test_ops_digest.py tests/test_schedule_contract.py tests/test_operating_contract.py tests/test_public_hygiene.py`
  → 252 pass; restored/new checks fail on the preceding head. Ruff and metrics budget pass.
- **Metrics:** session server +1, tools +54, product unchanged LOC.
- **Next:** orchestrator updates the local overlay and runs full acceptance before deployment.
## 2026-11-20 — Hand snapshot capture lock ownership to the publisher

- **Why:** revision-25 snapshot brief; `pytest -q -n 0 tests/test_drivers.py::test_snapshot_releases_producer_lock_after_capture_keeps_run_guard` fails on main with `BlockingIOError` after capture: the driver parent and tee still hold fd 9.
- **What:** explicitly unlock the shared fd 9 before publishing; the publisher acquires producer locks only for capture. A separate running lock excludes overlapping drivers through the done marker, and the watchdog observes that guard and defers catch-up.
  The digest reader is outside the authorized scope and still reports the tail interrupted; its proposed guard-reader change remains blocked on scope approval. Weekly drivers have no held-lock publisher invocation.
- **Evidence:** `pytest -q -n 0 'tests/test_drivers.py::test_snapshot_releases_producer_lock_after_capture_keeps_run_guard[locks]' tests/test_driver_watchdog.py::test_watchdog_observes_snapshot_tail_and_defers_catch_up` → two passed; the digest variant fails until its reader changes.
- **Metrics:** lane delta: server 0, tools +5, product 0 LOC; tests +123.
- **Next:** orchestrator admits the status-reader change and completes capture rehearsal with enough free space.

## 2026-11-20 — Verify snapshot multisets with counts and one containment pass

- **Why:** P24 nightly-speed and the revision-25 snapshot brief admit an output-identical removal of the reverse EXCEPT ALL pass.
- **What:** count both relations exactly and retain source EXCEPT ALL generation; equal cardinality plus containment proves multiset equality. Count verified cold rows from the actual source.
  Document the schema-v2 metric names: cold_verification_seconds covers all tables, while cold_verification_rows reports only cold rows.
- **Evidence:** `pytest -q -n 0 tests/test_publish_snapshot.py::test_semantic_equality_multiset_property` → 105 multiset cases pass, including duplicates, NULLs and empty relations; final focused five-test runs pass under both timezones.
  Both checks pass on the same verified 160-table, 99,904,744-row generation copies: 1,000.94 → 552.24 seconds (44.8% less). Both cold sides are Parquet views, so this is not a full publication-stage timing.
  Full capture refused its unchanged 70 GiB reserve (67.1 GiB free, 33.7 GiB additional need); both full suites and the affected tier stalled at 98% and were interrupted, with failures observed.
- **Metrics:** lane delta: server 0, tools +12, product 0 LOC; tests +72; the combined metrics snapshot passes budget.
- **Next:** orchestrator resolves the reader scope and completes full capture, publication timing and timezone suites before the shared re-pin.

## 2026-11-20 — Revision-25 round two: publication retries and observer capture waits

- **Why:** orchestrator journal evidence shows every daytime capture timing out at 25 minutes; the 17:15 hourly observer gives up after 60 seconds inside a roughly 120-second capture.
  `pytest -q -n 0` on the new timeout, failure-backoff, observer-lease and digest regression cases fails before the fix: 25-minute timeout, immediate second failure, 60-second lease, and interrupted digest status.
- **What:** the digest reads the running guard through the done marker. Publish-on-change gets 45 minutes (16 minutes above the recorded 29-minute stage); its single oneshot and publication mutex prevent timer overlap.
  Durable attempt state backs off an hour after failure, or an hour after detecting a killed attempt; ordinary producer contention remains a skip. Both P9 cadences wait up to 300 seconds with one shared store deadline inside the ten-minute unit.
  P15 pre-open already has a sufficient deadline-bound wait; events exclude capture with the nightly guard across lease releases. The out-folder rehearsal checks the reserve, full publication, concurrent writer access and post-capture failure preserving the served generation.
- **Evidence:** `pytest -W error -n 0 tests/test_publish_snapshot.py -k 'publish_on_change or semantic_equality or writer_wins or publication_tail'` → 12 passed; another 320 focused tests pass in each timezone. Ruff and metrics budget pass; full suite and full-store rehearsal stay with the orchestrator.
- **Metrics:** round-two delta: server +23, tools +60, product 0 LOC; tests +165.
- **Next:** orchestrator runs the full source-copy rehearsal and suite, then performs the shared registration revision.

## 2026-11-20 — Revision-25 final round: inherited capture lock and retention guard

- **Why:** orchestrator round-three review; regressions on b1d050ac fail for the missing inherited-fd hand-off, corrupt/non-UTC backoff markers, and quiet snapshot-tail retention. The current real producer-lock error path already passes its new PublicationBusy test.
- **What:** retain the inherited nightly descriptor through capture and explicitly unlock its shared open description afterward, including parent/tee aliases; all early exits unlock it too. The running guard still covers the tail.
  Invalid backoff state expires with a warning. Retention uses the shared running-guard reader; the repo audit found no other missed nightly-liveness reader. The rehearsal reports wall time at verified nice 19 and margin against 45 minutes.
  Real kernel/queued-writer and DuckDB lock-error tests close the coverage gaps. Watchdog fixtures acquire their flock before exec so the real holder stays visible in a PID namespace and test-owned children are cleaned up.
- **Evidence:** `pytest -W error -n 0 tests/test_publish_snapshot.py` → all 85 publication cases pass (UTC 84 plus the added real-DuckDB case; Singapore 85); another 349 focused cases pass in each timezone. Ruff, rehearsal compilation/real priority helper and metrics budget pass; full suite stays with the orchestrator.
- **Metrics:** final-round delta: server 0, tools +34, product 0 LOC; tests +198.
- **Next:** orchestrator runs the quiet-window full-store rehearsal and full suite, then performs the shared re-pin.

## 2026-11-23 — Admit P25: continuous deploy, docs and code cleanup

- **Why:** owner instruction of 2026-11-23 (deploy merged work, clean docs and code, short
  backup history, UI frozen); P25 plan opened as active.
- **What:** add `docs/plans/p25-ship-autodeploy-cleanup.md` and its index row; put P25 first in
  `docs/product.md` "Focus now" with the UI frozen.
- **Evidence:** `.venv/bin/python -m tools.affected_tests --run` passes.
- **Metrics:** unchanged.
- **Next:** integrate batch B and issue registration revision 25.
## 2026-11-20 — Keep API liveness independent of snapshot verification

- **Why:** revision-25 API latency reproduction on a published snapshot copy: cold
  `server.main.health()` takes 10.13 s, including 9.97 s hashing 7.31 GiB of generation files;
  the digest times out after 5 s. A verified generation's `/meta` takes 1.12 s.
- **What:** make liveness an async, in-memory response; verify the first generation at
  startup and pre-verify publications in a separate worker through the unchanged read gate.
  Metadata is identical before/after and matches the captured JSON shape; normal requests
  take 1.57 s, but a request racing publication verification still takes 10.83 s.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 0 tests/test_api_latency.py tests/test_server_routes.py tests/test_meta_projection.py tests/test_server_db.py`
  → 130 passed with a runner-only asyncio wakeup workaround; three regressions fail on main.
  Both full timezone suites: 6,778 passed, six unchanged watchdog failures because the runner
  hides inherited shell locks from `/proc/locks`; one failure also reproduced on main.
- **Metrics:** server +20, tools 0, product 0 LOC versus the session's initial snapshot.
- **Next:** blocked: orchestrator acceptance needs normal process-lock visibility and a
  decision on the metadata latency boundary during publication verification.

## 2026-11-20 — Serve verified generations while publication verification runs

- **Why:** revision-25 round-two decision; the round-one snapshot-copy race took 10.83 s
  because request readers still verified inline, and liveness alone hid database readiness.
- **What:** retain a verified connection and lifetime pin, with independent request cursors;
  switch only after background verification and keep prior requests pinned until close.
  Cold data reads return not ready immediately; `/ready` reports the worker's readability
  result, and its failure gives the digest the same severity as unavailable liveness.
  Metadata retains every original value and adds served-generation pending fields; its
  snapshot-copy publication race takes 2.01 s, with health/readiness below 1 ms.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 8` under UTC and Asia/Singapore
  → 6,783 passed each; the six sandbox-only watchdog failures are accepted by the orchestrator.
  Focused: 290 passed; corrected accounting/concurrent-reader fixtures: 32 passed per zone.
- **Metrics:** server +154, tools +2, product 0 LOC versus the round-two initial snapshot.
- **Next:** orchestrator acceptance and API restart.

## 2026-11-20 — Report generation failures and bound verification retries

- **Why:** revision-25 round-three review; tests on the round-two head reproduce silent
  failed verification, per-poll retries, cursor timezone loss and missing health/lifetime guards.
- **What:** report refresh errors/times, pending age and generation status; warn on actual
  failures and retry after 60 seconds, doubling to a ten-minute cap or retrying a changed identity.
  Readiness degrades for failure, pending past 15 minutes, the existing 3.5-hour stale budget,
  a five-minute heartbeat gap or three query I/O errors in five minutes; digest severity follows it.
  Reapply UTC/resource settings on cursors and finalize leaked leases; preserve coherent
  continuous reads through the switch and clear active failure after successful verification.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 0` on the focused API/readiness,
  read-model, digest and account-reader tests → 315 passed under each timezone; 16 new
  regressions fail on the round-two head. Full suite deferred to the orchestrator as instructed.
- **Metrics:** server +180, tools +29, product 0 LOC versus the round-three initial snapshot.
- **Next:** orchestrator full-suite acceptance and API restart.

## 2026-11-20 — Readiness warns on normal staleness and retries one verification failure

- **Why:** independent review of round 3: a served generation older than the 3.5 h evidence budget is
  normal overnight and at weekends (publish-on-change runs only in US market hours; 3h53m and 4h05m
  gaps on 2026-11-20), but readiness returned 503 and the digest would FAIL every night. A single
  transient verification error also failed readiness at once, and a leased connection's finalizer could
  deadlock on the non-reentrant selector lock.
- **What:** `generation_stale` and `pending_timeout` keep `/ready` at 200 with `warning: true`; the
  digest ignores `generation_stale` (the served `as_of` stays on `/meta`) and warns on `pending_timeout`.
  `verification_failed` needs two consecutive failures (the retry backoff spaces them by at least 60 s).
  The selector lock is reentrant. The stale check runs last, so a dead worker, read errors or
  overdue verification are never masked by the stale warning (follow-up review).
- **Evidence:** focused API, database, route, meta and digest tests pass under UTC and Asia/Singapore;
  new tests pin the warning states, the probe severities and lock reentrancy.
- **Next:** orchestrator full suite, then deploy with the revision-25 batch.

## 2026-11-23 — Revision 25: snapshot capture lock, API readiness, bounded publication wait

- **Why:** P25 scope item 1 (batch B); reproductions in the lane entries above, plus a
  release check that would have rolled back: `/health` no longer reports `db_readable`.
- **What:** merge `r25/snapshot-lock` and `r25/api-latency`; bound the nightly's wait on
  `.generation-publish.lock` to 50 minutes and ignore EBADF when unlocking a closed inherited
  descriptor; release verification reads `/ready` and probes `/meta` for the forced snapshot;
  the UI treats the new not-ready 503 as busy; the job manifest matches the 45-minute unit.
  EMBJ needs no code change: Yahoo has not back-adjusted its 4:1 split, so the source proof
  correctly refuses until it does (bounded retry continues for 60 days from the ex-date).
- **Evidence:** `pytest -q -W error -n 8` passes under `TZ=UTC` and `TZ=Asia/Singapore`.
- **Metrics:** see the metrics snapshot.
- **Next:** fast-forward the live checkout, `install_automation --apply`, verify `/ready`.
## 2026-11-23 — Continuous deploy tooling: mechanical re-pin, dry-run deployer, landing command

- **Why:** P25 scope items 2-4 (active plan `docs/plans/p25-ship-autodeploy-cleanup.md`); the
  nightly's `git pull --rebase` moved pinned code onto the host before any migration ran.
- **What:** `tools/repin.py` writes the next registration revision (closure digests first, then
  the pin) and refuses any registered-value change; `tools/auto_deploy.py`, on a new 15-minute
  timer in dry-run mode, takes the newest green `main` commit through the deploy gate, migrations,
  `install_automation --apply`, post-checks and rollback, recording each decision for the digest;
  `tools/land.py` merges, re-pins, verifies and pushes a branch. The nightly now takes only
  data-only upstream commits; registration revision 26 pins that. Three tests that asserted
  revision 24 read the registration instead.
- **Evidence:** `python -m pytest tests/test_repin.py -k revision_25` reproduces the revision-25
  pin byte for byte from its parent and the same sentence; the full suite passes under UTC and
  Asia/Singapore.
- **Metrics:** tools +1,190 LOC (repin, auto_deploy, land), server and product unchanged.
- **Next:** run the deployer in dry run through one full nightly cycle, then add `--execute`.

## 2026-11-23 — Deploy revision 25

- **Why:** P25 scope item 1; revision 25 on `main` with both CI runs green (the `checks` job
  had been red on two production asserts, fixed before deploy).
- **What:** fast-forwarded the live checkout to the revision-25 head and ran
  `install_automation --apply`: publish-on-change unit installed, API and UI restarted. No
  forward-record migration (no closure digest changed). Deploy gate passed on the same tree.
- **Evidence:** `/health` 200 in 1 ms, `/ready` 200 (`warning: generation_stale`, weekend gap),
  `/meta` 200 in 1.05 s (was about 10 s); `install_automation` audit and registration identity pass.
- **Metrics:** unchanged.
- **Next:** auto-deployer in dry run (P25 scope items 2–4, registration revision 26).

## 2026-11-23 — Deployer review: schedule-aware mutation, self-heal, no alerts

- **Why:** P25 scope items 2–4; the owner-side review of the deployer and the owner's decision
  to self-heal rather than alert.
- **What:** refuse to mutate when an engine timer or engine cron line is due within 15 minutes or
  an engine unit runs; remember refused targets until `main` moves; let a dependency, schema or
  contract-version commit hold back only itself; keep the 70 GiB reserve; require an API restart
  after a migration. Self-heal: record the last verified commit and an in-flight marker, recover
  a crashed deploy, failed rollback or unhealthy unverified code back to it with backoff, and
  clear failed units and restart the apps after three failed recoveries. Producers are matched by
  both checkout spellings; the minute capture no longer blocks deploys. `--drill-rollback` added.
- **Evidence:** `pytest -q -W error -n 8` passes under `TZ=UTC` and `TZ=Asia/Singapore`; 41
  deployer tests cover each rule.
- **Metrics:** see the metrics snapshot.
- **Next:** deploy revision 26 with the deployer timer in dry run, then a supervised drill.

## 2026-11-23 — Docs state current truth and are organised for progressive discovery

- **Why:** P25 scope item 5 (docs), with the owner-side review of the docs lane.
- **What:** root `AGENTS.md` is an 80-line contract and task map; every top-level code folder has
  an `AGENTS.md` plus a `CLAUDE.md` that loads it; `docs/` is organised into operate, change,
  extend, architecture and data with a short index; dated audits, finished plans, the feedback
  ledger and BUILDLOG entries before 2026-11-01 moved to `docs/history/`; `product.md`,
  `scope.md`, the runbooks, the root README and `docs/site/` lost dated status and attributions.
  The doc-index test now checks reachability from `docs/README.md`.
- **Evidence:** `.venv/bin/python -m pytest -q -W error -n 8` exits 0; the review's acceptance
  `git grep` for dated or attributed status prints nothing.
- **Metrics:** engine, server, sim and farm unchanged; tests +14 lines; docs and BUILDLOG lines down.
- **Next:** P25 scope item 8, the extension guide in `docs/extend/README.md`.

## 2026-11-23 — Remove one-shot deploy scripts and superseded agent schema migrations

- **Why:** P25 scope item 7 (code cleanup).
- **What:** deleted `ops/storage-r21/` and its test (they ran at the revision-21 deploy, whose
  receipts the host keeps), and `tools.migrate_agent_human_approval`, `_paper_attribution` and
  `_release_review` with their tests, fault-drill cases and release-manifest audit entries
  (migration 0000, applied at revision 21, creates their tables). Registration revision 27
  re-pins `tools/release_manifest.py`; no registered value changes. Kept: the paper-authority
  store migration (migration 0000 calls it), `migrate_cost_profiles` (the sector and XS
  forward-record continuity tests replay it), `convert_raw_payloads` (not yet run).
- **Evidence:** `pytest -q -W error -n 8` exits 0 under `TZ=UTC` and `TZ=Asia/Singapore`;
  `python -m tools.repin --check` prints "registration is current".
- **Metrics:** server -45, tools -711, tests -1418 lines; ops scripts -663.
- **Next:** P25 scope item 7, stale remote branches and lane clones.

## 2026-11-23 — Let the deployer move a live checkout with uncommitted producer data

- **Why:** reproduced on the host: every `tools.auto_deploy --execute` from 08:16 to 08:32 UTC
  returned `skipped:live-tree-dirty` because `data/_meta.json` is rewritten between the
  producer commits that record it, so the deployer could act only right after a nightly commit.
- **What:** uncommitted changes under `data/` no longer block a deploy; any other dirty path
  still does. The move waits (`skipped:live-data-overlap`) only when it would overwrite one of
  those edits, and rebasing data-only local commits uses `--autostash`.
- **Evidence:** `pytest -q -W error -n 0 tests/test_auto_deploy.py` passes under `TZ=UTC` and
  `TZ=Asia/Singapore` (three new cases: fast-forward and rebase keep the edit, overlap waits).
- **Metrics:** tools +27 lines, tests +45.
- **Next:** release batch C (dependency update) and switch the deployer timer to `--execute`.

## 2026-11-23 — Keep local backups short: newest two deploy copies, finished clones removed

- **Why:** P25 scope item 6 (short local backup history; `trading-data` on GitHub is the backup
  of record).
- **What:** `tools/prune_local.py` keeps the newest two deployer report backups and store backups,
  removes `recovery/` of finished release transactions older than the newest two (under
  `releases/` or the older `~/.local/state/*-deploy`), and removes lane clones that are quiet for
  24 hours with every commit on origin. A daily 12:20 UTC timer runs it; the deployer prunes its
  own backups after each verified deploy or recovery.
- **Evidence:** `pytest -q -W error -n 0 tests/test_prune_local.py tests/test_auto_deploy.py` passes
  under `TZ=UTC` and `TZ=Asia/Singapore`; a host dry run keeps two backups and three active clones.
- **Metrics:** tools +350 lines, tests +245.
- **Next:** the extension guide (`docs/extend/README.md`).

## 2026-11-23 — Write the add-a-strategy guide

- **Why:** P25 scope item 8 (one short documented path for adding a strategy or experiment).
- **What:** `docs/extend/README.md` replaces its stub with the funnel (register, screen on the
  shared backtest core, confirm, paper book), where each kind of code goes, and the rules that bite.
- **Evidence:** `tools.affected_tests --run` passes (documentation links and index).
- **Metrics:** unchanged.
- **Next:** switch the deployer timer to `--execute`.

## 2026-11-23 — A release that fails before changing the host restores the paused automation

- **Why:** reproduced on the host: `release_deploy apply` quiesced every timer, the API, the UI and
  the crontab, then `create-backup` failed (`relative path parent must be a non-symlinked
  directory`: the state directory was given through a symlinked home). Abort refused once backup
  work had started, so the engine stayed down until the activation was restored by hand.
- **What:** the state directory is resolved; abort is allowed whenever no step that changes the
  host (source, runtimes, migrations, automation, snapshot) has started; and apply runs that abort
  itself when it fails before the source switch. Later failures still go to rollback.
- **Evidence:** `pytest -q -W error tests/test_release_deploy.py` passes under `TZ=UTC` and
  `TZ=Asia/Singapore` (new: backup failure auto-aborts, a post-switch failure does not, symlink).
- **Metrics:** tools +30 lines, tests +40.
- **Next:** release revision 27 (dependency update) with the fixed tool.

## 2026-11-23 — The deployer acts: merged main with green CI deploys itself

- **Why:** P25 scope item 2. The deployer passed a forced rollback drill and a real deploy on the
  host (08:44 UTC, post-checks green, the dependency commit held back as designed), and the
  dirty-data and release-abort defects found along the way are fixed.
- **What:** the auto-deploy timer runs `tools.auto_deploy --execute`; the deploy doc drops its
  interim dry-run section.
- **Evidence:** `tools.affected_tests --run` passes; the next timer run's receipt reads `deployed`
  or a `skipped:<reason>`, never `would-deploy`.
- **Metrics:** unchanged.
- **Next:** close the Dependabot pull requests that revision 27 applied.

## 2026-11-23 — Remove two CI timing flakes that block the deployer

- **Why:** reproduced on CI: `main` runs for 4898aa6a and 467602f8 failed with
  `test_flat_sessions_advance_interest_checkpoint` at 26.5 s over the 25 s budget and
  `test_attempt_timeout_escalates_from_term_to_kill` reading TERM for KILL (the 0.2 s timeout fired
  before the child installed its SIGTERM handler). The deployer only ships green commits.
- **What:** the first test is marked slow; the second gives the child 2 s before the timeout.
- **Evidence:** both pass under `TZ=UTC` and `TZ=Asia/Singapore`.
- **Metrics:** tests +3 lines.
- **Next:** nothing admitted.

## 2026-11-23 — A release may add a timer-triggered service

- **Why:** reproduced on the host: the revision-27 release failed at `install-automation` with
  `unit enablement changed outside installer policy: trading-engine-local-prune.service`. A new
  service that a timer triggers has no install section, so systemd reports it `static`, which the
  policy only allowed for autostart units that end `enabled`.
- **What:** a unit absent before the release, installed as the planned file and now `static`, is
  accepted without counting as an enablement change; any other change of enablement still refuses.
- **Evidence:** `pytest -q -W error tests/test_release_deploy.py` passes (new parametrized cases:
  new static service accepted, an existing unit turning static refused); the resumed host release
  completed `install-automation`.
- **Metrics:** tools +10 lines, tests +20.
- **Next:** verify revision 27 and release producers.

## 2026-11-23 — Release verify judges frozen records and timer-owned services correctly

- **Why:** reproduced on the host during the revision-27 release. `verify` refused with "forward
  evidence is not accumulating" because the cross-sectional record correctly reads REVIEW-KILL
  under its frozen rule. A retry then restarted `store-sync.service`, a one-shot its timer owns
  that was mid-run at capture, found it finished, called that "not restored" and re-quiesced the
  host.
- **What:** each forward record must keep the status captured before the release and never read
  INVALID. Services a captured timer triggers are left to their timer: not started, not stopped,
  not checked.
- **Evidence:** `pytest -q -W error tests/test_release_deploy.py` passes under `TZ=UTC` and
  `TZ=Asia/Singapore` (REVIEW-KILL unchanged passes, INVALID refuses, a triggered one-shot is skipped).
- **Metrics:** tools +15 lines, tests +25.
- **Next:** deploy `main` through the deployer.

## 2026-11-23 — Public docs describe the self-deploying engine

- **Why:** the public docs still described deployment as a manual, admitted step, the index said
  the glossary "translates the internal plan codes", and the backtest page named an internal
  version code.
- **What:** `docs/site/operations.md` describes the deployer, its rollback and self-recovery, and
  the release tool's self-restore; the index and backtest page drop the internal names;
  `docs/change/deploy.md` warns that the live `.venv` links into the newest release directory.
- **Evidence:** `tools.affected_tests --run` passes.
- **Metrics:** unchanged.
- **Next:** re-sync the public docs into the website.

## 2026-11-23 — Remove closed-study runners nothing references

- **Why:** P25 scope item 7 (code cleanup).
- **What:** deleted the closed sell-in-May, turn-of-month, VIX-term, fixed-ETF rebalancing and
  gross-volatility review runners in `farm/`, `tools/self_test_daily_opportunity.py` and their
  tests, and dropped the deleted tests from `tests/durations.json`. A grep for each module, its
  charter, protocol, candidate and control ids across code, units, `ops/jobs.toml`, the schedule
  contract, CI and the host crontab found only the files themselves, their tests and passive
  mentions. Kept: reports, charters and catalogue entries; `sim/strategies/fixed_etf_rebalancing.py`
  (the pinned `farm/backtest/replay.py` names both of its strategy ids); the sell-in-May,
  turn-of-month and VIX-term strategies and `farm/paired_walkforward.py`, which only their own
  tests use now.
- **Evidence:** `tools.affected_tests --run` passes; `tools.repin --check` prints "registration is
  current".
- **Metrics:** farm -1494, tools -37, tests -678 lines.
- **Next:** P25 scope item 5, agent-facing docs and search hygiene.

## 2026-11-23 — Agent manuals name the pins, the job registry and every server file

- **Why:** P25 scope item 5 (docs): an audit found 57 server files outside `server/AGENTS.md`, no
  pin check in the folder manuals, `model_gateway_check` missing from `tools/AGENTS.md`, W9b
  used but not defined, and no note that `farm/research/tests` is outside `testpaths`.
- **What:** the root map names the pin list, `ops/jobs.toml` and the glossary on existing rows;
  the `engine`, `farm`, `sim` and `tools` manuals give a one-line pin check and point at the
  re-pin procedure; `server/AGENTS.md` indexes read models, monitors, evidence projections,
  readiness, sources, prompts, wrappers and the Massive units; the glossary defines W9b; the
  runbook links the job registry; the testing docs give the research-test command.
- **Evidence:** `tools.affected_tests --run` passes; a coverage script matches every tracked
  `server/*.py` except `__init__.py` to a named file or glob in `server/AGENTS.md`.
- **Metrics:** docs only; root `AGENTS.md` stays at 80 lines.
- **Next:** search hygiene and the add-a-data-source checklist.

## 2026-11-24 — Keep bulky output out of search; document adding a data source

- **Why:** P25 scope item 5 (docs): agent search tools read about 53 MB of screens, sweep results
  and lock files; `ui/.next/` does not match the host's `ui/.next` symlink; the data guide had no
  path for adding a source.
- **What:** a root `.ignore` hides `data/screens/`, every `results/` and `cells/` folder under
  `data/` and the two lock files from ripgrep-based tools, and `data/reports/AGENTS.md` gives
  the matching `git grep` pathspec; `.gitignore` matches `ui/.next` as a file or link;
  `docs/data/README.md` lists the touch set for a new source, taken from the Massive options
  source and the newest scheduled job.
- **Evidence:** `tools.affected_tests --run` passes; `rg --files` skips 443 tracked files, all
  under those globs, and still lists every tracked `README.md` and `AGENTS.md`.
- **Metrics:** docs only.
- **Next:** plan status and the scope table for P25.

## 2026-11-23 — P25 status and the scope table state current truth

- **Why:** P25 scope item 5 (docs): the plan still read item 2 as dry run and items 6–8 as open,
  and `docs/scope.md` did not list the two timers P25 added.
- **What:** P25 status marks the deployer (on `--execute`), local retention, cleanup and the
  extension guide done; the "Done when" bullet for the deployer names the supervised rollback
  drill and real deploy that replaced the dry-run nightly cycle, and the folder bullet names
  per-folder `AGENTS.md`. The scope table lists the auto-deploy and local-prune timers.
- **Evidence:** `tools.affected_tests --run` passes; the unit files run
  `tools.auto_deploy --execute` and `tools.prune_local --apply`.
- **Metrics:** docs only; metrics snapshot refreshed.
- **Next:** review and land this branch.

## 2026-11-24 — Land syncs the environment after the merge

- **Why:** reproduced defect: `pytest tests/test_land.py::test_the_environment_is_synced_after_the_merge`
  fails with `'sync sees feature: '`; `tools.land` ran `uv sync` before merging, so a branch that
  changes `uv.lock` was tested against main's environment.
- **What:** `uv sync --frozen --extra dev` runs after the merge, before the re-pin check and the
  tests; the docstring says so.
- **Evidence:** `pytest -q tests/test_land.py` passes (5 tests).
- **Metrics:** tools +2, tests +8 lines.
- **Next:** nothing admitted.

## 2026-11-24 — A CLAIMS.md table row keeps its lane clone

- **Why:** reproduced defect: `pytest tests/test_prune_local.py::test_stay_claimed_matches_whole_names_only`
  fails with an extra clone in the right set: local retention protected a clone only
  on a line containing "stay claimed", while `CLAIMS.md` tells writers to add a table row per
  active clone, so a claimed clone with an ordinary row could be removed once idle for 24 hours.
- **What:** any table row (a line starting with `|`) naming the clone as a whole word protects
  it, as does a "stay claimed" line. The existing test's "released" mention moves out of the table
  (rows are removed when work ends); the docstring and local-retention runbook say so.
- **Evidence:** `pytest -q tests/test_prune_local.py` passes (12 tests).
- **Metrics:** tools +3, tests +3, docs +1 lines.
- **Next:** nothing admitted.

## 2026-11-24 — Name the model gateway generically in its preflight docstring

- **Why:** doc fix: the `tools/model_gateway_check.py` docstring did not use the generic
  gateway name.
- **What:** the first docstring line now says "the local model gateway". Code identifiers (unit
  and binary names the check must read) are unchanged.
- **Evidence:** `python -m tools.public_hygiene --range origin/main..HEAD` prints "PASS".
- **Metrics:** unchanged.
- **Next:** nothing admitted.

## 2026-11-24 — P25 status item 7 names the open dependency-update pull request

- **Why:** doc fix: P25 status item 7 read as complete while scope item 7 also lists dependency
  update pull requests, one of which remains open.
- **What:** item 7 says the code and stale-branch cleanup is done and that the remaining
  dependency-update pull request is handled separately.
- **Evidence:** `tools.affected_tests --run` passes.
- **Metrics:** docs only.
- **Next:** nothing admitted.

## 2026-11-24 — A failed git step inside deployer recovery counts as a failed recovery

- **Why:** reproduced defect: `pytest tests/test_auto_deploy.py::test_a_failed_git_step_counts_as_a_failed_recovery`
  fails with `tools.auto_deploy.Stop: failed:git`: `recover()` caught only `OSError`,
  `RuntimeError` and `DeployError`, so a failing git command escaped the failure counter, the
  backoff and the heal-services backstop.
- **What:** a `failed` `Stop` raised inside the recovery try (only `self.git` raises one there)
  is recorded as a recovery failure with its git command and error; any other `Stop` still
  propagates, and the skip gates before the try are unchanged.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (50 tests).
- **Metrics:** tools +5 net (+6/-1), tests +16 lines.
- **Next:** nothing admitted.

## 2026-11-24 — Deployer recovery keeps producers' uncommitted data across a hard reset

- **Why:** reproduced defect: `pytest tests/test_auto_deploy.py::test_a_hard_reset_recovery_keeps_uncommitted_producer_data`
  fails with `assert '{}' == '{"fresh": true}'`: when `reset --keep` refused, recovery's
  `reset --hard` discarded uncommitted tracked `data/` edits such as `data/_meta.json`, which
  producers routinely leave dirty between commits.
- **What:** before the hard reset, recovery copies dirty tracked `data/` paths to
  `state/recovery-data/<time>/`; after re-applying data commits it puts each back (a deletion
  stays deleted) when the path's committed content is unchanged from before the recovery.
  Otherwise the reset file stays, the copy is kept and the receipt's `data_kept` names it;
  recovery does not fail. The module docstring and `docs/change/deploy.md` say so.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (51 tests).
- **Metrics:** tools +42, tests +24, docs +2 lines.
- **Next:** nothing admitted.

## 2026-11-24 — The deployer writes its in-flight marker before moving the checkout

- **Why:** reproduced defect: `pytest tests/test_auto_deploy.py::test_a_run_that_dies_after_moving_the_checkout_is_recovered`
  fails with `KeyError: 'in_flight'`: the marker was written after the fast-forward, so a run
  killed in between left unverified code that the next run adopted as good. Also the gate's
  and forward tests' own 60-minute timeouts each exceeded the unit's `TimeoutStartSec=50min`
  (`test_pre_mutation_timeouts_fit_inside_the_unit_timeout`: `no attribute 'GATE_TIMEOUT'`).
- **What:** the marker (previous, target, families, backup) is saved before the rebase or merge
  and gains `moved` after it; a rebase conflict or failed fast-forward that leaves HEAD at the
  previous commit clears it. Gate and forward-test timeouts drop to 15 minutes each (both take
  about a minute), so with the 15-minute mutation lead they fit the unchanged unit limit and a
  hung check ends with a receipt; a kill mid-mutation is recovered from the marker.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (53 tests).
- **Metrics:** tools +10, tests +31 lines.
- **Next:** nothing admitted.

## 2026-11-24 — A recorded deployer recovery no longer waits for windows or timers

- **Why:** reproduced defect: `pytest tests/test_auto_deploy.py::test_pending_recovery_ignores_windows_and_timers_but_not_locks`
  fails with `Actual message: 'skipped:window'`: recovery of an unverified host (in-flight marker
  or failed recovery) was gated like a deploy by the skip windows and `timer-soon`, so a broken
  host could wait hours.
- **What:** when state records a recovery, the first gate, and the gates before and inside the
  recovery's mutation locks, skip the windows and `timer-soon`. Still blocking: producer locks,
  producer processes, a release transaction, a running engine unit, low disk and the backoff.
  Unhealthy unverified code found only by the health probe stays fully gated, since a probe
  during the nightly can fail for transient reasons. Choice: a recovery restores verified code
  in seconds, and a job that starts then runs on the good commit; a running job still blocks.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (54 tests).
- **Metrics:** tools +11, tests +19, docs +4 lines.
- **Next:** nothing admitted.

## 2026-11-24 — A deploy gate that cannot check is retried, not refused as needs-human

- **Why:** reproduced defect: `pytest tests/test_auto_deploy.py -k cannot_check` fails for exits
  3 and 124 with `Actual message: 'needs-human:gate-refused'`: a gate that could not check (a
  dirty or moved worktree) or timed out blocked the target until `main` moved.
- **What:** gate exit 3 is `skipped:gate-cannot-check` and a timeout (or a gate that did not
  start) is `skipped:gate-timeout`; neither records a refused target, so the next tick retries.
  Exit 2, a real refusal, stays `needs-human:gate-refused`. `docs/change/deploy.md` says so.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (57 tests).
- **Metrics:** tools +3, tests +11, docs +2 lines.
- **Next:** nothing admitted.

## 2026-11-24 — The deployer's recorded deployed commit follows an adopted hand deploy

- **Why:** reproduced defect: `pytest tests/test_auto_deploy.py::test_deployed_sha_follows_an_adopted_hand_deploy`
  fails with `assert '7c1d4aa5dd85...' == '6fd08a7ae1d6...'`: `record()` kept the first
  `deployed_sha` it saw (`setdefault`), so after a healthy hand deploy was adopted the state (read
  by `tools.repin` as its default deployed commit) still named the older commit.
- **What:** a decision that reports the deployed commit now overwrites `deployed_sha`; rolled-back
  and recovery decisions still leave it alone.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (58 tests).
- **Metrics:** tools 0 net, tests +13 lines.
- **Next:** nothing admitted.

## 2026-11-24 — One deployer run at a time; dry runs write no deploy state

- **Why:** reproduced defect: `pytest tests/test_auto_deploy.py` fails `test_one_run_at_a_time`
  (`no attribute 'run_lock'`) and the dry-run test (`state.json` exists): a dry run by hand
  force-removed the gate worktree a concurrent timer run could be using, both read-modify-wrote
  `state.json` without a lock, and a dry run could bootstrap `last_good_sha`, adopt a hand
  deploy or record a refused target that real runs then act on.
- **What:** `main` holds an exclusive non-blocking `flock` on `run.lock` in the state directory
  for the whole run, receipt included; a second run records `skipped:run-in-progress` with no
  state write. Dry runs write a receipt only: no bootstrap, adoption, `refused`, `deployed_sha`
  or `last_attempt`. Two tests change deliberately: the dry-run test now asserts no `state.json`,
  and the refused-target test records its refusal from a real run.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (59 tests).
- **Metrics:** tools +22, tests +8, docs +1 lines.
- **Next:** nothing admitted.

## 2026-11-24 — A rolled-back target is not redeployed after data-only pushes

- **Why:** reproduced defect: `pytest tests/test_auto_deploy.py::test_a_rolled_back_target_is_not_redeployed_after_data_only_pushes`
  fails with `DID NOT RAISE Stop`: a rolled-back target was remembered only while `origin/main`
  stayed at the same commit, so an automatic data-only push (or a newer code commit whose CI was
  still running) made the same bad code the target again, to be deployed and rolled back again.
- **What:** a rolled-back decision records its target as `rolled_back` in `state.json`; a chosen
  target whose tracked tree outside `data/` equals it (checked in the mirror) is
  `skipped:refused-target` until a commit outside `data/` changes the code. The module docstring
  and `docs/change/deploy.md` say so.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (60 tests).
- **Metrics:** tools +14, tests +16, docs +1 lines.
- **Next:** nothing admitted.

## 2026-11-24 — Deployer skips say whether a commit was waiting

- **Why:** reproduced defect: `pytest tests/test_auto_deploy.py::test_a_lock_skip_says_whether_a_commit_was_waiting_at_the_last_fetch`
  fails with `KeyError: 'waiting_at_last_fetch'`: a skip at the first gate (for example
  `producer-lock:.nightly.lock`) is decided before the up-to-date check, so receipts never
  showed whether a newer commit was waiting.
- **What:** a skip at the first gate adds `waiting_at_last_fetch`, the count of first-parent
  `main` commits past the live HEAD in the private mirror as of its last fetch, and the receipt
  reason shows it. It is a local, read-only `git rev-list` with a 30-second timeout; computing
  a fresh green target would need a fetch and the CI API before the gates, so no gate moves or
  weakens and the decision is unchanged.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (61 tests).
- **Metrics:** tools +16, tests +13, docs +2 lines.
- **Next:** nothing admitted.

## 2026-11-24 — Move the deployer ticks to the minutes the publish job leaves free

- **Why:** reproduced defect: `pytest tests/test_auto_deploy.py::test_deploy_ticks_keep_the_publish_on_change_starts_out_of_the_look_ahead`
  fails with `AssertionError: (6, 1)`: `trading-engine-publish-on-change.timer` starts at :12 and
  :42, inside the 15-minute look-ahead of the :06 and :36 ticks, so those ticks can never deploy.
- **What:** the timer, `ops/jobs.toml`, `server/schedule-contract.json`, `docs/change/deploy.md`,
  `docs/scope.md` and the public operations page move the ticks from :06, :21, :36, :51 to :15,
  :22, :45, :52 UTC (two per half hour between publish starts; still four runs an hour).
- **Evidence:** a week model driving `in_blocked_window` and `scheduled_soon` with every repo
  engine timer, the host-only Massive timer and the live engine cron lines, checked one to three
  minutes after each tick, gives eligible ticks Mon..Sun before `[23, 22, 22, 22, 22, 33, 34]`
  (178) and after `[45, 43, 43, 43, 43, 66, 68]` (351) in a New York winter week; summer 178 to
  356. No evenly spaced 15-minute set beats 178; the weekday market session stays fully blocked
  by the P15 event runs every 15 minutes.
- **Metrics:** tests +17 lines; schedule files and docs only otherwise.
- **Next:** nothing admitted.

## 2026-11-24 — A release starts a timer its own automation step newly enabled

- **Why:** reproduced defect: `pytest tests/test_release_deploy.py::test_release_starts_a_timer_its_automation_step_newly_enabled`
  fails with `assert [] == ['trading-engine-local-prune.timer']`: `release_producers` restarted
  only timers active in the pre-release capture, so a timer the release added ended installed
  and enabled but stopped.
- **What:** a timer in the release's recorded `enablement_units` that was not active or enabled
  at capture and is enabled now is started and expected active with the others. After a
  rollback, `restore_units` has removed or disabled it, so it stays stopped (same test).
- **Evidence:** `pytest -q tests/test_release_deploy.py` passes.
- **Metrics:** tools +13, tests +35 lines.
- **Next:** nothing admitted.

## 2026-11-24 — Release rollback refuses before pausing the host

- **Why:** reproduced defect: `pytest tests/test_release_deploy.py::test_rollback_refuses_before_pausing_the_host`
  fails with `DID NOT RAISE DeployError`: `rollback --execute` quiesced first (stopping timers,
  the API and UI and removing the crontab), and only then did `restore_source` refuse an
  unrecognized live HEAD; nothing checked that retention had not deleted the `recovery/` bundle.
- **What:** before saving the `rolling-back` phase or quiescing, rollback refuses when live HEAD
  is neither the approved nor the original commit (unless `restore-source` already completed)
  or when `recovery/` is missing (unless `restore-database` already completed), so a resumed
  rollback still proceeds. Left as is: `restore_source` detaches HEAD by design (resume requires
  reconciling onto the saved branch), and its `checkout HEAD -- data` loses nothing because the
  incident capture copies `data/` first and `restore_artifacts` rebuilds it from the image.
- **Evidence:** `pytest -q tests/test_release_deploy.py tests/test_basis_release.py` passes.
- **Metrics:** tools +10, tests +19 lines; snapshot refreshed (these fixes: tools +151, tests +233).
- **Next:** nothing admitted.

## 2026-11-24 — A forward-test timeout is retried, not refused as needs-human

- **Why:** reproduced defect: `pytest tests/test_auto_deploy.py::test_a_forward_test_timeout_is_retried`
  fails with `Actual message: 'needs-human:forward-tests'`: the earlier gate fix left a timed-out
  forward-test run refusing the target until `main` moved, and its timeout is now 15 minutes.
- **What:** a forward-test run that times out (or does not start) is
  `skipped:forward-tests-timeout`, retried next tick; a failing test stays
  `needs-human:forward-tests`. `docs/change/deploy.md` says so.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (63 tests).
- **Metrics:** tools +3, tests +8, docs +1 lines.
- **Next:** nothing admitted.

## 2026-11-24 — The waiting count is taken from the live checkout, not the last refresh

- **Why:** reproduced defect: the extended `test_a_lock_skip_says_whether_a_commit_was_waiting_at_the_last_fetch`
  fails with `assert 1 == 0`: the count started from the mirror's `refs/live/head`, fetched
  before the checkout moved, so the first lock skip after a deploy reported a waiting commit.
- **What:** the count starts from the live checkout's merge base with its `origin/main` now
  (local, `check=False`) and runs in the mirror; it is omitted when either is unknown.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (63 tests).
- **Metrics:** tools +3, tests +6 lines.
- **Next:** nothing admitted.

## 2026-11-24 — Only new code is remembered as rolled back

- **Why:** reproduced defect: `pytest tests/test_auto_deploy.py::test_a_drill_or_a_data_only_rollback_is_not_remembered_as_bad_code`
  fails with `assert 'rolled_back' not in {...}`: a `--drill-rollback` run ends `rolled-back`,
  so healthy code was refused until a code commit landed; a rolled-back target whose code was
  already deployed would likewise have refused every later data-only target.
- **What:** `record()` remembers a rolled-back target only when it is not a drill and its code
  outside `data/` differs from the deployed commit's. The origin-based refused-target memory is
  unchanged. `docs/change/deploy.md` says so.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (64 tests).
- **Metrics:** tools +3, tests +19, docs +2 lines.
- **Next:** nothing admitted.

## 2026-11-24 — A release leaves a run of its new timer alone

- **Why:** reproduced defect: the extended `test_release_starts_a_timer_its_automation_step_newly_enabled`
  fails with `assert 'active' == 'inactive'` for the timer's service: a service that was not
  loaded at capture has no captured `Triggers` owner, so when a newly enabled timer had already
  fired, `release_producers` stopped its run as an unexpected active unit.
- **What:** the services a newly enabled timer triggers now count as timer-owned, like those of
  captured timers: neither stopped nor required to match a captured state.
- **Evidence:** `pytest -q tests/test_release_deploy.py` passes.
- **Metrics:** tools +6, tests +5 lines; snapshot refreshed (whole branch: tools +166, tests +271).
- **Next:** nothing admitted.

## 2026-11-24 — A recorded recovery keeps the pre-open window and a short timer look-ahead

- **Why:** review finding, reproduced: `pytest tests/test_auto_deploy.py::test_pending_recovery_skips_the_nightly_window_but_not_pre_open_timers_or_locks`
  fails with `DID NOT RAISE Stop` at 14:22 UTC: a recorded recovery ignored every window and
  `timer-soon`, but a non-engine job using the checkout runs in the pre-open window and is
  invisible to the unit and timer checks, so the window was its only protection.
- **What:** a recorded recovery keeps the 14:05–14:35 window and looks ahead 5 minutes
  (`RECOVERY_LEAD`) instead of 15 for an engine start; it may still run in the 22:30–03:00
  window, whose producers show as locks and processes. Docstring and `docs/change/deploy.md`
  updated.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (64 tests).
- **Metrics:** tools +6, tests +6, docs +2 lines.
- **Next:** nothing admitted.

## 2026-11-24 — Probe-only recovery stays gated on every retry

- **Why:** review finding, reproduced: `pytest tests/test_auto_deploy.py::test_probe_only_recovery_stays_gated_on_every_retry`
  fails with `DID NOT RAISE Stop` at 23:00 UTC: after one failure a recovery begun by the health
  probe alone was retried as `recovery-pending`, which counted as recorded recovery and skipped
  the nightly window and the full timer look-ahead.
- **What:** `state.recovery.why` keeps the reason the recovery began across failures, and both
  the first gate and the recovery gates use it: probe-only recovery is gated like a deploy on
  every retry.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (65 tests).
- **Metrics:** tools +4, tests +20 lines.
- **Next:** nothing admitted.

## 2026-11-24 — A failed recovery names the saved producer data

- **Why:** review finding, reproduced: `pytest tests/test_auto_deploy.py::test_a_failed_restore_of_saved_producer_data_names_the_saved_copy`
  fails with `KeyError: 'data_saved'`: when putting the saved `data/` edits back failed after the
  hard reset (for example no space left), the receipt had no path to the saved copy, so the
  producer edit was effectively lost.
- **What:** the save directory goes into the decision detail as `data_saved` right after the
  copy, before the reset, and into `state.recovery` when the recovery fails; it is dropped once
  the edits are put back (a conflict is still named in `data_kept`).
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (66 tests).
- **Metrics:** tools +5, tests +29 lines.
- **Next:** nothing admitted.

## 2026-11-24 — Check timeouts escalate, a check that cannot start needs a person

- **Why:** review finding, reproduced: `pytest tests/test_auto_deploy.py` fails three new tests
  (`assert 124 == 127`, `assert 1800 < 900`, and no `refused` after three timeouts):
  `Deployer.run` reported an `OSError` (a missing interpreter) as 124, so a broken environment
  became a quiet `skipped:*-timeout` forever; repeated timeouts never escalated; and the gate's
  own per-step timeout (1800 s) exceeded the deployer's 900 s gate timeout.
- **What:** a command that cannot start returns 127, so the gate or forward tests stay
  `needs-human`. The third consecutive gate or forward-test timeout on one target is
  `needs-human` (recorded as refused); a passing gate clears the count. `tools/deploy_gate.py`
  (not pinned) steps time out after 600 s. `docs/change/deploy.md` says so.
- **Evidence:** `pytest -q tests/test_auto_deploy.py tests/test_deploy_gate.py` passes.
- **Metrics:** tools +23, tests +22, docs +1 lines.
- **Next:** nothing admitted.

## 2026-11-24 — A resumed rollback refuses a moved checkout before pausing the host

- **Why:** review finding, reproduced: `pytest tests/test_release_deploy.py::test_a_resumed_rollback_refuses_a_moved_checkout_before_pausing`
  fails with `Actual message: 'restore-database interrupted'`: when `restore-source` had already
  completed, the pre-check skipped the commit check, so a resumed rollback quiesced and went on
  to restore the database before refusing late with "release checkout source changed".
- **What:** once `restore-source` is complete, the pre-check requires live HEAD to be the
  original commit, before the phase is saved or anything is paused.
- **Evidence:** `pytest -q tests/test_release_deploy.py` passes.
- **Metrics:** tools +4, tests +17 lines.
- **Next:** nothing admitted.

## 2026-11-24 — The rollback pre-check validates the recovery bundle

- **Why:** review finding, reproduced: `pytest tests/test_release_deploy.py::test_rollback_refuses_an_unusable_bundle_before_pausing`
  fails with `DID NOT RAISE DeployError`: the pre-check only tested that `recovery/` existed, so
  an empty or part-deleted bundle passed, and the rollback paused the host, detached the
  checkout and rewrote `data/` before `restore_database` failed.
- **What:** `ReleaseOperations.validate_recovery_bundle` runs the checks `restore_database` uses
  (`backup_database.verify_backup`, the manifest digest against the release state, the
  manifest's source commit against the original commit), reporting a `BackupError` as a
  `DeployError`; the rollback pre-check calls it before the phase is saved, and
  `restore_database` calls it too. `tools/backup_database.py` (pinned) is unchanged.
- **Evidence:** `pytest -q tests/test_release_deploy.py tests/test_basis_release.py` passes.
- **Metrics:** tools +9, tests +23 lines.
- **Next:** nothing admitted.

## 2026-11-24 — A dry rollback reports when the real one would refuse

- **Why:** review finding, reproduced: `pytest tests/test_release_deploy.py::test_a_dry_rollback_reports_that_execute_would_refuse`
  fails with `assert 'planned' == 'would-refuse'`: a dry `rollback` printed "planned" even when
  `--execute` would refuse (an unrecognized live commit, a moved checkout, an unusable bundle).
- **What:** the rollback pre-checks move into `_rollback_precheck`, which the execute path runs
  before saving the phase and the dry path runs too; a dry refusal returns status
  `would-refuse` with the reason. `docs/change/deploy.md` says so.
- **Evidence:** `pytest -q tests/test_release_deploy.py tests/test_basis_release.py` passes.
- **Metrics:** tools +11, tests +15, docs +1 lines.
- **Next:** nothing admitted.

## 2026-11-24 — Test that a CLAIMS.md table row protects its clone whatever its status

- **Why:** review finding: the earlier claims change moved a "released" row out of the table in
  an existing test, which hid the behaviour change. The new test fails against the main-branch
  `tools/prune_local.py` with `assert set() == {'done-lane', 'old-lane'}`.
- **What:** `test_a_claims_table_row_protects_its_clone_whatever_its_status` pins that any table
  row naming a clone protects it, whatever its status words ("released", "done, merged"); rows
  are removed when work ends.
- **Evidence:** `pytest -q tests/test_prune_local.py` passes (13 tests).
- **Metrics:** tests +9 lines.
- **Next:** nothing admitted.

## 2026-11-24 — The rolled-back code memory is dropped once it has done its job

- **Why:** review finding, reproduced: `pytest tests/test_auto_deploy.py -k "forgets_it or not_redeployed_after"`
  fails with `tools.auto_deploy.Stop: skipped:refused-target` after a healthy hand deploy of
  the rolled-back code was adopted (every later data push was refused), and the memory stayed
  after newer code deployed.
- **What:** the memory is cleared when a chosen target's code differs from it, and when an
  adopted healthy hand deploy runs that same code (compared in the live checkout). Real runs
  only. `docs/change/deploy.md` says so.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (70 tests).
- **Metrics:** tools +7, tests +15, docs +1 lines.
- **Next:** nothing admitted.

## 2026-11-24 — A recovery keeps only the newest two saved producer data sets

- **Why:** review finding, reproduced: `pytest tests/test_auto_deploy.py::test_a_recovery_keeps_only_the_newest_two_saved_data_sets`
  fails with `assert ['20261120T10...1122T100000Z'] == ['20261121T10...1122T100000Z']`:
  `state/recovery-data/` (copies kept when a recovery could not put producer edits back) was
  never pruned.
- **What:** after a successful recovery the deployer keeps the newest two saved sets, the same
  rule and helper as its report backups (`prune_backups` takes the directory; step
  `prune-recovery-data:<n>`). `tools/prune_local.py` is unchanged. `docs/change/deploy.md`
  says so.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (71 tests).
- **Metrics:** tools +1, tests +13, docs +1 lines.
- **Next:** nothing admitted.

## 2026-11-24 — Deploy docs: the crontab during a release, and the waiting count

- **Why:** doc fix from review: `docs/change/deploy.md` did not say that a release restores the
  crontab exactly as captured, and its `waiting_at_last_fetch` wording no longer matched how the
  count is taken.
- **What:** a new operate bullet says a release removes the crontab while the host is paused and
  restores it as captured, so external lines do not run meanwhile and a cron line added during
  the release is not kept. The waiting count is described as counted from the live checkout's
  base on `main` as of its last fetch, against the private mirror's last fetch.
- **Evidence:** `tools.affected_tests --run` passes.
- **Metrics:** docs only; snapshot refreshed (whole branch: tools +236, tests +440).
- **Next:** nothing admitted.

## 2026-11-24 — The rolled-back memory ends only with a verified deploy of different code

- **Why:** review finding, reproduced: `pytest tests/test_auto_deploy.py::test_the_rolled_back_memory_survives_a_newer_target_that_did_not_deploy`
  fails with `KeyError: 'rolled_back'`: the memory was cleared as soon as different code was
  chosen as the target, before the gate ran, so after a `gate-cannot-check` on the fix the bad
  code could redeploy once the fix stopped being the green target.
- **What:** `record()` clears the memory only on a `deployed` decision whose code differs (or
  on an adopted healthy hand deploy of that code, as before). `same_code` treats a git error
  as the same code, so refusal holds; the remember and adoption checks ask for a proven match.
  The existing data-push test now records its deploy. `docs/change/deploy.md` says so.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (72 tests).
- **Metrics:** tools +6, tests +20 lines.
- **Next:** nothing admitted.

## 2026-11-24 — The heal backstop re-checks the pre-open window before restarting

- **Why:** review finding, reproduced: `pytest tests/test_auto_deploy.py::test_the_heal_backstop_rechecks_the_pre_open_window`
  fails with `assert ('heal' not in ['--apply', 'heal'])`: after the third failed recovery the
  API and UI were restarted with no re-check, so a recovery that started at 13:59 and ran a slow
  failing apply restarted them at 14:20, inside the pre-open window.
- **What:** just before healing, `heal_blocked` re-checks the pre-open window and any engine
  start within 5 minutes (or an unreadable schedule); if blocked, the heal is skipped, the step
  says why and the receipt carries `heal_skipped`. The next failed attempt tries again.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (73 tests).
- **Metrics:** tools +19, tests +19, docs +1 lines.
- **Next:** nothing admitted.

## 2026-11-24 — The check environment escalates like the gate

- **Why:** review finding, reproduced: `pytest tests/test_auto_deploy.py -k "check_venv_that or check_venv_timeouts"`
  fails with `Actual message: 'skipped:check-venv'` for exits 127 and 124: a missing `uv` or a
  timed-out environment build was a quiet `skipped:check-venv` forever, and the timeout counter
  did not cover it (the worktree is prepared before the gate's try).
- **What:** `check_venv` maps exit 127 to `needs-human:check-venv-cannot-start` and a timeout
  to `skipped:check-venv-timeout`; preparing the worktree moves inside the counted try, so the
  third consecutive check-environment timeout on a target is `needs-human`. Other failures stay
  `skipped:check-venv`. `docs/change/deploy.md` says so.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (76 tests).
- **Metrics:** tools +5, tests +24, docs +1 lines.
- **Next:** nothing admitted.

## 2026-11-24 — The check-timeout count follows the target's code

- **Why:** review finding, reproduced: `pytest tests/test_auto_deploy.py::test_a_data_only_push_does_not_reset_the_timeout_count`
  fails with `assert 'skipped:gate-timeout' == 'needs-human:gate-timeout'`: the count was keyed
  on the raw target commit, so an automatic data-only push reset it and the escalation never
  came.
- **What:** the count continues when the new target is the same commit or has the same code
  outside `data/` (the existing same-code comparison; a git error counts as the same code).
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (77 tests).
- **Metrics:** tools +2, tests +13 lines.
- **Next:** nothing admitted.

## 2026-11-24 — A recovery recorded without its reason stays gated

- **Why:** review finding, reproduced: `pytest tests/test_auto_deploy.py::test_a_recovery_recorded_without_its_reason_stays_gated`
  fails with `DID NOT RAISE Stop`: for a `state.recovery` written before the reason was kept,
  `decide` treated the missing reason as probe-only (gated) but `recover` treated it as
  recorded (5-minute look-ahead, nightly window open), so at 22:20 it ran into the nightly.
- **What:** `recover` also treats a missing reason as probe-only, so such a recovery is gated
  like a deploy.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (78 tests).
- **Metrics:** tools 0 net, tests +13 lines.
- **Next:** nothing admitted.

## 2026-11-24 — A check that cannot start has its own decision name

- **Why:** review finding, reproduced: `pytest tests/test_auto_deploy.py -k cannot_check_is_retried`
  fails for exit 127 with `Actual message: 'needs-human:gate-refused'`: a gate that could not
  start was labelled like a real gate refusal.
- **What:** exit 127 is `needs-human:gate-cannot-start` for the gate and
  `needs-human:forward-tests-cannot-start` for the forward tests. The decision list in
  `docs/change/deploy.md` now names the skip and needs-human reasons this branch added
  (`run-in-progress`, `gate-cannot-check`, the `*-timeout` and `*-cannot-start` reasons and
  the check-environment ones) next to the older ones.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (78 tests).
- **Metrics:** tools +4, docs +4 lines.
- **Next:** nothing admitted.

## 2026-11-24 — The deployer's pre-open window follows New York time

- **Why:** review finding, reproduced: `pytest tests/test_auto_deploy.py::test_the_pre_open_window_follows_new_york_time`
  fails for the summer dates (`assert False is True` at 13:10 UTC): the pre-open window was fixed
  at 14:05–14:35 UTC, but the timers it protects (`trading-engine-p15-preopen.timer` at 09:05
  and the market-hours timers) run on `America/New_York`, so from the US clock change the window
  sat an hour after the pre-open.
- **What:** the pre-open window is 09:05–09:35 `America/New_York` (zoneinfo); the nightly window
  stays 22:30–03:00 UTC. The module docstring, `docs/change/deploy.md` and the P25 plan say so.
- **Evidence:** `pytest -q tests/test_auto_deploy.py` passes (83 tests).
- **Metrics:** tools +4, tests +11 lines; snapshot refreshed (whole branch: tools +276, tests +540).
- **Next:** nothing admitted.

## 2026-12-07 — Extended-hours frame prototype, no fill authority

- **Why:** P26, approved by the owner's 2026-12-07 request; the live intraday path correctly
  rejects pre/post-market bars, so the prototype keeps that admission rule untouched.
- **What:** Added a separate yfinance `prepost=True` collector for the frozen liquid universe,
  New York session classification, explicit `fetched_at`/`available_at` point-in-time fields,
  host-only Parquet partitions and per-date coverage manifests.
- **Evidence:** `.venv` runtime run used 6/8 requests and wrote 60 dates; focused synthetic
  suite passed 6 tests and Ruff passed both changed Python files.
- **Metrics:** engine +577, tests +150, plan +87 lines; metrics snapshot refreshed; host data is ignored by Git.
- **Next:** nothing admitted beyond P26's data and session-frame prototype.

## 2026-12-07 — Extended-hours source limits are explicit

- **Why:** owner audit: yfinance `prepost=True` exposes 04:00--20:00 New York, not the true
  20:00--04:00 overnight tape; weekend and holiday bars must not look tradeable.
- **What:** manifests mark `overnight` as `unsupported_source_window`; non-session bars are
  `unsupported_calendar`; `overnight_gap` derives the gap from adjacent regular/premarket opens
  and closes without creating an overnight bar.
- **Evidence:** focused suite passes 26 tests with Ruff clean; live manifests regenerated with
  the support labels and gap note.
- **Metrics:** engine +54, tests +38, docs +22 lines net.
- **Next:** nothing admitted beyond P26's data and session-frame prototype.

## 2026-12-11 — Quote the extended-hours catalogue quality gates

- **Why:** reproduced `tests/test_dataset_catalogue.py::test_catalogue_records_implement_the_accepted_contract`
  failing at line 155: unquoted commas in the P26 quality gates create unexpected YAML keys.
- **What:** quote the two quality-gate values so each record has the accepted field set.
  The catalogue meaning and contract test stay unchanged.
- **Evidence:** `timeout 120s .venv/bin/python -m pytest -q -W error tests/test_dataset_catalogue.py::test_catalogue_records_implement_the_accepted_contract` passes (1 test).
- **Metrics:** catalogue LOC unchanged; no executable code changes.
- **Next:** nothing admitted.

## 2026-12-14 — Speed up replay, walk-forward, collectors, and snapshots; trim redundant code

- **Why:** nightly snapshot verification, weekly walk-forward (2h+), and single-book replays
  left host capacity idle; three Dec 11 operational fixes (root-disk guard, NY-date Massive daily
  validation, minute-rejection dedup) and duplicated server observation stores were pending.
- **What:** landed the three Dec 11 fixes; added replay market cache, persistent ledger
  projection state cache, parallel walk-forward folds, shared rate-limited collector concurrency,
  parallel snapshot hashing/verification with post-lock capture check, and fork-free test helpers;
  removed dead `farm/autopsy.py` and unused helpers and consolidated readiness, forward-status,
  and four duplicated observation-store modules without changing behavior.
- **Evidence:** bit-exact `sim_bench` parity (`ew_benchmark` step 104s to 16.6s, 4-fold
  walk-forward 265s to 33s), 51.6M-row semantic equality in 92s, and dual-timezone full suite.
- **Metrics:** server -632, tools +334, product +214, tests +208 lines net; budget ok.
- **Next:** publish fresh snapshot, adopt deployed revision, and verify live timers recover.

## 2026-12-15 — Fix auto-deploy pre-check, Massive 403 termination, reject bloat, API latency, and nightly snapshot order

- **Why:** reproduced defects from live ops: auto-deploy rolled back on pre-existing stale-snapshot `/meta`, Massive minute capture looped on HTTP 403 chunks, `price_observation_rejects` grew by 28.1M rows and invalidated intraday coverage, `GET /meta` took 1.1s, `/ready` reported stale off-hours, and Monday enrichment blocked nightly snapshots by 99m.
- **What:** added pre-deploy `/meta` guard in `tools/auto_deploy.py`; marked permanent Massive HTTP 403 `NOT_AUTHORIZED` rejections terminal and preserved series across transient errors; dropped all-NaN intraday padding, summarized `intraday_existing_key`, and filtered unchanged `replacement_predecessor` rows; cached `/meta` with generation/stat invalidation; made `/ready` schedule-aware outside US market hours; published nightly snapshots before slow enrichment jobs; disabled closed trial-287 timers in `schedule-contract.json`; and re-pinned registration revision 29.
- **Evidence:** `tools.repin --check --rehearse` ok for E1, sector, and XS; `tools.registration_identity` PASS; dual-timezone full suite passed (`TZ=Asia/Singapore` 100% green, `TZ=UTC` 0 regressions).
- **Metrics:** server +166, tools +319, product -9, tests +742 lines net; budget ok.
- **Next:** deploy revision 29 live, disable closed trial-287 timers, and archive/compact historical bloat rows in `price_observation_rejects`.

## 2026-12-15 — Fix critic findings and free market-data, SEC, and P15 collection pipelines

- **Why:** adversarial review caught a nightly enrichment torn-snapshot/lock risk, an auto-deploy pre-check deadlock, missing `/meta` cache keys, and `X-Generation-Stale` drift; data audits found three `basis_unverified` bugs locking out liquid names, 40m Nasdaq verify / 23m liquid pulls, false crash quarantines, 15-min SEC ticker-map duplication, ETF waste in fundamentals, and P15 open-label starvation.
- **What:** bounded nightly `farm-enrichment` to `01:55 UTC` with conditional snapshot republish; narrowed `pre_check_meta` to positive staleness and cleared refusal state on adoption; completed `/meta` cache keys and aligned `generation_state()` with `readiness_budget()`; paused 0-consumer TradingView history; fixed `basis_unverified` release/backfill/split deadlocks; pre-filtered `refresh-liquid` and verified prices via local Massive `free-sources.duckdb` with fail-soft daily splits refresh; added opening-gap + SIP confirmation to `scan_breaks` and `split_recorded_vs_restated`; skipped ETFs in `fundamentals.py`; cached SEC ticker map 24h, bounded forward filings to 90d, and fixed P15 open-label starvation and stale pre-open/8-K triggers (revision 30).
- **Evidence:** `tools.repin --check --rehearse` ok for E1, sector, and XS; `tools.registration_identity` PASS; dual-timezone full pytest suite green.
- **Metrics:** server +231, tools +555, product +736, tests +2412 lines net since 2026-12-14; budget ok.
- **Next:** deploy revision 30 live, run `massive --splits`, and repair `SNDK` and `EMBJ` splits.

## 2026-12-15 — Decouple agent strategies from core workflows and fix P15 SPY citation, concurrency, and snapshot BLOB OOM

- **Why:** reproduced live defects in agent-backed analysis: chunk-6 `SPY` candidate citations invalidated all 3/3 samples on 2026-12-14 (dropping held exits), P15 scoring ran 21 serial calls (~20.6m), cold append-only verification OOM'd on BLOB tables (3.6/3.7 GiB), four low-signal/inactive agent timers kept calling the local proxy, and agent transport was tightly coupled to core ops.
- **What:** added provider-agnostic `server/agent_backend.py` (`SignalBackend`, `TraeProxyBackend`, `NullBackend`) and pluggable catalyst-only fail-soft `sim/strategies/agent_scored.py` (`register_strategy`); added `server/agent-strategy-policy.json` switchboard integrated into `schedule_contract`, `install_automation`, and `ops_digest` (pausing `daily_opportunity`, `hourly_opportunity`, `four_hour_opportunity`, `agent_shadow` and making gateway status optional when inactive); allowed `SPY` benchmark candidate citations and bounded 2-worker chunk parallelism in `server/p15_scoring_runner.py`; tightened BLOB slicing/worker bounds in `tools/publish_snapshot.py`; and pinned registration revision 31 (`closures changed: none`).
- **Evidence:** `tools.repin --check` current, `tools.registration_identity` PASS, Ruff gates clean, `test_p15_registration.py` + `test_affected_tests.py` + `test_agent_strategy_decouple.py` + full `-W error -n 8` suite green.
- **Metrics:** server +309, tools +49, product +206, tests +305 lines net; budget ok.
- **Next:** deploy revision 31 via auto-deploy so `install_automation --apply` pauses the 4 low-signal timers cleanly.

## 2026-12-16 — Align `/meta` nightly evidence with snapshot cohorts and harden Massive minute rejections

- **Why:** reproduced live defect in `server.log` at 03:00 UTC (`ValueError: league CSV does not match stored equity`) while `run_p15_scoring.sh` wrote `data/reports/league.csv` ahead of `publish_snapshot`, plus critic hardening on `tools/free_massive_minute.py` rejection windows and auth errors.
- **What:** materialized the served snapshot's own `cohort.operational_artifacts` `data/` files in `server/meta_projection.py` when validating `nightly_evidence`, preventing disk-vs-snapshot race mismatches without touching pinned files; excluded API-key/auth-header messages from `_is_permanent_http_rejection` and dropped rejection attempts older than 14 days in `tools/free_massive_minute.py`.
- **Evidence:** `tools.affected_tests --run`, `tests/test_meta_projection.py`, `tests/test_free_massive_minute.py`, `tests/test_operating_contract.py`, `tests/test_public_hygiene.py`, `tools.registration_identity`, and dual-timezone full pytest (`TZ=UTC` and `TZ=Asia/Singapore`, `-W error -n 8`) green.
- **Metrics:** server +76, tools +17, product 0, tests +100 lines net; budget ok.
- **Next:** let auto-deploy roll out on green CI and review `KALA`/`LAB` partial reverse-split restatements with the owner.

## 2026-12-21 — Fix UI `semver` audit failure blocking CI and EFA boundary dividend scope check

- **Why:** reproduced live CI and timer failures: `ui-build` failed `npm audit --omit=dev --audit-level=moderate` on `semver` `GHSA-rfgr-cjwv-66j6` (blocking `auto-deploy` via `skipped:no-green-ci`), and `trading-engine-agent-data-capture.service` failed on `EFA: provider response facts exceed request scope` when Yahoo bucketed a `start - 1d` ex-date dividend under the `start` timestamp key.
- **What:** ran `npm audit fix` in `ui/` to patch `semver` in `ui/package-lock.json`, and updated `server/agent_provider_responses.py` (`_corporate_action_facts` and `_fact_in_scope`) to accept a `start - 1d` corporate action only when its response bucket key falls inside `[start, end)`, preserving strict `[start, end)` bounds for prices and all other events.
- **Evidence:** `npm audit --omit=dev --audit-level=moderate` (0 vulnerabilities), `npm run build`, `tests/test_agent_provider_responses.py`, `tests/test_operating_contract.py`, `tools.affected_tests --run`, and `tools.metrics_snapshot --check-budget` green.
- **Metrics:** server +19, tests +50, product 0 lines net; budget ok.
- **Next:** let CI pass on `main` so `auto-deploy` deploys cleanly.

## 2026-12-22 — Bound walk-forward fold workers by the job's declared memory

- **Why:** reproduced defect: on 2026-12-20 job 1253 (`momo_stopped`) lost a fold worker to a global OOM kill. Each job ran four fold workers of 2.9-3.1 GB against a 4,500 MB declaration, because the replay price cache sits outside DuckDB's `memory_limit`.
- **What:** `farm/walkforward/runner.py` replays only as many fold groups at once as `mem_mb` covers (3,500 MB each; one at the queue's 4,500 MB). The four-way grouping is unchanged because it fixes order ids. A worker killed by the operating system fails the job with its exit code and the likely cause.
- **Evidence:** `pytest tests/test_walkforward_scratch.py` passes; four new cases fail on the old code. Result digests equal the old four-worker code for three books on short folds.
- **Metrics:** product +25, tests +76 lines net.
- **Next:** check that the next Sunday drain finishes 9 of 9 (estimated 15 min).

## 2026-12-22 — Restore P15 scoring labels and separate immaterial source revisions

- **Why:** reproduced on the published snapshot: pausing the P8 and observer jobs on 2026-12-15 removed every caller of `agent_evaluation.label_mature`, so 120 primary labels were missing and the primary test read invalid; settled bars also flagged 11,183 labels as revised.
- **What:** the P15 nightly maturation step writes the scoring labels. Revisions within the price verifier's tolerance are counted apart; material ones stay flagged, and SPY-leg changes are now found. Label rules, gates and stored rows are unchanged.
  Not fixed: the 2026-11-17 origin has no decisions, so the registered `block_prefix_no_replacement` rule blocks the first look permanently; three-session event-label gaps keep the overall status invalid.
- **Evidence:** snapshot rebuild: material 1,366, immaterial 11,748, unverifiable 0; primary `collecting`, 45 scored sessions, 3 missing labels (was 130).
- **Metrics:** see the session snapshot; label-rule and gate code unchanged.
- **Next:** decide how to restart the blocked primary test under a new registered version.

## 2026-12-22 — Pause independent price capture with the agent shadow it serves

- **Why:** reproduced defect: `trading-engine-agent-data-capture.service` failed on 2026-12-18, 12-19 and 12-22 because the Nasdaq history API accepts the connection and then times out. Only the agent shadow, paused since 2026-12-15, uses that evidence.
- **What:** the capture runner skips `independent_price_evidence` while `agent_shadow` is off in `server/agent-strategy-policy.json` and logs the skip; the other steps run and report as before. With the shadow on, an outage still fails the service. Evidence status reads `capture_paused` instead of `capturing`. No gate, policy value or stored row changed.
  Not fixed: no independent evidence is captured while paused, and re-enabling the shadow needs a responsive source.
- **Evidence:** `pytest tests/test_agent_data_capture_runner.py tests/test_agent_independent_price_evidence.py` passes; four cases fail on the old code.
- **Metrics:** server +29, tests +80 lines net; budget ok.
- **Next:** confirm the first 01:25 UTC run after deploy ends `status=completed skipped_steps=independent_price_evidence`.

## 2026-12-22 — Approve the P15 successor evaluation (P27), staged, with its power study

- **Why:** the owner delegated the P15 restart decision on 2026-12-22; v1's first look is blocked permanently by the 2026-11-17 outage.
- **What:** `docs/plans/p27-p15-successor-evaluation.md` (status `approved`, only the filing-text step admitted) and `farm/stats/p15_v2_power.py`, a research script that reads a snapshot read-only and prints spreads and autocorrelations, never means. No production code, registration, unit or store row changes; v1 is untouched.
- **Evidence:** `python -m farm.stats.p15_v2_power simulate` → at a true IC difference of 0.05, v1's three looks have 15% power and the proposed design 89%, with a 3.6% false-pass rate (4.7% with a 5% persistent component).
- **Metrics:** farm and tests grow by the script and its test; server, engine, sim and tools unchanged.
- **Next:** measure the filing-text gate (P27 step 6); below 90% capture v2 is not registered.

## 2026-12-22 — Approve the P15 successor plan, pass its filing-text gate and fix the parser

- **Why:** P27 step 6; v1 cannot reach a look. Reproduced parser defects: large submissions were refused, a release typed `EX-99` was lost silently, and other forms' item codes discarded 240 of 320 issuer filing lists.
- **What:** the parser (v2) limits only the documents it reads, parses a sole `EX-99`, accepts co-registrants and records why any exhibit was not parsed. `farm/textlab/filing_text_gate.py` measures the gate read-only; `farm/stats/p15_v2_power.py` holds the power study. No service, timer, table or pinned file changes.
- **Evidence:** `python -m farm.textlab.filing_text_gate` captured 110 of 112 (98.2%) for 8-21 December and 89 of 92 (96.7%) for 23 November-7 December. The first run (34 of 36) was invalid because of the unread lists; text extraction was unchanged between runs.
- **Metrics:** see the session snapshot; server, sim and tools unchanged.
- **Next:** P27 steps 2-4 (sessions, labels, statistic), offline and inert.

## 2026-12-22 — Build P27 sessions, labels and statistic, offline

- **Why:** P27 steps 2-4, released after the filing-text gate passed.
- **What:** `engine/p15v2_sessions.py` decides eligibility from the calendar, declared closures and server-recorded receipts, with no price, label or score. `engine/p15v2_labels.py` labels from one settled, single-basis response, with one readiness rule for writer and checker. `engine/p15v2_statistic.py` holds the 120 stop look and the 250 final look, and returns counts and spread only before a look. Nothing calls them; no table, unit, registration or pinned file changes.
- **Evidence:** `python -m pytest -q -W error -n 4 tests/test_p15v2_*.py` passes: both looks match the power script on 9,000 seeded draws, and a synthetic null runs through all three steps to `kill`. Review checks: worst-case ranks match brute force in 400 of 400 cases; null pass rate 4.2% under full five-day overlap.
- **Metrics:** engine +803 lines, tests +977; server, sim, farm and tools unchanged.
- **Next:** steps 1 and 5-9 wait for a later release. Before registration, rehearsal must show a server-recorded receipt proves a commitment reached the remote before the open.

## 2026-12-22 — Retire the timers of closed trial 375

- **Why:** backlog 0.1: `t4-forward` (375) closed KILL on 2026-12-20, but its two external timers were still enabled.
- **What:** `server/schedule-contract.json` marks both timers and their services `disabled`; the host timers are switched off when this deploys. The trial record is unchanged.
- **Evidence:** `python -m pytest -q tests/test_schedule_contract.py` passes.
- **Metrics:** no code change.
- **Next:** none.

## 2026-12-22 — Pause the P15 AI jobs

- **Why:** owner, 2026-12-22: stop the nightly AI runs. P15 cannot reach its first look after the 2026-11-17 outage.
- **What:** `server/agent-strategy-policy.json` switches off P15 scoring, pre-open and events. Only the scoring run marks the P15 books, so the nightly evidence check and the equity invariant keep them pending at their last mark while it is paused, and the watchdog's catch-up no longer starts it. A never-marked book, or a finished run without marks, still fails. No registered value changed; turning the switch on steps the books through the missed sessions.
- **Evidence:** `python -m pytest -q tests/test_nightly_monitor.py tests/test_invariants.py tests/test_driver_watchdog.py tests/test_schedule_contract.py` passes with cases for both states.
- **Metrics:** in the 2026-12-22 snapshot.
- **Next:** nothing admitted.

## 2026-12-23 — Let the nightly date gate pass while P15 scoring is paused

- **Why:** on the store as published after the 2026-12-22 nightly, `python -m engine.market_date` exits 1: `active portfolio checkpoints disagree: 2026-12-21, 2026-12-22`.
  The paused scoring run is the only marker of the three P15 books, so every later nightly would stop before the screen, league, sector, XS and E1 stages.
- **What:** while the strategy switch is off, the gate lets those three books lag the league. They may never lead it, every other book must still agree, and a skipped session is still refused.
- **Evidence:** `test_paused_p15_books_may_lag_the_league_but_never_lead_it` fails on `8e976cf8` and passes here. Rehearsed on a migrated store filled from the newest snapshot, plus stand-in
  bars for the next session: the deployed gate exits 1; the new gate, screen, league, sector and XS stages all exit 0, with 12 books stepped and the P15 books unchanged.
- **Metrics:** product +20 LOC; pinned file, so registration revision 34.
- **Next:** resuming P15 scoring must first bring its books level with the league, as before.

## 2026-12-23 — Keep collecting names after splits, crashes and outages

- **Why:** reproduced defects. 43 liquid names had stopped updating or carried false jumps because the basis gate refused every restated pull after a split; a real one-day fall near a split
  ratio was refused on its first night, so books marked at the old price; and an outage of more than five sessions left a permanent hole, because the nightly only ever asks for five days.
- **What:** the gate releases a restated history when all twenty shared bars differ by exactly the recorded, unapplied splits, and holds one that starts mid-series. The weekly refresh replaces such
  histories for names no book holds. A new nightly stage, `recheck-refused`, asks again after the actions fetch and before reconcile. The nightly pull starts at the last qualified session when the store is further behind than its frame.
  The market-data invariant now asks the second price source about large stored jumps.
- **Evidence:** `tests/test_split_recovery.py`, `tests/test_collect.py` and `tests/test_money_path.py` fail before and pass after. Replayed with the provider's real answers, 39 of the 43 names are admitted with no bar off the
  source; three keep mixed scales already stored and one has a single correct refusal.
- **Metrics:** one nightly stage added; registration revision 35 covers this and the next entry.
- **Next:** refetch or quarantine the eleven names with false stored jumps after deploy; none is held.

## 2026-12-23 — Fill, mark and label from the right bar

- **Why:** ten known-answer cases failed on `8e976cf8`: an order whose first open was provisional filled one session late (17 fills since October) or was rejected as `no_bar`; a valid close was not used to mark when only the open was provisional;
  a held split already restated by a re-fetch never scaled the shares; dividends published more than ten days late were lost; labels used the last close when our own gate had refused the exit bar;
  the price check said "agrees" with the newest session missing; drawdown ignored a first-day loss; walk-forward dropped the wrong in-sample year once the anchor moved; and a holdout lease could be opened again from another work root.
- **What:** orders price at the first settled open after the signal and are booked on the night they settle, so no published ledger day is reopened. The other nine are fixed where they arose. No past row, verdict or registered value changes.
- **Evidence:** `tests/test_money_path.py` fails before and passes after. On a store rebuilt from the newest snapshot, all 32 books with fills rebuild to identical cash and positions under old and new code.
- **Metrics:** the study core is now `p18-study-v4`, because `max_drawdown` and `worst_month` start from initial capital.
- **Next:** the XS record still reads REVIEW-KILL. Its charter counts rejects cumulatively, and five of the six were caused by these defects; changing that rule is the owner's decision.

## 2026-12-23 — Mark four tests that run over 10 s as slow

- **Why:** main's CI failed with every test passing: `test_a_null_run_through_sessions_labels_and_statistic` took 33.8 s against the 25 s budget. Old and new code take the same time on this host (16-17 s with start-up, two alternating runs each), so a slow runner met a test that was over the 5 s mark line and unmarked.
- **What:** `@pytest.mark.slow` on that test, `test_persistent_random_scores_rarely_pass_on_overlapping_labels` and the two generation-pin tests in `test_publish_snapshot.py`; bodies unchanged, and every full run still includes them. The budget is unchanged.
- **Evidence:** the unmarked suite in two 12-worker halves: these four took 11.5-15.4 s, and the next unmarked test without shared setup 9.6 s.
- **Metrics:** tests +4 lines.
- **Next:** nothing admitted.

## 2026-12-23 — Settle a split and its first new price together, or neither

- **Why:** a review of the two entries above reproduced eight defects. The fetch log adds that the source records a split late: of the ten splits it was asked about on the ex-date itself (2026-11-05 to 12-21), eight appeared only the next night.
  So "no split tonight" proved nothing, yet the `recheck-refused` stage admitted the new-scale price on it and marked old-scale shares there: a held 1:10 split showed 189,990 instead of 99,990 for a night. Two crashes before reconcile left an order ten times too large for good.
- **What:** only an answer from a later night rules a split out. For a name a book holds or has an order in, the source's full restated history settles the split first, and the new bar enters in the same transaction; without that proof neither does, and the book keeps its last close.
  A verdict and its rebuild are one commit; a retry that no longer replays is reported instead of stopping the night; entitlement projections scale the same lots as the book; a fill booked a night late still proves its lot's scale; a dividend quoted after a later split pays per old share;
  and a ticket sent before the open after a missed nightly fills at that open, not an earlier one.
- **Evidence:** `tests/test_split_night_books.py` runs the nightly stage order on a file store and covers each defect. 80 combinations of ratio, same-day move, late record and late restatement: the worst error is one night at the previous close, never the ratio. 48 of 48 sampled held names have a stored history the source confirms bar by bar, bar the unsettled last session.
  All 33 live books rebuild to identical cash and shares under old and new code. Dress rehearsal on a trimmed store copy against the live source, with three real splits (WDCX 1:4, QUAL 4:1, GLTR 10:1) rewound and held by a test book: all three settle in one pass to the right shares,
  while the source leaves every 22 December close blank, and the other 374 positions do not change.
- **Metrics:** registration revision 36. Rebuilding one book takes 0.4 s instead of 8 s, because the copy takes only the applied splits. A real move of 44% or more in a held name is now marked one night late.
- **Next:** nothing admitted.

## 2026-12-23 — Give new studies a gate that can recognise a realistic edge

- **Why:** P28, approved 2026-12-23 by the owner's delegation. The deflated-Sharpe rule passes a true information ratio (IR) of 0.5 only 0.4% of the time.
- **What:** `farm/study/gate.py` holds the history screen, the five-look clean test, the family register (five variants, four families a year, 50% power through the whole gate) and the seeded simulation that runs the same rule functions.
  One marker per family and look; matched skill and net-of-withholding money comparisons; a volatility-neutral mean-return check; registered reports print gross, cost, net and `CAN KILL, CANNOT PASS`. No threshold was changed and no old study is judged again.
- **Evidence:** `python -m pytest -q -W error tests/test_study_gate.py` passes. One million families a column: false pass 0.46% (SE 0.01), and 1.21% (0.01) for a family whose history always lies, against a 1.25% cap;
  power 20.0%, 51.9% and 95.5% (SE up to 0.05) at IR 0.8, 1.2 and 2.0, against 21%, 53% and 96% planned.
- **Metrics:** in the 2026-12-23 snapshot.
- **Next:** nothing admitted. The first registration under the gate needs a plausible IR of about 1.2.

## 2026-12-23 — One size-aware cost model for new studies

- **Why:** P28 item 3 and a separate measured cost model described the same profile; the flat tier charge ignores order size, venue and time of day.
- **What:** `ibkr_size_v1` and its harsher case `ibkr_size_harsh_v1`: the stored fee table, a public-report spread by tier scaled in the morning, size impact, no spread in auctions, and volume caps. P28 lists where the two sources disagreed and why each choice was made.
  Frozen today; only a study registered since can use it. Books and accounts cannot select it. `accept_spreads` compares it with two later months of public reports.
- **Evidence:** `python -m pytest -q -W error tests/test_costs_ibkr_size.py` passes. Events, portfolios, reports and run identities under all six existing profiles are byte-identical to `d5c39666` (1,493,021 bytes); their hashes are unchanged and no pinned file was touched.
- **Metrics:** in the 2026-12-23 snapshot.
- **Next:** run `accept_spreads` once the October and November 2026 files are public; until it passes, treat the spread as provisional.

## 2026-12-23 — Show an unaccepted cost profile, and record what serial correlation does to the gate

- **Why:** P28 review before landing: the size-aware profile awaits its acceptance check, one power cell was wrong, and serial correlation was untested.
- **What:** registrations and reports using `ibkr_size_v1` print "cost profile not yet accepted" until a passed result for that exact profile is recorded; nothing is blocked. The plan's power at IR 0.5 is corrected from 6% to 5%.
  A Newey-West variance for the gate was measured and not adopted: without correlation it costs 3.5 points of power at IR 1.2 against the plan, over the two allowed. The gate statistic and thresholds are unchanged.
- **Evidence:** `python -m pytest -q -W error tests/test_costs_ibkr_size.py tests/test_study_gate.py` passes. On 200,000 families of daily paths at correlation 0.1 the current statistic passes 0.89% (SE 0.02) of dead families, and 2.19% (0.03) when history always lies, over the 1.25% cap.
- **Metrics:** in the 2026-12-23 snapshot.
- **Next:** decide the gate's variance rule before the first registration.

## 2026-12-23 — Adopt a gate statistic that allows for serial correlation

- **Why:** the previous entry left the variance rule open. With positive daily correlation the iid statistic breaks the 1.25% false-pass cap. No study is registered and no outcome was seen, so this is a design choice.
- **What:** the history t and every clean z use the larger of the iid and the Newey-West variance, lag frozen at 21 sessions; a study cannot pass one in. Thresholds are unchanged. The registration power check simulates the same statistic, so five variants on 15 years at IR 1.2 (49.6%) are now refused; 1.25 passes.
  `farm/study/gate_paths.py` reproduces the correlation table. P28 records the dated deviation and shows the adopted numbers.
- **Evidence:** `python -m pytest -q -W error tests/test_study_gate.py` passes. On 200,000 families of daily paths, dead families pass 0.41%, 0.57% and 0.65% (SE up to 0.02) at correlation 0, 0.1 and 0.2 with 30% false history.
  The cap does not hold when all history is false: 1.46% at 0.1 and 1.65% at 0.2 (SE 0.03). Without correlation, power is 18.5% at IR 0.8 and 49.5% at IR 1.2, below the 21% and 53% first planned.
- **Metrics:** in the 2026-12-23 snapshot.
- **Next:** nothing admitted; the first registration can use the gate once this lands.

## 2026-12-23 — Give each timer its own due time in the deployer look-ahead

- **Why:** reproduced defect. `systemctl --user show -p Id -p NextElapseUSecRealtime A B C` prints `NextElapseUSecRealtime=` before `Id=` here, and the parser assumed the reverse.
  Every due time went to the previous timer and the first was lost: the 09:12 publication start was read as the retention timer's, and `massive-daily` got the settlement timer's 11:55 instead of 11:20.
- **What:** `tools/auto_deploy.py` reads each blank-line-separated block whole, with the schedule contract's own parser. A listed timer that systemd does not describe now skips as `schedule-unknown` instead of counting as not due.
  The other `systemctl show` readers in `tools`, `server` and `ops` already read whole blocks or a single unit.
- **Evidence:** `python -m pytest -q tests/test_auto_deploy.py -k either_property_order` fails in both orders before and passes after; on the host's real timers all five due times now equal each unit's own `systemctl show`.
- **Metrics:** tools +2 lines, tests +34.
- **Next:** nothing admitted.

## 2026-12-23 — Converge a re-pin in one pass

- **Why:** the "Single-pass `tools/repin.py`" line of `docs/scope.md`, approved by the orchestrator on 2026-12-23. Each forward module hashes itself with only its expected digest masked,
  but the digest was computed before the amended predecessor was written into it, so the first pass always committed a wrong expected digest.
- **What:** `tools/repin.py` writes the amended text with a placeholder digest first, has the module's own code hash that text from a temporary copy of the closure, and then puts the result in. Nothing it refuses or registers changes.
  The test stubs now hash themselves as the real modules do.
- **Evidence:** `python -m pytest -q tests/test_repin.py -k one_pass` fails before and passes after. Revision 35 replayed from `be77205f`: the old tool needs a second pass; the new tool's single pass gives the three modules, fixtures and tests
  byte for byte as the published two-pass result (only the cited commit ID and the self-hash differ), and `--check` then prints `registration is current`.
- **Metrics:** tools +18 lines, tests +20.
- **Next:** nothing admitted.

## 2026-12-23 — Name the deployed identity when two revisions ship on one day

- **Why:** reproduced defect, caught by the migration rehearsal of revision 36. A deploy migrates the live E1, sector and XS reports, but git holds them only after the next nightly's data sync. `tools/repin.py` read the
  committed report, so the second revision of a day pinned the identity before last as its predecessor and its migration was refused.
- **What:** when the report at the deployed commit still shows the digest that commit migrated from, the tool takes the deployed module's own digest and file list instead.
- **Evidence:** `python -m pytest -q tests/test_repin.py -k before_the_data_sync` fails before and passes after. `python -m tools.repin --rehearse` was refused on the first revision 36 and passes for E1, sector and XS on this one.
- **Metrics:** tools +14 lines, tests +24.
- **Next:** nothing admitted.

## 2026-12-23 — Trim: finished one-off studies and proofs removed

- **Why:** the owner delegated the removal of code nothing live uses (2026-12-23); tag `pre-trim-2026-12-23` holds the tree before it.
- **What:** the credit-confirmed, fixed-ETF, sell-in-May, turn-of-month and VIX studies, the paired walk-forward helper, the shakedowns and proofs, the backtest grid enqueuer, the execution-drag and survivor-audit reports and the unused `agent_scored` strategy are gone, with their tests. Registrations, reports and tables stay.
  Kept: `tools/audit_walkforward_migration.py` (a standing procedure) and `tools/backfill_agent_evaluation.py` (the pinned release manifest requires it).
- **Evidence:** `pytest -q -W error -n 3` on each half of `tests/`, run at once → 7,103 passed, both exit 0; ruff and compileall clean; `/health` and `/meta` 200 on a snapshot copy.
- **Metrics:** product -2,705 lines, tests -1,324.
- **Next:** nothing admitted.

## 2026-12-23 — Trim: P27 dropped and its inert v2 code removed

- **Why:** the owner delegated the decision (2026-12-23): P27 is withdrawn, to be replaced by a one-shot test of a model pinned by weight hash.
- **What:** the plan is `dropped` and moved to `docs/history/plans/`; `engine/p15v2_{statistic,labels,sessions}.py`, `farm/stats/p15_v2_power.py` and their tests are gone. The filing-text gate, the filing parser and everything P15 v1 stay.
- **Evidence:** `pytest -q -W error -n 3` on each half of `tests/`, run at once → 7,044 passed, both exit 0; ruff and compileall clean; `/health` and `/meta` 200 on a snapshot copy.
- **Metrics:** product -1,171 lines, tests -1,031.
- **Next:** nothing admitted.

## 2026-12-23 — Trim: P16 dropped; replay lab and unbound challenger code removed

- **Why:** the owner delegated the decision (2026-12-23): P16 is dropped before W9b registration; the text ridge never ran. Code is at `pre-trim-2026-12-23`.
- **What:** the replay lab, text ridge, construction books and runner, order planner, weekly operator digest (and its walk-forward stage) and 2022 agent replay are gone, with their tests.
  Kept: 15 modules and the challenger units that the pinned release manifest requires; the fill runner, quote and intraday sources and fill profile that `server/p16-registration.json` binds by hash; `server/p16_status_adapter.py` (in `/meta`); table definitions; `replay/sources`, its imports and `textlab/corpus` (used outside this repo).
- **Evidence:** `pytest -q -W error -n 3` on each half of `tests/`, run at once → 6,871 passed, both exit 0; ruff and compileall clean; `/health` and `/meta` 200 on a snapshot copy.
- **Metrics:** product -6,376 lines, tests -4,425.
- **Next:** nothing admitted.

## 2026-12-23 — Trim: P7 dropped; broker and agent code stops at the release manifest

- **Why:** the owner delegated the decision (2026-12-23): P7 is dropped; broker code for the proposed P17 is recoverable at `pre-trim-2026-12-23`.
- **What:** `GET /paper-trial/status`, the P7 status and attribution modules and the unused agent backend registry are gone, with their tests.
  Kept: every broker module and 66 of 73 modules in the group, because `tools/release_manifest.py` (pinned) requires them; the discrepancy review they import; agent data capture, its units and schedule rows, unchanged.
- **Evidence:** `pytest -q -W error -n 3` on each half of `tests/`, run at once → 6,849 passed, both exit 0; ruff and compileall clean; `/health` and `/meta` 200 on a snapshot copy.
- **Metrics:** product -1,552 lines, tests -890.
- **Next:** the rest needs a registration revision or P15's close (one line in `docs/scope.md`).

## 2026-12-23 — Name the deployed identity however many revisions shipped since the data sync

- **Why:** the same-day fix above only covered one revision. With revisions 35 and 36 both live, the committed reports still show 34, and `tools/repin.py` asked for a revision 37 on a branch that changes no pinned file.
- **What:** the predecessor is always the identity the deployed module expects. The committed report still has to be valid and of the right contract version.
- **Evidence:** `python -m pytest -q tests/test_repin.py -k before_the_data_sync` fails for "two behind" before and passes after; `python -m tools.repin --check` on this branch prints `registration is current`.
- **Metrics:** tools +1 line, tests +1.
- **Next:** nothing admitted.

## 2026-12-23 — Local model client, 8-K event table and 8-K text reader

- **Why:** orchestrator-assigned build of an approved private plan, steps 1 to 3. Nothing runs them yet: no service, timer, table or pinned file changes.
- **What:** `server/local_model_client.py` calls one llama.cpp server on loopback, compares weights, runtime, template, prompt and settings with a contract before every call, and appends a receipt per reply; a finished input is never scored twice.
  `farm/textlab/events.py` builds the event table from SEC bulk submissions, earlier Form 4 symbols and bars dated before each filing. `farm/textlab/fetch_8k.py` streams a submission and keeps the 8-K body and every EX-99 within 48,000 characters, split max-min fairly so that each document keeps its beginning; filings accepted after 2025-08-05 need a frozen registration and its hash.
  `engine/p16_filing_sources.py:dispatch` takes an optional `validate`; its default is unchanged. `engine/lib/jsonl.py` is the shared append-only file.
- **Evidence:** `fetch_8k.parse` over 15,161 archived 8-Ks (2009 to September 2024): all have a readable body; 17,199 of 17,321 EX-99s give text (77 are images only, 45 PDF); 23.5% of filings are cut and none loses a whole document (7.5% would if the limit were spent in order). Thirty random filings (seed 20261223) were compared with their source by eye.
  Faults found by these checks and fixed: an unclosed hidden paragraph that hid the rest of an exhibit, rows of zero-width spaces that used up the limit, and footnote marks joined to the figure before them.
  `pytest -q -W error -n 5` and `farm/research/tests` → both exit 0 (7,013 passed in the first), ruff clean; the new tests pass in UTC and Asia/Singapore.
- **Metrics:** product +1,082 lines, tests +795. Event table: 80,199 original 8-K rows, 30,210 eligible, 29,133 events, 2,663 issuers. No return was computed.
- **Not verified:** a real llama.cpp server and a live SEC download; both were tested against local stubs only.
- **Next:** nothing admitted here; the registered run is a separate decision.

## 2026-12-23 — Publish only the intraday days that grew, and compare each cold row once

- **Why:** the append-frontier part of the "Seal idle evidence" line in `docs/scope.md`, approved by the orchestrator on 2026-12-23. Every publication exported all 97 intraday days again (727 MB) for 5 MB of new rows, and compared every cold row with the primary twice.
- **What:** the prefix check already proves that every published cold row is still in the capture, so a day that also has its published row count is unchanged. `tools/publish_snapshot.py` reuses those files, after re-hashing them, for all three cold tables; this replaces the key-only rule, which could not cover a table without a numeric key.
  The final check compares all other rows as before. For reused days it proves that the new view reads exactly the recorded files and that every day has the primary's row count. If the previous view does not read its recorded files, nothing is reused.
  `intraday_prices` has one writer, an anti-join insert, and the store connection refuses updates and deletes on it; a changed row still fails publication.
- **Evidence:** `python -m pytest -q tests/test_publish_snapshot.py` passes; each new check fails when its guard is removed. On a primary rebuilt from the newest snapshot, one day short and then completed, old and new code publish the same 257 part files and the same 160 table hashes, equal to the live generation's. The old code's full row check of the new generation (72,015,136 cold rows) passes.
  In an already published day, a changed row, a deleted row and a deleted row replaced by a new one were each refused with the previous generation still current; a late extra row re-exported that day only.
- **Metrics:** publication without the primary copy, two pairs in alternating order on a shared host: 797 s and 928 s before, 364 s and 403 s after; process CPU 3,460 s and 3,527 s before, 927 s and 953 s after. Peak memory 37 GB before, 23 GB after; new files 2.2 GB in both. Tools -3 lines.
- **Next:** nothing admitted.

## 2026-12-23 — Per-flow model backends with a pinned identity and a receipt per call

- **Why:** orchestrator-assigned lane under the owner's delegation: the AI flows must be able to run on the owner's own model subscriptions (the personal-model-route condition in P17), without changing live behaviour.
- **What:** `server/model_providers.py` sends one tool-free JSON call to the backend a flow names: the existing proxy (default, unchanged), Claude Code headless, `codex exec`, or a loopback llama.cpp server under a `local_model_client` contract. Each refuses a reply under another model identity or one that used a tool, and appends a receipt.
  The gateway check, ops digest and runbook use provider-neutral names and still read the old ones. No caller, pinned file, unit or registration changes; switching a registered flow is an amendment (`docs/operate/model-providers.md`).
- **Evidence:** `pytest -W error tests/test_model_providers.py tests/test_model_gateway_check.py tests/test_local_model_client.py` → 110 passed, all backends against fakes; CLI flags checked against `claude --help` and `codex exec --help`, and the Codex session record's model fields read from a run without credentials.
- **Metrics:** server +429 lines, tools +4, tests +337.
- **Not verified:** a real call through Claude Code, Codex or llama.cpp (no sign-in or subscription used).
- **Next:** nothing admitted; wiring a flow is a registration amendment for the orchestrator.

## 2026-12-23 — Bump Next.js to 16.5.3 for the 16.5.2 security release

- **Why:** approved by the owner on 2026-12-23. `next` 16.4.6 is inside the affected range (16.0.0 to 16.5.1) of the eight advisories fixed in 16.5.2, five of them high, such as GHSA-4f2j-f7g9-g3gf and GHSA-88fg-wmqf-r2vf. `npm audit` does not report them yet. The dashboard uses none of the affected features and is bound to loopback, so this is a precaution.
- **What:** `next` 16.4.6 to 16.5.3 in `ui/package.json` and its lock. The lock also moves `sharp` to 0.35.6 and `tslib` to 2.9.1, and adds `@next/safe-image-optimization`, a new dependency of Next.js.
- **Evidence:** `npm ci && npm audit && npm test && npm run build` in `ui/`: 0 vulnerabilities, 73 pass, build compiles. Served on a spare loopback port, every page returns 200 and a foreign Host header still gets 400.
- **Metrics:** unchanged.
- **Next:** nothing admitted.

## 2026-12-23 — Generalise deployment and account wording in the docs

- **Why:** doc fix: design, plan and history pages mixed the generic design with deployment detail, and the public pages described run status in words that go out of date.
- **What:** the docs describe one Linux host, a separate execution host and simulated reference balances. The public pages point to the date on the generated reports for the latest run and say that the AI comparison stopped on 22 December without a verdict. No decision, plan status, code or registered value changes.
- **Evidence:** `python -m pytest -q -n 4 tests/test_documentation_integrity.py tests/test_public_hygiene.py tests/test_operating_contract.py` passes.
- **Metrics:** unchanged.
- **Next:** nothing admitted.

## 2026-12-25 — Keep the holiday week in step, and a late replay on the right share units

- **Why:** a rehearsal of 23 to 31 December and of a 25 January replay reproduced five defects. (1) The source leaves the 24 December closes blank that night: the 25 December run skipped the fetch as a holiday, so every nightly from 28 December was refused with "league session gap".
  (2) Sessions replayed after a later split was recorded fill in new shares, and the next rebuild scaled them again: 13.7 shares became 27.4 (2:1) and 4.0 became 0.4 (1:10), in four books, and a dividend paid three times too much. (3) An order sized on an ex-date night, when the new-scale bar was refused, was never rescaled: a 2:1 split bought or sold half as much, a 1:10 one ten times too much.
  (4) The holiday run's "no split" answer let a halved price in beside the old shares. (5) A source that repeats the last close as a 25 December row made every name count as failed, and the Sunday job asked for 7,846 whole histories.
- **What:** a run on a day without a session collects when the last session is missing. A split changes a book's units at its first fill on restated bars, proven by the fill's recorded open. Orders signalled since the ex-date are rescaled when no bar from it was stored that night.
  Only an answer from a later session rules a split out. A row dated on a holiday stays refused but no longer fails its name. No rule, threshold, gate or stored row changes.
- **Evidence:** the new cases in `tests/test_collect.py` and `tests/test_split_night_books.py` fail on `dbd9246b` and pass here. The nightly's own stages ran on a trimmed store copy with synthetic bars, seven nights and fifteen replayed sessions, with splits, dividends, a delisting, a rename, a halt, a blank session and a holiday row.
  All books on that copy rebuild to identical cash and shares under old and new code; after the replay the old code changes four of them and the new code none.
- **Metrics:** product +47 lines, tests +105. Five pinned files change (`engine/actions.py`, `engine/collect.py`, `engine/lib/db.py`, `sim/ledger.py`, `sim/portfolio.py`); re-pinned to revision 38 on land.
- **Not fixed:** a replay ranks the names active on the day it runs, not on the session's date, and applies the $5 floor to restated closes, so a name delisted, renamed or split in January can change the 31 December picks. A history restated by a factor that is no split leaves a break in the stored series.
- **Next:** nothing admitted.

## 2026-12-30 — Keep a failed screen correction from deleting the existing decision

- **Why:** an injected replacement insert failure left zero rows instead of the previous screen.
- **What:** compute the replacement before deleting anything. Delete and insert in the same
  transaction; keep the previous dated report when the replacement insert fails.
- **Evidence:** `python -m pytest -q tests/test_screen.py` passes all 14 cases, including retry.
- **Metrics:** product +2 lines, tests +11.
- **Next:** nothing admitted.

## 2026-12-30 — Validate sector status against the same window as its producer

- **Why:** a sparse trailing window produced ACCUMULATING, but the API returned INVALID
  because it counted observations from outside that window.
- **What:** the read model checks the reported window count against the total, then uses
  the window count for maturity. The producer, eligibility rule and stored evidence do not change.
- **Evidence:** `python -m pytest -q tests/test_sector_forward_status.py` passed all 26 cases
  with the original producer identity; the sparse-window reproduction previously failed.
- **Metrics:** server +7 lines, tests +33.
- **Next:** nothing admitted.

## 2026-12-30 — Pay account dividends in the shares that earned them

- **Why:** a late dividend quoted per post-split share credited 100 instead of 200 on a
  synthetic long; a reverse split charged a synthetic short twice the correct debit.
- **What:** convert the quoted distribution to ex-date units only for a later effective
  split from the same provider known at the quote time. Repeated folds pay once.
- **Evidence:** `python -m pytest -q tests/test_accounts_settle.py -k quote_units` passed
  all three cases, including the unchanged pre-split quote.
- **Metrics:** product +16 lines, tests +27.
- **Next:** nothing admitted.

## 2026-12-30 — Count a split-list absence only once per observation

- **Why:** feeding the same complete split response twice withdrew a split after only
  one absence. An older absence could also supersede a later repeated positive sighting.
- **What:** remember the latest positive observation and require a strictly newer capture
  before moving either withdrawal state. The existing completeness and alarm rules stay in force.
- **Evidence:** `python -m pytest -q tests/test_free_splits.py tests/test_free_sources.py`
  passed all 51 cases, including retries, stale captures and a genuine second absence.
- **Metrics:** product +2 lines, tests +17.
- **Next:** nothing admitted.

## 2026-12-30 — Do not treat an independently settled account as a completed league

- **Why:** after account settlement the league reported success with a due legacy order
  still pending and no legacy equity row for that day.
- **What:** exclude account-owned marks from the league completion check, like independent
  window marks. Keep the chronological rerun refusal and nightly continuity check.
- **Evidence:** `python -m pytest -q tests/test_league_v2.py -k independent_account_mark`
  passes: two ordinary steps produce exactly one legacy fill and mark.
- **Metrics:** product +1 line, tests +19.
- **Next:** nothing admitted.

## 2026-12-30 — Reject infinite corporate actions before acknowledging a fetch

- **Why:** provider-shaped infinite split and dividend inputs persisted as facts and the
  collection checkpoint reported success.
- **What:** refuse an infinite value before upsert. The existing checkpoint transaction leaves
  both the action and success log absent, so an uncorrected response cannot price a distribution.
- **Evidence:** `python -m pytest -q tests/test_actions.py` passed all 45 cases; the two
  new cases previously failed with `DID NOT RAISE`.
- **Metrics:** product +3 lines, tests +12.
- **Next:** nothing admitted.

## 2026-12-30 — Do not label a multi-month return as a one-month return

- **Why:** removing one interior month end from either of two otherwise identical books
  manufactured nonzero paired excess in the next month.
- **What:** compare adjacent calendar months only. Valid pairs resume at the next consecutive
  observation, including across December and January. No missing equity is filled in.
- **Evidence:** `python -m pytest -q tests/test_walkforward_monthly.py` passed all 41 cases;
  both missing-month regressions failed before the change.
- **Metrics:** product +6 lines, tests +13.
- **Next:** nothing admitted.

## 2026-12-30 — Stop tied scores from manufacturing a return spread

- **Why:** reversing identical observations flipped the positive-spread decision even
  though every name had the same score. A partial boundary tie also overweighted one name.
- **What:** equally scored names share the available tail slots. Use average ranks for
  correlation; a constant score has no rank correlation. The test and its cutoff are unchanged.
- **Evidence:** `python -m pytest -q tests/test_study_stats.py tests/test_study_gate.py
  -k 'constant_scores or cutoff_ties or mean_return'` covers both regressions and seeded size/power.
- **Metrics:** product +23 lines, tests +25.
- **Next:** nothing admitted.

## 2026-12-30 — Protect historical screens from the same-day correction path

- **Why:** correcting an older date replaced its decision and pointed the latest report
  backward, even though a newer stored screen already existed.
- **What:** refuse that correction before computing a replacement or writing any artifact.
  A retry of the newest stored screen still works.
- **Evidence:** `python -m pytest -q tests/test_screen.py` passed all 15 cases. The
  historical correction returned success instead of refusal before the change.
- **Metrics:** product +5 lines, tests +20.
- **Next:** nothing admitted.

## 2026-12-30 — Demonstrate a forward verdict changing beyond its observation date

- **Why:** a rejected order dated after the last shared mark changed the verdict while
  its observation date stayed fixed.
- **What:** add a failing synthetic regression only. Changing the forward producer could
  alter its record; neither it nor its registration was modified.
- **Evidence:** `python -m pytest -q tests/test_xs_forward_review.py -k after_last_shared_mark`
  on the original runtime fails with `REVIEW-KILL` instead of `ACCUMULATING`.
- **Metrics:** tests +15 lines.
- **Next:** review the prospective boundary before changing the forward producer.

## 2026-12-30 — Demonstrate a session horizon maturing on a closed exchange

- **Why:** a synthetic rejected New Year's Day quote matured a horizon after December 31
  without an intervening exchange session.
- **What:** add the failing test only. The current unconditional hard-reject union is a
  frozen clock definition; narrowing it could change label and review identities.
- **Evidence:** `python -m pytest -q tests/test_p15_cleanup_rulings.py -k holiday_reject`
  fails with `assert not True`. No observed SPY reject in this snapshot fell on a non-session.
- **Metrics:** tests +10 lines.
- **Next:** review this clock before starting any successor cohort.

## 2026-12-30 — Hand off the paper-engine correctness audit

- **Why:** preserve the independent reconciliation, defect proofs and two forward decisions
  which cannot be made by altering an existing record.
- **What:** document the data-to-verdict path, nine fixes and the read-only numerical check.
  The controls distinguish both forward counterexamples from registered-source refusals.
- **Evidence:** the handoff's snapshot SQL returns `(231, 3, 0)`: marks checked, raw
  differences over one basis point, and unexplained differences after dated cash receipts.
- **Metrics:** docs +266 lines; executable code unchanged in this step.
- **Next:** review the protected forward semantics before integration on the replacement host.

## 2026-12-30 — Contain a corrupt action to its ticker and an undefined period to itself

- **Why:** review of this branch found that one infinite corporate action aborted the whole fetch
  run, and that one constant-score period made the aggregate rank IC undefined.
- **What:** log the ticker as `failed` and continue; keep the storage refusal as a backstop.
  Average rank IC over the periods where it is defined.
- **Evidence:** the three new cases fail without the change and pass with it. The full suite in UTC
  and Asia/Singapore has the same 114 failures as the previous commit and no others.
- **Next:** decide the two remaining strict failures on the new host, then re-pin once with the other branches.

## 2026-12-30 — Bind historical nightly decisions to their session directory

- **Why:** replaying the synthetic month-end after a directory refresh screened three names instead of five and ordered a later listing.
- **What:** on a dated operational run whose store has advanced, both consumers bind their universe reads to that session's captured flags and names. Missing membership fails closed.
  This includes the optional leverage exclusion and the unscreened books. The ordinary nightly and research membership policy are unchanged.
- **Evidence:** `python -m pytest -q tests/test_replay_asof.py` failed both comparisons before and passes both after, including exact order quantities.
- **Metrics:** product +28 lines, tests +68.
- **Next:** verify the other mutable inputs before using a restored store.

## 2026-12-30 — Replay the four nightly decision stages against one captured market

- **Why:** on the previous release, independently changing the split basis, dividend or quarantine after a synthetic month-end changed its decisions. A backward date, a holiday and a skipped session all returned success.
- **What:** the league can read an immutable decision-time market on a separate restored book checkpoint, apply recorded split effects once, then run screen, league and both reviews in order. No historical provider fetch, account bypass, re-pin or evidence migration.
  Bare dated consumers refuse mixed vintages. A missing capture, changed split checkpoint, incomplete breadth, discontinuity or invalid prior report stops the offline replay.
- **Evidence:** `python -m pytest -q tests/test_replay_asof.py tests/test_split_night_books.py` passes 41 cases, including a 16-session comparison interrupted after screen and retried after league.
  On a snapshot-derived slice the two same-night implementations produced identical decision bytes across six consecutive December sessions.
- **Metrics:** see the lane handoff for the aggregate diff.
- **Next:** establish whether genuine pre-screen captures can be retained during the outage.

## 2026-12-30 — Keep ticket-only fills independent of the rank universe

- **Why:** the full suite reproduced a refused first fill in a legacy ticket-only book and identified an unreviewed capture attachment. A symlink into a synthetic protected store was accepted as a capture.
- **What:** only signal-generating league books require a session directory. Explicit offline replay retains the full continuity gate.
  Exclude the operational store tree for both the replay target and its read-only input. Document the attachment in the store-path audit and test its refusal through a symlink.
- **Evidence:** `python -m pytest -q tests/test_live_store_paths.py tests/test_p22_round2.py::test_migration_keeps_v1_order_on_its_league_route tests/test_replay_asof.py` passes all 17 cases.
- **Metrics:** product +5 lines, tests +21.
- **Next:** nothing admitted.

## 2026-12-30 — Hand off the evidence boundary for January replay

- **Why:** a later directory and current adjusted prices do not identify the decisions on a missed night. The retirement requires a runbook and an explicit stop when the original inputs are unavailable.
- **What:** the [handoff](docs/history/handoff-replay-asof-2026-12-30.md) records the dated input audit, restart sequence, platform checks, pin failures and the separate producer-store cutover requirement.
- **Evidence:** `python -m pytest -q -W error -n 4` in both timezones ran 7,040 tests each. Of the identical 102 failures, two were fixed and verified; all 100 remaining failures are identified registration checks. All 102 passed on the original source.
- **Metrics:** unchanged.
- **Next:** retain the independent session inputs, or preserve the forward record at the shutdown close.

## 2026-12-30 — Use the acceptance clock for eligibility and report unfinished downloads

- **Why:** three synthetic regressions failed before the fix: a UTC timestamp moved entry a day late, a later filing date admitted an after-acceptance close, and an HTTP 503 produced `completed`.
- **What:** normalize aware clocks to New York and bound both ticker and bar evidence by the earlier calendar date. The download command requires the file and hash even for an old list, and exits unsuccessfully for a pending transport failure.
- **Evidence:** `python -m pytest -q -W error tests/test_textlab_events.py tests/test_textlab_fetch_8k.py` passed all 64 cases, including the three reproductions.
- **Metrics:** product +7 lines; tests +22.
- **Next:** verify the offline scoring and evaluation path.

## 2026-12-30 — Add offline event scoring, recall checks and evaluation mechanics

- **Why:** generic scope of the approved offline evaluation assignment in `docs/plans/offline-event-evaluation.md`.
- **What:** reconcile complete capture receipts against the frozen population, verify cached text and map each final model reply to its source filings. A separate first-token recall check requires coverage and a positive control.
  Fit weekly cross-sectional controls, summarize ranks in calendar blocks and compare a size-costed auction book with two gross comparators. Input quality is checked independently of prices.
- **Evidence:** `python -m pytest -W error tests/test_textlab_evaluation.py tests/test_textlab_scoring.py` produced `7 passed`, including a future-control canary, wrong entry and exit, missing receipts, text corruption, rank ties and strict decision boundaries.
- **Metrics:** product +366 lines; tests +160.
- **Next:** offline integration and handoff.

## 2026-12-30 — Bind the capture and benchmark at the offline study boundary

- **Why:** the approved offline evaluation scope requires the same registration guard for programmatic downloads and the command, and independent gross comparators.
- **What:** all download paths require a frozen file and filing-list digest. The evaluator supports a full-calendar buy-and-hold benchmark; the equal-weight reference does not shrink to match skipped trades. Recall requests can use a separate factual instruction and verify their rendered answer boundary.
- **Evidence:** `python -m pytest -W error tests/test_textlab_{fetch_8k,evaluation,scoring,events}.py` produced `71 passed`.
- **Metrics:** product +17 lines; tests +8.
- **Next:** hand off after the timezone suites.

## 2026-12-30 — Hand off the offline event reader

- **Why:** document the completed offline rehearsal and its limits under the approved offline evaluation scope.
- **What:** the dated handoff records the regression reproductions, verification and new-host landing procedure. No service, registration pin or forward record changed.
- **Evidence:** `python -m pytest -q -W error -n 4` passed 7,038 tests in UTC and 7,038 in Asia/Singapore.
- **Metrics:** unchanged.
- **Next:** new-host integration review.

## 2026-12-30 — Refuse unbound model calls and replay verified private responses

- **Why:** migration rehearsal: no config selected the retiring proxy; an alias, a requested-only model and missing usage passed; the receipt had no response to replay.
- **What:** an absent route is disabled. CLI calls require dated snapshots, a pinned runtime and token counts. The old proxy exposes no immutable revision and is refused before generation. Completed receipts bind the responding identity to the output and exact input for offline replay.
- **Evidence:** `python -m pytest -q tests/test_model_providers.py` failed ten new or changed assertions before the fix; 43 passed after.
- **Metrics:** server +10 lines, tests +25.
- **Next:** finish the local transport rehearsal.

## 2026-12-30 — Bound local inference and validate responses at the wire boundary

- **Why:** the loopback migration rehearsal failed all eleven initial transport cases; the compatible server profile, context check, repair and cancellation controls were missing.
- **What:** reuse the local client's weight checks, request builder and loopback transport. A single deadline covers slot admission, transport retries and one schema repair. Verify the runtime and weights across the call and retain per-attempt usage. No jobs or registrations change.
- **Evidence:** `python -m pytest -W error tests/test_local_provider_transport.py tests/test_local_model_client.py tests/test_model_providers.py` passed 92 tests, including the missing-fingerprint runtime check (previously recorded as null).
- **Metrics:** server +306 lines, tests +192.
- **Next:** route the engine call sites without changing existing evidence.

## 2026-12-30 — Disconnect implicit gateway traffic at the engine boundary

- **Why:** thirteen caller and monitoring cases tried the old route or lacked a revision gate; two unit checks found the old proxy still started as a dependency.
- **What:** the engine's tool-free generation functions dispatch by role. Frozen evidence writers compare the selected identity before inference; the retired transport cannot open a generation socket. A status probe contacts the proxy only when explicitly selected.
  Removed the dependency from the job registry, rendered units and default schedule manifest. No installed unit, job switch, registration or forward record changed.
- **Evidence:** the provider, routing, local transport, job contract and two changed unit tests passed (94 tests, warnings as errors); the thirteen caller cases and both unit checks failed before.
- **Metrics:** server +47 lines, tests +74, tools +7.
- **Next:** finish the operator handoff and two-timezone check.

## 2026-12-30 — Verify answering snapshots, usage and private replay

- **Why:** the standalone scorer accepted a different model on the same build, a CLI exceeded its byte limit until it timed out, replay files were group-readable, and the snapshot API route was missing.
- **What:** verify local model IDs as well as builds, shut down an overflowing CLI, and keep replayable response files owner-only. The public Responses route checks the reported dated model and accounts for cached input separately; it never acts as an automatic fallback.
  The operator page distinguishes the three local profiles, both subscription routes, API billing and frozen cohort boundaries.
- **Evidence:** `python -m pytest -W error tests/test_model_providers.py tests/test_local_provider_transport.py tests/test_local_model_client.py tests/test_provider_routing.py tests/test_documentation_integrity.py` passed 115 tests; the new refusal, snapshot API and permission cases failed before the changes.
- **Metrics:** engine +9 lines, server +120, tests +63, docs -19.
- **Next:** run the two final timezone suites.

## 2026-12-30 — Declare the schema validator and clarify the public token bound

- **Why:** the affected tier rejected the missing direct Pydantic dependency. Public hygiene also mistook a qualified Python constant for a credential assignment.
- **What:** declare the already locked Pydantic version range and its distribution mapping; use the imported output bound directly. Neither the token limit nor a hygiene or registration gate changed.
- **Evidence:** `python -m pytest -q tests/test_packaging.py::test_direct_third_party_imports_are_declared_runtime_dependencies` failed before and passes after; the provider source now has zero hygiene findings. The historical false positive remains visible in the unsquashed range.
- **Metrics:** server +1 line, tests +1.
- **Next:** verify the unchanged checkout in both timezones.

## 2026-12-30 — Hand off provider routing with both timezone checks

- **Why:** operator handoff for the host move; the branch must not deploy from the retiring host.
- **What:** recorded the verified code revision, offline fault coverage, two expected pin failures, nine changed pins, four new dependencies and the remaining release checks. All AI jobs stay paused.
- **Evidence:** `python -m pytest -q -W error -n 4` returned 7,100 passed and two registration-pin failures in UTC and Asia/Singapore; the separate research suite passed 97 tests.
- **Metrics:** docs +70 lines; code unchanged.
- **Next:** new-host registration and public-hygiene review before landing.

## 2026-12-30 — Accept Claude's dateless snapshot IDs

- **Why:** the Claude Code backend required a dated model ID and so refused every current model.
- **What:** accept a dateless ID from generation 4.6 on, which the provider documents as a fixed
  snapshot. Keep refusing earlier dateless IDs, `latest` and bare family names.
- **Evidence:** nine cases in `tests/test_model_providers.py`; 7,109 passed and the same two pin
  failures in UTC and Asia/Singapore.
- **Next:** review the new dependency pins and land after the host move.

## 2026-12-30 — Measure idle receipts and propose the new-store rehearsal

- **Why:** the owner's documentation request promotes the existing idle-evidence proposal to P29 for review, not implementation.
- **What:** distinguish the primary from already compressed snapshot and backup parts. Specify the 30-day boundary, logical receipt contract, copy-only proof, rollback and standalone restore.
- **Evidence:** on the published 2026-11-23 receipt partition, `COPY ... (FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL 6)` of separate metadata and distinct bodies took 18,675,573 bytes versus 25,939,057; comparing all 8,144 rows found zero metadata or body differences.
- **Metrics:** product and test LOC unchanged.
- **Next:** owner approval for the copy-only rehearsal.

## 2026-12-30 — Record the cold-evidence inventory and recovery handoff

- **Why:** documentation requested for the proposed P29 rehearsal; no implementation is admitted yet.
- **What:** record per-table snapshot and backup sizes, receipt and fact growth by source, direct SQL users and the private recovery changes needed for a split store. Separate the one-partition format proof from unmeasured whole-store recovery.
- **Evidence:** reading `cold-evidence-table-census-2026-12-30.csv` with `csv.DictReader` reconciled 160 distinct tables, 3,442,794,358 external snapshot bytes and 6,624,276,219 backup Parquet bytes; all per-table deltas match.
- **Metrics:** product and test LOC unchanged.
- **Next:** owner approval for the copy-only rehearsal.

## 2026-12-30 — Pin the native DuckDB format for newly built stores

- **Why:** approved T2 change in P24's nightly-speed lane. P29 was rejected: native compression achieved the gain without another evidence layout.
- **What:** pin `v1.5.5` when creating the primary, hot generation, logical copy and rebuilt bundle; keep existing files and physical backups in their original format. Use the primary factory for store fixtures.
- **Evidence:** `python -m pytest -q tests/test_store_format.py`: the primary, snapshot, logical copy and legacy-generation restore previously produced format 64 instead of 68. All four cases pass with old-file reads, BLOB equality and a verified reverse copy.
- **Metrics:** product +11 LOC; no schema, reader or registration changes.
- **Next:** bounded paired restore and new-host handoff.

## 2026-12-30 — Preserve the destination format on a reverse logical copy

- **Why:** a verified copy from a format-68 store into an existing empty format-64 file changed its header to 65. The affected suite also rejected a new recovery import dependency.
- **What:** apply the format clause only on creation, put the shared constant in the settings module recovery already imports, and use the store factory in disposable primary and snapshot fixtures.
- **Evidence:** `python -m pytest -q tests/test_store_format.py tests/test_release_manifest.py::test_recovery_sources_match_recursive_local_import_closure`: all five pass; the reverse copy keeps header 64 and matches the original logical snapshot.
- **Metrics:** product LOC unchanged from the preceding format change.
- **Next:** complete the timed paired restore.

## 2026-12-30 — Rehearse both storage formats from the same private export

- **Why:** the approved T2 change requires a timed, row-exact restore proof before the next host is built.
- **What:** compare 157 complete tables and three dated slices, measure snapshot capture and warm reads, and record the new-host restore command in the handoff.
- **Evidence:** the paired `store_export.restore` rehearsal compared all 28,411,036 rows with `EXCEPT ALL`: zero differences. Files: 2,744,922,112 vs 2,319,200,256 bytes. The pair finished in 412.37 seconds; single-receipt reads slowed from 0.416 to 10.962 ms.
- **Metrics:** product and test LOC unchanged.
- **Next:** audit both timezone suites before landing on the new host.

## 2026-12-30 — Hand off native storage with the outstanding release gates

- **Why:** final verification for the approved T2 creation-format change.
- **What:** record the new-host restore step, private publication refusal and a test-by-test comparison against pre-T2 UTC and Singapore results. No registration or forward record changed.
- **Evidence:** `TZ=Asia/Singapore python -m pytest -q -W error -n 4`: 6,921 passed, 111 identity failures. The UTC inventory matches after retrying invalid scratch fixtures; all 111 passed on the parent. The private suite passed 178/178.
- **Metrics:** product and test LOC unchanged in this handoff.
- **Next:** resolve private branch publication with the hook owner.

## 2026-12-30 — Reproduce cross-lane failures before changing the merged readers

- **Why:** a dated rerun or retry rewound the latest screen; replay accepted infinite action inputs; the league twice overpaid a captured dividend in synthetic examples.
- **What:** exercise both screen entry paths, a two-watermark batch, capture values and both dividend readers. Also bind the market from a published synthetic generation over its independently restored book and resume filing groups from the local provider receipt.
- **Evidence:** `python -m pytest -W error tests/test_replay_integration.py tests/test_local_model_client.py::test_filing_groups_resume_from_the_verified_local_receipt`: 8 failed, 8 passed. Both restore formats passed; the incorrect dividend payments were 40 instead of 20.
- **Metrics:** tests +147 lines; product unchanged.
- **Next:** fix the reproduced cross-lane failures without changing either frozen clock.

## 2026-12-30 — Refuse every superseded screen publication

- **Why:** three cases at the integration merge returned success and rewound latest: a correction with no prior rows and two unattended retries.
- **What:** compare the requested date with the newest stored screen before any artifact recovery or historical insert. Dated directory selection is unchanged on an admissible date.
- **Evidence:** `python -m pytest tests/test_screen.py tests/test_replay_integration.py::test_historical_directory_does_not_authorize_a_superseded_correction`: 19 passed, including unchanged rows and latest report on refusal.
- **Metrics:** product -1 line.
- **Next:** verify captured split and dividend admission.

## 2026-12-30 — Reject invalid captured actions before replaying book units

- **Why:** the offline reader accepted infinite dividend and split values refused by the producer, and copied an infinite split watermark into the advancing checkpoint.
- **What:** require finite positive action values in the dated market and finite positive ratios in the capture's watermark history before touching any book or watermark. One bad producer answer remains a per-ticker failure on the collection path.
- **Evidence:** `python -m pytest tests/test_replay_integration.py -k infinite`: the three cases previously did not raise and now refuse; the mixed-watermark checkpoint remains empty. The expanded check including valid split retries and the provider batch test passed all 7 cases.
- **Metrics:** product +6 lines.
- **Next:** reconcile dividend quote units between the two book readers.

## 2026-12-30 — Use one dividend quote basis for captured market inputs

- **Why:** on the five-way merge, two captured payments were 40 instead of 20: a quote before the split opened, and a different source's split paired with the quote.
- **What:** share the effective, same-source split lookup between league and account dividends. Keep their separate position-unit and entitlement handling, and the account receipt cutoff. Legacy inputs without quote provenance cannot establish a conversion.
- **Evidence:** `python -m pytest -W error tests/test_replay_integration.py`: all 15 passed, including all eight former failures. Expanded accounting/replay coverage passed 341 cases; the six-night comparison remained byte-identical.
- **Metrics:** product +6 lines.
- **Next:** rehearse one source-only registration revision off the integration branch.

## 2026-12-30 — Give synthetic retirement tests their own public registrations

- **Why:** the local re-pin trial's truthful revision reason mentioned the synthetic book name. Sixteen retirement tests then refused `protected book: paper` in both zones; the production guard was right.
- **What:** isolate the public registration directory alongside the already isolated private references. Add a positive refusal for an exact book ID in public registration prose, checking that no stored row changes. No production guard, registration or re-pin reason changed.
- **Evidence:** `python -m pytest -W error tests/test_retire_books.py`: 36 passed. The new case failed before the fixture fix with `DID NOT RAISE`; the fixture never opened its synthetic public registration.
- **Metrics:** tests +13 lines; product unchanged.
- **Next:** check the corrected fixture under the disposable re-pin.

## 2026-12-30 — Hand off the five-way integration and its release stop

- **Why:** the replacement host needs one reviewed tree, a byte comparison and an exact registration plan; the local rehearsal reproduced a refusal to extend the frozen forward file lists.
- **What:** the [integration handoff](docs/history/handoff-integration-2026-12-30.md) records the merge parents, repairs, file digests, membership patches, protected clock measurements, per-test outcomes and ordered landing steps. No live records or integration registrations changed.
- **Evidence:** `python -m tools.repin --deployed e199e86b --check` on the disposable proposed manifests: `REFUSED engine/forward_review.py: frozen constants changed: RUNTIME_CONTRACT_FILES`. The limited re-pin, both timezone suites and unchanged same-night decision bytes are documented separately.
- **Metrics:** since the five-way merge snapshot, product +11 lines, tests +160; no executable change in this handoff.
- **Next:** authorize a forward membership transition and prospective clock decisions on the replacement host before landing.

## 2026-12-30 — Admit recorded additions to a forward monitor's input list

- **Why:** the P25 re-pin refused `RUNTIME_CONTRACT_FILES` for both valid synthetic reader additions. E1 also refused a checkpoint carrying the exact predecessor list after a membership addition.
- **What:** validate only proposed readers against existing inputs or replay's explicit check; preserve deployed and staged membership order. Record each added path and its reason. E1 checks predecessor files separately from current files.
- **Evidence:** `python -m pytest -W error tests/test_repin.py tests/test_experiment_runner.py -k manifest`: 18 passed, including cross-family predecessor edits. See the [landing handoff](docs/history/handoff-landing-2026-12-30.md).
- **Metrics:** product +21 lines, tools +72, tests +179.
- **Next:** verify one-pass convergence against the deployed predecessor.

## 2026-12-30 — Compute forward identities over the final candidate files

- **Why:** after an approved peer addition, both directions of the synthetic two-monitor test wrote a digest different from the final bytes. The earlier self-file ordering bug reproduced only on the parent of its existing fix.
- **What:** validate the manifests first, then stage changed peer modules in dependency order. Refuse circular membership before writing. Verify consecutive revisions and a second no-op invocation.
- **Evidence:** `python -m pytest -W error tests/test_repin.py`: peer directions, cycle refusal, two consecutive revisions and the historical byte-for-byte reproductions pass.
- **Metrics:** tools +21 lines, tests +30.
- **Next:** reproduce the historical public-hygiene finding.

## 2026-12-30 — Distinguish Python output limits from credential literals

- **Why:** the added-lines gate reported one credential assignment in `e313f0eb` for a numeric output limit read from a module attribute.
- **What:** check the candidate's byte span against the whole Python file, including for tiny diffs. Preserve redaction and checks for actual literals, repeated lines, serialized config and known credential prefixes.
- **Evidence:** `python -m tools.public_hygiene --range origin/main..HEAD --worktree`: `public hygiene: PASS`. All 27 scanner tests passed; both new expression cases failed on the old scanner.
- **Metrics:** tools +52 lines, tests +51.
- **Next:** rehearse the complete additive registration on a disposable branch.

## 2026-12-30 — Rehearse the complete registration and forward migrations offline

- **Why:** P25 requires a digest-only release rehearsal; the previous integration trial refused the complete forward file lists.
- **What:** stage both reviewed lists on a local-only branch, re-pin once and compare both timezone suites. Add bounded, repeatable proofs using the actual generation restorer, replay and all three migration commands.
- **Evidence:** `python -m tools.registration_identity --base e199e86b`: PASS on local revision 39. The [handoff](docs/history/handoff-landing-2026-12-30.md) records the 7,299 identical case outcomes per zone, two frozen-rule failures, six-night parity, successful replay and strict identity-only migrations.
- **Metrics:** product, tools and test LOC unchanged; two dated reproduction scripts in history.
- **Next:** isolate corrections to the two frozen rules behind prospective versions.

## 2026-12-30 — Check paper cash against an independent simulator and a closed-session clock

- **Why:** active P22 account verification; two pre-close folds filled a still-open auction, and a sourced cash deal paid before its effective New York date.
- **What:** compare documented order, fee, signed cash, corporate-action and delisting rules on seeded synthetic inputs. Refuse premature nightly folds and sourced settlements before writing; a daytime late run still recovers completed sessions. Preserve frozen fee differences as dated examples.
- **Evidence:** `python -m pytest -q -W error -n 0 tests/test_money_oracle.py --durations=3` checks 3,072 orders, 2,048 listing histories and 24 posting sequences in under 30 seconds. The original late-run regression filled both Friday and the unfinished Monday; it now fills only Friday.
- **Metrics:** product +24 lines; tests +388.
- **Next:** exercise stacked corporate actions and an inactive classifier.

## 2026-12-30 — Separate share entitlements from historical price adjustments

- **Why:** one book's old lot doubled another book's shares; cached dividend cash was $63 instead of $15.75; future settlement terms could move cash. The two dated scope examples also reproduce on retained observations.
- **What:** restrict lot evidence to its book, reconcile dividend quote units on replay, and refuse an ambiguous entitlement before posting. Scope automatic delistings to dated evidence and refuse unsupported opposite-side conversions. An inactive classifier reports same-date price evidence separately from cited share terms.
- **Evidence:** `python -m pytest -q -W error tests/test_{split_night_books,accounts_settle,replay_integration,settle,action_classifier_v2,ledger}.py`: 179 passed. [Handoff](docs/history/handoff-audit-money-2026-12-30.md) distinguishes synthetic cash errors from observed market history.
- **Metrics:** product +130 lines; tests +397.
- **Next:** audit sizing, regulatory fees and financing without changing frozen assumptions.

## 2026-12-30 — Charge executed size and measure financing on observable marks

- **Why:** a clamped auction paid impact on the unfilled shares; a depleted book threw on a zero-quantity fee; a mixed short book understated maintenance by $200. A late forced cover could buy at an opening already in the past.
- **What:** reprice the actual execution, reserve a common affordable basket and respect account isolation. Calculate per-stock requirements, carry the processing cutoff into financing, and date forced orders at their real receipt. Document sourced and model-only costs separately; do not reprice legacy fees.
- **Evidence:** `python -m pytest -q -W error tests/test_money_financing_audit.py tests/test_money_cost_sources.py`: covers dated fee differences, a one-cent rounding violation, missing marks, PDT, debt and actual forced-order clocks. Clamped execution controls and the seven affected replay cases also pass.
- **Metrics:** product +38 lines; tests +344.
- **Next:** reconcile the published book snapshot without writing it.

## 2026-12-30 — Run known-answer markets through the research verdict

- **Why:** P24 quant audit and P28 calibration. A later delisting price reversed a closed event comparison; a forced exit omitted a priced loss, portfolio marks survived delisting, and event reports crashed on a declared fallback.
- **What:** compare native next-open simulations to a hand-calculated NAV and the matched gate model. Bound comparator and settlement quotes to the holding period, keep estimated prices out of the independent check, and identify corrected runs prospectively.
- **Evidence:** `python -c 'from tests.test_research_gate_markets import measure_markets; measure_markets()'`: 0/384 gross-null and 209/384 planted markets passed. The [handoff](docs/history/handoff-audit-evidence-2026-12-30.md) gives intervals, trap results, failing examples and limits.
- **Metrics:** product +139 lines; tests +650.
- **Next:** exercise decision readers with future-only mutations.

## 2026-12-30 — Test future-only mutations at actual research decision clocks

- **Why:** P24 quant audit. A future receipt matured an earlier label, an implied historical screen changed membership, a later intraday column changed an earlier read, and a prefix receipt identified bytes outside the delivered file.
- **What:** bind inputs to their decision or label clock, preserve the old receipts, and run real public callbacks against counterfactual tapes. The [handoff](docs/history/handoff-audit-evidence-2026-12-30.md) separates supported input contracts, missing readers, and six portable failing counterexamples.
- **Evidence:** `python -m pytest -W error tests/test_strategy_future_invariance.py`: 37 passed, covering 35 registered/configured cases, a changed-decision control and a rejected mixed-time book.
- **Metrics:** product +63 lines; server +17; tests +576.
- **Next:** compare dependence and inference statistics against independent implementations.

## 2026-12-30 — Preserve published data and recover abandoned work after a killed process

- **Why:** killing a snapshot publisher at the latest rename left no readable generation. Killed backups stranded the copy and could make the next run refuse for low space. A nightly retry worked on an incomplete Git rebase.
- **What:** make the snapshot pointer the publication boundary and preserve the real predecessor and reader pins. Reclaim identified, unlocked backup and restore scratch on retry; keep published bundles immutable and put restore spill on the backup volume.
  Refuse an interrupted checkout before starting producers and release the producer lock after a killed publisher. The [handoff](docs/history/handoff-audit-platform-2026-12-30.md) includes the boundaries tested and open deploy failures.
- **Evidence:** `python -m pytest -W error tests/test_publish_snapshot.py -k restart_at_snapshot_commit_boundaries`: 10 process-death cases passed. The former latest-rename case raised `no valid published generation`.
- **Metrics:** tools +123 Python lines, tests +431, nightly shell +15; product Python unchanged.
- **Next:** audit health and readiness claims under incomplete or stale inputs.

## 2026-12-30 — Distinguish completed processes from current data and completed work

- **Why:** a killed verifier's heartbeat looked fresh after a clock rollback; a partly completed archive drain reported success; a full run-log sink still produced exit 0. The backup monitor counted an unpushed commit and the coverage cache reused a different dataset's breadth.
- **What:** use elapsed time for live worker deadlines and refuse future publication times as freshness evidence. Record soft failures and no-work stage outcomes, propagate log-write errors, and report backup age using past, observed evidence.
  Bind intraday coverage to the inputs used by the read. The [audit handoff](docs/history/handoff-audit-platform-2026-12-30.md) records the remaining provider-status and UI contract gap.
- **Evidence:** `python -m pytest -W error tests/test_drivers.py tests/test_scheduler_monitor.py -k 'full_driver_log or unpushed_backup or backup_age_counts'`: 12 passed; seven formerly failed, including body exit 3 being masked by a log error.
- **Metrics:** product Python -3 lines; server +16, tools +2, tests +248.
- **Next:** verify the gateway against installed help and loopback HTTP fixtures.

## 2026-12-30 — Check effective CLI controls and count the real structured chat request

- **Why:** the installed CLI accepted a disable flag but still reported the capability enabled. A loopback tokenizer admitted 380 reserved tokens into a 379-token context, and the prior llama.cpp count omitted the structured response format.
- **What:** check CLI feature state before a prompt leaves the gateway. Require each server's structured token counter, keep the pinned output reserve and reject missing or inconsistent counts. Keep post-answer identity and usage checks.
  The [operator guide](docs/operate/model-providers.md) and [audit handoff](docs/history/handoff-audit-platform-2026-12-30.md) distinguish supported command syntax from verified settings and actual inference.
- **Evidence:** `python -m pytest -W error tests/test_model_providers.py tests/test_provider_routing.py tests/test_local_model_client.py tests/test_local_provider_transport.py tests/test_documentation_integrity.py tests/test_model_gateway_check.py`: 173 passed. Before the fix the refusal regression reached the model invocation.
- **Metrics:** server +31 Python lines, tests +149; product Python unchanged.
- **Next:** inspect public interfaces, private artifact handling and dependency advisories.

## 2026-12-30 — Keep private model artifacts and portfolio reports within their contracts

- **Why:** normal scoring receipts and model hash caches were created `0644` under umask `022`. Three active-public membership tests failed against the existing position, order and journal read models under the public/private report separation in P22.
- **What:** require owner-only regular scoring artifacts and create private caches atomically as `0600`; preserve normal public artifact modes. Apply the existing active-public membership set before computing report counts or limits.
  Document the legacy-file transition and the limits of the passive audit. The lockfile lookup found no advisory matches; no dependency or deployment was changed.
- **Evidence:** `python -m pytest -W error tests/test_order_read_models.py tests/test_position_read_models.py tests/test_journal_read_models.py tests/test_resources.py tests/test_local_model_client.py tests/test_model_providers.py`: 238 passed.
- **Metrics:** product Python +11 lines, server +10, tests +52.
- **Next:** rehearse contention and bounded cancellation with isolated writers and readers.

## 2026-12-30 — Resume private SEC bulk loads at committed member boundaries

- **Why:** P3 bulk replay; four interruption cases failed before the fix, losing a completed prefix or leaving uncheckpointed rows after a failed write. Four unmatched-fact day-end tests also failed across the DST transitions.
- **What:** commit each batch with its cursor and bind retries to the archive identity. Add network-free replay from staged ZIPs, older pages and a dormant weekly definition; see the [data handoff](docs/history/handoff-data-free-2026-12-30.md).
- **Evidence:** `python -m pytest -W error tests/test_sec_bulk_resume.py`: six passed, including interrupted writes and changed source bytes.
- **Metrics:** engine +22 lines; tools +60; tests +190.
- **Next:** verify a real numerical restatement and full-vintage replay on a larger private destination.

## 2026-12-30 — Hold the proposed nightly split fast path after replay

- **Why:** the proposed data-source replacement requires parity with stored splits; the comparison reproduced an in-window missing key on 2026-12-15.
- **What:** add an offline row-level comparison and an unapplied actions preview patch in the [handoff](docs/history/handoff-data-free-2026-12-30.md). The nightly selection, action authority and reconciliation are unchanged.
- **Evidence:** `compare_history` on the published snapshot and 35 retained pages: 1,501 exact, 50 different ratios and 187 missing keys within the feed's date span; independent JSON expansion agreed.
- **Metrics:** engine +94 lines; tests +42.
- **Next:** resolve the discovery gaps before considering a replacement.

## 2026-12-30 — Separate earnings filing clocks from announcement times

- **Why:** P3's item 2.02 events have acceptance metadata, not verified release times. Reading the conservative bulk wall clock as the event clock misclassified the date or session in 9 of 30 checked filings.
- **What:** add an offline SGML filing proxy with explicit confidence and abstentions. Historical special opens/closes use the exchange schedule after two boundary fixtures failed using standard hours. The nightly calendar is unchanged.
- **Evidence:** `python -m pytest -W error tests/test_free_earnings_timing.py`: filing-clock and boundary checks pass; no independent release-timing error estimate is available.
- **Metrics:** engine +58 lines; tests +77.
- **Next:** independently verify release timestamps before using the proxy in a calendar consumer.

## 2026-12-30 — Measure offline headline matching on blinded editorial labels

- **Why:** the snapshot had zero mapped local RSS GUIDs out of 20,319; an ordinary short issuer name reproduced an empty match against its exchange directory label.
- **What:** a separate offline reader normalizes issuer names, refuses ambiguous aliases and demotes listicles without deleting matches. The registered RSS mapper is unchanged.
- **Evidence:** private `score_news.py` on 320 blinded titles: 213 correct ticker links, 46 spurious, 89 missed; listicle recall 9/28. Raw titles remain outside the repository.
- **Metrics:** engine +99 lines; tests +31.
- **Next:** validate on a new labelled sample before considering operational use.

## 2026-12-30 — Account for dated listings and issuer observations separately

- **Why:** P3 free security history; the old notice loader reduced two indexed participants of one accession to one CIK. Four retained directory filenames also differed from their publisher dates.
- **What:** retain dated directory and vendor interval evidence, individual SEC observations and every indexed notice participant. Compare listing coverage and same-day issuer evidence separately against actual active snapshots and stored ticker/date keys.
- **Evidence:** the [data handoff](docs/history/handoff-data-free-2026-12-30.md) records 1,374,963/1,410,272 membership observations supported retrospectively, none with proven day-end availability. Independent day-set recount agreed.
- **Metrics:** engine +258 lines; tests +180.
- **Next:** acquire dated class identifiers and verified delisting evidence without filling gaps by inference.

## 2026-12-30 — Account for the full stored price range against retained daily receipts

- **Why:** P3 independent price audit; the two-year free archive cannot corroborate decades of earlier prices. Missing inputs must be distinguishable from price agreement.
- **What:** validate and stage private receipts, classify every stored ticker/day and preserve per-field masks. Record split-scale compatibility separately as a hypothesis; no operational verifier, price or gate changed.
- **Evidence:** `write_crosscheck` on the published generation: 22,143,548 keys classified, 3,549,427 valid comparisons, 47,146 above price-comparison tolerance. The [handoff](docs/history/handoff-data-free-2026-12-30.md) gives denominators and exclusions.
- **Metrics:** engine +100 lines; tools +180; tests +214.
- **Next:** nothing admitted.

## 2026-12-30 — Rehearse the complete private table restore

- **Why:** the [host rebuild plan](docs/plans/host-rebuild.md) requires a full-size recovery check before retirement.
- **What:** measured the pinned-format restore from the exact export commit and attempted publication from its isolated store. The [handoff](docs/history/handoff-rebuild-2026-12-30.md) separates table recovery, catalog and cohort limitations, the publication refusal and the unrun decision comparison.
- **Evidence:** `python restore.py engine "$HOST/store/market.duckdb"`: all 160 table checksums matched in 734.730 seconds. The normal publisher refused its disk reserve; no comparison was claimed.
- **Metrics:** product and tests unchanged.
- **Next:** rehearse the clean install and read-only fixture.

## 2026-12-30 — Rehearse a clean install and a read-only API

- **Why:** the [host rebuild plan](docs/plans/host-rebuild.md) calls for a clean-HOME proof; the old quick start exited 127 without uv and led into collection.
- **What:** documented the prerequisites and two fixture paths. A metadata-only fixture uses the private exporter; the API probe admits only liveness and orders on loopback, with verified generation reads. The native test fixture recovers its cohort before republishing.
- **Evidence:** `python -m tools.rebuild_smoke "$PRIMARY" --expect-generation "$ID"`: health 200, mutation 405, orders 200. Without publication: orders 503, exit 1. Ten focused tests passed.
- **Metrics:** tools +212 lines, tests +166; product unchanged.
- **Next:** connect the recovery stages in one resumable command.

## 2026-12-30 — Map the inactive engine before trimming it

- **Why:** P25 retired-plan cleanup must distinguish an unreachable producer from a reader or a source file that still authenticates a record.
- **What:** the [trim handoff](docs/history/handoff-trim-2026-12-30.md) inventories 118 modules, including route, timer, CLI, migration, direct test and identity entries. Capture remains scheduled; no runtime or registration changed.
- **Evidence:** the schedule/registration command in the handoff returned `True 7 None registered_inactive`: capture autostarts, seven strategy timers are held, and staging retains its fill-measurement identity without a challenger epoch.
- **Metrics:** unchanged.
- **Next:** remove the unreachable construction writers.

## 2026-12-30 — Remove the unused construction target and recovery writers

- **Why:** P25 retired-plan cleanup; both construction callers are already gone and the surviving P16 read path uses neither writer.
- **What:** delete the two functions, leaving the table definitions, status projection, trial-census citation and limit-label verifier intact.
- **Evidence:** `python -m pytest -q -W error tests/test_p16_book_store.py tests/test_p16_transfer.py tests/test_p16_status_adapter.py tests/test_p16_reporting.py tests/test_schema_migrations.py::test_fresh_initializers_reproduce_the_newest_migration_catalog`: 23 passed before and after.
- **Metrics:** server -136 lines; tests unchanged.
- **Next:** retire the dormant filing orchestrator without removing its evidence readers.

## 2026-12-30 — Retire the unused filing scan and scoring loop

- **Why:** P25 cleanup of the dropped filing study; the checked-in runner had no scheduled or API entry and refused before opening a store with its production caller inventory.
- **What:** remove scan, dispatch and retry orchestration; retain frozen scope, request reconstruction, source validation and model identity. Move the surviving retry and raw receipt assertions to the store.
- **Evidence:** `python -m pytest -W error tests/test_p16_filing_{runner,store,client,parser,sources,report}.py`: 129 passed, including original-lineage tamper cases and immutable retry and rejected-receipt checks.
- **Metrics:** server -276 lines; tests -344.
- **Next:** prune redundant assertions without removing unique evidence or authority checks.

## 2026-12-30 — Keep the stronger catalog, migration and capture checks

- **Why:** P25 cleanup; the construction column test duplicates the frozen catalog check, and two assertion blocks inspect redundant columns or unit comments.
- **What:** keep the full catalog comparison, the migrated legacy row, the rendered unit golden and the executable capture stage tests. None of the removed assertions is a source-bound drill target.
- **Evidence:** `python -m pytest -W error tests/test_{agent_proposals,agent_shadow_schedule,agent_data_capture_runner,p16_book_store}.py tests/test_schema_migrations.py::test_fresh_initializers_reproduce_the_newest_migration_catalog tests/test_job_contract.py::test_rendered_units_and_crontab_are_exact_legacy_goldens`: 61 passed.
- **Metrics:** tests -34 lines.
- **Next:** correct the operator and product guides for the remaining surfaces.

## 2026-12-30 — Describe the paused cohorts and retained record readers

- **Why:** the runbook still described a gated filing scanner and several guides conflated installed schedules, paused production and historical verification.
- **What:** align the component and public guides with the effective install policy. Separate filing request reconstruction from removed execution and explain why broker readiness and drill evidence still need their sources.
- **Evidence:** `python -m pytest -W error tests/test_documentation_integrity.py tests/test_operating_contract.py tests/test_agent_strategy_decouple.py tests/test_agent_data_capture_runner.py`: 26 passed.
- **Metrics:** product, server and tests unchanged.
- **Next:** simplify the filing bundle checks without changing which receipts they admit.

## 2026-12-30 — Use standard multiplicity comparison for filing bundle roles

- **Why:** the retired-plan cleanup identified a redundant second set construction and a dataset-type branch impossible under the fixed receipt map.
- **What:** use a Counter to require exactly one of each role. Compare the single required dataset directly; retain receipt and cutoff checks and extend the existing refusal test.
- **Evidence:** `python -m pytest -W error tests/test_p16_filing_{store,runner,sources,report}.py tests/test_schema_migrations.py::test_fresh_initializers_reproduce_the_newest_migration_catalog`: 67 passed.
- **Metrics:** server -4 lines; tests -7.
- **Next:** compare retained responses and run both timezone suites.

## 2026-12-30 — Integrate seven reviewed branches and rehearse January release gates

- **Why:** second-wave integration of the active account, study, cleanup, source and recovery work; the [handoff](docs/history/handoff-integration-2-2026-12-30.md) records each failing merge test and its disposition.
- **What:** merge and test the seven official tips in order, keep both sides of log conflicts, and exclude the five unfinished tips. Retain the frozen scan diagnostic and legacy payout, correct a synthetic receipt clock and keep the queue helper inside the audited shell sources.
  Hold out the untracked rehearsal helper, the unpackaged HTTP probe and the historical metrics refresh. Verify the combined branch and apply the landing packet only on a disposable local branch.
- **Evidence:** `cmp "$REFERENCE/decisions.json" "$MERGED/decisions.json"` exited 0 on all 888,724 bytes. The local trial had 7,623 passes and the same three failures in each timezone; the public unpinned results and intermittent restore refusal are in the handoff.
- **Metrics:** since the first-wave snapshot: product +1,054 lines, server -342, tools +578, tests +3,897.
- **Next:** preserve and verify the private recovery and comparison inputs off-host before the January rehearsal.

## 2026-12-30 — Restore a published generation from any folder

- **Why:** a generation copied to a replacement host could not be restored. Rows were read from the copied files, but the row-count check queried the published view, which names absolute paths on the original host.
- **What:** `_restore_generation` counts the manifest's own files next to the generation. A table with no parts counts as zero.
- **Evidence:** `tests/test_store_format.py::test_generation_restores_after_its_folder_moves` failed before the change with `BackupError` on the missing path and passes after it. The store-format, backup, publication and replay-integration tests pass together.
- **Metrics:** product +8 lines, tests +13.
- **Next:** restore the packed production generation with its original folder hidden, then again on the replacement host.

## 2026-12-30 — Complete the inactive January membership packet

- **Why:** on the previous staged packet, `test_p15_registered_file_hashes_match_checkout` failed at closure with one extra path: `engine/queue_status.sh`.
- **What:** add the sourced shell helper to both P15 seed lists, refresh the seven proposed hashes against the combined code, and identify the two forward patch blobs on this base. Neither seed is applied to the public registration.
- **Evidence:** with the new seeds staged, `python -c 'from tests.test_p15_registration import REGISTERED_PATHS as p, _local_dependency_closure as walk; print(len(p), sorted(walk(p)-p))'` printed `182 []`. Seven added hashes matched their files.
- **Metrics:** unchanged.
- **Next:** resolve the record-opening boundary before admitting either clock version.

## 2026-12-30 — Stop the clock proposal at the existing record boundary

- **Why:** the proposed activation must not change horizons or verdicts for records already open.
- **What:** record the two counterexamples on the unfinished clock branch and the distinction between a later mark and a new XS opening. No registered rule, test, setting or runtime source changed.
- **Evidence:** the [in-memory Python probe](docs/history/handoff-landing-3-2026-12-30.md#2-clock-versions-stopped) on the WIP printed `None True 1`, then `2027-01-01 False 0` on the same inputs.
- **Metrics:** unchanged.
- **Next:** verify the membership-only revision on the never-pushed rehearsal branch.

## 2026-12-30 — Verify January membership on a local registration revision

- **Why:** the old packet failed the registered checkout-hash test at the missing shell input; identity planning alone did not establish membership.
- **What:** stage both complete seeds and re-pin once against the recorded predecessor on a local-only branch. Compare every listed hash to the checkout and cited source; keep the public registration and evidence untouched.
- **Evidence:** the [focused pytest command](docs/history/handoff-landing-3-2026-12-30.md#3-local-re-pin-and-test-accounting) gave `2 failed, 218 passed` in each timezone, including the now-passing membership test. Both failures are clocks. The shared limiter refused a slot-file write, so neither full suite ran.
- **Metrics:** unchanged.
- **Next:** publish the replacement-host gates and stop conditions.

## 2026-12-30 — Publish a stop-first replacement-host landing checklist

- **Why:** an identity pass and a local-only revision are not authority to land the public branch or start its producers.
- **What:** give staging commands, expected outputs and stop conditions for the real predecessor, both membership seeds, one re-pin, the clock checks, both full timezone suites and restored evidence. Name the exact staged commit as the unit of any later decision.
- **Evidence:** the three-defect pytest command in the [checklist](docs/history/landing-checklist-2026-12-30.md) requires three passes; the local revision gives one pass and two failures. No replacement-host deployment was attempted.
- **Metrics:** unchanged.
- **Next:** keep the release on hold; no clock activation is admitted.

## 2026-12-30 — Exclude pre-purchase closes from event delisting values

- **Why:** `test_after_hours_buyer_and_comparator_cannot_exit_at_an_earlier_close` returned a close of 100 before a purchase at 10, instead of the declared fallback of 7.
- **What:** carry the event's entry clock into the terminal price lookup for both the trade and its comparator. Preserve real subsequent closes, including zero, and distinguish future runs with a new core version.
- **Evidence:** `python -m pytest -W error tests/test_study_simulate.py -k after_hours_buyer` passed all three cases after the fix.
- **Metrics:** product +6 lines, tests +20.
- **Next:** nothing admitted.

## 2026-12-30 — Never overwrite a concurrent remote-restore receipt

- **Why:** `test_remote_restore_preserves_a_receipt_published_during_verification` failed with `DID NOT RAISE`: a second drill silently overwrote the first receipt.
- **What:** publish the complete staged receipt with an atomic link that refuses an existing destination. Keep scratch cleanup and the already-published receipt intact on refusal.
- **Evidence:** `TZ=Asia/Singapore TEST_SPEED_TMPFS=0 python -m pytest -W error tests/test_backup_database.py -k remote_restore` passed all eight cases, including five interrupted drills.
- **Metrics:** tools +12 lines, tests +16.
- **Next:** nothing admitted.

## 2026-12-30 — Keep optional stage warnings distinct from failed driver runs

- **Why:** `test_stage_work_decides_digest_and_driver_report` reproduced an optional stage's nonzero exit changing a successful nightly from WARN to FAIL.
- **What:** preserve the stage work status in the digest and use it alongside the exit code. Count a mixed run as failed, show its individual degraded stages, and keep historical exits without work status fail-closed.
- **Evidence:** `python -m pytest -W error tests/test_ops_digest.py tests/test_stage_timings.py tests/test_drivers.py` passed all 218 tests.
- **Metrics:** tools +31 lines, tests +51.
- **Next:** nothing admitted.

## 2026-12-30 — Report a failed dated-log write to the surviving driver log

- **Why:** `test_full_driver_log_cannot_hide_or_replace_failure` found that the cron reader reported OK (or still running) after the dated log returned ENOSPC.
- **What:** emit the completion marker only after the body and its log succeed. If either fails, emit a failure marker on the surviving output and preserve the first body failure.
- **Evidence:** `python -m pytest -W error tests/test_drivers.py -k full_driver_log` passed for body exits 0 and 3.
- **Metrics:** product -3 lines, tests +5.
- **Next:** nothing admitted.

## 2026-12-30 — Make synthetic restore commits independent of user Git ignores

- **Why:** an inherited JSONL exclusion made both disk restart tests fail verification: the fixture committed the manifest but not its named anchor.
- **What:** stage only the explicit restore plan and its generated payloads, even when a user's ignore rules match them. Test a real fetch under an isolated Git ignore configuration.
- **Evidence:** `TZ=Asia/Singapore TEST_SPEED_TMPFS=0 python -m pytest -W error tests/test_backup_database.py -k remote_restore` passed all eight cases with the exclusion. The production verifier was unchanged.
- **Metrics:** tests +6 lines.
- **Next:** nothing admitted.

## 2026-12-30 — Preserve a book's share units across successive restatements

- **Why:** `test_later_split_does_not_erase_an_older_lots_basis_evidence` rebuilt a ten-share lot to 40 instead of 80. A projection could also keep its previous 20-share answer.
- **What:** compare each recorded open with the cumulative split factors on that book's first usable fill bar. Refuse conflicting proofs before committing the adjustment. Use the same effective splits for replay, dividends and checkpoint invalidation.
- **Evidence:** `TZ=UTC python -m pytest -W error -n 3 tests/test_{split_night_books,ledger,actions,accounts_settle,replay_speed,replay_asof}.py` passed 166 tests, including rollback and old/new-unit books.
- **Metrics:** product +14 lines, tests +111.
- **Next:** nothing admitted.

## 2026-12-30 — Keep the preceding screen report until a correction commits

- **Why:** the correction's `COMMIT` failure test left the old rows but lost their dated report. A killed process with matching header counts let `--skip-if-done` publish the wrong ticker successfully.
- **What:** write the replacement to a pending report and rename only after commit. Refuse unattended publication and advancement while the outcome is unresolved; explicit replay of that date completes the correction.
- **Evidence:** `TZ=Asia/Singapore python -m pytest -W error tests/test_screen.py tests/test_replay_integration.py` passed 38 tests.
- **Metrics:** product +8 lines, tests +36.
- **Next:** nothing admitted.

## 2026-12-30 — Document the unresolved same-day dividend recovery hold

- **Why:** normal and late settlement refuse ambiguous dividend units in one account, then the next nightly stops before screening because the active books no longer agree on a checkpoint.
- **What:** preserve an opt-in synthetic reproduction and the [independent review handoff](docs/history/handoff-review-3-2026-12-30.md). No adjustment, checkpoint, registered value or continuity gate changed to clear the stop.
- **Evidence:** `python -m pytest tests/manual/dividend_unit_continuity.py` remains red: `active portfolio checkpoints disagree: 2026-10-09, 2026-10-12`.
- **Metrics:** tests +36 lines.
- **Next:** obtain sourced dividend units and an approved recovery procedure.

## 2026-12-30 — Reuse only completed, matching ledger projections

- **Why:** an appended fee, split or FIFO timestamp changed a fresh fold but not its cached close; a refused sale left the scratch state partially posted for its retry.
- **What:** compare the actual event prefix, synchronize its fill times and resume scratch cash and lots only after a successful fold. The [handoff](docs/history/handoff-money-3-2026-12-30.md) records the disposition of the unfinished tests.
- **Evidence:** `python -m pytest -q tests/test_money_projection_audit.py` had four failures before and four passes after, including the corrected sale that previously failed twice.
- **Metrics:** product -35 lines; tests +71.
- **Next:** verify unchanged and reverted settlement marks.

## 2026-12-30 — Preserve close-mark revisions without duplicating retries

- **Why:** settling the same completed sessions twice appended two identical equity checkpoints despite identical cash, lots and marks.
- **What:** compare with only the latest mark receipt for that account and session. Leave prior rows in place, including a correction that returns to a previously observed price.
- **Evidence:** `python -m pytest -q tests/test_accounts_settle.py::test_unchanged_retry_preserves_receipts_but_records_reverted_marks` failed before on duplicate receipts and passed after, including unchanged retries at later clocks.
- **Metrics:** product +8 lines; tests +36.
- **Next:** verify the provisional-open cache discrepancy.

## 2026-12-30 — Use the same provisional-bar decisions in cached replay

- **Why:** a provisional open fault carried the prior $100 close and rejected an order in cached replay; the normal path marked $103 and correctly left the order pending.
- **What:** cache the existing mark eligibility and provisional-open predicates separately. The bad open is never executable, and a settled bad bar gets neither exception.
- **Evidence:** `python -m pytest -q tests/test_replay_speed.py -k open_fault` failed the provisional case before the fix; both cases pass in UTC and Asia/Singapore after it.
- **Metrics:** product +11 lines; tests +24.
- **Next:** compare generated multi-account histories with independently accounted balances.

## 2026-12-30 — Check generated independent account histories against signed cash

- **Why:** the active account plan requires deterministic full-fold money; a generated history on the original ledger failed when a second identical night appended more mark receipts.
- **What:** compare partial covers, split units, dividend corrections, weekend interest and borrow, and delistings against a decimal journal. Replay the same histories in the opposite account processing order and check economic receipts on retry.
- **Evidence:** `python -m pytest -q tests/test_account_history_properties.py` passes all four seeds in each timezone; a one-cent borrow overcharge failed the independent category check.
- **Metrics:** product unchanged; tests +169 lines.
- **Next:** compare the affected failures with the integration baseline and complete the two full timezone runs through the shared limiter.

## 2026-12-30 — Account for the paper ledger audit verification

- **Why:** the [money handoff](docs/history/handoff-money-3-2026-12-30.md) needs a distinct outcome for each affected test and an explicit record of the unrun release checks.
- **What:** record the isolated rechecks, exact match to the unpinned integration failure set and instructions for the outstanding full timezone runs. No further accounting change.
- **Evidence:** `python -m tools.affected_tests --run --workers 3 --base origin/lane/integration-2` with the documented retries: 6,172 passed and the same 114 failed IDs as integration; all 11 new cases passed in both timezones.
- **Metrics:** product and tests unchanged.
- **Next:** run both full timezone suites with writable shared limiter locks.

## 2026-12-30 — Check trial deflation against independent return arithmetic

- **Why:** the deflation reference had 11 failures on the original APIs: a constant positive series returned probability 1, identical trial Sharpes supplied dispersion, and an uncounted peer supplied a hurdle.
- **What:** add separate inactive sample and inventory diagnostics. Use the full counted inventory for selection and only comparable measured rows for dispersion. No active evaluation path or registration changed.
- **Evidence:** `python -m pytest -W error tests/test_deflation_reference.py tests/test_p16_statistics.py`: 29 passed, including independent CDF, quantile, moment and sample-variance checks.
- **Metrics:** product +92 lines; tests +98.
- **Next:** verify the cross-section draft.

## 2026-12-30 — Isolate cross-section uncertainty and matched comparison checks

- **Why:** nine original reference assertions failed; identical cluster means produced nonzero standard error, and invalid comparison inputs could report observed skill.
- **What:** add inactive estimators for cluster and session statistics and strict inputs for matched comparisons. Keep active reports, fold selection, the trial ledger and the spread gate unchanged.
- **Evidence:** `python -m pytest -W error tests/test_study_cross_section_reference.py`: 15 passed, including an exact unequal-cluster standard error and a scalar matched-cell example.
- **Metrics:** product +78 lines; tests +129.
- **Next:** verify the monthly walk-forward draft.

## 2026-12-30 — Check monthly uncertainty without rewriting walk-forward verdicts

- **Why:** the original monthly API failed 17 cases; identical excess returns produced a t statistic near 1.61e16 and a synthetic `BEATS` verdict, while overlapping or missing months could count as evidence.
- **What:** add an inactive reader that pairs dated observations, refuses gaps for inference and leaves zero-variance statistics undefined. The frozen verdict function and active monthly reports are unchanged.
- **Evidence:** `python -m pytest -W error tests/test_walkforward_monthly_v2.py tests/test_walkforward_monthly.py`: 60 passed, including a closed-form Bartlett standard error and a conditional bootstrap variance check.
- **Metrics:** product +115 lines; tests +124.
- **Next:** finish the verification handoff.

## 2026-12-30 — Close the synthetic evidence audit handoff

- **Why:** record which unfinished diagnostics were verified, which edits were dropped, and which counterexamples still fail.
- **What:** summarize the three independently checked drafts, untouched pins, known failures and full-suite limitation in the [handoff](docs/history/handoff-evidence-3-2026-12-30.md). No runtime change.
- **Evidence:** `TZ=UTC python -m tools.affected_tests --run --workers 3 --base origin/lane/integration-2`: 2,256 passed, 15 skipped, 113 failed; all failing IDs appear in the integration record.
- **Metrics:** unchanged.
- **Next:** nothing admitted.

## 2026-12-30 — Park an account pending sourced dividend units

- **Why:** on the integration base, `python -m pytest tests/manual/dividend_unit_continuity.py` failed the next night with `active portfolio checkpoints disagree: 2026-10-09, 2026-10-12`.
- **What:** record the book, ticker, ex-date and frozen checkpoint, show the hold in status and the ops digest, and let unaffected books advance. Missing or unexplained checkpoints still stop the night.
  A sourced old- or new-share denominator releases the book only with its verified catch-up. Preserve independent risk halts and the legacy league rollback.
- **Evidence:** `python -m pytest tests/test_dividend_unit_continuity.py` passes 13 cases, including changed facts, interrupted recovery, a second ambiguity and an unrelated checkpoint failure.
- **Metrics:** product +250 lines; server +1; tools +12; tests +214.
- **Next:** run the full integration suites in both timezones.

## 2026-12-30 — Preserve independent failures across successive dividend holds

- **Why:** with two ambiguous tickers and an intervening reconciliation mismatch, the next continuity check did not raise after the second ticker was parked.
- **What:** check for independent failures since the first hold in the current uninterrupted episode. An unsuccessful fold cannot start a fresh episode.
- **Evidence:** `python -m pytest tests/test_dividend_unit_continuity.py -k second_ticker_hold` now stops the nightly and preserves the risk halt after both dividends are sourced.
- **Metrics:** product +1 line; tests +20.
- **Next:** nothing admitted.

## 2026-12-30 — Recover a sourced dividend when no peer can publish

- **Why:** `test_only_book_can_recover_its_blocked_session_without_inventing_a_peer` recorded the source but refused the only book forever for lack of a peer.
- **What:** a sourced retry can finish the originally blocked session if every active book is parked and their anchors agree. Normal nightly and intake checks still require a real completed checkpoint.
- **Evidence:** `python -m pytest tests/test_dividend_unit_continuity.py -k only_book` verifies refusal before sourcing, then one payment and a verified mark after sourcing.
- **Metrics:** product +7 lines; tests +17.
- **Next:** nothing admitted.

## 2026-12-30 — Bound interrupted dividend recovery before peer writes

- **Why:** after source commit and interruption, a newer price caused the documented late retry to advance the healthy account, creating a checkpoint disagreement that blocked both recipients.
- **What:** establish the verified recovery frontier before the first account fold; a newer unprocessed bar cannot advance peers during dividend catch-up.
- **Evidence:** `python -m pytest tests/test_dividend_unit_continuity.py -k restart_after_source_commit` retries through the CLI, pays the long and short exactly once, and leaves every book on the agreed date.
- **Metrics:** product +12 lines; tests +4.
- **Next:** nothing admitted.

## 2026-12-30 — Surface a reconciliation mismatch behind a separate manual halt

- **Why:** `test_source_can_arrive_after_an_independent_reconciliation_halt[True]` showed that the gate advanced after a new mismatch when a manual halt was already protecting the held book.
- **What:** record the independent mismatch even when no new risk halt is needed, and include that event in the dividend checkpoint check. Keep the original halt reason.
- **Evidence:** `python -m pytest tests/test_dividend_unit_continuity.py -k source_can_arrive` blocks both mismatches and preserves the appropriate halt after verified recovery.
- **Metrics:** product +3 lines; tests +4.
- **Next:** nothing admitted.

## 2026-12-30 — Verify the frozen account before reporting a dividend-only hold

- **Why:** changing a held book's cached cash by one dollar still produced nightly exit zero.
- **What:** verify already committed balances and marks before skipping the unresolved fold; a real mismatch follows the existing failure path without paying or advancing the book.
- **Evidence:** `python -m pytest tests/test_dividend_unit_continuity.py -k corrupt_frozen_balance` now detects the discrepancy, preserves the last mark, and refuses the next continuity check.
- **Metrics:** product +2 lines; tests +12.
- **Next:** nothing admitted.

## 2026-12-30 — List the dividend hold in the January membership packet

- **Why:** a full trial landing of the combined branch failed `test_p15_registered_file_hashes_match_checkout`: the packet predates `engine/accounts/dividend_units.py`.
- **What:** add the file to the P15 seed and update the checklist's expected count. The public registration is unchanged.
- **Evidence:** with the new seed staged and one local re-pin, the registration test passes and the full suites in UTC and Asia/Singapore leave only the holiday-clock and late-rejection cases. The reference decisions are byte-identical.
- **Metrics:** unchanged.
- **Next:** decide the two clock questions on the replacement host.

<!-- append-only-tail: insert new verified entries immediately above this line -->

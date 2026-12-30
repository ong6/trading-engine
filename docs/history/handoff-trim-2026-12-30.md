# Engine trim handoff | 2026-12-30

Base: `3496a294` on `lane/integration`. This is a source-maintenance branch, not a
deployment or a change in trading authority. Admission: [P25, scope 7](../plans/p25-ship-autodeploy-cleanup.md).
The earlier removal is at `pre-trim-2026-12-23`; no new tag is needed.

## 1. Reachability before removal

The [module table](trim-reachability-2026-12-30.csv) covers all 37 agent modules,
29 broker modules including both adapters, and 52 challenger-lab and related
offline modules. Each row distinguishes direct production imports, HTTP handlers,
unit/wrapper/manual/schema entry, direct test imports and identity dependencies.
An import closure includes conditional imports, not just executed calls. Empty
test cells do not mean no coverage. Package initializers are implicit. The table
describes what the checked-in installer **can** enable, not an inspection of the
replacement host. Start there with producers off as the [integration handoff](handoff-integration-2026-12-30.md) requires.

| Entry | What the code actually permits |
|---|---|
| Agent capture | The effective schedule autostarts the capture timer. With no-op callbacks its runner dispatches price observations, corporate actions and provider responses. Only independent-price capture skips on the paused shadow policy. Keep the service, four callbacks, observation ledgers and their readers. |
| Shadow, P8, P9 and P15 | All seven strategy timers are paused by policy, not removed. Shadow still has a control CLI and read endpoints; the API registers 14 agent GETs and two POSTs independently of the timers. P8 status, P9 evaluation, P15 validation, reporting and comparator rules stay. No inference or mutation request was needed to inspect the routes. |
| Broker and paper authority | No broker submission route or timer. The readiness route loads the contract, human evidence and paper risk types; the paper decision route uses the intent contract. The review/migration CLIs remain callable. All 29 files are release inputs. The agent drill reads 99 exact source/test files; the separate broker drill identity reads 46. Removing even a bound test makes verification fail, not merely slower. Keep these files and the explicit no-live-adapter check. |
| Baseline and retained state | `run_fresh_initializers` resolves the baseline's dotted names dynamically; it is not the frozen DDL runner. The [published table census](cold-evidence-table-census-2026-12-30.csv) has retained agent drill runs and no broker or P16 table rows. Empty tables still have catalog and restore contracts. This census says nothing about separate historical stores. |
| P16 challenger | The installed policy holds the timer disabled. Both normal and copied-store entry points refuse the staging registration before taking a lock or opening a store. The trial census cites the runner by source line and names both prompts. Keep the census, cited source and record readers. |
| P16 evaluation and fills | The evaluation API invokes `p16_status_adapter` for P15 kill propagation and the separate P16 projection. The staging registration checker reads eight exact W6 files even with no active challenger registration. The inactive registration never grants fill authority. Keep the baseline simulator, status, label validation, calibrations, schemas and frozen bytes. |
| P16 filings and offline research | No scheduled W3 filing scan/scoring entry. The old runner also reconstructs cutoff-bounded inputs and verifies retained lineage. The offline filing reader uses the parser and sources independently. Replay/text modules read separate historical artifacts; even the otherwise unreferenced lessons fixture reproduces the frozen corpus identity. Keep these readers and inputs. |

To repeat the schedule/registration check without touching unit state or opening a store:

```sh
python -c 'from server import schedule_contract as s, p16_registration as p; print("trading-engine-agent-data-capture.timer" in s.autostart_units(), len(s.paused_agent_strategy_timers()), p.load(required=False), p.load_execution_realism()["status"])'
```

Result: `True 7 None registered_inactive`. `GET /meta` on the retiring host returned
200. Also inspected the app route objects without starting its lifespan, both drill
source lists, migration dispatch strings, the job registry and each registration.
`tools.release_manifest` is itself P15-pinned; the release readiness response
includes checkout identity independently of the market snapshot. Equal records
alone cannot prove that response byte-identical across commits.

The documentation and operating contracts passed (17 tests). The affected run
against `origin/lane/integration` had 113 failing IDs, all present in the
[unpinned integration baseline](integration-test-outcomes-2026-12-30.csv).
The worktree hygiene scan and metrics budget passed.
Item 1 changes documentation only. Pinned files changed: none. Next: remove
unreachable writers in coherent groups, keeping positive record-reader checks.

## 2a. Retired construction writes

Removed `claim_recovery_window` and `record_target` from `server/p16_book_store.py`
(136 lines). `git grep -w` on the baseline found only their definitions. On
`pre-trim-2026-12-23` it also finds the two since-removed construction modules.
Neither writer participates in `status_projection`, label validation, catalog
initialization or the census citation near the top of the file.

Before and after: 23 passed across the book store, transfer, status adapter,
reporting and `test_fresh_initializers_reproduce_the_newest_migration_catalog`.
Affected selection: 4,098 passed, 114 failed; every failed ID matches the unpinned baseline.
No files listed in a registration or the release manifest were deleted. No pin,
manifest patch, schema change or migration. Next: retire the unentered W3
network and scoring orchestration but keep input reconstruction.

## 2b. Retired filing producer

Removed the W3 scan, scoring dispatch, lock/retry orchestration and their
producer-only tests. No timer, route or CLI called them. On the predecessor,
both entry points returned `unconfigured` without a contact and
`shared_dispatch_required` with a synthetic contact; neither opened a store.
The historical dispatch-prerequisite check is not an indication that a filing
producer exists. The later offline filing reader is a different consumer.

The retained tests reconstruct a request from its exact stored bundle and
cutoff, check actual model and request identity, reject altered lineage, and
require retries and rejected raw receipts to match their original attempts.
Schema, store, model validator and prompt are retained. Six filing test files:
129 passed. The affected selection had 1,057 passes and 113 baseline failures,
no new failed IDs. Server -276 lines; tests -344. `server/p16_filing_runner.py` is a
release-list member, still present and still needed by the reader: **no
listing change**. No registration-pinned file changed. No listing patch for
landing; the reader must not be removed from the manifest.

## 3. Test reductions

Removed one column-list test. Its stronger replacement already uses the actual
initializer and compares the full catalog with independent frozen DDL. A local
negative control renamed one column and the catalog test identified
`tables:p16_limit_attempts`. The proposal upgrade's surviving SELECT asserts all
five fields and the original row in one query. The capture test no longer
requires four comments in a unit file: the job goldens check the real command
and the capture tests check dispatch. Neither drill binds the edited tests.
61 focused tests passed; no order, fill, data, retry or evidence gate was
removed. The affected run had 1,018 passes, 113 baseline failures, zero new
failed IDs. Tests -34 lines. No pinned files touched.

## 4. Current guides

Updated the product and plan index, operating scope and runbook, component
map, architecture and public guide. They distinguish configured capture from
observed host activity; paused cohorts from retired producers; and absence of
broker execution from availability of manual review and evidence checks.
The historical P16 plan already lives in `docs/history/plans/`. Kept it there
and kept the cited prompts, trial census and design documents. No proposed job
became authorized. Documentation, operating-contract, strategy-policy and
capture checks: 26 passed. No source, unit, schema or pin change.
Affected: 1,213 passed, 113 baseline failures, no new failed IDs.

## 5. Filing bundle admission

One standard-library `Counter` comparison requires exactly one component per
expected role. Every value in the existing role-to-dataset mapping is a
single string, so a direct equality check is sufficient. Ordering, receipt
identity, refusal messages, and the schema do not change. All 124,992
comparisons of role sequences of length zero through five against the
subsets of the five existing roles agreed with the old check. The store test
now additionally refuses missing and repeated roles and a valid receipt from
the wrong dataset. The augmented test passed on the predecessor; 67 store,
filing and fresh-catalog tests passed after the change. Server -4 lines;
tests -7. `server/p16_filing_store.py` stays in the release list; no listing
or registered-file change. No dependency added.
Affected: 1,632 passed, 113 baseline failures, no new failed IDs.

## 6. Size and verification

Physical lines of Python, integration base to `f467daaa`. The server detail
uses the exact module selection in the inventory; the last two rows use
`tools.metrics_snapshot` for the complete areas, not just edited files.

| Area | Before | After | Change |
|---|---:|---:|---:|
| Server agent modules (37) | 22,189 | 22,189 | 0 |
| Server broker modules and adapters (29) | 14,382 | 14,382 | 0 |
| Server P16 (18) | 7,686 | 7,270 | -416 |
| Engine, farm and simulator P16 / offline modules (34) | 8,495 | 8,495 | 0 |
| All server Python | 67,642 | 67,226 | -416 |
| All tests under `tests/` | 122,316 | 121,931 | -385 |

No other production area changed. In particular, no unit, registration,
forward record, schema or dependency changed. The [offline response
reproduction](repro_trim_routes.py) belongs to this archive, not the
operator toolchain. Read its exclusions before running it.

### Response bytes

The [comparison by route](trim-route-bytes-2026-12-30.csv) records HTTP status,
size and SHA-256 of the complete, unmodified response body. `same_status_and_body`
comes from comparing the **actual bytes**, not parsed JSON. The API was invoked
in-process against published generation `market-20261229T224849403379Z`,
read-only; it was never deployed. The first capture used integration code
before edits. The two git-sensitive reads (`/meta`, authority readiness) were
repeated on clean, pushed `0a36a4c3`; candidate responses were measured on
clean, pushed `f467daaa`.

**51 of 53 equal, 835,131 matching bytes:** 37/39 GETs (including the four
framework resources), 13/13 rejection responses to mutation requests, and the
separate P16 evaluation component at a fixed UTC instant. All HTTP statuses
matched. P8/P9 status, context, attribution, shadow attempts/control, fault
drills, observation readers and the P16 component produced equal 200 bodies.
Six unknown-account GETs were 404 on both sides, not successful account reads.

- **`GET /agent/authority/readiness`:** both 200, both 45,222 bytes. Only the
  actual commit, tree and derived manifest/readiness digests differed. A new
  release cannot honestly repeat the previous source identity.
- **`GET /ready`:** both 503 because the generation worker was deliberately
  not started. Only `readiness_budget_seconds` differed: 56,161 outside market
  hours versus 12,600 inside. Separately, both actual code trees returned the
  exact first 563-byte body at 14:06:01 UTC and the exact second body at
  14:42:00 UTC on December 30 when supplied only the same clock. No response
  field was patched, and the raw comparison remains unequal.
- **Not run:** `/agent/evaluation/status` would expand restricted filing
  receipts and event labels; its P16 component was run separately.
  `/accounts/{account_id}/results` opens a writer, even for GET. No authorized
  mutation, inference, system scheduler probe, sealed filing, production
  worker lifecycle or HTTP header parity is claimed. `/meta` used the same
  unavailable scheduler input on both sides.

To repeat on another machine, first verify the published generation and its
parts by the normal restore procedure. Use the **same physical snapshot** in
both captures on that machine. From the source-identical integration reference
and then the candidate, run `python -B "$REPRO" "$SNAPSHOT" "$PRIVATE/before"`
and `python -B "$REPRO" "$SNAPSHOT" "$PRIVATE/after"` respectively, using the
same archived script and locked environment. Keep both fresh output directories
outside the store and any checkout. Compare two clean trees tracking their
published refs so the source-sensitive responses describe the right releases:

```sh
python -B "$REPRO" compare "$PRIVATE/before" "$PRIVATE/after"
```

This verifies each capture and returns nonzero on any unequal status/body
pair, including source and clock differences.

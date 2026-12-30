# Unattended engine audit, 2026-12-30

Branch `lane/audit-platform`, based on `3496a294`. This is branch evidence, not
deployment approval. All crash tests use disposable stores, checkouts or test
doubles. No production service, schedule, evidence record or registration was changed.

## 1. Crash points

| Path | Interruption and next run |
|---|---|
| Nightly | Killed the shell process group at each of 20 dispatches, including conditional republish; a fresh run dispatched all 20. Dispatch stubs do not prove producer idempotence. Seven real screen and four legacy-league interruptions around commits and report writes recovered the clean-run rows and report bytes. Recovered screen counters are marked unknown rather than invented. |
| Nightly lock | A killed snapshot child left the parent's producer flock blocking the enrichment writer. The parent now explicitly unlocks after the child returns; the separate whole-run guard remains held. |
| Nightly checkout | Killed a real local rebase between replayed data commits. The old driver ran all stages successfully without the second commit's file. It now refuses before the first producer, preserving the rebase for explicit resolution. Aborting in the fixture restored the original commit and file. |
| Snapshot | Killed the publisher after installing a cold part, hot-build WAL, cohort blob, hot DB, manifest, staged link, latest rename, signatures, and during retirement. Also sent SIGTERM at the latest rename. Previously a pre-commit kill could displace the rollback generation; termination at the pointer change could leave it dangling; interrupted retirement left manifests; a skipped tick left build scratch. The staged link is the commit marker; verify before and after switching, preserve the actual predecessor, and clean abandoned scratch under the publisher lock. The post-switch rejection case holds a real reader pin on the rejected file. |
| Backup | Killed local backup creation at 11 boundaries, including generation materialization. Incomplete copies previously consumed the reserve on retry. A new attempt can reclaim a private, tagged, unlocked staging directory for its exact destination. Once published the bundle verifies, and create refuses to overwrite it. A forced DuckDB external sort also reproduced a spill path incorrectly rooted under the descriptor filesystem; it now uses private staging space. |
| Restore drill | Used a synthetic local Git remote. Killed after init, remote configuration, fetch, checkout, and receipt publication. An interrupted checkout previously survived a retry. The scratch lease now survives in-flight Git children and is reclaimable on retry with the same scratch and receipt paths. Success is recorded after cleanup. A verifier reading the backup during publication observes an unchanged bundle. |
| Automatic deploy | Real local Git remotes, fake services, SIGKILL after 16 operations on a code-only deploy. Before the in-flight marker a retry generally deployed directly; between marker and post-check it recovered, then deployed; after verified-state publication it kept the target. The exception was mirror initialization (below). An untracked sentinel survived every case. A kill after marking the target verified but before the receipt can still leave no receipt for that attempt. |
| Manual release | No-migration adapter, real state/receipt files and fake host operations. SIGKILL immediately after each of the 37 writes on prepare/apply/verify. After the `prepared` state, all 34 retries reached `verified`; the three earlier interruptions refused to overwrite the same release directory, before host activation. This does not simulate boot, disk cache loss, or the effects of real unit activation. |

**Open deploy defects, outside lane ownership:** Run
`python -m pytest -q docs/history/repro_deploy_restart.py` on this branch. These four
explicit diagnostics are expected to fail until the deployer is repaired; they are not
part of the ordinary suite. They use real process death and no host services:

- After cloning the mirror but before setting its upstream URL, the retry reports
  `skipped:up-to-date` against the wrong repository and leaves the old checkout in place.
- After the recovery reset, or after the first of two data-only cherry-picks, the next
  recovery reports `recovered` with the second data file absent. Commits being reachable
  in Git is not the same as restoring them to the active checkout.
- After rollback clears the in-flight state but before the receipt records refusal,
  a retry attempts the same code again.

Checks: `python -m pytest -q -W error tests/test_drivers.py` passed all 54 cases.
The release journal's existing `fault or killed or retry or terminal_state or crashed`
selection passed 17. To repeat the larger drills from the repository root:

```sh
PYTHONPATH=. python docs/history/repro_nightly_restart.py shell
PYTHONPATH=. python docs/history/repro_nightly_restart.py data
PYTHONPATH=. python docs/history/repro_release_restart.py
```

The last command exits nonzero for the three non-resumable preparation writes.
The shell dispatch drill does not cover the internals of network
collectors, private accounts, forward producers or remote sync; no production
data or private model was needed. No claim of power-loss durability.

The backup cleanup does not identify old untagged scratch directories, scratch on
volumes without user extended attributes, or a process killed between initial `mkdir`
and tagging. It warns when tagging is unsupported. Do not remove an unknown directory
on the strength of its name. Pre-existing well-formed legacy snapshots do not say
whether they were ever published; this change does not infer that from their names.
Backup tests substitute capacity and release-identity fixtures; the fsync case
interrupts a representative member write rather than each member in turn.

P15 pins changed in item 1: `engine/run_daily.sh`, `tools/publish_snapshot.py`,
`tools/backup_database.py`. No pin or registered value was updated.

Item 1 checkpoint `08e95481`: 33 targeted regressions passed; all 175 backup
tests passed. The affected tier passed lint and compilation. Its two shards had
117 failing IDs: 114 matched the integration baseline CSV exactly. The remaining
projection-code identity check and two historical re-pin checks passed on isolated
rerun against static source without passing shard selection to nested pytest.
No repair or re-pin was attempted on those checks.

## 2. Truthful status

| Signal | Reproduction and result |
|---|---|
| `/health` and `/ready` | Liveness deliberately says nothing about the store. After a backwards clock step the dead worker and overdue verifier formerly appeared healthy. Elapsed time for heartbeats, pending work, retries and recent I/O failures now uses a monotonic clock. A generation dated in the future stays readable, but `/ready` returns 503 and reads carry `X-Generation-Stale: true`. Normal quiet-primary and stale-warning policies are unchanged. |
| Snapshot timer | A changed store with a future capture was skipped as "-60 minutes old". An in-window retry now republishes and the test reads the changed row. Age-bounded callers refuse impossible capture times. A persisted failure time in the future starts the normal backoff at detection rather than holding the job for an extra two days. |
| Intraday coverage | Two synthetic input sets had identical counts and latest timestamps but different per-name completeness. Usable names changed from one to zero for both intervals while the old report still showed one. Pinned reads now key the result on the manifest; direct reads account for the coverage inputs. No verdict flip or production cohort claim is inferred. |
| Driver and archive work | A nightly child exiting 3 appeared as stage exit 0; an archive drain returned success with a selected row still pending. Preserve fail-soft nightly completion and record the unsuccessful stage and its code. A scheduled cutoff is `noop`. The archive dispatch maps the queue's explicit partial result to 75 while real failures keep their exit codes. The reproduction used the actual drain lock; the nightly lock alone was not the queue guard. |
| Disk full | With the nightly run log on `/dev/full`, `tee` reported ENOSPC, yet the nightly exited 0. When both the body and the log failed, the log error also displaced the original body failure. The driver now reports the failed log and returns the body error when there is one. The store reserve was not changed or bypassed. |
| Off-host backup | A local-only Git commit was credited even without a remote; a future-dated success masked stale or missing evidence; age rounding declared a copy current just after the limit. Use the last observed `origin` tracking refs, ignore future timestamps, and round the displayed age conservatively. This is not a remote connectivity or restore probe. |

**Open provider-status defect:** `python -m pytest -q -s docs/history/repro_provider_session.py`
uses the real verifier and a synthetic two-name store. With zero or one newest-session
comparison it reports `not_checked` or `partial`, but both public projections say `current`.
With two of two, all three agree. The UI validates the public fields and whole-window
count relationships exactly. The permanent change needs the UI read contract as well as
`server/market_health.py`; neither the comparisons nor the counts were changed to hide this.

The public nightly driver result still means **process completion**, not "every stage did
the work". The current UI rejects a new `partial` nightly state. Consult the stage log,
timing records and digest for the work outcome. No paused producer was activated. Tests
covered the synthetic states above, not every research-family readiness gate, host clock
adjustment, or exhausted filesystem; `/dev/full` was the log sink only.

Existing P15 pins touched by item 2: `engine/lib/driver.sh`, `engine/lib/snapshots.py`,
`engine/run_daily.sh`, `tools/publish_snapshot.py`. The nightly's new shell dependency
`engine/lib/queue_status.sh` also needs review for inclusion in a future registration.
No threshold, file list, or frozen rule changed. Item 2 checkpoint `ef2dc5ea`;
the combined nine-module status, driver and publication check passed 456 tests.

## 3. Gateway programs

| Interface | Evidence and result |
|---|---|
| Codex CLI 0.167.2 | All generated switches appear in `exec --help`; the actual argv with `--help` returned usage, not a model response. `features list` under the generated disables returned `shell_tool=false`, `apps=false`, **`unified_exec=true`**. This build does not meet the route's requested controls. The gateway now refuses before sending a prompt. The [official configuration reference](https://developers.openai.com/codex/config-reference/) documents ignored user opt-outs. |
| Claude Code 2.1.358 | All 12 generated switches plus `--version` appeared in the installed help. Help documents text stdin, JSON, the empty tool list and the effort values. It does not promise the absence of managed policy or hooks. No model call, sign-in or owner configuration was used. |
| llama.cpp | A real loopback fixture implements the [chat input-token contract](https://github.com/ggml-org/llama.cpp/blob/2a9fb59e7bac6e5c4d24c21bd2919214801cc7c5/tools/server/README.md#post-v1chatcompletionsinput_tokens-token-counting). An approximate raw-token count previously admitted a structured request the fixture could not fit. The gateway sends the same chat body to the required counter endpoint and refuses if absent. |
| vLLM | The [tokenize protocol](https://github.com/vllm-project/vllm/blob/4d0abd8808c5996d65fcbf9a57de77a47af1b82c/vllm/entrypoints/serve/tokenize/protocol.py#L122) accepts the chat format and reports the model capacity. The fixture reproduced admission of 380 reserved tokens into a 379-token context. The gateway includes `response_format`, checks the returned count against the token list, and respects the lower context limit. |

The CLI tests inspect their installed programs when available; the protocol tests use TCP
on loopback, synthetic weights and replies. Existing post-answer checks for identity,
usage and tool use still apply. Actual inference, billing, installed model weights,
compiled server builds, external APIs and managed-policy behavior were not exercised.
Neither gateway module is in the existing P15 file list; both were already named in the
integration handoff as dependencies awaiting authorized registration review.

## 4. Defensive security

- **Files:** normal scoring receipts and the weight hash cache were both `0644` under
  umask `022`. Both now use `0600`; normal gateway receipts were already private.
  Broader-mode old files are refused without modifying evidence. The [operator
  guide](../operate/model-providers.md) describes pre-start permissions. Independent
  tests checked that public atomic creation remains `0644` and an existing `0640`
  public target keeps its permissions. Parent-directory ACLs and host credentials
  were not inspected.
- **HTTP:** enumerated 37 GET and 13 POST application operations, including eight
  GET and eight POST account-service operations. The launcher uses loopback. No static
  mount or `FileResponse` was found. The default interactive documentation references
  external browser assets; `/openapi.json` does not need them. No browser request
  was made. Disabling the pages or serving those assets locally is an owner decision.
- **Public membership:** the three public portfolio read models now restrict positions,
  orders and journal fills to active public portfolios before computing list counts
  or applying limits. UTC and Singapore tests used only a fictional membership
  fixture. No authenticated account behavior, stored record or order rule changed.
  Sampled SQL path and filter values were bound parameters, not a proof about every
  SQL expression. The account-results GET has a contractually permitted write; not
  all HTTP GETs are read-only internally. No new cache policy was introduced.
- **Packages:** at 14:40 UTC, 58 Python and 66 npm public locked versions were found
  at their registries. OSV and the corresponding registry advisory feeds returned
  zero matching advisories. This is not a source audit, an installed-OS inventory,
  or proof of future safety; no package or lifecycle script was installed.
- **Model inputs:** a synthetic 2024 filing stayed inside the user input of a
  tool-free request; its text did not alter instructions or tools. Three bounded RSS
  parsing, append and recovery checks passed. Role-specific validation and
  independent evidence checks matter because even correctly separated text can
  influence a model. There was no inference, attack simulation or test of model
  immunity. No sealed material was opened.

## Queue

Item 4: 238 tests passed across the six relevant modules. The existing P15 pin
changed here is `engine/lib/resources.py`. No registration was updated.
Items 5 through 7 have not been completed. Full timezone runs follow the item
checkpoints. The automatic deployer needs its own repair before unattended use.

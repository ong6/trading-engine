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

## Queue

Items 2 through 7 have not been completed. Full timezone runs follow the item
checkpoints. The automatic deployer needs its own repair before unattended use.

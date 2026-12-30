# January landing handoff | 2026-12-30

**Hold.** Start from `lane/landing`, based on the [five-lane integration](handoff-integration-2026-12-30.md)
at `3496a294`. The deployer's recorded predecessor was `e199e86b` (revision 38);
the read-only API reported generation `market-20261229T224849403379Z`. Recheck both on the new host.
No registration, stored verdict or trial count has changed on this branch.

## 1. Additive forward manifests

The original planner refused a valid transitive input and the replay reader with
`frozen constants changed: RUNTIME_CONTRACT_FILES`. The planner now considers only
proposed additions: the deployed monitor's existing input graph or its explicit replay
membership requirement must name each tracked file. It preserves relative order against
both the deployed and any already registered staging manifest. The revision reason names
each family and path; introducing another reader requires a fresh reason.

Removal, reordering, duplication, unknown or missing paths, a reader for the wrong
monitor, hand-edited predecessor fields and other constant changes are refusals, not
refreshes. E1 now checks the exact predecessor membership just as sector and XS do.
`tests/test_repin.py` and the synthetic E1 predecessor migration exercise the changes;
the original E1 migration rejected the valid predecessor before writing.
The unpinned affected run reported 113 known integration failures and no new failed ID.

Pinned source touched: `farm/experiment_runner.py`. `sim/session_replay.py` is a proposed
P15/sector/XS addition, not yet a registered member. No active file list was extended.

Remaining: single-pass proof, hygiene, disposable release rehearsal, prospective rules,
new-host checklist and inactive pin-surface proposal.

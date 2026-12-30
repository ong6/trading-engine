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

## 2. One invocation per revision

The original self-file write-order defect was fixed in `443b600b`. Running
`test_one_pass_converges_when_every_closure_changed` against the planner from its
parent reproduced the expected-vs-actual digest disagreement after one apply.
The current test exercises two consecutive revisions, each with all three families
changed: one invocation writes two commits; an immediate check and apply write none.

The additive policy also exposed a distinct case: when one manifest includes another
monitor's source, both directions of `test_plan_uses_final_bytes_of_any_manifest_peer`
failed because the planner hashed the peer's *unmodified* bytes. It now stages final
peer bytes in dependency order; a circular manifest refuses before any write. The
January additions do not introduce a peer edge. No registered file touched in item 2.

## 3. Historical hygiene finding

`python -m tools.public_hygiene --range e313f0eb^..e313f0eb` changed from one
`credential_assignment` in the provider's Python payload to `public hygiene: PASS`.
The assignment rule now recognizes unquoted Python attribute references and numbers
from the complete blob's syntax tree. Quoted, serialized, commented and non-Python
values still go through the existing literal checks. Fixed credential signatures are
always checked against the original bytes. All 27 hygiene tests pass; the full range
from `origin/main` and worktree pass. No pinned file touched.

## 4. Disposable release rehearsal

Starting at `6408bbfc`, the local-only rehearsal applied the two reviewed patches in
`cbbc7e74` and ran one `tools.repin --deployed e199e86b --reason-file ...`.
It wrote `94afd754` (three source identities and the predecessor fixtures) and
`77269c39` (revision 39). These are local receipts, not refs to fetch or deploy.
The next `--check` reported `registration is current`; `tools.registration_identity
--base e199e86b` passed. All 181 P15 files matched their registered bytes and cited
source. No file under `data/` changed. E1 retained its list; sector and XS each
added `engine/lib/session_inputs.py` and `sim/session_replay.py`. No active pin or
published forward record on the landing branch was replaced.

The migration proof (`0c9a691d:docs/history/rehearse_landing_records.py`,
held out of second-wave integration) copied 12 tables (3,944,448 bytes)
from the read-only latest generation and ran all three actual migration commands.
Every successor JSON matched the full predecessor object with only the expected
runtime identity substitutions, including XS's nested protocol digest. Markdown
matched after normalizing the digest and E1 render time. The scratch DB checksum
and source report bytes stayed unchanged. A fresh six-night parity run reproduced
all 888,724 bytes by the integration handoff's recorded digest.

The [checkpoint replay](rehearse_landing_replay.py) published and restored a synthetic
generation, including its report cohort. The real replay CLI advanced both monitors
one session, wrote five equity marks and filled one order at the next open. Retry
left nine ordered tables, both JSON reports and the capture unchanged. Four recorded
sector anchor bars came read-only from the published generation; no replacement
quotes were invented for the sector holdings. This is not a missing-night recovery.

Both helpers take the pinned checkout from `PYTHONPATH`, the immutable generation from
the published latest link, and a **new** output directory outside either checkout:

```sh
git show 0c9a691d:docs/history/rehearse_landing_records.py > "$WORK/rehearse_landing_records.py"
PYTHONPATH="$PINNED" "$PYTHON" "$WORK/rehearse_landing_records.py" \
  "$DEPLOYED" "$SNAPSHOT" "$WORK/migration"
PYTHONPATH="$PINNED" "$PYTHON" "$LANE/docs/history/rehearse_landing_replay.py" \
  "$SNAPSHOT" "$WORK/replay"
```

At `77269c39`, four-worker full suites used both file shards in each zone:
`python -m pytest -W error -n 4 --test-shards=2 --test-shard=N` (N=0,1)
and `python -m pytest -W error -n 4 farm/research/tests`. UTC and Asia/Singapore
had identical 7,299 distinct case IDs and outcomes: 3,822 passed + 2 failed on shard 0,
3,378 passed on shard 1, 97 research passed; no skips or errors. The complete
remaining failures were:

- `test_holiday_reject_does_not_mature_a_session_horizon`: a synthetic rejected
  New Year's Day quote matures the frozen P15 one-session horizon (`assert not True`).
- `test_order_after_last_shared_mark_cannot_change_verdict`: a later synthetic
  rejection changes the frozen XS `ACCUMULATING` result to `REVIEW-KILL`.

Neither is a pin refusal. No deployed rule, test expectation or release gate was
changed for this rehearsal. ARM, real January inputs, remote CI and deployment were
not exercised. No rehearsal commit was pushed.

Remaining: prospective rules,
new-host checklist and inactive pin-surface proposal.

# January landing decision | 2026-12-30

**Hold.** Base: `85d6930c`. This branch carries a membership proposal, not an
active registration. The recorded deployed predecessor was `e199e86b`, revision
38; `GET /meta` returned HTTP 200. Recheck the predecessor on the new host.

## 1. Membership packet

Apply the [P15 seed](integration-p15-closure-2026-12-30.patch) and
[forward seed](integration-forward-closure-2026-12-30.patch) together, only
on a disposable staging branch. Neither patch is a registration by itself.

- On the old packet the unchanged `test_p15_registered_file_hashes_match_checkout`
  failed at dependency closure: the only extra item was `engine/queue_status.sh`,
  sourced by `engine/run_daily.sh`. The new packet adds it to both lists.
- From all 175 predecessor paths the existing P15 dependency walker finds
  exactly 182. The two proposed lists equal that set. No predecessor entry
  changed; all seven added digests match this tree (four old seed hashes
  needed refreshing). This proves membership, not identity of the full tree.
- For sector and XS the forward planner admits the same two additions as
  before: `engine/lib/session_inputs.py` and `sim/session_replay.py`. E1 has
  no addition. These are curated manifests, not every transitive import.
- Reviewed all seven files in `ad3094b9`, the unfinished landing tip. It has
  no membership change. None of its activation logic, tests, re-pin changes
  or prefix verifier is included. See the [integration handoff](handoff-integration-2-2026-12-30.md)
  for the original three failures and earlier rehearsal, not results on this tree.

Pinned files touched on this branch: **none**. No stored report, trial,
registration or threshold changed. Pending: clock disposition, local-only
re-pin and independent timezone gates, and the replacement-host checklist.

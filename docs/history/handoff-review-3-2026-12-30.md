# Independent integration review, 2026-12-30

Base: `85d6930c` on `lane/review-3`. Review against the merge base with
`origin/main`. Only synthetic inputs are used to exercise money and recovery
paths. Nothing here authorizes release, re-pinning or a historical correction.

## Verified repairs

- **After-hours delisting:** an event bought at 17:00 could exit at 16:00 on
  the same day. A separately held comparator did the same. Start the terminal
  close search after acquisition in both paths. The declared fallback applies
  only if no eligible close exists; a later observed zero is still a price.
  The `after_hours_buyer` regression returned 100 rather than 7 before repair;
  all 76 tests in the five related study modules passed after it. New runs
  carry a new study-core identity. No registration or previously generated
  result changed. No pinned files touched.
- **Restore receipts:** a second drill could replace a receipt published after
  its initial existence check. Verified the overwrite with overlapping mock
  verifications; now the finished receipt is linked into place only if the
  destination is still absent. Disk-backed Singapore restore tests: 8 passed.
  Concurrent publication also yielded exactly one winner. P15-pinned:
  `tools/backup_database.py` (not re-pinned). This is not a diagnosis of the
  two previously intermittent disk-backed restore tests.
- **Disk-backed restore fixture:** both `restart_after_sigkill[add]` and
  `[checkout]` passed unchanged on clean disk. With a fixture-local Git
  `*.jsonl` exclusion they both failed at the same missing anchor as the
  original run. `git ls-tree` showed the file missing from the synthetic
  commit, although it existed before staging. Stage only the declared fixture
  bundle, plan and research files, independent of user ignores. All eight
  remote restore checks passed on disk under Singapore with that exclusion.
  No production verifier or pinned file changed in this repair. The original
  trace confirms the missing file but the original commits and scratch
  directories are unavailable; their exact cause remains unproven.
- **Optional nightly work:** an `exit=3, work_status=degraded` stage from a
  successful synthetic run was reported as a failed run. Both the hourly and
  historical readers now distinguish a degraded run from one with any terminal
  failure, while retaining the exit code. Stored rows without a work status
  retain their original exit-based interpretation. P15-pinned:
  `tools/stage_timings.py` (not re-pinned).
- **Split units:** a later split could erase the evidence for an earlier
  restatement. A synthetic ten-share lot with successive 2:1 and 4:1 splits
  rebuilt to 40 instead of 80; a cached entitlement could stay at 20. Match
  cumulative split factors against the first trusted open for each fill
  and account. Reject ambiguous or chronologically conflicting proofs before
  committing the adjustment. Projections use the effective sequence, not the
  number of tickers. The synthetic quantities, dividend cash, checkpoint
  invalidation and transaction rollback were checked: 166 focused tests in
  UTC and all ten added regressions in Singapore passed. P15-pinned:
  `sim/ledger.py`, `sim/portfolio.py` (not re-pinned). No historical repair.
- **Log write failure:** the dated log device refused writes, the body returned
  zero, and the cron transcript nevertheless ended in `done`. The real reader
  classified it as OK. The synthetic `/dev/full` check now reports a failure
  for a successful body and preserves the exit code of a failed body. This
  requires one surviving output; total loss of both logs was not tested.
  P15-pinned: `engine/lib/driver.sh` (not re-pinned).
- **Screen correction:** a kill just before DuckDB commit left OLD in the
  database but NEW in the dated report. The next unattended retry published
  NEW and returned success: the two screens had identical header counts.
  Keep the prior dated report intact until commit. An interrupted correction
  leaves a `.md.pending` file and stops publication, including on the next
  date. Retry that correction explicitly with the same dated inputs; do not
  delete the pending file to clear the stop. The screen and replay integration
  tests passed (38 in Singapore), including failures on both sides of commit.
  P15-pinned: `engine/screen.py` (not re-pinned).

## Verification limits

- The full-suite limiter cannot acquire its shared slots from this checkout:
  all three lock files are mounted read-only. Both timezone suites are pending.
- No native ARM machine or production-size restore was exercised.

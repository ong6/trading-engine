# Paper ledger audit continuation, 2026-12-30

Branch `lane/money-3`, integration base `85d6930c`. Review of the six files in
`c988bc75`, the unfinished follow-up to the [first money audit](handoff-audit-money-2026-12-30.md).
All inputs below are synthetic; no published account or market history was opened or rewritten.

## Offline projection

- **Keep** the event-prefix and scratch-state fixes in `sim/ledger.py`. On the base, a
  late fee left cash $1.25 too high, a late account split left two shares instead of four,
  and a late timing receipt left the wrong FIFO lot. A refused sale partially consumed
  the scratch position: even after the missing purchase arrived, its retry refused again.
- `tests/test_money_projection_audit.py` reproduces all four on the base. The FIFO
  case appends a timing receipt to an unstamped league fill; it does not change a fill
  or establish that an active account producer changed a timestamp. Cached results
  must equal a fresh replay. The scratch target is eligible to resume only after
  a complete fold, and its lot timestamps come from the same events as its cash.
- **Drop** the WIP's standalone shorter-prefix test and three-way physical permutation
  report. Both examples already passed without the patch. Existing replay tests
  still exercise overlapping close requests and count how many events are reapplied.
  Reading the events on each request costs more than trusting counts; production
  replay duration was not measured.

## Other WIP Edits

- **Drop** `tests/book_conservation_test_helpers.py`. In a synthetic history the June 10
  dividend was already present on June 10. Adding a missing June 4 dividend on June 11
  raised the count from one to two. The helper assigned June 11 to the June 10 receipt.
  Snapshot counts cannot identify the added distribution, and present-day marks need
  not be the historical marks. No published-book conservation claim follows.
- **Drop** the fixed `tests/test_money_event_conservation.py` example as a defect
  regression: both physical insertion orders already passed at the base. The signed
  event-by-event example informed the separate generated histories below.
- **Keep** the `record_checkpoint` hunk and the settlement retry test. Before the
  fix an unchanged nightly settlement appended two duplicate close-mark receipts.
  Afterward the original receipts remain unchanged; two dated corrections from
  100 to 99 and back to 100 append exactly two new rows. A later retry leaves
  orders, fills, fees, lots, economic balances and mark receipts alone. This is
  not byte identity for the whole database: an operational update time can change.
  Reproduction: `python -m pytest -q tests/test_accounts_settle.py::test_unchanged_retry_preserves_receipts_but_records_reverted_marks`.
- **Keep** the provisional-open test and add its settled-bar negative control. A same-day
  bar with only an out-of-range open supplied a markable 103 close; the ordinary order
  stayed pending. The replay cache instead carried 100 and rejected the order. It now
  uses the same bar predicates as the ordinary batch mark and order readers. Neither
  path executes the untrusted open; both reject on the next missing session. A bar
  received the next day with the same defect cannot supply the close or defer rejection.
  Reproduction: `python -m pytest -q tests/test_replay_speed.py -k open_fault`.

## Generated Histories

`tests/test_account_history_properties.py` runs four seeds, two independently funded
accounts per seed and both account processing orders. The number, sides, prices and
sizes of the Friday trades vary. Each weekend includes a split, an already-paid short
dividend corrected by a late fill, debit interest and borrow, a next-open cover larger
than the remaining short, and a cash or worthless delisting. The test checks signed
cash and lot units against the decimal journal after historical fills, compares each
financing category separately, and compares marked equity before and after delisting.

A fresh projection and an explicit event rebuild reproduce the incremental balances.
Retrying the settled night adds no economic receipts. Reversing the receipt priority of
the two independent accounts reverses their observed processing order without changing
their balances, lots or equity curves. The seed-13 retry failed on the original ledger;
an independently planted one-cent borrow overcharge also failed the financing check.
These are eight generated histories in a bounded scenario, not an exhaustive search.
The order's actual price and fee are receipt inputs, not an independent pricing test.

## Verification

Initial checkout: `GET /meta` returned HTTP 200. The unmodified WIP tests on the base
had six failures and four passes. The replacement append-only FIFO case also failed.
The four projection regressions pass in UTC and Asia/Singapore; the existing UTC
event-count speed check also passes. The settlement regression failed on the
previous ledger and passes after the receipt fix. The bar-cache cases passed in both
zones, with 191 focused UTC passes including trusted-bar, money-path and fill cases.
At code head `cab43192`, all 11 new regression and property cases passed in each
timezone. No published replay or performance benchmark was run. Source pins touched:
P15 `sim/ledger.py`, `sim/calendar.py`, `sim/fills.py`, `sim/portfolio.py`. No re-pin.

The UTC affected tier (`python -m tools.affected_tests --run --workers 3 --base
origin/lane/integration-2`) selected 6,286 unique cases in 315 files. Final result:
**6,172 passed, 114 failed**. The failed IDs exactly match the `unrepinned=fail`
rows in the [integration baseline](integration-test-outcomes-2026-12-30.csv).
An initial nested pytest inherited the parent's temporary directory and removed
it. The final count includes 1,284 individually identified retries or reassigned
cases and two isolated historical registration tests, both passing. Each selected
ID is counted once. Shard scratch briefly exceeded the disk budget and was cleaned up.

**Still required:** full suites in UTC and Asia/Singapore. Both launches refused
all three shared limiter lock files as read-only; neither started pytest. On a
runner with writable shared locks, use the limiter for each timezone and each of
the eight file shards: `python -m pytest -q -W error -n 6 --test-shards=8
--test-shard=N`, for N from 0 through 7. Pass shard and temporary-directory flags
on the pytest command line, not through the environment inherited by nested tests.
Keep the temporary databases for just one shard at a time. This branch is not
release or deployment evidence.

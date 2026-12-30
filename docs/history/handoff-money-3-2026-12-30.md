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

- **Drop** `tests/book_conservation_test_helpers.py`. It has no test caller. Its inferred
  booking dates and present-day marks do not establish historical prices or independently
  prove a cash error. No claim about published-book conservation follows from this review.
- **Drop** the fixed `tests/test_money_event_conservation.py` example as a defect
  regression: both physical insertion orders already passed at the base. The signed
  event-by-event example is useful input to a separate randomized account test.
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

## Verification

Initial checkout: `GET /meta` returned HTTP 200. The unmodified WIP tests on the base
had six failures and four passes. The replacement append-only FIFO case also failed.
The four projection regressions pass in UTC and Asia/Singapore; the existing UTC
event-count speed check also passes. The settlement regression failed on the
previous ledger and passes after the receipt fix. The bar-cache cases passed in both
zones, with 191 focused UTC passes including trusted-bar, money-path and fill cases.
No published replay or performance benchmark was run. Source pins touched: P15
`sim/ledger.py`, `sim/calendar.py`, `sim/fills.py`, `sim/portfolio.py`. No re-pin.
The shared full-suite limiter cannot acquire any of its three locks from this
checkout's read-only mount.

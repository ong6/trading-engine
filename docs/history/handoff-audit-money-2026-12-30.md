# Money-path audit, 2026-12-30

Branch `lane/audit-money`, integration base `3496a294`. This is an audit of paper
accounting, not strategy performance. It neither authorizes deployment nor changes
any registration, trial count, stored book or published verdict.

## Independent simulator and settlement time

Admission: the [active account plan](../plans/p22-engine-v2-accounts.md) and the
reproductions below. The expected-state simulator is written against the
[account contract](../architecture/paper-account-contract.md),
[fill documentation](../site/paper-books.md), public fee schedules and the
[settlement rules](../settlement-runbook.md), not imported production formulas.
`python -m pytest -q -W error -n 0 tests/test_money_oracle.py --durations=3`
compares 3,072 seeded orders, 2,048 delisting histories and 24 multi-event
posting sequences. The last group compares signed inventory, cash and marked
equity after opens, dividend entitlement, partial closes, splits and settlements.
These are real in-memory engine operations, not thousands of full nightly folds.
Auction reference selection is isolated with zero spread; the documented
most-liquid tier is tested on next-open orders. Separate directed cases keep
known fee differences visible. A one-cent fee change, wrong closing reference,
inverted split, omitted delisting and one-cent settlement overcredit were each
detected independently.

The original nightly fold booked a closing-auction order one second before the
close. A daytime late run requested for the preceding Friday also filled Monday's
MOC and marked Monday because a running daily candle already existed. The nightly
request now refuses before a write; a late request still recovers prior completed
sessions. A sourced settlement shared by league and account books cannot
partially apply or misreport an early request as a reconciliation failure. A
legacy-only cash deal also paid out before the effective New York date, even
with a correctly dated ledger row. Applying future terms now refuses before
writing; a same-date legacy settlement does not require an account fold.
These timing checks do not establish whether a provider has supplied a final
rather than a preliminary candle after the close.

The [broker's US tiered table and fractional disclosure](https://portal.interactivebrokers.com/en/pricing/commissions-stocks.php)
as retrieved on December 30 differ from the frozen model. A half-share buy at
$200 has a disclosed commission of $1.00, versus $0.35 in the model. On a
681-share opening buy at $100 the different FINRA pass-through gives total fees
of $3.54 versus $3.55. Neither observation dates the change in the web page or
justifies restating a historical receipt.

Source pins touched: `engine/accounts/settle.py`, `sim/settle.py` (P15).
No re-pin. Corporate actions, sizing, published-book conservation and calendar
checks follow independently.

## Corporate actions

The read-only December 29 generation reproduces two distinct failures in the
[scope ledger](../scope.md). The old CTVA tape returned
`skipped_already_adjusted` on the October 1 break. Its 1,848 retained original
closes differ from current history by 6.665; today's watermark is `applied`
after a separate repair. A separate post-event source capture was not recovered
to re-prove that whole repair. For GRML the December 11 captured response
overlaps 166 stored closes: 40 before June 15 differ by the reverse-split
factor, and 126, including the August 26 offering day, already align.

`engine.actions.classify_action_v2` is an **inactive diagnostic**. It compares
same-date observations over the supplied interval and reports differing dates,
not an instruction to rewrite OHLCV or positions. Parent and child share terms
need separate cited evidence. A history factor does not create child shares or
a child valuation. Missing or conflicting prices produce no partial repair list.
The current classifier is still the producer; no active spin-off posting was added.

The cash checks found three independent classes of error:

- A 12.5-share old-scale purchase and a separate book's 25 new-scale shares
  represent the same exposure after a 2:1 split. One book's open formerly
  rescaled the other to 50; cached replay could instead miss the old lot's
  conversion. Evidence and the first new-scale fill now belong to each book.
  Old- and new-scale fills in the same book are included. Recorded fills are
  not edited. The historic price-ratio proof is not an instrument identity.
- Cached replay paid $63 instead of $15.75 on a reverse-split-adjusted quote
  for an **earlier** dividend. Both readers now check the captured quote basis.
  For a dividend and split **on the same ex-date** the stored dollars per share
  have no old/new unit tag; multiplication is not justified. A held entitlement
  refuses before a payment, rather than guessing for a special or late dividend.
  The account failure rolls back without undoing a previously committed exit.
  There are 347 such source pairs and no matching booked dividend rows in the
  snapshot. This is not a claim of 347 wrong payments.
- Automatic delisting previously used later deal receipts, successor prints
  and subsequent relistings. It now requires evidence observable by its
  processing time and effective by its detection date. Conflicting contemporaneous
  terms leave the holding for review. Sourced 1:1 conversions can represent a
  rename; an unsupported delivery into an opposite-side holding refuses before
  creating offsetting FIFO lots. The code does not price stock-loan netting or
  liquidate a continuing parent to represent a spin-off. First receipt proves
  a bar existed, not that a later revision was its original price.

Evidence: 179 tests passed across `test_split_night_books`, `test_accounts_settle`,
`test_replay_integration`, `test_settle`, `test_action_classifier_v2` and
`test_ledger`. The 23 classifier cases also passed under Asia/Singapore.
Item pins (P15): `engine/actions.py`, `engine/accounts/actions.py`,
`sim/ledger.py`, `sim/portfolio.py`, `sim/settle.py`. None re-pinned.

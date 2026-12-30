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

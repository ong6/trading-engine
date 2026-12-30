# Dividend unit hold, 2026-12-30

Branch `lane/hold-4`, based on `b1f83cd0`. Synthetic accounting tests only.

- Reproduced the manual two-account case on the base: the other book settled;
  the next market-date check refused `2026-10-09, 2026-10-12`.
- Account settlement now records the specific refusal and freezes that book at
  its last checkpoint. The normal suite exercises two later nights, both payout
  bases, missing/repeated/conflicting sources and an unrelated divergent book.
  The CLI records the denominator once per action in the audit log. A release
  and the verified inception fold commit together; risk anchors do not reset.
- The account status and nightly log show the reason, ticker and date. The ops
  digest also reads ongoing holds from its immutable snapshot.
- Legacy books share dividend credit, fills, marks and order generation in one
  transaction. A per-book skip at credit would let those later phases trade on
  unresolved cash. Keep the rollback; no change to the four-column contract.
- The [recovery command](../operate/how-it-works.md#nightly-and-queue-checks)
  rejects blank sources, duplicate answers and changed captures. A persistent
  fixture interrupted after source commit paid the long and debited the short
  once on restart. Synthetic regressions also cover a second action encountered
  during catch-up, intake for a healthy book and a separate reconciliation halt
  before or after source admission. A conflicting recorded split or a changed
  sourced action fails; it never authorizes a dividend correction.
- Recovery requires an agreeing, non-parked peer frontier. It releases only
  the data hold. A pre-existing untyped reconciliation halt still needs its own
  review. The invariant and backup evidence checks on missing equity were not
  relaxed; an incomplete snapshot is not evidence of a fully marked night.
- P15-pinned files touched: `engine/accounts/actions.py`, `engine/accounts/service.py`,
  `engine/accounts/settle.py`, `engine/market_date.py`, `engine/money/halts.py`,
  `engine/paper_accounts.py`, `sim/league.py`. The new dependency is
  `engine/accounts/dividend_units.py`. No schema, registration or threshold changed.
- The same 18 focused checks passed in UTC and Asia/Singapore, including the
  normal regression module and the snapshot digest check. Singapore also passed
  the documentation and operating-contract tests (35 total). Metrics budget
  passed. The scoped affected selector (the two new/expanded
  regression and digest test paths) had 113 failure IDs from the integration
  baseline and one missing archive-index link, fixed and retested. The default selector
  requests a full suite because the old manual file was removed.
- No live-store write, production replay, snapshot restore, deploy or re-pin.
  Full UTC and Singapore suites remain for the integration runner.

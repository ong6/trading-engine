# Paper engine correctness audit, 2026-12-30

Base `e199e86b`, branch `lane/audit-fixes`. Nine producer, accounting or reporting
fixes; two forward-clock counterexamples deliberately stop at failing tests. No
registration, producer schedule, stored row or published verdict was changed. This
is an audit of evidence mechanics, not an assessment of strategy performance.

## Bytes to verdict

| Stage | Where the number or decision is made | What was checked |
|---|---|---|
| Provider to store | `engine/universe.py` reconciles directory membership and dated snapshots. `engine/collect.py` normalizes daily frames, probes missing names and distinguishes a partial response from confirmed no-data. `engine/intraday.py` handles minute gaps. `engine/lib/db.py` admits bars, retains rejects/predecessors and controls the writer. | Partial frames, alignment NaNs, duplicate keys, zero volume, admission geometry and transaction rollback. Independent prices in `engine/verify_prices.py` corroborate a price; they are not a fallback fill. |
| Actions and basis | `engine/actions.py` commits actions and fetch outcomes together, reconciles scale breaks in `prices`, records `split_adjustments` or quarantines unresolved bases. `engine/free_sources.py` reconciles the separate reference split list. | Infinite distributions, late split-adjusted dividend quotes, repeated and out-of-order split observations. Directory membership alone does not prove a rename. |
| As-of screen and orders | `engine/market_date.py` requires sufficient market breadth and book continuity; `engine/screen.py` decides eligibility, ranks the admissible universe and stores `screen_results` and a dated report. `sim/league.py` generates registered orders; account intent admission uses separate sizing and reservation checks. | No stale `latest.md` on a historical correction; previous decisions survive an insert refusal. Current membership in a historical replay is a separate lane. |
| Fills and fees | `sim/fills.py` takes the eligible next open for league orders, not the signal close. `sim/execution.py` prices execution costs; `sim/costs` calculates dollar fees. `sim/ledger.py` posts the **applied** share quantity, cash, fees and lots. Account auctions and deferred intraday orders have separate windows. | Fractional quantities, cash clamp, positive traded bars, order/fill chronology and no second debit of spread. All 174 fills in the reconstruction below followed their signal date and matched the recorded open plus signed cost in bp. |
| Settlement and marks | Dividends belong to prior-close holders; splits change units without creating cash. `sim/settle.py` applies sourced cash/stock terms or delisting close-outs. `sim/portfolio.py` marks league holdings from real closes and carries missing marks. `engine/accounts/settle.py` folds account events independently. | One completed account cannot stand in for the league. Signed dividends, repeated account folds, a real split and a real cash settlement were exercised. The upstream continuity gate still refuses divergent active checkpoints. |
| Statistics and forward review | `farm/walkforward/monthly.py` pairs book/control returns, with a stationary block bootstrap and Newey-West check; DSR accounts for trials separately. `farm/study/stats.py` computes within-volatility score spreads. `farm/experiment_runner.py` verifies E1 rows and its checkpoint; `engine/{forward_review,xs_forward_review}.py` validate the paired equity and execution records. | Missing month ends, ties, serial dependence, bootstrap indices, trial dispersion, maturity and the last shared mark. `tests/test_stats.py` and `tests/test_p16_statistics.py`: 39 passed. These checks do not establish the power or validity of a private study. |
| Publication and API | `tools/publish_snapshot.py` builds a generation, checks hot/cold consistency, installs its report cohort and swaps the latest pointer. `server/db.py` gives readers a generation; the forward status projections validate reports against that generation before `/meta` exposes them. | Manifest/pointer atomicity and WAL freshness tests passed. `GET /meta` returned HTTP 200. The sector sparse-window test exercised the real producer and API projection together. No live publication was requested. |

Calendar cross-check: for every date in 2020-2031, `sim.nyse.is_session` and
`session_close` agreed with the `pandas_market_calendars` XNYS schedule
(3,014 sessions, zero disagreements including early closes). The next session
after 2025-12-31 is 2026-01-02; after 2026-12-31 it is 2027-01-04.

## Findings

Test names below are selectors for `python -m pytest -q -W error`. “Not established”
means the synthetic error was observed but no dated production error was demonstrated.

| Severity | Finding and reproduction | Effect on past records | Disposition |
|---|---|---|---|
| High | `test_order_after_last_shared_mark_cannot_change_verdict`: an order rejected **after** the last paired mark changed the XS verdict at the *same* as-of date from ACCUMULATING to REVIEW-KILL. | No later order for the monitored pair at the snapshot watermark. Historical publication-time order state was not reconstructed. | **Test only**, `5b735bf4`. Bound execution evidence to the observation cutoff only under a reviewed prospective contract; preserve the existing record. |
| High | `test_independent_account_mark_is_not_a_league_checkpoint`: settling one account first made the direct step report success with the league's order unfilled and its mark absent. | No account-engine portfolios in this generation. | Fixed `3e054d4e`. Repeated direct steps fill once; a later mark still blocks destructive reruns. |
| High | `test_dividend_uses_quote_units_at_capture_across_refolds`: a quote restated per post-split share paid 100 instead of 200 on a synthetic long; a reverse-split short was debited twice its entitlement. | No account-engine portfolios in this generation. The legacy book path already handles share basis. | Fixed `c85343ce`; unchanged earlier quotes and two consecutive folds tested. |
| High | `test_screen_recovery_anchor_and_rows_on_insert_failure`: an injected insert failure deleted the old screen. `test_rerun_refuses_to_replace_a_screen_with_a_later_stored_run`: a successful old-date correction silently rewound the latest report. | No evidence that either manual correction happened on a past paper date. No rows were repaired. | Two independent fixes: atomic row replacement `12506255`; refuse superseded corrections `f5d5a105`. |
| High | `test_constant_scores_have_no_spread_and_undefined_rank_ic`, `test_tail_cutoff_ties_get_equal_weights_and_average_ranks`: row order alone manufactured a positive spread and perfect rank correlation with identical scores. | Research diagnostic only; closed or private studies were not re-judged. | Fixed `b264004d`. Equal score ties share boundary slots; no threshold, volatility bucket rule or family test changed. |
| Medium | `test_holiday_reject_does_not_mature_a_session_horizon`: one SPY `off_calendar` rejection on January 1 matured a session horizon after December 31. | No non-session SPY daily reject in the generation. Existing hard-invalid union is an explicit frozen ruling. | **Test only**, `698bf0d9`. Decide whether to retain that definition or version a session-filtered clock for future evidence. |
| Medium | `test_split_withdrawal_requires_two_safe_complete_absences_and_newer_reactivation` (in `test_free_splits.py`): replaying one omission withdrew a split; an older omission could override a newer positive sighting. | Separate research database outside the authorized snapshot; not established. | Fixed `e6ee06f9`. Two distinct, ordered complete observations are still required; partial/empty-response alarms unchanged. |
| Medium | `test_monthly_report_pairs_only_adjacent_months_on_both_books`: omitting one month on either side manufactured excess by comparing different horizons. | The 190 public fold series inspected had no interior missing month. XS uses separate forward arithmetic. | Fixed `79cbe684`; valid pairs resume across December/January. |
| Medium | `test_sparse_trailing_window_projects_producer_status`: the API rejected an authentic ACCUMULATING report when sufficient lifetime observations had aged out of its evaluation window. | No observed live error; affects the read model, not the forward report. | Fixed `6214e0d9`; unchanged producer rule, with bounds on claimed window coverage. |
| Medium | `test_infinite_action_fails_its_ticker_without_losing_the_batch`: provider-shaped infinite split/dividend values committed with a successful fetch. | No nonfinite value in the snapshot's `corporate_actions`. | Fixed `7eb099e6`: storage refuses the value. Review follow-up: the ticker is logged `failed` and retried, so the rest of its batch and run still commit. |
| High, other lane | Repeated `db.upsert_actions` on one synthetic dividend advanced `fetched_at`: at the original receipt cutoff the row count went from 1 to 0; revising the amount left only the newer quote. | The latest generation cannot establish the overwritten value or what was known at each prior publication. | Referred to `cold-evidence` (versioned receipts) and `replay-asof` (consumption). Ignoring corrections would be wrong for split-restated dividends. |

Receipt reproduction (in memory; outputs `0`, then `[(0.5,)]`):

```python
import duckdb
import pandas as pd
from engine.lib import db

c = duckdb.connect(":memory:")
db.init_actions_schema(c)
f = pd.DataFrame([dict(ticker="TEST", ex_date="2026-01-02", kind="dividend", value=1.0)])
db.upsert_actions(c, f)
cutoff = c.execute("select fetched_at from corporate_actions").fetchone()[0]
db.upsert_actions(c, f)
print(c.execute("select count(*) from corporate_actions where fetched_at<=?", [cutoff]).fetchone()[0])
f.loc[0, "value"] = 0.5
db.upsert_actions(c, f)
print(c.execute("select value from corporate_actions").fetchall())
c.close()
```

## Independent reconciliation

Generation `market-20261229T224849403379Z`, explicitly opened read-only. Two public
books were rebuilt from initial funding at **every stored close** (115 each);
a third at its **latest close** exercised held shares across a split, cash
distributions, dollar commissions and a delisting settlement. The independent
fold read no cached positions, current cash, engine replay functions or stored
equity as calculation inputs. `sim_equity` and `sim_dividends` were comparison
targets. No equity return, holding size or private result is reported here.

| Book | Ex-date | Excess of ex-date reconstruction over published mark | Explanation independently checked |
|---|---|---:|---|
| `spy_benchmark` | 2026-09-18 | 24.73 bp | The difference was exactly the dividend, zero mark difference. The fetch count first increased Sep 21. |
| `spy_benchmark` | 2026-12-18 | 31.95 bp | Same cash-only difference; the fetch count first increased Dec 21. |
| `dual_momentum` | 2026-12-15 | 62.72 bp | Same cash-only difference; the fetch count first increased Dec 16. |

These are **booking-time differences**, not unexplained P&L: entitlement is
stamped with the true ex-date, but cash was unavailable when that day's mark
was written. `actions_fetch_log` had the prior distribution count on all three
ex-dates. In each case the amount agreed with pre-ex-date quantity times the
distribution and the discrepancy disappeared on the next session. All nine
book/dividend entitlements matched. After accounting for those three receipts:
**231 marks checked, zero residuals above 1 bp**, including the final XS mark.
Historical XS marks, all other books, and the provider's own price accuracy
are not covered by that result.

To repeat with a separate implementation, use the named generation, not today's
mutable pointer. This read-only SQL repeats the 231 comparisons. It uses each
ticker's units at the comparison date: normalize fill
quantities and earlier distributions for later splits, deduct signed fill
notional at the executed price, charge the rounded component sum once, credit
eligible dividends, and remove cash-settled shares before valuing the remainder.
For these books there are no other cash events or non-cash settlement terms.
Neither of the two full-history books traded a symbol that split during this
period; the split book is marked on the generation's final session. The three
booking dates below are the first observed fetch-count increases described above.

```sql
WITH receipts(ticker,ex,booked) AS (VALUES
  ('SPY', DATE '2026-09-18', DATE '2026-09-21'),
  ('SPY', DATE '2026-12-18', DATE '2026-12-21'),
  ('EFA', DATE '2026-12-15', DATE '2026-12-16')
), b AS (
  SELECT id, initial_cash, e.date AS d
  FROM portfolios JOIN sim_equity e ON portfolio_id=id
  WHERE id IN ('spy_benchmark','dual_momentum') OR (id='xs_momentum_12_1'
    AND e.date=(SELECT max(date) FROM sim_equity WHERE portfolio_id=id))
), f AS (
  SELECT b.id, b.d, f.ticker, f.fill_date,
         f.qty * CASE f.side WHEN 'buy' THEN 1 WHEN 'sell' THEN -1 END AS q,
         f.fill_px, round(coalesce(ff.commission + ff.exchange_fee + ff.clearing_fee +
           ff.pass_through + ff.cat_fee + ff.sec_fee + ff.finra_taf + ff.occ_fee +
           ff.orf_fee, 0), 2) AS fee
  FROM b JOIN sim_fills f ON f.portfolio_id=b.id AND f.fill_date<=b.d
  LEFT JOIN sim_fill_fees ff USING(order_id)
), lots AS (
  SELECT f.*, q * coalesce((SELECT product(a.value) FROM corporate_actions a
    WHERE a.kind='split' AND a.ticker=f.ticker AND f.fill_date<a.ex_date AND a.ex_date<=f.d),1)
    AS final_q FROM f
), symbols AS (
  SELECT DISTINCT id, ticker, d FROM f
), events AS (
  SELECT s.*, a.ex_date AS day, a.value AS px, 'dividend' AS kind
  FROM symbols s JOIN corporate_actions a ON s.ticker=a.ticker
  WHERE a.kind='dividend' AND a.ex_date<=s.d
  UNION ALL SELECT s.*, t.effective, t.price, t.kind FROM symbols s JOIN sim_settlements t
    ON t.portfolio_id=s.id AND t.ticker=s.ticker AND t.effective<=s.d
), payments AS (
  SELECT e.id,e.d,e.ticker,e.kind,e.day,e.px,sum(l.final_q) AS qty
  FROM events e JOIN lots l ON l.id=e.id AND l.d=e.d AND l.ticker=e.ticker AND l.fill_date<e.day
  WHERE NOT EXISTS (SELECT 1 FROM sim_settlements t WHERE t.portfolio_id=e.id
    AND t.ticker=e.ticker AND l.fill_date<t.effective AND t.effective<e.day)
  GROUP BY ALL
), positions AS (
  SELECT id,ticker,d,sum(final_q) AS qty FROM lots l
  WHERE NOT EXISTS (SELECT 1 FROM sim_settlements t WHERE t.portfolio_id=l.id
    AND t.ticker=l.ticker AND l.fill_date<t.effective AND t.effective<=l.d)
  GROUP BY ALL HAVING abs(sum(final_q))>1e-9
), marks AS (
  SELECT p.id,p.d,p.ticker,p.qty,(SELECT close FROM prices
    WHERE ticker=p.ticker AND date<=p.d AND volume>0 AND low>0 AND low<=close
      AND close<=high AND isfinite(low) AND isfinite(high) AND isfinite(close)
      AND open>0 AND isfinite(open) AND (open BETWEEN low AND high OR
        timezone('America/New_York',timezone('UTC',fetched_at))::date<=date)
    ORDER BY date DESC LIMIT 1) AS close
  FROM positions p
), folded AS (
  SELECT id,d,initial_cash
    - coalesce((SELECT sum(q*fill_px+fee) FROM f WHERE (f.id,f.d)=(b.id,b.d)),0)
    + coalesce((SELECT sum(qty*px) FROM payments p WHERE (p.id,p.d)=(b.id,b.d)),0)
    + (SELECT CASE WHEN count(close)=count(*) THEN coalesce(sum(qty*close),0) END
       FROM marks m WHERE (m.id,m.d)=(b.id,b.d)) AS equity,
    coalesce((SELECT sum(p.qty*p.px) FROM payments p JOIN receipts r
      ON p.ticker=r.ticker AND p.day=r.ex AND p.kind='dividend'
      WHERE (p.id,p.d)=(b.id,b.d) AND b.d<r.booked),0) AS late_cash
  FROM b
)
SELECT count(*) AS marks, count(*) FILTER (WHERE x.equity IS NULL OR
  abs(x.equity-e.equity)>abs(e.equity)/10000) AS raw_outside_1bp,
  count(*) FILTER (WHERE x.equity IS NULL OR
  abs(x.equity-x.late_cash-e.equity)>abs(e.equity)/10000) AS unexplained
FROM folded x JOIN sim_equity e ON e.portfolio_id=x.id AND e.date=x.d;
```

Result on the named generation: `(marks, raw_outside_1bp, unexplained) = (231, 3, 0)`.
To execute the query from the repository root, set `SNAP` to the retained generation file:

```bash
sed -n '/^```sql$/,/^```$/{//!p;}' docs/history/handoff-audit-2026-12-30.md |
  nice -n 10 python -c 'import os,sys; from engine.lib import db; c=db.connect(os.environ["SNAP"],read_only=True); print(c.execute(sys.stdin.read()).fetchall()); c.close()'
```

Six existing invariant checks also ran against the read-only generation, using
`tools.invariants.registry.evaluate` and the checked-in baseline. Bar geometry,
fee rows, active marks, close-outs, publication order and pre-open state all
reported zero new regressions. Accepted baseline exceptions remained; this was
not a claim that every observation was pristine.

## Unproven and excluded

- A directory removal and addition with the same issuer name do not prove
  economic continuity. No missed rename entitlement was established. Do not
  transfer positions by name alone.
- Daily account MOO/MOC/next-open orders remained pending after four later sessions
  without the target bar. No binding version-2 **daily** expiry was found;
  late recovery is intentional and the intraday expiry is a different contract.
- Tied **volatility** values straddling the diagnostic's risk buckets lack a
  specified tie rule. No new rule was selected. The fix concerns score ranks
  and score tails *within* a bucket.
- A dated report rename and DuckDB commit are not one crash-atomic operation.
  The insert-failure rollback was reproduced; a crash in the remaining
  filesystem/database interval and any historical consequences were not.
- No live feeds were fetched, no live database or separate research store was
  opened, and no strategy was rerun against a private history. Replay membership,
  historical price floors, versioned response receipts, the model gateway and
  filing text remain with their owning lanes. E1 was not replayed live.

## Verification and landing

The six changed files in `server/p15-registration.json`'s `code_identity.files` are
`engine/accounts/actions.py`, `engine/free_sources.py`, `engine/lib/db.py`,
`engine/screen.py`, `farm/walkforward/monthly.py`, and `sim/league.py`. Several
also participate in the forward monitors' aggregate runtime identities:
E1 includes `engine/lib/db.py`; sector includes it, `engine/accounts/actions.py`
and `sim/league.py`; XS includes those three plus `engine/screen.py` and
`farm/walkforward/monthly.py`. `python -m tools.registration_identity --base origin/main`
exited 2 with those six P15 file mismatches and an unchanged registration.
No baseline, hash or registered value was changed to obtain a green result.

The targeted proofs above ran before and after each production fix. For the
protected XS case, running the new test with the unmodified base dependencies
reached the verdict assertion; on the combined branch the earlier source pin
can stop evaluation before that assertion. The P15 holiday counterexample is a
direct numerical failure, not a pin failure.

Full-suite commands use the provided environment, `nice -n 10` and four workers:

```bash
TZ=UTC nice -n 10 python -m pytest -q -W error -n 4
TZ=Asia/Singapore nice -n 10 python -m pytest -q -W error -n 4
```

UTC and Asia/Singapore each had **6,933 passed, 114 failed, 0 skipped**.
The JUnit failure node sets were identical. Failure accounting (parameterized
cases counted separately):

| Failed nodes | Number | Evidence about the failure |
|---|---:|---|
| `test_experiment_runner` / `test_e1_forward_status` | 9 / 2 | E1 runtime mismatch, checkpoint mismatch, or the corresponding fail-closed status. |
| `test_forward_review` / `test_sector_forward_status` | 35 / 11 | Sector runtime mismatch or the corresponding fail-closed status. Includes the new sparse-window projection case. |
| `test_xs_forward_review` / `test_xs_forward_status` | 46 / 5 | XS runtime mismatch or the corresponding fail-closed status. Includes the future-order counterexample, which fails for a different reason with original sources. |
| `test_r15_integration` / `test_forward_cost_break_continuity` | 2 / 1 | The embedded sector or XS evaluation refuses the aggregate runtime identity. |
| `test_p15_registered_file_hashes_match_checkout` / `test_registration_identity_holds_in_this_checkout` | 1 / 1 | Direct checks of the registered file bytes and their last changing commit. The independent identity command above names all six files. |
| `test_holiday_reject_does_not_mature_a_session_horizon` | 1 | Ordinary failing assertion, by instruction. Not explained by a source pin. |

**Controlled failure replay:** export `git archive 698bf0d9` into a disposable
directory, overlay **only** the six pinned source files from `git archive e199e86b`,
and leave every test and registration identical. All registered file bytes then
match. Re-run the failed node IDs from the UTC JUnit report on this export,
excluding only the two Git-backed identity tests (an archive has no Git history):
**112 ran, 110 passed, 2 failed**. The failures were exactly
`test_order_after_last_shared_mark_cannot_change_verdict`
(`REVIEW-KILL` rather than `ACCUMULATING`) and
`test_holiday_reject_does_not_mature_a_session_horizon` (`assert not True`).
Thus 113 branch failures reach a pin refusal, one of which masks a genuine
forward defect. No unrelated full-suite failure remains unclassified.
The separate `python -m pytest -q -W error -n 2 farm/research/tests` passed
all 97 cases.

The working tier, `python -m tools.affected_tests --run --workers 4`, passed the
lint stages and reported 119 failing node IDs. Four subprocess tests required
the clone-local `.venv/bin/python` path; an ignored link to the supplied
environment resolved that without installing anything. One projection-code digest
comparison failed while source edits were in progress. None of those five
failed in either full run on stable source.

Do **not** deploy this branch as-is. On the replacement host, retain the original
generation and reports; review the two clock choices independently of outcomes.
Integrate only approved changes on a staging branch, rehearse against disposable
stores and compare retained forward boundaries. Registration or cohort changes
need their own authorization. Require both timezone suites and the deployment
checks to pass before following the [landing procedure](../change/deploy.md).

## Review follow-up

Two defects introduced by the fixes above were found in review and corrected on this branch:

- An infinite corporate action raised out of the fetch loop, so one corrupt answer lost its whole
  batch and every later ticker, every night until the provider corrected it. It is now that
  ticker's recorded failure.
- One period with constant scores made the aggregate rank IC and its t-statistic undefined. Such a
  period is now left out of the rank-IC mean. The pass flag uses the spread and did not change.

`engine/actions.py` is therefore also changed by this branch. In both timezones the full suite has
the same 114 failing tests as before and no others.

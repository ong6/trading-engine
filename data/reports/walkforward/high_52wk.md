# 52-Week-High Momentum — walk-forward re-validation

_`high_52wk` · high_52wk · monthly cadence · verdict **WATCH** · generated 2026-12-06T07:28:33+00:00_

**Protocol.** train 24mo → validate 12mo, step 12mo, 10 fold(s), anchored 2026-12-04. Each fold is an independent replay starting at $39,000. Span 2014-12-04 → 2026-12-04 (3018 sessions); data floor 1994-01-27; screen source `not-used`.

**Provenance.** Source `b4bcd35fec78d67a0b4d3db03fef54ac675b250168851e1b28a9d802a2bdff68`; config `6ebb24fa08f9b55336dc09c420472115e02f35f86e15d1fed1c19e957f073410`.

**Evidence and execution.** Data quality `current_universe_survivor_biased`; execution profile `baseline_v1`; data snapshot `38e25434983eed07055518f91b6600632a75014e4655de5e6313bc03bcedcd78`; comparison protocol `wf-controls-2026-09-07-v1`.

**Pre-registered expectation.** Momentum-like returns without the long-run reversal that dogs raw RS ranking, and lower churn than the RS books.

**Pre-registered kill criterion.** Trails ew_benchmark by >15% over any rolling 6 months, or max drawdown exceeds 35%.

**Measured against `ew_benchmark` on the same folds:** beats it in 30% of 10 window(s), mean excess −11.01%, latest +19.01% → **WATCH**.

**90% CI on mean excess vs `ew_benchmark`:** [−23.22%, −0.17%] → **distinguishable −**. The verdict above is unchanged by this interval — see the note below the fold table.

## Disclosures — read before any number below

1. **Survivor universe, and it is NOT a constant.** `prices` holds only tickers
   listed TODAY, so every name delisted, acquired or bankrupted inside a fold is
   absent entirely. The house lesson has priced this at roughly **+7pp/yr of fake
   return** for a screen-driven book — but that flat figure is wrong in SHAPE, and
   the `Universe` column on every fold table below exists to show it. Measured
   2026-08-20 against World Bank listed-company counts, the store covers
   **~11% of the companies that existed in 1996, ~24% in 2003 and ~42% in 2014**
   (ex-ETF). The bias therefore grows monotonically as a window moves back, and an
   early fold rests on a thinner, more winner-selected cross-section than a late
   one. Not one 2008 casualty is present: LEH, BSC, ENE, WCOM, CFC, MER, SIVB and
   FRC are all absent, so **a fold spanning 2008 is one in which those names cannot
   lose money.** That is WHY the headline comparison for single-name books is
   **vs EW (same universe, same screen), fold by fold** — the bias is largely
   common to both sides of that difference. Newly generated ETF/asset-allocation
   artifacts declare SPY as their comparison. Absolute return is context, not evidence, and a fold
   with a small `Universe` count deserves proportionally less weight.
2. **Out-of-sample in the DATA, not in the RULE.** Each validate window is data
   the preceding train window never saw, and nothing is fitted anywhere in this
   workload (see D-WF5). But these books were written by a human who has lived
   through this market, so a validate window from 2021 is not evidence the rule
   would have been *chosen* in 2020. **The league's live forward record remains
   the only true out-of-sample evidence.** This report answers a narrower and
   still useful question: *is the rule behaving now the way it behaved on the
   sessions immediately before, and against the same benchmark?*
3. **`low_vol` uses TODAY's fundamentals snapshot.** No historical market caps
   exist (first snapshot 2026-07-18), so its "$5B+" filter is the current cap
   list restamped to the window start — a static-cap look-ahead, disclosed.
4. **The newest validate window overlaps the live league.** The anchor is the
   latest session in the store (D-WF3), and the league went live
   2026-07-17. Sessions after that date are a *shadow* of the
   live book — the same rule re-run on the same bars — not independent evidence.
   The overlap is a few weeks against a 12-month window today, and it is
   labelled per fold below.
5. **Every fold restarts at the reference notional** (D-WF2), so folds are
   comparable to each other and a book cannot be flattered or crippled by what
   an account did years earlier. Fold returns therefore do NOT compound into
   the multi-year number a single continuous replay would give — that number is
   the historical-backtest farm's job (`data/reports/backtests/`).
6. **Books that cannot be replayed are absent, not zero.** See the exclusions
   list at the bottom. Nothing is faked to fill a row.
7. **An undefined statistic is `null` in the result file and `·` here.** A
   window with fewer than two returns or zero return volatility (a book that sat
   in cash) has no Sharpe, and one with fewer than two month-ends has no worst
   month. Result files are strict JSON: never NaN, infinity or a stand-in zero.


## Folds

| Fold | Train window | Train ret | Train CAGR | Validate window | Validate ret | CAGR | Vol | Sharpe | Max DD | vs EW | vs SPY | Fills | Universe |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 2014-12-04→2016-12-02 | −14.23% | −7.40% | 2016-12-02→2017-12-04 | **+15.74%** | +15.66% | +8.06% | +1.85 | −2.72% | −1.50% | · | 486 | 2,867 |
| 2 | 2015-12-04→2017-12-04 | +8.82% | +4.32% | 2017-12-04→2018-12-04 | **−7.51%** | −7.51% | +13.23% | −0.52 | −13.14% | −20.15% | · | 497 | 3,015 |
| 3 | 2016-12-05→2018-12-04 | +4.08% | +2.02% | 2018-12-04→2019-12-04 | **+5.02%** | +5.03% | +9.98% | +0.54 | −10.68% | −4.95% | · | 456 | 3,138 |
| 4 | 2017-12-04→2019-12-04 | −3.55% | −1.79% | 2019-12-04→2020-12-04 | **+30.21%** | +30.14% | +26.89% | +1.11 | −29.80% | −30.96% | · | 477 | 3,304 |
| 5 | 2018-12-04→2020-12-04 | +44.98% | +20.39% | 2020-12-04→2021-12-03 | **+13.79%** | +13.84% | +17.01% | +0.85 | −10.45% | −63.98% | · | 539 | 3,562 |
| 6 | 2019-12-04→2021-12-03 | +42.81% | +19.52% | 2021-12-03→2022-12-02 | **−3.18%** | −3.19% | +20.99% | −0.05 | −20.60% | +2.59% | · | 493 | 3,697 |
| 7 | 2020-12-04→2022-12-02 | −4.83% | −2.45% | 2022-12-02→2023-12-04 | **−13.25%** | −13.19% | +14.39% | −0.92 | −18.69% | −4.69% | · | 519 | 3,839 |
| 8 | 2021-12-06→2023-12-04 | −20.70% | −10.99% | 2023-12-04→2024-12-04 | **+27.76%** | +27.69% | +12.24% | +2.06 | −7.27% | −16.65% | · | 535 | 4,020 |
| 9 | 2022-12-05→2024-12-04 | +14.42% | +6.97% | 2024-12-04→2025-12-04 | **+16.21%** | +16.22% | +14.31% | +1.13 | −8.73% | +11.21% | · | 539 | 4,253 |
| 10 ◈ | 2023-12-04→2025-12-04 | +47.15% | +21.29% | 2025-12-04→2026-12-04 | **+14.24%** | +14.25% | +15.44% | +0.94 | −11.77% | +19.01% | · | 541 | 12,888 |

## Summary

* validate windows: **10**, win rate **70%**
* mean validate return **+9.90%** (median +14.01%, worst −13.25%, best +30.21%)
* mean validate CAGR **+9.89%** vs mean train CAGR +5.19% → decay **+4.71%**
* mean validate Sharpe +0.70, worst validate max drawdown −29.80%
* 5082 fill(s) inside validate windows
* runtime 5285.2s (scratch 6.7s, screen 0.0s)

**Verdict rule (mechanical exploratory triage, NOT an automatic kill).** For
each book, against the versioned comparison declared in its result artifact:

* **PASS** — beats its control in ≥ 50% of validate windows AND mean validate excess ≥ 0.
* **WATCH** — exactly one of those two fails.
* **REVIEW** — both fail *and* the latest validate window also trails its control.

REVIEW means the book goes on the Sunday review agenda against its own frozen
kill criterion (printed on its page). The prose criterion decides; this flag
only decides what gets read. Historical comparator choices are exploratory,
not proof of pre-registration or positive edge. Benchmarks are not judged.


**The interval is new information, not a new rule (added 2026-08-20).** The
PASS / WATCH / REVIEW rule reads the beat rate and the *mean* excess; the
interval does not soften or override that triage label. It is the **90%
bootstrap CI on mean excess vs the declared control** in the column beside it, and a
mechanical `INDISTINGUISHABLE` label for any book whose interval contains 0.

Read the two together: a **PASS whose interval straddles zero is a PASS on a
number this evidence cannot separate from the control**, and a REVIEW whose
interval straddles zero is not proof the book is broken either. The verdict says
what gets read on Sunday. The interval says how much the number underneath it
is worth.

**Method.** Percentile bootstrap over FOLDS, 10,000 resamples, fixed seed
`20260820` so the report re-renders identically from unchanged inputs. Folds are
the resampling unit because each is an independent replay from the reference
notional (D-WF2) over a validate window no other fold's validate window touches
(D-WF1). Folds with status other than `ok` — including `inert`, a book that
placed zero fills — are excluded before resampling; an inert fold is not
evidence. Fewer than 3 comparable folds gets **no interval**, printed as
`·`, never a zero.

**Caveat that cuts against us.** Adjacent folds share twelve months of TRAIN
window (train 24mo, step 12mo) and all folds come from one market history, so an
i.i.d. bootstrap UNDERSTATES the true uncertainty. These intervals are a floor
on the error bar. At 10 folds the bootstrap can reject a large effect and cannot
confirm a small one; methods that could (block or stationary bootstrap) need a
fold count in the high tens and are deliberately not used here.


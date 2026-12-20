# 52-Week-High Momentum — walk-forward re-validation

_`high_52wk` · high_52wk · monthly cadence · verdict **WATCH** · generated 2026-12-20T06:03:42+00:00_

**Protocol.** train 24mo → validate 12mo, step 12mo, 10 fold(s), anchored 2026-12-18. Each fold is an independent replay starting at $39,000. Span 2014-12-18 → 2026-12-18 (3018 sessions); data floor 1994-01-27; screen source `not-used`.

**Provenance.** Source `46c6d019bfdec8a08bf938671f7d826a9d0223543405ae09231a687cdc271f4d`; config `6ebb24fa08f9b55336dc09c420472115e02f35f86e15d1fed1c19e957f073410`.

**Evidence and execution.** Data quality `current_universe_survivor_biased`; execution profile `baseline_v1`; data snapshot `d4b4f56b0e60ec1dacfbf3cee6c2255bfb5b4d28e6ad124230d348d9323ff6a5`; comparison protocol `wf-controls-2026-09-07-v1`.

**Pre-registered expectation.** Momentum-like returns without the long-run reversal that dogs raw RS ranking, and lower churn than the RS books.

**Pre-registered kill criterion.** Trails ew_benchmark by >15% over any rolling 6 months, or max drawdown exceeds 35%.

**Measured against `ew_benchmark` on the same folds:** beats it in 30% of 10 window(s), mean excess −11.21%, latest +10.93% → **WATCH**.

**90% CI on mean excess vs `ew_benchmark`:** [−20.44%, −2.87%] → **distinguishable −**. The verdict above is unchanged by this interval — see the note below the fold table.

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
| 1 | 2014-12-18→2016-12-16 | −13.36% | −6.93% | 2016-12-16→2017-12-18 | **+14.01%** | +13.94% | +7.87% | +1.70 | −2.66% | −15.45% | · | 486 | 2,875 |
| 2 | 2015-12-18→2017-12-18 | +9.19% | +4.49% | 2017-12-18→2018-12-18 | **−9.90%** | −9.91% | +13.42% | −0.71 | −12.53% | −6.43% | · | 496 | 3,022 |
| 3 | 2016-12-19→2018-12-18 | +1.73% | +0.87% | 2018-12-18→2019-12-18 | **+9.99%** | +10.00% | +9.53% | +1.05 | −6.72% | −16.38% | · | 458 | 3,147 |
| 4 | 2017-12-18→2019-12-18 | −0.98% | −0.49% | 2019-12-18→2020-12-18 | **+35.96%** | +35.87% | +27.42% | +1.26 | −29.80% | −33.39% | · | 477 | 3,319 |
| 5 | 2018-12-18→2020-12-18 | +53.40% | +23.84% | 2020-12-18→2021-12-17 | **+7.16%** | +7.19% | +16.43% | +0.50 | −10.45% | −47.35% | · | 539 | 3,573 |
| 6 | 2019-12-18→2021-12-17 | +43.22% | +19.69% | 2021-12-17→2022-12-16 | **−6.33%** | −6.35% | +20.56% | −0.22 | −20.02% | +0.56% | · | 478 | 3,708 |
| 7 | 2020-12-18→2022-12-16 | −7.55% | −3.86% | 2022-12-16→2023-12-18 | **−10.02%** | −9.98% | +14.11% | −0.68 | −18.66% | −10.65% | · | 520 | 3,847 |
| 8 | 2021-12-20→2023-12-18 | −19.64% | −10.39% | 2023-12-18→2024-12-18 | **+23.61%** | +23.56% | +12.37% | +1.78 | −7.27% | −0.96% | · | 537 | 4,038 |
| 9 | 2022-12-19→2024-12-18 | +14.19% | +6.87% | 2024-12-18→2025-12-18 | **+19.88%** | +19.89% | +14.33% | +1.35 | −8.73% | +6.99% | · | 539 | 4,272 |
| 10 ◈ | 2023-12-18→2025-12-18 | +48.72% | +21.94% | 2025-12-18→2026-12-18 | **+12.43%** | +12.44% | +15.34% | +0.84 | −11.81% | +10.93% | · | 545 | 12,935 |

## Summary

* validate windows: **10**, win rate **70%**
* mean validate return **+9.68%** (median +11.21%, worst −10.02%, best +35.96%)
* mean validate CAGR **+9.67%** vs mean train CAGR +5.60% → decay **+4.06%**
* mean validate Sharpe +0.69, worst validate max drawdown −29.80%
* 5075 fill(s) inside validate windows
* runtime 204.0s (scratch 3.1s, screen 0.0s)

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


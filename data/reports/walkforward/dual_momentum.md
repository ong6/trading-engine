# Dual Momentum (GEM) — walk-forward re-validation

_`dual_momentum` · dual_momentum · monthly cadence · verdict **REVIEW** · generated 2026-12-06T06:09:13+00:00_

**Protocol.** train 24mo → validate 12mo, step 12mo, 10 fold(s), anchored 2026-12-04. Each fold is an independent replay starting at $39,000. Span 2014-12-04 → 2026-12-04 (3018 sessions); data floor 2008-05-29; screen source `not-used`.

**Provenance.** Source `b4bcd35fec78d67a0b4d3db03fef54ac675b250168851e1b28a9d802a2bdff68`; config `c551f29438f5906f477ac4be3ddd62050817c34446c224a9a25b865628638e35`.

**Evidence and execution.** Data quality `fixed_etf_history`; execution profile `baseline_v1`; data snapshot `38e25434983eed07055518f91b6600632a75014e4655de5e6313bc03bcedcd78`; comparison protocol `wf-controls-2026-09-07-v1`.

**Pre-registered expectation.** Lower drawdown than buy-and-hold via the cash switch; lags in strong bull runs.

**Pre-registered kill criterion.** Underperforms spy_benchmark by >20% over 2 years while not delivering a lower max drawdown.

**Measured against `spy_benchmark` on the same folds:** beats it in 30% of 10 window(s), mean excess −5.97%, latest −0.47% → **REVIEW**.

**90% CI on mean excess vs `spy_benchmark`:** [−10.17%, −2.05%] → **distinguishable −**. The verdict above is unchanged by this interval — see the note below the fold table.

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
| 1 | 2014-12-04→2016-12-02 | −5.10% | −2.59% | 2016-12-02→2017-12-04 | **+19.68%** | +19.57% | +7.00% | +2.60 | −2.61% | · | −1.90% | 5 | 2,867 |
| 2 | 2015-12-04→2017-12-04 | +24.51% | +11.57% | 2017-12-04→2018-12-04 | **+1.46%** | +1.46% | +13.90% | +0.17 | −9.93% | · | −2.61% | 5 | 3,015 |
| 3 | 2016-12-05→2018-12-04 | +17.72% | +8.52% | 2018-12-04→2019-12-04 | **+2.88%** | +2.88% | +13.43% | +0.28 | −12.76% | · | −13.79% | 5 | 3,138 |
| 4 | 2017-12-04→2019-12-04 | +1.80% | +0.90% | 2019-12-04→2020-12-04 | **−1.37%** | −1.37% | +30.86% | +0.11 | −33.69% | · | −21.23% | 5 | 3,304 |
| 5 | 2018-12-04→2020-12-04 | +10.95% | +5.33% | 2020-12-04→2021-12-03 | **+24.31%** | +24.40% | +12.41% | +1.82 | −5.10% | · | +1.14% | 4 | 3,562 |
| 6 | 2019-12-04→2021-12-03 | +17.35% | +8.33% | 2021-12-03→2022-12-02 | **−7.94%** | −7.96% | +16.23% | −0.43 | −18.23% | · | +0.74% | 3 | 3,697 |
| 7 | 2020-12-04→2022-12-02 | +12.19% | +5.94% | 2022-12-02→2023-12-04 | **−2.97%** | −2.96% | +8.89% | −0.30 | −11.90% | · | −16.40% | 8 | 3,839 |
| 8 | 2021-12-06→2023-12-04 | −15.34% | −8.01% | 2023-12-04→2024-12-04 | **+34.84%** | +34.76% | +12.14% | +2.52 | −8.41% | · | +1.18% | 4 | 4,020 |
| 9 | 2022-12-05→2024-12-04 | +30.84% | +14.39% | 2024-12-04→2025-12-04 | **+7.15%** | +7.15% | +19.74% | +0.45 | −18.75% | · | −6.37% | 13 | 4,253 |
| 10 ◈ | 2023-12-04→2025-12-04 | +39.03% | +17.90% | 2025-12-04→2026-12-04 | **+6.86%** | +6.86% | +16.14% | +0.49 | −12.83% | · | −0.47% | 10 | 12,888 |

## Summary

* validate windows: **10**, win rate **70%**
* mean validate return **+8.49%** (median +4.87%, worst −7.94%, best +34.84%)
* mean validate CAGR **+8.48%** vs mean train CAGR +6.23% → decay **+2.25%**
* mean validate Sharpe +0.77, worst validate max drawdown −33.69%
* 62 fill(s) inside validate windows
* runtime 536.2s (scratch 17.9s, screen 0.0s)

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


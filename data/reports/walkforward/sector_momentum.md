# Sector ETF Rotation — walk-forward re-validation

_`sector_momentum` · sector_momentum · monthly cadence · verdict **WATCH** · generated 2026-12-06T06:12:23+00:00_

**Protocol.** train 24mo → validate 12mo, step 12mo, 10 fold(s), anchored 2026-12-04. Each fold is an independent replay starting at $39,000. Span 2016-10-07 → 2026-12-04 (2554 sessions); data floor 2016-10-07; screen source `not-used`.

**Provenance.** Source `b4bcd35fec78d67a0b4d3db03fef54ac675b250168851e1b28a9d802a2bdff68`; config `c72300f5e438958572985c2257f7bcdf800dfe2cfe89c73f55c471850cc6e67a`.

**Evidence and execution.** Data quality `fixed_etf_history`; execution profile `baseline_v1`; data snapshot `38e25434983eed07055518f91b6600632a75014e4655de5e6313bc03bcedcd78`; comparison protocol `wf-controls-2026-09-07-v1`.

**Pre-registered expectation.** Market-like return with lower drawdown — it wins by losing less in downturns, not by out-running the index.

**Pre-registered kill criterion.** Trails spy_benchmark by >10% over 12 months without delivering a lower max drawdown.

**Measured against `spy_benchmark` on the same folds:** beats it in 40% of 10 window(s), mean excess −0.61%, latest +20.86% → **WATCH**.

**90% CI on mean excess vs `spy_benchmark`:** [−6.62%, +6.17%] → **INDISTINGUISHABLE**. The verdict above is unchanged by this interval — see the note below the fold table.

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
| 1 ⚑ | 2016-10-07→2016-12-02 | +0.71% | +4.74% | 2016-12-02→2017-12-04 | **+16.50%** | +16.42% | +9.20% | +1.71 | −4.66% | · | −5.07% | 41 | 2,867 |
| 2 ⚑ | 2016-10-07→2017-12-04 | +17.33% | +14.80% | 2017-12-04→2018-12-04 | **+8.41%** | +8.41% | +16.51% | +0.57 | −10.73% | · | +4.34% | 36 | 3,015 |
| 3 | 2016-12-05→2018-12-04 | +23.15% | +11.00% | 2018-12-04→2019-12-04 | **+3.29%** | +3.29% | +12.04% | +0.33 | −10.49% | · | −13.38% | 43 | 3,138 |
| 4 | 2017-12-04→2019-12-04 | +9.56% | +4.67% | 2019-12-04→2020-12-04 | **+20.59%** | +20.54% | +33.24% | +0.73 | −31.86% | · | +0.73% | 41 | 3,304 |
| 5 | 2018-12-04→2020-12-04 | +34.26% | +15.86% | 2020-12-04→2021-12-03 | **+12.97%** | +13.02% | +15.86% | +0.85 | −10.96% | · | −10.20% | 46 | 3,562 |
| 6 | 2019-12-04→2021-12-03 | +29.63% | +13.87% | 2021-12-03→2022-12-02 | **+14.03%** | +14.08% | +19.92% | +0.76 | −15.04% | · | +22.71% | 47 | 3,697 |
| 7 | 2020-12-04→2022-12-02 | +25.06% | +11.87% | 2022-12-02→2023-12-04 | **+1.68%** | +1.67% | +13.39% | +0.19 | −10.63% | · | −11.75% | 34 | 3,839 |
| 8 | 2021-12-06→2023-12-04 | +11.42% | +5.58% | 2023-12-04→2024-12-04 | **+26.40%** | +26.34% | +13.15% | +1.85 | −8.88% | · | −7.26% | 41 | 4,020 |
| 9 | 2022-12-05→2024-12-04 | +32.00% | +14.90% | 2024-12-04→2025-12-04 | **+6.44%** | +6.45% | +17.92% | +0.44 | −17.18% | · | −7.08% | 41 | 4,253 |
| 10 ◈ | 2023-12-04→2025-12-04 | +28.69% | +13.43% | 2025-12-04→2026-12-04 | **+28.19%** | +28.21% | +12.62% | +2.04 | −6.27% | · | +20.86% | 40 | 12,888 |

## Summary

* validate windows: **10**, win rate **100%**
* mean validate return **+13.85%** (median +13.50%, worst +1.68%, best +28.19%)
* mean validate CAGR **+13.84%** vs mean train CAGR +11.07% → decay **+2.77%**
* mean validate Sharpe +0.95, worst validate max drawdown −31.86%
* 410 fill(s) inside validate windows
* runtime 722.7s (scratch 14.5s, screen 0.0s)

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


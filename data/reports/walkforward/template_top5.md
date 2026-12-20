# Template Top 5 — walk-forward re-validation

_`template_top5` · template_top5 · weekly cadence · verdict **PASS** · generated 2026-12-20T06:02:34+00:00_

**Protocol.** train 24mo → validate 12mo, step 12mo, 10 fold(s), anchored 2026-12-18. Each fold is an independent replay starting at $39,000. Span 2014-12-18 → 2026-12-18 (3018 sessions); data floor 1994-01-27; screen source `hist` (1,139,285 passing rows).

**Provenance.** Source `46c6d019bfdec8a08bf938671f7d826a9d0223543405ae09231a687cdc271f4d`; config `98bb6fc4717af8df5153bf49b309de631bb087d5debc3465a0197a4a640b647f`.

**Evidence and execution.** Data quality `current_universe_survivor_biased`; execution profile `baseline_v1`; data snapshot `d4b4f56b0e60ec1dacfbf3cee6c2255bfb5b4d28e6ad124230d348d9323ff6a5`; comparison protocol `wf-controls-2026-09-07-v1`.

**Pre-registered expectation.** Concentrated momentum: higher return and higher drawdown than the broad benchmark in risk-on regimes.

**Pre-registered kill criterion.** Trails ew_benchmark by >15% over any rolling 6 months, or max drawdown exceeds 40%.

**Measured against `ew_benchmark` on the same folds:** beats it in 50% of 10 window(s), mean excess +12.17%, latest +12.97% → **PASS**.

**90% CI on mean excess vs `ew_benchmark`:** [−11.33%, +38.30%] → **INDISTINGUISHABLE**. The verdict above is unchanged by this interval — see the note below the fold table.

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
| 1 | 2014-12-18→2016-12-16 | −32.95% | −18.15% | 2016-12-16→2017-12-18 | **+66.20%** | +65.80% | +36.61% | +1.57 | −21.71% | +36.74% | · | 324 | 2,875 |
| 2 | 2015-12-18→2017-12-18 | +61.37% | +27.01% | 2017-12-18→2018-12-18 | **−28.28%** | −28.29% | +41.27% | −0.60 | −46.83% | −24.81% | · | 334 | 3,022 |
| 3 | 2016-12-19→2018-12-18 | +16.82% | +8.10% | 2018-12-18→2019-12-18 | **+90.86%** | +90.95% | +43.50% | +1.70 | −32.40% | +64.49% | · | 352 | 3,147 |
| 4 | 2017-12-18→2019-12-18 | +50.57% | +22.72% | 2019-12-18→2020-12-18 | **+82.47%** | +82.25% | +64.80% | +1.25 | −44.01% | +13.12% | · | 358 | 3,319 |
| 5 | 2018-12-18→2020-12-18 | +320.79% | +105.03% | 2020-12-18→2021-12-17 | **+177.32%** | +178.30% | +82.20% | +1.63 | −35.75% | +122.82% | · | 288 | 3,573 |
| 6 | 2019-12-18→2021-12-17 | +503.17% | +145.75% | 2021-12-17→2022-12-16 | **−15.09%** | −15.14% | +51.76% | −0.06 | −43.10% | −8.21% | · | 363 | 3,708 |
| 7 | 2020-12-18→2022-12-16 | +197.01% | +72.66% | 2022-12-16→2023-12-18 | **−32.97%** | −32.84% | +43.89% | −0.70 | −49.82% | −33.60% | · | 365 | 3,847 |
| 8 | 2021-12-20→2023-12-18 | −45.54% | −26.28% | 2023-12-18→2024-12-18 | **−9.12%** | −9.10% | +59.05% | +0.13 | −39.21% | −33.69% | · | 323 | 4,038 |
| 9 | 2022-12-19→2024-12-18 | −37.80% | −21.15% | 2024-12-18→2025-12-18 | **−15.24%** | −15.25% | +70.40% | +0.12 | −58.85% | −28.13% | · | 348 | 4,272 |
| 10 ◈ | 2023-12-18→2025-12-18 | −27.56% | −14.88% | 2025-12-18→2026-12-18 | **+14.48%** | +14.49% | +70.42% | +0.55 | −45.89% | +12.97% | · | 347 | 12,935 |

## Summary

* validate windows: **10**, win rate **50%**
* mean validate return **+33.06%** (median +2.68%, worst −32.97%, best +177.32%)
* mean validate CAGR **+33.12%** vs mean train CAGR +30.08% → decay **+3.03%**
* mean validate Sharpe +0.56, worst validate max drawdown −58.85%
* 3402 fill(s) inside validate windows
* runtime 132.0s (scratch 0.1s, screen 24.0s)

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


# Momentum Top 10 (stop-managed) — walk-forward re-validation

_`momo_stopped` · momo_stopped · daily cadence · verdict **PASS** · generated 2026-11-29T08:13:12+00:00_

**Protocol.** train 24mo → validate 12mo, step 12mo, 10 fold(s), anchored 2026-11-27. Each fold is an independent replay starting at $39,000. Span 2014-11-28 → 2026-11-27 (3017 sessions); data floor 1994-01-27; screen source `hist` (1,136,569 passing rows).

**Provenance.** Source `b4bcd35fec78d67a0b4d3db03fef54ac675b250168851e1b28a9d802a2bdff68`; config `25cac3722d4dded026ce3b8501bcdac09a1cbca0069f40f25b16afb5ecb3642e`.

**Evidence and execution.** Data quality `current_universe_survivor_biased`; execution profile `baseline_v1`; data snapshot `b6fe184c667c167a117abf78741e5597f5194c227e0296946246f09c6bbf4341`; comparison protocol `wf-controls-2026-09-07-v1`.

**Pre-registered expectation.** Similar upside to Template Top 10 (banded) with materially lower drawdown, the daily stop cutting losers between weekly rebalances.

**Pre-registered kill criterion.** Fails to reduce max drawdown vs template_top10_banded over 6 months, or trails it by >5% cumulative return with no drawdown benefit.

**Measured against `ew_benchmark` on the same folds:** beats it in 50% of 10 window(s), mean excess +7.53%, latest +10.39% → **PASS**.

**90% CI on mean excess vs `ew_benchmark`:** [−11.17%, +28.49%] → **INDISTINGUISHABLE**. The verdict above is unchanged by this interval — see the note below the fold table.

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
| 1 | 2014-11-28→2016-11-25 | −3.10% | −1.57% | 2016-11-25→2017-11-27 | **+5.20%** | +5.17% | +26.27% | +0.32 | −19.26% | −19.08% | · | 707 | 2,859 |
| 2 | 2015-11-27→2017-11-27 | +5.94% | +2.92% | 2017-11-27→2018-11-27 | **−17.86%** | −17.87% | +32.45% | −0.44 | −38.45% | −23.64% | · | 726 | 3,003 |
| 3 | 2016-11-28→2018-11-27 | −12.46% | −6.45% | 2018-11-27→2019-11-27 | **+8.64%** | +8.65% | +29.09% | +0.43 | −27.56% | +1.53% | · | 730 | 3,125 |
| 4 | 2017-11-27→2019-11-27 | −12.39% | −6.40% | 2019-11-27→2020-11-27 | **+132.35%** | +131.95% | +47.08% | +2.03 | −37.92% | +68.16% | · | 752 | 3,282 |
| 5 | 2018-11-27→2020-11-27 | +139.72% | +54.78% | 2020-11-27→2021-11-26 | **+170.12%** | +171.04% | +56.15% | +2.06 | −31.94% | +79.17% | · | 773 | 3,546 |
| 6 | 2019-11-27→2021-11-26 | +525.25% | +150.21% | 2021-11-26→2022-11-25 | **−21.75%** | −21.82% | +41.28% | −0.39 | −39.15% | −9.77% | · | 836 | 3,680 |
| 7 | 2020-11-27→2022-11-25 | +106.99% | +44.05% | 2022-11-25→2023-11-27 | **−29.33%** | −29.22% | +33.62% | −0.87 | −35.56% | −18.73% | · | 767 | 3,820 |
| 8 | 2021-11-29→2023-11-27 | −42.08% | −23.97% | 2023-11-27→2024-11-27 | **+77.02%** | +76.81% | +43.66% | +1.52 | −28.80% | +28.08% | · | 781 | 3,995 |
| 9 | 2022-11-28→2024-11-27 | +21.50% | +10.24% | 2024-11-27→2025-11-26 | **−33.94%** | −34.03% | +55.84% | −0.47 | −48.85% | −40.77% | · | 776 | 4,231 |
| 10 ◈ | 2023-11-27→2025-11-26 | +10.32% | +5.04% | 2025-11-26→2026-11-27 | **−0.03%** | −0.03% | +57.40% | +0.29 | −43.26% | +10.39% | · | 732 | 12,830 |

## Summary

* validate windows: **10**, win rate **50%**
* mean validate return **+29.04%** (median +2.58%, worst −33.94%, best +170.12%)
* mean validate CAGR **+29.07%** vs mean train CAGR +22.88% → decay **+6.18%**
* mean validate Sharpe +0.45, worst validate max drawdown −48.85%
* 7580 fill(s) inside validate windows
* runtime 7949.9s (scratch 1.0s, screen 28.3s)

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


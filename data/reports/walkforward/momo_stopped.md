# Momentum Top 10 (stop-managed) — walk-forward re-validation

_`momo_stopped` · momo_stopped · daily cadence · verdict **PASS** · generated 2026-12-27T06:10:37+00:00_

**Protocol.** train 24mo → validate 12mo, step 12mo, 10 fold(s), anchored 2026-12-24. Each fold is an independent replay starting at $39,000. Span 2014-12-24 → 2026-12-24 (3018 sessions); data floor 1994-01-27; screen source `hist` (1,141,275 passing rows).

**Provenance.** Source `7a3681163a21b2b246a14e605958aaa2be9b8cdd88b0286044b8bf4ac1bd7d73`; config `25cac3722d4dded026ce3b8501bcdac09a1cbca0069f40f25b16afb5ecb3642e`.

**Evidence and execution.** Data quality `current_universe_survivor_biased`; execution profile `baseline_v1`; data snapshot `8e059890e9a7c2f0722c8b93f51447a912cedda23bba10bad6db2b216e3349e0`; comparison protocol `wf-controls-2026-09-07-v1`.

**Pre-registered expectation.** Similar upside to Template Top 10 (banded) with materially lower drawdown, the daily stop cutting losers between weekly rebalances.

**Pre-registered kill criterion.** Fails to reduce max drawdown vs template_top10_banded over 6 months, or trails it by >5% cumulative return with no drawdown benefit.

**Measured against `ew_benchmark` on the same folds:** beats it in 50% of 10 window(s), mean excess +2.67%, latest +7.27% → **PASS**.

**90% CI on mean excess vs `ew_benchmark`:** [−12.94%, +18.42%] → **INDISTINGUISHABLE**. The verdict above is unchanged by this interval — see the note below the fold table.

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
| 1 | 2014-12-24→2016-12-23 | −12.19% | −6.30% | 2016-12-23→2017-12-22 | **+10.38%** | +10.41% | +29.06% | +0.49 | −19.18% | −15.89% | · | 721 | 2,894 |
| 2 | 2015-12-24→2017-12-22 | +17.76% | +8.53% | 2017-12-22→2018-12-24 | **−35.14%** | −35.01% | +32.77% | −1.16 | −49.87% | −25.81% | · | 739 | 3,042 |
| 3 | 2016-12-27→2018-12-24 | −27.01% | −14.63% | 2018-12-24→2019-12-24 | **+78.15%** | +78.22% | +29.41% | +2.11 | −27.03% | +34.73% | · | 729 | 3,175 |
| 4 | 2017-12-26→2019-12-24 | +13.48% | +6.55% | 2019-12-24→2020-12-24 | **+112.24%** | +111.91% | +49.48% | +1.76 | −37.92% | +40.76% | · | 799 | 3,346 |
| 5 | 2018-12-24→2020-12-24 | +254.35% | +88.16% | 2020-12-24→2021-12-23 | **+104.10%** | +104.60% | +56.02% | +1.56 | −34.52% | +50.99% | · | 784 | 3,604 |
| 6 | 2019-12-24→2021-12-23 | +342.92% | +110.56% | 2021-12-23→2022-12-23 | **−21.88%** | −21.89% | +40.14% | −0.41 | −38.90% | −11.02% | · | 840 | 3,742 |
| 7 | 2020-12-24→2022-12-23 | +58.23% | +25.85% | 2022-12-23→2023-12-22 | **−14.84%** | −14.88% | +34.19% | −0.30 | −35.57% | −16.49% | · | 752 | 3,884 |
| 8 | 2021-12-27→2023-12-22 | −37.64% | −21.17% | 2023-12-22→2024-12-24 | **+36.42%** | +36.10% | +46.22% | +0.90 | −28.60% | +9.02% | · | 796 | 4,079 |
| 9 | 2022-12-27→2024-12-24 | +18.21% | +8.75% | 2024-12-24→2025-12-24 | **−26.41%** | −26.42% | +54.25% | −0.30 | −46.05% | −46.89% | · | 775 | 4,311 |
| 10 ◈ | 2023-12-26→2025-12-24 | +1.48% | +0.74% | 2025-12-24→2026-12-24 | **−0.27%** | −0.27% | +64.90% | +0.33 | −48.52% | +7.27% | · | 773 | 12,946 |

## Summary

* validate windows: **10**, win rate **50%**
* mean validate return **+24.27%** (median +5.05%, worst −35.14%, best +112.24%)
* mean validate CAGR **+24.28%** vs mean train CAGR +20.70% → decay **+3.57%**
* mean validate Sharpe +0.50, worst validate max drawdown −49.87%
* 7708 fill(s) inside validate windows
* runtime 603.2s (scratch 0.1s, screen 10.1s)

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


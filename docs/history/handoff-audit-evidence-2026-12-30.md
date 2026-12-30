# Research evidence audit | 2026-12-30

`lane/audit-evidence` starts at `3496a294` (`origin/lane/integration`). This is
a synthetic audit of evidence mechanics, not a study of a real strategy. No
registration, trial count, stored price, protected record or gate was changed.
The initial read-only `/meta` check returned HTTP 200.

## 1. Known answers

**Five-variant calibration, starting at daily returns.** Run
`python -m farm.study.gate_paths --rho 0 --families 20000` (seed 28).
Each row uses the P28 daily-path model and the adopted statistic, with 15
history years and four clean years. Monte Carlo standard errors in parentheses
are percentage points, not uncertainty about whether real markets fit this model.

| Underlying IR | History with a false edge | Observed pass rate | P28 reference |
|---|---:|---:|---:|
| 0 | 0% | 0.10% (0.02) | 0.12% |
| 0 | 30% | 0.45% (0.05) | 0.41% |
| 0.8 | 30% | 18.52% (0.27) | 18.5% |
| 1.2 | 30% | 48.80% (0.35) | 49.6% |
| 2.0 | 30% | 94.62% (0.16) | 94.8% |

The null with 30% false history stayed below the plan's 1.25% cap in this
model. These counts do not test a price source, fill model or label reader.
An independent seed (1783, 10,000 families) gave 0.50% (0.071), 50.31%
(0.50), 94.99% (0.22) for the mixed-history null, IR 1.2 and IR 2.0.

**From bars to verdict.** Reproduce the separate one-variant measurement with
`python -c 'from tests.test_research_gate_markets import measure_markets; measure_markets()'`.
384 independent seeds per arm, paired across arms. A native next-open fill,
one size-aware fee, daily NAV, a flat index, 15 synthetic years in history
and all five clean boundaries feed `history_screen` and `clean_test`. The
test checks every daily excess against fixed shares, known cash and actual
entry cost. All prices are synthetic. No research registry or window marker is opened.

| Underlying IR | History failed | Clean stopped | Clean failed | Whole-path passes (95% Wilson) | Matched statistical model |
|---|---:|---:|---:|---:|---:|
| 0 | 377 | 2 | 5 | 0/384 = 0% [0, 0.99%] | 0.0295% |
| 1.2 | 7 | 27 | 141 | 209/384 = 54.43% [49.43%, 59.34%] | 51.47% |

The comparison uses `simulate_gate` with one variant, honest history, 15
years, seed 28 and 200,000 families. Both references lie in the intervals.
A gross-null asset pays an initial fee; the underlying IR is not exactly
the book's after-cost IR. Zero observed false passes cannot distinguish
zero from a small error rate. Neither model measures real-market power.

**Deterministic traps.** Run `python -m pytest -q -W error tests/test_research_gate_*.py`.
These controls are examples, not additional independent rate observations:

- Stale opens and mixed split units each passed the numeric stages. The
  independent quotes covered every trade and showed zero gross return; the
  honest feed failed history. Price corroboration diagnosed the problem;
  a statistical gate alone did not.
- Dropping a losing name reversed the numeric history verdict. The report
  refused a clean pass on the declared survivor-only source.
- Duplicating overlapping lots and capital doubled trades, but produced the
  identical daily excess series and verdict. Removing the only winning name
  killed the history result. A pass for that basket is not evidence of breadth.
- Reversing the planted drift at the history boundary passed history and
  stopped at the first clean look. No later look can undo the stop.

**A future delisting changed a completed trade's comparator.** Run
`python -m pytest -q -W error tests/test_study_simulate.py tests/test_study_costs_benchmark.py -k comparator`.
Changing only a price after exit originally produced benchmark returns of
-43.33% and +53.33% instead of -20%. The book was flat; a peer had already
lost 40%; the third peer had no usable exit quote. An additional print after a
known delisting gave +50% instead of -20%, and a daily equal-weight comparison
gave +105% instead of +5%. Both paths now bound their terminal quotes and
dividend horizons. A missing singleton counterpart refuses the comparison;
the equal-weight rule still averages *covered* peers, not the missing peer.
An event order decided before delisting can no longer open a position after it.

**A forced exit lost a losing trade.** `test_fixed_exit_beyond_window_uses_real_final_close_only`
found zero completed trades despite a real final close of 91 and an entry of
100. The declared forced-close mode uses the final closing auction and charges
its cost. A missing quote does not become a fill, and the separate
`unevaluable` mode still excludes and counts the trade.

The changed simulator now identifies new runs as `p18-study-v5`. The prior
version produced a different ledger on identical fixture inputs. A version
change distinguishes prospective results; it does not reinterpret old receipts.
No previous registration, census or verdict was rerun or edited.

**A delisted portfolio holding was still marked.** A position bought at 100
was marked at 300 after delisting; a terminal-zero long ended at 218,722.57
instead of 49,987.25 in one fixture. The portfolio now settles once, charges
the proper side, records use of the declared fallback and ignores later quotes.
Long, short, zero, no final print and between-session expiries are covered.
Purchases cannot inherit a close that predates their acquisition. With mixed
outcomes after a partial reduction, the unregistered lot choice is ambiguous;
the simulator refuses to value it. A small-lot check verifies one exit fee
minimum for additions priced at the same terminal close.

**Estimated is not observed.** A declared event delisting fallback with no
terminal primary quote raised `KeyError` while building the report. Its row
now counts the fallback and leaves the primary price comparison and observed
return undefined. When both secondary legs exist their return is reported
independently, including a real zero exit. Bad secondary prices, ordinary
missing primary quotes and reads outside the run still refuse.

No registration pins touched in item 1. The evidence is synthetic; it does
not identify affected real-world trades or authorize a replay of frozen books.
Verification: 83 focused tests and 17 contract/documentation tests passed;
all 113 failures in the affected selection matched failing integration node IDs.
Lint, budget and worktree public-hygiene checks passed.

## 2. Future mutation

**Not universally invariant.** With an authentic decision-time book and a
complete session calendar, all 28 public book configs and seven registry-only
defaults emitted the same ordered intent bytes on three different tapes, both
with and without the replay cache. The 33 algorithmic invocations each bought
something on the funded fixture; two external-order adapters intentionally
emitted no orders. Controls changed a knowable price and advanced the decision
date. New registry entries run automatically (`tests/test_strategy_future_invariance.py`).

`tests/test_study_future_invariance.py` enumerates the five public experiment
registrations. Two executable phases passed; three still lack executors on
this branch, and are explicitly **not covered**. Other public probes exercise
historical ranks, dated news facts, filing controls and mature labels, including
both filing entry modes. Decisions are compared at their own time, labels at
their maturity, not at decision time. A worker pilot separately changed
feature and outcome parts; its first decision stayed fixed and a later one
changed. No model was called. No private study, real filing, sealed window or
stored record was read for any of these comparisons.

| Reproduced before correction | Corrected behavior |
|---|---|
| Explicit and implicit requests for the *same historical screen date* used different membership. A later revision also passed silently via the implicit request. | Both resolve the session before applying the existing dated-directory and receipt checks. The nightly retry convention and thresholds are unchanged. Captured screen rows and report bytes survive later input changes. |
| Looking up a 15:00 quote at 10:00 yielded `KeyError` or `LookAheadError` depending on whether tomorrow contained that field. An already-past missing intraday quote also changed from an exception to `None`. | Check time before data, including in `history`. A missing valid past clock is unavailable; a future clock refuses independently of tomorrow's data. Prospective native study core: `p18-study-v6`. |
| A decision-visible work file contained only the bounded prefix, but its manifest identified the entire generation. Altering tomorrow's value changed that receipt. | The mounted prefix identifies its own actual bytes. The full source is still verified and retains its own identity outside the view. This check fixes the part layout; it is not proof across different declared input layouts. |
| The legacy writer appended an October 1 return with a September 30 label timestamp. V2 could use a trace completed after the label time; an early-close session could confirm missing data a minute too early. | Check the trace completion, bar receipts, last closed exchange session and confirming evidence before append. Before/at early close, absent/late data and an unchanged matured label are tested. The old stored-label fixture still reproduces. No horizon, grace length or verdict rule changed. |

**Remaining counterexamples.** On any checkout of this branch run
`python -m pytest -W error docs/history/repro_evidence_asof.py`. All six
assertions are expected to **fail**, not skip; the file is outside the normal
suite so it also serves as a portable handoff for the other owners.

- A missing future Friday promotes Thursday to a cadence date when Monday
  remains in the price table, changing Thursday orders. Refer the shared
  calendar to the landing owner; it belongs to protected forward identities.
- Two raw callbacks over a mixed-time fill ledger lose an earlier sell; the
  supported replay checkpoint refuses that input. A dividend backdated in a
  raw action table also changes an earlier buy. Do not treat a latest mutable
  database as a captured vintage.
- The historical scratch builder explicitly restamps latest fundamentals;
  changing them changes the historical buys. The optional historical leverage
  filter reads current name/ETF metadata; relabeling a name changes the passing
  set even with identical prices. Neither is a survivor-free data source.

These are finite counterexamples and controls, not a proof for arbitrary
callbacks, vintage reconstruction, vendor restatements or undated issuer
metadata. No archived or live impact was established. Pinned sources touched:
`engine/screen.py` (P15, XS) and `server/agent_evaluation.py` (P15).
No manifest was re-pinned. The 228-case focused run passed.

Outside default test discovery, the research runner's frozen scan checksum is
**red**. On its 300-name/500-session/four-fold fixture, the integration
simulator reproduced the frozen digest; after item 1 the only changed daily
fields were 14 `missing_bar` flags (4, 4, 4, 2 by fold) and their four summary
counts. The flat positions were no longer checked for a quote. Every event
ledger, portfolio NAV, return, cost and turnover value matched. Cold and warm
results also matched the uncached current path. Do not re-pin or suppress the
check; resolve the expected-output transition before landing. The separate
golden study contract is unchanged and its byte test passes.

## 3. Statistics

**Stress model.** `python -m docs.history.repro_evidence_statistics` runs
20,000 synthetic five-variant families per row, seed 1301, with 30% false
history and independent history/clean periods. At overlap 21 the daily noise
is the sum of 21 consecutive innovations divided by their square root count.
Each day's marginal variance is one; adjacent days share 20 innovations.
The code uses the unchanged gate and checks its SE against a separately
written Bartlett autocovariance sum on sample paths.

| Noise | Null passes (95% Wilson) | Planted passes (95% Wilson) |
|---|---:|---:|
| Independent days | 83/20,000 = 0.415% [0.335, 0.514%] | 10,032/20,000 = 50.16% [49.47, 50.85%] |
| 21-session overlap | 229/20,000 = 1.145% [1.007, 1.302%] | 943/20,000 = 4.715% [4.430, 5.018%] |

The 1.25% cap is inside the overlap interval: this sample neither certifies
nor disproves it. This is not one of P28's published AR(1) worlds. The best
variant has the same daily mean and marginal volatility in both rows, **not**
the same long-run IR; 1.2 on the independent-day scale is about 0.262 on
the overlap scale. The large power difference is not a same-risk comparison.
For this model, lag-j autocovariance is `1 - j/21` for j < 21. The long-run
variance is 21. Applying the fixed Bartlett weights `1 - j/22` gives 14.333
instead, or 82.6% of the true long-run standard error before finite-sample
effects. No lag was chosen from these outcomes.

**Protected counterexamples.** Run `python -m pytest -W error docs/history/repro_evidence_statistics.py`
explicitly. With identical 0.003 daily values (true variance zero), the clean
test returned a first-look pass with z approximately `3.39e16`, instead of
refusing an undefined statistic. Passing duplicated winning sessions directly
to `history_screen` turned t=-2.107 (1,565 unique dates, fail) into t=28.851
(3,129 rows, pass). This does not demonstrate that a native canonical ledger
contains duplicate dates. The gate itself, thresholds and stored trials were
not changed.

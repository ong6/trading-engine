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

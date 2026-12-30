# Evidence audit continuation | 2026-12-30

Base `85d6930c`, unfinished source `c3315bd9`. This is a synthetic audit of
evidence mechanics. The initial read-only `/meta` check returned HTTP 200.
No result in this handoff is a strategy finding or an authorization to land.

| Item | Status |
|---|---|
| Statistical deflation | Finished as two inactive diagnostics; neither is re-exported or used by an active report. |
| Cross-section | Finished as inactive estimators for trade clusters, dated returns and matched comparisons. |
| Monthly walk-forward | Finished as an inactive reader of dated monthly observations. |
| As-of inputs | All six reproduced on this base; no fix attempted in this closeout. |

## Statistical deflation

Against the original implementations the reference suite had 11 failures and
one passing arithmetic control. Sixty identical positive observations produced
probability 1 (identical negatives: 0); their sample Sharpe is undefined.
Six identical measured trial Sharpes supplied positive dispersion, and a peer
not in the selection inventory could supply the hurdle.

`farm.stats.deflation_v2` leaves the undefined estimate missing and computes
the hurdle independently. `farm.p16_deflation_v2.evaluate` takes the trial
rows, not a caller's dispersion summary. It calculates variance from eligible
measured Sharpes, including permutations of identical samples, and uses the
whole inventory count for the hurdle. It retains the existing P16 eligibility
and probability conventions; it is not an independent reconstruction of a
trial register. Neither diagnostic registers anything.

`python -m pytest -W error tests/test_deflation_reference.py tests/test_p16_statistics.py`:
29 passed. The reference uses sample standard deviations, population moments,
an `erfc` CDF and a bisection quantile. A feasible two-point sample checks the
existing denominator floor without asking a noisy simulation to certify it.

Dropped the WIP edits to shared `compute`, stand-alone PSR, and bootstrap:
they would change unrelated active reports; these diagnostics need none of
those API changes. Dropped the selected-null simulation as a correctness
oracle: a directional change in rates does not verify an absolute probability.
The WIP patch to the P16 legacy test assumed a changed legacy interface and
is unnecessary. **Pinned files changed: none.**

## Cross-section

`farm.study.cross_section_v2` accumulates entry-session scores exactly before
converting to a standard error. The original code reported SE about `6.62e-19`
for three groups with the same mix of returns but different sizes; the exact
between-group variance is zero and no t statistic exists. A separate unequal
example has mean and SE both `1/4`, unchanged when every trade is replicated.
The session estimator rejects duplicate or out-of-order sessions; it measures a
caller-supplied calendar or fold slice, not fold selection or recency.

The matched comparisons distinguish no observations from observed zero, reject
nonfinite weights and infinite peer returns, and preserve the existing handling
of a missing, unheld peer. `python -m pytest -W error tests/test_study_cross_section_reference.py`:
15 passed. The initial reference run against the old APIs had nine failures
and four passing controls. No report writer or gate uses these functions.

Dropped the in-place changes to calendar/fold reports; their callers include
the frozen gate. Dropped the WIP `TrialRow` constructor change: it governs
persistence, not this diagnostic, and no wrong stored count was established.
Dropped the tiny-panel rate probe as an acceptance test: 24 simulated panels
do not validate a tail probability, and there is no authority to recalibrate
the cutoff. Retained a hand-calculated spread control for distinct risk and tied
scores. When risk itself ties across a bucket cut, permuting names can reverse
the frozen spread verdict; no tie convention was registered. This remains open.
**Pinned files changed: none.**

## Monthly walk-forward

On 30 identical monthly excess observations the original HAC t statistic was
about `1.61e16`; its input to the frozen verdict function gave `BEATS`. In
`farm.walkforward.monthly_v2` every residual and lag covariance is zero:
the SE is zero, t and DSR are undefined, and the *same* verdict function gives
`INDISTINGUISHABLE`. This is a synthetic difference, not a revised verdict.

The reader pairs returns only between adjacent observed month ends, rejects
overwritten fold windows and duplicate return months, and refuses to infer
monthly lags across a gap. Pairing is arithmetic after control and cohort
authorization; the exclusion set is indexed by the candidate's fold. It
does not load cohorts, decide eligibility, write reports or run on a schedule.

The original API had 17 failures and two passing reference controls.
`python -m pytest -W error tests/test_walkforward_monthly_v2.py tests/test_walkforward_monthly.py`:
60 passed. The Bartlett SE for the five-observation example is `sqrt(13)/5`.
The bootstrap mean's simulated squared error is checked against its conditional variance
with 16,384 independent resamples and a five-Monte-Carlo-standard-error bound.

Dropped the WIP in-place monthly changes and adjustable confidence/block-length
guards: the diagnostic uses the existing fixed settings. Dropped the AR(1)
coverage exercise: it is a broader calibration question, not an independent
answer for these input defects. **Pinned files changed: none.**

## What remains open

- `python -m pytest -W error docs/history/repro_evidence_asof.py`: six failures.
  A missing future Friday changes Thursday cadence; a later sell changes two raw
  strategy callbacks; a backdated dividend changes a third; latest fundamentals
  change a historical scratch decision; and a later name changes the historical
  leverage filter. No input path was changed. See the [original handoff](handoff-audit-evidence-2026-12-30.md)
  for the exact limits of those witnesses and the supported replay boundary.
- The WIP stress script and results table were not adopted. The constant clean
  series, duplicated profitable history dates and tied-risk permutation were
  independently reproduced on synthetic data. For the 21-innovation moving
  average the analytic long-run variance is 21 and the finite-lag Bartlett
  target is `43/3`. Neither calculation validates the unpublished Monte Carlo
  counts; the 20,000-family simulation was not rerun. No gate change follows.
- Dropped the WIP intraday receipt-clock fixture change: integration already
  corrected the fixture and the four cases passed unchanged.

## Verification

The three code commits are `d44ef967` (deflation), `585265f5` (cross-section)
and `aae8220b` (monthly). The diff from `85d6930c` adds diagnostic and test
modules; it changes no pre-existing runtime file, pin, registration, trial
count or stored report. There is no consumer outside the other inactive
diagnostics and tests.

`python -m pytest -W error tests/test_deflation_reference.py tests/test_study_cross_section_reference.py tests/test_walkforward_monthly_v2.py`:
**48 passed in UTC and 48 in Asia/Singapore**. These are the same 48 cases,
not 96 distinct controls. The cross-section references and existing study
statistics, cost/benchmark and gate modules also passed together (72 tests).

`TZ=UTC python -m tools.affected_tests --run --workers 3 --base origin/lane/integration-2`:
2,256 passed, 15 skipped, 113 failed. All 113 failing node IDs match the
[unrepinned integration record](integration-test-outcomes-2026-12-30.csv);
none are new to that list. Matching IDs is not a fresh full-suite baseline or
evidence that the underlying frozen clocks are correct. Lint, scope budget,
public hygiene and the 17 documentation/operating contract tests passed.

Neither complete timezone suite ran: the mandatory shared limiter could not
open any of its three lock files (read-only filesystem). No substitute lock or
unlimited full run was used. No real cohort, held-out window, past verdict,
deployment or live-store impact was verified.

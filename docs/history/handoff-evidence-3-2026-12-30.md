# Evidence audit continuation | 2026-12-30

Base `85d6930c`, unfinished source `c3315bd9`. This is a synthetic audit of
evidence mechanics. The initial read-only `/meta` check returned HTTP 200.
No result in this handoff is a strategy finding or an authorization to land.

| Item | Status |
|---|---|
| Statistical deflation | Finished as two inactive diagnostics; neither is re-exported or used by an active report. |
| Cross-section | In progress: check clustered uncertainty and matched comparisons. |
| Monthly walk-forward | In progress: check month pairing, missing observations and uncertainty. |
| As-of inputs | All six prior counterexamples reproduced on this base with `python -m pytest -W error docs/history/repro_evidence_asof.py`. No correction verified yet. |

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

# farm/ — agent notes

Research execution: pre-registered experiments, walk-forward revalidation, the shared backtest
core and the P15/P16 evaluation science. Nothing here places a paper order.

- **Shared backtest core** (`study/`): point-in-time panels, named costs, benchmarks, statistics,
  sealed holdouts, reports, the research gate for new studies (`gate.py`), the data-coverage
  auditor (`audit.py`) and runnable `examples/`.
  Standard: [`../docs/change/backtest-standard.md`](../docs/change/backtest-standard.md).
- **Research control plane** (`research/`): StudySpec runner, sandboxed workers, immutable cache.
- **Walk-forward** (`walkforward/`): the Sunday revalidation of every active league rule.
- **Experiments**: `experiment.py`, `experiment_runner.py`, `experiments/` (frozen registrations),
  (closed one-off studies are at the `pre-trim-2026-12-23` tag).
- **Point-in-time sources and text**: `replay/` (as-of source collection), `textlab/` (filing-text
  gate, frozen 8-K event table `events.py`, 8-K body and EX-99 text `fetch_8k.py`).
- **Statistics and evaluation**: `stats/`, `p16_*` (evaluation v2, sequential tests, trials,
  optimizer, fill calibration), `p15_event_runner.py`,
  `agent_evaluation_analysis.py`.
- **Sweeps** (`sweep/`): explicit parameter sweeps over existing strategies; recurring grids are
  empty by design.

Local rules: every study declares its control, costs, sample rule, trial count and kill criterion
before running; never tune a frozen rule after seeing results; historical output stays isolated
from canonical evidence until its cohort identity validates. Strategy-specific studies belong in
the private alpha repo. Speed changes must prove identical outputs.
Some files here are pinned by the P15 registration; changing one needs a re-pin
([`../docs/change/deploy.md`](../docs/change/deploy.md#land-a-branch)). Check a file with
`grep -F '"farm/x.py":' server/*-registration.json` (a printed line means pinned).

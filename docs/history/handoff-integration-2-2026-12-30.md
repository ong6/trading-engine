# Second-wave integration | 2026-12-30

**Hold.** Integration starts from `3496a294`, the [first-wave handoff](handoff-integration-2026-12-30.md).
No active re-pin belongs on this branch. A merge records reviewed history, not release approval.

| Order | Lane and fetched tip | Disposition |
|---|---|---|
| 1 | [Landing](handoff-landing-2026-12-30.md) `0c9a691d` | `30ebf951`: additive manifest planning, final peer bytes, syntax-aware hygiene and offline rehearsal. 7,087 passed, 115 failed. Pinned source: `farm/experiment_runner.py`. |

Of landing's failures, 114 already failed in the first wave. The new failure
`tests/test_affected_tests.py::test_only_the_reviewed_files_import_computed_names`
identified `docs/history/rehearse_landing_records.py` as an untracked dependency
in the test selector. The script alone is left out; its exact version and the
original rehearsal remain on the landing tip. The selector and its gate are unchanged.

## Unmerged WIP

Each is one unreviewed child of the corresponding official tip:

- `landing-wip` `ad3094b9`: proposed P15/XS clocks, re-pin changes and prefix verification.
- `audit-money-wip` `c988bc75`: ledger projection, correction, conservation and cache tests.
- `audit-evidence-wip` `c3315bd9`: statistical deflation, cross-section and monthly walk-forward changes.
- `rebuild-wip` `df653e48`: resumable host, source and recovery tools with runbook and tests.
- `trim-wip` `4d8ec494`: route-byte comparison helper, inventory and expanded handoff.

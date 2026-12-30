# Provider gateway handoff, 2026-12-30

Branch `harness/provider-gateway`; tested code `2d339e64`. Merge `3deb8c88` brought
`origin/main` into the pushed branch without rebasing. Nothing was landed or deployed.

## What changed

The engine's tool-free call functions select a backend from private configuration. An absent
route sends nothing. Local calls reuse the existing client for weight verification, loopback
HTTP and request construction. They check model and runtime across generation, record the seed,
apply a deadline and a single shared slot, and allow bounded transport retries and one schema
repair. CLI and API alternatives must attest the responding snapshot. Private receipts retain
the validated answer and usage for offline replay. See [Choose a model provider](../operate/model-providers.md).

Switching **inference** is configuration only. Switching the identity of a **frozen evidence
job** is not: those callers reject a different identity before inference and their evidence
writers still have proxy-specific contracts. Do not enable them or treat a transport test as
authorization for a new cohort. The legacy proxy can be explicitly selected for health checks,
not for new evidence under an unversioned alias.

## Verification

Commands used the project Python at niceness 10, synthetic stores and fake providers.

| Command | Result |
|---|---|
| `python -m tools.affected_tests --run --workers 4` | Merge baseline exited 0. During implementation the tier found a direct dependency omission. Its packaging check and two source-sensitive tests subsequently passed on an unchanged tree. |
| `python -m pytest -q -W error tests/test_model_providers.py tests/test_local_provider_transport.py tests/test_local_model_client.py tests/test_provider_routing.py tests/test_documentation_integrity.py` | 115 passed. Includes HTTP 429/500, disconnect, truncated body, malformed JSON, schema repair, wrong model, runtime drift, timeout, cancellation, contention, context refusal and offline replay. |
| `TZ=UTC python -m pytest -q -W error -n 4` | 7,100 passed, 2 pin failures (539.26 s). |
| `TZ=Asia/Singapore python -m pytest -q -W error -n 4` | 7,100 passed, the same 2 pin failures (517.85 s). |
| `python -m pytest -q -W error -n 2 farm/research/tests` | 97 passed. |
| `python -m tools.model_gateway_check` with provider config unset | `status: skipped`, no checks performed. The strategy policy still pauses all seven timers. |
| `uv lock --check` | Resolved 59 packages. Pydantic was already locked; no install into the shared environment. |

### Why the two tests fail

- `test_p15_registered_file_hashes_match_checkout`: the registered import list lacks
  `engine/lib/jsonl.py`, `server/local_model_client.py`, `server/model_output.py` and
  `server/model_providers.py`. The registered set itself was not edited.
- `test_registration_identity_holds_in_this_checkout`: the registered source commit and nine
  file digests are stale. `python -m tools.registration_identity` names the files below;
  independent checksum verification found exactly nine mismatches.

| Existing P15 pins touched | Files |
|---|---|
| Engine connector and collectors | `farm/p15_event_runner.py`, `server/agent_model_client.py`, `server/daily_opportunity_runner.py`, `server/hourly_opportunity_observer.py`, `server/p15_preopen.py`, `server/p15_scoring_runner.py` |
| Checked-in unit sources | `server/trading-engine-p15-events.service`, `server/trading-engine-p15-preopen.service`, `server/trading-engine-p15-scoring.service` |

`python -m tools.repin --check` reported revision 38 deployed, `closures changed: none`,
`registration revision 39`, `re-pin needed`. No re-pin or forward-record migration was performed.

## New host

1. Fetch the branch and keep the jobs off. Supply a private provider config and read-only model
   artifacts per the operator page. Check the pinned identity before a separately authorized
   acceptance call. Missing revision evidence must refuse, including with a stock CLI that
   records only the requested model.
2. Resolve the historical public-hygiene finding before landing: `python -m tools.public_hygiene
   --range origin/main..HEAD` flags a public Python output-limit constant in `e313f0eb`. It is
   not a credential. The corrected source has zero findings and `--range e313f0eb..2d339e64`
   passes. The scanner and pushed history were not changed to suppress the finding.
3. Have the orchestrator review the four new dependency pins and authorize the nine hash
   changes. A hash-only refresh of the old list is insufficient. Recheck against the new host's
   deployed revision, run both timezone gates, then use the [normal landing process](../change/deploy.md)
   only when the gates pass. The dependency declaration also requires human release review.

Not verified: an actual llama.cpp, vLLM or MLX build, hosted model, CLI sign-in, billing
statement, remote CI or deployment. No real model requests, credentials, live-store writes,
installed unit changes or service restarts were used.

## Review follow-up

The Claude Code backend accepted only model IDs ending in a date, so it refused every current
Claude model. IDs from generation 4.6 on have no date and are themselves fixed snapshots; those are
now accepted. Earlier dateless IDs are moving aliases and are still refused. The full suite in each
timezone has the same two pin failures and no others (7,109 passed).

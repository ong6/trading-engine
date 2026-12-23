# Model providers: switching a flow to another backend

`server/model_providers.py` sends one tool-free model call (instructions as text, the input as
canonical JSON, exactly one JSON object back) to the backend a flow names. Callers keep their own
field validation. Nothing calls it yet: every live flow still calls `server/agent_model_client.py`
directly, and that path is unchanged.

| Backend | What it runs | Pinned identity it checks on every call |
|---|---|---|
| `openai_proxy` (default) | The existing OpenAI Responses proxy on loopback, through `agent_model_client` | That client's own pins: proxy version and source, reviewed runtime, catalog entry, model |
| `claude_code` | `claude -p --output-format json --model M --effort E` with `--tools ""`, `--strict-mcp-config`, `--setting-sources ""`, `--disable-slash-commands`, `--no-session-persistence`, in an empty directory | `modelUsage` must name exactly the pinned model; one turn; no permission requests; optional `--version` line |
| `codex_cli` | `codex exec --json --model M -c model_reasoning_effort=E --sandbox read-only -c approval_policy="never" --ignore-user-config`, prompt on stdin, in an empty directory | The session record's model, effort, sandbox, approval policy and provider; optional `--version` line. Any tool item (shell, file change, search) refuses the reply |
| `openai_local` | An OpenAI-compatible server on loopback (llama.cpp) | A `local-model-contract-v1` file checked by `local_model_client` (weights, runtime build, template, prompt, settings); the reply's `model` and `system_fingerprint` |

The CLI backends remove `ANTHROPIC_*`, `CLAUDE_CODE_USE_*`, `OPENAI_BASE_URL` and
`OPENAI_API_BASE` from the child environment, so a call uses the CLI's own sign-in and cannot be
redirected to another endpoint; the receipt lists the names removed. The Codex harness still
offers its model a shell in a read-only sandbox; the backend cannot remove it with a documented
flag, so it refuses any reply that used one. Its session files (the prompt included) stay in
`CODEX_HOME`.

## Configure

`TRADING_ENGINE_MODEL_PROVIDERS` names a JSON file outside the repository. Without it every flow
uses `openai_proxy`. A flow without an entry uses `default`.

```json
{
  "schema": "model-providers-v1",
  "receipts": "/absolute/path/model-receipts.jsonl",
  "default": {"backend": "openai_proxy"},
  "flows": {
    "p15_event": {"backend": "claude_code", "model": "<exact id the CLI reports>",
                  "effort": "medium", "timeout_seconds": 240, "runtime": "<claude --version line>"},
    "hourly_observer": {"backend": "codex_cli", "model": "<model>", "effort": "medium",
                        "timeout_seconds": 240, "runtime": "<codex --version line>"},
    "replay": {"backend": "openai_local", "server": "http://127.0.0.1:8080",
               "contract": "/abs/contract.json", "weights_dir": "/abs/weights", "hashes": "/abs/hashes.json"}
  }
}
```

`claude_code` also takes `request_model` (the name passed to `--model` when the CLI reports a
longer id) and `binary`; `codex_cli` takes `binary`, `codex_home` and `model_provider` (default
`openai`). The proxy's transport name recorded in older identities still reads as
`openai_proxy`. Sign in to each CLI as the owner, on the owner's own subscription, before use.

Each call appends one receipt: flow, role, backend, the pinned and the reported identity, hashes
of the config entry, instructions, input, exact request and raw reply, the response or session
id, usage, start time and duration, and `status` (`completed`, `refused`, `invalid_output`,
`no_reply`). A refusal raises `TransportIdentityError`; callers already fail closed on it.

## Switch a registered flow (needs a registration amendment)

Every live flow is registered with the connector identity it was recorded under
(`agent_model_client.identity`: transport, model, catalog entry, effort, instructions, tools).
A different backend or model is a different identity, so a switch is an owner-approved
amendment, never a config edit alone:

1. Choose the flow, backend, exact model and effort. Pin them in the config and run
   `model_providers.identity(flow, role)`; that dict is the identity to register.
2. Change the caller to call `model_providers.generate(flow, role, payload)` instead of
   `agent_model_client.generate_*`, and to check the receipt instead of the proxy's runtime
   fields (the runtime string and catalog hash exist only for the proxy). The P8, P9 and P15
   callers, `agent_model_client.py`, `agent_evaluation.py`, `p15_scoring_store.py`,
   `farm/p15_event_runner.py`, `tools/agent_trial_register.py` and the P15 units are pinned in
   `server/p15-registration.json`: run `python -m tools.repin --check`, then repin with a reason
   file naming the amendment.
3. Record the amendment in the flow's registration (new model identity, effective date, and that
   evidence before it keeps the identity it was recorded with), as the revision-20 model change
   did.
4. Once no flow uses the proxy, drop its `After=`/`Wants=` lines from the units in
   `ops/jobs.toml` and the unit files, and its row in `server/schedule-contract.json`, in one
   commit; the P15 units are pinned, so this is part of a repin.

Unregistered and offline work (replays, diagnostics) may use any backend without an amendment;
its receipts still say which identity answered.

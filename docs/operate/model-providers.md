# Choose a model provider

**No configuration means no inference and no proxy probe.** Set `TRADING_ENGINE_MODEL_PROVIDERS`
to a private JSON file. A named flow overrides `default`; an omitted default is `disabled`.
There is no automatic fallback. Changing routes never starts a job or authorizes a new model
for an old evidence cohort.

```json
{
  "schema": "model-providers-v1",
  "receipts": "/private/model/receipts.jsonl",
  "default": {"backend": "disabled"},
  "flows": {
    "p15_scoring": {
      "backend": "openai_local", "interface": "llama_cpp", "server": "http://127.0.0.1:8080",
      "contract": "/private/model/scoring.json", "contract_sha256": "<canonical contract digest>",
      "weights_dir": "/private/model/weights", "hashes": "/private/model/hash-cache.json"
    }
  }
}
```

Use an owner-only directory outside the repo. `receipts` is optional; without it the caller
must retain the returned receipt. Role entry points use the role name as their flow; see
`ROLE_INSTRUCTIONS` in [`model_providers.py`](../../server/model_providers.py).

Use mode `0700` for the private directory. New gateway receipts, local scoring
receipts and model hash caches use mode `0600`. Before running an older setup with
this code, verify the owner and location of its scoring JSONL and hash cache, then
make those two files owner-only (`chmod 600`); a disposable hash cache can instead
be regenerated. The client refuses group- or other-accessible files without changing
their contents. Changing permissions does not undo earlier access.

| Route | Requirements |
|---|---|
| `openai_local`, `llama_cpp` | Use the existing [`local_model_client`](../../server/local_model_client.py) `observe` command to inspect the weights, runtime, context, slots and rendered role prompt. Pin those observations and sampling settings in `local-model-contract-v1`. The server must support `/props`, `/apply-template`, structured chat, and `POST /v1/chat/completions/input_tokens` for the full structured request. A raw-text tokenizer is not a substitute. |
| `openai_local`, `vllm` | Pin `/version` and use a model ID ending in the canonical digest of the ordered weight manifest. `/v1/models` must advertise that ID; if it reports `root`, it must identify the weight directory. Chat `/tokenize` counts the messages with their `response_format`. Both the pinned limit and the tokenizer's `max_model_len` must admit the request and reserved output. |
| `openai_local`, `compatible` | For MLX or another compatible server: same content-addressed model ID and catalog check, plus the exact `system_fingerprint` on each chat reply. There is no standard tokenizer endpoint: admission reserves the serialized request in bytes plus the output limit and checks reported usage. A server without a build fingerprint is not eligible for this profile. |
| `claude_code` | Set `model` to the exact snapshot: a dated ID, or from generation 4.6 the [dateless ID](https://platform.claude.com/docs/en/about-claude/models/model-ids-and-versions), which is fixed too. Set `runtime` to the first `--version` line, `effort` and `timeout_seconds`. Optional `binary` and `request_model`. Requires the owner's separate CLI sign-in. The single-turn result must report just that snapshot, cached and uncached usage, and cost. |
| `codex_cli` | Same four required fields; optional `binary`, `codex_home`, `usd_per_million`. Requires a CLI/session format retaining the upstream `response.completed` model as well as its own turn context. Ordinary `exec --json` usage or a requested model alone is insufficient. A tool event, missing attestation or alias refuses the reply. Subscription cost is unknown unless rates are supplied; it is never reported as zero. |
| `codex_responses` | For an API-accessible dated Codex snapshot, set `model`, `effort`, `timeout_seconds` and `usd_per_million` (`input`, `cached_input`, `output`). Uses only the public OpenAI Responses endpoint; verifies the **returned** snapshot. API billing and the owner-provisioned `OPENAI_API_KEY` are separate from a CLI subscription. Never put a key in this file. |
| `openai_proxy` | Explicit opt-in for legacy read-only health checks. This transport exposes no immutable answering revision, so new inference is refused. |

Before sending a prompt, the Codex route checks the effective feature list with the same
disable switches and an empty temporary home. An unknown, enabled or ambiguous required
feature refuses the call. A CLI can accept the `unified_exec` disable switch yet report it
enabled. Claude safe mode does not disable administrator-managed hooks. CLI help and runtime
version checks alone do not attest an answering model.

For vLLM/compatible, use `local-compatible-contract-v1` with `model`, `runtime`, `weights`
(`file`, `bytes`, `sha256` per file), `context_tokens`, `prompt_sha256` (raw UTF-8 instructions),
`temperature`, `seed`, `max_output_tokens` and `timeout_seconds`. Include every weight shard and
tokenizer/template asset needed to identify the served model. Mount the reviewed files read-only;
do not point a mutable alias at them. Compute both manifest and contract digests with
`engine.lib.provenance.canonical_sha256` on the parsed JSON, not on file formatting.

All flows on one local server share one hash cache and one cross-process call slot. One deadline
covers admission, control requests, at most three attempts, backoff and one JSON/schema repair.
Pass a `threading.Event` as `cancel` to `model_providers.generate` to cancel waiting or active
local I/O. Disconnecting cannot guarantee a remote runtime instantly stops computation.
Receipts retain the seed sent, verified weights/build, attempts, usage and the validated answer;
the local cost of zero means **no API charge**, not free electricity.

Check `model_providers.identity(flow, role)` against the independently approved identity before a
run. For offline replay, call `model_providers.replay(row, flow, role, payload, identity=expected,
record_sha256=trusted_digest)`: no config, weights, credentials or network are needed.
Older hash-only receipts cannot reconstruct an answer. Frozen P7/P8/P9/P15 evidence and inert
tool or filing roles do not acquire a new provider identity through a config edit. Keep them
off; a new evidence cohort requires a separate registration decision.

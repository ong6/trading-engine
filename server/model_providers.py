"""Send one tool-free JSON model call to the backend a flow's config names; keep a receipt.

A flow (a named caller such as ``p15_scoring``) picks one backend in the provider config:

- ``openai_proxy`` (the default): the existing loopback OpenAI Responses proxy, called through
  ``agent_model_client`` exactly as before, with its own pins.
- ``claude_code``: Claude Code headless (``claude -p --output-format json``) with every tool,
  MCP server, setting source and slash command switched off.
- ``codex_cli``: ``codex exec --json`` in a read-only sandbox, never asking for approval, in an
  empty working directory. Its harness still offers a shell, so any reply that used a tool or
  anything other than one message is refused.
- ``openai_local``: an OpenAI-compatible server on loopback (llama.cpp) pinned by a
  ``local-model-contract-v1`` file, checked with ``local_model_client`` before every call.

Every backend pins a model identity in the config and refuses a reply whose reported identity
differs. The model gets the role's instructions as text and the input as canonical JSON, and
must answer with exactly one JSON object; callers validate its fields as they do today. Each
call appends a receipt (pinned and reported identity, hashes of the exact request and reply,
usage, timing) to the config's receipt file when one is named, and returns it.

No config (``TRADING_ENGINE_MODEL_PROVIDERS`` unset) means every flow uses ``openai_proxy``.
A flow's backend and pinned identity are part of its registered model identity: switching a
registered flow needs a registration amendment (docs/operate/model-providers.md).
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from pathlib import Path

from engine.lib import jsonl
from engine.lib.provenance import canonical_sha256
from server import agent_model_client as base
from server import local_model_client as local
from server.json_utils import load_object, loads_object

SCHEMA = "model-providers-v1"
RECEIPT_SCHEMA = "model-receipt-v1"
CONFIG_ENV = "TRADING_ENGINE_MODEL_PROVIDERS"
DEFAULT_BACKEND = "openai_proxy"
MAX_STDOUT_BYTES = 4_000_000
VERSION_TIMEOUT_SECONDS = 20.0
# Variables that would send a CLI to another endpoint or account than its own sign-in.
REROUTING_ENV_PREFIXES = ("ANTHROPIC_", "OPENAI_BASE_URL", "OPENAI_API_BASE", "CLAUDE_CODE_USE_")
EFFORTS = {
    "claude_code": ("low", "medium", "high", "xhigh", "max"),
    "codex_cli": ("minimal", "low", "medium", "high", "xhigh"),
}
# Roles that are text in, one JSON object out. The trade-tool role needs a tool, so only the
# proxy (which keeps that path) may serve it.
ROLE_INSTRUCTIONS = {
    "proposal": "INSTRUCTIONS", "veto": "VETO_INSTRUCTIONS", "opportunity": "OPPORTUNITY_INSTRUCTIONS",
    "intraday_opportunity": "OPPORTUNITY_INSTRUCTIONS", "p15_scoring": "P15_SCORING_INSTRUCTIONS",
    "p15_preopen": "P15_PREOPEN_INSTRUCTIONS", "p15_event": "P15_EVENT_INSTRUCTIONS",
    "historical_replay": "HISTORICAL_REPLAY_INSTRUCTIONS",
}
PROXY_CALLS = {
    "proposal": "generate_json", "veto": "generate_veto_json", "opportunity": "generate_opportunity_json",
    "intraday_opportunity": "generate_intraday_opportunity_json",
    "p15_scoring": "generate_p15_scoring_json", "p15_preopen": "generate_p15_preopen_json",
    "p15_event": "generate_p15_event_json", "historical_replay": "generate_historical_replay_json",
}
# Fields each backend takes; the first set is required.
FIELDS = {
    "openai_proxy": (set(), set()),
    "claude_code": ({"model", "effort", "timeout_seconds"}, {"request_model", "binary", "runtime"}),
    "codex_cli": ({"model", "effort", "timeout_seconds"},
                  {"binary", "runtime", "codex_home", "model_provider"}),
    "openai_local": ({"server", "contract", "weights_dir", "hashes"}, set()),
}


# The proxy result's runtime field keeps the name it was registered with.
PROXY_RUNTIME_FIELD, = (item.name for item in fields(base.ConnectorResult) if item.name.endswith("_runtime"))


def _legacy_backend_names() -> dict[str, str]:
    """The proxy's transport name as recorded before backends existed reads as ``openai_proxy``."""
    return {base.identity()["transport"]: DEFAULT_BACKEND}


class Refused(base.TransportIdentityError):
    """The backend answered under another identity than the pinned one, or used a tool."""


@dataclass(frozen=True, slots=True)
class Result:
    output: dict
    receipt: dict
    connector: base.ConnectorResult | None = None  # the proxy's own result, unchanged


Runner = Callable[[list[str], bytes, float, Mapping[str, str], Path | None], tuple[int, bytes]]


def _run(args: list[str], stdin: bytes, timeout: float, env: Mapping[str, str],
         cwd: Path | None) -> tuple[int, bytes]:
    try:
        done = subprocess.run(args, input=stdin, capture_output=True, timeout=timeout, env=dict(env),
                              cwd=cwd, check=False)
    except subprocess.TimeoutExpired as exc:
        raise base.ConnectorError(f"{Path(args[0]).name} timed out") from exc
    except OSError as exc:
        raise base.ConnectorError(f"{Path(args[0]).name} could not start") from exc
    if len(done.stdout) > MAX_STDOUT_BYTES:
        raise base.ConnectorError(f"{Path(args[0]).name} output exceeds the size limit")
    return done.returncode, done.stdout


# --------------------------------------------------------------------------- config
def load_config(path: Path | None = None) -> dict:
    """The validated provider config; with no file every flow uses the proxy."""
    if path is None:
        raw = os.environ.get(CONFIG_ENV)
        path = Path(raw) if raw else None
    if path is None:
        return {"schema": SCHEMA, "receipts": None, "default": {"backend": DEFAULT_BACKEND}, "flows": {}}
    config = load_object(path)
    if config.get("schema") != SCHEMA or not set(config) <= {"schema", "receipts", "default", "flows"}:
        raise base.ConnectorError("model provider config schema is invalid")
    receipts = config.get("receipts")
    if receipts is not None and not (isinstance(receipts, str) and Path(receipts).is_absolute()):
        raise base.ConnectorError("model provider receipts must be an absolute path or null")
    flows = config.get("flows", {})
    if not isinstance(flows, dict):
        raise base.ConnectorError("model provider flows must be an object")
    return {"schema": SCHEMA, "receipts": receipts,
            "default": backend_config(config.get("default", {"backend": DEFAULT_BACKEND})),
            "flows": {name: backend_config(value) for name, value in flows.items()}}


def backend_config(value: object) -> dict:
    if not isinstance(value, dict):
        raise base.ConnectorError("model provider entry must be an object")
    name = _legacy_backend_names().get(value.get("backend"), value.get("backend"))
    if name not in FIELDS:
        raise base.ConnectorError(f"unknown model backend {value.get('backend')!r}")
    required, optional = FIELDS[name]
    given = set(value) - {"backend"}
    if not required <= given or not given <= required | optional:
        raise base.ConnectorError(f"{name} needs {sorted(required)} and accepts {sorted(optional)}")
    entry = {**value, "backend": name}
    if name in EFFORTS:
        if entry["effort"] not in EFFORTS[name]:
            raise base.ConnectorError(f"{name} effort must be one of {EFFORTS[name]}")
        if not all(isinstance(entry.get(key, "x"), str) and entry.get(key, "x")
                   for key in ("model", "request_model", "binary", "runtime", "codex_home", "model_provider")):
            raise base.ConnectorError(f"{name} names must be nonempty strings")
        if isinstance(entry["timeout_seconds"], bool) or not isinstance(entry["timeout_seconds"], int | float) \
                or entry["timeout_seconds"] <= 0:
            raise base.ConnectorError(f"{name} timeout_seconds must be positive")
    if name == "openai_local" and not all(isinstance(entry[key], str) for key in required):
        raise base.ConnectorError("openai_local fields must be strings")
    return entry


def flow_backend(flow: str, config: dict | None = None) -> dict:
    config = config or load_config()
    return config["flows"].get(flow, config["default"])


def instructions(role: str) -> str:
    if role not in ROLE_INSTRUCTIONS:
        raise base.ConnectorError(f"role {role!r} is not a tool-free JSON role")
    return getattr(base, ROLE_INSTRUCTIONS[role])


def identity(flow: str, role: str, config: dict | None = None) -> dict:
    """The non-secret pinned identity of a flow's backend, for a registration (no network).

    For the proxy this is ``agent_model_client.identity`` unchanged.
    """
    entry = flow_backend(flow, config)
    if entry["backend"] == DEFAULT_BACKEND:
        return base.identity(role=role)
    pinned = _pinned(entry)
    return {"schema_version": 1, "transport": entry["backend"], **pinned,
            "instructions_sha256": canonical_sha256(instructions(role)),
            "toolset_sha256": canonical_sha256([]), "tools": "none", "execution_authority": "none"}


def _pinned(entry: dict) -> dict:
    if entry["backend"] == "openai_local":
        try:
            contract = local.load_contract(Path(entry["contract"]))
        except (OSError, ValueError, local.ContractMismatch) as exc:
            raise Refused(f"openai_local contract is unreadable or invalid: {exc}") from exc
        return {"model": contract["model"], "effort": contract["reasoning_effort"],
                "runtime": contract["runtime"], "contract_sha256": canonical_sha256(contract)}
    if entry["backend"] == DEFAULT_BACKEND:
        return {"model": base.MODEL, "model_catalog_entry_sha256": base.MODEL_CATALOG_ENTRY_SHA256}
    return {key: entry.get(key) for key in ("model", "effort", "runtime")}


# --------------------------------------------------------------------------- entry point
def generate(flow: str, role: str, input_payload: dict, *, config: dict | None = None,
             run: Runner = _run, connection_factory: base.ConnectionFactory = base._connection) -> Result:
    """One tool-free call for ``flow`` in ``role``. Raises a ``ConnectorError`` on any refusal."""
    config = config or load_config()
    entry = flow_backend(flow, config)
    text = instructions(role)
    receipt = {"schema": RECEIPT_SCHEMA, "flow": flow, "role": role, "backend": entry["backend"],
               "config_sha256": canonical_sha256(entry), "instructions_sha256": canonical_sha256(text),
               "started_at": datetime.now(timezone.utc).isoformat()}
    clock = time.monotonic()
    try:
        input_json = _input_json(input_payload)
        receipt["input_sha256"] = canonical_sha256(input_json)
        receipt["pinned"] = _pinned(entry)
        if entry["backend"] == DEFAULT_BACKEND:
            result = _proxy(role, input_payload, receipt, connection_factory)
        else:
            output_text = BACKENDS[entry["backend"]](entry, text, input_json, receipt, run)
            result = Result(output=_json_object(output_text), receipt=receipt)
        receipt.update(status="completed", reason="")
        return result
    except base.ConnectorError as exc:
        status = ("refused" if isinstance(exc, base.TransportIdentityError)
                  else "invalid_output" if isinstance(exc, base.ModelOutputError) else "no_reply")
        receipt.update(status=status, reason=str(exc))
        exc.receipt = receipt
        raise
    finally:
        receipt["seconds"] = round(time.monotonic() - clock, 3)
        if config.get("receipts"):
            jsonl.append(Path(config["receipts"]), receipt)


def _input_json(input_payload: dict) -> str:
    if not isinstance(input_payload, dict):
        raise base.ConnectorError("agent model input must be a JSON object")
    try:
        encoded = json.dumps(input_payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise base.ConnectorError("agent model input is not canonical JSON") from exc
    if len(encoded.encode()) > base.MAX_INPUT_BYTES:
        raise base.ConnectorError("agent model input exceeds the size limit")
    return encoded


def _json_object(text: object) -> dict:
    if not isinstance(text, str):
        raise base.ModelOutputError("model output is not text")
    try:
        return loads_object(text)
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        raise base.ModelOutputError("model output is not one strict JSON object") from exc


def _env(extra: Mapping[str, str] | None = None) -> tuple[dict, list[str]]:
    removed = sorted(key for key in os.environ if key.startswith(REROUTING_ENV_PREFIXES))
    env = {key: value for key, value in os.environ.items() if key not in removed}
    return {**env, **(extra or {})}, removed


def _version(entry: dict, run: Runner, env: Mapping[str, str], receipt: dict) -> None:
    code, out = run([entry["binary"], "--version"], b"", VERSION_TIMEOUT_SECONDS, env, None)
    lines = out.decode("utf-8", "replace").strip().splitlines()
    version = lines[0] if code == 0 and lines else None
    receipt.setdefault("reported", {})["runtime"] = version
    if "runtime" in entry and version != entry["runtime"]:
        raise Refused(f"{entry['backend']} runtime {version!r} is not the pinned {entry['runtime']!r}")


# --------------------------------------------------------------------------- backends
def _proxy(role: str, input_payload: dict, receipt: dict, connection_factory) -> Result:
    if role not in PROXY_CALLS:
        raise base.ConnectorError(f"role {role!r} is not a tool-free JSON role")
    result = getattr(base, PROXY_CALLS[role])(input_payload, connection_factory=connection_factory)
    receipt.update(
        reported={"model": result.model, "runtime": getattr(result, PROXY_RUNTIME_FIELD),
                  "proxy_version": result.proxy_version, "upstream_model_family": result.upstream_model_family,
                  "model_catalog_entry_sha256": result.model_catalog_entry_sha256},
        request_sha256=result.request_sha256, response_id=result.response_id, usage=result.usage)
    return Result(output=result.output, receipt=receipt, connector=result)


def claude_code_args(entry: dict, text: str) -> list[str]:
    """Headless, single turn, no tools, MCP servers, settings, hooks or slash commands."""
    return [entry.get("binary", "claude"), "-p", "--output-format", "json",
            "--model", entry.get("request_model", entry["model"]), "--effort", entry["effort"],
            "--system-prompt", text, "--tools", "", "--strict-mcp-config", "--setting-sources", "",
            "--permission-prompts", "none", "--disable-slash-commands", "--no-session-persistence"]


def _claude_code(entry: dict, text: str, input_json: str, receipt: dict, run: Runner) -> str:
    entry = {"binary": "claude", **entry}
    env, removed = _env()
    receipt["env_removed"] = removed
    _version(entry, run, env, receipt)
    args = claude_code_args(entry, text)
    receipt["request_sha256"] = canonical_sha256({"args": args[1:], "stdin": input_json})
    with tempfile.TemporaryDirectory(prefix="model-call-") as empty:
        code, out = run(args, input_json.encode(), entry["timeout_seconds"], env, Path(empty))
    receipt["response_sha256"] = canonical_sha256(out.decode("utf-8", "replace"))
    try:
        reply = loads_object(out)
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        raise base.ConnectorError(f"claude_code exited {code} without a JSON result") from exc
    models = reply.get("modelUsage")
    receipt["reported"].update(model=sorted(models) if isinstance(models, dict) else None,
                               session_id=reply.get("session_id"), num_turns=reply.get("num_turns"))
    receipt["response_id"] = reply.get("session_id")
    usage = reply.get("usage") if isinstance(reply.get("usage"), dict) else {}
    receipt["usage"] = {key: usage.get(key) for key in (
        "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")}
    receipt["usage"]["reported_cost_usd"] = reply.get("total_cost_usd")
    if reply.get("type") != "result" or reply.get("is_error") is not False or reply.get("subtype") != "success":
        raise base.ConnectorError(f"claude_code returned no result: {str(reply.get('result'))[:200]}")
    if not isinstance(models, dict) or set(models) != {entry["model"]}:
        raise Refused(f"claude_code reported models {sorted(models or {})}, not {entry['model']!r}")
    if reply.get("num_turns") != 1 or reply.get("permission_denials"):
        raise Refused("claude_code took more than one turn or asked for a tool")
    return reply.get("result")


def codex_cli_args(entry: dict, workdir: Path) -> list[str]:
    """``codex exec`` reading the prompt from stdin, read-only, never asking, user config ignored."""
    return [entry.get("binary", "codex"), "exec", "--json", "--model", entry["model"],
            "-c", f'model_reasoning_effort="{entry["effort"]}"', "-c", 'approval_policy="never"',
            "--sandbox", "read-only", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
            "--cd", str(workdir), "-"]


CODEX_ALLOWED_ITEMS = {"agent_message", "reasoning"}


def _codex_cli(entry: dict, text: str, input_json: str, receipt: dict, run: Runner) -> str:
    entry = {"binary": "codex", "model_provider": "openai", **entry}
    home = Path(entry.get("codex_home") or os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    env, removed = _env({"CODEX_HOME": str(home)})
    receipt["env_removed"] = removed
    _version(entry, run, env, receipt)
    prompt = f"{text}\n\nInput JSON:\n{input_json}\n"
    with tempfile.TemporaryDirectory(prefix="model-call-") as empty:
        args = codex_cli_args(entry, Path(empty))
        receipt["request_sha256"] = canonical_sha256({"args": args[1:-3] + args[-1:], "stdin": prompt})
        code, out = run(args, prompt.encode(), entry["timeout_seconds"], env, Path(empty))
    receipt["response_sha256"] = canonical_sha256(out.decode("utf-8", "replace"))
    events = []
    for line in out.decode("utf-8", "replace").splitlines():
        try:
            events.append(loads_object(line))
        except (TypeError, ValueError):
            raise base.ConnectorError("codex_cli printed a line that is not a JSON event") from None
    thread = next((item.get("thread_id") for item in events if item.get("type") == "thread.started"), None)
    done = [item for item in events if item.get("type") == "turn.completed"]
    receipt["response_id"] = thread
    receipt["usage"] = done[-1].get("usage") if done else None
    items = [item.get("item") or {} for item in events if str(item.get("type")).startswith("item.")]
    if used := sorted({str(item.get("type")) for item in items} - CODEX_ALLOWED_ITEMS):
        raise Refused(f"codex_cli reply used {used}; only one message is allowed")
    if not isinstance(thread, str) or len(done) != 1 or any(item.get("type") == "turn.failed" for item in events):
        raise base.ConnectorError(f"codex_cli exited {code} without one completed turn")
    _codex_identity(entry, home, thread, receipt)
    messages = [item for item in items if item.get("type") == "agent_message"]
    if len({item.get("id") for item in messages}) != 1:
        raise base.ModelOutputError("codex_cli reply must contain exactly one message")
    return messages[-1].get("text")


def _codex_identity(entry: dict, home: Path, thread: str, receipt: dict) -> None:
    """The model and effort the CLI recorded for this thread, from its session file."""
    found = sorted((home / "sessions").glob(f"*/*/*/rollout-*-{thread}.jsonl")) if "/" not in thread else []
    if len(found) != 1:
        raise Refused("codex_cli session record for the call is missing; its model is unobservable")
    rows = [json.loads(line) for line in found[0].read_text().splitlines() if line.strip()]
    meta = next((row.get("payload") or {} for row in rows if row.get("type") == "session_meta"), {})
    turns = [row.get("payload") or {} for row in rows if row.get("type") == "turn_context"]
    seen = {"model": sorted({turn.get("model") for turn in turns}),
            "effort": sorted({turn.get("effort") for turn in turns}),
            "sandbox": sorted({(turn.get("sandbox_policy") or {}).get("type") for turn in turns}),
            "approval": sorted({turn.get("approval_policy") for turn in turns}),
            "model_provider": meta.get("model_provider"), "cli_version": meta.get("cli_version")}
    receipt["reported"].update(seen)
    if seen["model"] != [entry["model"]] or seen["effort"] != [entry["effort"]]:
        raise Refused(f"codex_cli ran {seen['model']} at {seen['effort']}, not {entry['model']!r} "
                      f"at {entry['effort']!r}")
    if seen["sandbox"] != ["read-only"] or seen["approval"] != ["never"] \
            or seen["model_provider"] != entry["model_provider"]:
        raise Refused("codex_cli sandbox, approval policy or model provider differs from the pin")


def _openai_local(entry: dict, text: str, input_json: str, receipt: dict, run: Runner) -> str:
    del run
    contract = local.load_contract(Path(entry["contract"]))  # valid: _pinned read it first
    weights = [Path(entry["weights_dir"]) / item["file"] for item in contract["weights"]]
    try:
        server = local.LocalServer(entry["server"])
        receipt["weights"] = local.check_server(server, contract, weights, Path(entry["hashes"]), text.encode())
        request = local.chat_request(contract, text.encode(), input_json)
        receipt["request_sha256"] = canonical_sha256(request)
        reply = server.call("POST", "/v1/chat/completions", request, contract["timeout_seconds"])
    except local.ContractMismatch as exc:
        raise Refused(f"openai_local: {exc}") from exc
    except local.NoReply as exc:
        raise base.ConnectorError(f"openai_local: {exc}") from exc
    receipt["response_sha256"] = canonical_sha256(reply)
    receipt["reported"] = {"model": reply.get("model"), "runtime": reply.get("system_fingerprint")}
    receipt["response_id"] = reply.get("id")
    receipt["usage"] = reply.get("usage")
    if reply.get("system_fingerprint") != contract["runtime"] or reply.get("model") != contract["model"]:
        raise Refused("openai_local reply came from another model or runtime build")
    try:
        choice, = reply["choices"]
        content, finish = choice["message"]["content"], choice["finish_reason"]
    except (KeyError, TypeError, ValueError) as exc:
        raise base.ConnectorError("openai_local reply is malformed") from exc
    if choice["message"].get("tool_calls"):
        raise Refused("openai_local reply asked for a tool")
    if finish != "stop":
        raise base.ModelOutputError(f"openai_local reply ended with {finish!r}")
    return content


BACKENDS = {"claude_code": _claude_code, "codex_cli": _codex_cli, "openai_local": _openai_local}

"""Explicit per-flow inference, with verified identity and privately replayable receipts."""
from __future__ import annotations

import http.client
import json
import math
import os
import re
import selectors
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from engine.lib import jsonl
from engine.lib.provenance import canonical_sha256
from engine.lib.resources import advisory_file_lock
from server import agent_model_client as base
from server import local_model_client as local
from server import model_output
from server.agent_model_client import MAX_OUTPUT_TOKENS
from server.json_utils import load_object, loads_object

SCHEMA = "model-providers-v1"
RECEIPT_SCHEMA = "model-receipt-v2"
CONFIG_ENV = "TRADING_ENGINE_MODEL_PROVIDERS"
DEFAULT_BACKEND = "disabled"
MAX_STDOUT_BYTES = 4_000_000
VERSION_TIMEOUT_SECONDS = 20.0
# Variables that would send a CLI to another endpoint or account than its own sign-in.
REROUTING_ENV_PREFIXES = ("ANTHROPIC_", "OPENAI_", "CLAUDE_CODE_", "CLAUDE_CONFIG_DIR",
                         "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
EFFORTS = {
    "claude_code": ("low", "medium", "high", "xhigh", "max"),
    "codex_cli": ("minimal", "low", "medium", "high", "xhigh"),
    "codex_responses": ("minimal", "low", "medium", "high", "xhigh"),
}
# Roles that are text in, one JSON object out. The trade-tool role needs a tool, so only the
# proxy (which keeps that path) may serve it.
ROLE_INSTRUCTIONS = {
    "proposal": "INSTRUCTIONS", "veto": "VETO_INSTRUCTIONS", "opportunity": "OPPORTUNITY_INSTRUCTIONS",
    "intraday_opportunity": "OPPORTUNITY_INSTRUCTIONS", "p15_scoring": "P15_SCORING_INSTRUCTIONS",
    "p15_preopen": "P15_PREOPEN_INSTRUCTIONS", "p15_event": "P15_EVENT_INSTRUCTIONS",
    "historical_replay": "HISTORICAL_REPLAY_INSTRUCTIONS",
}
# Fields each backend takes; the first set is required.
FIELDS = {
    "disabled": (set(), set()),
    "openai_proxy": (set(), set()),
    "claude_code": ({"model", "effort", "timeout_seconds", "runtime"}, {"request_model", "binary"}),
    "codex_cli": ({"model", "effort", "timeout_seconds", "runtime"},
                  {"binary", "codex_home", "usd_per_million"}),
    "codex_responses": ({"model", "effort", "timeout_seconds", "usd_per_million"}, set()),
    "openai_local": ({"server", "contract", "contract_sha256", "weights_dir", "hashes"}, {"interface"}),
}


def _legacy_backend_names() -> dict[str, str]:
    """The proxy's transport name as recorded before backends existed reads as ``openai_proxy``."""
    return {base.identity()["transport"]: "openai_proxy"}


class Refused(base.TransportIdentityError):
    """The backend answered under another identity than the pinned one, or used a tool."""


@dataclass(frozen=True, slots=True)
class Result:
    output: dict
    receipt: dict


Runner = Callable[[list[str], bytes, float, Mapping[str, str], Path | None], tuple[int, bytes]]


def _run(args: list[str], stdin: bytes, timeout: float, env: Mapping[str, str],
         cwd: Path | None) -> tuple[int, bytes]:
    deadline = time.monotonic() + timeout
    name = Path(args[0]).name
    try:
        # A file for stdin avoids deadlock if the CLI writes before reading its prompt.
        with tempfile.TemporaryFile() as prompt, selectors.DefaultSelector() as readable:
            prompt.write(stdin)
            prompt.seek(0)
            with subprocess.Popen(args, stdin=prompt, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  env=dict(env), cwd=cwd, start_new_session=True) as child:
                try:
                    readable.register(child.stdout, selectors.EVENT_READ)
                    out = bytearray()
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not readable.select(remaining):
                            raise base.ConnectorError(f"{name} timed out")
                        chunk = os.read(child.stdout.fileno(), 65_536)
                        if not chunk:
                            break
                        out.extend(chunk)
                        if len(out) > MAX_STDOUT_BYTES:
                            raise base.ConnectorError(f"{name} output exceeds the size limit")
                    return child.wait(timeout=max(0, deadline - time.monotonic())), bytes(out)
                except BaseException:
                    with suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGKILL)
                    raise
    except subprocess.TimeoutExpired as exc:
        raise base.ConnectorError(f"{Path(args[0]).name} timed out") from exc
    except OSError as exc:
        raise base.ConnectorError(f"{Path(args[0]).name} could not start") from exc


# --------------------------------------------------------------------------- config
def load_config(path: Path | None = None) -> dict:
    """No file or unconfigured flow authorizes no traffic."""
    if path is None:
        raw = os.environ.get(CONFIG_ENV)
        path = Path(raw) if raw else None
    if path is None:
        return {"schema": SCHEMA, "receipts": None, "default": {"backend": DEFAULT_BACKEND}, "flows": {}}
    try:
        config = load_object(path)
    except (OSError, ValueError) as exc:
        raise base.ConnectorError("cannot read model provider config") from exc
    if config.get("schema") != SCHEMA or not set(config) <= {"schema", "receipts", "default", "flows"}:
        raise base.ConnectorError("model provider config schema is invalid")
    receipts = config.get("receipts")
    if receipts is not None and not (isinstance(receipts, str) and Path(receipts).is_absolute()):
        raise base.ConnectorError("model provider receipts must be an absolute path or null")
    flows = config.get("flows", {})
    if not isinstance(flows, dict):
        raise base.ConnectorError("model provider flows must be an object")
    default = backend_config(config.get("default", {"backend": DEFAULT_BACKEND}))
    routes = {name: backend_config(value) for name, value in flows.items()}
    caches = {}
    for route in [default, *routes.values()]:
        if route["backend"] == "openai_local":
            try:
                server = local.LocalServer(route["server"])
            except (local.ContractMismatch, ValueError) as exc:
                raise Refused("invalid local server address") from exc
            cache = Path(route["hashes"]).resolve()
            if caches.setdefault((server.host, server.port), cache) != cache:
                raise base.ConnectorError("all flows sharing a local server must share the hash cache and slot lock")
    return {"schema": SCHEMA, "receipts": receipts, "default": default, "flows": routes}


def backend_config(value: object) -> dict:
    if not isinstance(value, dict):
        raise base.ConnectorError("model provider entry must be an object")
    raw = value.get("backend")
    name = _legacy_backend_names().get(raw, raw) if isinstance(raw, str) else None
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
                or not 0 < entry["timeout_seconds"] <= 3600:
            raise base.ConnectorError(f"{name} timeout_seconds must be positive")
        if not _is_snapshot(name, entry["model"]):
            raise Refused(f"{name} requires a fixed provider snapshot, not an alias")
    if name == "openai_local":
        if (not all(isinstance(entry[key], str) and entry[key] for key in required)
                or not re.fullmatch("[a-f0-9]{64}", entry["contract_sha256"])
                or entry.get("interface", "llama_cpp") not in ("llama_cpp", "compatible", "vllm")
                or not all(Path(entry[key]).is_absolute() for key in ("contract", "weights_dir", "hashes"))):
            raise base.ConnectorError("invalid local contract pin, paths or interface")
    if "usd_per_million" in entry:
        rates = entry["usd_per_million"]
        if (not isinstance(rates, dict) or set(rates) != {"input", "cached_input", "output"}
                or any(type(v) not in (float, int) or not 0 <= v < 1_000_000 for v in rates.values())):
            raise base.ConnectorError("invalid USD rates per million tokens")
    return entry


def _is_snapshot(backend: str, model: str) -> bool:
    if backend != "claude_code":
        return bool(re.fullmatch(r"[\w.-]+-\d{4}-\d{2}-\d{2}", model, re.ASCII))
    if re.fullmatch(r"claude-[\w.-]+-\d{8}", model, re.ASCII):
        return True
    # From generation 4.6 the dateless ID is itself the fixed snapshot; before it, a moving alias.
    dateless = re.fullmatch(r"claude-[a-z]+-(\d{1,2})(?:-(\d{1,2}))?", model, re.ASCII)
    return bool(dateless) and (int(dateless[1]), int(dateless[2] or 0)) >= (4, 6)


def flow_backend(flow: str, config: dict | None = None) -> dict:
    config = config or load_config()
    return config["flows"].get(flow, config["default"])


def uses_proxy(config: dict | None = None) -> bool:
    config = config or load_config()
    return any(route["backend"] == "openai_proxy" for route in [config["default"], *config["flows"].values()])


def registered_call(role: str):
    """The old evidence writers are registered to the frozen connector, not to a config alias."""
    def call(payload):
        return generate(role, role, payload, expected_identity=base.identity(role=role))
    return call


REGISTERED = {role: registered_call(role) for role in ROLE_INSTRUCTIONS}


def instructions(role: str) -> str:
    if role not in ROLE_INSTRUCTIONS:
        raise base.ConnectorError(f"role {role!r} is not a tool-free JSON role")
    return getattr(base, ROLE_INSTRUCTIONS[role])


def identity(flow: str, role: str, config: dict | None = None) -> dict:
    """The non-secret pinned identity of a flow's backend, for a registration (no network).

    For the proxy this is ``agent_model_client.identity`` unchanged.
    """
    entry = flow_backend(flow, config)
    if entry["backend"] == "openai_proxy":
        return base.identity(role=role)
    return _role_identity(role, entry["backend"], _pinned(entry))


def _role_identity(role, backend, pinned):
    return {"schema_version": 1, "transport": backend, **pinned,
            "instructions_sha256": canonical_sha256(instructions(role)),
            "toolset_sha256": canonical_sha256([]), "tools": "none", "execution_authority": "none"}


def _pinned(entry: dict) -> dict:
    if entry["backend"] == "disabled":
        raise Refused("model generation is disabled for this flow")
    if entry["backend"] == "openai_local":
        contract = _contract(entry)
        return {"model": contract["model"], "provider": "openai_local", "interface": entry.get("interface", "llama_cpp"),
                "revision": canonical_sha256(contract["weights"]), "effort": contract.get("reasoning_effort"),
                "runtime": contract["runtime"], "contract_sha256": canonical_sha256(contract)}
    if entry["backend"] == "openai_proxy":
        raise Refused("the registered proxy cannot attest a provider model revision")
    return {"provider": "anthropic" if entry["backend"] == "claude_code" else "openai",
            "revision": entry["model"], **{k: entry[k] for k in ("model", "effort", "runtime") if k in entry}}


def _contract(entry):
    try:
        schema = local.SCHEMA if entry.get("interface", "llama_cpp") == "llama_cpp" else local.COMPATIBLE_SCHEMA
        contract = local.load_contract(Path(entry["contract"]), schema=schema)
    except (OSError, ValueError, local.ContractMismatch) as exc:
        raise Refused("local model contract is unreadable or invalid") from exc
    if canonical_sha256(contract) != entry["contract_sha256"]:
        raise Refused("local model contract changed")
    return contract


# --------------------------------------------------------------------------- entry point
def generate(flow: str, role: str, input_payload: dict, *, config: dict | None = None,
             run: Runner = _run, cancel: threading.Event | None = None,
             expected_identity: dict | None = None) -> Result:
    """One tool-free call for ``flow`` in ``role``. Raises a ``ConnectorError`` on any refusal."""
    config = config or load_config()
    entry = flow_backend(flow, config)
    text = instructions(role)
    receipt = {"schema": RECEIPT_SCHEMA, "flow": flow, "role": role, "backend": entry["backend"],
               "config_sha256": canonical_sha256(entry), "instructions_sha256": canonical_sha256(text),
               "answered": None, "started_at": datetime.now(timezone.utc).isoformat()}
    clock = time.monotonic()
    try:
        input_json = _input_json(input_payload)
        receipt["input_sha256"] = canonical_sha256(input_json)
        receipt["pinned"] = _pinned(entry)
        if expected_identity is not None and _role_identity(role, entry["backend"], receipt["pinned"]) != expected_identity:
            raise Refused("selected provider differs from the registered identity")
        if cancel is not None and cancel.is_set():
            raise base.ConnectorError("cancelled")
        if entry["backend"] == "openai_local":
            output_text = _openai_local(entry, text, input_json, receipt, cancel)
        else:
            output_text = BACKENDS[entry["backend"]](entry, text, input_json, receipt, run)
        result = Result(output=model_output.validate(output_text, role), receipt=receipt)
        receipt["output"] = result.output
        receipt["response_text"] = output_text
        receipt.update(status="completed", reason="")
        return result
    except (OSError, ValueError, TypeError, KeyError) as exc:
        receipt.update(status="no_reply", reason="malformed provider record or unavailable artifact")
        error = base.ConnectorError(receipt["reason"])
        error.receipt = receipt
        raise error from exc
    except base.ConnectorError as exc:
        status = ("refused" if isinstance(exc, base.TransportIdentityError)
                  else "invalid_output" if isinstance(exc, base.ModelOutputError) else "no_reply")
        receipt.update(status=status, reason=str(exc))
        exc.receipt = receipt
        raise
    finally:
        receipt["seconds"] = round(time.monotonic() - clock, 3)
        receipt["record_sha256"] = canonical_sha256(receipt)
        if config.get("receipts"):
            with advisory_file_lock(config["receipts"] + ".lock"):
                jsonl.append(Path(config["receipts"]), receipt, private=True)


def replay(record: dict, flow: str, role: str, payload: dict, *, identity: dict,
           record_sha256: str | None = None) -> Result:
    """Verify a privately retained response against the expected call. No config or transport I/O."""
    pinned = {key: identity.get(key) for key in ("provider", "model", "revision")}
    if (record.get("schema") != RECEIPT_SCHEMA or record.get("status") != "completed"
            or record_sha256 is not None and record.get("record_sha256") != record_sha256
            or record.get("record_sha256") != canonical_sha256({k: v for k, v in record.items()
                                                                if k != "record_sha256"})
            or record.get("flow") != flow or record.get("role") != role
            or record.get("input_sha256") != canonical_sha256(_input_json(payload))
            or record.get("instructions_sha256") != canonical_sha256(instructions(role))
            or record.get("backend") != identity.get("transport") or not all(pinned.values())
            or record.get("answered") != pinned or not isinstance(record.get("output"), dict)
            or not isinstance(record.get("pinned"), dict)
            or identity != _role_identity(role, record["backend"], record["pinned"])):
        raise Refused("recorded response does not match the expected call")
    output = model_output.validate(record.get("response_text"), role)
    if output != record["output"]:
        raise Refused("recorded response differs from the decoded output")
    return Result(output, record)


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


def _env(extra: Mapping[str, str] | None = None) -> tuple[dict, list[str]]:
    removed = sorted(key for key in os.environ if key.upper().startswith(REROUTING_ENV_PREFIXES))
    allowed = {"HOME", "PATH", "LANG", "LC_ALL", "USER", "LOGNAME", "TMPDIR", "XDG_RUNTIME_DIR",
               "DBUS_SESSION_BUS_ADDRESS"}
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    return {**env, **(extra or {})}, removed


def _version(entry: dict, run: Runner, env: Mapping[str, str], receipt: dict) -> None:
    code, out = run([entry["binary"], "--version"], b"", VERSION_TIMEOUT_SECONDS, env, None)
    lines = out.decode("utf-8", "replace").strip().splitlines()
    version = lines[0] if code == 0 and lines else None
    receipt.setdefault("reported", {})["runtime"] = version
    if "runtime" in entry and version != entry["runtime"]:
        raise Refused(f"{entry['backend']} runtime {version!r} is not the pinned {entry['runtime']!r}")


# --------------------------------------------------------------------------- backends
def _tokens(value, *names):
    if not isinstance(value, dict) or any(type(value.get(k)) is not int or value[k] < 0 for k in names):
        raise base.ConnectorError("provider token accounting is invalid")


def _cost(entry, usage, cached):
    if type(cached) is not int or not 0 <= cached <= usage["input_tokens"]:
        raise base.ConnectorError("invalid cached token count")
    if prices := entry.get("usd_per_million"):
        cost = ((usage["input_tokens"] - cached) * prices["input"] + cached * prices["cached_input"]
                + usage["output_tokens"] * prices["output"]) / 1_000_000
        return {"basis": "configured_token_rates", "usd": cost}
    return {"basis": "subscription_not_reported", "usd": None}


def _responses_post(payload, timeout):
    """The public Responses endpoint only. No inherited proxy, redirects or CLI settings."""
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise base.ConnectorError("the explicitly configured Responses provider is not signed in")
    budget = local.CallBudget(timeout, None)
    conn = http.client.HTTPSConnection("api.openai.com", timeout=budget.remaining())
    try:
        conn.connect()
        with budget.interruptible(conn.sock):
            conn.request("POST", "/v1/responses", json.dumps(payload).encode(),
                         {"Content-Type": "application/json", "Authorization": "Bearer " + key})
            with conn.getresponse() as response:
                return base._read_json_response(response, label="Responses API")
    except (OSError, http.client.HTTPException, local.NoReply) as exc:
        raise base.ConnectorError("Responses transport unavailable") from exc
    finally:
        conn.close()


def _codex_responses(entry, text, input_json, receipt, run):
    payload = {"model": entry["model"], "input": input_json, "instructions": text, "stream": False,
               "store": False, "tools": [], "tool_choice": "none", "max_output_tokens": MAX_OUTPUT_TOKENS,
               "reasoning": {"effort": entry["effort"]}}
    receipt["request_sha256"] = canonical_sha256(payload)
    reply = _responses_post(payload, entry["timeout_seconds"])
    receipt.update(response_sha256=canonical_sha256(reply), response_id=reply.get("id"),
                   reported={"model": reply.get("model")}, usage=reply.get("usage"))
    if reply.get("model") != entry["model"]:
        raise Refused("Responses API answered with another model snapshot")
    receipt["answered"] = {"provider": "openai", "model": reply["model"], "revision": reply["model"]}
    if not isinstance(reply.get("id"), str) or not reply["id"]:
        raise base.ConnectorError("Responses API did not identify the reply")
    usage = receipt["usage"]
    _tokens(usage, "input_tokens", "output_tokens", "total_tokens")
    details = usage.get("input_tokens_details") or {}
    if (usage["total_tokens"] != usage["input_tokens"] + usage["output_tokens"]
            or not isinstance(details, dict) or details.get("cache_write_tokens", 0)):
        raise base.ConnectorError("unrecognized Responses API billing breakdown")
    receipt["cost"] = _cost(entry, usage, details.get("cached_tokens", 0))
    return base._output_text(reply, expected_model=entry["model"])


def claude_code_args(entry: dict, text: str) -> list[str]:
    """Headless, no selected tools or custom MCP config; managed policy and its hooks still apply."""
    return [entry.get("binary", "claude"), "-p", "--output-format", "json",
            "--model", entry.get("request_model", entry["model"]), "--effort", entry["effort"],
            "--system-prompt", text, "--tools", "", "--strict-mcp-config", "--setting-sources", "",
            "--permission-prompts", "none", "--disable-slash-commands", "--no-session-persistence", "--safe-mode"]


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
    if code or reply.get("type") != "result" or reply.get("is_error") is not False or reply.get("subtype") != "success":
        raise base.ConnectorError("claude_code returned no successful result")
    _tokens(receipt["usage"], "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    cost = reply.get("total_cost_usd")
    if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
        raise base.ConnectorError("provider cost accounting is invalid")
    receipt["cost"] = {"usd": cost, "basis": "provider_reported"}
    if not isinstance(models, dict) or set(models) != {entry["model"]}:
        raise Refused(f"claude_code reported models {sorted(models or {})}, not {entry['model']!r}")
    model, = models
    receipt["answered"] = {"provider": "anthropic", "model": model, "revision": model}
    if reply.get("num_turns") != 1 or reply.get("permission_denials"):
        raise Refused("claude_code took more than one turn or asked for a tool")
    return reply.get("result")


_CODEX_DISABLED_FEATURES = ("shell_tool", "unified_exec", "apps")


def _codex_disables() -> list[str]:
    return [arg for feature in _CODEX_DISABLED_FEATURES for arg in ("--disable", feature)]


def codex_cli_args(entry: dict, workdir: Path) -> list[str]:
    """``codex exec`` reading the prompt from stdin, read-only, never asking, user config ignored."""
    return [entry.get("binary", "codex"), "exec", "--json", "--model", entry["model"],
            "-c", f'model_reasoning_effort="{entry["effort"]}"', "-c", 'approval_policy="never"',
            *_codex_disables(),
            "-c", 'web_search="disabled"',
            "--sandbox", "read-only", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
            "--cd", str(workdir), "-"]


CODEX_ALLOWED_ITEMS = {"agent_message", "reasoning"}


def _require_codex_disables(binary, run, env, workdir):
    # exec ignores user config, but the feature inspector has no equivalent flag.
    # Give the inspector an empty home and no prompt or session credentials.
    with tempfile.TemporaryDirectory(prefix="model-check-") as empty:
        code, output = run([binary, "features", "list", *_codex_disables()], b"",
                           VERSION_TIMEOUT_SECONDS, {**env, "HOME": empty, "CODEX_HOME": empty}, workdir)
    rows = [row.split() for row in output.decode("utf-8", "replace").splitlines()]
    for feature in _CODEX_DISABLED_FEATURES:
        if code or [row[-1] for row in rows if row[:1] == [feature]] != ["false"]:
            raise Refused("codex_cli could not confirm disabled features: " + feature)


def _codex_cli(entry: dict, text: str, input_json: str, receipt: dict, run: Runner) -> str:
    entry = {"binary": "codex", "model_provider": "openai", **entry}
    home = Path(entry.get("codex_home") or os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    env, removed = _env({"CODEX_HOME": str(home)})
    receipt["env_removed"] = removed
    _version(entry, run, env, receipt)
    prompt = f"{text}\n\nInput JSON:\n{input_json}\n"
    with tempfile.TemporaryDirectory(prefix="model-call-") as empty:
        _require_codex_disables(entry["binary"], run, env, Path(empty))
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
    if code or not isinstance(thread, str) or not re.fullmatch(r"[0-9a-f-]{36}", thread) or len(done) != 1 \
            or any(item.get("type") in {"error", "turn.failed"} for item in events):
        raise base.ConnectorError(f"codex_cli exited {code} without one completed turn")
    _tokens(receipt["usage"], "input_tokens", "output_tokens")
    receipt["cost"] = _cost(entry, receipt["usage"], receipt["usage"].get("cached_input_tokens", 0))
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
    if found[0].stat().st_size > MAX_STDOUT_BYTES:
        raise Refused("codex_cli session record exceeds the size limit")
    rows = [loads_object(line) for line in found[0].read_text().splitlines() if line.strip()]
    meta = next((row.get("payload") or {} for row in rows if row.get("type") == "session_meta"), {})
    turns = [row.get("payload") or {} for row in rows if row.get("type") == "turn_context"]
    seen = {"model": sorted({turn.get("model") for turn in turns}),
            "effort": sorted({turn.get("effort") for turn in turns}),
            "sandbox": sorted({(turn.get("sandbox_policy") or {}).get("type") for turn in turns}),
            "approval": sorted({turn.get("approval_policy") for turn in turns}),
            "model_provider": meta.get("model_provider"), "cli_version": meta.get("cli_version")}
    receipt["reported"].update(seen)
    # A turn context records the request, not which model ultimately served it.
    answered = [row["payload"].get("response", {}).get("model") for row in rows
                if row.get("type") == "event_msg" and row.get("payload", {}).get("type") == "response.completed"]
    if meta.get("id") != thread or answered != [entry["model"]]:
        raise Refused("codex_cli did not record the pinned upstream response snapshot")
    if seen["model"] != [entry["model"]] or seen["effort"] != [entry["effort"]]:
        raise Refused(f"codex_cli ran {seen['model']} at {seen['effort']}, not {entry['model']!r} "
                      f"at {entry['effort']!r}")
    if seen["sandbox"] != ["read-only"] or seen["approval"] != ["never"] \
            or seen["model_provider"] != entry["model_provider"]:
        raise Refused("codex_cli sandbox, approval policy or model provider differs from the pin")
    receipt["answered"] = {"provider": seen["model_provider"], "model": answered[0], "revision": answered[0]}


def _openai_local(entry, text, input_json, receipt, cancel):
    contract = _contract(entry)
    budget = local.CallBudget(contract["timeout_seconds"], cancel)
    interface = entry.get("interface", "llama_cpp")
    hashes = Path(entry["hashes"])
    prompt = text.encode()
    weights = [Path(entry["weights_dir"]) / row["file"] for row in contract["weights"]]
    receipt.update(seed=contract["seed"], attempts=[], usage={"input_tokens": 0, "output_tokens": 0},
                   cost={"basis": "local_no_api_charge", "usd": 0})
    try:
        server = local.LocalServer(entry["server"], budget=budget)
        with budget.slot(hashes.with_suffix(".inference.lock")):
            request = local.chat_request(contract, prompt, input_json)
            schema = model_output.SCHEMAS[receipt["role"]].json_schema()
            request["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "decision", "strict": True, "schema": schema}}
            repaired = False
            for index in range(3):
                receipt["answered"] = None
                attempt = {"request_sha256": canonical_sha256(request)}
                receipt["attempts"].append(attempt)
                receipt["request_sha256"] = attempt["request_sha256"]
                try:
                    receipt["weights"] = local.verify_chat_server(
                        server, contract, weights, hashes, prompt, interface)
                    local.check_context(server, contract, request, interface)
                    reply = server.call("POST", "/v1/chat/completions", request, budget.remaining())
                    attempt["response_sha256"] = receipt["response_sha256"] = canonical_sha256(reply)
                    content = _local_content(reply, contract, receipt, attempt, interface)
                    # Recheck the served weights and build across the entire response.
                    try:
                        local.verify_chat_server(server, contract, weights, hashes, prompt, interface)
                    except local.NoReply as exc:
                        raise Refused(f"local identity after reply was not verified: {exc}") from exc
                    receipt["answered"] = attempt["answered"] = {
                        "provider": "openai_local", "model": reply["model"],
                        "revision": canonical_sha256(contract["weights"])}
                    try:
                        model_output.validate(content, receipt["role"])
                    except base.ModelOutputError:
                        attempt["status"] = "invalid_output"
                        if repaired or index == 2:
                            raise
                        repaired = True
                        request["messages"] += [{"role": "assistant", "content": content},
                                                {"role": "user", "content": "Return one JSON object matching the schema."}]
                        continue
                    budget.remaining()
                    attempt["status"] = "completed"
                    return content
                except local.NoReply as exc:
                    attempt["status"] = str(exc)
                    if index == 2 or str(exc) not in {"http_429", "http_500", "http_502", "http_503",
                                                       "http_504", "truncated_http_body", "connection_failed",
                                                       "malformed_http_body"}:
                        raise
                    budget.wait(0.05 * 2**index)
    except local.ContractMismatch as exc:
        raise Refused(f"openai_local: {exc}") from exc
    except local.NoReply as exc:
        raise base.ConnectorError(f"openai_local: {exc}") from exc
    raise base.ConnectorError("local attempt limit reached")


def _local_content(reply, contract, receipt, attempt, interface):
    receipt["reported"] = {"model": reply.get("model"), "runtime": reply.get("system_fingerprint")}
    receipt["response_id"] = reply.get("id")
    runtime = reply.get("system_fingerprint")
    if ((interface != "vllm" or runtime is not None) and runtime != contract["runtime"]
            or reply.get("model") != contract["model"]):
        raise Refused("openai_local reply came from another model or runtime build")
    if interface == "vllm" and runtime is None:
        receipt["reported"].update(runtime=contract["runtime"], runtime_source="/version")
    if not isinstance(receipt["response_id"], str) or not receipt["response_id"]:
        raise base.ConnectorError("local response identifier is missing")
    usage = reply.get("usage")
    _tokens(usage, "prompt_tokens", "completion_tokens")
    attempt["usage"] = {"input_tokens": usage["prompt_tokens"], "output_tokens": usage["completion_tokens"]}
    for key, value in attempt["usage"].items():
        receipt["usage"][key] += value
    if (usage["prompt_tokens"] + contract["max_output_tokens"] > contract["context_tokens"]
            or usage["completion_tokens"] > contract["max_output_tokens"]):
        raise Refused("local reply exceeds the pinned context or output limit")
    try:
        choice, = reply["choices"]
        content, finish = choice["message"]["content"], choice["finish_reason"]
    except (KeyError, TypeError, ValueError) as exc:
        raise base.ConnectorError("openai_local reply is malformed") from exc
    if choice["message"].get("tool_calls") or choice["message"].get("function_call"):
        raise Refused("openai_local reply asked for a tool")
    if finish != "stop":
        raise base.ModelOutputError(f"openai_local reply ended with {finish!r}")
    if not isinstance(content, str):
        raise base.ModelOutputError("local message is not text")
    return content


BACKENDS = {"claude_code": _claude_code, "codex_cli": _codex_cli, "codex_responses": _codex_responses}

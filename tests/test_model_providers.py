"""Provider fakes and installed CLI option checks: no model call, sign-in or subscription."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from engine.lib import jsonl
from engine.lib.provenance import canonical_sha256
from server import agent_model_client as base
from server import local_model_client as local
from server import model_providers as mp

OUTPUT = {"schema_version": 1, "assessments": []}
THREAD = "01a2a40f-fb46-7993-a278-cfe44d498d9c"


def config(tmp_path: Path, **flow) -> dict:
    path = tmp_path / "providers.json"
    path.write_text(json.dumps({"schema": mp.SCHEMA, "receipts": str(tmp_path / "receipts.jsonl"),
                                "flows": {"p15_scoring": flow}}))
    return mp.load_config(path)


def receipts(tmp_path: Path) -> list[dict]:
    return jsonl.read(tmp_path / "receipts.jsonl")


class FakeRunner:
    """Answers ``--version`` and one model call; records every argv, stdin and environment."""

    def __init__(self, reply: bytes, version: bytes = b"1.0.0\n", on_call=None):
        self.reply, self.version, self.on_call, self.calls = reply, version, on_call, []

    def __call__(self, args, stdin, timeout, env, cwd):
        self.calls.append({"args": args, "stdin": stdin, "env": dict(env), "cwd": cwd})
        if args[1:] == ["--version"]:
            return 0, self.version
        if args[1:3] == ["features", "list"]:
            return 0, b"shell_tool stable false\nunified_exec stable false\napps stable false\n"
        if self.on_call:
            self.on_call(args, env)
        return 0, self.reply


# --------------------------------------------------------------------------- config
def test_no_config_disables_generation_without_network(monkeypatch):
    monkeypatch.delenv(mp.CONFIG_ENV, raising=False)
    assert mp.flow_backend("anything") == {"backend": "disabled"}
    with pytest.raises(base.ConnectorError, match="disabled"):
        mp.generate("p15_scoring", "p15_scoring", {})


def test_legacy_proxy_transport_name_reads_as_the_proxy(tmp_path):
    loaded = config(tmp_path, backend=base.identity()["transport"])
    assert mp.flow_backend("p15_scoring", loaded) == {"backend": "openai_proxy"}


@pytest.mark.parametrize("entry", [
    {"backend": "nope"},
    {"backend": "claude_code", "model": "m", "effort": "high"},                       # no timeout
    {"backend": "claude_code", "model": "m", "effort": "turbo", "timeout_seconds": 5},
    {"backend": "codex_cli", "model": "", "effort": "high", "timeout_seconds": 5},
    {"backend": "codex_cli", "model": "m", "effort": "high", "timeout_seconds": 5, "tools": "shell"},
    {"backend": "openai_proxy", "model": "other"},
])
def test_invalid_backend_entries_are_refused(tmp_path, entry):
    with pytest.raises(base.ConnectorError):
        config(tmp_path, **entry)


def test_trade_tool_role_is_not_served_by_any_backend(tmp_path):
    loaded = config(tmp_path, **CLAUDE)
    with pytest.raises(base.ConnectorError, match="tool-free"):
        mp.generate("p15_scoring", "trade_tool", {}, config=loaded, run=FakeRunner(b""))


# --------------------------------------------------------------------------- proxy
def test_proxy_without_a_model_revision_refuses_before_a_billable_call(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(base, "generate_p15_scoring_json",
                        lambda payload, connection_factory: seen.append(payload))
    loaded = config(tmp_path, backend="openai_proxy")
    with pytest.raises(mp.Refused, match="revision"):
        mp.generate("p15_scoring", "p15_scoring", {"x": 1}, config=loaded)
    assert seen == []
    receipt, = receipts(tmp_path)
    assert receipt["status"] == "refused"


def test_proxy_identity_refusal_is_receipted_and_reraised(tmp_path, monkeypatch):
    def drifted(payload, connection_factory):
        raise base.TransportIdentityError("configured model catalog entry has drifted")
    monkeypatch.setattr(base, "generate_p15_scoring_json", drifted)
    with pytest.raises(base.TransportIdentityError) as caught:
        mp.generate("p15_scoring", "p15_scoring", {}, config=config(tmp_path, backend="openai_proxy"))
    assert caught.value.receipt["status"] == "refused"
    assert "revision" in receipts(tmp_path)[0]["reason"]


# --------------------------------------------------------------------------- claude code
CLAUDE = {"backend": "claude_code", "model": "claude-test-20261201", "effort": "high", "timeout_seconds": 30,
          "runtime": "2.0.0 (Claude Code)"}


def claude_reply(**changes) -> bytes:
    reply = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
             "result": json.dumps(OUTPUT), "session_id": "sess-1", "permission_denials": [],
             "modelUsage": {CLAUDE["model"]: {"inputTokens": 10, "outputTokens": 5}},
             "usage": {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 700,
                       "cache_read_input_tokens": 300}, "total_cost_usd": 0.0123}
    return json.dumps({**reply, **changes}).encode()


def test_installed_claude_help_advertises_gateway_arguments(tmp_path):
    binary = shutil.which("claude")
    if not binary:
        pytest.skip("Claude CLI not installed")
    env = {
        "PATH": os.defpath, "HOME": str(tmp_path), "TMPDIR": str(tmp_path), "LANG": "C",
        "CLAUDE_CONFIG_DIR": str(tmp_path / "settings"), "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
    }
    # Help can accept unknown trailing flags. Compare the declarations themselves,
    # not just the exit code of an invocation that includes --help.
    help_text = subprocess.run([binary, "--help"], cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, check=True, timeout=15).stdout
    declared = {
        flag for group in re.findall(r"^  (-{1,2}[\w-]+(?:, -{1,2}[\w-]+)*)", help_text, re.M)
        for flag in group.split(", ")
    }
    args = mp.claude_code_args(CLAUDE, "fixture")
    assert {arg for arg in args[1:] if arg.startswith("-")} | {"--version"} <= declared


def test_claude_code_call_is_headless_tool_free_and_receipted(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:1")
    run = FakeRunner(claude_reply(), b"2.0.0 (Claude Code)\n")
    result = mp.generate("p15_scoring", "p15_scoring", {"b": 2, "a": 1}, config=config(tmp_path, **CLAUDE),
                         run=run)
    assert result.output == OUTPUT
    call = run.calls[1]
    args = call["args"]
    assert args[:4] == ["claude", "-p", "--output-format", "json"]
    assert args[args.index("--model") + 1] == CLAUDE["model"] and args[args.index("--tools") + 1] == ""
    assert args[args.index("--system-prompt") + 1] == base.P15_SCORING_INSTRUCTIONS
    assert {"--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands"} <= set(args)
    assert call["stdin"] == b'{"a":1,"b":2}' and "ANTHROPIC_BASE_URL" not in call["env"]
    receipt, = receipts(tmp_path)
    assert receipt["reported"]["model"] == [CLAUDE["model"]] and "ANTHROPIC_BASE_URL" in receipt["env_removed"]
    assert receipt["reported"]["runtime"] == "2.0.0 (Claude Code)" and receipt["status"] == "completed"
    assert receipt["response_sha256"] == canonical_sha256(claude_reply().decode())
    assert receipt["usage"] == {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 700,
                                "cache_read_input_tokens": 300, "reported_cost_usd": 0.0123}


@pytest.mark.parametrize("reply,version", [
    (claude_reply(modelUsage={"claude-other": {}}), b"2.0.0 (Claude Code)"),
    (claude_reply(modelUsage={"claude-test-1": {}, "claude-small": {}}), b"2.0.0 (Claude Code)"),
    (claude_reply(num_turns=2), b"2.0.0 (Claude Code)"),
    (claude_reply(permission_denials=[{"tool_name": "Bash"}]), b"2.0.0 (Claude Code)"),
    (claude_reply(), b"2.1.0 (Claude Code)"),
])
def test_claude_code_refuses_another_model_runtime_or_tool_use(tmp_path, reply, version):
    with pytest.raises(mp.Refused):
        mp.generate("p15_scoring", "p15_scoring", {}, config=config(tmp_path, **CLAUDE),
                    run=FakeRunner(reply, version))
    assert receipts(tmp_path)[0]["status"] == "refused"


@pytest.mark.parametrize("reply,error,status", [
    (claude_reply(is_error=True, result="Not logged in"), base.ConnectorError, "no_reply"),
    (b"not json", base.ConnectorError, "no_reply"),
    (claude_reply(result="```json\n{}\n```"), base.ModelOutputError, "invalid_output"),
    (claude_reply(result="[1]"), base.ModelOutputError, "invalid_output"),
])
def test_claude_code_errors_and_non_json_output_fail_closed(tmp_path, reply, error, status):
    with pytest.raises(error):
        mp.generate("p15_scoring", "p15_scoring", {}, config=config(tmp_path, **CLAUDE),
                    run=FakeRunner(reply, b"2.0.0 (Claude Code)"))
    assert receipts(tmp_path)[0]["status"] == status


# --------------------------------------------------------------------------- codex
def codex_entry(tmp_path: Path) -> dict:
    return {"backend": "codex_cli", "model": "gpt-test-2026-12-01", "effort": "high", "timeout_seconds": 30,
            "codex_home": str(tmp_path / "codex"), "runtime": "codex-cli 1.0.0"}


def codex_events(*items, done=True) -> bytes:
    events = [{"type": "thread.started", "thread_id": THREAD}, {"type": "turn.started"}]
    events += [{"type": "item.completed", "item": item} for item in items]
    events += [{"type": "turn.completed", "usage": {"input_tokens": 9, "output_tokens": 3}}] if done else [
        {"type": "turn.failed", "error": {"message": "401"}}]
    return "".join(json.dumps(event) + "\n" for event in events).encode()


MESSAGE = {"id": "item_1", "type": "agent_message", "text": json.dumps(OUTPUT)}


def session_writer(model="gpt-test-2026-12-01", effort="high", sandbox="read-only", provider="openai",
                   answered="gpt-test-2026-12-01"):
    def write(args, env):
        folder = Path(env["CODEX_HOME"]) / "sessions" / "2026" / "12" / "23"
        folder.mkdir(parents=True)
        rows = [{"type": "session_meta", "payload": {"id": THREAD, "model_provider": provider, "cli_version": "1.0.0"}},
                {"type": "turn_context", "payload": {"model": model, "effort": effort, "approval_policy": "never",
                                                     "sandbox_policy": {"type": sandbox}}}]
        if answered:
            rows.append({"type": "event_msg", "payload": {"type": "response.completed",
                                                         "response": {"model": answered}}})
        (folder / f"rollout-2026-12-23T18-00-40-{THREAD}.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows))
    return write


def test_installed_codex_exec_help_advertises_gateway_arguments(tmp_path):
    binary = shutil.which("codex")
    if not binary:
        pytest.skip("Codex CLI not installed")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path),
           "TMPDIR": str(tmp_path), "LANG": "C"}
    args = mp.codex_cli_args({**codex_entry(tmp_path), "binary": binary}, tmp_path)
    help_text = subprocess.run([binary, "exec", "--help"], cwd=tmp_path, env=env,
                               capture_output=True, text=True, stdin=subprocess.DEVNULL,
                               check=True, timeout=15).stdout
    declared = {flag for group in re.findall(r"^\s*(-{1,2}[\w-]+(?:, -{1,2}[\w-]+)*)",
                                              help_text, re.M) for flag in group.split(", ")}
    assert {arg for arg in args[2:] if arg.startswith("-") and arg != "-"} | {"--version"} <= declared
    assert "read-only" in help_text and "stdin" in help_text


def test_codex_call_is_read_only_and_reads_identity_from_the_session(tmp_path):
    run = FakeRunner(codex_events({"id": "r", "type": "reasoning", "text": "…"}, MESSAGE),
                     b"codex-cli 1.0.0\n", session_writer())
    result = mp.generate("p15_scoring", "p15_scoring", {"a": 1}, config=config(tmp_path, **codex_entry(tmp_path)),
                         run=run)
    assert result.output == OUTPUT
    assert run.calls[1]["args"][1:3] == ["features", "list"]
    args = run.calls[2]["args"]
    assert args[:3] == ["codex", "exec", "--json"] and args[-1] == "-"
    assert args[args.index("--sandbox") + 1] == "read-only" and 'approval_policy="never"' in args
    assert 'model_reasoning_effort="high"' in args and "--ignore-user-config" in args
    assert Path(args[args.index("--cd") + 1]) == run.calls[2]["cwd"]
    assert run.calls[2]["stdin"].decode().startswith(base.P15_SCORING_INSTRUCTIONS)
    receipt, = receipts(tmp_path)
    assert receipt["reported"]["model"] == ["gpt-test-2026-12-01"] and receipt["reported"]["effort"] == ["high"]
    assert receipt["response_id"] == THREAD and receipt["usage"]["output_tokens"] == 3


@pytest.mark.parametrize("listing", [
    b"shell_tool stable false\nunified_exec stable true\napps stable false\n",
    b"shell_tool stable false\napps stable false\n",
    b"shell_tool stable false\nunified_exec stable false\napps stable false\napps stable true\n",
])
def test_codex_refuses_unconfirmed_disables_before_sending_prompt(tmp_path, listing):
    entry = codex_entry(tmp_path)

    def controls_only(args, stdin, _timeout, env, _cwd):
        if args[1:] == ["--version"]:
            return 0, entry["runtime"].encode()
        assert args[1:3] == ["features", "list"], "model invocation attempted"
        assert stdin == b"" and not list(Path(env["CODEX_HOME"]).glob("config.toml"))
        return 0, listing

    with pytest.raises(mp.Refused, match="disabled features"):
        mp.generate("p15_scoring", "p15_scoring", {}, run=controls_only,
                    config=config(tmp_path, **entry))


@pytest.mark.parametrize("events,writer", [
    (codex_events(MESSAGE), session_writer(model="gpt-other")),
    (codex_events(MESSAGE), session_writer(effort="low")),
    (codex_events(MESSAGE), session_writer(sandbox="danger-full-access")),
    (codex_events(MESSAGE), session_writer(provider="other")),
    (codex_events(MESSAGE), session_writer(answered=None)),
    (codex_events(MESSAGE), session_writer(answered="other-2026-12-01")),
    (codex_events(MESSAGE), None),                                                    # no session record
    (codex_events({"id": "c", "type": "command_execution", "command": "ls"}, MESSAGE), session_writer()),
    (codex_events({"id": "w", "type": "web_search"}, MESSAGE), session_writer()),
])
def test_codex_refuses_another_identity_or_any_tool_use(tmp_path, events, writer):
    with pytest.raises(mp.Refused):
        mp.generate("p15_scoring", "p15_scoring", {}, config=config(tmp_path, **codex_entry(tmp_path)),
                    run=FakeRunner(events, b"codex-cli 1.0.0", writer))
    assert receipts(tmp_path)[0]["status"] == "refused"


def test_codex_failed_turn_and_two_messages_fail_closed(tmp_path):
    loaded = config(tmp_path, **codex_entry(tmp_path))
    with pytest.raises(base.ConnectorError, match="completed turn"):
        mp.generate("p15_scoring", "p15_scoring", {}, config=loaded,
                    run=FakeRunner(codex_events(done=False), b"codex-cli 1.0.0"))
    second = {**MESSAGE, "id": "item_2"}
    with pytest.raises(base.ModelOutputError, match="exactly one message"):
        mp.generate("p15_scoring", "p15_scoring", {}, config=loaded,
                    run=FakeRunner(codex_events(MESSAGE, second), b"codex-cli 1.0.0", session_writer()))


# --------------------------------------------------------------------------- local server
CONTRACT = {
    "schema": local.SCHEMA, "model": "local-test", "weights": [{"file": "w.gguf", "bytes": 1, "sha256": "c" * 64}],
    "runtime": "b1234-abcdef0", "context_tokens": 32_768, "slots": 1, "prompt_sha256": "d" * 64,
    "rendered_probe_sha256": "e" * 64, "reasoning_effort": "low", "temperature": 0, "seed": 1,
    "max_output_tokens": 1_024, "timeout_seconds": 60,
}


def local_entry(tmp_path: Path) -> dict:
    (tmp_path / "contract.json").write_text(json.dumps(CONTRACT))
    return {"backend": "openai_local", "server": "http://127.0.0.1:8080", "contract": str(tmp_path / "contract.json"),
            "weights_dir": str(tmp_path), "hashes": str(tmp_path / "hashes.json"),
            "contract_sha256": canonical_sha256(CONTRACT)}


OUTPUT_TEXT = json.dumps(OUTPUT)


def local_reply(content=OUTPUT_TEXT, **changes) -> dict:
    return {"id": "chatcmpl-1", "model": "local-test", "system_fingerprint": "b1234-abcdef0",
            "usage": {"prompt_tokens": 10, "completion_tokens": 4},
            "choices": [{"finish_reason": "stop", "message": {"content": content}}], **changes}


@pytest.fixture
def local_server(monkeypatch):
    state = {"reply": local_reply(), "checked": [], "requests": []}

    def check(server, contract, weights, hashes, prompt):
        state["checked"].append(prompt)
        if prompt != base.P15_SCORING_INSTRUCTIONS.encode():
            raise local.ContractMismatch("differs from the contract: prompt_sha256")
        return [{"file": "w.gguf", "check": "stat"}]

    monkeypatch.setattr(local, "check_server", check)
    monkeypatch.setattr(local, "check_context", lambda *_: None)
    monkeypatch.setattr(local.LocalServer, "call",
                        lambda self, method, path, body=None, timeout=30: state["requests"].append(body)
                        or state["reply"])
    return state


def test_local_backend_checks_the_contract_and_pins_runtime_and_model(tmp_path, local_server):
    result = mp.generate("p15_scoring", "p15_scoring", {"a": 1}, config=config(tmp_path, **local_entry(tmp_path)))
    assert result.output == OUTPUT and local_server["checked"] == [base.P15_SCORING_INSTRUCTIONS.encode()] * 2
    request, = local_server["requests"]
    assert request["messages"][1]["content"] == '{"a":1}' and request["seed"] == 1
    receipt, = receipts(tmp_path)
    assert receipt["reported"] == {"model": "local-test", "runtime": "b1234-abcdef0"}
    assert receipt["pinned"]["contract_sha256"] == canonical_sha256(CONTRACT)


@pytest.mark.parametrize("reply", [
    local_reply(system_fingerprint="b9999-other"), local_reply(model="other-model"),
    local_reply(choices=[{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [{}]}}]),
])
def test_local_backend_refuses_another_build_model_or_tool_call(tmp_path, local_server, reply):
    local_server["reply"] = reply
    with pytest.raises(mp.Refused):
        mp.generate("p15_scoring", "p15_scoring", {}, config=config(tmp_path, **local_entry(tmp_path)))


def test_local_backend_refuses_a_contract_pinned_to_another_prompt(tmp_path, local_server):
    with pytest.raises(mp.Refused, match="prompt_sha256"):
        mp.generate("p15_scoring", "p15_preopen", {}, config=config(tmp_path, **local_entry(tmp_path)))
    assert local_server["requests"] == []


def test_local_backend_cut_reply_is_invalid_output(tmp_path, local_server):
    local_server["reply"] = local_reply(choices=[{"finish_reason": "length", "message": {"content": "{"}}])
    with pytest.raises(base.ModelOutputError):
        mp.generate("p15_scoring", "p15_scoring", {}, config=config(tmp_path, **local_entry(tmp_path)))


def test_non_proxy_identity_has_no_tools_and_names_its_pins(tmp_path):
    loaded = config(tmp_path, **CLAUDE)
    assert mp.identity("p15_scoring", "p15_scoring", loaded) == {
        "schema_version": 1, "transport": "claude_code", "model": CLAUDE["model"], "effort": "high",
        "provider": "anthropic", "revision": CLAUDE["model"],
        "runtime": "2.0.0 (Claude Code)", "instructions_sha256": canonical_sha256(base.P15_SCORING_INSTRUCTIONS),
        "toolset_sha256": canonical_sha256([]), "tools": "none", "execution_authority": "none"}


def test_alias_is_not_a_model_revision(tmp_path):
    with pytest.raises(base.ConnectorError, match="snapshot"):
        config(tmp_path, **{**CLAUDE, "model": "latest"})


def test_receipt_replays_only_the_exact_call_offline(tmp_path):
    loaded = config(tmp_path, **CLAUDE)
    result = mp.generate("p15_scoring", "p15_scoring", {}, config=loaded,
                         run=FakeRunner(claude_reply(), CLAUDE["runtime"].encode()))
    row, = receipts(tmp_path)
    identity = mp.identity("p15_scoring", "p15_scoring", loaded)
    assert stat.S_IMODE((tmp_path / "receipts.jsonl").stat().st_mode) == 0o600
    assert row["answered"] == {"provider": "anthropic", "model": CLAUDE["model"], "revision": CLAUDE["model"]}
    assert mp.replay(row, "p15_scoring", "p15_scoring", {}, identity=identity).output == result.output
    with pytest.raises(mp.Refused):
        mp.replay(row, "p15_scoring", "p15_scoring", {}, identity={**identity, "tools": "other"})
    for payload, changed in [({"x": 1}, row), ({}, {**row, "output": {"wrong": True}}),
                             ({}, {**row, "answered": {**row["answered"], "revision": "x"}})]:
        with pytest.raises(mp.Refused):
            mp.replay(changed, "p15_scoring", "p15_scoring", payload, identity=identity)


@pytest.mark.parametrize("changes", [{"usage": {}}, {"total_cost_usd": -1}])
def test_bad_accounting_is_not_accepted(tmp_path, changes):
    with pytest.raises(base.ConnectorError):
        mp.generate("p15_scoring", "p15_scoring", {}, config=config(tmp_path, **CLAUDE),
                    run=FakeRunner(claude_reply(**changes), CLAUDE["runtime"].encode()))


def test_snapshot_api_uses_answer_not_request_and_prices_cached_input(tmp_path, monkeypatch):
    entry = {"backend": "codex_responses", "model": "codex-test-2026-12-01", "effort": "high",
             "timeout_seconds": 30, "usd_per_million": {"input": 2, "cached_input": 1, "output": 5}}
    cfg = config(tmp_path, **entry)
    reply = {"id": "resp_fixture", "model": entry["model"], "status": "completed",
             "output": [{"type": "message", "role": "assistant",
                         "content": [{"type": "output_text", "text": json.dumps(OUTPUT)}]}],
             "usage": {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 40},
                       "output_tokens": 20, "total_tokens": 120}}
    sent = []
    monkeypatch.setattr(mp, "_responses_post", lambda payload, timeout: sent.append(payload) or reply)
    row = mp.generate("p15_scoring", "p15_scoring", {}, config=cfg).receipt
    assert sent[0]["tools"] == [] and sent[0]["store"] is False
    assert row["answered"] == {"provider": "openai", "model": entry["model"], "revision": entry["model"]}
    assert row["cost"] == {"basis": "configured_token_rates", "usd": pytest.approx(0.00026)}
    reply["model"] = "codex-other-2026-12-01"
    with pytest.raises(mp.Refused):
        mp.generate("p15_scoring", "p15_scoring", {}, config=cfg)


def test_cli_nonzero_exit_cannot_complete_a_receipt(tmp_path):
    fake = FakeRunner(claude_reply(), CLAUDE["runtime"].encode())

    def run(args, *rest):
        status, out = fake(args, *rest)
        return (status if args[1] == "--version" else 1), out

    with pytest.raises(base.ConnectorError):
        mp.generate("p15_scoring", "p15_scoring", {}, config=config(tmp_path, **CLAUDE), run=run)


def test_unknown_local_address_is_a_connector_refusal(tmp_path):
    entry = local_entry(tmp_path)
    with pytest.raises(base.ConnectorError):
        config(tmp_path, **{**entry, "server": "http://192.0.2.1:9000"})


def test_cli_stops_on_output_limit_before_waiting_for_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(mp, "MAX_STDOUT_BYTES", 1024)
    program = "import os,time; os.write(1,b'x'*2048); time.sleep(5)"
    with pytest.raises(base.ConnectorError, match="size limit"):
        mp._run([sys.executable, "-c", program], b"", 1, {}, tmp_path)


@pytest.mark.parametrize("model, fixed", [
    ("claude-opus-5-6", True), ("claude-sonnet-5", True), ("claude-sonnet-4-6", True),
    ("claude-haiku-4-5-20251001", True), ("claude-haiku-4-5", False), ("claude-opus-4", False),
    ("claude-3-5-sonnet-latest", False), ("claude-opus-latest", False), ("opus", False),
])
def test_dateless_claude_ids_are_snapshots_only_from_generation_4_6(model, fixed):
    route = {**CLAUDE, "model": model}
    if fixed:
        assert mp.backend_config(route)["model"] == model
    else:
        with pytest.raises(mp.Refused, match="not an alias"):
            mp.backend_config(route)

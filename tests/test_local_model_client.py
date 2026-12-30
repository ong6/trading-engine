"""The pinned local model client against a stub loopback server."""
from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import signal
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from engine.lib import jsonl
from server import local_model_client as lmc

RUNTIME = "b1234-abcdef0"


def reply(content="57", finish="stop", used=900, written=40, **extra):
    return {"system_fingerprint": RUNTIME, "model": "stub", "timings": {"prompt_ms": 5.0},
            "usage": {"prompt_tokens": used, "completion_tokens": written},
            "choices": [{"finish_reason": finish, "message": {"content": content, "reasoning_content": "short"}}],
            **extra}


class Stub(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, weight: Path):
        super().__init__(("127.0.0.1", 0), Handler)
        self.props = {"build_info": RUNTIME, "model_path": str(weight), "total_slots": 1,
                      "chat_template": "Reasoning: {{ reasoning_effort }}",
                      "default_generation_settings": {"n_ctx": 32_768}}
        self.answer, self.effort_seen, self.scored, self.template_date = reply(), True, [], ""

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, body, status=200, declared=None):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(declared or len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._send(self.server.props)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/apply-template":
            effort = body["chat_template_kwargs"]["reasoning_effort"] if self.server.effort_seen else "medium"
            text = "|".join(message["content"] for message in body["messages"])
            self._send({"prompt": f"Reasoning: {effort}{self.server.template_date}|{text}"})
            return
        self.server.scored.append(body)
        answer = self.server.answer
        if callable(answer):
            answer = answer(body)
        self._send(**answer) if isinstance(answer, dict) and "body" in answer else self._send(answer)


@pytest.fixture
def rig(tmp_path):
    weight = tmp_path / "weights" / "model-00001-of-00002.gguf"
    weight.parent.mkdir()
    weight.write_bytes(b"first shard")
    second = weight.with_name("model-00002-of-00002.gguf")
    second.write_bytes(b"second shard")
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Return one integer.")
    stub = Stub(weight)
    threading.Thread(target=stub.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    seen = lmc.observe(lmc.LocalServer(stub.url), [weight, second], tmp_path / "observe.json",
                       prompt.read_bytes(), "low")
    contract = {
        "schema": lmc.SCHEMA, "model": "stub", "reasoning_effort": "low", "temperature": 0, "seed": 7,
        "max_output_tokens": 700, "timeout_seconds": 5,
        **{key: seen[key] for key in ("runtime", "context_tokens", "slots", "prompt_sha256",
                                      "rendered_probe_sha256")},
        "weights": [{key: item[key] for key in ("file", "bytes", "sha256")} for item in seen["weights"]]}

    def client(output="scores.jsonl", **changes):
        path = tmp_path / f"contract-{len(list(tmp_path.glob('contract-*')))}.json"
        path.write_text(json.dumps(contract | changes))
        return lmc.LocalModelClient(path, server=stub.url, weights_dir=weight.parent, prompt=prompt,
                                    output=tmp_path / output, hashes=tmp_path / "hashes.json")

    yield stub, client, tmp_path
    stub.shutdown()
    stub.server_close()


def test_a_reply_gets_a_full_receipt_and_pinned_settings(rig):
    stub, client, root = rig
    with client() as model:
        receipt = model.score("event-1", "Quarterly results.")
    assert (receipt["status"], receipt["score"], receipt["output"]) == ("scored", 57, "57")
    assert receipt["answered"] == {"provider": "openai_local", "model": "stub",
                                   "revision": lmc.canonical_sha256(model.contract["weights"])}
    assert receipt["input_sha256"] == hashlib.sha256(b"Quarterly results.").hexdigest()
    assert [item["sha256"] for item in receipt["weights"]] == [
        hashlib.sha256(b"first shard").hexdigest(), hashlib.sha256(b"second shard").hexdigest()]
    assert (receipt["prompt_tokens"], receipt["completion_tokens"], receipt["runtime"]) == (900, 40, RUNTIME)
    assert receipt["seconds"] >= 0 and receipt["started_at"].endswith("+00:00")
    sent, = stub.scored
    assert (sent["temperature"], sent["seed"], sent["max_tokens"], sent["cache_prompt"], sent["n"]) == (
        0, 7, 700, False, 1)
    assert sent["chat_template_kwargs"] == {"reasoning_effort": "low"}
    header, row = jsonl.read(root / "scores.jsonl")
    assert header["contract_sha256"] == row["contract_sha256"] == model.contract_sha256 and row == receipt


def test_filing_groups_resume_from_the_verified_local_receipt(rig):
    from farm.textlab.scoring import score_groups

    stub, client, root = rig
    keys = ["0000000001-20-000001", "0000000001-20-000002"]
    parts = ["A synthetic filing."]
    (root / "text").mkdir()
    for key in keys:
        (root / "text" / f"{key}.json").write_text(json.dumps(parts))
    index = {key: {"status": "ok", "form": "8-K", "sgml_acceptance": "20200102110000",
                   "parts_sha256": lmc.canonical_sha256(parts)} for key in keys}
    for _ in range(2):
        with client() as model:
            rows, readable = score_groups({key: [key] for key in keys}, index, root, model)
        assert readable == set(keys)
        assert [(r["event"], r["receipt_id"], r["status"]) for r in rows] == [
            (key, keys[0], "scored") for key in keys]
        assert len(stub.scored) == 1


def test_weights_are_hashed_once_then_bound_to_the_unchanged_file(rig, monkeypatch):
    stub, client, root = rig
    with client() as model:
        first = json.loads((root / "hashes.json").read_text())
        monkeypatch.setattr(lmc.hashlib, "file_digest", lambda *_: pytest.fail("hashed again"))
        assert {item["check"] for item in model.score("a", "one")["weights"]} == {"stat"}
    monkeypatch.undo()
    weight = root / "weights" / "model-00002-of-00002.gguf"
    os.utime(weight, ns=(1, 1))
    with client() as model:  # same bytes, new time: hashed again and still accepted
        assert json.loads((root / "hashes.json").read_text()) != first
        weight.write_bytes(b"second_shard")
        with pytest.raises(lmc.ContractMismatch, match="weights"):
            model.score("b", "two")
    assert len(stub.scored) == 1


def test_weight_cache_is_private_on_publication_and_reuse(tmp_path):
    weight = tmp_path / "weight.bin"
    weight.write_bytes(b"fixture")
    cache = tmp_path / "hash-cache.json"
    assert lmc.check_weight(weight, cache)["check"] == "full_hash"
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    assert lmc.check_weight(weight, cache)["check"] == "stat"

    cache.chmod(0o644)
    with pytest.raises(PermissionError, match="owner-only"):
        lmc.check_weight(weight, cache)


def test_local_score_receipts_are_private_including_resume(tmp_path, monkeypatch):
    # Storage only: no server, weights or inference.
    prompt = tmp_path / "prompt"
    prompt.write_text("fixture")
    monkeypatch.setattr(lmc, "load_contract", lambda _: {"weights": []})
    monkeypatch.setattr(lmc.LocalModelClient, "verify", lambda _: [])
    output = tmp_path / "scores.jsonl"
    client = lmc.LocalModelClient(tmp_path / "contract", server="http://127.0.0.1:1",
                                  weights_dir=tmp_path, prompt=prompt, output=output,
                                  hashes=tmp_path / "hashes")
    old_umask = os.umask(0o022)
    try:
        with client:
            assert stat.S_IMODE(output.stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)
    with client:
        assert client.done == {}
    output.chmod(0o644)
    before = output.read_bytes()
    with pytest.raises(PermissionError, match="owner-only"), client:
        pass
    assert output.read_bytes() == before


@pytest.mark.parametrize("change, named", [
    (lambda stub: stub.props.update(build_info="b9999-other"), "runtime"),
    (lambda stub: stub.props["default_generation_settings"].update(n_ctx=8192), "context_tokens"),
    (lambda stub: stub.props.update(total_slots=4), "slots"),
    (lambda stub: stub.props.update(model_path="/elsewhere/model.gguf"), "another weight file"),
    (lambda stub: stub.props.update(chat_template="{{ strftime_now('%Y') }}"), "fixed date"),
    (lambda stub: setattr(stub, "effort_seen", False), "ignores the reasoning setting"),
    (lambda stub: setattr(stub, "template_date", " 2027-01-20"), "rendered_probe_sha256"),
])
def test_a_changed_server_is_refused_before_any_scoring(rig, change, named):
    stub, client, _root = rig
    with client() as model:
        change(stub)
        with pytest.raises(lmc.ContractMismatch, match=named):
            model.score("a", "one")
    with pytest.raises(lmc.ContractMismatch, match=named), client():
        pass
    assert stub.scored == []


@pytest.mark.parametrize("change", [
    {"prompt_sha256": "0" * 64}, {"seed": -1}, {"seed": True}, {"max_output_tokens": 40_000}, {"weights": []},
    {"extra": 1}])
def test_an_invalid_or_different_contract_is_refused(rig, change):
    _stub, client, _root = rig
    with pytest.raises(lmc.ContractMismatch), client(**change):
        pass


@pytest.mark.parametrize("answer, reason", [
    (reply("101"), "out_of_range"), (reply("-3"), "out_of_range"), (reply("about 60"), "not_a_score"),
    (reply(""), "not_a_score"), (reply("5", finish="length"), "output_cut"),
    (reply("50", used=32_700, written=100), "context_overflow"), (reply("50", finish="tool_calls"), "finish_tool_calls"),
])
def test_an_unusable_reply_is_final_and_never_asked_again(rig, answer, reason):
    stub, client, _root = rig
    stub.answer = answer
    with client() as model:
        receipt = model.score("a", "one")
    assert (receipt["status"], receipt["reason"], receipt["score"]) == ("unusable", reason, None)
    stub.answer = reply("60")
    with client() as model:
        assert model.score("a", "one") == receipt
    assert len(stub.scored) == 1


def test_score_client_refuses_different_answering_model_even_on_same_build(rig):
    stub, client, root = rig
    stub.answer = reply(model="different")
    with client() as model, pytest.raises(lmc.ContractMismatch, match="model"):
        model.score("a", "one")
    assert len(jsonl.read(root / "scores.jsonl")) == 1


@pytest.mark.parametrize("answer, reason", [
    ({"body": json.dumps(reply()).encode()[:40], "declared": 400}, "truncated_http_body"),
    ({"body": b'{"choices": ['}, "malformed_http_body"), ({"body": {"choices": []}}, None),
    ({"body": reply() | {"usage": {}}}, "malformed_reply"), ({"body": {"error": "x"}, "status": 500}, "http_500"),
])
def test_an_incomplete_reply_is_recorded_and_retried_by_a_later_run(rig, answer, reason):
    stub, client, root = rig
    stub.answer = answer
    with client() as model:
        if reason is None:  # no fingerprint: the reply cannot be tied to the pinned build
            with pytest.raises(lmc.ContractMismatch, match="another runtime"):
                model.score("a", "one")
            return
        assert (model.score("a", "one")["status"], model.score("a", "one")["reason"]) == ("no_reply", reason)
    stub.answer = reply('{"score": 61}')
    with client() as model:
        assert model.score("a", "one")["score"] == 61
    assert [row.get("status") for row in jsonl.read(root / "scores.jsonl")] == [None, "no_reply", "no_reply", "scored"]


def test_a_slow_server_times_out(rig):
    stub, client, _root = rig
    stub.answer = lambda _body: time.sleep(0.6) or reply()
    with client(timeout_seconds=0.2) as model:
        assert model.score("a", "one")["reason"] == "timeout"


def test_another_contract_or_a_second_writer_cannot_share_the_output(rig):
    _stub, client, _root = rig
    with client() as model:
        model.score("a", "one")
        with pytest.raises(TimeoutError), client():
            pass
    with pytest.raises(lmc.ContractMismatch, match="another contract"), client(seed=8):
        pass
    with client("other.jsonl", seed=8) as model:
        assert model.score("a", "one")["contract_sha256"] == model.contract_sha256


def _score_all(client, texts):
    with client() as model:
        for text in texts:
            model.score(text, text)


def test_a_killed_run_resumes_without_scoring_anything_twice(rig):
    stub, client, root = rig
    texts, blocked = ["one", "two", "three"], threading.Event()

    def answer(body):
        if body["messages"][1]["content"] == "two" and not blocked.is_set():
            blocked.set()
            time.sleep(0.5)
        return reply()

    stub.answer = answer
    worker = multiprocessing.get_context("fork").Process(target=_score_all, args=(client, texts))
    worker.start()
    assert blocked.wait(10)
    os.kill(worker.pid, signal.SIGKILL)
    worker.join()
    output = root / "scores.jsonl"
    output.write_bytes(output.read_bytes() + b'{"input_sha256": "cut mid-wri')
    _score_all(client, texts)
    rows = jsonl.read(output)
    assert [row.get("input_id") for row in rows] == [None, "one", "two", "three"]
    assert [body["messages"][1]["content"] for body in stub.scored] == ["one", "two", "two", "three"]


@pytest.mark.parametrize("url", ["http://localhost:80", "http://10.0.0.1:80", "https://127.0.0.1:80",
                                 "http://127.0.0.1", "http://127.0.0.1:80/v1", "http://example.com:80"])
def test_only_a_plain_loopback_address_is_accepted(url):
    with pytest.raises(lmc.ContractMismatch, match="loopback"):
        lmc.LocalServer(url)


def test_a_server_that_is_not_running_is_reported():
    with pytest.raises(lmc.NoReply, match="connection_failed"):
        lmc.LocalServer("http://127.0.0.1:1").call("GET", "/props")

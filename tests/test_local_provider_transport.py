"""Exercise the provider dispatcher against a real loopback socket, never a model."""
import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from engine.lib.provenance import canonical_sha256
from server import local_model_client as local
from server import model_providers as mp
from tests.test_local_model_client import Handler, Stub
from tests.test_model_providers import OUTPUT, config, local_reply, receipts


class GatewayHandler(Handler):
    def do_GET(self):
        if self.path == "/v1/models":
            self._send({"data": [{"id": self.server.model, "root": str(self.server.root)}]})
        elif self.path == "/version":
            self._send({"version": self.server.version})
        elif self.path == "/props":
            super().do_GET()
        else:
            self._send({}, status=404)

    def do_POST(self):
        if self.path in {"/tokenize", "/v1/chat/completions/input_tokens"}:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.count_requests.append((self.path, body))
            count = self.server.tokens + (self.server.schema_tokens if "response_format" in body else 0)
            if self.path == "/v1/chat/completions/input_tokens":
                self._send({"object": "response.input_tokens", "input_tokens": count},
                           status=self.server.count_status)
            elif "messages" in body:
                self._send({"count": count, "tokens": list(range(count)),
                            "max_model_len": self.server.max_model_len}, status=self.server.count_status)
            elif "content" in body:
                self._send({"tokens": list(range(count))})
            else:
                self._send({}, status=400)
        elif self.path == "/v1/chat/completions" and self.server.actions:
            action = self.server.actions.pop(0)
            self.server.scored.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if action == "drop":
                self.connection.shutdown(socket.SHUT_RDWR)
            elif action == "cut":
                self._send(b"{", declared=60)
            elif action == "bad_wire":
                self._send(b"not an envelope")
            elif isinstance(action, int):
                self._send({}, status=action)
            else:
                if callable(action):
                    action = action()
                try:
                    self._send(action)
                except (BrokenPipeError, ConnectionResetError):
                    pass
        elif self.path in {"/apply-template", "/v1/chat/completions"}:
            super().do_POST()
        else:
            self._send({}, status=404)


@pytest.fixture
def gateway(tmp_path):
    weight = tmp_path / "tiny.gguf"
    weight.write_bytes(b"synthetic weights")
    stub = Stub(weight)
    stub.RequestHandlerClass = GatewayHandler
    stub.actions, stub.tokens, stub.root = [], 80, tmp_path
    stub.count_requests, stub.schema_tokens, stub.max_model_len = [], 0, 32_768
    stub.count_status = 200
    thread = threading.Thread(target=stub.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        seen = local.observe(local.LocalServer(stub.url), [weight], tmp_path / "hashes.json",
                             mp.instructions("p15_scoring").encode(), "low")
        weights = [{k: v for k, v in row.items() if k in {"file", "sha256", "bytes"}}
                   for row in seen["weights"]]
        stub.model = "fixture-" + canonical_sha256(weights)
        contract = {k: seen[k] for k in ["runtime", "slots", "context_tokens", "prompt_sha256",
                                         "rendered_probe_sha256"]}
        contract.update(schema=local.SCHEMA, model=stub.model, weights=weights, reasoning_effort="low",
                        temperature=0, seed=8, max_output_tokens=300, timeout_seconds=2)
        path = tmp_path / "contract.json"

        def setup(interface="llama_cpp", **changes):
            selected = contract | changes
            if interface != "llama_cpp":
                selected["schema"] = "local-compatible-contract-v1"
                for key in ("slots", "reasoning_effort", "rendered_probe_sha256"):
                    del selected[key]
            path.write_text(json.dumps(selected))
            entry = dict(backend="openai_local", server=stub.url, contract=str(path), weights_dir=str(tmp_path),
                         hashes=str(tmp_path / "hashes.json"), contract_sha256=canonical_sha256(selected),
                         interface=interface)
            return config(tmp_path, **entry)

        yield stub, setup, tmp_path
    finally:
        stub.shutdown()
        stub.server_close()
        thread.join()


def call(cfg, **kwargs):
    return mp.generate("p15_scoring", "p15_scoring", {}, config=cfg, **kwargs)


@pytest.mark.parametrize("fault", [429, 500, "cut", "drop", "bad_wire"])
def test_transient_transport_is_retried_with_backoff(gateway, fault):
    stub, setup, _ = gateway
    stub.actions = [fault, local_reply(model=stub.model)]
    start = time.monotonic()
    row = call(setup()).receipt
    assert row["output"] == OUTPUT and len(stub.scored) == 2 and time.monotonic() - start >= 0.05
    assert row["seed"] == 8 and row["answered"]["revision"] == canonical_sha256([
        {k: v for k, v in r.items() if k in {"file", "bytes", "sha256"}} for r in row["weights"]])
    assert row["cost"] == {"basis": "local_no_api_charge", "usd": 0}


@pytest.mark.parametrize("bad", ['{"cut"', '{"wrong":1}'])
def test_structured_repair_is_bounded_and_accounts_for_both_answers(gateway, bad):
    stub, setup, _ = gateway
    stub.actions = [local_reply(bad, model=stub.model), local_reply(model=stub.model)]
    row = call(setup()).receipt
    assert row["output"] == OUTPUT and row["usage"] == {"input_tokens": 20, "output_tokens": 8}
    first, repair = stub.scored
    assert first["response_format"]["type"] == "json_schema" and first["messages"] != repair["messages"]
    stub.actions = [local_reply(bad, model=stub.model)] * 3
    with pytest.raises(mp.base.ModelOutputError):
        call(setup())
    assert len(stub.actions) == 1


def test_wrong_model_context_and_contract_drift_fail_closed(gateway):
    stub, setup, root = gateway
    stub.actions = [local_reply(model="another")]
    cfg = setup()
    with pytest.raises(mp.Refused):
        call(cfg)
    stub.tokens = 32_700
    with pytest.raises(mp.Refused, match="context"):
        call(cfg)
    assert len(stub.scored) == 1
    setup(seed=9)
    with pytest.raises(mp.Refused, match="contract"):
        call(cfg)
    assert len(receipts(root)) == 3


def test_deadline_covers_a_server_that_never_sends_headers(gateway):
    stub, setup, _ = gateway
    stub.actions = [lambda: time.sleep(1) or local_reply(model=stub.model)]
    start = time.monotonic()
    with pytest.raises(mp.base.ConnectorError, match="timeout"):
        call(setup(timeout_seconds=0.25))
    assert time.monotonic() - start < 0.9 and len(stub.scored) == 1


def test_cancel_interrupts_active_io_and_waiters_do_not_generate(gateway):
    stub, setup, _ = gateway
    entered, release, cancel, waiting = (threading.Event() for _ in range(4))
    cfg = setup(timeout_seconds=4)

    def block():
        entered.set()
        release.wait(3)
        return local_reply(model=stub.model)

    stub.actions = [block, block]
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(call, cfg, cancel=cancel)
        try:
            assert entered.wait(1)
            second = pool.submit(call, cfg, cancel=waiting)
            time.sleep(0.1)
            waiting.set()
            with pytest.raises(mp.base.ConnectorError, match="cancelled"):
                second.result(timeout=1)
            cancel.set()
            with pytest.raises(mp.base.ConnectorError, match="cancelled"):
                first.result(timeout=1)
        finally:
            release.set()
    assert len(stub.scored) == 1


def test_compatible_profile_uses_only_standard_model_and_chat_endpoints(gateway):
    stub, setup, _ = gateway
    stub.props = {}
    stub.actions = [local_reply(model=stub.model)]
    assert call(setup(interface="compatible")).output == OUTPUT
    body, = stub.scored
    assert "top_k" not in body and body["seed"] == 8


def test_vllm_attests_runtime_even_without_a_chat_fingerprint(gateway):
    stub, setup, _ = gateway
    cfg = setup(interface="vllm")
    stub.version = stub.props["build_info"]
    stub.actions = [local_reply(model=stub.model, system_fingerprint=None)]
    row = call(cfg).receipt
    assert row["reported"]["runtime"] == stub.version
    stub.version = "other"
    with pytest.raises(mp.Refused, match="runtime"):
        call(cfg)
    assert len(stub.scored) == 1


@pytest.mark.parametrize("interface,path", [
    ("llama_cpp", "/v1/chat/completions/input_tokens"), ("vllm", "/tokenize"),
])
def test_count_the_same_structured_chat_that_will_be_sent(gateway, interface, path):
    stub, setup, _ = gateway
    stub.version = stub.props["build_info"]
    cfg = setup(interface=interface)
    stub.actions = [local_reply(model=stub.model)]
    assert call(cfg).output == OUTPUT
    route, counted = stub.count_requests.pop()
    sent, = stub.scored
    assert route == path
    for key in ("model", "messages", "response_format"):
        assert counted[key] == sent[key]
    if interface == "llama_cpp":
        assert counted == sent
    else:
        assert set(counted) == {"model", "messages", "response_format"}

    # A template can add input tokens for the response schema. Counting plain
    # messages instead would allow an over-budget request to reach generation.
    stub.schema_tokens = 32_768
    with pytest.raises(mp.Refused, match="context"):
        call(cfg)
    assert len(stub.scored) == 1


def test_vllm_admission_respects_the_reported_model_length(gateway):
    stub, setup, _ = gateway
    stub.version = stub.props["build_info"]
    cfg = setup(interface="vllm")
    stub.max_model_len = stub.tokens + 300
    stub.actions = [local_reply(model=stub.model), local_reply(model=stub.model)]
    assert call(cfg).output == OUTPUT
    stub.max_model_len -= 1
    with pytest.raises(mp.Refused, match="context"):
        call(cfg)
    assert len(stub.scored) == 1


@pytest.mark.parametrize("interface", ["llama_cpp", "vllm"])
def test_profile_without_required_chat_counter_does_not_attempt_generation(gateway, interface):
    stub, setup, _ = gateway
    stub.version = stub.props["build_info"]
    stub.count_status = 404
    stub.actions = [local_reply(model=stub.model)]
    with pytest.raises(mp.Refused, match="requires.*token"):
        call(setup(interface=interface))
    assert not stub.scored


@pytest.mark.parametrize("interface", ["llama_cpp", "vllm"])
def test_identity_is_still_verified_after_counting_and_generation(gateway, interface):
    stub, setup, _ = gateway
    stub.version = stub.props["build_info"]

    def reply_then_change_build():
        answer = local_reply(model=stub.model, system_fingerprint=(
            None if interface == "vllm" else stub.props["build_info"]))
        stub.version = stub.props["build_info"] = "replacement-build"
        return answer

    stub.actions = [reply_then_change_build]
    with pytest.raises(mp.Refused, match="runtime"):
        call(setup(interface=interface))
    assert len(stub.scored) == 1

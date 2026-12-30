"""Public call sites, frozen collectors and monitoring must not implicitly contact a provider."""
import json

import pytest

from server import agent_model_client as base
from server import model_providers as mp
from tests.test_local_provider_transport import gateway  # noqa: F401
from tests.test_model_providers import OUTPUT, local_reply
from tools import model_gateway_check


@pytest.fixture
def no_proxy(monkeypatch):
    monkeypatch.delenv(mp.CONFIG_ENV, raising=False)
    monkeypatch.setattr(base.http.client, "HTTPConnection", lambda *_a, **_k: pytest.fail("legacy network"))


@pytest.mark.parametrize("send", [
    base.generate_json, base.generate_veto_json, base.generate_opportunity_json,
    base.generate_intraday_opportunity_json, base.generate_p15_scoring_json, base.generate_p15_preopen_json,
    base.generate_p15_event_json, base.generate_historical_replay_json, base.generate_trade_tool,
])
def test_every_public_call_is_off_without_a_route(send, no_proxy):
    with pytest.raises(base.ConnectorError, match="disabled|tool-free"):
        send({})


def test_engine_entry_point_returns_the_answering_local_revision(gateway, monkeypatch):  # noqa: F811
    stub, setup, root = gateway
    setup()
    monkeypatch.setenv(mp.CONFIG_ENV, str(root / "providers.json"))
    stub.actions = [local_reply(model=stub.model)]
    connect = base.http.client.HTTPConnection

    def only_stub(host, port, **kwargs):
        assert (host, port) == stub.server_address
        return connect(host, port, **kwargs)

    monkeypatch.setattr(base.http.client, "HTTPConnection", only_stub)
    result = base.generate_p15_scoring_json({})
    assert result.output == OUTPUT and result.receipt["answered"]["model"] == stub.model
    assert result.receipt["answered"]["provider"] == "openai_local"


def test_frozen_identity_refusal_precedes_dispatch(gateway, monkeypatch):  # noqa: F811
    stub, setup, root = gateway
    setup()
    monkeypatch.setenv(mp.CONFIG_ENV, str(root / "providers.json"))
    with pytest.raises(mp.Refused, match="registered"):
        mp.registered_call("p15_scoring")({})
    assert not stub.scored


def test_no_config_status_and_ops_do_not_probe_the_proxy(no_proxy):
    assert base.status()["backend"] == "disabled"
    fail = lambda *_: pytest.fail("unconfigured proxy preflight")  # noqa: E731
    assert model_gateway_check.check(fetch=fail, run=fail)["status"] == "skipped"


def test_legacy_only_transports_cannot_open_a_generation_socket(no_proxy, tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"schema": mp.SCHEMA, "default": {"backend": "openai_proxy"}}))
    monkeypatch.setenv(mp.CONFIG_ENV, str(path))
    with pytest.raises(base.TransportIdentityError, match="revision"):
        base._request("POST", base.PROXY_RESPONSES_PATH, {}, timeout=1)

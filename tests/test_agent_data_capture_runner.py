"""The aggregate agent data-capture runner isolates stage failures."""

from __future__ import annotations

import json

import pytest

from server import agent_data_capture_runner, agent_independent_price_evidence, schedule_contract


def _policy(monkeypatch, tmp_path, *, agent_shadow):
    path = tmp_path / "agent-strategy-policy.json"
    path.write_text(json.dumps({
        "schema_version": 1,
        "gateway_required": True,
        "strategies": {"agent_shadow": agent_shadow},
    }))
    load = schedule_contract.load_agent_strategy_policy
    monkeypatch.setattr(schedule_contract, "load_agent_strategy_policy", lambda: load(path))


def _step(name, calls, *, fail=False):
    def capture(argv):
        assert argv == ["capture"]
        calls.append(name)
        if fail:
            raise RuntimeError("injected capture failure")
        return 0

    return name, capture


def test_runner_runs_fourth_step_after_third_fails_and_exits_one(
    capsys, monkeypatch, tmp_path
):
    _policy(monkeypatch, tmp_path, agent_shadow=True)
    calls = []
    result = agent_data_capture_runner.run(
        (
            _step("price_observations", calls),
            _step("corporate_action_observations", calls),
            _step("provider_responses", calls, fail=True),
            _step("independent_price_evidence", calls),
        )
    )

    assert result == 1
    assert calls == [
        "price_observations",
        "corporate_action_observations",
        "provider_responses",
        "independent_price_evidence",
    ]
    output = capsys.readouterr().out
    assert "step=provider_responses status=failed" in output
    assert "step=independent_price_evidence status=completed" in output
    assert "status=failed failed_steps=provider_responses" in output


@pytest.mark.parametrize("earlier_failure", [False, True])
def test_paused_shadow_skips_only_independent_evidence(
    capsys, monkeypatch, tmp_path, earlier_failure
):
    _policy(monkeypatch, tmp_path, agent_shadow=False)
    calls = []
    result = agent_data_capture_runner.run(
        (
            _step("provider_responses", calls, fail=earlier_failure),
            _step("independent_price_evidence", calls, fail=True),
        )
    )

    assert calls == ["provider_responses"]
    assert result == int(earlier_failure)
    output = capsys.readouterr().out
    assert "step=independent_price_evidence status=skipped" in output
    assert "step=independent_price_evidence status=completed" not in output
    assert "skipped_steps=independent_price_evidence" in output


def test_enabled_shadow_still_fails_on_independent_source_outage(capsys, monkeypatch, tmp_path):
    _policy(monkeypatch, tmp_path, agent_shadow=True)
    calls = []
    result = agent_data_capture_runner.run(
        (
            _step("provider_responses", calls),
            _step("independent_price_evidence", calls, fail=True),
        )
    )

    assert result == 1
    assert calls == ["provider_responses", "independent_price_evidence"]
    output = capsys.readouterr().out
    assert "step=provider_responses status=completed" in output
    assert "failed_steps=independent_price_evidence" in output


def test_invalid_policy_fails_the_step_without_hiding_the_others(capsys, monkeypatch):
    def invalid():
        raise ValueError("agent strategy policy is invalid")

    monkeypatch.setattr(agent_independent_price_evidence, "capture_enabled", invalid)
    calls = []
    result = agent_data_capture_runner.run(
        (
            _step("independent_price_evidence", calls),
            _step("provider_responses", calls),
        )
    )

    assert result == 1
    assert calls == ["provider_responses"]
    assert "failed_steps=independent_price_evidence" in capsys.readouterr().out

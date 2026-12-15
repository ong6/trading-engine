"""Provider-agnostic inference backend interface for agent-backed strategies.

Decouples strategy scoring logic from any single model transport (such as the
local Trae proxy) so strategies can swap providers, run alternative multi-agent
flows, or fail soft when a backend is retired without altering core engine code.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from . import agent_model_client


class BackendError(RuntimeError):
    """An agent inference backend is unavailable, disabled, or failed closed."""


@dataclass(frozen=True, slots=True)
class BackendResult:
    """Normalized JSON decision payload plus opaque provider provenance."""

    output: dict[str, Any]
    backend: str
    model: str
    request_sha256: str
    response_id: str
    usage: dict[str, int]
    provider_meta: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class SignalBackend(Protocol):
    """Minimal transport boundary any agent or LLM workflow can implement."""

    name: str

    def health(self) -> dict[str, Any]:
        """Return a non-secret status dict containing at least ``ok`` (bool)."""

    def generate_json(self, input_payload: dict[str, Any], *, role: str) -> BackendResult:
        """Execute one bounded, tool-free JSON inference call for ``role``."""


_TRAE_ROLE_GENERATORS: dict[str, Callable[[dict], agent_model_client.ConnectorResult]] = {
    "proposal": agent_model_client.generate_json,
    "veto": agent_model_client.generate_veto_json,
    "opportunity": agent_model_client.generate_opportunity_json,
    "intraday_opportunity": agent_model_client.generate_intraday_opportunity_json,
    "p15_scoring": agent_model_client.generate_p15_scoring_json,
    "p15_preopen": agent_model_client.generate_p15_preopen_json,
    "p15_event": agent_model_client.generate_p15_event_json,
    "historical_replay": agent_model_client.generate_historical_replay_json,
}


class TraeProxyBackend:
    """Adapter exposing ``server.agent_model_client`` through ``SignalBackend``."""

    name = "trae_proxy"

    def health(self) -> dict[str, Any]:
        try:
            info = agent_model_client.status()
        except agent_model_client.ConnectorError as exc:
            return {"ok": False, "backend": self.name, "reason": str(exc)}
        return {"ok": True, "backend": self.name, "model": info["model"], "status": info}

    def generate_json(self, input_payload: dict[str, Any], *, role: str) -> BackendResult:
        generator = _TRAE_ROLE_GENERATORS.get(role)
        if generator is None:
            raise BackendError(f"unsupported role for {self.name}: {role}")
        try:
            res = generator(input_payload)
        except agent_model_client.ConnectorError as exc:
            raise BackendError(str(exc)) from exc
        return BackendResult(
            output=res.output,
            backend=self.name,
            model=res.model,
            request_sha256=res.request_sha256,
            response_id=res.response_id,
            usage=dict(res.usage),
            provider_meta={
                "model_version": res.model_version,
                "proxy_version": res.proxy_version,
                "proxy_source_sha256": res.proxy_source_sha256,
                "runtime": res.traecli_runtime,
                "upstream_model_family": res.upstream_model_family,
                "upstream_request_id": res.upstream_request_id,
                "model_catalog_entry_sha256": res.model_catalog_entry_sha256,
            },
        )


class NullBackend:
    """Explicitly disabled backend for fail-soft strategy operation."""

    name = "disabled"

    def __init__(self, reason: str = "agent backend disabled"):
        self._reason = reason

    def health(self) -> dict[str, Any]:
        return {"ok": False, "backend": self.name, "status": "disabled", "reason": self._reason}

    def generate_json(self, input_payload: dict[str, Any], *, role: str) -> BackendResult:
        del input_payload, role
        raise BackendError(self._reason)


BackendFactory = Callable[[], SignalBackend]

_REGISTRY: dict[str, BackendFactory] = {
    "trae_proxy": TraeProxyBackend,
    "disabled": NullBackend,
}


def register_backend(name: str, factory: BackendFactory) -> None:
    """Register an alternative agent/LLM backend factory by name."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("backend name must be a nonempty string")
    _REGISTRY[name] = factory


def get_backend(name: str = "trae_proxy") -> SignalBackend:
    """Instantiate a registered backend by name."""
    factory = _REGISTRY.get(name)
    if factory is None:
        raise BackendError(f"unknown agent backend: {name}")
    return factory()


def list_backends() -> list[str]:
    """Return sorted registered backend names."""
    return sorted(_REGISTRY)

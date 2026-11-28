from __future__ import annotations

import json

from integrations.runtime_config import resolve_knowledge_agent_mode


class _Response:
    def __init__(self, payload: object) -> None:
        self.payload = payload

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


def test_appconfig_flag_enables_true_agent(monkeypatch) -> None:
    monkeypatch.setenv(
        "HORIZON_KNOWLEDGE_AGENT_APPCONFIG_PATH",
        "/applications/app/environments/dev/configurations/knowledge-agent",
    )
    monkeypatch.setenv("HORIZON_KNOWLEDGE_AGENT_MODE", "bounded")

    def opener(request, *, timeout):
        assert request.full_url.endswith("/knowledge-agent")
        assert timeout == 0.5
        return _Response({"horizon_knowledge_true_agent": {"enabled": True}})

    assert resolve_knowledge_agent_mode(opener=opener) == "agent"


def test_appconfig_flag_disabled_selects_bounded(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_KNOWLEDGE_AGENT_APPCONFIG_PATH", "knowledge-agent")

    assert resolve_knowledge_agent_mode(
        opener=lambda *_args, **_kwargs: _Response(
            {"horizon_knowledge_true_agent": {"enabled": False}}
        )
    ) == "bounded"


def test_appconfig_failure_uses_validated_fallback(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_KNOWLEDGE_AGENT_APPCONFIG_PATH", "knowledge-agent")
    monkeypatch.setenv("HORIZON_KNOWLEDGE_AGENT_MODE", "agent")

    def opener(*_args, **_kwargs):
        raise TimeoutError("extension unavailable")

    assert resolve_knowledge_agent_mode(opener=opener) == "bounded"

    monkeypatch.delenv("HORIZON_KNOWLEDGE_AGENT_APPCONFIG_PATH")
    monkeypatch.setenv("HORIZON_KNOWLEDGE_AGENT_MODE", "unexpected")
    assert resolve_knowledge_agent_mode(opener=opener) == "bounded"


def test_malformed_appconfig_flag_fails_closed(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_KNOWLEDGE_AGENT_APPCONFIG_PATH", "knowledge-agent")
    monkeypatch.setenv("HORIZON_KNOWLEDGE_AGENT_MODE", "bounded")

    assert resolve_knowledge_agent_mode(
        opener=lambda *_args, **_kwargs: _Response(
            {"horizon_knowledge_true_agent": {"enabled": "true"}}
        )
    ) == "bounded"


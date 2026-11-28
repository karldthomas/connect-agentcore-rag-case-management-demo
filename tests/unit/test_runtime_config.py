from __future__ import annotations

import json

from integrations.runtime_config import resolve_conversation_mode, resolve_knowledge_agent_mode, resolve_prompt_arns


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


def test_conversation_mode_flag_selects_connect_nova_sonic(monkeypatch) -> None:
    monkeypatch.setenv(
        "HORIZON_CONVERSATION_MODE_APPCONFIG_PATH",
        "/applications/app/environments/dev/configurations/conversation",
    )

    def opener(request, *, timeout):
        assert request.full_url.endswith("/conversation")
        assert timeout == 0.5
        return _Response(
            {
                "horizon_conversation_mode": {
                    "enabled": True,
                    "mode": "connect_nova_sonic",
                }
            }
        )

    assert resolve_conversation_mode(opener=opener) == "connect_nova_sonic"


def test_conversation_mode_defaults_to_connect_nova_sonic_without_appconfig(monkeypatch) -> None:
    monkeypatch.delenv("HORIZON_CONVERSATION_MODE_APPCONFIG_PATH", raising=False)
    monkeypatch.delenv("HORIZON_KNOWLEDGE_AGENT_APPCONFIG_PATH", raising=False)
    monkeypatch.delenv("HORIZON_CONVERSATION_MODE", raising=False)
    monkeypatch.setenv("HORIZON_KNOWLEDGE_AGENT_MODE", "bounded")

    assert resolve_conversation_mode(opener=lambda *_args, **_kwargs: None) == "connect_nova_sonic"


def test_disabled_conversation_mode_falls_back_to_bounded(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_CONVERSATION_MODE_APPCONFIG_PATH", "conversation")

    assert resolve_conversation_mode(
        opener=lambda *_args, **_kwargs: _Response(
            {
                "horizon_conversation_mode": {
                    "enabled": False,
                    "mode": "connect_nova_sonic",
                }
            }
        )
    ) == "lex_bounded"


def test_legacy_knowledge_flag_maps_to_lex_agent_conversation_mode(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_KNOWLEDGE_AGENT_APPCONFIG_PATH", "knowledge-agent")

    payload = {"horizon_knowledge_true_agent": {"enabled": True}}
    assert resolve_conversation_mode(opener=lambda *_args, **_kwargs: _Response(payload)) == "lex_agent"


def test_conversation_mode_controls_knowledge_mode_for_lex(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_KNOWLEDGE_AGENT_APPCONFIG_PATH", "knowledge-agent")

    assert resolve_knowledge_agent_mode(
        opener=lambda *_args, **_kwargs: _Response(
            {
                "horizon_conversation_mode": {
                    "enabled": True,
                    "mode": "lex_agent",
                }
            }
        )
    ) == "agent"

    assert resolve_knowledge_agent_mode(
        opener=lambda *_args, **_kwargs: _Response(
            {
                "horizon_conversation_mode": {
                    "enabled": True,
                    "mode": "connect_nova_sonic",
                }
            }
        )
    ) == "bounded"


def test_prompt_versions_are_resolved_from_the_independent_appconfig_profile(monkeypatch) -> None:
    monkeypatch.setenv(
        "HORIZON_PROMPT_APPCONFIG_PATH",
        "/applications/app/environments/dev/configurations/prompt-arns",
    )
    monkeypatch.setenv("HORIZON_KNOWLEDGE_INTAKE_PROMPT_ARN", "arn:legacy-intake")

    assert resolve_prompt_arns(
        opener=lambda *_args, **_kwargs: _Response(
            {
                "version": "1",
                "prompts": {
                    "maintenance_triage": "arn:active-triage",
                    "knowledge_intake": "arn:active-intake",
                    "knowledge_synthesis": "arn:active-synthesis",
                    "knowledge_agent": "arn:active-agent",
                },
            }
        )
    ) == {
        "maintenance_triage": "arn:active-triage",
        "knowledge_intake": "arn:active-intake",
        "knowledge_synthesis": "arn:active-synthesis",
        "knowledge_agent": "arn:active-agent",
    }


def test_prompt_resolution_keeps_legacy_environment_fallback(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_PROMPT_APPCONFIG_PATH", "prompt-arns")
    monkeypatch.setenv("HORIZON_MAINTENANCE_TRIAGE_PROMPT_ARN", "arn:legacy-triage")
    monkeypatch.setenv("HORIZON_KNOWLEDGE_INTAKE_PROMPT_ARN", "arn:legacy-intake")
    monkeypatch.setenv("HORIZON_KNOWLEDGE_SYNTHESIS_PROMPT_ARN", "arn:legacy-synthesis")
    monkeypatch.setenv("HORIZON_KNOWLEDGE_AGENT_PROMPT_ARN", "arn:legacy-agent")

    assert resolve_prompt_arns(
        opener=lambda *_args, **_kwargs: _Response({"version": "1", "prompts": {}})
    ) == {
        "maintenance_triage": "arn:legacy-triage",
        "knowledge_intake": "arn:legacy-intake",
        "knowledge_synthesis": "arn:legacy-synthesis",
        "knowledge_agent": "arn:legacy-agent",
    }


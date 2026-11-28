"""Runtime configuration resolved from the AWS AppConfig Lambda extension."""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable
from urllib.request import Request, urlopen

LOGGER = logging.getLogger(__name__)

APPCONFIG_AGENT_PORT = 2772
KNOWLEDGE_AGENT_FLAG = "horizon_knowledge_true_agent"
KNOWLEDGE_AGENT_MODES = {"bounded", "agent"}
DEFAULT_KNOWLEDGE_AGENT_MODE = "bounded"
CONVERSATION_MODE_FLAG = "horizon_conversation_mode"
CONVERSATION_MODES = {"lex_bounded", "lex_agent", "connect_nova_sonic"}
DEFAULT_CONVERSATION_MODE = "connect_nova_sonic"
SAFE_CONVERSATION_FALLBACK = "lex_bounded"
PROMPT_ENVIRONMENT_KEYS = {
    "maintenance_triage": "HORIZON_MAINTENANCE_TRIAGE_PROMPT_ARN",
    "knowledge_intake": "HORIZON_KNOWLEDGE_INTAKE_PROMPT_ARN",
    "knowledge_synthesis": "HORIZON_KNOWLEDGE_SYNTHESIS_PROMPT_ARN",
    "knowledge_agent": "HORIZON_KNOWLEDGE_AGENT_PROMPT_ARN",
}


def _normalize_conversation_mode(value: Any) -> str | None:
    normalized = str(value or "").strip().casefold()
    return normalized if normalized in CONVERSATION_MODES else None


def _fallback_mode() -> str:
    value = os.environ.get("HORIZON_KNOWLEDGE_AGENT_MODE", DEFAULT_KNOWLEDGE_AGENT_MODE)
    normalized = str(value or "").strip().casefold()
    return normalized if normalized in KNOWLEDGE_AGENT_MODES else DEFAULT_KNOWLEDGE_AGENT_MODE


def _fallback_conversation_mode() -> str:
    configured = _normalize_conversation_mode(os.environ.get("HORIZON_CONVERSATION_MODE"))
    if configured is not None:
        return configured
    return "lex_agent" if _fallback_mode() == "agent" else DEFAULT_CONVERSATION_MODE


def _flag_mode(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    flag = payload.get(KNOWLEDGE_AGENT_FLAG)
    if not isinstance(flag, dict) or not isinstance(flag.get("enabled"), bool):
        return None
    return "agent" if flag["enabled"] else "bounded"


def _conversation_flag_mode(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    flag = payload.get(CONVERSATION_MODE_FLAG)
    if not isinstance(flag, dict) or not isinstance(flag.get("enabled"), bool):
        return None
    if not flag["enabled"]:
        return SAFE_CONVERSATION_FALLBACK
    attributes = flag.get("attributes")
    attributes = attributes if isinstance(attributes, dict) else {}
    return _normalize_conversation_mode(
        flag.get("mode")
        or flag.get("variant")
        or flag.get("implementation")
        or attributes.get("mode")
    )


def _appconfig_payload(
    path: str,
    *,
    opener: Callable[..., Any],
    timeout_seconds: float,
) -> dict[str, Any] | None:
    normalized_path = str(path or "").strip()
    if not normalized_path:
        return None
    if not normalized_path.startswith("/"):
        normalized_path = f"/{normalized_path}"
    try:
        request = Request(
            f"http://127.0.0.1:{APPCONFIG_AGENT_PORT}{normalized_path}",
            headers={"Accept": "application/json"},
        )
        with opener(request, timeout=timeout_seconds) as response:
            raw = response.read()
        payload = json.loads(raw)
        return payload if isinstance(payload, dict) else None
    except Exception:  # pragma: no cover - extension/network boundary.
        LOGGER.debug("AppConfig configuration unavailable; using fallback", exc_info=True)
        return None


def resolve_knowledge_agent_mode(
    *,
    opener: Callable[..., Any] = urlopen,
    timeout_seconds: float = 0.5,
) -> str:
    """Return the configured knowledge mode with a safe local fallback.

    In Lambda, the AWS AppConfig Agent extension serves the current cached
    configuration over localhost. Local tests and development can omit the
    extension and use ``HORIZON_KNOWLEDGE_AGENT_MODE`` instead. Any malformed
    or unavailable dynamic configuration fails closed to the bounded path.
    """

    path = os.environ.get("HORIZON_KNOWLEDGE_AGENT_APPCONFIG_PATH", "").strip()
    payload = _appconfig_payload(path, opener=opener, timeout_seconds=timeout_seconds)
    if payload is not None:
        conversation_mode = _conversation_flag_mode(payload)
        if conversation_mode is not None:
            return "agent" if conversation_mode == "lex_agent" else "bounded"
        mode = _flag_mode(payload)
        if mode is not None:
            return mode
        LOGGER.warning("AppConfig knowledge-agent flag was malformed; using bounded mode")
        return DEFAULT_KNOWLEDGE_AGENT_MODE
    if path:
        return DEFAULT_KNOWLEDGE_AGENT_MODE
    return "agent" if _fallback_conversation_mode() == "lex_agent" else DEFAULT_KNOWLEDGE_AGENT_MODE


def resolve_conversation_mode(
    *,
    opener: Callable[..., Any] = urlopen,
    timeout_seconds: float = 0.5,
) -> str:
    """Return the transport and knowledge implementation for a new contact.

    The AppConfig value is intentionally resolved once at contact entry. The
    Connect/Nova Sonic is the configured default. The bounded Lex route remains
    the fail-closed fallback, and the managed inbound flow applies the
    Nova-compatible voice settings for that route.
    """

    path = (
        os.environ.get("HORIZON_CONVERSATION_MODE_APPCONFIG_PATH", "").strip()
        or os.environ.get("HORIZON_KNOWLEDGE_AGENT_APPCONFIG_PATH", "").strip()
    )
    payload = _appconfig_payload(path, opener=opener, timeout_seconds=timeout_seconds)
    if payload is not None:
        mode = _conversation_flag_mode(payload)
        if mode is not None:
            return mode
        legacy_mode = _flag_mode(payload)
        if legacy_mode is not None:
            return "lex_agent" if legacy_mode == "agent" else SAFE_CONVERSATION_FALLBACK
        LOGGER.warning("AppConfig conversation-mode flag was malformed; using Lex bounded mode")
        return SAFE_CONVERSATION_FALLBACK
    return SAFE_CONVERSATION_FALLBACK if path else _fallback_conversation_mode()


def resolve_prompt_arns(
    *,
    opener: Callable[..., Any] = urlopen,
    timeout_seconds: float = 0.5,
) -> dict[str, str]:
    """Return the active immutable Prompt Management versions.

    Prompt versions are published independently from the AgentCore and Connect
    templates. The AppConfig prompt profile is the active-version pointer; the
    environment variables remain a backwards-compatible fallback for local
    execution and during migration.
    """

    resolved = {
        key: os.environ.get(environment_key, "").strip()
        for key, environment_key in PROMPT_ENVIRONMENT_KEYS.items()
    }
    path = os.environ.get("HORIZON_PROMPT_APPCONFIG_PATH", "").strip()
    payload = _appconfig_payload(path, opener=opener, timeout_seconds=timeout_seconds)
    prompts = payload.get("prompts") if isinstance(payload, dict) else None
    if isinstance(prompts, dict):
        for key in PROMPT_ENVIRONMENT_KEYS:
            value = str(prompts.get(key) or "").strip()
            if value:
                resolved[key] = value
    return resolved

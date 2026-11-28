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


def _fallback_mode() -> str:
    value = os.environ.get("HORIZON_KNOWLEDGE_AGENT_MODE", DEFAULT_KNOWLEDGE_AGENT_MODE)
    normalized = str(value or "").strip().casefold()
    return normalized if normalized in KNOWLEDGE_AGENT_MODES else DEFAULT_KNOWLEDGE_AGENT_MODE


def _flag_mode(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    flag = payload.get(KNOWLEDGE_AGENT_FLAG)
    if not isinstance(flag, dict) or not isinstance(flag.get("enabled"), bool):
        return None
    return "agent" if flag["enabled"] else "bounded"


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
    if not path:
        return _fallback_mode()
    if not path.startswith("/"):
        path = f"/{path}"
    try:
        request = Request(
            f"http://127.0.0.1:{APPCONFIG_AGENT_PORT}{path}",
            headers={"Accept": "application/json"},
        )
        with opener(request, timeout=timeout_seconds) as response:
            raw = response.read()
        mode = _flag_mode(json.loads(raw))
        if mode is not None:
            return mode
        LOGGER.warning("AppConfig knowledge-agent flag was malformed; using bounded mode")
    except Exception:  # pragma: no cover - extension/network boundary.
        LOGGER.debug("AppConfig knowledge-agent flag unavailable; using fallback", exc_info=True)
    return DEFAULT_KNOWLEDGE_AGENT_MODE

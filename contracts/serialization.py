"""Safe serialization helpers for browser and persisted records."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

SENSITIVE_KEYS = {
    "access_token",
    "authorization",
    "password",
    "refresh_token",
    "secret",
    "token",
}
HIDDEN_KEYS = {"hidden_root_cause", "evaluator_only", "ground_truth"}


def _safe(value: Any, *, path: str = "") -> Any:
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            key_lower = key_text.lower()
            if key_lower in HIDDEN_KEYS:
                continue
            if key_lower in SENSITIVE_KEYS:
                result[key_text] = "[REDACTED]"
            else:
                result[key_text] = _safe(item, path=f"{path}.{key_text}")
        return result
    if isinstance(value, (list, tuple, set)):
        return [_safe(item, path=path) for item in value]
    if hasattr(value, "model_dump"):
        return _safe(value.model_dump(mode="json"), path=path)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def to_observable(value: Any) -> Any:
    """Convert a contract or payload to a redacted observable structure."""

    return _safe(value)


def contains_hidden_state(value: Any) -> bool:
    """Return whether a payload contains evaluator-only fields."""

    if isinstance(value, Mapping):
        return any(
            str(key).lower() in HIDDEN_KEYS or contains_hidden_state(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple, set)):
        return any(contains_hidden_state(item) for item in value)
    return False


"""AWS Lambda adapter for an Amazon Bedrock AgentCore Gateway target."""

from __future__ import annotations

import json
from typing import Any

from contracts.models import AuthorizationTier

from .tool_catalog import PropertyToolCatalog, ToolContext


catalog = PropertyToolCatalog()


def _client_context(context: Any) -> dict[str, Any]:
    client_context = getattr(context, "client_context", None)
    custom = getattr(client_context, "custom", None)
    return dict(custom) if isinstance(custom, dict) else {}


def _tool_name(event: dict[str, Any], custom: dict[str, Any]) -> str:
    value = (
        event.get("tool_name")
        or event.get("toolName")
        or event.get("name")
        or event.get("operation")
        or custom.get("bedrockAgentCoreToolName")
    )
    name = str(value or "").strip()
    return name.rsplit("___", 1)[-1]


def _arguments(event: dict[str, Any]) -> dict[str, Any]:
    value = event.get("arguments") or event.get("input") or event.get("parameters") or event
    if isinstance(value, str):
        value = json.loads(value)
    return dict(value) if isinstance(value, dict) else {}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    request = event if isinstance(event, dict) else {}
    custom = _client_context(context)
    arguments = _arguments(request)
    tool_name = _tool_name(request, custom)
    untrusted_context_fields = {
        "actor_id",
        "authorization_tier",
        "resident_id",
        "verification_id",
    }
    if untrusted_context_fields.intersection(arguments):
        return {
            "status": "error",
            "errors": [
                {
                    "code": "UNTRUSTED_AUTH_CONTEXT",
                    "message": "authorization context must come from the trusted AgentCore invocation boundary",
                }
            ],
        }
    # Only the Lambda client context is accepted as an authorization source.
    # Model-visible tool arguments are deliberately rejected above.
    actor_id = str(custom.get("actor_id", "agentcore")).strip()
    tier_value = str(custom.get("authorization_tier", "public")).strip()
    resident_id = custom.get("resident_id")
    verification_id = custom.get("verification_id")
    request_id = str(
        request.get("request_id")
        or request.get("requestId")
        or custom.get("bedrockAgentCoreAwsRequestId")
        or getattr(context, "aws_request_id", "")
        or "agentcore-request"
    )
    if not tool_name:
        return {"status": "error", "errors": [{"code": "TOOL_NAME_REQUIRED", "message": "tool name is required"}]}
    try:
        tier = AuthorizationTier(tier_value)
    except ValueError:
        return {"status": "error", "errors": [{"code": "INVALID_AUTHORIZATION_TIER", "message": "authorization tier is invalid"}]}
    response = catalog.invoke(
        tool_name,
        ToolContext(
            actor_id=actor_id,
            authorization_tier=tier,
            resident_id=str(resident_id) if resident_id else None,
            verification_id=str(verification_id) if verification_id else None,
            correlation_id=str(arguments.pop("correlation_id", "")),
            request_id=request_id,
        ),
        arguments,
    )
    return response.to_dict()

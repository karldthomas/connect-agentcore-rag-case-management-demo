"""AWS Lambda adapter for an Amazon Bedrock AgentCore Gateway target.

In the deployed Horizon path, a resident's voice or chat turn is handled by
Amazon Connect and Q in Connect.  When Q needs external information, Connect
calls the authenticated AgentCore MCP Gateway, which invokes this Lambda
target.  The request path is therefore::

    Connect/Q -> AgentCore Gateway (JWT + Cedar policy)
    -> this Lambda target -> PropertyToolCatalog -> owning backend

The current Gateway target exposes the read-only ``search_knowledge_base``
operation, so the owning backend on that path is Bedrock Agent Runtime's
Knowledge Base retrieval.  The Lambda target is the adapter in the middle of
that path: it translates the Gateway event into a ``ToolContext`` and
delegates authorization, validation, and backend access to the typed catalog.
It is not a resident, property, work-order, or Connect Case store.

The Lambda client context is the trusted source for actor and resident
verification metadata.  Model-visible tool arguments are request data only and
must never be able to elevate access.  This keeps the knowledge path separate
from the Connect return-to-control path that creates or updates a Case:
knowledge retrieval supplies evidence, the property system supplies domain
context, and Amazon Connect Cases own durable customer-service state.
"""

from __future__ import annotations

import json
from typing import Any

from contracts.models import AuthorizationTier

from .tool_catalog import PropertyToolCatalog, ToolContext


# Keep one typed catalog at the Lambda boundary so every Gateway tool call uses
# the same server-side authorization and idempotency rules.
catalog = PropertyToolCatalog()


def _client_context(context: Any) -> dict[str, Any]:
    # AgentCore supplies trusted invocation metadata through the Lambda
    # context; it is intentionally kept separate from model-controlled input.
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
    # These are tool parameters, not an authorization channel.  The handler
    # rejects identity-shaped fields before passing them to the catalog.
    value = event.get("arguments") or event.get("input") or event.get("parameters") or event
    if isinstance(value, str):
        value = json.loads(value)
    return dict(value) if isinstance(value, dict) else {}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    # The Gateway handles the external MCP/JWT/Cedar boundary before invoking
    # this function.  The Lambda still enforces the application boundary by
    # separating trusted context from model-supplied parameters.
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
        # A model can request a tool, but it cannot select the identity or
        # verification scope under which that tool is allowed to run.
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
    # The catalog is the policy boundary for the bounded AgentCore path.  The
    # Lambda transport passes through the trusted context but does not bypass
    # tool-level authorization or the owning service's write rules.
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

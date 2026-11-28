"""Local adapter used by tests and the local application path."""

from __future__ import annotations

from typing import Any

from .tool_catalog import PropertyToolCatalog, ToolContext


def invoke_tool(
    catalog: PropertyToolCatalog,
    *,
    name: str,
    actor_id: str,
    authorization_tier: str,
    parameters: dict[str, Any] | None = None,
    resident_id: str | None = None,
    verification_id: str | None = None,
    request_id: str = "local-request",
) -> dict[str, Any]:
    from contracts.models import AuthorizationTier

    response = catalog.invoke(
        name,
        ToolContext(
            actor_id=actor_id,
            authorization_tier=AuthorizationTier(authorization_tier),
            resident_id=resident_id,
            verification_id=verification_id,
            request_id=request_id,
        ),
        parameters,
    )
    return response.to_dict()

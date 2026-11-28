"""Authorization helpers shared by API and AgentCore tools."""

from __future__ import annotations

from contracts.models import ActorContext, AuthorizationTier


class AuthorizationBoundaryError(PermissionError):
    """A request crossed an explicit business authorization boundary."""


def require_tier(actor: ActorContext, *allowed: AuthorizationTier) -> None:
    if actor.authorization_tier not in set(allowed):
        expected = ", ".join(value.value for value in allowed)
        raise AuthorizationBoundaryError(f"actor tier {actor.authorization_tier.value} is not allowed; expected {expected}")


def require_resident_scope(actor: ActorContext, resident_id: str) -> None:
    elevated = {AuthorizationTier.CSR_ASSISTED, AuthorizationTier.SUPERVISOR, AuthorizationTier.ADMINISTRATOR}
    if actor.authorization_tier in elevated:
        return
    if actor.authorization_tier != AuthorizationTier.VERIFIED_RESIDENT or actor.resident_id != resident_id:
        raise AuthorizationBoundaryError("actor is not scoped to the requested resident")


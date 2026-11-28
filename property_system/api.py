"""FastAPI boundary for the synthetic property-management system."""

from __future__ import annotations

import os
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Path, Request, status

from contracts.models import AuthorizationTier, HealthResponse
from .fixtures import build_seed_store
from .models import MaintenanceRequest
from .store import AuthorizationError, IdempotencyConflict, PropertyStore, StoreNotFound

app = FastAPI(title="Horizon Property Management API", version="0.1.0")
store: PropertyStore = build_seed_store(os.environ.get("HORIZON_SEED", "horizon-v1"))


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, StoreNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, AuthorizationError):
        return HTTPException(status_code=403, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


def _tier(value: str | None) -> AuthorizationTier:
    try:
        return AuthorizationTier(value or AuthorizationTier.PUBLIC)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="invalid authorization tier") from exc


def _property_auth_required() -> bool:
    configured = os.environ.get("HORIZON_PROPERTY_AUTH_REQUIRED")
    if configured is not None:
        return configured.strip().lower() in {"1", "true", "yes", "on"}
    return os.environ.get("HORIZON_ENVIRONMENT", "local").strip().lower() not in {"", "local", "test"}


def _iam_principal_arn(request: Request) -> str:
    event = request.scope.get("aws.event")
    if not isinstance(event, dict):
        return ""
    request_context = event.get("requestContext")
    if not isinstance(request_context, dict):
        return ""
    authorizer = request_context.get("authorizer")
    if not isinstance(authorizer, dict):
        return ""
    iam = authorizer.get("iam")
    return str(iam.get("userArn") or "").strip() if isinstance(iam, dict) else ""


def _require_api_access(request: Request) -> str | None:
    """Require the Function URL's verified IAM context in deployed mode."""

    if not _property_auth_required():
        return None
    principal_arn = _iam_principal_arn(request)
    if not principal_arn:
        raise HTTPException(status_code=401, detail="AWS IAM service authentication required")
    allowed = os.environ.get("HORIZON_PROPERTY_SERVICE_PRINCIPAL_ARN", "").strip()
    if allowed and principal_arn != allowed:
        raise HTTPException(status_code=403, detail="property API caller is not authorized")
    return principal_arn


def _request_tier(request: Request, header_value: str | None) -> AuthorizationTier:
    if _require_api_access(request) is not None:
        # The IAM service boundary is the authorization decision in deployed
        # mode; request headers never elevate the caller.
        return AuthorizationTier.CSR_ASSISTED
    return _tier(header_value)


def _require_resident(
    resident_id: str,
    tier: AuthorizationTier,
    verified_resident_id: str | None,
    verification_id: str | None,
    scope: str = "resident.read",
) -> None:
    if tier in {AuthorizationTier.CSR_ASSISTED, AuthorizationTier.SUPERVISOR, AuthorizationTier.ADMINISTRATOR}:
        return
    if tier != AuthorizationTier.VERIFIED_RESIDENT or verified_resident_id != resident_id or not verification_id:
        raise HTTPException(status_code=403, detail="verified resident context required")
    try:
        store.require_verification(verification_id, resident_id, scope)
    except AuthorizationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _actor_id(value: str | None, request: Request) -> str:
    return _iam_principal_arn(request) or value or "local-anonymous"


@app.get("/healthz", response_model=HealthResponse)
def healthz() -> HealthResponse:
    return HealthResponse(name="horizon-property-system", status="ok", version="0.1.0", environment=os.environ.get("HORIZON_ENVIRONMENT", "local"))


@app.get("/residents/by-phone/{phone}")
def identify_resident(phone: str, request: Request) -> dict[str, object]:
    _require_api_access(request)
    return {"residents": [resident.model_dump(mode="json") for resident in store.find_by_phone(phone)]}


@app.post("/residents/{resident_id}/verify")
def verify_resident(
    resident_id: Annotated[str, Path(min_length=1)],
    body: dict[str, str],
    request: Request,
    x_horizon_actor: Annotated[str | None, Header()] = None,
) -> dict[str, object]:
    _require_api_access(request)
    try:
        context = store.verify(
            resident_id,
            str(body.get("verification_code") or ""),
            _actor_id(x_horizon_actor, request),
        )
        return {
            "verification": context.model_dump(mode="json"),
            "resident": store.public_resident(resident_id).model_dump(mode="json"),
        }
    except (StoreNotFound, AuthorizationError) as exc:
        raise _error(exc) from exc


@app.get("/residents/{resident_id}")
def get_resident(
    resident_id: str,
    request: Request,
    x_horizon_tier: Annotated[str | None, Header()] = None,
    x_horizon_resident_id: Annotated[str | None, Header()] = None,
    x_horizon_verification_id: Annotated[str | None, Header()] = None,
) -> dict[str, object]:
    tier = _request_tier(request, x_horizon_tier)
    _require_resident(resident_id, tier, x_horizon_resident_id, x_horizon_verification_id)
    return {"resident": store.get_resident(resident_id).model_dump(mode="json", exclude={"verification_code"})}


@app.get("/residents/{resident_id}/property")
def get_property(
    resident_id: str,
    request: Request,
    x_horizon_tier: Annotated[str | None, Header()] = None,
    x_horizon_resident_id: Annotated[str | None, Header()] = None,
    x_horizon_verification_id: Annotated[str | None, Header()] = None,
) -> dict[str, object]:
    tier = _request_tier(request, x_horizon_tier)
    _require_resident(resident_id, tier, x_horizon_resident_id, x_horizon_verification_id)
    resident = store.get_resident(resident_id)
    return {
        "property": store.get_property(resident.property_id).model_dump(mode="json"),
        "unit": store.get_unit(resident.unit_id).model_dump(mode="json"),
    }


@app.get("/residents/{resident_id}/lease")
def get_lease(
    resident_id: str,
    request: Request,
    x_horizon_tier: Annotated[str | None, Header()] = None,
    x_horizon_resident_id: Annotated[str | None, Header()] = None,
    x_horizon_verification_id: Annotated[str | None, Header()] = None,
) -> dict[str, object]:
    tier = _request_tier(request, x_horizon_tier)
    _require_resident(resident_id, tier, x_horizon_resident_id, x_horizon_verification_id)
    return {"lease": store.get_lease_for_resident(resident_id).model_dump(mode="json")}


@app.get("/residents/{resident_id}/account")
def get_account(
    resident_id: str,
    request: Request,
    x_horizon_tier: Annotated[str | None, Header()] = None,
    x_horizon_resident_id: Annotated[str | None, Header()] = None,
    x_horizon_verification_id: Annotated[str | None, Header()] = None,
) -> dict[str, object]:
    tier = _request_tier(request, x_horizon_tier)
    _require_resident(resident_id, tier, x_horizon_resident_id, x_horizon_verification_id)
    account = store.get_account_for_resident(resident_id)
    return {"account": account.model_dump(mode="json")}


@app.get("/residents/{resident_id}/maintenance")
def get_maintenance(
    resident_id: str,
    request: Request,
    x_horizon_tier: Annotated[str | None, Header()] = None,
    x_horizon_resident_id: Annotated[str | None, Header()] = None,
    x_horizon_verification_id: Annotated[str | None, Header()] = None,
) -> dict[str, object]:
    tier = _request_tier(request, x_horizon_tier)
    _require_resident(resident_id, tier, x_horizon_resident_id, x_horizon_verification_id)
    return {"work_orders": [item.model_dump(mode="json") for item in store.list_work_orders(resident_id)]}


@app.post("/residents/{resident_id}/maintenance", status_code=status.HTTP_201_CREATED)
def create_maintenance(
    resident_id: str,
    request: MaintenanceRequest,
    http_request: Request,
    x_horizon_tier: Annotated[str | None, Header()] = None,
    x_horizon_resident_id: Annotated[str | None, Header()] = None,
    x_horizon_verification_id: Annotated[str | None, Header()] = None,
) -> dict[str, object]:
    tier = _request_tier(http_request, x_horizon_tier)
    _require_resident(resident_id, tier, x_horizon_resident_id, x_horizon_verification_id, "maintenance.write")
    if request.allow_duplicate and tier not in {AuthorizationTier.SUPERVISOR, AuthorizationTier.ADMINISTRATOR}:
        raise HTTPException(status_code=403, detail="duplicate override requires supervisor authorization")
    try:
        result = store.create_work_order(resident_id, request)
        return result.model_dump(mode="json")
    except IdempotencyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (StoreNotFound, AuthorizationError) as exc:
        raise _error(exc) from exc


try:
    from mangum import Mangum

    handler = Mangum(app)
except ImportError:  # pragma: no cover - local tests do not require Lambda packaging.
    handler = None

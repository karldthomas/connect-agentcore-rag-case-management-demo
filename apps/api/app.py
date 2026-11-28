"""Resident and operations API used by the static Horizon console.

The API deliberately keeps the property system authoritative for resident,
lease, account, and work-order data.  Cases, tag boundaries, and AgentCore
configuration are represented as cross-system context for the demonstration.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

import boto3
from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from contracts.models import AuthorizationTier
from integrations.property_api import PropertyApiClient, PropertyApiError
from property_system.fixtures import build_seed_store
from property_system.models import MaintenanceRequest
from property_system.store import AuthorizationError, IdempotencyConflict, StoreNotFound

from .auth import Principal, auth_required, require_http_auth
from .case_media import (
    CaseMediaConfigurationError,
    CaseMediaServiceError,
    ConnectCaseMediaReader,
)

app = FastAPI(title="Horizon Residential Application API", version="0.1.0")
store = build_seed_store(os.environ.get("HORIZON_SEED", "horizon-v1"))


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; media-src 'self' https:; connect-src 'self' https:; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    )
    if request.url.path.startswith(("/api/", "/auth/")):
        response.headers.setdefault("Cache-Control", "no-store, max-age=0")
    return response


def _tier(value: str | None, principal: Principal | None = None) -> AuthorizationTier:
    if isinstance(principal, Principal):
        if principal.is_administrator or "horizon-supervisor" in principal.groups:
            return AuthorizationTier.SUPERVISOR
        if "horizon-csr" in principal.groups:
            return AuthorizationTier.CSR_ASSISTED
        if "horizon-resident" in principal.groups:
            return AuthorizationTier.VERIFIED_RESIDENT
        return AuthorizationTier.PUBLIC
    try:
        return AuthorizationTier(value or AuthorizationTier.PUBLIC)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="invalid authorization tier") from exc


def _require_resident(
    resident_id: str,
    tier: AuthorizationTier,
    scoped_resident_id: str | None,
    verification_id: str | None,
    scope: str = "resident.read",
) -> None:
    elevated = {
        AuthorizationTier.CSR_ASSISTED,
        AuthorizationTier.SUPERVISOR,
        AuthorizationTier.ADMINISTRATOR,
    }
    if tier in elevated:
        return
    if tier != AuthorizationTier.VERIFIED_RESIDENT or scoped_resident_id != resident_id or not verification_id:
        raise HTTPException(status_code=403, detail="verified resident context required")
    if os.environ.get("HORIZON_PROPERTY_API_URL", "").strip():
        # The remote property API owns verification state in deployed mode.
        return
    try:
        store.require_verification(verification_id, resident_id, scope)
    except AuthorizationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _property_api_client() -> PropertyApiClient | None:
    base_url = os.environ.get("HORIZON_PROPERTY_API_URL", "").strip().rstrip("/")
    return PropertyApiClient(base_url) if base_url else None


def _resident_context(
    resident_id: str,
    *,
    tier: AuthorizationTier = AuthorizationTier.CSR_ASSISTED,
    scoped_resident_id: str | None = None,
    verification_id: str | None = None,
) -> dict[str, object]:
    client = _property_api_client()
    if client is not None:
        return client.resident_context(
            resident_id,
            tier=tier.value,
            scoped_resident_id=scoped_resident_id,
            verification_id=verification_id,
        )
    resident = store.get_resident(resident_id)
    return {
        "resident": resident.model_dump(mode="json", exclude={"verification_code"}),
        "property": store.get_property(resident.property_id).model_dump(mode="json"),
        "unit": store.get_unit(resident.unit_id).model_dump(mode="json"),
        "lease": store.get_lease_for_resident(resident_id).model_dump(mode="json"),
    }


def _dashboard_work_orders() -> list[dict[str, object]]:
    client = _property_api_client()
    if client is not None:
        try:
            response = client.maintenance("resident-001", tier=AuthorizationTier.CSR_ASSISTED.value)
        except PropertyApiError as exc:
            raise HTTPException(status_code=503, detail="property API is temporarily unavailable") from exc
        work_orders = response.get("work_orders")
        return [item for item in work_orders if isinstance(item, dict)] if isinstance(work_orders, list) else []
    return [item.model_dump(mode="json") for item in store.list_work_orders("resident-001")]


def _scoped_resident_id(
    header_value: str | None,
    principal: Principal | None,
) -> str | None:
    """Use a verified Cognito claim instead of a browser-supplied scope."""

    if isinstance(principal, Principal):
        return principal.resident_id
    return header_value


def _actor_id(header_value: str | None, principal: Principal | None) -> str:
    if isinstance(principal, Principal):
        return principal.username
    return header_value or "web-demo"


def _require_operations_access(principal: Principal | None) -> None:
    """Require authentication while allowing every signed-in Cognito user."""

    if auth_required() and principal is None:
        raise HTTPException(status_code=401, detail="authenticated Cognito user required")


def _case_media_reader() -> ConnectCaseMediaReader:
    if not os.environ.get("HORIZON_CASES_DOMAIN_ID", "").strip() or not os.environ.get(
        "HORIZON_CONNECT_INSTANCE_ID", ""
    ).strip():
        raise CaseMediaConfigurationError("Connect Case media identifiers are not configured")
    return ConnectCaseMediaReader(
        cases_client=boto3.client("connectcases"),
        connect_client=boto3.client("connect"),
        s3_client=boto3.client("s3"),
    )


def _case_media_failure(exc: Exception) -> HTTPException:
    if isinstance(exc, CaseMediaConfigurationError):
        return HTTPException(status_code=503, detail="Case media integration is not configured")
    return HTTPException(status_code=503, detail="Case media is temporarily unavailable")


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"name": "horizon-application-api", "status": "ok", "version": "0.1.0"}


@app.get("/auth/me")
def auth_me(principal: Principal | None = Depends(require_http_auth)) -> dict[str, object]:
    if principal is None:
        return {
            "auth_required": False,
            "username": "local-operator",
            "groups": ["horizon-administrator"],
        }
    return {"auth_required": True, **principal.to_dict()}


@app.get("/auth/config")
def auth_config() -> dict[str, object]:
    """Expose only the public Cognito managed-login configuration."""

    if not auth_required():
        return {"auth_required": False}
    hosted_ui_url = os.environ.get("HORIZON_COGNITO_HOSTED_UI_URL", "").strip().rstrip("/")
    client_id = os.environ.get("HORIZON_COGNITO_CLIENT_ID", "").strip()
    if not hosted_ui_url or not client_id:
        raise HTTPException(status_code=503, detail="Cognito managed login is not configured")
    return {"auth_required": True, "hosted_ui_url": hosted_ui_url, "client_id": client_id}


@app.get("/api/dashboard")
def dashboard(principal: Principal | None = Depends(require_http_auth)) -> dict[str, object]:
    return {
        "environment": os.environ.get("HORIZON_ENVIRONMENT", "local"),
        "system_of_record": "synthetic-property-api",
        "cases": {
            "domain_id": os.environ.get("HORIZON_CASES_DOMAIN_ID", "demo-cases-domain"),
            "open": 4,
            "pending": 2,
            "tag_taxonomy": ["maintenance", "billing", "resident-data-restricted", "supervisor-escalation"],
        },
        "agentcore": {
            "gateway_arn": os.environ.get("HORIZON_AGENTCORE_GATEWAY_ARN", "local-gateway"),
            "harness_arn": os.environ.get("HORIZON_AGENTCORE_HARNESS_ARN", "local-harness"),
            "mode": "bounded tool orchestration",
        },
        "work_orders": _dashboard_work_orders(),
        "recent_events": [
            {"time": "10:42", "label": "Inbound contact identified", "detail": "Phone matched Maya Chen"},
            {"time": "10:43", "label": "Case tag checked", "detail": "maintenance · allowed"},
            {"time": "10:44", "label": "AgentCore tool", "detail": "get_resident_context · approved"},
        ],
    }


@app.get("/api/residents/by-phone/{phone}")
def identify_resident(
    phone: str,
    principal: Principal | None = Depends(require_http_auth),
) -> dict[str, object]:
    client = _property_api_client()
    if client is not None:
        try:
            return {"residents": client.identify_residents(phone)}
        except PropertyApiError as exc:
            raise HTTPException(status_code=503, detail="property API is temporarily unavailable") from exc
    return {"residents": [item.model_dump(mode="json") for item in store.find_by_phone(phone)]}


@app.post("/api/residents/{resident_id}/verify")
def verify_resident(
    resident_id: str,
    body: dict[str, str],
    x_horizon_actor: Annotated[str | None, Header()] = None,
    principal: Principal | None = Depends(require_http_auth),
) -> dict[str, object]:
    client = _property_api_client()
    try:
        if client is not None:
            return client.verify_resident(
                resident_id,
                str(body.get("verification_code") or ""),
                actor_id=_actor_id(x_horizon_actor, principal),
            )
        context = store.verify(
            resident_id,
            str(body.get("verification_code") or ""),
            _actor_id(x_horizon_actor, principal),
        )
    except (StoreNotFound, AuthorizationError) as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except PropertyApiError as exc:
        raise HTTPException(status_code=403, detail="resident verification failed") from exc
    return {
        "verification": context.model_dump(mode="json"),
        "resident": store.public_resident(resident_id).model_dump(mode="json"),
    }


@app.get("/api/residents/{resident_id}")
def resident_context(
    resident_id: str,
    x_horizon_tier: Annotated[str | None, Header()] = None,
    x_horizon_resident_id: Annotated[str | None, Header()] = None,
    x_horizon_verification_id: Annotated[str | None, Header()] = None,
    principal: Principal | None = Depends(require_http_auth),
) -> dict[str, object]:
    tier = _tier(x_horizon_tier, principal)
    _require_resident(
        resident_id,
        tier,
        _scoped_resident_id(x_horizon_resident_id, principal),
        x_horizon_verification_id,
    )
    try:
        return _resident_context(
            resident_id,
            tier=tier,
            scoped_resident_id=_scoped_resident_id(x_horizon_resident_id, principal),
            verification_id=x_horizon_verification_id,
        )
    except StoreNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PropertyApiError as exc:
        raise HTTPException(status_code=503, detail="property API is temporarily unavailable") from exc


@app.get("/api/residents/{resident_id}/maintenance")
def maintenance_status(
    resident_id: str,
    x_horizon_tier: Annotated[str | None, Header()] = None,
    x_horizon_resident_id: Annotated[str | None, Header()] = None,
    x_horizon_verification_id: Annotated[str | None, Header()] = None,
    principal: Principal | None = Depends(require_http_auth),
) -> dict[str, object]:
    tier = _tier(x_horizon_tier, principal)
    _require_resident(
        resident_id,
        tier,
        _scoped_resident_id(x_horizon_resident_id, principal),
        x_horizon_verification_id,
    )
    client = _property_api_client()
    if client is not None:
        try:
            return client.maintenance(
                resident_id,
                tier=tier.value,
                scoped_resident_id=_scoped_resident_id(x_horizon_resident_id, principal),
                verification_id=x_horizon_verification_id,
            )
        except PropertyApiError as exc:
            raise HTTPException(status_code=503, detail="property API is temporarily unavailable") from exc
    return {"work_orders": [item.model_dump(mode="json") for item in store.list_work_orders(resident_id)]}


@app.post("/api/residents/{resident_id}/maintenance", status_code=status.HTTP_201_CREATED)
def create_maintenance(
    resident_id: str,
    request: MaintenanceRequest,
    x_horizon_tier: Annotated[str | None, Header()] = None,
    x_horizon_resident_id: Annotated[str | None, Header()] = None,
    x_horizon_verification_id: Annotated[str | None, Header()] = None,
    principal: Principal | None = Depends(require_http_auth),
) -> dict[str, object]:
    tier = _tier(x_horizon_tier, principal)
    _require_resident(
        resident_id,
        tier,
        _scoped_resident_id(x_horizon_resident_id, principal),
        x_horizon_verification_id,
        "maintenance.write",
    )
    try:
        if request.allow_duplicate and tier not in {AuthorizationTier.SUPERVISOR, AuthorizationTier.ADMINISTRATOR}:
            raise HTTPException(status_code=403, detail="duplicate override requires supervisor authorization")
        client = _property_api_client()
        if client is not None:
            return client.create_maintenance(
                resident_id,
                request.model_dump(mode="json"),
                tier=tier.value,
                scoped_resident_id=_scoped_resident_id(x_horizon_resident_id, principal),
                verification_id=x_horizon_verification_id,
            )
        return store.create_work_order(resident_id, request).model_dump(mode="json")
    except StoreNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except IdempotencyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PropertyApiError as exc:
        raise HTTPException(status_code=503, detail="property API is temporarily unavailable") from exc


@app.get("/api/operations")
def operations(principal: Principal | None = Depends(require_http_auth)) -> dict[str, object]:
    return {
        "health": {"connect": "ready", "cases": "ready", "agentcore": "ready", "property_api": "ready"},
        "access_profiles": [
            {"name": "Maintenance CSR", "tag": "horizon:case-type=maintenance", "scope": "Case"},
            {"name": "Billing CSR", "tag": "horizon:case-type=billing", "scope": "Case"},
            {"name": "Supervisor", "tag": "all configured case tags", "scope": "Case"},
        ],
        "audit": [
            {"time": "10:44:12", "actor": "csr-maya", "action": "AgentCore tool", "result": "approved"},
            {"time": "10:43:58", "actor": "supervisor-1", "action": "Case tag review", "result": "maintenance"},
        ],
    }


@app.get("/api/operations/cases")
def operations_cases(
    limit: int = Query(default=50, ge=1, le=100),
    principal: Principal | None = Depends(require_http_auth),
) -> dict[str, object]:
    """Return read-only Connect Cases with their related contact media."""

    _require_operations_access(principal)
    try:
        return _case_media_reader().list_cases(limit)
    except (CaseMediaConfigurationError, CaseMediaServiceError) as exc:
        raise _case_media_failure(exc) from exc


@app.get("/api/operations/cases/{case_id}")
def operations_case(
    case_id: str,
    principal: Principal | None = Depends(require_http_auth),
) -> dict[str, object]:
    """Return one Connect Case and all linked contacts, transcripts, and recordings."""

    _require_operations_access(principal)
    try:
        return {
            "source": "amazon-connect-cases",
            "case": _case_media_reader().get_case(case_id),
        }
    except (CaseMediaConfigurationError, CaseMediaServiceError) as exc:
        raise _case_media_failure(exc) from exc


WEB_DIST = Path(__file__).resolve().parents[1] / "web" / "dist"


def _web_console_enabled() -> bool:
    return (WEB_DIST / "index.html").is_file()


@app.get("/", include_in_schema=False)
def root():
    """Serve the bundled console directly from the application Function URL."""

    if _web_console_enabled():
        return FileResponse(
            WEB_DIST / "index.html",
            media_type="text/html",
            headers={"Cache-Control": "no-store, max-age=0"},
        )
    return {
        "name": "horizon-application-api",
        "status": "ok",
        "auth_required": auth_required(),
    }


if _web_console_enabled():
    # API routes are registered above this fallback mount.  The Function URL
    # serves the built console and its assets from the same Lambda origin.
    app.mount("/", StaticFiles(directory=str(WEB_DIST), html=True), name="horizon-web")


try:
    from mangum import Mangum

    handler = Mangum(app)
except ImportError:  # pragma: no cover
    handler = None

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from property_system import api
from property_system.fixtures import build_seed_store
from property_system.models import MaintenanceCategory, MaintenanceRequest, Severity
from property_system.store import IdempotencyConflict


def test_seed_is_deterministic_for_identity_records() -> None:
    first = build_seed_store("test-seed").snapshot()
    second = build_seed_store("test-seed").snapshot()
    assert first == second
    assert first["residents"] == 4
    assert first["work_orders"] == 2


def test_phone_identification_does_not_expose_verification_code() -> None:
    store = build_seed_store()
    matches = store.find_by_phone("+1 (919) 555-0111")
    assert len(matches) == 1
    assert not hasattr(matches[0], "verification_code")
    assert matches[0].phone_last_four == "0111"


def test_verification_scopes_resident_data_and_work_order_creation() -> None:
    store = build_seed_store()
    context = store.verify("resident-001", "4172", "demo-actor")
    store.require_verification(context.verification_id, "resident-001", "maintenance.write")
    result = store.create_work_order(
        "resident-001",
        MaintenanceRequest(
            description="The bathroom exhaust fan is not working.",
            category=MaintenanceCategory.ELECTRICAL,
            severity=Severity.NORMAL,
            idempotency_key="demo-request-001",
        ),
    )
    assert result.work_order.resident_id == "resident-001"
    assert not result.duplicate
    assert result.work_order.status.value == "scheduled"
    assert result.work_order.scheduled_for is not None


def test_duplicate_idempotency_key_returns_original_work_order() -> None:
    store = build_seed_store()
    first = store.create_work_order(
        "resident-003",
        MaintenanceRequest(
            description="The dishwasher is leaking.",
            category=MaintenanceCategory.APPLIANCE,
            idempotency_key="same-request",
        ),
    )
    second = store.create_work_order(
        "resident-003",
        MaintenanceRequest(
            description="The dishwasher is leaking.",
            category=MaintenanceCategory.APPLIANCE,
            idempotency_key="same-request",
        ),
    )
    assert second.duplicate
    assert second.duplicate_reason == "idempotency_key"
    assert first.work_order.work_order_id == second.work_order.work_order_id

    with pytest.raises(IdempotencyConflict):
        store.create_work_order(
            "resident-003",
            MaintenanceRequest(
                description="A different description must not reuse the request key.",
                category=MaintenanceCategory.APPLIANCE,
                idempotency_key="same-request",
            ),
        )


def test_idempotency_keys_are_scoped_to_resident() -> None:
    store = build_seed_store()
    first = store.create_work_order(
        "resident-003",
        MaintenanceRequest(
            description="The dishwasher is leaking.",
            category=MaintenanceCategory.APPLIANCE,
            idempotency_key="shared-key",
        ),
    )
    second = store.create_work_order(
        "resident-004",
        MaintenanceRequest(
            description="The dishwasher is leaking.",
            category=MaintenanceCategory.APPLIANCE,
            idempotency_key="shared-key",
        ),
    )
    assert first.work_order.resident_id == "resident-003"
    assert second.work_order.resident_id == "resident-004"
    assert not second.duplicate


def test_deployed_property_api_does_not_trust_request_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "dev")
    monkeypatch.setenv("HORIZON_PROPERTY_AUTH_REQUIRED", "true")
    client = TestClient(api.app)

    response = client.get(
        "/residents/resident-001",
        headers={"x-horizon-tier": "administrator"},
    )

    assert response.status_code == 401


def test_local_property_api_keeps_demo_header_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "local")
    monkeypatch.delenv("HORIZON_PROPERTY_AUTH_REQUIRED", raising=False)
    client = TestClient(api.app)

    response = client.get(
        "/residents/resident-001",
        headers={"x-horizon-tier": "csr_assisted"},
    )

    assert response.status_code == 200
    assert response.json()["resident"]["resident_id"] == "resident-001"


def test_property_api_uses_verified_iam_principal_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_PROPERTY_AUTH_REQUIRED", "true")
    monkeypatch.setenv(
        "HORIZON_PROPERTY_SERVICE_PRINCIPAL_ARN",
        "arn:aws:iam::123456789012:role/horizon-voice",
    )
    request = Request(
        {
            "type": "http",
            "aws.event": {
                "requestContext": {
                    "authorizer": {
                        "iam": {"userArn": "arn:aws:iam::123456789012:role/horizon-voice"}
                    }
                }
            },
        }
    )

    assert api._require_api_access(request) == "arn:aws:iam::123456789012:role/horizon-voice"

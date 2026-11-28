import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from apps.api import app as application
from apps.api.auth import Principal


def test_application_api_rejects_unverified_resident_context() -> None:
    with pytest.raises(HTTPException) as raised:
        application.resident_context("resident-001", "verified_resident", "resident-001", None)
    assert raised.value.status_code == 403


def test_application_api_verification_returns_only_public_identity_fields() -> None:
    result = application.verify_resident("resident-004", {"verification_code": "1940"}, "web-test")
    assert result["resident"]["resident_id"] == "resident-004"
    assert "verification_code" not in result["resident"]


def test_operations_view_exposes_case_tag_boundary() -> None:
    result = application.operations()
    assert any(item["scope"] == "Case" for item in result["access_profiles"])


def test_dashboard_reads_work_orders_from_remote_property_api(monkeypatch: pytest.MonkeyPatch) -> None:
    class _PropertyApi:
        def maintenance(self, resident_id: str, *, tier: str):
            assert resident_id == "resident-001"
            assert tier == "csr_assisted"
            return {"work_orders": [{"work_order_id": "wo-remote-001"}]}

    monkeypatch.setenv("HORIZON_PROPERTY_API_URL", "https://property.example.invalid")
    monkeypatch.setattr(application, "_property_api_client", lambda: _PropertyApi())

    result = application.dashboard()

    assert result["work_orders"] == [{"work_order_id": "wo-remote-001"}]


def test_deployed_application_requires_cognito_for_api_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_AUTH_REQUIRED", "true")
    client = TestClient(application.app)

    assert client.get("/healthz").status_code == 200
    assert client.get("/").status_code == 200
    assert client.get("/api/dashboard", headers={"x-horizon-tier": "administrator"}).status_code == 401
    assert client.get("/auth/me").status_code == 401


def test_local_auth_mode_returns_a_synthetic_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HORIZON_AUTH_REQUIRED", raising=False)
    response = TestClient(application.app).get("/auth/me")

    assert response.status_code == 200
    assert response.json()["auth_required"] is False


def test_auth_config_exposes_public_managed_login_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_AUTH_REQUIRED", "true")
    monkeypatch.setenv("HORIZON_COGNITO_HOSTED_UI_URL", "https://horizon.example.auth.us-east-1.amazoncognito.com")
    monkeypatch.setenv("HORIZON_COGNITO_CLIENT_ID", "client-123")

    response = TestClient(application.app).get("/auth/config")

    assert response.status_code == 200
    assert response.json() == {
        "auth_required": True,
        "hosted_ui_url": "https://horizon.example.auth.us-east-1.amazoncognito.com",
        "client_id": "client-123",
    }


def test_case_media_routes_are_read_only_and_do_not_expose_property_context(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Reader:
        def list_cases(self, limit: int):
            return {
                "source": "amazon-connect-cases",
                "count": 1,
                "cases": [{"case_id": "case-001", "contacts": [], "tags": {"type": "maintenance"}}],
            }

        def get_case(self, case_id: str):
            return {"case_id": case_id, "contacts": [], "tags": {"type": "maintenance"}}

    monkeypatch.delenv("HORIZON_AUTH_REQUIRED", raising=False)
    monkeypatch.setattr(application, "_case_media_reader", lambda: _Reader())
    client = TestClient(application.app)

    listed = client.get("/api/operations/cases")
    detail = client.get("/api/operations/cases/case-001")

    assert listed.status_code == 200
    assert listed.json()["cases"][0]["case_id"] == "case-001"
    assert detail.status_code == 200
    assert detail.json()["case"]["case_id"] == "case-001"
    assert "resident" not in detail.json()["case"]
    assert "work_order" not in detail.json()["case"]


def test_case_media_routes_allow_any_authenticated_cognito_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_AUTH_REQUIRED", "true")
    monkeypatch.setattr(
        application,
        "_case_media_reader",
        lambda: type("Reader", (), {"list_cases": lambda self, limit: {"count": 0, "cases": []}})(),
    )
    resident_principal = Principal(
        subject="resident-sub",
        username="resident",
        email="resident@example.synthetic",
        groups=frozenset({"horizon-resident"}),
        claims={},
    )

    result = application.operations_cases(principal=resident_principal)

    assert result == {"count": 0, "cases": []}

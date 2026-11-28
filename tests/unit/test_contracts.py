from datetime import datetime, timezone

import pytest

from contracts.models import ActorContext, AuthorizationTier, RequestEnvelope, ResponseEnvelope
from contracts.serialization import contains_hidden_state, to_observable


def actor() -> ActorContext:
    return ActorContext(
        actor_id="resident-demo-001",
        actor_type="resident",
        authorization_tier=AuthorizationTier.VERIFIED_RESIDENT,
        resident_id="resident-001",
        verification_id="verification-001",
    )


def test_request_envelope_requires_timezone() -> None:
    envelope = RequestEnvelope(correlation_id="contact-001", actor=actor(), data={"intent": "status"})
    assert envelope.schema_version == "horizon.v1"
    assert envelope.requested_at.tzinfo is not None


def test_request_envelope_rejects_naive_timestamp() -> None:
    with pytest.raises(ValueError, match="timezone"):
        RequestEnvelope(
            correlation_id="contact-001",
            actor=actor(),
            data={},
            requested_at=datetime(2026, 1, 1),
        )


def test_request_envelope_rejects_unknown_schema_version() -> None:
    with pytest.raises(ValueError, match="unsupported schema version"):
        RequestEnvelope(
            correlation_id="contact-001",
            actor=actor(),
            data={},
            schema_version="horizon.v0",
        )


def test_observable_serialization_redacts_and_drops_hidden_state() -> None:
    value = to_observable({"token": "secret", "ground_truth": "hidden", "nested": {"ok": 1}})
    assert value == {"token": "[REDACTED]", "nested": {"ok": 1}}
    assert not contains_hidden_state(value)


def test_response_envelope_has_audit_and_evidence_slots() -> None:
    response = ResponseEnvelope(
        request_id="8a50cf50-2f8b-4d32-9bb3-54cc0f9e5ac4",
        correlation_id="contact-001",
        status="ok",
        evidence_ids=["case:001"],
    )
    assert response.evidence_ids == ["case:001"]

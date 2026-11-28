"""Small, explicit contracts shared across Horizon boundaries."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Generic, TypeVar
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

SCHEMA_VERSION = "horizon.v1"


class SchemaError(ValueError):
    """Raised when a request violates a Horizon contract."""


class AuthorizationTier(StrEnum):
    PUBLIC = "public"
    VERIFIED_RESIDENT = "verified_resident"
    CSR_ASSISTED = "csr_assisted"
    SUPERVISOR = "supervisor"
    ADMINISTRATOR = "administrator"


class HorizonModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ActorContext(HorizonModel):
    actor_id: str = Field(min_length=1, max_length=128)
    actor_type: str = Field(min_length=1, max_length=64)
    authorization_tier: AuthorizationTier
    resident_id: str | None = None
    case_id: str | None = None
    contact_id: str | None = None
    verification_id: str | None = None


PayloadT = TypeVar("PayloadT")


class RequestEnvelope(HorizonModel, Generic[PayloadT]):
    request_id: UUID = Field(default_factory=uuid4)
    correlation_id: str = Field(min_length=1, max_length=128)
    schema_version: str = SCHEMA_VERSION
    requested_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    actor: ActorContext
    data: PayloadT
    idempotency_key: str | None = Field(default=None, max_length=256)

    @field_validator("requested_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("requested_at must include a timezone")
        return value

    @field_validator("schema_version")
    @classmethod
    def require_supported_schema(cls, value: str) -> str:
        if value != SCHEMA_VERSION:
            raise ValueError(f"unsupported schema version: {value}")
        return value


class ResponseEnvelope(HorizonModel):
    request_id: UUID
    correlation_id: str
    schema_version: str = SCHEMA_VERSION
    observed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    status: str
    data: Any = None
    evidence_ids: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    audit_reference: str | None = None


class CaseLink(HorizonModel):
    connect_case_id: str = Field(min_length=1, max_length=128)
    resident_id: str = Field(min_length=1, max_length=128)
    work_order_id: str | None = None
    contact_ids: list[str] = Field(default_factory=list)
    case_type: str = Field(min_length=1, max_length=64)
    access_tags: list[str] = Field(default_factory=list)
    correlation_version: str = SCHEMA_VERSION


class HealthResponse(HorizonModel):
    name: str
    status: str
    version: str
    environment: str

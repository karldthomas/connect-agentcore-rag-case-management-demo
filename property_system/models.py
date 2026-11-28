"""Property-management domain models and API DTOs."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class DomainModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class MaintenanceCategory(StrEnum):
    HVAC = "hvac"
    PLUMBING = "plumbing"
    ELECTRICAL = "electrical"
    APPLIANCE = "appliance"
    GENERAL = "general"


class Severity(StrEnum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    EMERGENCY = "emergency"


class LeaseStatus(StrEnum):
    ACTIVE = "active"
    EXPIRED = "expired"
    PENDING_RENEWAL = "pending_renewal"


class WorkOrderStatus(StrEnum):
    OPEN = "open"
    SCHEDULED = "scheduled"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class TransactionStatus(StrEnum):
    POSTED = "posted"
    PENDING = "pending"
    DISPUTED = "disputed"


class Property(DomainModel):
    property_id: str
    name: str
    address: str
    office_phone: str
    emergency_guidance: str


class Unit(DomainModel):
    unit_id: str
    property_id: str
    unit_number: str
    bedrooms: int = Field(ge=0, le=12)
    occupied: bool = True


class Resident(DomainModel):
    resident_id: str
    first_name: str
    last_name: str
    phone: str
    email: str
    property_id: str
    unit_id: str
    account_id: str
    verification_code: str = Field(min_length=4, max_length=12)
    preferred_language: str = "en-US"


class Lease(DomainModel):
    lease_id: str
    resident_id: str
    unit_id: str
    start_date: str
    expiration_date: str
    monthly_rent: int = Field(ge=0)
    status: LeaseStatus
    renewal_eligible: bool


class Transaction(DomainModel):
    transaction_id: str
    account_id: str
    posted_at: datetime
    description: str
    amount_cents: int
    status: TransactionStatus


class Account(DomainModel):
    account_id: str
    resident_id: str
    balance_cents: int
    currency: str = "USD"
    transactions: list[Transaction] = Field(default_factory=list)


class WorkOrder(DomainModel):
    work_order_id: str
    resident_id: str
    property_id: str
    unit_id: str
    category: MaintenanceCategory
    description: str = Field(min_length=1, max_length=4000)
    severity: Severity
    status: WorkOrderStatus
    assigned_department: str
    created_at: datetime
    updated_at: datetime
    scheduled_for: str | None = None
    technician: str | None = None
    idempotency_key: str | None = None


class VerificationContext(DomainModel):
    verification_id: str
    resident_id: str
    actor_id: str
    verified_at: datetime
    expires_at: datetime
    scopes: list[str] = Field(default_factory=lambda: ["resident.read", "maintenance.write"])


class MaintenanceRequest(DomainModel):
    description: str = Field(min_length=1, max_length=4000)
    category: MaintenanceCategory
    severity: Severity = Severity.NORMAL
    idempotency_key: str | None = Field(default=None, max_length=256)
    allow_duplicate: bool = False


class PublicResident(DomainModel):
    resident_id: str
    first_name: str
    last_name: str
    phone_last_four: str
    property_id: str
    unit_id: str


class WorkOrderResult(DomainModel):
    work_order: WorkOrder
    duplicate: bool = False
    duplicate_reason: str | None = None


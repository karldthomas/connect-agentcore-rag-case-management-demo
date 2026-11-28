"""Thread-safe local store with deterministic authorization boundaries."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from threading import RLock
from uuid import uuid4

from .models import (
    Account,
    Lease,
    MaintenanceRequest,
    PublicResident,
    Property,
    Resident,
    Unit,
    VerificationContext,
    WorkOrder,
    WorkOrderResult,
    WorkOrderStatus,
)


class StoreNotFound(LookupError):
    """Requested synthetic business record does not exist."""


class AuthorizationError(PermissionError):
    """The caller is not allowed to access or mutate the requested record."""


class DuplicateWorkOrder(RuntimeError):
    """Raised only when a caller explicitly disallows duplicate work."""


class IdempotencyConflict(RuntimeError):
    """Raised when a key is reused for a different request payload."""


class PropertyStore:
    def __init__(self) -> None:
        self._lock = RLock()
        self.properties: dict[str, Property] = {}
        self.units: dict[str, Unit] = {}
        self.residents: dict[str, Resident] = {}
        self.leases: dict[str, Lease] = {}
        self.accounts: dict[str, Account] = {}
        self.work_orders: dict[str, WorkOrder] = {}
        self._idempotency: dict[tuple[str, str], tuple[str, str]] = {}
        self._verifications: dict[str, VerificationContext] = {}

    def add_property(self, value: Property) -> None:
        with self._lock:
            self.properties[value.property_id] = value

    def add_unit(self, value: Unit) -> None:
        with self._lock:
            self.units[value.unit_id] = value

    def add_resident(self, value: Resident) -> None:
        with self._lock:
            self.residents[value.resident_id] = value

    def add_lease(self, value: Lease) -> None:
        with self._lock:
            self.leases[value.lease_id] = value

    def add_account(self, value: Account) -> None:
        with self._lock:
            self.accounts[value.account_id] = value

    def add_work_order(self, value: WorkOrder) -> None:
        with self._lock:
            self.work_orders[value.work_order_id] = value
            if value.idempotency_key:
                self._idempotency[(value.resident_id, value.idempotency_key)] = (
                    value.work_order_id,
                    self._work_order_fingerprint(value),
                )

    def get_property(self, property_id: str) -> Property:
        try:
            return self.properties[property_id]
        except KeyError as exc:
            raise StoreNotFound(f"property not found: {property_id}") from exc

    def get_unit(self, unit_id: str) -> Unit:
        try:
            return self.units[unit_id]
        except KeyError as exc:
            raise StoreNotFound(f"unit not found: {unit_id}") from exc

    def get_resident(self, resident_id: str) -> Resident:
        try:
            return self.residents[resident_id]
        except KeyError as exc:
            raise StoreNotFound(f"resident not found: {resident_id}") from exc

    def public_resident(self, resident_id: str) -> PublicResident:
        resident = self.get_resident(resident_id)
        return PublicResident(
            resident_id=resident.resident_id,
            first_name=resident.first_name,
            last_name=resident.last_name,
            phone_last_four=resident.phone[-4:],
            property_id=resident.property_id,
            unit_id=resident.unit_id,
        )

    def find_by_phone(self, phone: str) -> list[PublicResident]:
        normalized = "".join(character for character in phone if character.isdigit())
        with self._lock:
            return [
                self.public_resident(resident.resident_id)
                for resident in self.residents.values()
                if "".join(character for character in resident.phone if character.isdigit()) == normalized
            ]

    def verify(self, resident_id: str, code: str, actor_id: str, ttl_minutes: int = 15) -> VerificationContext:
        resident = self.get_resident(resident_id)
        if code != resident.verification_code:
            raise AuthorizationError("resident verification failed")
        now = datetime.now(timezone.utc)
        context = VerificationContext(
            verification_id=f"verification-{uuid4().hex}",
            resident_id=resident_id,
            actor_id=actor_id,
            verified_at=now,
            expires_at=now + timedelta(minutes=ttl_minutes),
        )
        with self._lock:
            self._verifications[context.verification_id] = context
        return context

    def require_verification(self, verification_id: str, resident_id: str, scope: str) -> VerificationContext:
        with self._lock:
            context = self._verifications.get(verification_id)
        if context is None or context.resident_id != resident_id:
            raise AuthorizationError("a resident verification context is required")
        if context.expires_at <= datetime.now(timezone.utc):
            raise AuthorizationError("resident verification context has expired")
        if scope not in context.scopes:
            raise AuthorizationError(f"verification context lacks scope: {scope}")
        return context

    def get_lease_for_resident(self, resident_id: str) -> Lease:
        for lease in self.leases.values():
            if lease.resident_id == resident_id:
                return lease
        raise StoreNotFound(f"lease not found for resident: {resident_id}")

    def get_account_for_resident(self, resident_id: str) -> Account:
        resident = self.get_resident(resident_id)
        try:
            return self.accounts[resident.account_id]
        except KeyError as exc:
            raise StoreNotFound(f"account not found: {resident.account_id}") from exc

    def list_work_orders(self, resident_id: str) -> list[WorkOrder]:
        with self._lock:
            return sorted(
                (work_order for work_order in self.work_orders.values() if work_order.resident_id == resident_id),
                key=lambda work_order: work_order.created_at,
                reverse=True,
            )

    def create_work_order(self, resident_id: str, request: MaintenanceRequest) -> WorkOrderResult:
        resident = self.get_resident(resident_id)
        with self._lock:
            fingerprint = self._request_fingerprint(request)
            key = (resident_id, request.idempotency_key) if request.idempotency_key else None
            if key and key in self._idempotency:
                existing_id, existing_fingerprint = self._idempotency[key]
                if existing_fingerprint != fingerprint:
                    raise IdempotencyConflict(
                        "idempotency key was already used for a different maintenance request"
                    )
                existing = self.work_orders[existing_id]
                return WorkOrderResult(work_order=existing, duplicate=True, duplicate_reason="idempotency_key")
            if not request.allow_duplicate:
                active = next(
                    (
                        work_order
                        for work_order in self.work_orders.values()
                        if work_order.resident_id == resident_id
                        and work_order.category == request.category
                        and work_order.status in {
                            WorkOrderStatus.OPEN,
                            WorkOrderStatus.SCHEDULED,
                            WorkOrderStatus.IN_PROGRESS,
                        }
                    ),
                    None,
                )
                if active is not None:
                    return WorkOrderResult(
                        work_order=active,
                        duplicate=True,
                        duplicate_reason="active_work_order_same_category",
                    )
            now = datetime.now(timezone.utc)
            work_order = WorkOrder(
                work_order_id=f"wo-{uuid4().hex[:12]}",
                resident_id=resident_id,
                property_id=resident.property_id,
                unit_id=resident.unit_id,
                category=request.category,
                description=request.description,
                severity=request.severity,
                status=WorkOrderStatus.SCHEDULED,
                assigned_department="maintenance",
                created_at=now,
                updated_at=now,
                scheduled_for=(now + timedelta(hours=48)).isoformat(),
                idempotency_key=request.idempotency_key,
            )
            self.work_orders[work_order.work_order_id] = work_order
            if request.idempotency_key:
                self._idempotency[key] = (work_order.work_order_id, fingerprint)
            return WorkOrderResult(work_order=work_order)

    @staticmethod
    def _request_fingerprint(request: MaintenanceRequest) -> str:
        payload = {
            "description": request.description,
            "category": request.category.value,
            "severity": request.severity.value,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

    @staticmethod
    def _work_order_fingerprint(work_order: WorkOrder) -> str:
        payload = {
            "description": work_order.description,
            "category": work_order.category.value,
            "severity": work_order.severity.value,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "properties": len(self.properties),
                "units": len(self.units),
                "residents": len(self.residents),
                "leases": len(self.leases),
                "accounts": len(self.accounts),
                "work_orders": len(self.work_orders),
            }

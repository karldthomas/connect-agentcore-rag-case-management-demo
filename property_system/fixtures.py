"""Deterministic synthetic fixtures for the Horizon demonstration."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from .models import (
    Account,
    Lease,
    LeaseStatus,
    MaintenanceCategory,
    Property,
    Resident,
    Severity,
    Transaction,
    TransactionStatus,
    Unit,
    WorkOrder,
    WorkOrderStatus,
)
from .store import PropertyStore


def _id(seed: str, kind: str, value: str) -> str:
    return f"{kind}-{uuid5(NAMESPACE_URL, f'horizon:{seed}:{kind}:{value}').hex[:12]}"


def build_seed_store(seed: str = "horizon-v1") -> PropertyStore:
    store = PropertyStore()
    properties = [
        Property(
            property_id="property-lakeview",
            name="Lakeview Commons",
            address="100 Lakeview Drive, Raleigh, NC 27601",
            office_phone="+19195550100",
            emergency_guidance="For flooding, fire, gas odor, or no heat in freezing weather, call emergency maintenance immediately.",
        ),
        Property(
            property_id="property-oakridge",
            name="Oakridge Terrace",
            address="200 Oakridge Road, Raleigh, NC 27605",
            office_phone="+19195550101",
            emergency_guidance="Call emergency maintenance for active water leaks, electrical hazards, or loss of heat.",
        ),
        Property(
            property_id="property-riverbend",
            name="Riverbend Flats",
            address="300 Riverbend Avenue, Durham, NC 27701",
            office_phone="+19195550102",
            emergency_guidance="Use the emergency maintenance line for conditions that threaten safety or cause active property damage.",
        ),
    ]
    for property_record in properties:
        store.add_property(property_record)

    resident_specs = [
        ("resident-001", "Maya", "Chen", "+19195550111", "maya.chen@example.synthetic", "property-lakeview", "101", "ACC-001", "4172", "active"),
        ("resident-002", "Jordan", "Williams", "+19195550122", "jordan.williams@example.synthetic", "property-oakridge", "204", "ACC-002", "5298", "pending_renewal"),
        ("resident-003", "Sam", "Rivera", "+19195550133", "sam.rivera@example.synthetic", "property-riverbend", "305", "ACC-003", "8031", "active"),
        ("resident-004", "Avery", "Patel", "+19195550144", "avery.patel@example.synthetic", "property-lakeview", "101", "ACC-004", "1940", "active"),
    ]
    for resident_id, first, last, phone, email, property_id, unit_number, account_id, code, lease_status in resident_specs:
        unit_id = _id(seed, "unit", f"{property_id}:{unit_number}:{resident_id}")
        store.add_unit(Unit(unit_id=unit_id, property_id=property_id, unit_number=unit_number, bedrooms=2))
        store.add_resident(
            Resident(
                resident_id=resident_id,
                first_name=first,
                last_name=last,
                phone=phone,
                email=email,
                property_id=property_id,
                unit_id=unit_id,
                account_id=account_id,
                verification_code=code,
            )
        )
        lease_id = _id(seed, "lease", resident_id)
        store.add_lease(
            Lease(
                lease_id=lease_id,
                resident_id=resident_id,
                unit_id=unit_id,
                start_date="2025-07-01",
                expiration_date="2026-06-30" if lease_status != "active" else "2027-06-30",
                monthly_rent=185000 if resident_id == "resident-001" else 172500,
                status=LeaseStatus(lease_status),
                renewal_eligible=lease_status in {"active", "pending_renewal"},
            )
        )
        posted = Transaction(
            transaction_id=_id(seed, "transaction", f"{account_id}:rent"),
            account_id=account_id,
            posted_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
            description="Monthly rent",
            amount_cents=185000 if resident_id == "resident-001" else 172500,
            status=TransactionStatus.POSTED,
        )
        store.add_account(Account(account_id=account_id, resident_id=resident_id, balance_cents=0, transactions=[posted]))

    resident_001 = store.get_resident("resident-001")
    now = datetime(2026, 11, 20, 14, 30, tzinfo=timezone.utc)
    store.add_work_order(
        WorkOrder(
            work_order_id="wo-existing-001",
            resident_id=resident_001.resident_id,
            property_id=resident_001.property_id,
            unit_id=resident_001.unit_id,
            category=MaintenanceCategory.HVAC,
            description="Bedroom air conditioner is making a loud noise and cooling intermittently.",
            severity=Severity.HIGH,
            status=WorkOrderStatus.SCHEDULED,
            assigned_department="maintenance",
            created_at=now,
            updated_at=now,
            scheduled_for="2026-11-27T10:00:00-05:00",
            technician="Taylor Brooks",
        )
    )
    store.add_work_order(
        WorkOrder(
            work_order_id="wo-completed-002",
            resident_id="resident-002",
            property_id=store.get_resident("resident-002").property_id,
            unit_id=store.get_resident("resident-002").unit_id,
            category=MaintenanceCategory.PLUMBING,
            description="Kitchen faucet leak repaired.",
            severity=Severity.NORMAL,
            status=WorkOrderStatus.COMPLETED,
            assigned_department="maintenance",
            created_at=datetime(2026, 10, 2, tzinfo=timezone.utc),
            updated_at=datetime(2026, 10, 3, tzinfo=timezone.utc),
            technician="Morgan Lee",
        )
    )
    return store


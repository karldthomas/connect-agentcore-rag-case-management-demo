"""Durable, idempotent post-interaction correlation worker.

This Lambda sits after the resident interaction has been handled by Amazon
Connect and its Case workflow.  The ``07-workflow`` Step Functions state
machine invokes it twice::

    completed contact -> enrich interaction -> write Case/contact link

The worker records derived processing and correlation state in DynamoDB so
later operations can connect a Connect contact to its owning Case and safely
retry a stage.  It does not own the resident record, create a second work-
order store, or mutate the Connect Case itself; Amazon Connect Cases remains
the customer-service source of truth.  The upstream event or state-machine
execution supplies the ``contact_id`` and, when available, ``case_id``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
from typing import Any

from botocore.exceptions import ClientError


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _idempotency_key(contact_id: str, case_id: str, stage: str) -> str:
    digest = hashlib.sha256(f"{contact_id}:{case_id}:{stage}".encode("utf-8")).hexdigest()[:16]
    return f"horizon-{digest}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dynamo_resource() -> Any:
    import boto3

    return boto3.resource("dynamodb")


def _put_once(table: Any, key_name: str, item: dict[str, Any]) -> bool:
    """Write a correlation record once; identical retries are successful no-ops.

    Step Functions or an event delivery service may retry a task after a
    timeout.  DynamoDB's conditional put turns that at-least-once execution
    model into an idempotent stage result without making a duplicate Case or
    contact link.
    """

    try:
        table.put_item(
            Item=item,
            ConditionExpression=f"attribute_not_exists({key_name})",
        )
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    del context
    # The state machine passes the identifiers from the completed Connect
    # interaction.  This worker correlates those identifiers; it is not the
    # authorization or Case-creation boundary used during the live contact.
    event = event if isinstance(event, dict) else {}
    contact_id = str(event.get("contact_id") or event.get("ContactId") or "").strip()
    case_id = str(event.get("case_id") or event.get("CaseId") or "").strip()
    stage = str(event.get("stage") or "enrich").strip().lower()
    if not contact_id:
        raise ValueError("contact_id is required")
    if stage not in {"enrich", "writeback"}:
        raise ValueError("stage must be enrich or writeback")
    if stage == "writeback" and not case_id:
        raise ValueError("case_id is required for writeback")

    # Include the stage because enrichment and link writeback are independent
    # durable steps and may be retried separately.
    key = _idempotency_key(contact_id, case_id, stage)
    interaction_table_name = _env("HORIZON_INTERACTION_TABLE")
    case_link_table_name = _env("HORIZON_CASE_LINK_TABLE")
    if not interaction_table_name or not case_link_table_name:
        # The local harness has no DynamoDB tables. Make the non-durable mode
        # explicit instead of reporting that the workflow completed.
        return {
            "status": "dry_run",
            "stage": stage,
            "idempotency_key": key,
            "contact_id": contact_id,
            "case_id": case_id,
            "next": "writeback" if stage == "enrich" else "complete",
        }

    resource = _dynamo_resource()
    if stage == "enrich":
        # This is derived workflow/audit state keyed by Connect contact.  It
        # records that post-interaction processing reached this stage; it does
        # not replace the contact transcript or the Connect Case record.
        applied = _put_once(
            resource.Table(interaction_table_name),
            "ContactId",
            {
                "ContactId": contact_id,
                "CaseId": case_id,
                "Stage": stage,
                "Status": "enriched",
                "IdempotencyKey": key,
                "UpdatedAt": _now(),
            },
        )
        return {
            "status": "ok",
            "stage": stage,
            "applied": applied,
            "idempotency_key": key,
            "contact_id": contact_id,
            "case_id": case_id,
            "next": "writeback",
        }

    # "writeback" means writing the correlation record keyed by the owning
    # Connect Case.  It does not write Case fields, comments, Tasks, or work
    # orders; those remain owned by the relevant Connect/application boundary.
    applied = _put_once(
        resource.Table(case_link_table_name),
        "ConnectCaseId",
        {
            "ConnectCaseId": case_id,
            "ContactId": contact_id,
            "Stage": stage,
            "Status": "linked",
            "IdempotencyKey": key,
            "UpdatedAt": _now(),
        },
    )
    return {
        "status": "ok",
        "stage": stage,
        "applied": applied,
        "idempotency_key": key,
        "contact_id": contact_id,
        "case_id": case_id,
        "next": "complete",
    }

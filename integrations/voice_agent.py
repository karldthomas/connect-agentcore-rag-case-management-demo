"""Trusted Amazon Connect maintenance transaction boundary.

The native interaction is split across clear boundaries::

    resident -> Connect/Nova Sonic -> Q in Connect
      guidance question -> AgentCore Gateway -> read-only knowledge target
      maintenance request -> explicit confirmation -> Connect return-to-control
                           -> this Lambda -> property API / Profiles / Cases

Connect and Q own the live conversation: they collect the issue, decide when
the resident has explicitly confirmed a maintenance request, and return the
validated action to the contact flow.  This Lambda is the trusted server-side
fulfillment for that action.

The handler has two Connect flow modes:

* the entry/preflight mode returns deterministic routing metadata and leaves
  the conversation to the native Connect/Q path; and
* ``caseAction=create`` validates the action, resolves the synthetic resident
  through the property-management API, checks Connect Cases for an existing
  active work order, and either appends an idempotent Case comment or creates
  the new Case.

The property API supplies resident, property, and unit context.  Customer
Profiles supplies the customer association.  Amazon Connect Cases owns the
durable Case and Case-managed work-order fields.  The local ``work_order``
dictionary is only the payload written into the Case; this module does not
create a second durable work-order store.  The Lambda then links the current
Connect contact to the Case and returns a string map for the flow to confirm
success or route the resident to a CSR.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import boto3

from integrations.property_api import PropertyApiClient, PropertyApiError

LOGGER = logging.getLogger(__name__)
LOGGER.setLevel(logging.INFO)

DEFAULT_DEMO_PHONE = "+19195550111"
DEFAULT_DEMO_RESIDENT_ID = "resident-003"
ALLOWED_CATEGORIES = {"hvac", "plumbing", "electrical", "appliance", "general"}
ALLOWED_SEVERITIES = {"low", "normal", "high", "emergency"}
ACTIVE_WORK_ORDER_STATUSES = {"open", "pending", "scheduled", "in_progress"}
CASE_SEARCH_RETRY_DELAYS_SECONDS = (0.5, 1.0, 2.0)


class VoiceFulfillmentError(RuntimeError):
    """Raised when the trusted Connect transaction cannot be completed safely."""


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _normalize_phone(value: str | None) -> str:
    raw = str(value or "").strip()
    digits = "".join(character for character in raw if character.isdigit())
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    return "+" + digits if digits else ""


def _display_phone(value: str) -> str:
    """Format the callback number so it is short and easy to hear."""

    phone = _normalize_phone(value)
    if len(phone) == 12 and phone.startswith("+1"):
        digits = phone[2:]
        return f"+1 {digits[:3]}-{digits[3:6]}-{digits[6:]}"
    return phone or value.strip()


def _fallback_summary(category: str) -> str:
    return {
        "hvac": "a heating or air-conditioning problem",
        "plumbing": "a plumbing problem",
        "electrical": "an electrical problem",
        "appliance": "an appliance problem",
    }.get(category, "a property maintenance problem")


def _clean_agentcore_summary(value: str, description: str) -> str:
    """Accept only a concise, paraphrased issue summary from the agent."""

    summary = " ".join(str(value or "").split())
    summary = summary.replace("**", "").replace("__", "").strip(" .!?\n\t\"'`")
    for prefix in ("summary:", "caller summary:", "issue summary:", "your issue is", "the issue is"):
        if summary.casefold().startswith(prefix):
            summary = summary[len(prefix):].strip(" .!?\n\t\"'`")
            break
    if not summary:
        return ""
    normalized_description = " ".join(
        description.split()).strip(" .!?\n\t").casefold()
    normalized_summary = summary.casefold()
    if normalized_summary == normalized_description or normalized_description in normalized_summary:
        return ""
    if any(term in normalized_summary for term in ("case", "work order", "phone number", "resident id")):
        return ""
    return summary[:180].rstrip(" .!?\n\t")


def _category(description: str, requested: str) -> str:
    value = requested.lower().strip()
    aliases = {
        "air conditioning": "hvac",
        "air conditioner": "hvac",
        "heating": "hvac",
        "heat": "hvac",
        "water": "plumbing",
        "leak": "plumbing",
        "electric": "electrical",
        "lights": "electrical",
        "washer": "appliance",
        "dryer": "appliance",
        "refrigerator": "appliance",
    }
    value = aliases.get(value, value)
    if value in ALLOWED_CATEGORIES:
        return value
    lowered = description.lower()
    if any(word in lowered for word in ("air conditioner", "a/c", " ac ", "heater", "heating", "furnace", "thermostat")):
        return "hvac"
    if any(word in lowered for word in ("leak", "faucet", "sink", "toilet", "drain", "pipe", "water")):
        return "plumbing"
    if any(word in lowered for word in ("outlet", "breaker", "power", "electrical", "light fixture")):
        return "electrical"
    if any(word in lowered for word in ("refrigerator", "oven", "stove", "dishwasher", "washer", "dryer")):
        return "appliance"
    return "general"


def _severity(description: str, requested: str) -> str:
    value = requested.lower().strip()
    if value in ALLOWED_SEVERITIES:
        return value
    lowered = description.lower()
    if any(word in lowered for word in ("fire", "smoke", "gas odor", "flooding", "flood", "no heat", "sparking", "water leak")):
        return "emergency"
    if any(word in lowered for word in ("cannot", "can't", "not working", "broken", "active leak", "outage")):
        return "high"
    return "normal"


def _http_json(
    method: str,
    url: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    base_url = _property_api_url()
    path = url[len(base_url):] if url.startswith(base_url) else url
    try:
        return PropertyApiClient(
            base_url,
            timeout_seconds=float(_env("HORIZON_PROPERTY_API_TIMEOUT", "8")),
        ).request(method, path, body=body, headers=headers)
    except PropertyApiError as exc:
        raise VoiceFulfillmentError(str(exc)) from exc


def _property_api_url() -> str:
    value = _env("HORIZON_PROPERTY_API_URL").rstrip("/")
    if not value:
        raise VoiceFulfillmentError(
            "HORIZON_PROPERTY_API_URL is not configured")
    return value


def _resident_context(phone: str) -> tuple[dict[str, Any], bool]:
    # Resident identity and property context come from the authoritative
    # synthetic property API.  The IAM-signed service request and its server-
    # side authorization are handled by PropertyApiClient; these headers carry
    # the integration's intended service scope, not browser/model identity.
    base_url = _property_api_url()
    lookup = _http_json(
        "GET", f"{base_url}/residents/by-phone/{quote(phone, safe='')}")
    residents = lookup.get("residents")
    matches = [item for item in residents if isinstance(
        item, dict)] if isinstance(residents, list) else []
    if len(matches) > 1:
        raise VoiceFulfillmentError(
            "the calling number matched more than one synthetic resident")
    used_demo_fallback = False
    if matches:
        resident_id = str(matches[0].get("resident_id") or "").strip()
    else:
        resident_id = _env("HORIZON_DEMO_RESIDENT_ID",
                           DEFAULT_DEMO_RESIDENT_ID)
        used_demo_fallback = True
        # This fallback keeps the fictional demo callable with an unseeded
        # caller number.  It is synthetic fixture behavior.

        LOGGER.info(
            "caller number was not in the fixture; using demo resident context resident_id=%s", resident_id)
    if not resident_id:
        raise VoiceFulfillmentError(
            "property API returned an incomplete resident match")
    context = _http_json(
        "GET",
        f"{base_url}/residents/{quote(resident_id, safe='')}",
        headers={
            "x-horizon-tier": "csr_assisted",
            "x-horizon-resident-id": resident_id,
            "x-horizon-actor": "horizon-connect-agent",
        },
    )
    resident = context.get("resident")
    if not isinstance(resident, dict):
        raise VoiceFulfillmentError(
            "property API did not return resident context")
    return resident, used_demo_fallback


def _case_field_value(field: dict[str, Any]) -> str:
    value = field.get("value")
    if not isinstance(value, dict):
        return ""
    for key in ("stringValue", "userArnValue", "doubleValue", "booleanValue"):
        if key in value and value[key] is not None:
            return str(value[key])
    return ""


def _case_field_map(case: dict[str, Any]) -> dict[str, str]:
    fields = case.get("fields")
    if not isinstance(fields, list):
        return {}
    return {
        str(field["id"]): _case_field_value(field)
        for field in fields
        if isinstance(field, dict) and field.get("id")
    }


def _case_search_field_ids() -> list[str]:
    values = (
        _env("HORIZON_CASE_RESIDENT_ID_FIELD_ID"),
        _env("HORIZON_CASE_PROPERTY_ID_FIELD_ID"),
        _env("HORIZON_CASE_UNIT_ID_FIELD_ID"),
        _env("HORIZON_CASE_WORK_ORDER_ID_FIELD_ID"),
        _env("HORIZON_CASE_WORK_ORDER_STATUS_FIELD_ID"),
        _env("HORIZON_CASE_SCHEDULED_FOR_FIELD_ID"),
        _env("HORIZON_CASE_TECHNICIAN_FIELD_ID"),
        _env("HORIZON_CASE_ISSUE_CATEGORY_FIELD_ID"),
        _env("HORIZON_CASE_ISSUE_DESCRIPTION_FIELD_ID"),
        _env("HORIZON_CASE_URGENCY_FIELD_ID"),
    )
    return list(dict.fromkeys(value for value in values if value))


def _active_work_order(
    resident_id: str,
    cases_client: Any,
    *,
    expected_work_order_id: str = "",
    active_only: bool = True,
    retry_delays_seconds: tuple[float, ...] | None = None,
) -> dict[str, Any] | None:
    """Find a resident's active or request-correlated work order in Cases.

    Connect Cases is searched instead of a property-system work-order table
    because the Case fields are the durable source of truth for this workflow.
    The bounded retry loop handles the short period in which a newly created
    Case may not yet be visible to ``SearchCases``.
    """

    domain_id = _env("HORIZON_CASES_DOMAIN_ID")
    resident_field_id = _env("HORIZON_CASE_RESIDENT_ID_FIELD_ID")
    work_order_field_id = _env("HORIZON_CASE_WORK_ORDER_ID_FIELD_ID")
    if not domain_id or not resident_field_id or not work_order_field_id:
        return None

    retry_delays = CASE_SEARCH_RETRY_DELAYS_SECONDS if retry_delays_seconds is None else retry_delays_seconds
    for attempt in range(len(retry_delays) + 1):
        next_token = ""
        while True:
            request: dict[str, Any] = {
                "domainId": domain_id,
                "maxResults": 100,
                "filter": {
                    "field": {
                        "equalTo": {
                            "id": resident_field_id,
                            "value": {"stringValue": resident_id},
                        }
                    }
                },
                "fields": [{"id": field_id} for field_id in _case_search_field_ids()],
            }
            if next_token:
                request["nextToken"] = next_token
            response = cases_client.search_cases(**request)
            for case in response.get("cases") or []:
                if not isinstance(case, dict):
                    continue
                fields = _case_field_map(case)
                if fields.get(resident_field_id) != resident_id:
                    continue
                work_order_id = fields.get(work_order_field_id, "").strip()
                if not work_order_id or (expected_work_order_id and work_order_id != expected_work_order_id):
                    continue
                status_field_id = _env(
                    "HORIZON_CASE_WORK_ORDER_STATUS_FIELD_ID")
                status = (fields.get(status_field_id, "")
                          if status_field_id else "").strip().lower() or "scheduled"
                if active_only and status not in ACTIVE_WORK_ORDER_STATUSES:
                    continue
                scheduled_field_id = _env(
                    "HORIZON_CASE_SCHEDULED_FOR_FIELD_ID")
                technician_field_id = _env("HORIZON_CASE_TECHNICIAN_FIELD_ID")
                description_field_id = _env(
                    "HORIZON_CASE_ISSUE_DESCRIPTION_FIELD_ID")
                category_field_id = _env(
                    "HORIZON_CASE_ISSUE_CATEGORY_FIELD_ID")
                urgency_field_id = _env("HORIZON_CASE_URGENCY_FIELD_ID")
                return {
                    "case_id": str(case.get("caseId") or ""),
                    "case_arn": str(case.get("caseArn") or ""),
                    "work_order_id": work_order_id,
                    "resident_id": resident_id,
                    "status": status,
                    "scheduled_for": fields.get(scheduled_field_id, "") if scheduled_field_id else "",
                    "technician": fields.get(technician_field_id, "") if technician_field_id else "",
                    "description": fields.get(description_field_id, "") if description_field_id else "",
                    "category": fields.get(category_field_id, "") if category_field_id else "",
                    "severity": fields.get(urgency_field_id, "") if urgency_field_id else "",
                }
            next_token = str(response.get("nextToken") or "").strip()
            if not next_token:
                break
        if attempt < len(retry_delays):
            LOGGER.info(
                "no active maintenance Case found resident_id=%s retry=%s", resident_id, attempt + 1)
            time.sleep(retry_delays[attempt])
    return None


def _scheduled_service_time(work_order: dict[str, Any]) -> str:
    value = str(work_order.get("scheduled_for") or "").strip()
    if value:
        try:
            scheduled = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            scheduled = None
    else:
        created = str(work_order.get("created_at") or "").strip()
        try:
            scheduled = datetime.fromisoformat(
                created.replace("Z", "+00:00")) + timedelta(hours=48)
        except ValueError:
            scheduled = None
    if scheduled is None:
        return "within 48 hours of your original request"
    if scheduled.tzinfo is None:
        scheduled = scheduled.replace(tzinfo=timezone.utc)
    scheduled = scheduled.astimezone(ZoneInfo("America/New_York"))
    hour = scheduled.hour % 12 or 12
    meridiem = "AM" if scheduled.hour < 12 else "PM"
    return f"{scheduled.strftime('%A, %B')} {scheduled.day} at {hour} {meridiem}"


def _scheduled_service_message(work_order: dict[str, Any]) -> str:
    return (
        f"A service call has been scheduled for {_scheduled_service_time(work_order)}. "
        "Do you have a question about that, or is this something else?"
    )


def _new_case_work_order(
    resident_id: str,
    description: str,
    category: str,
    severity: str,
    request_id: str,
) -> dict[str, Any]:
    # This creates a Case-field payload only.  The work-order identifier,
    # status, schedule, and technician become part of the owning Connect Case;
    # no separate work-order record is persisted here.
    created_at = datetime.now(timezone.utc)
    digest = hashlib.sha256(
        f"{request_id}|{resident_id}|{description.casefold()}".encode("utf-8")).hexdigest()[:16]
    return {
        "work_order_id": f"wo-{digest}",
        "resident_id": resident_id,
        "description": description,
        "category": category,
        "severity": severity,
        "status": "scheduled",
        "created_at": created_at.isoformat(),
        "scheduled_for": (created_at + timedelta(hours=48)).isoformat(),
        "technician": "unassigned",
    }


def _profile_arn(phone: str, resident: dict[str, Any], profiles_client: Any) -> str:
    # Customer Profiles is the Connect customer association used by the Case.
    # It is separate from the property API, which remains the source of
    # resident/property/lease domain context.
    domain_name = _env("HORIZON_PROFILES_DOMAIN_NAME")
    if not domain_name:
        raise VoiceFulfillmentError(
            "HORIZON_PROFILES_DOMAIN_NAME is not configured")
    response = profiles_client.search_profiles(
        DomainName=domain_name,
        KeyName="_phone",
        Values=[phone],
        MaxResults=1,
    )
    items = response.get("Items") or []
    profile_id = str(items[0].get("ProfileId")) if items and isinstance(
        items[0], dict) else ""
    if not profile_id:
        created = profiles_client.create_profile(
            DomainName=domain_name,
            FirstName=str(resident.get("first_name") or "Demo"),
            LastName=str(resident.get("last_name") or "Caller"),
            PhoneNumber=phone or DEFAULT_DEMO_PHONE,
            Attributes={
                "horizon_source": "connect_voice_agent",
                "horizon_resident_id": str(resident.get("resident_id") or ""),
            },
        )
        profile_id = str(created.get("ProfileId") or "")
    if not profile_id:
        raise VoiceFulfillmentError(
            "Customer Profiles did not return a profile")
    account_id = _env("AWS_ACCOUNT_ID") or boto3.client(
        "sts").get_caller_identity()["Account"]
    region = _env("AWS_REGION", "us-east-1")
    return f"arn:aws:profile:{region}:{account_id}:domains/{domain_name}/profiles/{profile_id}"


def _case_fields(
    resident: dict[str, Any],
    work_order: dict[str, Any],
    description: str,
    severity: str,
    callback_phone: str,
    *,
    channel: str = "voice",
) -> list[dict[str, Any]]:
    values = {
        "customer_id": _env("HORIZON_CASE_CUSTOMER_FIELD_ID", "customer_id"),
        "title": _env("HORIZON_CASE_TITLE_FIELD_ID", "title"),
        "issue_category": _env("HORIZON_CASE_ISSUE_CATEGORY_FIELD_ID"),
        "issue_description": _env("HORIZON_CASE_ISSUE_DESCRIPTION_FIELD_ID"),
        "urgency": _env("HORIZON_CASE_URGENCY_FIELD_ID"),
        "resident_id": _env("HORIZON_CASE_RESIDENT_ID_FIELD_ID"),
        "property_id": _env("HORIZON_CASE_PROPERTY_ID_FIELD_ID"),
        "unit_id": _env("HORIZON_CASE_UNIT_ID_FIELD_ID"),
        "work_order_id": _env("HORIZON_CASE_WORK_ORDER_ID_FIELD_ID"),
        "work_order_status": _env("HORIZON_CASE_WORK_ORDER_STATUS_FIELD_ID"),
        "scheduled_for": _env("HORIZON_CASE_SCHEDULED_FOR_FIELD_ID"),
        "technician": _env("HORIZON_CASE_TECHNICIAN_FIELD_ID"),
        "access_class": _env("HORIZON_CASE_ACCESS_CLASS_FIELD_ID"),
        "callback_phone": _env("HORIZON_CASE_CALLBACK_PHONE_FIELD_ID"),
    }
    channel = channel if channel in {"voice", "chat"} else "voice"
    field_values = {
        "customer_id": "pending",
        "title": f"Maintenance request: {description[:120]}",
        "issue_category": "maintenance",
        "issue_description": description,
        "urgency": severity,
        "resident_id": str(resident.get("resident_id") or ""),
        "property_id": str(resident.get("property_id") or ""),
        "unit_id": str(resident.get("unit_id") or ""),
        "work_order_id": str(work_order.get("work_order_id") or ""),
        "work_order_status": str(work_order.get("status") or "scheduled"),
        "scheduled_for": str(work_order.get("scheduled_for") or ""),
        "technician": str(work_order.get("technician") or "unassigned"),
        "access_class": f"{channel}-ai",
        "callback_phone": callback_phone,
    }
    return [
        {"id": field_id, "value": {"stringValue": str(field_values[name])}}
        for name, field_id in values.items()
        if field_id and field_values[name] is not None
    ]


def _create_case(
    resident: dict[str, Any],
    work_order: dict[str, Any],
    description: str,
    severity: str,
    profile_arn: str,
    request_id: str,
    cases_client: Any,
    *,
    callback_phone: str,
    channel: str = "voice",
) -> dict[str, Any]:
    # This is the authoritative write: the maintenance Case and its embedded
    # work-order fields are created in Amazon Connect Cases with a client token
    # so repeated execution of the same request does not create another Case.
    fields = _case_fields(
        resident,
        work_order,
        description,
        severity,
        callback_phone,
        channel=channel,
    )
    for field in fields:
        if field.get("id") == _env("HORIZON_CASE_CUSTOMER_FIELD_ID", "customer_id"):
            field["value"] = {"stringValue": profile_arn}
    domain_id = _env("HORIZON_CASES_DOMAIN_ID")
    template_id = _env("HORIZON_MAINTENANCE_TEMPLATE_ID")
    if not domain_id or not template_id:
        raise VoiceFulfillmentError(
            "Cases domain and maintenance template are not configured")
    response = cases_client.create_case(
        domainId=domain_id,
        templateId=template_id,
        fields=fields,
        clientToken=hashlib.sha256(
            request_id.encode("utf-8")).hexdigest()[:64],
        tags={
            "horizon:channel": channel if channel in {"voice", "chat"} else "voice",
            "horizon:case-type": "maintenance",
            "horizon:source": "ai-agent",
        },
    )
    case_id = str(response.get("caseId") or response.get("caseArn") or "")
    if not case_id:
        raise VoiceFulfillmentError("Cases did not return a case identifier")
    return {"case_id": case_id, "case_arn": str(response.get("caseArn") or "")}


def _connect_contact_arn(contact_id: str) -> str:
    contact_id = str(contact_id or "").strip()
    instance_id = _env("HORIZON_CONNECT_INSTANCE_ID")
    account_id = _env("AWS_ACCOUNT_ID")
    region = _env("AWS_REGION", "us-east-1")
    if not contact_id or not instance_id or not account_id:
        return ""
    return f"arn:aws:connect:{region}:{account_id}:instance/{instance_id}/contact/{contact_id}"


def _ensure_case_contact(case_id: str, contact_id: str, *, cases_client: Any) -> None:
    """Attach the current Connect contact to the owning Case idempotently.

    The related Contact item preserves the native Case timeline and lets later
    Case/media views find the interaction without copying contact history into
    an application-owned store.
    """

    if not str(contact_id or "").strip():
        LOGGER.info(
            "case contact link skipped case_id=%s: no Connect contact", case_id)
        return
    domain_id = _env("HORIZON_CASES_DOMAIN_ID")
    contact_arn = _connect_contact_arn(contact_id)
    if not domain_id or not contact_arn:
        if _env("HORIZON_ENVIRONMENT", "local").casefold() not in {"", "local", "test"}:
            raise VoiceFulfillmentError(
                "Connect Case contact correlation is not configured")
        LOGGER.warning(
            "case contact link skipped case_id=%s: missing Connect configuration", case_id)
        return
    try:
        next_token = ""
        while True:
            request: dict[str, Any] = {
                "domainId": domain_id, "caseId": case_id}
            if next_token:
                request["nextToken"] = next_token
            response = cases_client.search_related_items(**request)
            for item in response.get("relatedItems") or []:
                if not isinstance(item, dict) or item.get("type") != "Contact":
                    continue
                content = item.get("content") if isinstance(
                    item.get("content"), dict) else {}
                existing = content.get("contact") if isinstance(
                    content.get("contact"), dict) else {}
                if str(existing.get("contactArn") or "") == contact_arn:
                    return
            next_token = str(response.get("nextToken") or "").strip()
            if not next_token:
                break
        cases_client.create_related_item(
            domainId=domain_id,
            caseId=case_id,
            type="Contact",
            content={"contact": {"contactArn": contact_arn}},
        )
    except Exception as exc:  # pragma: no cover - native service boundary.
        LOGGER.exception(
            "could not attach contact to Case case_id=%s", case_id)
        if _env("HORIZON_ENVIRONMENT", "local").casefold() not in {"", "local", "test"}:
            raise VoiceFulfillmentError(
                "could not attach the Connect contact to the Case") from exc


def _add_case_comment(
    case_id: str,
    description: str,
    request_id: str,
    callback_phone: str,
    cases_client: Any,
) -> None:
    # A callback or additional issue updates the existing Case as a related
    # Comment.  The request marker makes retries a no-op rather than producing
    # duplicate Case activity.
    domain_id = _env("HORIZON_CASES_DOMAIN_ID")
    if not domain_id:
        raise VoiceFulfillmentError("Cases domain is not configured")
    marker = f"[horizon-interaction:{request_id}]"
    next_token = ""
    while True:
        request: dict[str, Any] = {"domainId": domain_id, "caseId": case_id}
        if next_token:
            request["nextToken"] = next_token
        response = cases_client.search_related_items(**request)
        for item in response.get("relatedItems") or []:
            if not isinstance(item, dict) or item.get("type") != "Comment":
                continue
            content = item.get("content") if isinstance(
                item.get("content"), dict) else {}
            comment = content.get("comment") if isinstance(
                content.get("comment"), dict) else {}
            if marker in str(comment.get("body") or ""):
                return
        next_token = str(response.get("nextToken") or "").strip()
        if not next_token:
            break
    cases_client.create_related_item(
        domainId=domain_id,
        caseId=case_id,
        type="Comment",
        content={
            "comment": {
                "body": f"{marker} Caller reported an additional maintenance issue: {description}. Callback number: {callback_phone}",
                "contentType": "Text/Plain",
            }
        },
    )


def _connect_preflight(event: dict[str, Any]) -> dict[str, str]:
    """Return Connect routing metadata without selecting a legacy mode.

    This is the contact-flow entry callback
    Native Q/Connect owns the conversation and uses its configured
    knowledge and return-to-control tools; the entry response simply keeps the
    flow deterministic.
    """

    details = event.get("Details") if isinstance(event, dict) else {}
    details = details if isinstance(details, dict) else {}
    contact_data = details.get("ContactData")
    contact_data = contact_data if isinstance(contact_data, dict) else {}
    endpoint = contact_data.get("CustomerEndpoint")
    endpoint = endpoint if isinstance(endpoint, dict) else {}
    parameters = details.get("Parameters")
    parameters = parameters if isinstance(parameters, dict) else {}
    phone = _normalize_phone(
        str(endpoint.get("Address") or parameters.get("phoneNumber") or ""))

    def response(**attributes: str) -> dict[str, str]:
        return {**attributes}

    # Native Nova Sonic/Q owns the conversation and its Case lookup tools.
    # Keep contact entry deterministic and non-blocking; do not run the old
    # Lex preflight lookup here.
    del phone
    return response(
        hasScheduledService="false",
        returningCallerPrompted="false",
        scheduledFor="",
        scheduledMessage="",
    )


def _connect_case_result(
    *,
    created: bool,
    message: str,
    case_id: str = "",
    work_order_id: str = "",
    resident_id: str = "",
    needs_csr: bool = False,
    action: str = "",
) -> dict[str, str]:
    return {
        "caseCreated": "true" if created else "false",
        "caseNeedsCsr": "true" if needs_csr else "false",
        "caseAction": action,
        "caseId": case_id,
        "workOrderId": work_order_id,
        "residentId": resident_id,
        "caseConfirmationMessage": message,
    }


def _connect_case_parameters(event: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    details = event.get("Details") if isinstance(event, dict) else {}
    details = details if isinstance(details, dict) else {}
    contact_data = details.get("ContactData")
    parameters = details.get("Parameters")
    return (
        contact_data if isinstance(contact_data, dict) else {},
        parameters if isinstance(parameters, dict) else {},
    )


def _connect_case_description(parameters: dict[str, Any]) -> str:
    value = " ".join(str(parameters.get("caseDescription")
                     or parameters.get("description") or "").split())
    if not value:
        raise VoiceFulfillmentError(
            "the maintenance case description was empty")
    return value[:4000]


def _connect_create_maintenance_case(
    event: dict[str, Any],
    *,
    cases_client: Any | None = None,
    profiles_client: Any | None = None,
) -> dict[str, str]:
    """Fulfill the explicit ``CreateMaintenanceCase`` return-to-control action.

    The upstream Connect/Q agent is responsible for collecting a concrete
    issue and obtaining confirmation.  This function is the server-side
    transaction boundary: it applies safety checks, resolves trusted domain
    context, performs the existing-Case/idempotency checks, writes or updates
    the Connect Case, and returns a flow-safe result.
    """

    contact_data, parameters = _connect_case_parameters(event)
    endpoint = contact_data.get("CustomerEndpoint")
    endpoint = endpoint if isinstance(endpoint, dict) else {}
    caller_phone = _normalize_phone(
        str(endpoint.get("Address") or parameters.get("phoneNumber") or ""))
    contact_id = str(contact_data.get("ContactId")
                     or parameters.get("contactId") or "").strip()
    description = _connect_case_description(parameters)
    requested_category = str(parameters.get(
        "caseCategory") or parameters.get("category") or "")
    requested_severity = str(parameters.get(
        "caseSeverity") or parameters.get("severity") or "")
    category = _category(description, requested_category)
    detected_severity = _severity(description, "")
    severity = "emergency" if detected_severity == "emergency" else _severity(
        description, requested_severity)

    if not caller_phone:
        # A missing caller identity cannot safely select resident-specific
        # context, so the flow must hand the interaction to a representative
        # before any Profile or Case write.
        return _connect_case_result(
            created=False,
            needs_csr=True,
            message="I could not verify the calling number. I’ll connect you with a representative.",
        )
    if severity == "emergency":
        # Emergency handling is intentionally outside the routine Case-create
        # path; route to a human/safety workflow before performing any write.
        return _connect_case_result(
            created=False,
            needs_csr=True,
            message="This may be urgent. I’ll connect you with a representative for immediate help.",
        )

    request_seed = contact_id or caller_phone
    request_id = f"connect-case:{request_seed}:{hashlib.sha256(description.casefold().encode('utf-8')).hexdigest()[:16]}"
    cases_client = cases_client or boto3.client("connectcases")
    profiles_client = profiles_client or boto3.client("customer-profiles")
    resident, _ = _resident_context(caller_phone)
    resident_id = str(resident.get("resident_id") or "").strip()
    if not resident_id:
        raise VoiceFulfillmentError(
            "resident context did not include a resident identifier")

    existing_work_order = _active_work_order(
        resident_id,
        cases_client,
        retry_delays_seconds=(),
    )
    if existing_work_order and existing_work_order.get("case_id"):
        # A resident's active maintenance request already has a Case.  Preserve
        # one durable Case by adding the new issue as a related comment and
        # linking this contact to that same Case.
        case_id = str(existing_work_order["case_id"])
        _add_case_comment(case_id, description, request_id,
                          caller_phone, cases_client)
        _ensure_case_contact(case_id, contact_id, cases_client=cases_client)
        summary = _clean_agentcore_summary(str(parameters.get(
            "caseSummary") or ""), description) or _fallback_summary(category)
        scheduled_for = _scheduled_service_time(existing_work_order)
        return _connect_case_result(
            created=True,
            action="updated",
            case_id=case_id,
            work_order_id=str(existing_work_order.get("work_order_id") or ""),
            resident_id=resident_id,
            message=f"I understood that your issue is {summary}. I added it to your existing maintenance case. Your service call is scheduled for {scheduled_for}.",
        )

    work_order = _new_case_work_order(
        resident_id, description, category, severity, request_id)
    existing_request = _active_work_order(
        resident_id,
        cases_client,
        expected_work_order_id=str(work_order["work_order_id"]),
        active_only=False,
        retry_delays_seconds=(),
    )
    if existing_request and existing_request.get("case_id"):
        # This covers a retry/race where the exact Case was created after the
        # first search but before this request reached the create call.
        case_id = str(existing_request["case_id"])
        _ensure_case_contact(case_id, contact_id, cases_client=cases_client)
        return _connect_case_result(
            created=True,
            action="already_recorded",
            case_id=case_id,
            work_order_id=str(work_order["work_order_id"]),
            resident_id=resident_id,
            message=f"Your maintenance request is already recorded in Case {case_id}.",
        )

    profile_arn = _profile_arn(caller_phone, resident, profiles_client)
    case = _create_case(
        resident,
        work_order,
        description,
        severity,
        profile_arn,
        request_id,
        cases_client,
        callback_phone=caller_phone,
        channel="voice",
    )
    _ensure_case_contact(case["case_id"], contact_id,
                         cases_client=cases_client)
    summary = _clean_agentcore_summary(str(parameters.get(
        "caseSummary") or ""), description) or _fallback_summary(category)
    return _connect_case_result(
        created=True,
        action="created",
        case_id=case["case_id"],
        work_order_id=str(work_order["work_order_id"]),
        resident_id=resident_id,
        message=f"I understood that your issue is {summary}. Your maintenance case is recorded. We will call you back at {_display_phone(caller_phone)}.",
    )


def handler(event: dict[str, Any], context: Any) -> dict[str, str]:
    """Handle only the native Connect flow contract.

    Connect invokes this Lambda synchronously from its flow blocks.  Rejecting
    other event shapes prevents a Lex fulfillment event, direct model call, or
    unrelated Lambda invocation from accidentally reaching the Case writer.
    """

    del context
    request = event if isinstance(event, dict) else {}
    if not isinstance(request.get("Details"), dict):
        LOGGER.warning("rejected unsupported non-Connect invocation")
        return _connect_case_result(
            created=False,
            needs_csr=True,
            action="unsupported_invocation",
            message="This conversation is managed by the Connect voice flow. I’ll connect you with a representative.",
        )
    _, parameters = _connect_case_parameters(request)
    if str(parameters.get("caseAction") or "").casefold() == "create":
        # The flow has returned control after Q's explicit confirmation.  Any
        # failure is converted into a CSR route rather than surfacing an
        # unsafe partial-success response to the resident.
        try:
            return _connect_create_maintenance_case(request)
        except Exception as exc:
            LOGGER.exception("Connect Case action failed")
            return _connect_case_result(
                created=False,
                needs_csr=True,
                action=type(exc).__name__,
                message="I could not finish recording the maintenance request. I’ll connect you with a representative.",
            )
    return _connect_preflight(request)

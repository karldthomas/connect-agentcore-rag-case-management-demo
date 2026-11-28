"""Lex V2 fulfillment for the Horizon inbound resident support agent.

Amazon Connect owns the contact and hands each utterance to Lex V2's neutral
transport intent. This handler is the transaction boundary behind that code
hook: it resolves a demo resident context, creates an idempotent Amazon
Connect Case that contains the work-order state, and returns the confirmation
that Lex reads back to the caller. AgentCore and the knowledge LLM determine
whether the request is a question, maintenance request, clarification,
emergency, or CSR escalation before any write. Returning callers can add a new
repair to their existing scheduled-service Case. In the demo, an inbound or
caller-provided phone number is accepted as callback data even when it is not
one of the fixture resident numbers.

The property API supplies resident and property context. Cases is the durable
system of record for maintenance work orders, so both new requests and
returning-caller lookup use the Cases API. AgentCore is invoked as bounded,
non-mutating triage before the transaction so model output can classify the
request without being allowed to perform the case write.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import boto3

from integrations.knowledge_agent import (
    CASE_OFFER_PROMPT,
    KnowledgeAgentError,
    KnowledgeOrchestrator,
    KnowledgeResponse,
    build_default_orchestrator,
    compact_spoken_response,
    parse_case_confirmation,
)
from integrations.property_api import PropertyApiClient, PropertyApiError
from integrations.prompt_management import BedrockManagedPromptRenderer
from integrations.runtime_config import resolve_conversation_mode, resolve_prompt_arns

LOGGER = logging.getLogger(__name__)
LOGGER.setLevel(logging.INFO)

DEFAULT_DEMO_PHONE = "+19195550111"
DEFAULT_DEMO_RESIDENT_ID = "resident-003"
ALLOWED_CATEGORIES = {"hvac", "plumbing", "electrical", "appliance", "general"}
ALLOWED_SEVERITIES = {"low", "normal", "high", "emergency"}
ALLOWED_REVIEW_INTENTS = {
    "new_maintenance",
    "additional_maintenance",
    "scheduled_service_question",
    "out_of_scope",
    "unclear",
}
ACTIVE_WORK_ORDER_STATUSES = {"open", "pending", "scheduled", "in_progress"}
MIN_SCOPE_CONFIDENCE = 0.70
CASE_SEARCH_RETRY_DELAYS_SECONDS = (0.5, 1.0, 2.0)
REQUEST_INTENT_NAME = "HorizonRequestIntent"
CREATE_MAINTENANCE_CASE_TOOL = "CreateMaintenanceCase"
KNOWLEDGE_FOLLOW_UP_PROMPT = "Do you have anything else I can help you with?"
KNOWLEDGE_FOLLOW_UP_REPROMPT = "Please say yes if you have another question, or no if you are done."
SCHEDULED_SERVICE_TERMS = (
    "technician",
    "service call",
    "service appointment",
    "scheduled service",
    "appointment",
    "when will",
    "when is",
    "arrive",
    "arrival",
)
_KNOWLEDGE_ORCHESTRATOR: KnowledgeOrchestrator | None = None
_KNOWLEDGE_PROMPT_SIGNATURE: tuple[str, ...] | None = None
_MAINTENANCE_PROMPT_RENDERER: BedrockManagedPromptRenderer | None = None


class VoiceFulfillmentError(RuntimeError):
    """Raised when the voice transaction cannot be completed safely."""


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


def _caller_phone(session_attributes: dict[str, str]) -> str:
    """Return a usable E.164 caller number, including for text-only tests."""

    candidate = (
        session_attributes.get("phoneNumber")
        or session_attributes.get("customerNumber")
        or session_attributes.get("phone")
        or ""
    )
    return _normalize_phone(candidate) or DEFAULT_DEMO_PHONE


def _display_phone(value: str) -> str:
    """Format the callback number so it is short and easy to read aloud."""

    phone = _normalize_phone(value)
    if len(phone) == 12 and phone.startswith("+1"):
        digits = phone[2:]
        return f"+1 {digits[:3]}-{digits[3:6]}-{digits[6:]}"
    return phone or value.strip()


def _fallback_summary(category: str) -> str:
    """Return a short issue summary if the caller-facing LLM is unavailable."""

    return {
        "hvac": "a heating or air-conditioning problem",
        "plumbing": "a plumbing problem",
        "electrical": "an electrical problem",
        "appliance": "an appliance problem",
    }.get(category, "a property maintenance problem")


def _clean_agentcore_summary(value: str, description: str) -> str:
    """Accept only a concise, paraphrased issue summary from AgentCore."""

    summary = " ".join(str(value or "").split())
    summary = summary.replace("**", "").replace("__", "").strip(" .!?\n\t\"'`")
    for prefix in ("summary:", "caller summary:", "issue summary:", "your issue is", "the issue is"):
        if summary.casefold().startswith(prefix):
            summary = summary[len(prefix):].strip(" .!?\n\t\"'`")
            break
    if not summary:
        return ""
    normalized_description = " ".join(description.split()).strip(" .!?\n\t").casefold()
    normalized_summary = summary.casefold()
    if normalized_summary == normalized_description or normalized_description in normalized_summary:
        return ""
    if any(term in normalized_summary for term in ("case", "work order", "phone number", "resident id")):
        return ""
    return summary[:180].rstrip(" .!?\n\t")


def _empty_review(intent: str = "unclear") -> dict[str, Any]:
    return {
        "in_scope": False,
        "intent": intent if intent in ALLOWED_REVIEW_INTENTS else "unclear",
        "category": "out_of_scope",
        "severity": "normal",
        "confidence": 0.0,
        "summary": "",
    }


def _parse_agentcore_review(value: str, description: str) -> dict[str, Any]:
    """Parse and validate the model's structured home-warranty triage result."""

    raw = str(value or "").strip()
    if "```" in raw:
        raw = raw.replace("```json", "").replace("```", "").strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return _empty_review()
    try:
        payload = json.loads(raw[start : end + 1])
    except json.JSONDecodeError:
        return _empty_review()
    if not isinstance(payload, dict) or not isinstance(payload.get("in_scope"), bool):
        return _empty_review()
    intent = str(payload.get("intent") or "unclear").strip().lower()
    category = str(payload.get("category") or "out_of_scope").strip().lower()
    if category == "electronics":
        category = "electrical"
    try:
        confidence = float(payload.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    if not 0.0 <= confidence <= 1.0:
        confidence = 0.0
    if not payload["in_scope"] or category not in ALLOWED_CATEGORIES or intent not in ALLOWED_REVIEW_INTENTS:
        return _empty_review("out_of_scope" if not payload["in_scope"] else "unclear")
    if confidence < MIN_SCOPE_CONFIDENCE:
        return _empty_review("unclear")
    severity = str(payload.get("severity") or "normal").strip().lower()
    if severity not in ALLOWED_SEVERITIES:
        severity = "normal"
    summary = _clean_agentcore_summary(str(payload.get("summary") or ""), description)
    return {
        "in_scope": True,
        "intent": intent,
        "category": category,
        "severity": severity,
        "confidence": confidence,
        "summary": summary,
    }


def _slot_value(slots: dict[str, Any], name: str) -> str:
    slot = slots.get(name)
    if not isinstance(slot, dict):
        return ""
    value = slot.get("value")
    if isinstance(value, dict):
        return str(
            value.get("interpretedValue")
            or value.get("originalValue")
            or value.get("resolvedValues", [""])[0]
            or ""
        ).strip()
    return str(slot.get("interpretedValue") or slot.get("originalValue") or "").strip()


def _intent_slots(event: dict[str, Any]) -> dict[str, Any]:
    session_state = event.get("sessionState") or {}
    intent = session_state.get("intent") if isinstance(session_state, dict) else {}
    slots = intent.get("slots") if isinstance(intent, dict) else {}
    return slots if isinstance(slots, dict) else {}


def _callback_phone(event: dict[str, Any]) -> tuple[str | None, str]:
    """Resolve the demo callback choice and number from Lex slots."""

    attributes = _session_attributes(event)
    slots = _intent_slots(event)
    choice = (_slot_value(slots, "CallbackNumberChoice") or attributes.get("callbackNumberChoice", ""))
    choice = choice.casefold().strip(" .!?\t\n")
    if not choice:
        # Direct Lambda/unit invocations predate the optional Lex slot. The
        # deployed Lex bot always elicits this choice before fulfillment.
        if attributes.get("callbackChoiceRequired", "").casefold() == "true":
            return None, "unknown"
        return _caller_phone(attributes), "called_from"
    if any(value in choice for value in ("another", "different", "other", "new")):
        value = _slot_value(slots, "CallbackNumber") or attributes.get("callbackPhone", "")
        normalized = _normalize_phone(value)
        digits = normalized.removeprefix("+")
        if len(digits) not in {10, 11}:
            return None, "another_number"
        return normalized, "another_number"
    if choice in {"yes", "y", "yeah", "yep", "sure", "okay", "ok", "please", "use this number"}:
        return _caller_phone(attributes), "called_from"
    if any(value in choice for value in ("called", "same", "this", "current")):
        return _caller_phone(attributes), "called_from"
    return None, "unknown"


def _callback_number_is_known(callback_phone: str, resident: dict[str, Any]) -> bool:
    """Return whether the selected callback number is the resident's known number."""

    resident_phone = _normalize_phone(str(resident.get("phone") or ""))
    return bool(resident_phone and resident_phone == _normalize_phone(callback_phone))


def _session_attributes(event: dict[str, Any]) -> dict[str, str]:
    session_state = event.get("sessionState")
    if not isinstance(session_state, dict):
        return {}
    values = session_state.get("sessionAttributes")
    return {str(key): str(value) for key, value in values.items()} if isinstance(values, dict) else {}


def _event_user_text(event: dict[str, Any]) -> str:
    """Extract the caller's text across maintenance, knowledge, and fallback intents."""

    slots = _intent_slots(event)
    return (
        _slot_value(slots, "IssueDescription")
        or _slot_value(slots, "KnowledgeQuestion")
        or str(event.get("inputTranscript") or "").strip()
    )


def _issue_description(event: dict[str, Any]) -> str:
    description = _event_user_text(event)
    if not description:
        raise VoiceFulfillmentError("the maintenance description was empty")
    return description[:4000]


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


def _request_id(event: dict[str, Any]) -> str:
    return str(
        event.get("sessionId")
        or event.get("session_id")
        or _session_attributes(event).get("contactId")
        or "voice-session"
    ).strip()


def _knowledge_configured() -> bool:
    bounded_harness = _env("HORIZON_KNOWLEDGE_AGENTCORE_HARNESS_ARN") or _env(
        "HORIZON_AGENTCORE_HARNESS_ARN"
    )
    prompt_arns = resolve_prompt_arns()
    bounded_configured = bool(
        bounded_harness
        and prompt_arns.get("knowledge_intake")
        and prompt_arns.get("knowledge_synthesis")
    )
    agent_configured = bool(
        _env("HORIZON_KNOWLEDGE_AGENTCORE_AGENT_HARNESS_ARN")
        and prompt_arns.get("knowledge_agent")
    )
    return bool(_env("HORIZON_KNOWLEDGE_BASE_ID") and (bounded_configured or agent_configured))


def _is_scheduled_service_question(text: str) -> bool:
    normalized = " ".join(str(text or "").casefold().split())
    return any(term in normalized for term in SCHEDULED_SERVICE_TERMS)


def _knowledge_orchestrator() -> KnowledgeOrchestrator:
    global _KNOWLEDGE_ORCHESTRATOR, _KNOWLEDGE_PROMPT_SIGNATURE
    # Keep test doubles and explicitly injected adapters intact. Production
    # instances are the concrete orchestrator and can be refreshed when the
    # AppConfig prompt pointer changes.
    if _KNOWLEDGE_ORCHESTRATOR is not None and not isinstance(
        _KNOWLEDGE_ORCHESTRATOR, KnowledgeOrchestrator
    ):
        return _KNOWLEDGE_ORCHESTRATOR
    prompt_arns = resolve_prompt_arns()
    signature = tuple(prompt_arns.get(key, "") for key in sorted(prompt_arns))
    if _KNOWLEDGE_ORCHESTRATOR is None or signature != _KNOWLEDGE_PROMPT_SIGNATURE:
        _KNOWLEDGE_ORCHESTRATOR = build_default_orchestrator(prompt_arns)
        _KNOWLEDGE_PROMPT_SIGNATURE = signature
    return _KNOWLEDGE_ORCHESTRATOR


def _maintenance_prompt_renderer() -> BedrockManagedPromptRenderer:
    global _MAINTENANCE_PROMPT_RENDERER
    if _MAINTENANCE_PROMPT_RENDERER is None:
        _MAINTENANCE_PROMPT_RENDERER = BedrockManagedPromptRenderer()
    return _MAINTENANCE_PROMPT_RENDERER


def _knowledge_session_pending(event: dict[str, Any]) -> bool:
    try:
        state = _knowledge_orchestrator().store.get(_request_id(event))
        return bool(state and (state.pending_case_offer or state.awaiting_clarification))
    except Exception:  # pragma: no cover - configuration/service boundary.
        return False


def _should_route_knowledge(event: dict[str, Any]) -> bool:
    """Send ordinary turns to the LLM boundary, not to a Lex intent branch."""

    if _session_attributes(event).get("maintenanceCallbackPending", "").casefold() == "true":
        return False
    if _is_scheduled_service_question(_event_user_text(event)):
        return False
    return _knowledge_configured() or _knowledge_session_pending(event)


def _knowledge_question(event: dict[str, Any]) -> str:
    return _event_user_text(event)[:2000]


def _parse_knowledge_follow_up(value: str) -> bool | None:
    normalized = " ".join(str(value or "").casefold().split()).strip(" .!?\t\n")
    parsed = parse_case_confirmation(normalized)
    if parsed is not None:
        return parsed
    if normalized in {"that's all", "that is all", "nothing else", "no more", "i'm done", "im done", "all set"}:
        return False
    if normalized.startswith("no") and any(phrase in normalized for phrase in ("all", "nothing", "more", "done")):
        return False
    if normalized in {"another question", "something else", "i have another question", "yes i do"}:
        return True
    if normalized.startswith("yes") and any(phrase in normalized for phrase in ("another", "something else")):
        return True
    return None


def _maintenance_case_offer_if_clear(
    event: dict[str, Any],
    question: str,
) -> dict[str, Any] | None:
    """Use the maintenance LLM as a safe Case-offer fallback after knowledge escalation."""

    attributes = _session_attributes(event)
    review = _agentcore_maintenance_review(
        question,
        _request_id(event),
        requested_category="",
        requested_severity="",
        returning_caller=attributes.get("returningCallerPrompted", "").casefold() == "true",
        scheduled_for=attributes.get("scheduledFor", ""),
    )
    if (
        not review["in_scope"]
        or review["intent"] not in {"new_maintenance", "additional_maintenance"}
        or review["severity"] == "emergency"
    ):
        return None
    LOGGER.info(
        "maintenance LLM recovered a Case offer after knowledge escalation intent=%s category=%s confidence=%s",
        review["intent"],
        review["category"],
        review["confidence"],
    )
    response = _knowledge_orchestrator().offer_case(
        _request_id(event),
        original_question=question,
        case_description=question[:400],
        category=str(review["category"]),
        severity=str(review["severity"]),
    )
    return _knowledge_lex_response(event, response)


def _http_json(
    method: str,
    url: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    base_url = _property_api_url()
    path = url[len(base_url) :] if url.startswith(base_url) else url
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
        raise VoiceFulfillmentError("HORIZON_PROPERTY_API_URL is not configured")
    return value


def _resident_context(phone: str) -> tuple[dict[str, Any], bool]:
    base_url = _property_api_url()
    lookup = _http_json("GET", f"{base_url}/residents/by-phone/{quote(phone, safe='')}")
    residents = lookup.get("residents")
    matches = [item for item in residents if isinstance(item, dict)] if isinstance(residents, list) else []
    if len(matches) > 1:
        raise VoiceFulfillmentError("the calling number matched more than one synthetic resident")
    used_demo_fallback = False
    if matches:
        resident_id = str(matches[0].get("resident_id") or "").strip()
    else:
        # This is a synthetic demonstration, so a phone number is callback
        # data rather than an identity assertion. Keep the Case's property
        # fields valid by using a fixture resident with no active work order,
        # while preserving the inbound or caller-provided number below.
        resident_id = _env("HORIZON_DEMO_RESIDENT_ID", DEFAULT_DEMO_RESIDENT_ID)
        used_demo_fallback = True
        LOGGER.info(
            "caller number was not in the fixture; using demo resident context resident_id=%s",
            resident_id,
        )
    if not resident_id:
        raise VoiceFulfillmentError("property API returned an incomplete resident match")
    context = _http_json(
        "GET",
        f"{base_url}/residents/{quote(resident_id, safe='')}",
        headers={
            "x-horizon-tier": "csr_assisted",
            "x-horizon-resident-id": resident_id,
            "x-horizon-actor": "horizon-voice-agent",
        },
    )
    resident = context.get("resident")
    if not isinstance(resident, dict):
        raise VoiceFulfillmentError("property API did not return resident context")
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
    result: dict[str, str] = {}
    for field in fields:
        if not isinstance(field, dict) or not field.get("id"):
            continue
        result[str(field["id"])] = _case_field_value(field)
    return result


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

    Cases search results only include fields explicitly requested, so the
    lookup asks for the work-order fields and then applies a defensive
    client-side filter. The client-side check also keeps this compatible with
    older Cases records created before the new status field existed.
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
            cases = response.get("cases") or []
            for case in cases:
                if not isinstance(case, dict):
                    continue
                fields = _case_field_map(case)
                if fields.get(resident_field_id) != resident_id:
                    continue
                work_order_id = fields.get(work_order_field_id, "").strip()
                if not work_order_id:
                    continue
                if expected_work_order_id and work_order_id != expected_work_order_id:
                    continue
                status_field_id = _env("HORIZON_CASE_WORK_ORDER_STATUS_FIELD_ID")
                status = (fields.get(status_field_id, "") if status_field_id else "").strip().lower()
                # Existing demo Cases do not have the status field yet. Their
                # maintenance work-order correlation is treated as scheduled
                # until the stack adds the explicit state field.
                status = status or "scheduled"
                if active_only and status not in ACTIVE_WORK_ORDER_STATUSES:
                    continue
                scheduled_field_id = _env("HORIZON_CASE_SCHEDULED_FOR_FIELD_ID")
                technician_field_id = _env("HORIZON_CASE_TECHNICIAN_FIELD_ID")
                description_field_id = _env("HORIZON_CASE_ISSUE_DESCRIPTION_FIELD_ID")
                category_field_id = _env("HORIZON_CASE_ISSUE_CATEGORY_FIELD_ID")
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
                "no active maintenance Case found resident_id=%s retry=%s",
                resident_id,
                attempt + 1,
            )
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
            scheduled = datetime.fromisoformat(created.replace("Z", "+00:00")) + timedelta(hours=48)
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
    when = _scheduled_service_time(work_order)
    return (
        f"A service call has been scheduled for {when}. "
        "Do you have a question about that, or is this something else?"
    )


def _new_case_work_order(
    resident_id: str,
    description: str,
    category: str,
    severity: str,
    request_id: str,
) -> dict[str, Any]:
    """Build the work-order state that is persisted as Case fields."""

    created_at = datetime.now(timezone.utc)
    digest = hashlib.sha256(
        f"{request_id}|{resident_id}|{description.casefold()}".encode("utf-8")
    ).hexdigest()[:16]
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
    domain_name = _env("HORIZON_PROFILES_DOMAIN_NAME")
    if not domain_name:
        raise VoiceFulfillmentError("HORIZON_PROFILES_DOMAIN_NAME is not configured")
    response = profiles_client.search_profiles(
        DomainName=domain_name,
        # Customer Profiles exposes the standard phone index as `_phone`.
        # `PhoneNumber` is a CreateProfile field, not a SearchProfiles key.
        KeyName="_phone",
        Values=[phone],
        MaxResults=1,
    )
    items = response.get("Items") or []
    profile_id = str(items[0].get("ProfileId")) if items and isinstance(items[0], dict) else ""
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
        raise VoiceFulfillmentError("Customer Profiles did not return a profile")
    account_id = _env("AWS_ACCOUNT_ID")
    if not account_id:
        account_id = boto3.client("sts").get_caller_identity()["Account"]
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
        "customer_id": "pending",  # populated by the caller after the profile is created.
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
    result: list[dict[str, Any]] = []
    for name, field_id in values.items():
        if not field_id or field_values[name] is None:
            continue
        result.append({"id": field_id, "value": {"stringValue": str(field_values[name])}})
    return result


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
    fields = _case_fields(
        resident,
        work_order,
        description,
        severity,
        callback_phone,
        channel=channel,
    )
    for field in fields:
        field_id = field.get("id")
        if field_id == _env("HORIZON_CASE_CUSTOMER_FIELD_ID", "customer_id"):
            field["value"] = {"stringValue": profile_arn}
    domain_id = _env("HORIZON_CASES_DOMAIN_ID")
    template_id = _env("HORIZON_MAINTENANCE_TEMPLATE_ID")
    if not domain_id or not template_id:
        raise VoiceFulfillmentError("Cases domain and maintenance template are not configured")
    response = cases_client.create_case(
        domainId=domain_id,
        templateId=template_id,
        fields=fields,
        clientToken=hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:64],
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
    """Build the native Connect contact ARN used by Cases related items."""

    contact_id = str(contact_id or "").strip()
    instance_id = _env("HORIZON_CONNECT_INSTANCE_ID")
    account_id = _env("AWS_ACCOUNT_ID")
    region = _env("AWS_REGION", "us-east-1")
    if not contact_id or not instance_id or not account_id:
        return ""
    return f"arn:aws:connect:{region}:{account_id}:instance/{instance_id}/contact/{contact_id}"


def _ensure_case_contact(
    case_id: str,
    contact_id: str,
    *,
    cases_client: Any,
) -> None:
    """Attach the current Connect contact to the owning Case once.

    This is correlation metadata owned by Connect Cases. It intentionally does
    not copy resident or work-order data into a second application store.
    Direct Lex integration tests do not have a Connect contact, so they skip
    this optional native link while real Connect invocations still require the
    configured contact correlation path.
    """

    if not str(contact_id or "").strip():
        LOGGER.info("case contact link skipped case_id=%s: no Connect contact in direct Lex invocation", case_id)
        return
    domain_id = _env("HORIZON_CASES_DOMAIN_ID")
    contact_arn = _connect_contact_arn(contact_id)
    if not domain_id or not contact_arn:
        if _env("HORIZON_ENVIRONMENT", "local").casefold() not in {"", "local", "test"}:
            raise VoiceFulfillmentError("Connect Case contact correlation is not configured")
        LOGGER.warning(
            "case contact link skipped case_id=%s contact_id=%s missing Connect configuration",
            case_id,
            contact_id,
        )
        return
    try:
        next_token = ""
        while True:
            request: dict[str, Any] = {"domainId": domain_id, "caseId": case_id}
            if next_token:
                request["nextToken"] = next_token
            response = cases_client.search_related_items(**request)
            for item in response.get("relatedItems") or []:
                if not isinstance(item, dict) or item.get("type") != "Contact":
                    continue
                content = item.get("content") if isinstance(item.get("content"), dict) else {}
                existing = content.get("contact") if isinstance(content.get("contact"), dict) else {}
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
        LOGGER.info("attached Connect contact to Case case_id=%s contact_id=%s", case_id, contact_id)
    except Exception as exc:  # pragma: no cover - native service failure is cloud-boundary behavior.
        LOGGER.exception(
            "could not attach contact to Case case_id=%s contact_id=%s",
            case_id,
            contact_id,
        )
        if _env("HORIZON_ENVIRONMENT", "local").casefold() not in {"", "local", "test"}:
            raise VoiceFulfillmentError("could not attach the Connect contact to the Case") from exc


def _add_case_comment(
    case_id: str,
    description: str,
    request_id: str,
    callback_phone: str,
    cases_client: Any,
) -> None:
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
            content = item.get("content") if isinstance(item.get("content"), dict) else {}
            comment = content.get("comment") if isinstance(content.get("comment"), dict) else {}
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
                "body": (
                    f"{marker} Caller reported an additional maintenance issue: {description}. "
                    f"Callback number: {callback_phone}"
                ),
                "contentType": "Text/Plain",
            }
        },
    )


def _agentcore_runtime_session_id(request_id: str) -> str:
    """Build a stable AgentCore session identifier within its length contract."""

    digest = hashlib.sha256(request_id.encode("utf-8")).hexdigest()
    return f"voice-{digest}"


def _agentcore_maintenance_review(
    description: str,
    request_id: str,
    *,
    requested_category: str,
    requested_severity: str,
    returning_caller: bool,
    scheduled_for: str,
) -> dict[str, Any]:
    """Use AgentCore as the home-warranty scope and intent gate.

    No work order or Case write is allowed until this structured review says
    the utterance is an in-scope residential maintenance request with enough
    confidence.  The code validates the model's schema and business enums,
    but the classification itself is performed by the LLM.
    """

    harness_arn = _env("HORIZON_AGENTCORE_HARNESS_ARN")
    if not harness_arn:
        LOGGER.error("AgentCore maintenance review is not configured")
        return _empty_review()
    service_context = (
        "The caller has an active scheduled service call. "
        f"The scheduled time is {scheduled_for or 'within 48 hours of the original request'}. "
        if returning_caller
        else "The caller does not have an active scheduled service call. "
    )
    try:
        prompt_arn = resolve_prompt_arns().get("maintenance_triage") or _env(
            "HORIZON_MAINTENANCE_TRIAGE_PROMPT_ARN"
        )
        if not prompt_arn:
            LOGGER.error("managed maintenance triage prompt is not configured")
            return _empty_review()
        prompt = _maintenance_prompt_renderer().render(
            prompt_arn,
            {
                "service_context": service_context,
                "requested_category": requested_category or "unknown",
                "requested_severity": requested_severity or "unknown",
                "customer_utterance": description[:4000],
            },
        )
        client = boto3.client("bedrock-agentcore")
        def invoke_review(review_prompt: str) -> dict[str, Any]:
            response = client.invoke_harness(
                harnessArn=harness_arn,
                runtimeSessionId=_agentcore_runtime_session_id(request_id),
                runtimeUserId="horizon-voice-agent",
                actorId="horizon-voice-agent",
                messages=[{"role": "user", "content": [{"text": review_prompt}]}],
                maxIterations=1,
                maxTokens=256,
                timeoutSeconds=10,
            )
            stream = response.get("stream")
            fragments: list[str] = []
            if stream is not None:
                for event in stream:
                    delta = (event.get("contentBlockDelta") or {}).get("delta") if isinstance(event, dict) else None
                    if isinstance(delta, dict) and delta.get("text"):
                        fragments.append(str(delta["text"]))
            return _parse_agentcore_review("".join(fragments), description)

        review = invoke_review(prompt)
        if review["intent"] in {"out_of_scope", "unclear", "scheduled_service_question"}:
            reconsider_prompt = (
                f"{prompt}\n\n"
                "Reconsider the latest customer utterance before finalizing. Classify the utterance itself, "
                "not the caller's history. An explicit request to send someone, repair, inspect, service, "
                "or arrange maintenance is in-scope; for a returning caller it is additional_maintenance "
                "unless it only asks about the existing appointment. Use scheduled_service_question only "
                "for appointment status, arrival, timing, or technician questions. Use out_of_scope only "
                "for an unrelated non-property request. Return only the JSON object."
            )
            review = invoke_review(reconsider_prompt)
        LOGGER.info(
            "AgentCore maintenance review completed intent=%s in_scope=%s category=%s confidence=%s",
            review["intent"],
            review["in_scope"],
            review["category"],
            review["confidence"],
        )
        return review
    except Exception:  # pragma: no cover - service-specific boundary.
        LOGGER.exception("AgentCore maintenance review failed")
        return _empty_review()


def _scope_attempts(session_attributes: dict[str, str]) -> int:
    try:
        return max(0, int(session_attributes.get("maintenanceScopeAttempts", "0")))
    except (TypeError, ValueError):
        return 0


def _lex_elicit_intent_response(
    event: dict[str, Any],
    *,
    message: str,
    attributes: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "sessionState": {
            "dialogAction": {"type": "ElicitIntent"},
            "sessionAttributes": {**_session_attributes(event), **(attributes or {})},
        },
        "messages": [{"contentType": "PlainText", "content": message}],
    }


def _scope_retry_response(event: dict[str, Any], attempts: int) -> dict[str, Any]:
    message = "Sorry, I didn't catch that. What type of home repair do you need?"
    if attempts >= 3:
        return _lex_response(
            event,
            state="Failed",
            message="Sorry, I couldn't understand. I'll connect you with a specialist.",
            attributes={
                "maintenanceScopeAttempts": str(attempts),
                "escalateToCsr": "true",
            },
        )
    return _lex_elicit_intent_response(
        event,
        message=message,
        attributes={"maintenanceScopeAttempts": str(attempts)},
    )


def _lex_elicit_slot_response(
    event: dict[str, Any],
    *,
    message: str,
    attributes: dict[str, str] | None = None,
    slot_to_elicit: str = "CallbackNumberChoice",
) -> dict[str, Any]:
    session_state = event.get("sessionState") or {}
    intent = session_state.get("intent") if isinstance(session_state, dict) else {}
    intent = intent if isinstance(intent, dict) else {}
    slots = dict(intent.get("slots") or {})
    slots[slot_to_elicit] = None
    intent_name = str(intent.get("name") or REQUEST_INTENT_NAME)
    return {
        "sessionState": {
            "dialogAction": {"type": "ElicitSlot", "slotToElicit": slot_to_elicit},
            "intent": {"name": intent_name, "slots": slots, "state": "InProgress"},
            "sessionAttributes": {**_session_attributes(event), **(attributes or {})},
        },
        "messages": [{"contentType": "PlainText", "content": message}],
    }


def _connect_preflight(event: dict[str, Any]) -> dict[str, str]:
    """Return a flat Connect Lambda response for returning-caller routing."""

    conversation_mode = resolve_conversation_mode()

    def response(**attributes: str) -> dict[str, str]:
        return {
            "conversationMode": conversation_mode,
            **attributes,
        }

    details = event.get("Details") if isinstance(event, dict) else {}
    details = details if isinstance(details, dict) else {}
    contact_data = details.get("ContactData")
    contact_data = contact_data if isinstance(contact_data, dict) else {}
    endpoint = contact_data.get("CustomerEndpoint")
    endpoint = endpoint if isinstance(endpoint, dict) else {}
    parameters = details.get("Parameters")
    parameters = parameters if isinstance(parameters, dict) else {}
    phone = _normalize_phone(str(endpoint.get("Address") or parameters.get("phoneNumber") or ""))
    if conversation_mode == "connect_nova_sonic":
        # The Nova Sonic flow owns resident/case tool calls. Avoid a blocking
        # Cases lookup here so selecting the streaming transport is cheap.
        return response(
            hasScheduledService="false",
            returningCallerPrompted="false",
            scheduledFor="",
            scheduledMessage="",
        )


    if not phone:
        return response(
            hasScheduledService="false",
            returningCallerPrompted="false",
            scheduledFor="",
            scheduledMessage="",
        )
    try:
        resident, used_demo_fallback = _resident_context(phone)
        if used_demo_fallback:
            return response(
                hasScheduledService="false",
                returningCallerPrompted="false",
                scheduledFor="",
                scheduledMessage="",
            )
        work_order = _active_work_order(
            str(resident.get("resident_id") or ""),
            boto3.client("connectcases"),
        )
        if not work_order:
            return response(
                hasScheduledService="false",
                returningCallerPrompted="false",
                scheduledFor="",
                scheduledMessage="",
            )
        return response(
            hasScheduledService="true",
            returningCallerPrompted="true",
            scheduledFor=_scheduled_service_time(work_order),
            scheduledMessage=_scheduled_service_message(work_order),
        )
    except Exception:  # pragma: no cover - routing should fall through to normal intake.
        LOGGER.exception("returning caller preflight failed")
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
    """Return the flat string map expected by a Connect Lambda block."""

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
    contact_data = contact_data if isinstance(contact_data, dict) else {}
    parameters = details.get("Parameters")
    parameters = parameters if isinstance(parameters, dict) else {}
    return contact_data, parameters


def _connect_case_description(parameters: dict[str, Any]) -> str:
    """Normalize an agent-supplied issue before it reaches a Case field."""

    value = " ".join(str(parameters.get("caseDescription") or parameters.get("description") or "").split())
    if not value:
        raise VoiceFulfillmentError("the maintenance case description was empty")
    return value[:4000]


def _connect_create_maintenance_case(
    event: dict[str, Any],
    *,
    cases_client: Any | None = None,
    profiles_client: Any | None = None,
) -> dict[str, str]:
    """Create or update the Connect Case selected by the voice AI agent.

    The orchestration agent supplies only the confirmed issue details. The
    Lambda derives caller identity and the Connect contact from ContactData,
    resolves the resident through the property API, and performs the durable
    Cases transaction. This is deliberately a flow action rather than a
    model-visible property-store write, so the model cannot choose a resident,
    contact, or authorization context.
    """

    contact_data, parameters = _connect_case_parameters(event)
    endpoint = contact_data.get("CustomerEndpoint")
    endpoint = endpoint if isinstance(endpoint, dict) else {}
    caller_phone = _normalize_phone(str(endpoint.get("Address") or parameters.get("phoneNumber") or ""))
    contact_id = str(contact_data.get("ContactId") or parameters.get("contactId") or "").strip()
    description = _connect_case_description(parameters)
    requested_category = str(parameters.get("caseCategory") or parameters.get("category") or "")
    requested_severity = str(parameters.get("caseSeverity") or parameters.get("severity") or "")
    category = _category(description, requested_category)
    detected_severity = _severity(description, "")
    severity = "emergency" if detected_severity == "emergency" else _severity(description, requested_severity)

    if not caller_phone:
        return _connect_case_result(
            created=False,
            needs_csr=True,
            message="I could not verify the calling number. I’ll connect you with a representative.",
        )
    if severity == "emergency":
        return _connect_case_result(
            created=False,
            needs_csr=True,
            message="This may be urgent. I’ll connect you with a representative for immediate help.",
        )

    request_seed = contact_id or caller_phone
    request_id = (
        f"connect-case:{request_seed}:"
        f"{hashlib.sha256(description.casefold().encode('utf-8')).hexdigest()[:16]}"
    )
    cases_client = cases_client or boto3.client("connectcases")
    profiles_client = profiles_client or boto3.client("customer-profiles")
    resident, _ = _resident_context(caller_phone)
    resident_id = str(resident.get("resident_id") or "").strip()
    if not resident_id:
        raise VoiceFulfillmentError("resident context did not include a resident identifier")

    existing_work_order = _active_work_order(
        resident_id,
        cases_client,
        retry_delays_seconds=(),
    )
    if existing_work_order and existing_work_order.get("case_id"):
        case_id = str(existing_work_order["case_id"])
        _add_case_comment(case_id, description, request_id, caller_phone, cases_client)
        _ensure_case_contact(case_id, contact_id, cases_client=cases_client)
        summary = _clean_agentcore_summary(str(parameters.get("caseSummary") or ""), description)
        summary = summary or _fallback_summary(category)
        scheduled_for = _scheduled_service_time(existing_work_order)
        return _connect_case_result(
            created=True,
            action="updated",
            case_id=case_id,
            work_order_id=str(existing_work_order.get("work_order_id") or ""),
            resident_id=resident_id,
            message=(
                f"I understood that your issue is {summary}. "
                f"I added it to your existing maintenance case. Your service call is scheduled for {scheduled_for}."
            ),
        )

    work_order = _new_case_work_order(resident_id, description, category, severity, request_id)
    existing_request = _active_work_order(
        resident_id,
        cases_client,
        expected_work_order_id=str(work_order["work_order_id"]),
        active_only=False,
        retry_delays_seconds=(),
    )
    if existing_request and existing_request.get("case_id"):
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
    _ensure_case_contact(case["case_id"], contact_id, cases_client=cases_client)
    summary = _clean_agentcore_summary(str(parameters.get("caseSummary") or ""), description)
    summary = summary or _fallback_summary(category)
    callback_number = _display_phone(caller_phone)
    return _connect_case_result(
        created=True,
        action="created",
        case_id=case["case_id"],
        work_order_id=str(work_order["work_order_id"]),
        resident_id=resident_id,
        message=(
            f"I understood that your issue is {summary}. "
            f"Your maintenance case is recorded. We will call you back at {callback_number}."
        ),
    )


def _lex_response(
    event: dict[str, Any],
    *,
    state: str,
    message: str,
    attributes: dict[str, str] | None = None,
) -> dict[str, Any]:
    session_state = event.get("sessionState") or {}
    intent = session_state.get("intent") if isinstance(session_state, dict) else {}
    intent_name = str((intent or {}).get("name") or REQUEST_INTENT_NAME)
    return {
        "sessionState": {
            "dialogAction": {"type": "Close"},
            "intent": {"name": intent_name, "state": state},
            "sessionAttributes": {**_session_attributes(event), **(attributes or {})},
        },
        "messages": [{"contentType": "PlainText", "content": message}],
    }


def _callback_completion_attributes(session_attributes: dict[str, str]) -> dict[str, str]:
    if session_attributes.get("maintenanceCallbackPending", "").casefold() != "true":
        return {}
    return {
        "maintenanceCallbackPending": "false",
        "callbackChoiceRequired": "false",
    }


def _fulfill(event: dict[str, Any], *, cases_client: Any, profiles_client: Any) -> dict[str, Any]:
    description = _issue_description(event)
    session_attributes = _session_attributes(event)
    request_id = _request_id(event)
    caller_phone = _caller_phone(session_attributes)
    session_state = event.get("sessionState") or {}
    intent = session_state.get("intent") if isinstance(session_state, dict) else {}
    slots = intent.get("slots") if isinstance(intent, dict) else {}
    slots = slots if isinstance(slots, dict) else {}
    requested_category = _slot_value(slots, "MaintenanceCategory") or session_attributes.get(
        "knowledgeCaseCategory", ""
    )
    requested_severity = _slot_value(slots, "Urgency") or session_attributes.get(
        "knowledgeCaseSeverity", ""
    )
    callback_phone, callback_choice = _callback_phone(event)
    if callback_phone is None:
        if callback_choice == "another_number":
            return _lex_elicit_slot_response(
                event,
                slot_to_elicit="CallbackNumber",
                message="Please say the 10-digit phone number you would like us to use for the callback.",
                attributes={"callbackNumberChoice": "another_number"},
            )
        return _lex_elicit_slot_response(
            event,
            slot_to_elicit="CallbackNumberChoice",
            message="Would you like us to call back the number you called from, or use another number?",
        )
    resident, _ = _resident_context(caller_phone)
    resident_id = str(resident.get("resident_id") or "").strip()
    if not resident_id:
        raise VoiceFulfillmentError("resident context did not include a resident identifier")
    # An alternate number is not an identity assertion. If it is not the
    # resident's known number, start a new Case history while retaining the
    # inbound caller as the resident owner of the new Case. This keeps an
    # unknown callback number from silently appending to an existing Case.
    unknown_callback_number = (
        callback_choice == "another_number"
        and not _callback_number_is_known(callback_phone, resident)
    )
    existing_work_order = (
        None if unknown_callback_number else _active_work_order(resident_id, cases_client)
    )
    returning_caller = session_attributes.get("returningCallerPrompted", "").lower() == "true"
    LOGGER.info(
        "maintenance fulfillment resident_id=%s callback_choice=%s unknown_callback=%s returning_prompted=%s existing_case_id=%s",
        resident_id,
        callback_choice,
        unknown_callback_number,
        returning_caller,
        str((existing_work_order or {}).get("case_id") or ""),
    )
    scheduled_for = _scheduled_service_time(existing_work_order) if existing_work_order else ""
    review = _agentcore_maintenance_review(
        description,
        request_id,
        requested_category=requested_category,
        requested_severity=requested_severity,
        returning_caller=returning_caller or existing_work_order is not None,
        scheduled_for=scheduled_for,
    )
    if _is_scheduled_service_question(description):
        # A status question is a read-only Case lookup. Keep it out of the
        # write path even if the model classified the wording as unclear.
        review = {**review, "in_scope": True, "intent": "scheduled_service_question"}
    if not review["in_scope"]:
        return _scope_retry_response(event, _scope_attempts(session_attributes) + 1)
    if review["intent"] == "scheduled_service_question":
        if not existing_work_order:
            return _lex_response(
                event,
                state="Failed",
                message="I could not find an active maintenance service call, so I’ll connect you with a customer service representative.",
                attributes={"maintenanceScopeAttempts": "0", "escalateToCsr": "true"},
            )
        technician = str(existing_work_order.get("technician") or "").strip()
        assignment = (
            f" The assigned technician is {technician}."
            if technician and technician.casefold() != "unassigned"
            else " A technician has not been assigned yet."
        )
        return _lex_response(
            event,
            state="Fulfilled",
            message=f"Your service call is scheduled for {scheduled_for}.{assignment}",
            attributes={
                "maintenanceScopeAttempts": "0",
                "caseId": str(existing_work_order.get("case_id") or ""),
                "workOrderId": str(existing_work_order.get("work_order_id") or ""),
                "returningCallerPrompted": "false",
                **_callback_completion_attributes(session_attributes),
            },
        )
    if existing_work_order:
        if not returning_caller:
            return _lex_elicit_slot_response(
                event,
                message=(
                    f"{_scheduled_service_message(existing_work_order)} "
                    "If it is something else, tell me about the home repair you need."
                ),
                attributes={
                    "maintenanceScopeAttempts": "0",
                    "returningCallerPrompted": "true",
                },
            )
        if review["intent"] not in {"new_maintenance", "additional_maintenance"}:
            return _scope_retry_response(event, _scope_attempts(session_attributes) + 1)
        case_id = str(existing_work_order.get("case_id") or "")
        if not case_id:
            raise VoiceFulfillmentError("could not find the existing maintenance case")
        _add_case_comment(case_id, description, request_id, callback_phone, cases_client)
        _ensure_case_contact(
            case_id,
            session_attributes.get("contactId", ""),
            cases_client=cases_client,
        )
        summary = review["summary"] or _fallback_summary(str(review["category"]))
        callback_number = _display_phone(callback_phone)
        message = (
            f"Okay. I understood that your issue is {summary}. "
            "I’ve added it to your existing maintenance case. "
            f"Your service call is scheduled for {scheduled_for}. We will call you back at {callback_number}."
        )
        return _lex_response(
            event,
            state="Fulfilled",
            message=message,
            attributes={
                "caseId": case_id,
                "workOrderId": str(existing_work_order.get("work_order_id") or ""),
                "residentId": resident_id,
                "category": str(review["category"]),
                "severity": str(review["severity"]),
                "maintenanceScopeAttempts": "0",
                "returningCallerPrompted": "false",
                **_callback_completion_attributes(session_attributes),
            },
        )
    category = str(review["category"])
    severity = str(review["severity"])
    work_order = _new_case_work_order(resident_id, description, category, severity, request_id)
    existing_request = _active_work_order(
        resident_id,
        cases_client,
        expected_work_order_id=str(work_order["work_order_id"]),
        active_only=False,
    )
    if existing_request and existing_request.get("case_id"):
        case_id = str(existing_request["case_id"])
        _ensure_case_contact(
            case_id,
            session_attributes.get("contactId", ""),
            cases_client=cases_client,
        )
        callback_number = _display_phone(callback_phone)
        return _lex_response(
            event,
            state="Fulfilled",
            message=(
                "This maintenance request was already recorded in Case "
                f"{case_id}. We will call you back at {callback_number}."
            ),
            attributes={
                "caseId": case_id,
                "workOrderId": str(work_order["work_order_id"]),
                "residentId": resident_id,
                "category": category,
                "severity": severity,
                "maintenanceScopeAttempts": "0",
                **_callback_completion_attributes(session_attributes),
            },
        )
    profile_arn = _profile_arn(callback_phone, resident, profiles_client)
    case = _create_case(
        resident,
        work_order,
        description,
        severity,
        profile_arn,
        request_id,
        cases_client,
        callback_phone=callback_phone,
        channel=session_attributes.get("channel", "voice"),
    )
    _ensure_case_contact(
        case["case_id"],
        session_attributes.get("contactId", ""),
        cases_client=cases_client,
    )
    summary = review["summary"] or _fallback_summary(category)
    callback_number = _display_phone(callback_phone)
    message = (
        f"Okay. I understood that your issue is {summary}. "
        f"We have created a maintenance case for it. We will call you back at {callback_number}."
    )
    return _lex_response(
        event,
        state="Fulfilled",
        message=message,
        attributes={
            "caseId": case["case_id"],
            "workOrderId": str(work_order["work_order_id"]),
            "residentId": resident_id,
            "category": category,
            "severity": severity,
            "maintenanceScopeAttempts": "0",
            **_callback_completion_attributes(session_attributes),
        },
    )


def _knowledge_case_event(event: dict[str, Any], response: KnowledgeResponse) -> dict[str, Any]:
    """Adapt an explicit knowledge Case confirmation to the existing writer."""

    current_slots = _intent_slots(event)
    session_attributes = {
        **_session_attributes(event),
        "maintenanceCallbackPending": "true",
        # Confirming a Case offer is not the callback-number question. For the
        # knowledge path, use the verified inbound number unless the channel
        # already supplied an explicit callback choice (the chat test flow
        # does). The direct maintenance path still elicits an alternate number
        # when the caller asks for one.
        "callbackChoiceRequired": "false",
        "callbackNumberChoice": _session_attributes(event).get("callbackNumberChoice", "called_from"),
        "knowledgeCaseDescription": response.case_description[:4000],
        "knowledgeCaseCategory": response.category,
        "knowledgeCaseSeverity": response.severity,
    }
    return {
        "invocationSource": "FulfillmentCodeHook",
        "sessionId": _request_id(event),
        "inputTranscript": response.case_description,
        "sessionState": {
            "sessionAttributes": session_attributes,
            "intent": {
                "name": REQUEST_INTENT_NAME,
                # The deployed Lex intent declares only these two callback
                # slots. Knowledge classification is carried in session
                # attributes so the confirmation response remains valid.
                "slots": {
                    "CallbackNumberChoice": current_slots.get("CallbackNumberChoice"),
                    "CallbackNumber": current_slots.get("CallbackNumber"),
                },
            },
        },
    }


def _knowledge_lex_response(event: dict[str, Any], response: KnowledgeResponse) -> dict[str, Any]:
    attributes = {
        "knowledgeDecision": response.decision,
        "knowledgeEvidenceIds": ",".join(response.evidence_ids)[:500],
        "knowledgeFollowUpPending": "false",
    }
    message = response.message
    if response.case_confirmation_required and CASE_OFFER_PROMPT in message:
        prefix, offer, suffix = message.partition(CASE_OFFER_PROMPT)
        message = f"{compact_spoken_response(prefix)} {offer}{suffix}".strip()
    elif response.route != "EMERGENCY":
        message = compact_spoken_response(message) or message
    if response.case_confirmation_required:
        attributes["knowledgeCaseOfferPending"] = "true"
        return _lex_elicit_intent_response(event, message=message, attributes=attributes)
    if response.decision == "CLARIFY":
        return _lex_elicit_intent_response(event, message=message, attributes=attributes)
    if response.decision == "ESCALATE":
        attributes["escalateToCsr"] = "true"
        return _lex_response(event, state="Failed", message=message, attributes=attributes)
    attributes["knowledgeFollowUpPending"] = "true"
    if KNOWLEDGE_FOLLOW_UP_PROMPT.casefold() not in message.casefold():
        message = f"{message} {KNOWLEDGE_FOLLOW_UP_PROMPT}".strip()
    return _lex_elicit_intent_response(event, message=message, attributes=attributes)


def _knowledge_fulfill(
    event: dict[str, Any],
    *,
    cases_client: Any,
    profiles_client: Any,
) -> dict[str, Any]:
    question = _knowledge_question(event)
    if not question:
        raise KnowledgeAgentError("the knowledge question was empty")
    session_attributes = _session_attributes(event)
    if session_attributes.get("knowledgeFollowUpPending", "").casefold() == "true":
        follow_up = _parse_knowledge_follow_up(question)
        if follow_up is False:
            return _lex_response(
                event,
                state="Fulfilled",
                message="Thanks for calling Horizon Residential. Goodbye.",
                attributes={
                    "knowledgeFollowUpPending": "false",
                    "knowledgeDecision": "ANSWER",
                },
            )
        if follow_up is True:
            return _lex_elicit_intent_response(
                event,
                message="What else can I help you with?",
                attributes={
                    "knowledgeFollowUpPending": "false",
                    "knowledgeDecision": "",
                },
            )
    try:
        response = _knowledge_orchestrator().handle(_request_id(event), question)
    except KnowledgeAgentError:
        fallback = _maintenance_case_offer_if_clear(event, question)
        if fallback is not None:
            return fallback
        raise
    LOGGER.info(
        "knowledge LLM route=%s decision=%s action=%s case_offer=%s evidence_count=%s retrieval_query_count=%s",
        response.route,
        response.decision,
        response.action,
        response.case_confirmation_required,
        len(response.evidence_ids),
        len(response.retrieval_queries),
    )
    if response.action == "CREATE_CASE":
        return _fulfill(
            _knowledge_case_event(event, response),
            cases_client=cases_client,
            profiles_client=profiles_client,
        )
    if response.decision == "ESCALATE" and response.route != "FAQ":
        fallback = _maintenance_case_offer_if_clear(event, question)
        if fallback is not None:
            return fallback
    return _knowledge_lex_response(event, response)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lex V2 Lambda code hook entry point."""

    request = event if isinstance(event, dict) else {}
    if isinstance(request.get("Details"), dict):
        _, parameters = _connect_case_parameters(request)
        if str(parameters.get("caseAction") or "").casefold() == "create":
            try:
                return _connect_create_maintenance_case(request)
            except Exception as exc:
                LOGGER.exception("Connect voice agent Case action failed")
                return _connect_case_result(
                    created=False,
                    needs_csr=True,
                    message="I could not finish recording the maintenance request. I’ll connect you with a representative.",
                    action=type(exc).__name__,
                )
        return _connect_preflight(request)
    if request.get("invocationSource") != "FulfillmentCodeHook":
        return _lex_response(
            request,
            state="Failed",
            message="I can help with a maintenance request. Please briefly describe the problem.",
        )
    if not _event_user_text(request):
        return _scope_retry_response(
            request,
            _scope_attempts(_session_attributes(request)) + 1,
        )
    try:
        if _should_route_knowledge(request):
            return _knowledge_fulfill(
                request,
                cases_client=boto3.client("connectcases"),
                profiles_client=boto3.client("customer-profiles"),
            )
        return _fulfill(
            request,
            cases_client=boto3.client("connectcases"),
            profiles_client=boto3.client("customer-profiles"),
        )
    except Exception as exc:
        LOGGER.exception("voice maintenance fulfillment failed")
        if _should_route_knowledge(request):
            return _lex_response(
                request,
                state="Failed",
                message="Sorry, I couldn't resolve that. I'll connect you with a specialist.",
                attributes={"escalateToCsr": "true", "fulfillmentError": type(exc).__name__},
            )
        return _lex_response(
            request,
            state="Failed",
            message="Sorry, I couldn't open the maintenance request. Please try again.",
            attributes={"fulfillmentError": type(exc).__name__},
        )

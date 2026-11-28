"""Read-only Bedrock Knowledge Base retrieval and conversation policy.

This module deliberately stops at a decision contract. It can answer from
retrieved evidence, ask one clarification question, escalate, or offer a
maintenance Case. Both the default bounded path and the opt-in multi-step
AgentCore path are read-only; neither calls Cases, the property API, or a
write-capable AgentCore tool. The channel adapter owns the eventual explicit
Case action.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import PurePosixPath
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import unquote, urlparse

from integrations.prompt_management import BedrockManagedPromptRenderer, PromptRenderer
from integrations.runtime_config import resolve_knowledge_agent_mode, resolve_prompt_arns

LOGGER = logging.getLogger(__name__)
LOGGER.setLevel(logging.INFO)

DECISIONS = {"ANSWER", "ANSWER_WITH_CASE_OFFER", "CLARIFY", "ESCALATE"}
ACTIONS = {"NONE", "CREATE_CASE", "CLOSE"}
INTAKE_ROUTES = {"FAQ", "CASE", "OVERLAP", "EMERGENCY", "CLARIFY"}
ALLOWED_CATEGORIES = {"hvac", "plumbing", "electrical", "appliance", "general"}
ALLOWED_SEVERITIES = {"low", "normal", "high", "emergency"}
DEFAULT_NUMBER_OF_RESULTS = 5
DEFAULT_MAX_CLARIFICATIONS = 2
DEFAULT_SESSION_TTL_SECONDS = 1800
DEFAULT_MAX_RETRIEVAL_QUERIES = 3
MAX_STORED_EVIDENCE_ITEMS = DEFAULT_NUMBER_OF_RESULTS * DEFAULT_MAX_RETRIEVAL_QUERIES
MAX_STORED_EVIDENCE_TEXT_CHARS = 6000
MAX_MODEL_JSON_ATTEMPTS = 2
MAX_INTAKE_RECONSIDERATIONS = 1
CASE_OFFER_PROMPT = "Would you like me to create a maintenance request for this issue?"
DEFAULT_CLARIFICATION_QUESTION = "Could you tell me a little more about what you need help with?"
EXPLICIT_MAINTENANCE_REQUEST_PATTERNS = (
    r"\b(?:send|dispatch)\s+(?:someone|a technician|maintenance|service)",
    r"\b(?:repair|fix|service|inspect)\s+(?:my|the|this|it|our)\b",
    r"\b(?:need|want|would like|can)\s+(?:someone|a technician|maintenance|service|repair|inspection)\b",
    r"\b(?:create|submit|open|schedule|request)\s+(?:a\s+)?maintenance\s+(?:request|visit|service)\b",
    r"\b(?:have|get)\s+(?:someone|a technician|maintenance|service)\s+(?:come|out|to)\b",
)
# The synthesis prompt owns concision so it can cover every clause in a
# multipart question. This is only a last-resort transport guard for malformed
# or runaway model output; it does not select the first two sentences.
MAX_SPOKEN_RESPONSE_CHARS = 900
GROUNDING_ESCALATION_MESSAGE = "I couldn't find a reliable answer. I'll connect you with a specialist."
DETAIL_ESCALATION_MESSAGE = "I still need more detail. I'll connect you with a specialist."
EMERGENCY_ESCALATION_MESSAGE = (
    "This may be an immediate safety issue. Please stop using the affected equipment, move to a safe place, "
    "and contact emergency or building support services now. I’ll connect you with a support specialist."
)


class KnowledgeAgentError(RuntimeError):
    """Raised when a knowledge boundary cannot produce a safe decision."""


class KnowledgeConfigurationError(KnowledgeAgentError):
    """Raised when a required KB or orchestration configuration is missing."""


@dataclass(frozen=True)
class KnowledgeCandidate:
    """A normalized, untrusted result returned by Bedrock Retrieve."""

    evidence_id: str
    text: str
    score: float
    title: str = ""
    uri: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class KnowledgeIntakeDecision:
    """Validated pre-retrieval route and optional query-decomposition plan."""

    route: str
    sufficient: bool
    normalized_request: str = ""
    missing_information: tuple[str, ...] = ()
    clarification_question: str = ""
    retrieval_queries: tuple[str, ...] = ()


@dataclass(frozen=True)
class KnowledgeDecision:
    decision: str
    response: str = ""
    clarification_question: str = ""
    evidence_ids: tuple[str, ...] = ()
    case_description: str = ""
    category: str = "general"
    severity: str = "normal"
    route: str = ""
    retrieval_queries: tuple[str, ...] = ()
    # Internal handoff used when synthesis asks for a post-RAG clarification.
    # It is never returned to the channel adapter.
    retrieved_evidence: tuple[KnowledgeCandidate, ...] = ()


@dataclass(frozen=True)
class KnowledgeResponse:
    decision: str
    message: str
    evidence_ids: tuple[str, ...] = ()
    action: str = "NONE"
    case_confirmation_required: bool = False
    case_description: str = ""
    category: str = "general"
    severity: str = "normal"
    clarification_count: int = 0
    retrieval_queries: tuple[str, ...] = ()
    route: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "message": self.message,
            "evidence_ids": list(self.evidence_ids),
            "action": self.action,
            "case_confirmation_required": self.case_confirmation_required,
            "case_description": self.case_description,
            "category": self.category,
            "severity": self.severity,
            "clarification_count": self.clarification_count,
            "retrieval_queries": list(self.retrieval_queries),
            "route": self.route,
        }


@dataclass
class KnowledgeSessionState:
    session_id: str
    original_question: str = ""
    clarification_count: int = 0
    awaiting_clarification: bool = False
    post_rag_clarification_pending: bool = False
    pending_case_offer: bool = False
    pending_case_description: str = ""
    pending_category: str = "general"
    pending_severity: str = "normal"
    evidence_ids: list[str] = field(default_factory=list)
    retrieved_evidence: list[dict[str, Any]] = field(default_factory=list)
    retrieval_queries: list[str] = field(default_factory=list)
    route: str = ""
    resolved_action: str = ""
    resolved_input_hash: str = ""

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "KnowledgeSessionState":
        fields = {field_name for field_name in cls.__dataclass_fields__}
        payload = {key: item for key, item in value.items() if key in fields}
        payload["session_id"] = str(payload.get("session_id") or "")
        try:
            payload["clarification_count"] = max(0, int(payload.get("clarification_count", 0)))
        except (TypeError, ValueError):
            payload["clarification_count"] = 0
        evidence_ids = payload.get("evidence_ids", [])
        payload["evidence_ids"] = [str(item) for item in evidence_ids] if isinstance(evidence_ids, list) else []
        payload["post_rag_clarification_pending"] = bool(payload.get("post_rag_clarification_pending", False))
        retrieved_evidence = payload.get("retrieved_evidence", [])
        payload["retrieved_evidence"] = (
            [item for item in retrieved_evidence if isinstance(item, dict)][:MAX_STORED_EVIDENCE_ITEMS]
            if isinstance(retrieved_evidence, list)
            else []
        )
        retrieval_queries = payload.get("retrieval_queries", [])
        payload["retrieval_queries"] = (
            [str(item)[:300] for item in retrieval_queries if str(item).strip()][:DEFAULT_MAX_RETRIEVAL_QUERIES]
            if isinstance(retrieval_queries, list)
            else []
        )
        payload["route"] = str(payload.get("route") or "").strip().upper()
        payload["resolved_action"] = str(payload.get("resolved_action") or "")
        payload["resolved_input_hash"] = str(payload.get("resolved_input_hash") or "")
        return cls(**payload)


class KnowledgeSessionStore(Protocol):
    def get(self, session_id: str) -> KnowledgeSessionState | None: ...

    def put(self, state: KnowledgeSessionState) -> None: ...

    def delete(self, session_id: str) -> None: ...


class InMemoryKnowledgeSessionStore:
    """Small local/test store; production deployments use the DynamoDB adapter."""

    def __init__(self) -> None:
        self._states: dict[str, KnowledgeSessionState] = {}

    def get(self, session_id: str) -> KnowledgeSessionState | None:
        state = self._states.get(session_id)
        if state is None:
            return None
        return KnowledgeSessionState.from_dict(asdict(state))

    def put(self, state: KnowledgeSessionState) -> None:
        self._states[state.session_id] = KnowledgeSessionState.from_dict(asdict(state))

    def delete(self, session_id: str) -> None:
        self._states.pop(session_id, None)


class DynamoKnowledgeSessionStore:
    """DynamoDB adapter for short-lived, non-authoritative conversation state."""

    def __init__(self, table_name: str, *, client: Any = None, ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS) -> None:
        if not table_name:
            raise KnowledgeConfigurationError("knowledge session table is not configured")
        if client is None:
            import boto3

            client = boto3.client("dynamodb")
        self.client = client
        self.table_name = table_name
        self.ttl_seconds = ttl_seconds

    def get(self, session_id: str) -> KnowledgeSessionState | None:
        response = self.client.get_item(
            TableName=self.table_name,
            Key={"SessionId": {"S": session_id}},
            ConsistentRead=True,
        )
        item = response.get("Item") or {}
        encoded = item.get("StateJson", {}).get("S") if isinstance(item, dict) else None
        if not encoded:
            return None
        try:
            payload = json.loads(encoded)
        except (TypeError, json.JSONDecodeError) as exc:
            raise KnowledgeAgentError("knowledge session state is malformed") from exc
        return KnowledgeSessionState.from_dict(payload) if isinstance(payload, dict) else None

    def put(self, state: KnowledgeSessionState) -> None:
        self.client.put_item(
            TableName=self.table_name,
            Item={
                "SessionId": {"S": state.session_id},
                "StateJson": {"S": json.dumps(asdict(state), sort_keys=True)},
                "ExpiresAt": {"N": str(int(time.time()) + self.ttl_seconds)},
            },
        )

    def delete(self, session_id: str) -> None:
        self.client.delete_item(
            TableName=self.table_name,
            Key={"SessionId": {"S": session_id}},
        )


class KnowledgeRetriever(Protocol):
    def retrieve(self, question: str) -> list[KnowledgeCandidate]: ...


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _is_explicit_maintenance_request(value: str) -> bool:
    """Recognize an explicit service action without treating every FAQ as a Case."""

    normalized = " ".join(str(value or "").casefold().split())
    return any(re.search(pattern, normalized) for pattern in EXPLICIT_MAINTENANCE_REQUEST_PATTERNS)


def _source_id(uri: str, text: str) -> str:
    parsed = urlparse(uri)
    path = unquote(parsed.path or uri)
    name = PurePosixPath(path).name
    if name:
        name = re.sub(r"\.md(?:\.metadata)?(?:\.json)?$", "", name)
        if name:
            return name[:160]
    return f"retrieval-{hashlib.sha256(f'{uri}|{text}'.encode('utf-8')).hexdigest()[:16]}"


def _metadata_value(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _serialize_evidence(candidates: tuple[KnowledgeCandidate, ...] | list[KnowledgeCandidate]) -> list[dict[str, Any]]:
    """Serialize untrusted retrieval results for a short-lived session snapshot."""

    serialized: list[dict[str, Any]] = []
    for candidate in candidates[:MAX_STORED_EVIDENCE_ITEMS]:
        serialized.append(
            {
                "evidence_id": str(candidate.evidence_id)[:160],
                "text": str(candidate.text)[:MAX_STORED_EVIDENCE_TEXT_CHARS],
                "score": max(0.0, float(candidate.score)),
                "title": str(candidate.title)[:240],
                "uri": str(candidate.uri)[:1000],
                "metadata": {
                    str(key): _metadata_value(value)
                    for key, value in (candidate.metadata or {}).items()
                },
            }
        )
    return serialized


def _deserialize_evidence(payload: list[dict[str, Any]]) -> list[KnowledgeCandidate]:
    """Rehydrate only the bounded evidence fields needed for synthesis."""

    candidates: list[KnowledgeCandidate] = []
    for raw in payload[:MAX_STORED_EVIDENCE_ITEMS]:
        evidence_id = " ".join(str(raw.get("evidence_id") or "").split()).strip()
        text = " ".join(str(raw.get("text") or "").split()).strip()
        if not evidence_id or not text:
            continue
        try:
            score = max(0.0, float(raw.get("score", 0.0)))
        except (TypeError, ValueError):
            score = 0.0
        metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
        candidates.append(
            KnowledgeCandidate(
                evidence_id=evidence_id[:160],
                text=text[:MAX_STORED_EVIDENCE_TEXT_CHARS],
                score=score,
                title=" ".join(str(raw.get("title") or "").split())[:240],
                uri=str(raw.get("uri") or "")[:1000],
                metadata={str(key): _metadata_value(value) for key, value in metadata.items()},
            )
        )
    return candidates


def _format_evidence(candidates: list[KnowledgeCandidate] | tuple[KnowledgeCandidate, ...]) -> str:
    """Format evidence for an LLM as untrusted, bounded context."""

    blocks = [
        f"<evidence id={json.dumps(candidate.evidence_id)} title={json.dumps(candidate.title)}>"
        f"{candidate.text}</evidence>"
        for candidate in candidates[:MAX_STORED_EVIDENCE_ITEMS]
    ]
    return "\n\n".join(blocks)[:24000] or "NO_RETRIEVED_EVIDENCE"


class BedrockKnowledgeRetriever:
    """Call Bedrock Agent Runtime Retrieve and normalize its evidence."""

    def __init__(
        self,
        knowledge_base_id: str,
        *,
        client: Any = None,
        number_of_results: int = DEFAULT_NUMBER_OF_RESULTS,
    ) -> None:
        if not knowledge_base_id:
            raise KnowledgeConfigurationError("HORIZON_KNOWLEDGE_BASE_ID is not configured")
        if client is None:
            import boto3

            client = boto3.client("bedrock-agent-runtime")
        self.client = client
        self.knowledge_base_id = knowledge_base_id
        self.number_of_results = max(1, min(10, int(number_of_results)))

    def retrieve(self, question: str) -> list[KnowledgeCandidate]:
        response = self.client.retrieve(
            knowledgeBaseId=self.knowledge_base_id,
            retrievalQuery={"text": question[:2000]},
            retrievalConfiguration={
                "vectorSearchConfiguration": {"numberOfResults": self.number_of_results}
            },
        )
        candidates: list[KnowledgeCandidate] = []
        seen_ids: set[str] = set()
        for raw in response.get("retrievalResults") or []:
            if not isinstance(raw, dict):
                continue
            content = raw.get("content") if isinstance(raw.get("content"), dict) else {}
            text = str(content.get("text") or "").strip()
            if not text:
                continue
            location = raw.get("location") if isinstance(raw.get("location"), dict) else {}
            uri = ""
            for location_type in ("s3Location", "webLocation", "confluenceLocation"):
                location_value = location.get(location_type)
                if isinstance(location_value, dict):
                    uri = str(location_value.get("uri") or location_value.get("url") or "")
                    if uri:
                        break
            raw_metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            metadata = {
                str(key): _metadata_value(value)
                for key, value in raw_metadata.items()
            }
            evidence_id = str(
                metadata.get("document_id")
                or metadata.get("documentId")
                or _source_id(uri, text)
            ).strip()
            if not evidence_id or evidence_id in seen_ids:
                continue
            seen_ids.add(evidence_id)
            try:
                score = float(raw.get("score", 0.0))
            except (TypeError, ValueError):
                score = 0.0
            candidates.append(
                KnowledgeCandidate(
                    evidence_id=evidence_id,
                    text=text[:6000],
                    score=max(0.0, score),
                    title=str(metadata.get("title") or "").strip(),
                    uri=uri,
                    metadata=metadata,
                )
            )
        return candidates


class KnowledgeDecisionEngine(Protocol):
    def decide_intake(
        self,
        question: str,
        *,
        clarification_count: int,
        runtime_session_id: str = "",
    ) -> KnowledgeIntakeDecision: ...

    def decide(
        self,
        question: str,
        candidates: list[KnowledgeCandidate],
        *,
        clarification_count: int,
        route: str,
        retrieval_queries: tuple[str, ...],
        runtime_session_id: str = "",
    ) -> KnowledgeDecision: ...

    def decide_from_evidence(
        self,
        question: str,
        candidates: list[KnowledgeCandidate],
        *,
        clarification_count: int,
        route: str,
        retrieval_queries: tuple[str, ...],
        runtime_session_id: str = "",
    ) -> KnowledgeDecision: ...


class KnowledgeAgentDecisionEngine(Protocol):
    """Contract for the parallel true-agent knowledge path."""

    def decide(
        self,
        question: str,
        *,
        clarification_count: int,
        runtime_session_id: str = "",
    ) -> KnowledgeDecision: ...

    def decide_from_evidence(
        self,
        question: str,
        candidates: list[KnowledgeCandidate],
        *,
        clarification_count: int,
        route: str,
        retrieval_queries: tuple[str, ...],
        runtime_session_id: str = "",
    ) -> KnowledgeDecision: ...


class _UnavailableKnowledgeDecisionEngine:
    """Keep the bounded fallback explicit when only the true-agent config exists."""

    def decide_intake(
        self,
        question: str,
        *,
        clarification_count: int,
        runtime_session_id: str = "",
    ) -> KnowledgeIntakeDecision:
        del question, clarification_count, runtime_session_id
        raise KnowledgeAgentError("bounded knowledge engine is not configured")

    def decide(
        self,
        question: str,
        candidates: list[KnowledgeCandidate],
        *,
        clarification_count: int,
        route: str,
        retrieval_queries: tuple[str, ...],
        runtime_session_id: str = "",
    ) -> KnowledgeDecision:
        del question, candidates, clarification_count, route, retrieval_queries, runtime_session_id
        raise KnowledgeAgentError("bounded knowledge engine is not configured")

    def decide_from_evidence(
        self,
        question: str,
        candidates: list[KnowledgeCandidate],
        *,
        clarification_count: int,
        route: str,
        retrieval_queries: tuple[str, ...],
        runtime_session_id: str = "",
    ) -> KnowledgeDecision:
        del question, candidates, clarification_count, route, retrieval_queries, runtime_session_id
        raise KnowledgeAgentError("bounded knowledge engine is not configured")


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    value = str(raw or "").strip().replace("```json", "").replace("```", "").strip()
    start, end = value.find("{"), value.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(value[start : end + 1])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _stream_text(response: dict[str, Any]) -> str:
    stream = response.get("stream")
    fragments: list[str] = []
    if stream is not None:
        for event in stream:
            if not isinstance(event, dict):
                continue
            delta = (event.get("contentBlockDelta") or {}).get("delta")
            if isinstance(delta, dict) and delta.get("text"):
                fragments.append(str(delta["text"]))
    if fragments:
        return "".join(fragments)
    output = response.get("output")
    if isinstance(output, dict):
        message = output.get("message") if isinstance(output.get("message"), dict) else {}
        content = message.get("content") if isinstance(message.get("content"), list) else []
        return "".join(str(item.get("text")) for item in content if isinstance(item, dict) and item.get("text"))
    return ""


def _normalized_tool_name(value: Any) -> str:
    return str(value or "").strip().rsplit("___", 1)[-1]


def _tool_result_payload(value: Any) -> dict[str, Any] | None:
    """Decode a Gateway tool result without trusting arbitrary tool fields."""

    payload: Any = value
    if isinstance(payload, dict) and "json" in payload:
        payload = payload.get("json")
    elif isinstance(payload, dict) and "text" in payload:
        payload = _parse_json_object(str(payload.get("text") or ""))
    if isinstance(payload, str):
        payload = _parse_json_object(payload)
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if isinstance(data, dict) and "evidence" in data:
        payload = data
    return payload


def _stream_agent_output(
    response: dict[str, Any],
) -> tuple[str, list[KnowledgeCandidate], tuple[str, ...]]:
    """Collect final text, search queries, and evidence from an AgentCore stream.

    AgentCore emits tool-use input and tool-result content blocks before the
    final text block. The parser keeps only the typed search result fields and
    ignores reasoning, status, and any model-controlled authorization context.
    """

    stream = response.get("stream")
    text_fragments: list[str] = []
    tool_names_by_id: dict[str, str] = {}
    tool_names_by_index: dict[int, str] = {}
    tool_inputs_by_index: dict[int, list[Any]] = {}
    result_names_by_index: dict[int, str] = {}
    result_text_fragments_by_index: dict[int, list[str]] = {}
    result_payloads: list[tuple[str, Any]] = []

    def consume_event(event: Any) -> None:
        if not isinstance(event, dict):
            return
        start_block = event.get("contentBlockStart") or {}
        start_index = start_block.get("contentBlockIndex")
        try:
            index = int(start_index) if start_index is not None else -1
        except (TypeError, ValueError):
            index = -1
        start = start_block.get("start") if isinstance(start_block, dict) else {}
        if not isinstance(start, dict):
            start = {}
        tool_use = start.get("toolUse")
        if isinstance(tool_use, dict):
            name = _normalized_tool_name(tool_use.get("name"))
            tool_use_id = str(tool_use.get("toolUseId") or "").strip()
            if index >= 0:
                tool_names_by_index[index] = name
                tool_inputs_by_index.setdefault(index, [])
            if tool_use_id:
                tool_names_by_id[tool_use_id] = name
        tool_result = start.get("toolResult")
        if isinstance(tool_result, dict):
            tool_use_id = str(tool_result.get("toolUseId") or "").strip()
            name = tool_names_by_id.get(tool_use_id, "")
            if index >= 0:
                result_names_by_index[index] = name

        delta_block = event.get("contentBlockDelta") or {}
        delta = delta_block.get("delta") if isinstance(delta_block, dict) else {}
        if not isinstance(delta, dict):
            return
        if delta.get("text"):
            text_fragments.append(str(delta["text"]))
        delta_index = delta_block.get("contentBlockIndex") if isinstance(delta_block, dict) else None
        try:
            index = int(delta_index) if delta_index is not None else -1
        except (TypeError, ValueError):
            index = -1
        tool_use_delta = delta.get("toolUse")
        if isinstance(tool_use_delta, dict) and index >= 0:
            input_fragment = tool_use_delta.get("input")
            if input_fragment is not None:
                tool_inputs_by_index.setdefault(index, []).append(input_fragment)
        tool_result_delta = delta.get("toolResult")
        if isinstance(tool_result_delta, list):
            name = result_names_by_index.get(index) or tool_names_by_index.get(index, "")
            for payload in tool_result_delta:
                if isinstance(payload, dict) and isinstance(payload.get("text"), str):
                    result_text_fragments_by_index.setdefault(index, []).append(payload["text"])
                elif isinstance(payload, dict) and isinstance(payload.get("json"), str):
                    result_text_fragments_by_index.setdefault(index, []).append(payload["json"])
                else:
                    result_payloads.append((name, payload))

    if stream is not None:
        for event in stream:
            consume_event(event)
    else:
        output = response.get("output")
        if isinstance(output, dict):
            message = output.get("message") if isinstance(output.get("message"), dict) else {}
            content = message.get("content") if isinstance(message.get("content"), list) else []
            for index, block in enumerate(content):
                if not isinstance(block, dict):
                    continue
                if block.get("text"):
                    text_fragments.append(str(block["text"]))
                tool_use = block.get("toolUse")
                if isinstance(tool_use, dict):
                    name = _normalized_tool_name(tool_use.get("name"))
                    tool_names_by_index[index] = name
                    tool_inputs_by_index[index] = [tool_use.get("input") or ""]
                tool_result = block.get("toolResult")
                if isinstance(tool_result, dict):
                    result_payloads.append((tool_names_by_index.get(index, ""), tool_result))

    for index, fragments in result_text_fragments_by_index.items():
        name = result_names_by_index.get(index) or tool_names_by_index.get(index, "")
        result_payloads.append((name, "".join(fragments)))

    queries: list[str] = []
    for index, fragments in tool_inputs_by_index.items():
        if tool_names_by_index.get(index) != "search_knowledge_base":
            continue
        raw_input: Any = (
            fragments[0]
            if len(fragments) == 1 and not isinstance(fragments[0], str)
            else "".join(str(fragment) for fragment in fragments)
        )
        parsed = _tool_result_payload(raw_input)
        if not isinstance(parsed, dict):
            continue
        query = " ".join(str(parsed.get("query") or "").split()).strip()
        if query and len(query) <= 300:
            queries.append(query)

    candidates: list[KnowledgeCandidate] = []
    seen_ids: dict[str, int] = {}
    for tool_name, raw_result in result_payloads:
        if tool_name and tool_name != "search_knowledge_base":
            continue
        payload = _tool_result_payload(raw_result)
        evidence = payload.get("evidence") if isinstance(payload, dict) else None
        if not isinstance(evidence, list):
            continue
        for raw_candidate in evidence:
            if not isinstance(raw_candidate, dict):
                continue
            evidence_id = " ".join(str(raw_candidate.get("evidence_id") or "").split()).strip()
            text = " ".join(str(raw_candidate.get("text") or "").split()).strip()
            if not evidence_id or not text:
                continue
            try:
                score = max(0.0, float(raw_candidate.get("score", 0.0)))
            except (TypeError, ValueError):
                score = 0.0
            candidate = KnowledgeCandidate(
                evidence_id=evidence_id[:160],
                text=text[:6000],
                score=score,
                title=" ".join(str(raw_candidate.get("title") or "").split())[:240],
                uri=str(raw_candidate.get("uri") or "")[:1000],
                metadata=(
                    dict(raw_candidate.get("metadata"))
                    if isinstance(raw_candidate.get("metadata"), dict)
                    else {}
                ),
            )
            previous_index = seen_ids.get(candidate.evidence_id)
            if previous_index is None:
                seen_ids[candidate.evidence_id] = len(candidates)
                candidates.append(candidate)
            elif candidate.score > candidates[previous_index].score:
                candidates[previous_index] = candidate

    return "".join(text_fragments), candidates, tuple(dict.fromkeys(queries))


def compact_spoken_response(value: str) -> str:
    """Normalize resident-facing text without dropping multipart answers.

    The model prompt owns the semantic compression. This function only removes
    formatting noise and applies a generous word-boundary ceiling if a model
    ignores the prompt entirely.
    """

    text = " ".join(str(value or "").split()).strip()
    if not text:
        return ""
    if len(text) <= MAX_SPOKEN_RESPONSE_CHARS:
        return text
    words: list[str] = []
    for word in text.split():
        candidate = " ".join([*words, word])
        if len(candidate) > MAX_SPOKEN_RESPONSE_CHARS:
            break
        words.append(word)
    return " ".join(words).rstrip(" ,;:")


class AgentCoreKnowledgeDecisionEngine:
    """Use AgentCore with versioned Bedrock-managed prompts for knowledge decisions."""

    def __init__(
        self,
        harness_arn: str,
        *,
        intake_prompt_arn: str,
        synthesis_prompt_arn: str,
        prompt_renderer: PromptRenderer | None = None,
        client: Any = None,
        max_tokens: int = 900,
    ) -> None:
        if not harness_arn:
            raise KnowledgeConfigurationError("HORIZON_KNOWLEDGE_AGENTCORE_HARNESS_ARN is not configured")
        if not intake_prompt_arn or not synthesis_prompt_arn:
            raise KnowledgeConfigurationError("managed knowledge prompts are not configured")
        if client is None:
            import boto3

            client = boto3.client("bedrock-agentcore")
        self.client = client
        self.harness_arn = harness_arn
        self.intake_prompt_arn = intake_prompt_arn
        self.synthesis_prompt_arn = synthesis_prompt_arn
        self.prompt_renderer = prompt_renderer or BedrockManagedPromptRenderer()
        self.max_tokens = max_tokens

    def _invoke(self, prompt: str, *, runtime_session_id: str, max_tokens: int) -> dict[str, Any]:
        request_prompt = prompt
        for attempt in range(MAX_MODEL_JSON_ATTEMPTS):
            response = self.client.invoke_harness(
                harnessArn=self.harness_arn,
                runtimeSessionId=_runtime_session_id(runtime_session_id),
                runtimeUserId="horizon-knowledge-orchestrator",
                actorId="horizon-knowledge-orchestrator",
                messages=[{"role": "user", "content": [{"text": request_prompt}]}],
                maxIterations=1,
                maxTokens=max_tokens,
                timeoutSeconds=15,
            )
            parsed = _parse_json_object(_stream_text(response))
            if parsed is not None:
                return parsed
            LOGGER.warning(
                "knowledge decision model returned malformed JSON attempt=%s",
                attempt + 1,
            )
            request_prompt = (
                f"{prompt}\n\nReturn only one complete, valid JSON object. "
                "Do not include markdown fences or commentary."
            )
        raise KnowledgeAgentError("knowledge decision model returned malformed JSON")

    def decide_intake(
        self,
        question: str,
        *,
        clarification_count: int,
        runtime_session_id: str = "",
    ) -> KnowledgeIntakeDecision:
        prompt = self.prompt_renderer.render(
            self.intake_prompt_arn,
            {
                "conversation": question[:4000],
                "clarification_count": str(max(0, clarification_count)),
            },
        )
        parsed = self._invoke(
            f"intake|{prompt}",
            runtime_session_id=runtime_session_id or question,
            max_tokens=min(self.max_tokens, 900),
        )
        decision = validate_intake_decision(parsed, clarification_count=clarification_count)
        if decision.route == "CLARIFY" and MAX_INTAKE_RECONSIDERATIONS > 0:
            # Keep semantic ownership with the LLM. Re-read a clarification
            # once with a channel-aware instruction so a valid follow-up topic
            # is not mistaken for another missing detail.
            if clarification_count > 0:
                reconsider_instruction = (
                    "The conversation contains a non-empty follow-up after an earlier clarification. The "
                    "text after `Customer clarification:` is the resident's answer to the previous question. "
                    "If it supplies any topic, category, system, symptom, or service area, return FAQ with "
                    "sufficient=true and create a retrieval query for general guidance when the action is "
                    "unstated. Do not ask the resident to repeat the topic or require a narrower subtype. "
                    "Use CLARIFY only when the follow-up contains no usable topic or action, or is clearly "
                    "unrelated to residential support."
                )
            else:
                reconsider_instruction = (
                    "The customer may ask several complete questions in one message. Do not use CLARIFY "
                    "merely because the message is multipart or contains a symptom. If one clause asks "
                    "for information and another asks for repair, service, inspection, or maintenance help, "
                    "return OVERLAP with sufficient=true and preserve every knowledge need in retrieval_queries. "
                    "Use CLARIFY only when the topic or requested action is genuinely missing. If the topic, "
                    "system, issue, symptom, category, or service area is missing, ask for that topic first. "
                    "A phrase that names only a broad action or domain without a concrete subject is not a "
                    "usable topic; ask what specific subject or issue the resident needs help with. Do not ask "
                    "only whether the resident wants information or repair until a concrete subject is known."
                )
            reconsider_prompt = f"{prompt}\n\nReconsider the classification before returning CLARIFY. {reconsider_instruction} Return only the JSON object."
            reconsidered = self._invoke(
                f"intake-reconsider|{reconsider_prompt}",
                runtime_session_id=runtime_session_id or question,
                max_tokens=min(self.max_tokens, 900),
            )
            decision = validate_intake_decision(reconsidered, clarification_count=clarification_count)
        return decision

    def decide(
        self,
        question: str,
        candidates: list[KnowledgeCandidate],
        *,
        clarification_count: int,
        route: str,
        retrieval_queries: tuple[str, ...],
        runtime_session_id: str = "",
    ) -> KnowledgeDecision:
        return self._decide_from_evidence(
            question,
            candidates,
            clarification_count=clarification_count,
            route=route,
            retrieval_queries=retrieval_queries,
            runtime_session_id=runtime_session_id,
            conversation_stage="initial",
        )

    def decide_from_evidence(
        self,
        question: str,
        candidates: list[KnowledgeCandidate],
        *,
        clarification_count: int,
        route: str,
        retrieval_queries: tuple[str, ...],
        runtime_session_id: str = "",
    ) -> KnowledgeDecision:
        """Synthesize a post-RAG follow-up without performing another retrieval."""

        return self._decide_from_evidence(
            question,
            candidates,
            clarification_count=clarification_count,
            route=route,
            retrieval_queries=retrieval_queries,
            runtime_session_id=runtime_session_id,
            conversation_stage="post_rag_clarification",
        )

    def _decide_from_evidence(
        self,
        question: str,
        candidates: list[KnowledgeCandidate],
        *,
        clarification_count: int,
        route: str,
        retrieval_queries: tuple[str, ...],
        runtime_session_id: str,
        conversation_stage: str,
    ) -> KnowledgeDecision:
        evidence = _format_evidence(candidates)
        retrieval_plan = "\n".join(f"- {item}" for item in retrieval_queries) or "NO_RETRIEVAL_PLAN"
        prompt = self.prompt_renderer.render(
            self.synthesis_prompt_arn,
            {
                "route": route,
                "clarification_count": str(max(0, clarification_count)),
                "conversation_stage": conversation_stage,
                "customer_question": question[:2000],
                "retrieval_plan": retrieval_plan[:1200],
                "retrieved_evidence": evidence,
            },
        )
        parsed = self._invoke(
            f"synthesis|{prompt}",
            runtime_session_id=runtime_session_id or question,
            max_tokens=self.max_tokens,
        )
        decision = validate_decision(parsed, candidates, clarification_count=clarification_count)
        return replace(decision, retrieved_evidence=tuple(candidates))


class AgentCoreKnowledgeAgentDecisionEngine:
    """Invoke the opt-in multi-step, read-only AgentCore knowledge harness."""

    def __init__(
        self,
        harness_arn: str,
        *,
        agent_prompt_arn: str,
        prompt_renderer: PromptRenderer | None = None,
        client: Any = None,
        max_iterations: int = 6,
        max_tokens: int = 4096,
        timeout_seconds: int = 45,
    ) -> None:
        if not harness_arn:
            raise KnowledgeConfigurationError(
                "HORIZON_KNOWLEDGE_AGENTCORE_AGENT_HARNESS_ARN is not configured"
            )
        if not agent_prompt_arn:
            raise KnowledgeConfigurationError("managed knowledge-agent prompt is not configured")
        if client is None:
            import boto3

            client = boto3.client("bedrock-agentcore")
        self.client = client
        self.harness_arn = harness_arn
        self.agent_prompt_arn = agent_prompt_arn
        self.prompt_renderer = prompt_renderer or BedrockManagedPromptRenderer()
        self.max_iterations = max(1, min(12, int(max_iterations)))
        self.max_tokens = max(256, min(8192, int(max_tokens)))
        self.timeout_seconds = max(5, min(180, int(timeout_seconds)))

    def _invoke(
        self,
        prompt: str,
        *,
        runtime_session_id: str,
        max_iterations: int | None = None,
        allow_retrieval: bool = True,
        require_tool_evidence: bool = True,
    ) -> tuple[dict[str, Any], list[KnowledgeCandidate], tuple[str, ...]]:
        request_prompt = prompt
        for attempt in range(MAX_MODEL_JSON_ATTEMPTS):
            response = self.client.invoke_harness(
                harnessArn=self.harness_arn,
                runtimeSessionId=_runtime_session_id(f"true-agent:{runtime_session_id}"),
                runtimeUserId="horizon-knowledge-agent",
                actorId="horizon-knowledge-agent",
                messages=[{"role": "user", "content": [{"text": request_prompt}]}],
                maxIterations=max_iterations or self.max_iterations,
                maxTokens=self.max_tokens,
                timeoutSeconds=self.timeout_seconds,
            )
            output, candidates, queries = _stream_agent_output(response)
            parsed = _parse_json_object(output)
            decision = str(parsed.get("decision") or "").strip().upper() if parsed else ""
            needs_grounding_retry = require_tool_evidence and decision == "ANSWER" and not candidates
            if parsed is not None and not needs_grounding_retry:
                return parsed, candidates, queries
            LOGGER.warning(
                "knowledge true-agent model output needs retry attempt=%s malformed=%s grounding=%s",
                attempt + 1,
                parsed is None,
                needs_grounding_retry,
            )
            retry_instruction = (
                "For factual guidance, call search_knowledge_base before returning and use only its returned "
                "evidence_ids."
                if allow_retrieval
                else "Do not call search_knowledge_base or any other tool; use only the supplied prior evidence."
            )
            request_prompt = (
                f"{prompt}\n\nReturn only one complete, valid JSON object. "
                "Do not include markdown fences, reasoning, or commentary. "
                f"{retry_instruction} "
                "For an explicit repair, service, inspection, fix, dispatch, or maintenance-request action, "
                "return ANSWER_WITH_CASE_OFFER with case_description."
            )
        # A syntactically valid answer without tool evidence is still useful
        # to the orchestrator's explicit-action policy. Let that policy run a
        # bounded recovery instead of turning a direct repair request into a
        # generic escalation after the retry budget is exhausted.
        if parsed is not None:
            return parsed, candidates, queries
        raise KnowledgeAgentError("knowledge true-agent returned malformed JSON")

    def decide(
        self,
        question: str,
        *,
        clarification_count: int,
        runtime_session_id: str = "",
    ) -> KnowledgeDecision:
        prompt = self.prompt_renderer.render(
            self.agent_prompt_arn,
            {
                "customer_message": question[:4000],
                "clarification_count": str(max(0, clarification_count)),
                "conversation_stage": "initial",
                "retrieved_evidence": "NO_PRIOR_RETRIEVED_EVIDENCE",
            },
        )
        parsed, candidates, queries = self._invoke(
            f"knowledge-agent|{prompt}",
            runtime_session_id=runtime_session_id or question,
        )
        decision = validate_decision(parsed, candidates, clarification_count=clarification_count)
        return replace(decision, retrieval_queries=queries, retrieved_evidence=tuple(candidates))

    def decide_from_evidence(
        self,
        question: str,
        candidates: list[KnowledgeCandidate],
        *,
        clarification_count: int,
        route: str,
        retrieval_queries: tuple[str, ...],
        runtime_session_id: str = "",
    ) -> KnowledgeDecision:
        """Synthesize from a prior evidence snapshot without another tool call."""

        prompt = self.prompt_renderer.render(
            self.agent_prompt_arn,
            {
                "customer_message": question[:4000],
                "clarification_count": str(max(0, clarification_count)),
                "conversation_stage": "post_rag_clarification",
                "retrieved_evidence": _format_evidence(candidates),
            },
        )
        parsed, _, queries = self._invoke(
            f"knowledge-agent|{prompt}",
            runtime_session_id=runtime_session_id or question,
            max_iterations=1,
            allow_retrieval=False,
            require_tool_evidence=False,
        )
        if queries:
            raise KnowledgeAgentError("true agent attempted retrieval during post-RAG clarification")
        decision = validate_decision(parsed, candidates, clarification_count=clarification_count)
        return replace(
            decision,
            route=decision.route or route,
            retrieval_queries=retrieval_queries,
            retrieved_evidence=tuple(candidates),
        )


def _runtime_session_id(session_id: str) -> str:
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return f"knowledge-{digest}"


def validate_intake_decision(
    payload: dict[str, Any],
    *,
    clarification_count: int,
) -> KnowledgeIntakeDecision:
    """Validate the model's pre-RAG route and query-decomposition contract."""

    route = str(payload.get("route") or "CLARIFY").strip().upper()
    if route not in INTAKE_ROUTES:
        route = "CLARIFY"
    sufficient = bool(payload.get("sufficient"))
    normalized_request = " ".join(str(payload.get("normalized_request") or "").split())[:240].rstrip()
    missing_information = tuple(
        dict.fromkeys(
            " ".join(str(item).split())[:60].rstrip()
            for item in (payload.get("missing_information") or [])
            if " ".join(str(item).split())
        )
    )[:5]
    clarification_question = " ".join(str(payload.get("clarification_question") or "").split())[:240].rstrip()
    retrieval_queries = tuple(
        dict.fromkeys(
            " ".join(str(item).split())[:300].rstrip()
            for item in (payload.get("retrieval_queries") or [])
            if " ".join(str(item).split())
        )
    )[:DEFAULT_MAX_RETRIEVAL_QUERIES]

    if route == "CLARIFY" or not sufficient:
        route = "CLARIFY"
        retrieval_queries = ()
        clarification_question = clarification_question or DEFAULT_CLARIFICATION_QUESTION
    elif route == "EMERGENCY":
        retrieval_queries = ()
        clarification_question = ""
    elif route in {"FAQ", "OVERLAP"} and not retrieval_queries:
        route = "CLARIFY"
        sufficient = False
        missing_information = missing_information or ("specific topic or question",)
        clarification_question = clarification_question or DEFAULT_CLARIFICATION_QUESTION
    elif route == "CASE" and not normalized_request:
        normalized_request = "maintenance request"

    return KnowledgeIntakeDecision(
        route=route,
        sufficient=sufficient and route != "CLARIFY",
        normalized_request=normalized_request,
        missing_information=missing_information,
        clarification_question=clarification_question,
        retrieval_queries=retrieval_queries,
    )


def validate_decision(
    payload: dict[str, Any],
    candidates: list[KnowledgeCandidate],
    *,
    clarification_count: int,
) -> KnowledgeDecision:
    decision = str(payload.get("decision") or "ESCALATE").strip().upper()
    if decision not in DECISIONS:
        decision = "ESCALATE"
    route = str(payload.get("route") or "").strip().upper()
    if route not in INTAKE_ROUTES:
        route = {
            "ANSWER_WITH_CASE_OFFER": "CASE",
            "CLARIFY": "CLARIFY",
        }.get(decision, "FAQ")
    if route == "EMERGENCY":
        return KnowledgeDecision(
            decision="ESCALATE",
            response=EMERGENCY_ESCALATION_MESSAGE,
            route=route,
        )
    candidate_ids = {candidate.evidence_id for candidate in candidates}
    evidence_ids = tuple(
        dict.fromkeys(
            str(item).strip()
            for item in (payload.get("evidence_ids") or [])
            if str(item).strip() in candidate_ids
        )
    )
    response = compact_spoken_response(str(payload.get("response") or ""))
    clarification_question = compact_spoken_response(str(payload.get("clarification_question") or ""))[:240].rstrip()
    case_description = " ".join(str(payload.get("case_description") or "").split())[:400].rstrip()
    category = str(payload.get("category") or "general").strip().lower()
    severity = str(payload.get("severity") or "normal").strip().lower()
    if category not in ALLOWED_CATEGORIES:
        category = "general"
    if severity not in ALLOWED_SEVERITIES:
        severity = "normal"
    if decision == "CLARIFY" and (clarification_count >= DEFAULT_MAX_CLARIFICATIONS or not clarification_question):
        decision = "ESCALATE"
    if decision == "ANSWER_WITH_CASE_OFFER" and not case_description:
        case_description = response[:400]
    if decision == "ANSWER" and not evidence_ids:
        decision = "ESCALATE"
    if decision == "ANSWER_WITH_CASE_OFFER" and not evidence_ids and not case_description:
        decision = "ESCALATE"
    if decision == "ESCALATE" and not response:
        response = GROUNDING_ESCALATION_MESSAGE
    if decision == "CLARIFY" and not response:
        response = clarification_question
    if decision in {"ANSWER", "ANSWER_WITH_CASE_OFFER"} and not response:
        decision = "ESCALATE"
        response = GROUNDING_ESCALATION_MESSAGE
    return KnowledgeDecision(
        decision=decision,
        response=response,
        clarification_question=clarification_question,
        evidence_ids=evidence_ids,
        case_description=case_description,
        category=category,
        severity=severity,
        route=route,
    )


def parse_case_confirmation(value: str) -> bool | None:
    """Return True/False for an unambiguous yes/no Case offer response."""

    normalized = " ".join(str(value or "").casefold().split()).strip(" .!?\t\n")
    if not normalized:
        return None
    if normalized in {"yes", "y", "yeah", "yep", "sure", "please", "do it", "open it", "create it"}:
        return True
    if normalized in {"no", "n", "no thanks", "not now", "do not", "don't", "leave it"}:
        return False
    return None


def _confirmation_hash(value: str) -> str:
    normalized = " ".join(str(value or "").casefold().split()).strip(" .!?\t\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _remove_case_offer_prompt(response: str) -> str:
    """Remove model-supplied Case offers before the adapter appends one."""

    cleaned = " ".join(str(response or "").split())
    offer = CASE_OFFER_PROMPT.casefold()
    while offer in cleaned.casefold():
        start = cleaned.casefold().index(offer)
        end = start + len(CASE_OFFER_PROMPT)
        cleaned = f"{cleaned[:start].rstrip()} {cleaned[end:].lstrip()}".strip()
    return cleaned


class KnowledgeOrchestrator:
    """Coordinate pre-RAG intake, decomposed retrieval, and an explicit Case offer."""

    def __init__(
        self,
        retriever: KnowledgeRetriever,
        decision_engine: KnowledgeDecisionEngine,
        store: KnowledgeSessionStore,
        *,
        max_clarifications: int = DEFAULT_MAX_CLARIFICATIONS,
        agent_engine: KnowledgeAgentDecisionEngine | None = None,
        mode_resolver: Callable[[], str] = resolve_knowledge_agent_mode,
    ) -> None:
        self.retriever = retriever
        self.decision_engine = decision_engine
        self.store = store
        self.max_clarifications = max(0, max_clarifications)
        self.agent_engine = agent_engine
        self.mode_resolver = mode_resolver

    @staticmethod
    def _merge_candidates(groups: list[list[KnowledgeCandidate]]) -> list[KnowledgeCandidate]:
        """Deduplicate evidence returned by multiple focused retrieval queries."""

        merged: dict[str, KnowledgeCandidate] = {}
        order: list[str] = []
        for candidates in groups:
            for candidate in candidates:
                previous = merged.get(candidate.evidence_id)
                if previous is None:
                    order.append(candidate.evidence_id)
                    merged[candidate.evidence_id] = candidate
                elif candidate.score > previous.score:
                    merged[candidate.evidence_id] = candidate
        return [merged[evidence_id] for evidence_id in order]

    def _case_offer_response(
        self,
        session_id: str,
        *,
        original_question: str,
        case_description: str,
        category: str = "general",
        severity: str = "normal",
        message_prefix: str = "",
        clarification_count: int = 0,
        evidence_ids: tuple[str, ...] = (),
        retrieval_queries: tuple[str, ...] = (),
        route: str = "CASE",
    ) -> KnowledgeResponse:
        """Persist and return the single explicit confirmation boundary."""

        safe_category = category if category in ALLOWED_CATEGORIES else "general"
        safe_severity = severity if severity in ALLOWED_SEVERITIES else "normal"
        normalized_description = " ".join(str(case_description or "").split())[:400].rstrip()
        normalized_description = normalized_description or "maintenance request"
        state = KnowledgeSessionState(
            session_id=session_id,
            original_question=" ".join(str(original_question or "").split())[:2000],
            pending_case_offer=True,
            pending_case_description=normalized_description,
            pending_category=safe_category,
            pending_severity=safe_severity,
            evidence_ids=list(evidence_ids),
        )
        self.store.put(state)
        offer_message = (
            f"{message_prefix} {CASE_OFFER_PROMPT}".strip()
            if message_prefix
            else f"I can help with that maintenance request. {CASE_OFFER_PROMPT}"
        )
        return KnowledgeResponse(
            decision="ANSWER_WITH_CASE_OFFER",
            message=offer_message,
            evidence_ids=tuple(evidence_ids),
            case_confirmation_required=True,
            case_description=state.pending_case_description,
            category=state.pending_category,
            severity=state.pending_severity,
            clarification_count=clarification_count,
            retrieval_queries=tuple(retrieval_queries),
            route=route,
        )

    def _save_post_rag_clarification(
        self,
        session_id: str,
        *,
        original_question: str,
        clarification_count: int,
        route: str,
        retrieval_queries: tuple[str, ...],
        candidates: list[KnowledgeCandidate] | tuple[KnowledgeCandidate, ...],
        evidence_ids: tuple[str, ...],
        message: str,
    ) -> KnowledgeResponse:
        """Persist prior evidence so a clarification never triggers new RAG."""

        if clarification_count >= self.max_clarifications or not candidates:
            self.store.delete(session_id)
            return KnowledgeResponse(
                decision="ESCALATE",
                message=DETAIL_ESCALATION_MESSAGE if candidates else GROUNDING_ESCALATION_MESSAGE,
                evidence_ids=evidence_ids,
                clarification_count=clarification_count,
                retrieval_queries=retrieval_queries,
                route=route,
            )
        evidence = tuple(candidates[:MAX_STORED_EVIDENCE_ITEMS])
        state = KnowledgeSessionState(
            session_id=session_id,
            original_question=original_question,
            clarification_count=clarification_count + 1,
            awaiting_clarification=True,
            post_rag_clarification_pending=True,
            evidence_ids=list(evidence_ids),
            retrieved_evidence=_serialize_evidence(evidence),
            retrieval_queries=list(retrieval_queries),
            route=route,
        )
        self.store.put(state)
        return KnowledgeResponse(
            decision="CLARIFY",
            message=message,
            evidence_ids=evidence_ids,
            clarification_count=state.clarification_count,
            retrieval_queries=retrieval_queries,
            route=route,
        )

    def _synthesize_from_previous_evidence(
        self,
        question: str,
        candidates: list[KnowledgeCandidate],
        *,
        clarification_count: int,
        route: str,
        retrieval_queries: tuple[str, ...],
        runtime_session_id: str,
    ) -> KnowledgeDecision:
        """Use synthesis only; the caller intentionally does not have a retriever path."""

        if self.agent_engine is not None and self._agent_mode_enabled():
            decide_from_evidence = getattr(self.agent_engine, "decide_from_evidence", None)
            if callable(decide_from_evidence):
                return decide_from_evidence(
                    question,
                    candidates,
                    clarification_count=clarification_count,
                    route=route,
                    retrieval_queries=retrieval_queries,
                    runtime_session_id=runtime_session_id,
                )
        decide_from_evidence = getattr(self.decision_engine, "decide_from_evidence", None)
        if callable(decide_from_evidence):
            return decide_from_evidence(
                question,
                candidates,
                clarification_count=clarification_count,
                route=route,
                retrieval_queries=retrieval_queries,
                runtime_session_id=runtime_session_id,
            )
        # Test doubles and older local adapters may only implement the original
        # synthesis method. They still receive the stored evidence and cannot
        # reach the retriever from this branch.
        return self.decision_engine.decide(
            question,
            candidates,
            clarification_count=clarification_count,
            route=route,
            retrieval_queries=retrieval_queries,
            runtime_session_id=runtime_session_id,
        )

    def _handle_post_rag_clarification(
        self,
        session_id: str,
        user_text: str,
        state: KnowledgeSessionState,
    ) -> KnowledgeResponse:
        """Answer a post-RAG narrowing turn from the stored evidence only."""

        candidates = _deserialize_evidence(state.retrieved_evidence)
        if not candidates:
            self.store.delete(session_id)
            return KnowledgeResponse(
                decision="ESCALATE",
                message=GROUNDING_ESCALATION_MESSAGE,
                evidence_ids=tuple(state.evidence_ids),
                clarification_count=state.clarification_count,
                route=state.route or "FAQ",
            )
        question = f"{state.original_question}\nCustomer clarification: {user_text}"
        route = state.route or "FAQ"
        retrieval_queries = tuple(state.retrieval_queries)
        try:
            decision = self._synthesize_from_previous_evidence(
                question,
                candidates,
                clarification_count=state.clarification_count,
                route=route,
                retrieval_queries=retrieval_queries,
                runtime_session_id=session_id,
            )
        except KnowledgeAgentError:
            LOGGER.warning("post-RAG clarification synthesis failed", exc_info=True)
            self.store.delete(session_id)
            return KnowledgeResponse(
                decision="ESCALATE",
                message=GROUNDING_ESCALATION_MESSAGE,
                evidence_ids=tuple(state.evidence_ids),
                clarification_count=state.clarification_count,
                retrieval_queries=retrieval_queries,
                route=route,
            )
        evidence_ids = tuple(dict.fromkeys(decision.evidence_ids))
        if decision.decision == "CLARIFY":
            return self._save_post_rag_clarification(
                session_id,
                original_question=state.original_question,
                clarification_count=state.clarification_count,
                route=route,
                retrieval_queries=retrieval_queries,
                candidates=candidates,
                evidence_ids=evidence_ids,
                message=decision.clarification_question or decision.response,
            )
        self.store.delete(session_id)
        if decision.decision == "ANSWER_WITH_CASE_OFFER":
            return self._case_offer_response(
                session_id,
                original_question=state.original_question,
                case_description=decision.case_description or state.original_question,
                category=decision.category,
                severity=decision.severity,
                message_prefix=_remove_case_offer_prompt(decision.response),
                clarification_count=state.clarification_count,
                evidence_ids=evidence_ids,
                retrieval_queries=retrieval_queries,
                route=decision.route if decision.route in {"CASE", "OVERLAP"} else route,
            )
        return KnowledgeResponse(
            decision=decision.decision,
            message=decision.response,
            evidence_ids=evidence_ids,
            clarification_count=state.clarification_count,
            retrieval_queries=retrieval_queries,
            route=decision.route or route,
        )

    def offer_case(
        self,
        session_id: str,
        *,
        original_question: str,
        case_description: str,
        category: str = "general",
        severity: str = "normal",
    ) -> KnowledgeResponse:
        """Create pending confirmation state for an LLM-confirmed repair."""

        return self._case_offer_response(
            str(session_id or "").strip(),
            original_question=original_question,
            case_description=case_description,
            category=category,
            severity=severity,
        )

    def handle(self, session_id: str, user_text: str) -> KnowledgeResponse:
        session_id = str(session_id or "").strip()
        user_text = " ".join(str(user_text or "").split()).strip()
        if not session_id or not user_text:
            raise KnowledgeAgentError("knowledge session and user text are required")
        state = self.store.get(session_id)
        if state and state.resolved_action:
            if state.resolved_input_hash == _confirmation_hash(user_text):
                return self._resolved_case_offer(state)
            self.store.delete(session_id)
            state = None
        if state and state.pending_case_offer:
            return self._handle_case_offer(state, user_text)

        if state and state.post_rag_clarification_pending:
            return self._handle_post_rag_clarification(session_id, user_text, state)

        if self.agent_engine is not None and self._agent_mode_enabled():
            return self._handle_agent(session_id, user_text, state)

        if state and state.awaiting_clarification:
            if state.clarification_count > self.max_clarifications:
                self.store.delete(session_id)
                return KnowledgeResponse(
                    decision="ESCALATE",
                    message=DETAIL_ESCALATION_MESSAGE,
                    evidence_ids=tuple(state.evidence_ids),
                    clarification_count=state.clarification_count,
                    route="CLARIFY",
                )
            question = f"{state.original_question}\nCustomer clarification: {user_text}"
            original_question = state.original_question
            clarification_count = state.clarification_count
        else:
            question = user_text
            original_question = user_text
            clarification_count = 0

        intake = self.decision_engine.decide_intake(
            question,
            clarification_count=clarification_count,
            runtime_session_id=session_id,
        )
        if intake.route == "CLARIFY":
            if clarification_count >= self.max_clarifications:
                self.store.delete(session_id)
                return KnowledgeResponse(
                    decision="ESCALATE",
                    message=DETAIL_ESCALATION_MESSAGE,
                    clarification_count=clarification_count,
                    route=intake.route,
                )
            state = KnowledgeSessionState(
                session_id=session_id,
                original_question=original_question,
                clarification_count=clarification_count + 1,
                awaiting_clarification=True,
            )
            self.store.put(state)
            return KnowledgeResponse(
                decision="CLARIFY",
                message=intake.clarification_question or DEFAULT_CLARIFICATION_QUESTION,
                clarification_count=state.clarification_count,
                route=intake.route,
            )

        if intake.route == "EMERGENCY":
            self.store.delete(session_id)
            return KnowledgeResponse(
                decision="ESCALATE",
                message=EMERGENCY_ESCALATION_MESSAGE,
                clarification_count=clarification_count,
                route=intake.route,
            )

        if intake.route == "CASE":
            return self._case_offer_response(
                session_id,
                original_question=original_question,
                case_description=intake.normalized_request or question[:400],
                clarification_count=clarification_count,
                route=intake.route,
            )

        retrieval_queries = intake.retrieval_queries
        candidate_groups = [self.retriever.retrieve(query) for query in retrieval_queries]
        candidates = self._merge_candidates(candidate_groups)
        try:
            decision = self.decision_engine.decide(
                question,
                candidates,
                clarification_count=clarification_count,
                route=intake.route,
                retrieval_queries=retrieval_queries,
                runtime_session_id=session_id,
            )
        except KnowledgeAgentError:
            self.store.delete(session_id)
            return KnowledgeResponse(
                decision="ESCALATE",
                message=GROUNDING_ESCALATION_MESSAGE,
                route=intake.route,
                retrieval_queries=retrieval_queries,
            )
        evidence_ids = tuple(dict.fromkeys(decision.evidence_ids))
        if decision.decision == "CLARIFY":
            return self._save_post_rag_clarification(
                session_id,
                original_question=original_question,
                clarification_count=clarification_count,
                route=intake.route,
                retrieval_queries=retrieval_queries,
                candidates=list(decision.retrieved_evidence or tuple(candidates)),
                evidence_ids=evidence_ids,
                message=decision.clarification_question or decision.response,
            )

        if decision.decision == "ANSWER_WITH_CASE_OFFER":
            response = _remove_case_offer_prompt(decision.response)
            offer = self._case_offer_response(
                session_id,
                original_question=original_question,
                case_description=decision.case_description or original_question,
                category=decision.category,
                severity=decision.severity,
                message_prefix=response,
                clarification_count=clarification_count,
                evidence_ids=evidence_ids,
                retrieval_queries=retrieval_queries,
                route=intake.route,
            )
            return offer
        self.store.delete(session_id)
        return KnowledgeResponse(
            decision=decision.decision,
            message=decision.response,
            evidence_ids=evidence_ids,
            clarification_count=clarification_count,
            retrieval_queries=retrieval_queries,
            route=intake.route,
        )

    def _agent_mode_enabled(self) -> bool:
        try:
            return str(self.mode_resolver() or "").strip().casefold() == "agent"
        except Exception:  # pragma: no cover - configuration boundary.
            LOGGER.warning("knowledge agent mode could not be resolved; using bounded mode", exc_info=True)
            return False

    def _bounded_recovery(
        self,
        session_id: str,
        question: str,
        *,
        original_question: str,
        clarification_count: int,
    ) -> KnowledgeResponse:
        """Recover a grounded response when the active harness cannot finish.

        The AgentCore harness remains the primary path. This bounded recovery
        is only used after an active invocation has exhausted its JSON/tool
        retry budget, and it preserves the same read-only retrieval and Case
        confirmation boundary.
        """

        intake = self.decision_engine.decide_intake(
            question,
            clarification_count=clarification_count,
            runtime_session_id=session_id,
        )
        if intake.route == "CLARIFY":
            if clarification_count >= self.max_clarifications:
                self.store.delete(session_id)
                return KnowledgeResponse(
                    decision="ESCALATE",
                    message=DETAIL_ESCALATION_MESSAGE,
                    clarification_count=clarification_count,
                    route=intake.route,
                )
            state = KnowledgeSessionState(
                session_id=session_id,
                original_question=original_question,
                clarification_count=clarification_count + 1,
                awaiting_clarification=True,
            )
            self.store.put(state)
            return KnowledgeResponse(
                decision="CLARIFY",
                message=intake.clarification_question or DEFAULT_CLARIFICATION_QUESTION,
                clarification_count=state.clarification_count,
                route=intake.route,
            )
        if intake.route == "EMERGENCY":
            self.store.delete(session_id)
            return KnowledgeResponse(
                decision="ESCALATE",
                message=EMERGENCY_ESCALATION_MESSAGE,
                clarification_count=clarification_count,
                route=intake.route,
            )
        if intake.route == "CASE":
            return self._case_offer_response(
                session_id,
                original_question=original_question,
                case_description=intake.normalized_request or question[:400],
                clarification_count=clarification_count,
                route=intake.route,
            )

        retrieval_queries = intake.retrieval_queries
        candidate_groups = [self.retriever.retrieve(query) for query in retrieval_queries]
        candidates = self._merge_candidates(candidate_groups)
        decision = self.decision_engine.decide(
            question,
            candidates,
            clarification_count=clarification_count,
            route=intake.route,
            retrieval_queries=retrieval_queries,
            runtime_session_id=session_id,
        )
        evidence_ids = tuple(dict.fromkeys(decision.evidence_ids))
        if decision.decision == "ANSWER_WITH_CASE_OFFER":
            return self._case_offer_response(
                session_id,
                original_question=original_question,
                case_description=decision.case_description or original_question,
                category=decision.category,
                severity=decision.severity,
                message_prefix=_remove_case_offer_prompt(decision.response),
                clarification_count=clarification_count,
                evidence_ids=evidence_ids,
                retrieval_queries=retrieval_queries,
                route=intake.route,
            )
        if decision.decision == "CLARIFY":
            return self._save_post_rag_clarification(
                session_id,
                original_question=original_question,
                clarification_count=clarification_count,
                route=intake.route,
                retrieval_queries=retrieval_queries,
                candidates=list(decision.retrieved_evidence or tuple(candidates)),
                evidence_ids=evidence_ids,
                message=decision.clarification_question or decision.response,
            )
        self.store.delete(session_id)
        return KnowledgeResponse(
            decision=decision.decision,
            message=decision.response,
            evidence_ids=evidence_ids,
            clarification_count=clarification_count,
            retrieval_queries=retrieval_queries,
            route=intake.route,
        )

    def _explicit_case_fallback(
        self,
        session_id: str,
        question: str,
        *,
        original_question: str,
        clarification_count: int,
        response: KnowledgeResponse | None = None,
    ) -> KnowledgeResponse:
        """Keep an explicit repair request at the confirmation boundary."""

        if response is not None and response.route == "EMERGENCY":
            return response
        if response is not None and response.case_confirmation_required:
            return response
        prefix = ""
        if response is not None and response.decision == "ANSWER" and response.evidence_ids:
            prefix = response.message
        return self._case_offer_response(
            session_id,
            original_question=original_question,
            case_description=(response.case_description if response else "") or original_question or question,
            category=response.category if response else "general",
            severity=response.severity if response else "normal",
            message_prefix=prefix,
            clarification_count=clarification_count,
            evidence_ids=response.evidence_ids if response else (),
            retrieval_queries=response.retrieval_queries if response else (),
            route=(response.route if response and response.route in {"CASE", "OVERLAP"} else "CASE"),
        )

    def _handle_agent(
        self,
        session_id: str,
        user_text: str,
        state: KnowledgeSessionState | None,
    ) -> KnowledgeResponse:
        if state and state.awaiting_clarification:
            if state.clarification_count > self.max_clarifications:
                self.store.delete(session_id)
                return KnowledgeResponse(
                    decision="ESCALATE",
                    message=DETAIL_ESCALATION_MESSAGE,
                    evidence_ids=tuple(state.evidence_ids),
                    clarification_count=state.clarification_count,
                    route="CLARIFY",
                )
            question = f"{state.original_question}\nCustomer clarification: {user_text}"
            original_question = state.original_question
            clarification_count = state.clarification_count
        else:
            question = user_text
            original_question = user_text
            clarification_count = 0

        try:
            decision = self.agent_engine.decide(  # type: ignore[union-attr]
                question,
                clarification_count=clarification_count,
                runtime_session_id=session_id,
            )
        except KnowledgeAgentError:
            if _is_explicit_maintenance_request(question):
                try:
                    return self._explicit_case_fallback(
                        session_id,
                        question,
                        original_question=original_question,
                        clarification_count=clarification_count,
                        response=self._bounded_recovery(
                            session_id,
                            question,
                            original_question=original_question,
                            clarification_count=clarification_count,
                        ),
                    )
                except Exception:  # pragma: no cover - cloud service boundary.
                    LOGGER.warning("bounded recovery after true-agent failure failed", exc_info=True)
                    return self._explicit_case_fallback(
                        session_id,
                        question,
                        original_question=original_question,
                        clarification_count=clarification_count,
                    )
            self.store.delete(session_id)
            return KnowledgeResponse(
                decision="ESCALATE",
                message=GROUNDING_ESCALATION_MESSAGE,
                clarification_count=clarification_count,
                route="AGENT",
            )
        except Exception:  # pragma: no cover - cloud client boundary.
            LOGGER.warning("knowledge true-agent invocation failed; escalating", exc_info=True)
            self.store.delete(session_id)
            return KnowledgeResponse(
                decision="ESCALATE",
                message=GROUNDING_ESCALATION_MESSAGE,
                clarification_count=clarification_count,
                route="AGENT",
            )

        route = decision.route if decision.route in INTAKE_ROUTES else "FAQ"
        evidence_ids = tuple(dict.fromkeys(decision.evidence_ids))
        retrieval_queries = tuple(dict.fromkeys(decision.retrieval_queries))
        if route == "EMERGENCY":
            self.store.delete(session_id)
            return KnowledgeResponse(
                decision="ESCALATE",
                message=EMERGENCY_ESCALATION_MESSAGE,
                evidence_ids=evidence_ids,
                clarification_count=clarification_count,
                retrieval_queries=retrieval_queries,
                route=route,
            )

        # The model may classify a direct repair request as a plain FAQ or ask
        # for unnecessary detail. Keep the action boundary deterministic: an
        # explicit service request always requires resident confirmation before
        # the channel can create a Case. This does not turn symptom-only or
        # pure coverage questions into Cases.
        if _is_explicit_maintenance_request(question) and not evidence_ids:
            try:
                return self._explicit_case_fallback(
                    session_id,
                    question,
                    original_question=original_question,
                    clarification_count=clarification_count,
                    response=self._bounded_recovery(
                        session_id,
                        question,
                        original_question=original_question,
                        clarification_count=clarification_count,
                    ),
                )
            except Exception:  # pragma: no cover - cloud service boundary.
                LOGGER.warning("bounded recovery for explicit true-agent request failed", exc_info=True)
                return self._explicit_case_fallback(
                    session_id,
                    question,
                    original_question=original_question,
                    clarification_count=clarification_count,
                )

        if _is_explicit_maintenance_request(question) and decision.decision != "ANSWER_WITH_CASE_OFFER":
            return self._explicit_case_fallback(
                session_id,
                question,
                original_question=original_question,
                clarification_count=clarification_count,
                response=KnowledgeResponse(
                    decision=decision.decision,
                    message=decision.response,
                    evidence_ids=evidence_ids,
                    case_description=decision.case_description,
                    category=decision.category,
                    severity=decision.severity,
                    clarification_count=clarification_count,
                    retrieval_queries=retrieval_queries,
                    route=route,
                ),
            )

        if decision.decision == "CLARIFY":
            if not decision.retrieved_evidence and not retrieval_queries:
                if clarification_count >= self.max_clarifications:
                    self.store.delete(session_id)
                    return KnowledgeResponse(
                        decision="ESCALATE",
                        message=DETAIL_ESCALATION_MESSAGE,
                        clarification_count=clarification_count,
                        route="CLARIFY",
                    )
                state = KnowledgeSessionState(
                    session_id=session_id,
                    original_question=original_question,
                    clarification_count=clarification_count + 1,
                    awaiting_clarification=True,
                )
                self.store.put(state)
                return KnowledgeResponse(
                    decision="CLARIFY",
                    message=decision.clarification_question or decision.response,
                    clarification_count=state.clarification_count,
                    route="CLARIFY",
                )
            return self._save_post_rag_clarification(
                session_id,
                original_question=original_question,
                clarification_count=clarification_count,
                route=route,
                retrieval_queries=retrieval_queries,
                candidates=list(decision.retrieved_evidence),
                evidence_ids=evidence_ids,
                message=decision.clarification_question or decision.response,
            )

        if decision.decision == "ANSWER_WITH_CASE_OFFER":
            response = _remove_case_offer_prompt(decision.response)
            return self._case_offer_response(
                session_id,
                original_question=original_question,
                case_description=decision.case_description or original_question,
                category=decision.category,
                severity=decision.severity,
                message_prefix=response,
                clarification_count=clarification_count,
                evidence_ids=evidence_ids,
                retrieval_queries=retrieval_queries,
                route=route if route in {"CASE", "OVERLAP"} else "CASE",
            )

        self.store.delete(session_id)
        return KnowledgeResponse(
            decision=decision.decision,
            message=decision.response,
            evidence_ids=evidence_ids,
            clarification_count=clarification_count,
            retrieval_queries=retrieval_queries,
            route=route,
        )

    def _handle_case_offer(self, state: KnowledgeSessionState, user_text: str) -> KnowledgeResponse:
        confirmation = parse_case_confirmation(user_text)
        if confirmation is None:
            self.store.put(state)
            return KnowledgeResponse(
                decision="CLARIFY",
                message="Please say yes or no.",
                evidence_ids=tuple(state.evidence_ids),
                case_confirmation_required=True,
                case_description=state.pending_case_description,
                category=state.pending_category,
                severity=state.pending_severity,
                route="CASE",
            )
        if confirmation:
            state.pending_case_offer = False
            state.resolved_action = "CREATE_CASE"
            state.resolved_input_hash = _confirmation_hash(user_text)
            self.store.put(state)
            return KnowledgeResponse(
                decision="ANSWER",
                message="Okay. I’ll start the maintenance request now.",
                evidence_ids=tuple(state.evidence_ids),
                action="CREATE_CASE",
                case_description=state.pending_case_description,
                category=state.pending_category,
                severity=state.pending_severity,
                route="CASE",
            )
        state.pending_case_offer = False
        state.resolved_action = "CLOSE"
        state.resolved_input_hash = _confirmation_hash(user_text)
        self.store.put(state)
        return KnowledgeResponse(
            decision="ANSWER",
            message="Okay. I won’t create a maintenance request.",
            evidence_ids=tuple(state.evidence_ids),
            action="CLOSE",
            route="CASE",
        )

    @staticmethod
    def _resolved_case_offer(state: KnowledgeSessionState) -> KnowledgeResponse:
        if state.resolved_action == "CREATE_CASE":
            return KnowledgeResponse(
                decision="ANSWER",
                message="Okay. I’ll start the maintenance request now.",
                evidence_ids=tuple(state.evidence_ids),
                action="CREATE_CASE",
                case_description=state.pending_case_description,
                category=state.pending_category,
                severity=state.pending_severity,
                route="CASE",
            )
        return KnowledgeResponse(
            decision="ANSWER",
            message="Okay. I won’t create a maintenance request.",
            evidence_ids=tuple(state.evidence_ids),
            action="CLOSE",
            route="CASE",
        )


def build_default_orchestrator(
    prompt_arns: Mapping[str, str] | None = None,
) -> KnowledgeOrchestrator:
    """Build the configured production boundary for a Lambda invocation."""

    number_of_results = int(_env("HORIZON_KNOWLEDGE_NUMBER_OF_RESULTS", str(DEFAULT_NUMBER_OF_RESULTS)))
    retriever = BedrockKnowledgeRetriever(_env("HORIZON_KNOWLEDGE_BASE_ID"), number_of_results=number_of_results)
    table_name = _env("HORIZON_KNOWLEDGE_SESSION_TABLE_NAME")
    store: KnowledgeSessionStore
    if table_name:
        store = DynamoKnowledgeSessionStore(table_name)
    else:
        # Local tests and the existing local harness can run without a table;
        # deployed Lambda receives the table name from CloudFormation.
        global _LOCAL_STORE
        try:
            _LOCAL_STORE
        except NameError:
            _LOCAL_STORE = InMemoryKnowledgeSessionStore()
        store = _LOCAL_STORE
    bounded_harness_arn = _env("HORIZON_KNOWLEDGE_AGENTCORE_HARNESS_ARN") or _env(
        "HORIZON_AGENTCORE_HARNESS_ARN"
    )
    managed_prompt_arns = dict(prompt_arns or resolve_prompt_arns())
    intake_prompt_arn = managed_prompt_arns.get("knowledge_intake", "") or _env(
        "HORIZON_KNOWLEDGE_INTAKE_PROMPT_ARN"
    )
    synthesis_prompt_arn = managed_prompt_arns.get("knowledge_synthesis", "") or _env(
        "HORIZON_KNOWLEDGE_SYNTHESIS_PROMPT_ARN"
    )
    from_agentcore: KnowledgeDecisionEngine
    if bounded_harness_arn and intake_prompt_arn and synthesis_prompt_arn:
        from_agentcore = AgentCoreKnowledgeDecisionEngine(
            bounded_harness_arn,
            intake_prompt_arn=intake_prompt_arn,
            synthesis_prompt_arn=synthesis_prompt_arn,
        )
    else:
        from_agentcore = _UnavailableKnowledgeDecisionEngine()
    agent_harness_arn = _env("HORIZON_KNOWLEDGE_AGENTCORE_AGENT_HARNESS_ARN")
    agent_prompt_arn = managed_prompt_arns.get("knowledge_agent", "") or _env(
        "HORIZON_KNOWLEDGE_AGENT_PROMPT_ARN"
    )
    agent_engine = (
        AgentCoreKnowledgeAgentDecisionEngine(
            agent_harness_arn,
            agent_prompt_arn=agent_prompt_arn,
        )
        if agent_harness_arn and agent_prompt_arn
        else None
    )
    return KnowledgeOrchestrator(
        retriever,
        from_agentcore,
        store,
        agent_engine=agent_engine,
    )

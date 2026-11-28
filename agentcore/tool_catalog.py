"""Typed, authorization-aware property tools exposed through AgentCore.

The model is never trusted with authorization.  Every tool receives an
explicit actor context and enforces resident scope before it reads or writes
property-system data.  The in-memory store keeps the Lambda target useful in
the reference deployment without requiring a second persistence service.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable

from contracts.models import AuthorizationTier
from integrations.knowledge_agent import BedrockKnowledgeRetriever
from property_system.fixtures import build_seed_store
from property_system.models import MaintenanceRequest
from property_system.store import AuthorizationError, IdempotencyConflict, PropertyStore, StoreNotFound


@dataclass(frozen=True, slots=True)
class ToolContext:
    """Verified invocation context supplied by the application boundary."""

    actor_id: str
    authorization_tier: AuthorizationTier
    resident_id: str | None = None
    verification_id: str | None = None
    case_id: str | None = None
    correlation_id: str = ""
    request_id: str = ""


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    read_only: bool
    authorization_tiers: frozenset[AuthorizationTier]


@dataclass(frozen=True, slots=True)
class ToolResponse:
    request_id: str
    tool_name: str
    status: str
    data: dict[str, Any]
    errors: tuple[dict[str, str], ...] = ()
    audit: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "tool_name": self.tool_name,
            "status": self.status,
            "data": self.data,
            "errors": list(self.errors),
            "audit": self.audit or {},
        }


class PropertyToolCatalog:
    """Least-privilege tool catalog for the Horizon maintenance workflow."""

    _ELEVATED = frozenset(
        {
            AuthorizationTier.CSR_ASSISTED,
            AuthorizationTier.SUPERVISOR,
            AuthorizationTier.ADMINISTRATOR,
        }
    )
    _RESIDENT_READ = _ELEVATED | frozenset({AuthorizationTier.VERIFIED_RESIDENT})

    def __init__(self, store: PropertyStore | None = None, *, knowledge_retriever: Any | None = None) -> None:
        self.store = store or build_seed_store()
        self.knowledge_retriever = knowledge_retriever
        self._handlers: dict[str, tuple[ToolSpec, Callable[[ToolContext, dict[str, Any]], dict[str, Any]]]] = {}
        self._register_tools()

    def specs(self) -> tuple[ToolSpec, ...]:
        return tuple(spec for spec, _ in self._handlers.values())

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._handlers))

    def spec(self, name: str) -> ToolSpec:
        try:
            return self._handlers[name][0]
        except KeyError as exc:
            raise KeyError(f"unknown tool: {name}") from exc

    def invoke(self, name: str, context: ToolContext, parameters: dict[str, Any] | None = None) -> ToolResponse:
        request_id = context.request_id or "local-request"
        parameters = dict(parameters or {})
        entry = self._handlers.get(name)
        if entry is None:
            return self._error(request_id, name, "TOOL_NOT_FOUND", "tool is not registered")
        spec, handler = entry
        if context.authorization_tier not in spec.authorization_tiers:
            return self._error(request_id, name, "AUTHORIZATION_DENIED", "actor tier is not authorized for this tool")
        try:
            data = handler(context, parameters)
        except (AuthorizationError, StoreNotFound) as exc:
            return self._error(request_id, name, "PROPERTY_ACCESS_DENIED", str(exc))
        except IdempotencyConflict as exc:
            return self._error(request_id, name, "IDEMPOTENCY_CONFLICT", str(exc))
        except (KeyError, TypeError, ValueError) as exc:
            return self._error(request_id, name, "INVALID_TOOL_INPUT", str(exc))
        return ToolResponse(
            request_id=request_id,
            tool_name=name,
            status="ok",
            data=data,
            audit={"actor_id": context.actor_id, "authorization_tier": context.authorization_tier.value},
        )

    def _register_tools(self) -> None:
        self._register(
            ToolSpec(
                "identify_resident_by_phone",
                "Find synthetic residents by phone without exposing resident-only fields.",
                True,
                frozenset({AuthorizationTier.PUBLIC}) | self._RESIDENT_READ,
            ),
            self._identify_resident,
        )
        self._register(
            ToolSpec(
                "search_knowledge_base",
                "Retrieve synthetic resident guidance for an evidence-grounded answer.",
                True,
                frozenset({AuthorizationTier.PUBLIC}),
            ),
            self._search_knowledge_base,
        )
        self._register(
            ToolSpec(
                "get_resident_context",
                "Return the resident, property, unit, and lease context allowed to this actor.",
                True,
                self._RESIDENT_READ,
            ),
            self._get_resident_context,
        )
        self._register(
            ToolSpec(
                "get_maintenance_work_orders",
                "List the resident's synthetic maintenance work orders.",
                True,
                self._RESIDENT_READ,
            ),
            self._get_maintenance_work_orders,
        )
        self._register(
            ToolSpec(
                "get_account_context",
                "Return billing context for an authorized CSR or supervisor.",
                True,
                self._ELEVATED,
            ),
            self._get_account_context,
        )
        self._register(
            ToolSpec(
                "create_maintenance_work_order",
                "Create an idempotent synthetic maintenance work order after authorization.",
                False,
                self._RESIDENT_READ,
            ),
            self._create_maintenance_work_order,
        )

    def _register(self, spec: ToolSpec, handler: Callable[[ToolContext, dict[str, Any]], dict[str, Any]]) -> None:
        self._handlers[spec.name] = (spec, handler)

    def _error(self, request_id: str, tool_name: str, code: str, message: str) -> ToolResponse:
        return ToolResponse(
            request_id=request_id,
            tool_name=tool_name,
            status="error",
            data={},
            errors=(({"code": code, "message": message}),),
        )

    def _require_resident(self, context: ToolContext, resident_id: str, scope: str = "resident.read") -> None:
        if context.authorization_tier == AuthorizationTier.VERIFIED_RESIDENT:
            if context.resident_id != resident_id or not context.verification_id:
                raise AuthorizationError("verified resident context is required for this resident")
            self.store.require_verification(context.verification_id, resident_id, scope)
            return
        if context.authorization_tier not in self._ELEVATED:
            raise AuthorizationError("an authorized resident or staff context is required")

    def _identify_resident(self, context: ToolContext, parameters: dict[str, Any]) -> dict[str, Any]:
        phone = str(parameters.get("phone") or "").strip()
        if not phone:
            raise ValueError("phone is required")
        return {"residents": [item.model_dump(mode="json") for item in self.store.find_by_phone(phone)]}

    def _search_knowledge_base(self, context: ToolContext, parameters: dict[str, Any]) -> dict[str, Any]:
        del context
        question = " ".join(str(parameters.get("query") or "").split()).strip()
        if not question:
            raise ValueError("query is required")
        if len(question) > 300:
            raise ValueError("query must be 300 characters or fewer")
        retriever = self.knowledge_retriever
        if retriever is None:
            knowledge_base_id = os.environ.get("HORIZON_KNOWLEDGE_BASE_ID", "").strip()
            if not knowledge_base_id:
                raise ValueError("knowledge base is not configured")
            try:
                number_of_results = int(os.environ.get("HORIZON_KNOWLEDGE_NUMBER_OF_RESULTS", "5"))
            except ValueError:
                number_of_results = 5
            retriever = BedrockKnowledgeRetriever(
                knowledge_base_id,
                number_of_results=number_of_results,
            )
        candidates = retriever.retrieve(question)
        return {
            "query": question,
            "evidence": [
                {
                    "evidence_id": candidate.evidence_id,
                    "text": candidate.text,
                    "score": candidate.score,
                    "title": candidate.title,
                    "uri": candidate.uri,
                    "metadata": candidate.metadata,
                }
                for candidate in candidates
            ],
        }

    def _get_resident_context(self, context: ToolContext, parameters: dict[str, Any]) -> dict[str, Any]:
        resident_id = str(parameters.get("resident_id") or context.resident_id or "").strip()
        if not resident_id:
            raise ValueError("resident_id is required")
        self._require_resident(context, resident_id)
        resident = self.store.get_resident(resident_id)
        return {
            "resident": resident.model_dump(mode="json", exclude={"verification_code"}),
            "property": self.store.get_property(resident.property_id).model_dump(mode="json"),
            "unit": self.store.get_unit(resident.unit_id).model_dump(mode="json"),
            "lease": self.store.get_lease_for_resident(resident_id).model_dump(mode="json"),
        }

    def _get_maintenance_work_orders(self, context: ToolContext, parameters: dict[str, Any]) -> dict[str, Any]:
        resident_id = str(parameters.get("resident_id") or context.resident_id or "").strip()
        if not resident_id:
            raise ValueError("resident_id is required")
        self._require_resident(context, resident_id)
        return {
            "work_orders": [
                item.model_dump(mode="json") for item in self.store.list_work_orders(resident_id)
            ]
        }

    def _get_account_context(self, context: ToolContext, parameters: dict[str, Any]) -> dict[str, Any]:
        resident_id = str(parameters.get("resident_id") or "").strip()
        if not resident_id:
            raise ValueError("resident_id is required")
        self._require_resident(context, resident_id)
        return {"account": self.store.get_account_for_resident(resident_id).model_dump(mode="json")}

    def _create_maintenance_work_order(self, context: ToolContext, parameters: dict[str, Any]) -> dict[str, Any]:
        resident_id = str(parameters.get("resident_id") or context.resident_id or "").strip()
        if not resident_id:
            raise ValueError("resident_id is required")
        self._require_resident(context, resident_id, "maintenance.write")
        request = MaintenanceRequest.model_validate(
            {
                "description": parameters.get("description"),
                "category": parameters.get("category", "general"),
                "severity": parameters.get("severity", "normal"),
                "idempotency_key": parameters.get("idempotency_key"),
                # Duplicate overrides are an internal supervisor decision, not
                # a model-controlled tool argument.
                "allow_duplicate": bool(
                    parameters.get("allow_duplicate", False)
                    and context.authorization_tier
                    in {AuthorizationTier.SUPERVISOR, AuthorizationTier.ADMINISTRATOR}
                ),
            }
        )
        result = self.store.create_work_order(resident_id, request)
        return result.model_dump(mode="json")

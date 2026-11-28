from types import SimpleNamespace

from agentcore import PropertyToolCatalog, ToolContext
from agentcore import lambda_target
from contracts.models import AuthorizationTier
from integrations.knowledge_agent import KnowledgeCandidate
from property_system.fixtures import build_seed_store


def test_verified_resident_tool_cannot_cross_resident_boundary() -> None:
    store = build_seed_store()
    verification = store.verify("resident-001", "4172", "resident-actor")
    catalog = PropertyToolCatalog(store)
    response = catalog.invoke(
        "get_resident_context",
        ToolContext(
            actor_id="resident-actor",
            authorization_tier=AuthorizationTier.VERIFIED_RESIDENT,
            resident_id="resident-001",
            verification_id=verification.verification_id,
            request_id="request-1",
        ),
        {"resident_id": "resident-002"},
    )
    assert response.status == "error"
    assert response.errors[0]["code"] == "PROPERTY_ACCESS_DENIED"


def test_maintenance_write_is_idempotent_through_tool_boundary() -> None:
    store = build_seed_store()
    catalog = PropertyToolCatalog(store)
    context = ToolContext(
        actor_id="csr-1",
        authorization_tier=AuthorizationTier.CSR_ASSISTED,
        request_id="request-2",
    )
    parameters = {
        "resident_id": "resident-003",
        "description": "The dishwasher is leaking.",
        "category": "appliance",
        "idempotency_key": "agentcore-demo-1",
    }
    first = catalog.invoke("create_maintenance_work_order", context, parameters)
    second = catalog.invoke("create_maintenance_work_order", context, parameters)
    assert first.status == second.status == "ok"
    assert first.data["work_order"]["work_order_id"] == second.data["work_order"]["work_order_id"]
    assert second.data["duplicate"] is True


def test_public_knowledge_tool_returns_evidence_without_resident_context() -> None:
    class FakeRetriever:
        def __init__(self) -> None:
            self.questions: list[str] = []

        def retrieve(self, question: str) -> list[KnowledgeCandidate]:
            self.questions.append(question)
            return [
                KnowledgeCandidate(
                    evidence_id="kb-hvac",
                    text="Check that the thermostat is set to cool.",
                    score=0.94,
                    title="HVAC troubleshooting",
                    uri="s3://knowledge/hvac.md",
                )
            ]

    retriever = FakeRetriever()
    catalog = PropertyToolCatalog(build_seed_store(), knowledge_retriever=retriever)
    response = catalog.invoke(
        "search_knowledge_base",
        ToolContext(actor_id="knowledge-agent", authorization_tier=AuthorizationTier.PUBLIC),
        {"query": "What can I safely check if the AC is not cooling?"},
    )

    assert response.status == "ok"
    assert retriever.questions == ["What can I safely check if the AC is not cooling?"]
    assert response.data["evidence"][0]["evidence_id"] == "kb-hvac"


def test_lambda_target_accepts_agentcore_tool_context() -> None:
    original = lambda_target.catalog
    try:
        lambda_target.catalog = PropertyToolCatalog(build_seed_store())
        context = SimpleNamespace(
            aws_request_id="lambda-request",
            client_context=SimpleNamespace(
                custom={
                    "bedrockAgentCoreToolName": "horizon-property-tools___identify_resident_by_phone",
                    "bedrockAgentCoreAwsRequestId": "gateway-request",
                }
            ),
        )
        response = lambda_target.handler({"phone": "+19195550111"}, context)
        assert response["status"] == "ok"
        assert response["request_id"] == "gateway-request"
        assert response["data"]["residents"][0]["resident_id"] == "resident-001"
    finally:
        lambda_target.catalog = original


def test_lambda_target_rejects_model_supplied_authorization_context() -> None:
    response = lambda_target.handler(
        {
            "tool_name": "identify_resident_by_phone",
            "arguments": {
                "phone": "+19195550111",
                "authorization_tier": "administrator",
            },
        },
        SimpleNamespace(client_context=SimpleNamespace(custom={})),
    )

    assert response["status"] == "error"
    assert response["errors"][0]["code"] == "UNTRUSTED_AUTH_CONTEXT"

from __future__ import annotations

from integrations import voice_agent
from integrations.knowledge_agent import CASE_OFFER_PROMPT, KnowledgeResponse


class _FakeStore:
    def get(self, session_id: str):
        return None


class _FakeOrchestrator:
    def __init__(self, response: KnowledgeResponse, offer_response: KnowledgeResponse | None = None) -> None:
        self.response = response
        self.offer_response = offer_response or response
        self.store = _FakeStore()
        self.calls: list[tuple[str, str]] = []
        self.offer_calls: list[tuple[str, str, str, str]] = []

    def handle(self, session_id: str, question: str) -> KnowledgeResponse:
        self.calls.append((session_id, question))
        return self.response

    def offer_case(
        self,
        session_id: str,
        *,
        original_question: str,
        case_description: str,
        category: str,
        severity: str,
    ) -> KnowledgeResponse:
        self.offer_calls.append((session_id, case_description, category, severity))
        return self.offer_response


def _knowledge_event(text: str = "Is my broken heater covered?") -> dict[str, object]:
    return {
        "invocationSource": "FulfillmentCodeHook",
        "sessionId": "knowledge-session-001",
        "inputTranscript": text,
        "sessionState": {
            "sessionAttributes": {"channel": "chat", "contactId": "contact-knowledge-001"},
            "intent": {"name": "HorizonRequestIntent", "slots": {}},
        },
    }


def test_knowledge_overlap_response_stays_in_lex_and_does_not_write(monkeypatch) -> None:
    orchestrator = _FakeOrchestrator(
        KnowledgeResponse(
            decision="ANSWER_WITH_CASE_OFFER",
            message="Heating equipment may be eligible. Would you like a maintenance request?",
            evidence_ids=("kb-coverage-hvac-system",),
            case_confirmation_required=True,
            case_description="The resident reports a broken heater.",
            category="hvac",
            severity="high",
        )
    )
    monkeypatch.setattr(voice_agent, "_KNOWLEDGE_ORCHESTRATOR", orchestrator)
    response = voice_agent._knowledge_fulfill(
        _knowledge_event(),
        cases_client=object(),
        profiles_client=object(),
    )

    assert response["sessionState"]["dialogAction"] == {"type": "ElicitIntent"}
    assert response["sessionState"]["sessionAttributes"]["knowledgeCaseOfferPending"] == "true"
    assert response["messages"][0]["content"].startswith("Heating equipment")
    assert orchestrator.calls == [("knowledge-session-001", "Is my broken heater covered?")]


def test_case_offer_preserves_confirmation_prompt_when_answer_is_compacted() -> None:
    response = voice_agent._knowledge_lex_response(
        _knowledge_event(),
        KnowledgeResponse(
            decision="ANSWER_WITH_CASE_OFFER",
            message=(
                "First, check the thermostat and filter. Second, inspect the outdoor unit and vents. "
                "Third, schedule a technician if the issue continues. "
                f"{CASE_OFFER_PROMPT}"
            ),
            case_confirmation_required=True,
        ),
    )

    message = response["messages"][0]["content"]
    assert CASE_OFFER_PROMPT in message
    assert "Third, schedule" in message


def test_faq_answer_keeps_lex_open_for_another_question() -> None:
    response = voice_agent._knowledge_lex_response(
        _knowledge_event(),
        KnowledgeResponse(
            decision="ANSWER",
            message="The maintenance guidance is in the resident handbook.",
            evidence_ids=("kb-maintenance",),
        ),
    )

    assert response["sessionState"]["dialogAction"] == {"type": "ElicitIntent"}
    assert "The maintenance guidance is in the resident handbook." in response["messages"][0]["content"]
    assert "Do you have anything else I can help you with?" in response["messages"][0]["content"]
    assert response["sessionState"]["sessionAttributes"]["knowledgeFollowUpPending"] == "true"


def test_faq_follow_up_no_closes_without_another_llm_call(monkeypatch) -> None:
    orchestrator = _FakeOrchestrator(
        KnowledgeResponse(decision="ANSWER", message="unused", evidence_ids=("kb-maintenance",))
    )
    monkeypatch.setattr(voice_agent, "_KNOWLEDGE_ORCHESTRATOR", orchestrator)
    event = _knowledge_event("No, that's all")
    event["sessionState"]["sessionAttributes"]["knowledgeFollowUpPending"] = "true"

    response = voice_agent._knowledge_fulfill(event, cases_client=object(), profiles_client=object())

    assert response["sessionState"]["dialogAction"] == {"type": "Close"}
    assert "Goodbye" in response["messages"][0]["content"]
    assert orchestrator.calls == []


def test_faq_follow_up_yes_prompts_for_the_next_question(monkeypatch) -> None:
    orchestrator = _FakeOrchestrator(
        KnowledgeResponse(decision="ANSWER", message="unused", evidence_ids=("kb-maintenance",))
    )
    monkeypatch.setattr(voice_agent, "_KNOWLEDGE_ORCHESTRATOR", orchestrator)
    event = _knowledge_event("Yes")
    event["sessionState"]["sessionAttributes"]["knowledgeFollowUpPending"] = "true"

    response = voice_agent._knowledge_fulfill(event, cases_client=object(), profiles_client=object())

    assert response["sessionState"]["dialogAction"] == {"type": "ElicitIntent"}
    assert response["messages"][0]["content"] == "What else can I help you with?"
    assert response["sessionState"]["sessionAttributes"]["knowledgeFollowUpPending"] == "false"
    assert orchestrator.calls == []


def test_knowledge_yes_action_adapts_to_existing_case_writer(monkeypatch) -> None:
    orchestrator = _FakeOrchestrator(
        KnowledgeResponse(
            decision="ANSWER",
            message="Okay. I’ll start the maintenance request now.",
            evidence_ids=("kb-coverage-hvac-system",),
            action="CREATE_CASE",
            case_description="The resident reports a broken heater.",
            category="hvac",
            severity="high",
        )
    )
    monkeypatch.setattr(voice_agent, "_KNOWLEDGE_ORCHESTRATOR", orchestrator)
    captured: list[dict[str, object]] = []
    event = _knowledge_event("yes")

    def fake_fulfill(event, *, cases_client, profiles_client):
        captured.append(event)
        return {"case_created_by": "existing-maintenance-writer"}

    monkeypatch.setattr(voice_agent, "_fulfill", fake_fulfill)
    response = voice_agent._knowledge_fulfill(
        event,
        cases_client="cases",
        profiles_client="profiles",
    )

    assert response == {"case_created_by": "existing-maintenance-writer"}
    assert captured[0]["inputTranscript"] == "The resident reports a broken heater."
    intent = captured[0]["sessionState"]["intent"]
    assert intent["name"] == "HorizonRequestIntent"
    assert set(intent["slots"]) == {"CallbackNumberChoice", "CallbackNumber"}
    attributes = captured[0]["sessionState"]["sessionAttributes"]
    assert attributes["maintenanceCallbackPending"] == "true"
    assert attributes["callbackChoiceRequired"] == "false"
    assert attributes["callbackNumberChoice"] == "called_from"
    assert attributes["knowledgeCaseDescription"] == "The resident reports a broken heater."
    assert attributes["knowledgeCaseCategory"] == "hvac"
    assert attributes["knowledgeCaseSeverity"] == "high"


def test_fallback_transcript_stays_on_llm_routing_boundary(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_KNOWLEDGE_BASE_ID", "kb-123")
    monkeypatch.setenv("HORIZON_AGENTCORE_HARNESS_ARN", "arn:aws:bedrock-agentcore:harness")
    monkeypatch.setenv(
        "HORIZON_KNOWLEDGE_INTAKE_PROMPT_ARN",
        "arn:aws:bedrock:us-east-1:123456789012:prompt/intake:1",
    )
    monkeypatch.setenv(
        "HORIZON_KNOWLEDGE_SYNTHESIS_PROMPT_ARN",
        "arn:aws:bedrock:us-east-1:123456789012:prompt/synthesis:1",
    )
    event = _knowledge_event("What should I do about a water leak?")
    event["sessionState"]["intent"]["name"] = "FallbackIntent"
    assert voice_agent._should_route_knowledge(event) is True


def test_maintenance_llm_recovers_case_offer_after_knowledge_escalation(monkeypatch) -> None:
    orchestrator = _FakeOrchestrator(
        KnowledgeResponse(
            decision="ESCALATE",
            message="I’ll connect you with a support specialist.",
        ),
        offer_response=KnowledgeResponse(
            decision="ANSWER_WITH_CASE_OFFER",
            message="I can help with that maintenance request. Would you like me to create a maintenance request for this issue?",
            case_confirmation_required=True,
            case_description="My refrigerator is not cooling.",
            category="appliance",
            severity="high",
        ),
    )
    monkeypatch.setattr(voice_agent, "_KNOWLEDGE_ORCHESTRATOR", orchestrator)
    monkeypatch.setattr(
        voice_agent,
        "_agentcore_maintenance_review",
        lambda *args, **kwargs: {
            "in_scope": True,
            "intent": "new_maintenance",
            "category": "appliance",
            "severity": "high",
            "confidence": 0.96,
            "summary": "an appliance cooling problem",
        },
    )

    response = voice_agent._knowledge_fulfill(
        _knowledge_event("My refrigerator is not cooling."),
        cases_client=object(),
        profiles_client=object(),
    )

    assert response["sessionState"]["dialogAction"] == {"type": "ElicitIntent"}
    assert "Would you like me to create a maintenance request" in response["messages"][0]["content"]
    assert orchestrator.offer_calls == [
        ("knowledge-session-001", "My refrigerator is not cooling.", "appliance", "high")
    ]


def test_faq_escalation_does_not_recover_to_case_offer(monkeypatch) -> None:
    orchestrator = _FakeOrchestrator(
        KnowledgeResponse(
            decision="ESCALATE",
            message="I could not ground that resident guidance.",
            route="FAQ",
        )
    )
    monkeypatch.setattr(voice_agent, "_KNOWLEDGE_ORCHESTRATOR", orchestrator)
    monkeypatch.setattr(
        voice_agent,
        "_maintenance_case_offer_if_clear",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("FAQ must not offer a Case")),
    )

    response = voice_agent._knowledge_fulfill(
        _knowledge_event("How do I keep my air conditioning in good shape?"),
        cases_client=object(),
        profiles_client=object(),
    )

    assert response["sessionState"]["intent"]["state"] == "Failed"
    assert response["sessionState"]["sessionAttributes"]["escalateToCsr"] == "true"


def test_scheduled_service_question_stays_on_case_status_path(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_KNOWLEDGE_BASE_ID", "kb-123")
    monkeypatch.setenv("HORIZON_AGENTCORE_HARNESS_ARN", "arn:aws:bedrock-agentcore:harness")
    monkeypatch.setenv(
        "HORIZON_KNOWLEDGE_INTAKE_PROMPT_ARN",
        "arn:aws:bedrock:us-east-1:123456789012:prompt/intake:1",
    )
    monkeypatch.setenv(
        "HORIZON_KNOWLEDGE_SYNTHESIS_PROMPT_ARN",
        "arn:aws:bedrock:us-east-1:123456789012:prompt/synthesis:1",
    )
    event = _knowledge_event("When will the technician arrive?")
    assert voice_agent._should_route_knowledge(event) is False

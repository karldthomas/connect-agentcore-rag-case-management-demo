from __future__ import annotations

import json
from typing import Any

from integrations.knowledge_agent import (
    AgentCoreKnowledgeAgentDecisionEngine,
    AgentCoreKnowledgeDecisionEngine,
    BedrockKnowledgeRetriever,
    CASE_OFFER_PROMPT,
    InMemoryKnowledgeSessionStore,
    KnowledgeAgentError,
    KnowledgeCandidate,
    KnowledgeDecision,
    KnowledgeIntakeDecision,
    KnowledgeOrchestrator,
    compact_spoken_response,
    parse_case_confirmation,
    validate_decision,
)


class _FakeRetriever:
    def __init__(self, candidates: list[KnowledgeCandidate]) -> None:
        self.candidates = candidates
        self.questions: list[str] = []

    def retrieve(self, question: str) -> list[KnowledgeCandidate]:
        self.questions.append(question)
        return self.candidates


class _SequenceEngine:
    def __init__(
        self,
        decisions: list[KnowledgeDecision],
        intakes: list[KnowledgeIntakeDecision] | None = None,
    ) -> None:
        self.decisions = list(decisions)
        self.intakes = list(intakes or [])
        self.intake_calls: list[tuple[str, int]] = []
        self.calls: list[tuple[str, int]] = []

    def decide_intake(self, question: str, *, clarification_count: int, runtime_session_id: str = ""):
        self.intake_calls.append((question, clarification_count))
        if self.intakes:
            return self.intakes.pop(0)
        return KnowledgeIntakeDecision(
            route="OVERLAP",
            sufficient=True,
            normalized_request=question,
            retrieval_queries=(question,),
        )

    def decide(
        self,
        question: str,
        candidates: list[KnowledgeCandidate],
        *,
        clarification_count: int,
        route: str,
        retrieval_queries: tuple[str, ...],
        runtime_session_id: str = "",
    ):
        self.calls.append((question, clarification_count))
        return self.decisions.pop(0)


def _candidate(evidence_id: str = "kb-coverage-hvac-system") -> KnowledgeCandidate:
    return KnowledgeCandidate(
        evidence_id=evidence_id,
        text="Heating and cooling equipment may be eligible for maintenance review.",
        score=0.91,
        title="HVAC system repair coverage",
        uri="s3://knowledge/knowledge/v1/kb-coverage-hvac-system-v1.md",
        metadata={"category": "coverage"},
    )


def test_bedrock_retriever_normalizes_evidence_and_limits_results() -> None:
    class FakeBedrock:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def retrieve(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "retrievalResults": [
                    {
                        "content": {"text": "A grounded answer."},
                        "score": 0.8,
                        "location": {"s3Location": {"uri": "s3://bucket/answer.md"}},
                        "metadata": {"document_id": "answer-doc", "title": "Answer"},
                    },
                    {
                        "content": {"text": "Same source duplicate."},
                        "score": "bad-score",
                        "location": {"s3Location": {"uri": "s3://bucket/answer.md"}},
                        "metadata": {"document_id": "answer-doc"},
                    },
                    {"content": {"text": ""}},
                ]
            }

    client = FakeBedrock()
    retriever = BedrockKnowledgeRetriever("kb-123", client=client, number_of_results=20)
    results = retriever.retrieve("How does this work?")

    assert len(results) == 1
    assert results[0].evidence_id == "answer-doc"
    assert results[0].score == 0.8
    assert client.calls[0]["knowledgeBaseId"] == "kb-123"
    assert client.calls[0]["retrievalConfiguration"]["vectorSearchConfiguration"]["numberOfResults"] == 10


def test_validate_decision_drops_unreturned_evidence_and_requires_grounding() -> None:
    candidate = _candidate()
    decision = validate_decision(
        {
            "decision": "ANSWER",
            "response": "Here is an answer.",
            "evidence_ids": ["not-returned"],
        },
        [candidate],
        clarification_count=0,
    )
    assert decision.decision == "ESCALATE"
    assert decision.evidence_ids == ()


def test_agentcore_decision_engine_requires_json_and_passes_only_bounded_prompt() -> None:
    class FakeAgentCore:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def invoke_harness(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "stream": iter(
                    [
                        {
                            "contentBlockDelta": {
                                "delta": {
                                    "text": '{"decision":"ANSWER","response":"The system may be covered.",'
                                }
                            }
                        },
                        {
                            "contentBlockDelta": {
                                "delta": {
                                    "text": '"evidence_ids":["kb-coverage-hvac-system"],"category":"hvac"}'
                                }
                            }
                        },
                    ]
                )
            }

    client = FakeAgentCore()
    class FakePromptRenderer:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, str]]] = []

        def render(self, prompt_arn: str, variables: dict[str, str]) -> str:
            self.calls.append((prompt_arn, variables))
            return "managed-synthesis-prompt"

    prompt_renderer = FakePromptRenderer()
    engine = AgentCoreKnowledgeDecisionEngine(
        "arn:aws:bedrock-agentcore: harness",
        intake_prompt_arn="arn:aws:bedrock:us-east-1:123456789012:prompt/intake:1",
        synthesis_prompt_arn="arn:aws:bedrock:us-east-1:123456789012:prompt/synthesis:1",
        prompt_renderer=prompt_renderer,
        client=client,
    )
    decision = engine.decide(
        "Is heating covered?",
        [_candidate()],
        clarification_count=0,
        route="FAQ",
        retrieval_queries=("heating coverage",),
    )

    assert decision.decision == "ANSWER"
    assert decision.evidence_ids == ("kb-coverage-hvac-system",)
    assert client.calls[0]["maxIterations"] == 1
    assert "allowedTools" not in client.calls[0]
    prompt = client.calls[0]["messages"][0]["content"][0]["text"]
    assert "managed-synthesis-prompt" in prompt
    assert prompt_renderer.calls[0][0].endswith("synthesis:1")


def test_agentcore_decision_engine_retries_malformed_json_once() -> None:
    class FakeAgentCore:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def invoke_harness(self, **kwargs):
            self.calls.append(kwargs)
            output = "not-json" if len(self.calls) == 1 else '{"route":"FAQ","sufficient":true,"retrieval_queries":["coverage"]}'
            return {"stream": iter([{"contentBlockDelta": {"delta": {"text": output}}}])}

    class FakePromptRenderer:
        def render(self, prompt_arn: str, variables: dict[str, str]) -> str:
            return "managed-intake-prompt"

    client = FakeAgentCore()
    engine = AgentCoreKnowledgeDecisionEngine(
        "arn:aws:bedrock-agentcore: harness",
        intake_prompt_arn="arn:aws:bedrock:us-east-1:123456789012:prompt/intake:1",
        synthesis_prompt_arn="arn:aws:bedrock:us-east-1:123456789012:prompt/synthesis:1",
        prompt_renderer=FakePromptRenderer(),
        client=client,
    )

    decision = engine.decide_intake("Is heating covered?", clarification_count=0)

    assert decision.route == "FAQ"
    assert len(client.calls) == 2
    assert "Return only one complete, valid JSON object" in client.calls[1]["messages"][0]["content"][0]["text"]


def test_true_agent_uses_read_only_search_tool_and_returns_grounded_evidence() -> None:
    candidate = _candidate("kb-winter-hvac-care")
    tool_result_payload = json.dumps(
        {
            "query": "winter AC protection",
            "evidence": [
                {
                    "evidence_id": candidate.evidence_id,
                    "text": candidate.text,
                    "score": candidate.score,
                    "title": candidate.title,
                    "uri": candidate.uri,
                }
            ],
        }
    )
    tool_result_split = len(tool_result_payload) // 2

    class FakePromptRenderer:
        def render(self, prompt_arn: str, variables: dict[str, str]) -> str:
            assert prompt_arn.endswith("knowledge-agent:1")
            assert variables == {
                "customer_message": "How should I protect my AC in winter?",
                "clarification_count": "0",
                "conversation_stage": "initial",
                "retrieved_evidence": "NO_PRIOR_RETRIEVED_EVIDENCE",
            }
            return "managed-true-agent-prompt"

    class FakeAgentCore:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def invoke_harness(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "stream": iter(
                    [
                        {
                            "contentBlockStart": {
                                "contentBlockIndex": 0,
                                "start": {
                                    "toolUse": {
                                        "toolUseId": "search-1",
                                        "name": "search_knowledge_base",
                                        "serverName": "horizonknowledgetools",
                                    }
                                },
                            }
                        },
                        {
                            "contentBlockDelta": {
                                "contentBlockIndex": 0,
                                "delta": {"toolUse": {"input": '{"query":"winter AC protection"}'}},
                            }
                        },
                        {"contentBlockStop": {"contentBlockIndex": 0}},
                        {
                            "contentBlockStart": {
                                "contentBlockIndex": 1,
                                "start": {
                                    "toolResult": {"toolUseId": "search-1", "status": "success"}
                                },
                            }
                        },
                        {
                            "contentBlockDelta": {
                                "contentBlockIndex": 1,
                                "delta": {
                                    "toolResult": [
                                        {"text": tool_result_payload[:tool_result_split]}
                                    ]
                                },
                            }
                        },
                        {
                            "contentBlockDelta": {
                                "contentBlockIndex": 1,
                                "delta": {
                                    "toolResult": [{"text": tool_result_payload[tool_result_split:]}]
                                },
                            }
                        },
                        {
                            "contentBlockDelta": {
                                "contentBlockIndex": 2,
                                "delta": {
                                    "text": (
                                        '{"route":"FAQ","decision":"ANSWER",'
                                        '"response":"Protect the outdoor unit from snow and debris.",'
                                        f'"evidence_ids":["{candidate.evidence_id}"],"category":"hvac"}}'
                                    )
                                },
                            }
                        },
                    ]
                )
            }

    client = FakeAgentCore()
    engine = AgentCoreKnowledgeAgentDecisionEngine(
        "arn:aws:bedrock-agentcore:us-east-1:123456789012:harness/knowledge-agent",
        agent_prompt_arn="arn:aws:bedrock:us-east-1:123456789012:prompt/knowledge-agent:1",
        prompt_renderer=FakePromptRenderer(),
        client=client,
    )

    decision = engine.decide("How should I protect my AC in winter?", clarification_count=0)

    assert decision.decision == "ANSWER"
    assert decision.route == "FAQ"
    assert decision.evidence_ids == (candidate.evidence_id,)
    assert decision.retrieval_queries == ("winter AC protection",)
    assert client.calls[0]["maxIterations"] == 6
    assert client.calls[0]["maxTokens"] == 4096
    assert client.calls[0]["actorId"] == "horizon-knowledge-agent"


def test_true_agent_post_rag_synthesis_does_not_search_again() -> None:
    candidate = _candidate("kb-post-rag-synthesis")

    class FakePromptRenderer:
        def render(self, prompt_arn: str, variables: dict[str, str]) -> str:
            assert prompt_arn.endswith("knowledge-agent:1")
            assert variables["conversation_stage"] == "post_rag_clarification"
            assert candidate.text in variables["retrieved_evidence"]
            return "managed-post-rag-agent-prompt"

    class FakeAgentCore:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def invoke_harness(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "stream": iter(
                    [
                        {
                            "contentBlockDelta": {
                                "delta": {
                                    "text": (
                                        '{"route":"FAQ","decision":"ANSWER",'
                                        '"response":"The prior evidence supports this answer.",'
                                        f'"evidence_ids":["{candidate.evidence_id}"]}}'
                                    )
                                }
                            }
                        }
                    ]
                )
            }

    client = FakeAgentCore()
    engine = AgentCoreKnowledgeAgentDecisionEngine(
        "arn:aws:bedrock-agentcore:us-east-1:123456789012:harness/knowledge-agent",
        agent_prompt_arn="arn:aws:bedrock:us-east-1:123456789012:prompt/knowledge-agent:1",
        prompt_renderer=FakePromptRenderer(),
        client=client,
    )

    decision = engine.decide_from_evidence(
        "Original request\nCustomer clarification: focus on the prior evidence",
        [candidate],
        clarification_count=1,
        route="FAQ",
        retrieval_queries=("prior query",),
    )

    assert decision.decision == "ANSWER"
    assert decision.evidence_ids == (candidate.evidence_id,)
    assert decision.retrieval_queries == ("prior query",)
    assert decision.retrieved_evidence == (candidate,)
    assert client.calls[0]["maxIterations"] == 1


def test_true_agent_mode_preserves_case_confirmation_without_local_rag() -> None:
    candidate = _candidate("kb-agent-case")

    class FakeAgent:
        def __init__(self) -> None:
            self.calls: list[tuple[str, int]] = []

        def decide(self, question: str, *, clarification_count: int, runtime_session_id: str = ""):
            self.calls.append((question, clarification_count))
            return KnowledgeDecision(
                decision="ANSWER_WITH_CASE_OFFER",
                response="The guidance applies to this HVAC issue.",
                evidence_ids=(candidate.evidence_id,),
                case_description="The resident reports an AC problem that needs inspection.",
                category="hvac",
                severity="high",
                route="OVERLAP",
                retrieval_queries=("AC inspection coverage", "safe winter AC care"),
            )

    retriever = _FakeRetriever([candidate])
    agent = FakeAgent()
    orchestrator = KnowledgeOrchestrator(
        retriever,
        _SequenceEngine([]),
        InMemoryKnowledgeSessionStore(),
        agent_engine=agent,
        mode_resolver=lambda: "agent",
    )

    first = orchestrator.handle(
        "session-true-agent-case",
        "How should I protect my AC in winter, and can someone inspect it if it fails?",
    )
    second = orchestrator.handle("session-true-agent-case", "yes")

    assert first.case_confirmation_required is True
    assert first.route == "OVERLAP"
    assert first.retrieval_queries == ("AC inspection coverage", "safe winter AC care")
    assert second.action == "CREATE_CASE"
    assert retriever.questions == []
    assert agent.calls[0][1] == 0


def test_true_agent_enforces_case_boundary_for_explicit_repair_request() -> None:
    candidate = _candidate("kb-agent-repair")

    class FakeAgent:
        def decide(self, question: str, *, clarification_count: int, runtime_session_id: str = ""):
            del question, clarification_count, runtime_session_id
            return KnowledgeDecision(
                decision="ANSWER",
                response="The appliance may need service.",
                evidence_ids=(candidate.evidence_id,),
                route="FAQ",
            )

    orchestrator = KnowledgeOrchestrator(
        _FakeRetriever([candidate]),
        _SequenceEngine([]),
        InMemoryKnowledgeSessionStore(),
        agent_engine=FakeAgent(),
        mode_resolver=lambda: "agent",
    )

    response = orchestrator.handle(
        "session-agent-explicit-repair",
        "Please send someone to repair my refrigerator.",
    )

    assert response.case_confirmation_required is True
    assert response.decision == "ANSWER_WITH_CASE_OFFER"
    assert "The appliance may need service." in response.message
    assert CASE_OFFER_PROMPT in response.message


def test_emergency_route_from_true_agent_is_deterministic() -> None:
    decision = validate_decision(
        {
            "route": "EMERGENCY",
            "decision": "ANSWER",
            "response": "I can help with that.",
        },
        [],
        clarification_count=0,
    )

    assert decision.decision == "ESCALATE"
    assert decision.route == "EMERGENCY"
    assert "immediate safety issue" in decision.response


def test_intake_decision_is_loaded_from_managed_prompt_before_retrieval() -> None:
    class FakePromptRenderer:
        def render(self, prompt_arn: str, variables: dict[str, str]) -> str:
            assert prompt_arn.endswith("intake:1")
            assert variables["clarification_count"] == "0"
            return "managed-intake-prompt"

    class FakeAgentCore:
        def invoke_harness(self, **kwargs):
            assert "managed-intake-prompt" in kwargs["messages"][0]["content"][0]["text"]
            return {
                "stream": iter(
                    [
                        {
                            "contentBlockDelta": {
                                "delta": {
                                    "text": '{"route":"CLARIFY","sufficient":false,'
                                    '"clarification_question":"Please tell me more.",'
                                    '"missing_information":["topic"],"retrieval_queries":[]}'
                                }
                            }
                        }
                    ]
                )
            }

    engine = AgentCoreKnowledgeDecisionEngine(
        "arn:aws:bedrock-agentcore: harness",
        intake_prompt_arn="arn:aws:bedrock:us-east-1:123456789012:prompt/intake:1",
        synthesis_prompt_arn="arn:aws:bedrock:us-east-1:123456789012:prompt/synthesis:1",
        prompt_renderer=FakePromptRenderer(),
        client=FakeAgentCore(),
    )
    decision = engine.decide_intake("maintenance", clarification_count=0)

    assert decision.route == "CLARIFY"
    assert decision.retrieval_queries == ()
    assert decision.clarification_question == "Please tell me more."


def test_intake_reconsiders_an_initial_clarification_with_the_llm() -> None:
    class FakePromptRenderer:
        def render(self, prompt_arn: str, variables: dict[str, str]) -> str:
            return "managed-intake-prompt"

    class FakeAgentCore:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def invoke_harness(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                output = (
                    '{"route":"CLARIFY","sufficient":false,'
                    '"clarification_question":"Are you looking for information or repair?",'
                    '"retrieval_queries":[]}'
                )
            else:
                output = (
                    '{"route":"OVERLAP","sufficient":true,'
                    '"normalized_request":"Air conditioner inspection if checks fail",'
                    '"retrieval_queries":["safe HVAC checks","HVAC repair coverage"]}'
                )
            return {"stream": iter([{"contentBlockDelta": {"delta": {"text": output}}}])}

    client = FakeAgentCore()
    engine = AgentCoreKnowledgeDecisionEngine(
        "arn:aws:bedrock-agentcore: harness",
        intake_prompt_arn="arn:aws:bedrock:us-east-1:123456789012:prompt/intake:1",
        synthesis_prompt_arn="arn:aws:bedrock:us-east-1:123456789012:prompt/synthesis:1",
        prompt_renderer=FakePromptRenderer(),
        client=client,
    )

    decision = engine.decide_intake(
        "What can I check, and can someone inspect it if it still fails?",
        clarification_count=0,
    )

    assert decision.route == "OVERLAP"
    assert decision.sufficient is True
    assert decision.retrieval_queries == ("safe HVAC checks", "HVAC repair coverage")
    assert len(client.calls) == 2
    assert "Reconsider the classification" in client.calls[1]["messages"][0]["content"][0]["text"]


def test_intake_reconsiders_a_non_empty_follow_up_as_topic_context() -> None:
    class FakePromptRenderer:
        def render(self, prompt_arn: str, variables: dict[str, str]) -> str:
            return "managed-intake-prompt"

    class FakeAgentCore:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def invoke_harness(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                output = (
                    '{"route":"CLARIFY","sufficient":false,'
                    '"clarification_question":"What would you like to know?",'
                    '"retrieval_queries":[]}'
                )
            else:
                output = (
                    '{"route":"FAQ","sufficient":true,'
                    '"normalized_request":"General guidance for the supplied topic",'
                    '"retrieval_queries":["general guidance for the supplied topic"]}'
                )
            return {"stream": iter([{"contentBlockDelta": {"delta": {"text": output}}}])}

    client = FakeAgentCore()
    engine = AgentCoreKnowledgeDecisionEngine(
        "arn:aws:bedrock-agentcore: harness",
        intake_prompt_arn="arn:aws:bedrock:us-east-1:123456789012:prompt/intake:1",
        synthesis_prompt_arn="arn:aws:bedrock:us-east-1:123456789012:prompt/synthesis:1",
        prompt_renderer=FakePromptRenderer(),
        client=client,
    )

    decision = engine.decide_intake("maintenance\nCustomer clarification: heating systems", clarification_count=1)

    assert decision.route == "FAQ"
    assert decision.sufficient is True
    assert decision.retrieval_queries == ("general guidance for the supplied topic",)
    assert len(client.calls) == 2
    assert "non-empty follow-up" in client.calls[1]["messages"][0]["content"][0]["text"]


def test_overlap_answers_then_offers_case_and_yes_returns_write_action() -> None:
    candidate = _candidate()
    retriever = _FakeRetriever([candidate])
    engine = _SequenceEngine(
        [
            KnowledgeDecision(
                decision="ANSWER_WITH_CASE_OFFER",
                response="Heating equipment may be eligible for maintenance review.",
                evidence_ids=(candidate.evidence_id,),
                case_description="The resident reports a broken heater.",
                category="hvac",
                severity="high",
            )
        ],
        intakes=[
            KnowledgeIntakeDecision(
                route="OVERLAP",
                sufficient=True,
                normalized_request="The resident reports a broken heater.",
                retrieval_queries=("heater repair coverage",),
            )
        ],
    )
    store = InMemoryKnowledgeSessionStore()
    orchestrator = KnowledgeOrchestrator(retriever, engine, store)

    first = orchestrator.handle("session-1", "Is my broken heater covered and can someone fix it?")
    second = orchestrator.handle("session-1", "yes")

    assert first.case_confirmation_required is True
    assert "Would you like" in first.message
    assert first.action == "NONE"
    assert second.action == "CREATE_CASE"
    assert second.case_description == "The resident reports a broken heater."
    assert retriever.questions == ["heater repair coverage"]
    resolved = store.get("session-1")
    assert resolved is not None
    assert resolved.resolved_action == "CREATE_CASE"
    assert orchestrator.handle("session-1", "yes").action == "CREATE_CASE"


def test_llm_case_offer_survives_faq_intake_for_compound_question() -> None:
    candidate = _candidate()
    engine = _SequenceEngine(
        [
            KnowledgeDecision(
                decision="ANSWER_WITH_CASE_OFFER",
                response=f"Routine care guidance. {CASE_OFFER_PROMPT}",
                evidence_ids=(candidate.evidence_id,),
                case_description="The resident wants an air-conditioning inspection if the issue continues.",
                category="hvac",
            )
        ],
        intakes=[
            KnowledgeIntakeDecision(
                route="FAQ",
                sufficient=True,
                retrieval_queries=("routine air-conditioning care",),
            )
        ],
    )
    response = KnowledgeOrchestrator(
        _FakeRetriever([candidate]), engine, InMemoryKnowledgeSessionStore()
    ).handle(
        "session-faq-care",
        "How do I keep my air conditioning in good shape, and can someone inspect it if it still fails?",
    )

    assert response.decision == "ANSWER_WITH_CASE_OFFER"
    assert response.case_confirmation_required is True
    assert CASE_OFFER_PROMPT in response.message
    assert response.route == "FAQ"


def test_pure_faq_answer_does_not_offer_a_case() -> None:
    candidate = _candidate("kb-hvac-troubleshooting")
    engine = _SequenceEngine(
        [
            KnowledgeDecision(
                decision="ANSWER",
                response="Try these safe checks first.",
                evidence_ids=(candidate.evidence_id,),
                category="hvac",
                severity="high",
            )
        ],
        intakes=[
            KnowledgeIntakeDecision(
                route="FAQ",
                sufficient=True,
                retrieval_queries=("what to do when an air conditioner is not cooling",),
            )
        ],
    )
    response = KnowledgeOrchestrator(
        _FakeRetriever([candidate]), engine, InMemoryKnowledgeSessionStore()
    ).handle("session-faq-repair-question", "What should I do if my air conditioner is not cooling?")

    assert response.decision == "ANSWER"
    assert response.case_confirmation_required is False
    assert CASE_OFFER_PROMPT not in response.message
    assert response.route == "FAQ"


def test_overlap_route_does_not_override_an_llm_answer() -> None:
    candidate = _candidate("kb-hvac-multipart")
    engine = _SequenceEngine(
        [
            KnowledgeDecision(
                decision="ANSWER",
                response="The guidance covers the safe checks.",
                evidence_ids=(candidate.evidence_id,),
                category="hvac",
            )
        ],
        intakes=[
            KnowledgeIntakeDecision(
                route="OVERLAP",
                sufficient=True,
                normalized_request="The resident may need HVAC service.",
                retrieval_queries=("HVAC safe checks",),
            )
        ],
    )

    response = KnowledgeOrchestrator(
        _FakeRetriever([candidate]), engine, InMemoryKnowledgeSessionStore()
    ).handle("session-overlap-llm-answer", "What can I safely check, and is service covered?")

    assert response.decision == "ANSWER"
    assert response.case_confirmation_required is False
    assert CASE_OFFER_PROMPT not in response.message


def test_faq_synthesis_failure_does_not_create_a_case_offer() -> None:
    candidate = _candidate()

    class FailingSynthesisEngine(_SequenceEngine):
        def decide(self, *args, **kwargs):
            raise KnowledgeAgentError("temporary model failure")

    engine = FailingSynthesisEngine(
        [],
        intakes=[
            KnowledgeIntakeDecision(
                route="FAQ",
                sufficient=True,
                retrieval_queries=("routine air-conditioning care",),
            )
        ],
    )
    response = KnowledgeOrchestrator(
        _FakeRetriever([candidate]), engine, InMemoryKnowledgeSessionStore()
    ).handle("session-faq-failure", "How do I keep my air conditioning in good shape?")

    assert response.decision == "ESCALATE"
    assert response.route == "FAQ"
    assert response.case_confirmation_required is False


def test_overlap_no_closes_without_case_action() -> None:
    candidate = _candidate()
    engine = _SequenceEngine(
        [
            KnowledgeDecision(
                decision="ANSWER_WITH_CASE_OFFER",
                response="The guidance is available.",
                evidence_ids=(candidate.evidence_id,),
                case_description="A heater concern.",
                category="hvac",
            )
        ],
        intakes=[
            KnowledgeIntakeDecision(
                route="OVERLAP",
                sufficient=True,
                normalized_request="A heater concern.",
                retrieval_queries=("heater maintenance guidance",),
            )
        ],
    )
    store = InMemoryKnowledgeSessionStore()
    orchestrator = KnowledgeOrchestrator(_FakeRetriever([candidate]), engine, store)
    orchestrator.handle("session-2", "Can someone fix the heater?")
    response = orchestrator.handle("session-2", "no thanks")

    assert response.action == "CLOSE"
    assert response.case_confirmation_required is False
    resolved = store.get("session-2")
    assert resolved is not None
    assert resolved.resolved_action == "CLOSE"
    assert orchestrator.handle("session-2", "no thanks").action == "CLOSE"


def test_clarification_allows_one_refined_retrieval_then_answers() -> None:
    candidate = _candidate()
    engine = _SequenceEngine(
        [
            KnowledgeDecision(
                decision="ANSWER",
                response="Heating equipment may be eligible for maintenance review.",
                evidence_ids=(candidate.evidence_id,),
            )
        ],
        intakes=[
            KnowledgeIntakeDecision(
                route="CLARIFY",
                sufficient=False,
                clarification_question="Please tell me more about what you need.",
            ),
            KnowledgeIntakeDecision(
                route="FAQ",
                sufficient=True,
                retrieval_queries=("heater repair coverage",),
            ),
        ],
    )
    retriever = _FakeRetriever([candidate])
    orchestrator = KnowledgeOrchestrator(retriever, engine, InMemoryKnowledgeSessionStore())

    first = orchestrator.handle("session-3", "Is it covered?")
    second = orchestrator.handle("session-3", "The heater is broken")

    assert first.decision == "CLARIFY"
    assert second.decision == "ANSWER"
    assert engine.intake_calls[0][1] == 0
    assert engine.intake_calls[1][1] == 1
    assert engine.calls[0][1] == 1
    assert retriever.questions == ["heater repair coverage"]


def test_second_clarification_escalates_and_clears_state() -> None:
    candidate = _candidate()
    engine = _SequenceEngine(
        [],
        intakes=[
            KnowledgeIntakeDecision(
                route="CLARIFY",
                sufficient=False,
                clarification_question="What system is affected?",
            ),
            KnowledgeIntakeDecision(
                route="CLARIFY",
                sufficient=False,
                clarification_question="What is the symptom?",
            ),
            KnowledgeIntakeDecision(
                route="CLARIFY",
                sufficient=False,
                clarification_question="What is the symptom?",
            ),
        ],
    )
    store = InMemoryKnowledgeSessionStore()
    orchestrator = KnowledgeOrchestrator(_FakeRetriever([candidate]), engine, store)
    orchestrator.handle("session-4", "Is it covered?")
    orchestrator.handle("session-4", "The heater")
    response = orchestrator.handle("session-4", "It is not heating")

    assert response.decision == "ESCALATE"
    assert store.get("session-4") is None


def test_short_maintenance_clarifies_without_rag() -> None:
    candidate = _candidate()
    retriever = _FakeRetriever([candidate])
    engine = _SequenceEngine(
        [],
        intakes=[
            KnowledgeIntakeDecision(
                route="CLARIFY",
                sufficient=False,
                missing_information=("topic", "request type"),
                clarification_question="What system, issue, or maintenance topic do you need help with?",
            )
        ],
    )
    response = KnowledgeOrchestrator(retriever, engine, InMemoryKnowledgeSessionStore()).handle(
        "session-short", "maintenance"
    )

    assert response.decision == "CLARIFY"
    assert response.message == "What system, issue, or maintenance topic do you need help with?"
    assert retriever.questions == []
    assert engine.intake_calls == [("maintenance", 0)]
    assert engine.calls == []


def test_punctuated_short_maintenance_clarifies_without_rag() -> None:
    candidate = _candidate()
    retriever = _FakeRetriever([candidate])
    engine = _SequenceEngine(
        [],
        intakes=[
            KnowledgeIntakeDecision(
                route="CLARIFY",
                sufficient=False,
                clarification_question="What system, issue, or maintenance topic do you need help with?",
            )
        ],
    )

    response = KnowledgeOrchestrator(retriever, engine, InMemoryKnowledgeSessionStore()).handle(
        "session-short-punctuated", "Maintenance."
    )

    assert response.decision == "CLARIFY"
    assert response.message == "What system, issue, or maintenance topic do you need help with?"
    assert retriever.questions == []
    assert engine.intake_calls == [("Maintenance.", 0)]
    assert engine.calls == []


def test_model_clarifies_a_broad_request_before_rag() -> None:
    candidate = _candidate()
    retriever = _FakeRetriever([candidate])
    engine = _SequenceEngine(
        [],
        intakes=[
            KnowledgeIntakeDecision(
                route="CLARIFY",
                sufficient=False,
                clarification_question="Which topic should I help with first?",
            )
        ],
    )
    orchestrator = KnowledgeOrchestrator(retriever, engine, InMemoryKnowledgeSessionStore())

    response = orchestrator.handle(
        "session-broad-equipment",
        "Give me maintenance for five types of equipment.",
    )

    assert response.decision == "CLARIFY"
    assert response.message == "Which topic should I help with first?"
    assert retriever.questions == []
    assert engine.intake_calls == [("Give me maintenance for five types of equipment.", 0)]
    assert engine.calls == []


def test_topic_follow_up_after_clarification_can_route_to_faq() -> None:
    candidate = _candidate()
    retriever = _FakeRetriever([candidate])
    engine = _SequenceEngine(
        [
            KnowledgeDecision(
                decision="ANSWER",
                response="Here is general guidance for that topic.",
                evidence_ids=(candidate.evidence_id,),
            )
        ],
        intakes=[
            KnowledgeIntakeDecision(
                route="CLARIFY",
                sufficient=False,
                clarification_question="What system, issue, or maintenance topic do you need help with?",
            ),
            KnowledgeIntakeDecision(
                route="FAQ",
                sufficient=True,
                retrieval_queries=("general maintenance guidance for the resident's topic",),
            ),
        ],
    )
    orchestrator = KnowledgeOrchestrator(retriever, engine, InMemoryKnowledgeSessionStore())

    first = orchestrator.handle("session-topic-follow-up", "maintenance")
    second = orchestrator.handle("session-topic-follow-up", "heating systems")

    assert first.decision == "CLARIFY"
    assert second.decision == "ANSWER"
    assert retriever.questions == ["general maintenance guidance for the resident's topic"]
    assert engine.intake_calls == [("maintenance", 0), ("maintenance\nCustomer clarification: heating systems", 1)]
    assert engine.calls == [("maintenance\nCustomer clarification: heating systems", 1)]


def test_post_rag_clarification_answers_from_snapshot_without_new_intake_or_retrieval() -> None:
    candidate = _candidate()
    retriever = _FakeRetriever([candidate])
    engine = _SequenceEngine(
        [
            KnowledgeDecision(
                decision="CLARIFY",
                clarification_question="Which part of the prior guidance should I explain?",
                evidence_ids=(candidate.evidence_id,),
                route="FAQ",
                retrieved_evidence=(candidate,),
            ),
            KnowledgeDecision(
                decision="ANSWER",
                response="The prior guidance says the system may be eligible for maintenance review.",
                evidence_ids=(candidate.evidence_id,),
                route="FAQ",
            ),
        ],
        intakes=[
            KnowledgeIntakeDecision(
                route="FAQ",
                sufficient=True,
                retrieval_queries=("general system maintenance guidance",),
            )
        ],
    )
    store = InMemoryKnowledgeSessionStore()
    orchestrator = KnowledgeOrchestrator(retriever, engine, store)

    first = orchestrator.handle("session-post-rag", "Tell me about maintaining this system.")
    state = store.get("session-post-rag")
    second = orchestrator.handle("session-post-rag", "Focus on eligibility.")

    assert first.decision == "CLARIFY"
    assert state is not None
    assert state.post_rag_clarification_pending is True
    assert state.retrieved_evidence[0]["evidence_id"] == candidate.evidence_id
    assert second.decision == "ANSWER"
    assert retriever.questions == ["general system maintenance guidance"]
    assert engine.intake_calls == [("Tell me about maintaining this system.", 0)]
    assert engine.calls == [
        ("Tell me about maintaining this system.", 0),
        ("Tell me about maintaining this system.\nCustomer clarification: Focus on eligibility.", 1),
    ]
    assert store.get("session-post-rag") is None


def test_post_rag_agent_clarification_uses_agent_synthesis_without_retrieval() -> None:
    candidate = _candidate("kb-post-rag-agent")

    class FakeAgent:
        def __init__(self) -> None:
            self.initial_calls: list[tuple[str, int]] = []
            self.post_rag_calls: list[tuple[str, int, list[str]]] = []

        def decide(self, question: str, *, clarification_count: int, runtime_session_id: str = ""):
            self.initial_calls.append((question, clarification_count))
            return KnowledgeDecision(
                decision="CLARIFY",
                clarification_question="Which part should I explain?",
                evidence_ids=(candidate.evidence_id,),
                route="FAQ",
                retrieved_evidence=(candidate,),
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
        ):
            self.post_rag_calls.append((question, clarification_count, [item.text for item in candidates]))
            return KnowledgeDecision(
                decision="ANSWER",
                response="The answer is supported by the prior evidence.",
                evidence_ids=(candidate.evidence_id,),
                route=route,
                retrieval_queries=retrieval_queries,
            )

    retriever = _FakeRetriever([candidate])
    agent = FakeAgent()
    orchestrator = KnowledgeOrchestrator(
        retriever,
        _SequenceEngine([]),
        InMemoryKnowledgeSessionStore(),
        agent_engine=agent,
        mode_resolver=lambda: "agent",
    )

    first = orchestrator.handle("session-post-rag-agent", "Tell me about this system.")
    second = orchestrator.handle("session-post-rag-agent", "Focus on the prior answer.")

    assert first.decision == "CLARIFY"
    assert second.decision == "ANSWER"
    assert retriever.questions == []
    assert agent.initial_calls == [("Tell me about this system.", 0)]
    assert agent.post_rag_calls == [
        (
            "Tell me about this system.\nCustomer clarification: Focus on the prior answer.",
            1,
            [candidate.text],
        )
    ]


def test_compound_overlap_decomposes_into_multiple_rag_requests() -> None:
    first = _candidate("kb-hvac-troubleshooting")
    second = _candidate("kb-hvac-coverage")
    retriever = _FakeRetriever([first])
    retriever.candidates = [first]
    engine = _SequenceEngine(
        [
            KnowledgeDecision(
                decision="ANSWER_WITH_CASE_OFFER",
                response="You can safely check the thermostat and breaker. HVAC repair may be eligible for review.",
                evidence_ids=(first.evidence_id, second.evidence_id),
                case_description="The resident reports that the air conditioner is not cooling.",
                category="hvac",
                severity="high",
            )
        ],
        intakes=[
            KnowledgeIntakeDecision(
                route="OVERLAP",
                sufficient=True,
                normalized_request="The air conditioner is not cooling.",
                retrieval_queries=(
                    "safe checks for an air conditioner that is not cooling",
                    "whether air conditioner repair is covered",
                    "typical HVAC repair timing",
                ),
            )
        ],
    )

    class MultiQueryRetriever(_FakeRetriever):
        def retrieve(self, question: str) -> list[KnowledgeCandidate]:
            self.questions.append(question)
            if "covered" in question:
                return [second]
            return [first]

    retriever = MultiQueryRetriever([first])
    response = KnowledgeOrchestrator(retriever, engine, InMemoryKnowledgeSessionStore()).handle(
        "session-compound",
        "My air conditioner is not cooling, what can I safely check, is repair covered, and how long does it take?",
    )

    assert response.decision == "ANSWER_WITH_CASE_OFFER"
    assert response.case_confirmation_required is True
    assert len(retriever.questions) == 3
    assert retriever.questions[0].startswith("safe checks")
    assert retriever.questions[1] == "whether air conditioner repair is covered"
    assert retriever.questions[2] == "typical HVAC repair timing"
    assert response.evidence_ids == (first.evidence_id, second.evidence_id)


def test_overlap_synthesis_failure_escalates_without_inventing_case_intent() -> None:
    candidate = _candidate()

    class FailingSynthesisEngine(_SequenceEngine):
        def decide(self, *args, **kwargs):
            raise KnowledgeAgentError("temporary model failure")

    engine = FailingSynthesisEngine(
        [],
        intakes=[
            KnowledgeIntakeDecision(
                route="OVERLAP",
                sufficient=True,
                normalized_request="Air conditioner not cooling",
                retrieval_queries=("safe HVAC checks",),
            )
        ],
    )
    store = InMemoryKnowledgeSessionStore()
    orchestrator = KnowledgeOrchestrator(_FakeRetriever([candidate]), engine, store)

    response = orchestrator.handle("session-model-fallback", "My air conditioner is not cooling.")

    assert response.decision == "ESCALATE"
    assert response.case_confirmation_required is False
    assert store.get("session-model-fallback") is None


def test_case_offer_is_appended_once_when_model_includes_it() -> None:
    candidate = _candidate()
    engine = _SequenceEngine(
        [
            KnowledgeDecision(
                decision="ANSWER_WITH_CASE_OFFER",
                response=f"Grounded answer. {CASE_OFFER_PROMPT}",
                evidence_ids=(candidate.evidence_id,),
                case_description="The resident reports an HVAC issue.",
            )
        ],
        intakes=[
            KnowledgeIntakeDecision(
                route="OVERLAP",
                sufficient=True,
                normalized_request="The resident reports an HVAC issue.",
                retrieval_queries=("HVAC repair coverage",),
            )
        ],
    )
    response = KnowledgeOrchestrator(
        _FakeRetriever([candidate]), engine, InMemoryKnowledgeSessionStore()
    ).handle("session-offer", "Can you explain this HVAC issue and help me report it?")

    assert response.message.count(CASE_OFFER_PROMPT) == 1


def test_overlap_answer_respects_the_llm_decision() -> None:
    candidate = _candidate()
    engine = _SequenceEngine(
        [
            KnowledgeDecision(
                decision="ANSWER",
                response="Grounded answer.",
                evidence_ids=(candidate.evidence_id,),
            )
        ],
        intakes=[
            KnowledgeIntakeDecision(
                route="OVERLAP",
                sufficient=True,
                normalized_request="The resident reports an HVAC issue.",
                retrieval_queries=("HVAC repair coverage",),
            )
        ],
    )
    response = KnowledgeOrchestrator(
        _FakeRetriever([candidate]), engine, InMemoryKnowledgeSessionStore()
    ).handle("session-overlap-policy", "Can you explain this HVAC issue and help me report it?")

    assert response.decision == "ANSWER"
    assert response.case_confirmation_required is False
    assert CASE_OFFER_PROMPT not in response.message


def test_overlap_synthesis_escalation_respects_the_llm_decision() -> None:
    engine = _SequenceEngine(
        [
            KnowledgeDecision(
                decision="ESCALATE",
                response="I could not ground the coverage answer.",
                category="hvac",
                severity="high",
            )
        ],
        intakes=[
            KnowledgeIntakeDecision(
                route="OVERLAP",
                sufficient=True,
                normalized_request="The resident reports an HVAC repair issue.",
                retrieval_queries=("HVAC repair coverage",),
            )
        ],
    )
    orchestrator = KnowledgeOrchestrator(
        _FakeRetriever([]), engine, InMemoryKnowledgeSessionStore()
    )

    response = orchestrator.handle("session-overlap-escalation", "My air conditioner is not cooling.")

    assert response.decision == "ESCALATE"
    assert response.case_confirmation_required is False


def test_confirmation_parser_requires_unambiguous_short_answer() -> None:
    assert parse_case_confirmation("Yes!") is True
    assert parse_case_confirmation("no thanks") is False
    assert parse_case_confirmation("I want information first") is None


def test_spoken_response_preserves_multipart_answer_content() -> None:
    response = compact_spoken_response(
        "First, turn off the system and replace the filter. "
        "Next, protect the outdoor unit from snow and debris. "
        "Have a technician inspect it before restarting in spring."
    )

    assert response == (
        "First, turn off the system and replace the filter. Next, protect the outdoor unit from snow and debris. "
        "Have a technician inspect it before restarting in spring."
    )
    assert len(response) < 900


def test_invalid_case_confirmation_uses_short_yes_no_prompt() -> None:
    engine = _SequenceEngine(
        [],
        intakes=[
            KnowledgeIntakeDecision(
                route="CASE",
                sufficient=True,
                normalized_request="Please send someone to repair the heater.",
            )
        ],
    )
    orchestrator = KnowledgeOrchestrator(
        _FakeRetriever([]), engine, InMemoryKnowledgeSessionStore()
    )

    orchestrator.handle("session-short-confirm", "Please send someone to repair the heater.")
    response = orchestrator.handle("session-short-confirm", "maybe")

    assert response.message == "Please say yes or no."

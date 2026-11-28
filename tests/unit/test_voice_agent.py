from __future__ import annotations

import pytest

from integrations import voice_agent


class _FakeProfiles:
    def __init__(self) -> None:
        self.search_calls: list[dict[str, object]] = []
        self.create_calls: list[dict[str, object]] = []

    def search_profiles(self, **kwargs):
        self.search_calls.append(kwargs)
        return {"Items": []}

    def create_profile(self, **kwargs):
        self.create_calls.append(kwargs)
        return {"ProfileId": "profile-voice-001"}


class _FakeCases:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.search_calls: list[dict[str, object]] = []
        self.related_search_calls: list[dict[str, object]] = []
        self.related_calls: list[dict[str, object]] = []

    def search_cases(self, **kwargs):
        self.search_calls.append(kwargs)
        return {"cases": []}

    def create_case(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "caseId": "case-voice-001",
            "caseArn": "arn:aws:cases:us-east-1:123456789012:case/case-voice-001",
        }

    def search_related_items(self, **kwargs):
        self.related_search_calls.append(kwargs)
        return {
            "relatedItems": [
                {
                    "type": "Contact",
                    "content": {"contact": {"contactArn": item["content"]["contact"]["contactArn"]}},
                }
                for item in self.related_calls
            ]
        }

    def create_related_item(self, **kwargs):
        self.related_calls.append(kwargs)
        return {"relatedItemId": "contact-link-001"}


class _FakeExistingCases:
    def __init__(self) -> None:
        self.search_calls: list[dict[str, object]] = []
        self.related_search_calls: list[dict[str, object]] = []
        self.comment_calls: list[dict[str, object]] = []

    def search_cases(self, **kwargs):
        self.search_calls.append(kwargs)
        return {
            "cases": [
                {
                    "caseId": "case-existing-001",
                    "fields": [
                        {"id": "field-resident", "value": {"stringValue": "resident-001"}},
                        {"id": "field-work-order", "value": {"stringValue": "wo-existing-001"}},
                        {"id": "field-status", "value": {"stringValue": "scheduled"}},
                        {
                            "id": "field-scheduled",
                            "value": {"stringValue": "2026-11-27T10:00:00-05:00"},
                        },
                    ],
                }
            ]
        }

    def search_related_items(self, **kwargs):
        self.related_search_calls.append(kwargs)
        return {"relatedItems": []}

    def create_related_item(self, **kwargs):
        self.comment_calls.append(kwargs)
        return {"relatedItemId": "comment-001"}


class _EventuallyConsistentCases(_FakeExistingCases):
    def search_cases(self, **kwargs):
        self.search_calls.append(kwargs)
        if len(self.search_calls) == 1:
            return {"cases": []}
        return super().search_cases(**kwargs)


class _FakeCaseLifecycle(_FakeCases):
    def __init__(self) -> None:
        super().__init__()
        self.case_summaries: list[dict[str, object]] = []
        self.comment_calls: list[dict[str, object]] = []

    def search_cases(self, **kwargs):
        self.search_calls.append(kwargs)
        return {"cases": list(self.case_summaries)}

    def create_case(self, **kwargs):
        response = super().create_case(**kwargs)
        self.case_summaries.append(
            {"caseId": response["caseId"], "fields": list(kwargs["fields"])}
        )
        return response

    def create_related_item(self, **kwargs):
        self.comment_calls.append(kwargs)
        return {"relatedItemId": "comment-lifecycle-001"}


def test_connect_preflight_selects_nova_sonic_without_case_lookup(monkeypatch) -> None:
    monkeypatch.setattr(voice_agent, "resolve_conversation_mode", lambda: "connect_nova_sonic")

    def unexpected_resident_lookup(_phone):
        raise AssertionError("Nova Sonic routing must not perform the Lex preflight lookup")

    monkeypatch.setattr(voice_agent, "_resident_context", unexpected_resident_lookup)

    response = voice_agent._connect_preflight(
        {
            "Details": {
                "ContactData": {
                    "CustomerEndpoint": {"Address": "+19195550111"},
                }
            }
        }
    )

    assert response["conversationMode"] == "connect_nova_sonic"
    assert response["hasScheduledService"] == "false"


def test_connect_agent_case_action_creates_and_correlates_case(monkeypatch) -> None:
    for name, value in {
        "HORIZON_PROFILES_DOMAIN_NAME": "horizon-dev-profiles",
        "AWS_ACCOUNT_ID": "123456789012",
        "AWS_REGION": "us-east-1",
        "HORIZON_ENVIRONMENT": "dev",
        "HORIZON_CONNECT_INSTANCE_ID": "instance-voice",
        "HORIZON_CASES_DOMAIN_ID": "domain-voice",
        "HORIZON_MAINTENANCE_TEMPLATE_ID": "template-maintenance",
        "HORIZON_CASE_RESIDENT_ID_FIELD_ID": "field-resident",
        "HORIZON_CASE_WORK_ORDER_ID_FIELD_ID": "field-work-order",
        "HORIZON_CASE_WORK_ORDER_STATUS_FIELD_ID": "field-status",
        "HORIZON_CASE_SCHEDULED_FOR_FIELD_ID": "field-scheduled",
        "HORIZON_CASE_ISSUE_CATEGORY_FIELD_ID": "field-category",
        "HORIZON_CASE_ISSUE_DESCRIPTION_FIELD_ID": "field-description",
        "HORIZON_CASE_URGENCY_FIELD_ID": "field-urgency",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(voice_agent.time, "sleep", lambda _: None)
    resident = {
        "resident_id": "resident-001",
        "first_name": "Maya",
        "last_name": "Chen",
        "email": "maya.chen@example.synthetic",
        "phone": "+19195550111",
        "property_id": "property-lakeview",
        "unit_id": "unit-001",
    }
    monkeypatch.setattr(voice_agent, "_resident_context", lambda phone: (resident, False))
    cases = _FakeCases()
    profiles = _FakeProfiles()

    def client(service: str):
        return cases if service == "connectcases" else profiles

    monkeypatch.setattr(voice_agent.boto3, "client", client)
    response = voice_agent.handler(
        {
            "Details": {
                "ContactData": {
                    "ContactId": "contact-agent-case-001",
                    "CustomerEndpoint": {"Address": "+1 (919) 555-0111"},
                },
                "Parameters": {
                    "caseAction": "create",
                    "caseDescription": "The air conditioner is not cooling",
                    "caseCategory": "hvac",
                    "caseSeverity": "normal",
                    "caseSummary": "a cooling problem",
                },
            }
        },
        None,
    )

    assert response["caseCreated"] == "true"
    assert response["caseAction"] == "created"
    assert response["caseId"] == "case-voice-001"
    assert "cooling problem" in response["caseConfirmationMessage"]
    assert len(cases.calls) == 1
    assert cases.related_calls[0]["type"] == "Contact"
    assert cases.related_calls[0]["content"]["contact"]["contactArn"].endswith(
        "/contact/contact-agent-case-001"
    )


def test_voice_fulfillment_creates_work_order_and_case(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_PROFILES_DOMAIN_NAME", "horizon-dev-profiles")
    monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("HORIZON_CASES_DOMAIN_ID", "domain-voice")
    monkeypatch.setenv("HORIZON_MAINTENANCE_TEMPLATE_ID", "template-maintenance")
    monkeypatch.setenv("HORIZON_CASE_ISSUE_CATEGORY_FIELD_ID", "field-category")
    monkeypatch.setenv("HORIZON_CASE_ISSUE_DESCRIPTION_FIELD_ID", "field-description")
    monkeypatch.setenv("HORIZON_CASE_URGENCY_FIELD_ID", "field-urgency")
    monkeypatch.setenv("HORIZON_CASE_RESIDENT_ID_FIELD_ID", "field-resident")
    monkeypatch.setenv("HORIZON_CASE_PROPERTY_ID_FIELD_ID", "field-property")
    monkeypatch.setenv("HORIZON_CASE_UNIT_ID_FIELD_ID", "field-unit")
    monkeypatch.setenv("HORIZON_CASE_WORK_ORDER_ID_FIELD_ID", "field-work-order")
    monkeypatch.setenv("HORIZON_CASE_WORK_ORDER_STATUS_FIELD_ID", "field-status")
    monkeypatch.setenv("HORIZON_CASE_SCHEDULED_FOR_FIELD_ID", "field-scheduled")
    monkeypatch.setenv("HORIZON_CASE_TECHNICIAN_FIELD_ID", "field-technician")
    monkeypatch.setenv("HORIZON_CASE_ACCESS_CLASS_FIELD_ID", "field-access")

    resident = {
        "resident_id": "resident-001",
        "first_name": "Maya",
        "last_name": "Chen",
        "email": "maya.chen@example.synthetic",
        "property_id": "property-lakeview",
        "unit_id": "unit-001",
    }
    monkeypatch.setattr(voice_agent, "_resident_context", lambda phone: (resident, False))
    monkeypatch.setattr(
        voice_agent,
        "_agentcore_maintenance_review",
        lambda *args, **kwargs: {
            "in_scope": True,
            "intent": "new_maintenance",
            "category": "hvac",
            "severity": "high",
            "confidence": 0.98,
            "summary": "a cooling system failure",
        },
    )

    cases = _FakeCases()
    profiles = _FakeProfiles()
    response = voice_agent._fulfill(
        {
            "invocationSource": "FulfillmentCodeHook",
            "sessionId": "session-voice-001",
            "inputTranscript": "The air conditioner is not working",
            "sessionState": {
                "sessionAttributes": {"phoneNumber": "+1 (919) 555-0111", "contactId": "contact-001"},
                "intent": {
                    "name": "HorizonRequestIntent",
                    "slots": {
                        "IssueDescription": {
                            "value": {"interpretedValue": "The air conditioner is not working"}
                        },
                        "MaintenanceCategory": None,
                        "Urgency": None,
                    },
                },
            },
        },
        cases_client=cases,
        profiles_client=profiles,
    )

    assert response["sessionState"]["intent"]["state"] == "Fulfilled"
    assert "case-voice-001" not in response["messages"][0]["content"]
    assert "work order" not in response["messages"][0]["content"].lower()
    assert "a cooling system failure" in response["messages"][0]["content"]
    assert "The air conditioner is not working" not in response["messages"][0]["content"]
    assert "+1 919-555-0111" in response["messages"][0]["content"]
    assert profiles.create_calls[0]["PhoneNumber"] == "+19195550111"
    assert profiles.search_calls[0]["KeyName"] == "_phone"
    assert cases.calls[0]["templateId"] == "template-maintenance"
    assert cases.calls[0]["tags"]["horizon:case-type"] == "maintenance"
    fields = {item["id"]: item["value"]["stringValue"] for item in cases.calls[0]["fields"]}
    assert fields["field-category"] == "maintenance"
    assert fields["field-urgency"] == "high"
    assert fields["field-work-order"].startswith("wo-")
    assert fields["field-status"] == "scheduled"
    assert fields["field-scheduled"]
    assert fields["field-technician"] == "unassigned"
    assert response["sessionState"]["sessionAttributes"]["workOrderId"] == fields["field-work-order"]
    assert fields["customer_id"] == "arn:aws:profile:us-east-1:123456789012:domains/horizon-dev-profiles/profiles/profile-voice-001"


def test_unknown_callback_number_creates_a_new_case_history(monkeypatch) -> None:
    for name, value in {
        "HORIZON_PROFILES_DOMAIN_NAME": "horizon-dev-profiles",
        "AWS_ACCOUNT_ID": "123456789012",
        "AWS_REGION": "us-east-1",
        "HORIZON_CASES_DOMAIN_ID": "domain-voice",
        "HORIZON_MAINTENANCE_TEMPLATE_ID": "template-maintenance",
        "HORIZON_CASE_RESIDENT_ID_FIELD_ID": "field-resident",
        "HORIZON_CASE_WORK_ORDER_ID_FIELD_ID": "field-work-order",
        "HORIZON_CASE_WORK_ORDER_STATUS_FIELD_ID": "field-status",
        "HORIZON_CASE_CALLBACK_PHONE_FIELD_ID": "field-callback-phone",
    }.items():
        monkeypatch.setenv(name, value)
    resident = {
        "resident_id": "resident-001",
        "phone": "+19195550111",
        "first_name": "Maya",
        "last_name": "Chen",
        "property_id": "property-lakeview",
        "unit_id": "unit-001",
    }
    monkeypatch.setattr(voice_agent, "_resident_context", lambda phone: (resident, False))
    monkeypatch.setattr(
        voice_agent,
        "_agentcore_maintenance_review",
        lambda *args, **kwargs: {
            "in_scope": True,
            "intent": "new_maintenance",
            "category": "plumbing",
            "severity": "normal",
            "confidence": 0.98,
            "summary": "a clogged sink",
        },
    )
    cases = _FakeCaseLifecycle()
    event = {
        "invocationSource": "FulfillmentCodeHook",
        "sessionId": "session-unknown-callback-001",
        "inputTranscript": "The sink is clogged",
        "sessionState": {
            "sessionAttributes": {
                "phoneNumber": "+19195550111",
                "returningCallerPrompted": "true",
            },
            "intent": {
                "name": "HorizonRequestIntent",
                "slots": {
                    "IssueDescription": {"value": {"interpretedValue": "The sink is clogged"}},
                    "CallbackNumberChoice": {"value": {"interpretedValue": "another number"}},
                    "CallbackNumber": {"value": {"interpretedValue": "+19195550222"}},
                },
            },
        },
    }
    response = voice_agent._fulfill(
        event,
        cases_client=cases,
        profiles_client=_FakeProfiles(),
    )
    retry = voice_agent._fulfill(
        event,
        cases_client=cases,
        profiles_client=_FakeProfiles(),
    )

    assert response["sessionState"]["intent"]["state"] == "Fulfilled"
    assert "created a maintenance case" in response["messages"][0]["content"]
    assert retry["sessionState"]["intent"]["state"] == "Fulfilled"
    assert "already recorded" in retry["messages"][0]["content"]
    assert len(cases.search_calls) == 5
    assert len(cases.calls) == 1
    fields = {item["id"]: item["value"]["stringValue"] for item in cases.calls[0]["fields"]}
    assert fields["field-callback-phone"] == "+19195550222"


def test_voice_agent_normalizes_categories_and_severity() -> None:
    assert voice_agent._category("The heater is broken", "") == "hvac"
    assert voice_agent._category("The sink is leaking", "") == "plumbing"
    assert voice_agent._severity("There is an active water leak", "") == "emergency"
    assert voice_agent._severity("The refrigerator is not working", "") == "high"


def test_voice_agent_uses_demo_phone_for_text_test_without_a_phone() -> None:
    assert voice_agent._caller_phone({"phoneNumber": "chat-test"}) == voice_agent.DEFAULT_DEMO_PHONE
    assert voice_agent._caller_phone({}) == voice_agent.DEFAULT_DEMO_PHONE
    assert voice_agent._display_phone("+19195550111") == "+1 919-555-0111"


def test_callback_choice_required_does_not_silently_select_inbound_number() -> None:
    callback_phone, choice = voice_agent._callback_phone(
        {
            "sessionState": {
                "sessionAttributes": {
                    "phoneNumber": "+19195550111",
                    "callbackChoiceRequired": "true",
                },
                "intent": {"slots": {}},
            }
        }
    )

    assert callback_phone is None
    assert choice == "unknown"


def test_affirmative_callback_choice_selects_inbound_number() -> None:
    callback_phone, choice = voice_agent._callback_phone(
        {
            "sessionState": {
                "sessionAttributes": {
                    "phoneNumber": "+19195550111",
                    "callbackChoiceRequired": "true",
                },
                "intent": {"slots": {"CallbackNumberChoice": {"value": {"interpretedValue": "yes"}}}},
            }
        }
    )

    assert callback_phone == "+19195550111"
    assert choice == "called_from"


def test_voice_agent_accepts_an_unrecognized_phone_as_demo_callback_data(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_PROPERTY_API_URL", "https://property.example.invalid")
    resident = {
        "resident_id": "resident-003",
        "first_name": "Sam",
        "last_name": "Rivera",
        "property_id": "property-riverbend",
        "unit_id": "unit-003",
    }

    def fake_http_json(method, url, **kwargs):
        if "/by-phone/" in url:
            return {"residents": []}
        assert url.endswith("/residents/resident-003")
        return {"resident": resident}

    monkeypatch.setattr(voice_agent, "_http_json", fake_http_json)

    result, used_demo_fallback = voice_agent._resident_context("+19195550999")

    assert result == resident
    assert used_demo_fallback is True


def test_case_contact_link_is_native_and_idempotent(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_CASES_DOMAIN_ID", "domain-voice")
    monkeypatch.setenv("HORIZON_CONNECT_INSTANCE_ID", "instance-001")
    monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    cases = _FakeCases()

    voice_agent._ensure_case_contact(
        "case-voice-001",
        "contact-001",
        cases_client=cases,
    )
    voice_agent._ensure_case_contact(
        "case-voice-001",
        "contact-001",
        cases_client=cases,
    )

    assert len(cases.related_calls) == 1
    assert cases.related_search_calls == [
        {"domainId": "domain-voice", "caseId": "case-voice-001"},
        {"domainId": "domain-voice", "caseId": "case-voice-001"},
    ]
    assert cases.related_calls[0]["type"] == "Contact"
    assert cases.related_calls[0]["content"] == {
        "contact": {
            "contactArn": "arn:aws:connect:us-east-1:123456789012:instance/instance-001/contact/contact-001",
        }
    }


def test_direct_lex_case_write_skips_missing_connect_contact(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "dev")
    cases = _FakeCases()

    voice_agent._ensure_case_contact(
        "case-voice-direct-lex",
        "",
        cases_client=cases,
    )

    assert cases.related_calls == []
    assert cases.related_search_calls == []


def test_agentcore_summary_is_paraphrased_and_safe() -> None:
    assert voice_agent._clean_agentcore_summary(
        "Summary: a cooling system failure.",
        "My air conditioner is not working",
    ) == "a cooling system failure"
    assert voice_agent._clean_agentcore_summary(
        "Your issue is **a broken air conditioner**",
        "My air conditioner is not working",
    ) == "a broken air conditioner"
    assert voice_agent._clean_agentcore_summary(
        "My air conditioner is not working",
        "My air conditioner is not working",
    ) == ""
    assert voice_agent._clean_agentcore_summary(
        "a cooling system failure for case 123",
        "My air conditioner is not working",
    ) == ""


def test_agentcore_review_rejects_out_of_scope_model_result() -> None:
    result = voice_agent._parse_agentcore_review(
        '{"in_scope":false,"intent":"out_of_scope","category":"out_of_scope",'
        '"severity":"normal","confidence":0.99,"summary":""}',
        "mathematics scope",
    )
    assert result["in_scope"] is False
    assert result["intent"] == "out_of_scope"
    assert result["category"] == "out_of_scope"


def test_scope_guardrail_elicits_intent_twice_then_escalates() -> None:
    event = {
        "sessionState": {
            "sessionAttributes": {},
            "intent": {
                "name": "HorizonRequestIntent",
                "slots": {"IssueDescription": {"value": {"interpretedValue": "mathematics scope"}}},
            },
        }
    }
    first = voice_agent._scope_retry_response(event, 1)
    assert first["sessionState"]["dialogAction"] == {"type": "ElicitIntent"}
    assert first["sessionState"]["sessionAttributes"]["maintenanceScopeAttempts"] == "1"
    third = voice_agent._scope_retry_response(event, 3)
    assert third["sessionState"]["intent"]["state"] == "Failed"
    assert third["sessionState"]["sessionAttributes"]["escalateToCsr"] == "true"


def test_fallback_intent_uses_llm_guardrail_prompt_before_escalation() -> None:
    event = {
        "sessionState": {
            "sessionAttributes": {},
            "intent": {"name": "FallbackIntent", "slots": {}},
        }
    }
    response = voice_agent._scope_retry_response(event, 1)
    assert response["sessionState"]["dialogAction"] == {"type": "ElicitIntent"}
    assert response["messages"][0]["content"] == "Sorry, I didn't catch that. What type of home repair do you need?"


def test_empty_fallback_intent_uses_scope_guardrail() -> None:
    response = voice_agent.handler(
        {
            "invocationSource": "FulfillmentCodeHook",
            "sessionId": "fallback-empty-001",
            "sessionState": {
                "sessionAttributes": {},
                "intent": {"name": "FallbackIntent", "slots": {}},
            },
        },
        None,
    )

    assert response["sessionState"]["dialogAction"] == {"type": "ElicitIntent"}
    assert response["sessionState"]["sessionAttributes"]["maintenanceScopeAttempts"] == "1"


def test_scheduled_service_question_returns_case_status(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_CASES_DOMAIN_ID", "domain-voice")
    monkeypatch.setenv("HORIZON_CASE_RESIDENT_ID_FIELD_ID", "field-resident")
    monkeypatch.setenv("HORIZON_CASE_WORK_ORDER_ID_FIELD_ID", "field-work-order")
    monkeypatch.setenv("HORIZON_CASE_WORK_ORDER_STATUS_FIELD_ID", "field-status")
    monkeypatch.setenv("HORIZON_CASE_SCHEDULED_FOR_FIELD_ID", "field-scheduled")
    resident = {"resident_id": "resident-001", "phone": "+19195550111"}
    monkeypatch.setattr(voice_agent, "_resident_context", lambda phone: (resident, False))
    monkeypatch.setattr(
        voice_agent,
        "_agentcore_maintenance_review",
        lambda *args, **kwargs: {
            "in_scope": True,
            "intent": "scheduled_service_question",
            "category": "general",
            "severity": "normal",
            "confidence": 0.96,
            "summary": "",
        },
    )

    response = voice_agent._fulfill(
        {
            "invocationSource": "FulfillmentCodeHook",
            "sessionId": "scheduled-question-001",
            "inputTranscript": "When will the technician arrive?",
            "sessionState": {
                "sessionAttributes": {
                    "phoneNumber": "+19195550111",
                    "returningCallerPrompted": "true",
                },
                "intent": {
                    "name": "HorizonRequestIntent",
                    "slots": {"IssueDescription": {"value": {"interpretedValue": "When will the technician arrive?"}}},
                },
            },
        },
        cases_client=_FakeExistingCases(),
        profiles_client=_FakeProfiles(),
    )

    assert response["sessionState"]["intent"]["state"] == "Fulfilled"
    assert "Friday, November 27 at 10 AM" in response["messages"][0]["content"]
    assert "technician has not been assigned" in response["messages"][0]["content"]


def test_active_work_order_retries_eventual_case_visibility(monkeypatch) -> None:
    for name, value in {
        "HORIZON_CASES_DOMAIN_ID": "domain-voice",
        "HORIZON_CASE_RESIDENT_ID_FIELD_ID": "field-resident",
        "HORIZON_CASE_WORK_ORDER_ID_FIELD_ID": "field-work-order",
        "HORIZON_CASE_WORK_ORDER_STATUS_FIELD_ID": "field-status",
        "HORIZON_CASE_SCHEDULED_FOR_FIELD_ID": "field-scheduled",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(voice_agent.time, "sleep", lambda _: None)

    result = voice_agent._active_work_order("resident-001", _EventuallyConsistentCases())

    assert result is not None
    assert result["case_id"] == "case-existing-001"


def test_scheduled_service_time_uses_work_order_schedule() -> None:
    assert voice_agent._scheduled_service_time(
        {"scheduled_for": "2026-11-27T10:00:00-05:00"}
    ) == "Friday, November 27 at 10 AM"


def test_returning_caller_adds_new_issue_to_existing_case(monkeypatch) -> None:
    monkeypatch.setenv("HORIZON_PROFILES_DOMAIN_NAME", "horizon-dev-profiles")
    monkeypatch.setenv("HORIZON_CASES_DOMAIN_ID", "domain-voice")
    monkeypatch.setenv("HORIZON_CASE_RESIDENT_ID_FIELD_ID", "field-resident")
    monkeypatch.setenv("HORIZON_CASE_WORK_ORDER_ID_FIELD_ID", "field-work-order")
    monkeypatch.setenv("HORIZON_CASE_WORK_ORDER_STATUS_FIELD_ID", "field-status")
    monkeypatch.setenv("HORIZON_CASE_SCHEDULED_FOR_FIELD_ID", "field-scheduled")
    resident = {"resident_id": "resident-001", "property_id": "property-lakeview", "unit_id": "unit-001"}
    monkeypatch.setattr(voice_agent, "_resident_context", lambda phone: (resident, False))
    monkeypatch.setattr(
        voice_agent,
        "_agentcore_maintenance_review",
        lambda *args, **kwargs: {
            "in_scope": True,
            "intent": "additional_maintenance",
            "category": "plumbing",
            "severity": "normal",
            "confidence": 0.96,
            "summary": "a clogged sink",
        },
    )
    cases = _FakeExistingCases()
    response = voice_agent._fulfill(
        {
            "invocationSource": "FulfillmentCodeHook",
            "sessionId": "session-returning-001",
            "sessionState": {
                "sessionAttributes": {
                    "phoneNumber": "+19195550111",
                    "returningCallerPrompted": "true",
                },
                "intent": {
                    "name": "HorizonRequestIntent",
                    "slots": {"IssueDescription": {"value": {"interpretedValue": "The sink is clogged"}}},
                },
            },
        },
        cases_client=cases,
        profiles_client=_FakeProfiles(),
    )
    assert response["sessionState"]["intent"]["state"] == "Fulfilled"
    assert "existing maintenance case" in response["messages"][0]["content"]
    assert cases.search_calls[0]["filter"]["field"]["equalTo"]["value"] == {"stringValue": "resident-001"}
    assert {field["id"] for field in cases.search_calls[0]["fields"]} >= {
        "field-resident",
        "field-work-order",
        "field-status",
        "field-scheduled",
    }
    assert cases.comment_calls[0]["caseId"] == "case-existing-001"


def test_case_managed_work_order_is_retrieved_on_callback(monkeypatch) -> None:
    for name, value in {
        "HORIZON_PROFILES_DOMAIN_NAME": "horizon-dev-profiles",
        "AWS_ACCOUNT_ID": "123456789012",
        "AWS_REGION": "us-east-1",
        "HORIZON_CASES_DOMAIN_ID": "domain-voice",
        "HORIZON_MAINTENANCE_TEMPLATE_ID": "template-maintenance",
        "HORIZON_CASE_RESIDENT_ID_FIELD_ID": "field-resident",
        "HORIZON_CASE_WORK_ORDER_ID_FIELD_ID": "field-work-order",
        "HORIZON_CASE_WORK_ORDER_STATUS_FIELD_ID": "field-status",
        "HORIZON_CASE_SCHEDULED_FOR_FIELD_ID": "field-scheduled",
        "HORIZON_CASE_TECHNICIAN_FIELD_ID": "field-technician",
        "HORIZON_CASE_ISSUE_CATEGORY_FIELD_ID": "field-category",
        "HORIZON_CASE_ISSUE_DESCRIPTION_FIELD_ID": "field-description",
        "HORIZON_CASE_URGENCY_FIELD_ID": "field-urgency",
        "HORIZON_CASE_ACCESS_CLASS_FIELD_ID": "field-access",
    }.items():
        monkeypatch.setenv(name, value)
    resident = {
        "resident_id": "resident-004",
        "first_name": "Avery",
        "last_name": "Patel",
        "property_id": "property-lakeview",
        "unit_id": "unit-004",
    }
    monkeypatch.setattr(voice_agent, "_resident_context", lambda phone: (resident, False))

    def review(description, *args, **kwargs):
        return {
            "in_scope": True,
            "intent": "additional_maintenance" if "sink" in description.lower() else "new_maintenance",
            "category": "plumbing" if "sink" in description.lower() else "appliance",
            "severity": "normal",
            "confidence": 0.98,
            "summary": "a clogged sink" if "sink" in description.lower() else "a refrigerator failure",
        }

    monkeypatch.setattr(voice_agent, "_agentcore_maintenance_review", review)
    cases = _FakeCaseLifecycle()
    profiles = _FakeProfiles()
    first = voice_agent._fulfill(
        {
            "invocationSource": "FulfillmentCodeHook",
            "sessionId": "session-lifecycle-create",
            "inputTranscript": "The refrigerator is broken",
            "sessionState": {
                "sessionAttributes": {"phoneNumber": "+19195550144", "channel": "chat"},
                "intent": {
                    "name": "HorizonRequestIntent",
                    "slots": {"IssueDescription": {"value": {"interpretedValue": "The refrigerator is broken"}}},
                },
            },
        },
        cases_client=cases,
        profiles_client=profiles,
    )
    second = voice_agent._fulfill(
        {
            "invocationSource": "FulfillmentCodeHook",
            "sessionId": "session-lifecycle-callback",
            "inputTranscript": "The bathroom sink is clogged",
            "sessionState": {
                "sessionAttributes": {
                    "phoneNumber": "+19195550144",
                    "channel": "chat",
                    "returningCallerPrompted": "true",
                },
                "intent": {
                    "name": "HorizonRequestIntent",
                    "slots": {"IssueDescription": {"value": {"interpretedValue": "The bathroom sink is clogged"}}},
                },
            },
        },
        cases_client=cases,
        profiles_client=profiles,
    )

    assert first["sessionState"]["intent"]["state"] == "Fulfilled"
    assert second["sessionState"]["intent"]["state"] == "Fulfilled"
    assert "existing maintenance case" in second["messages"][0]["content"]
    assert len(cases.calls) == 1
    assert cases.comment_calls[0]["caseId"] == "case-voice-001"
    assert cases.search_calls[1]["filter"]["field"]["equalTo"]["value"] == {"stringValue": "resident-004"}


def test_agentcore_review_uses_the_deployed_harness(monkeypatch) -> None:
    class _FakeAgentCore:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def invoke_harness(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "stream": iter([
                    {
                        "contentBlockDelta": {
                            "delta": {
                                "text": (
                                    '{"in_scope":true,"intent":"new_maintenance","category":"hvac",'
                                    '"severity":"high","confidence":0.98,"summary":"a cooling system failure"}'
                                )
                            }
                        }
                    },
                ])
            }

    fake = _FakeAgentCore()
    monkeypatch.setenv("HORIZON_AGENTCORE_HARNESS_ARN", "arn:aws:bedrock-agentcore:us-east-1:123:harness/test")
    monkeypatch.setenv(
        "HORIZON_MAINTENANCE_TRIAGE_PROMPT_ARN",
        "arn:aws:bedrock:us-east-1:123456789012:prompt/triage:1",
    )
    monkeypatch.setattr(voice_agent.boto3, "client", lambda service: fake)
    monkeypatch.setattr(
        voice_agent,
        "_MAINTENANCE_PROMPT_RENDERER",
        type(
            "FakePromptRenderer",
            (),
            {
                "render": lambda self, prompt_arn, variables: (
                    "managed maintenance prompt; not a verbatim repeat"
                )
            },
        )(),
    )

    result = voice_agent._agentcore_maintenance_review(
        "My air conditioner is not working",
        "contact-001",
        requested_category="",
        requested_severity="",
        returning_caller=False,
        scheduled_for="",
    )

    assert result["in_scope"] is True
    assert result["category"] == "hvac"
    assert result["summary"] == "a cooling system failure"
    assert fake.calls[0]["maxIterations"] == 1
    prompt = fake.calls[0]["messages"][0]["content"][0]["text"]
    assert "not a verbatim repeat" in prompt


def test_agentcore_review_reconsiders_ambiguous_returning_caller_result(monkeypatch) -> None:
    class _FakeAgentCore:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def invoke_harness(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                result = '{"in_scope":false,"intent":"out_of_scope","category":"out_of_scope","confidence":0}'
            else:
                result = (
                    '{"in_scope":true,"intent":"additional_maintenance","category":"appliance",'
                    '"severity":"normal","confidence":0.95,"summary":"an appliance repair request"}'
                )
            return {
                "stream": iter([
                    {"contentBlockDelta": {"delta": {"text": result}}},
                ])
            }

    fake = _FakeAgentCore()
    monkeypatch.setenv("HORIZON_AGENTCORE_HARNESS_ARN", "arn:aws:bedrock-agentcore:us-east-1:123:harness/test")
    monkeypatch.setenv(
        "HORIZON_MAINTENANCE_TRIAGE_PROMPT_ARN",
        "arn:aws:bedrock:us-east-1:123456789012:prompt/triage:1",
    )
    monkeypatch.setattr(voice_agent.boto3, "client", lambda service: fake)
    monkeypatch.setattr(
        voice_agent,
        "_MAINTENANCE_PROMPT_RENDERER",
        type("FakePromptRenderer", (), {"render": lambda self, prompt_arn, variables: "managed maintenance prompt"})(),
    )

    result = voice_agent._agentcore_maintenance_review(
        "Please send someone to repair my refrigerator.",
        "contact-returning-001",
        requested_category="appliance",
        requested_severity="normal",
        returning_caller=True,
        scheduled_for="Sunday at 11 AM",
    )

    assert result["in_scope"] is True
    assert result["intent"] == "additional_maintenance"
    assert len(fake.calls) == 2
    assert "Reconsider the latest customer utterance" in fake.calls[1]["messages"][0]["content"][0]["text"]


def test_agentcore_runtime_session_id_meets_service_length_contract() -> None:
    value = voice_agent._agentcore_runtime_session_id("contact-001")
    assert len(value) >= 33
    assert value == voice_agent._agentcore_runtime_session_id("contact-001")

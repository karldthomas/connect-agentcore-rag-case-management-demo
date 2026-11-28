from __future__ import annotations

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
                    "type": item["type"],
                    "content": item["content"],
                }
                for item in self.related_calls
            ]
        }

    def create_related_item(self, **kwargs):
        self.related_calls.append(kwargs)
        return {"relatedItemId": "related-001"}


class _FakeExistingCases(_FakeCases):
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


class _EventuallyConsistentCases(_FakeExistingCases):
    def search_cases(self, **kwargs):
        if not self.search_calls:
            self.search_calls.append(kwargs)
            return {"cases": []}
        return super().search_cases(**kwargs)


def _case_env(monkeypatch) -> None:
    for name, value in {
        "HORIZON_PROFILES_DOMAIN_NAME": "horizon-dev-profiles",
        "AWS_ACCOUNT_ID": "123456789012",
        "AWS_REGION": "us-east-1",
        "HORIZON_ENVIRONMENT": "dev",
        "HORIZON_CONNECT_INSTANCE_ID": "instance-voice",
        "HORIZON_CASES_DOMAIN_ID": "domain-voice",
        "HORIZON_MAINTENANCE_TEMPLATE_ID": "template-maintenance",
        "HORIZON_CASE_RESIDENT_ID_FIELD_ID": "field-resident",
        "HORIZON_CASE_PROPERTY_ID_FIELD_ID": "field-property",
        "HORIZON_CASE_UNIT_ID_FIELD_ID": "field-unit",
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


def test_connect_preflight_is_native_and_does_not_select_a_legacy_mode(monkeypatch) -> None:
    def unexpected_resident_lookup(_phone):
        raise AssertionError("native entry must not perform a legacy preflight lookup")

    monkeypatch.setattr(voice_agent, "_resident_context", unexpected_resident_lookup)
    response = voice_agent._connect_preflight(
        {
            "Details": {
                "ContactData": {"CustomerEndpoint": {"Address": "+19195550111"}},
            }
        }
    )

    assert response["hasScheduledService"] == "false"
    assert "conversationMode" not in response


def test_connect_agent_case_action_creates_and_correlates_case(monkeypatch) -> None:
    _case_env(monkeypatch)
    resident = {
        "resident_id": "resident-001",
        "first_name": "Maya",
        "last_name": "Chen",
        "phone": "+19195550111",
        "property_id": "property-lakeview",
        "unit_id": "unit-001",
    }
    monkeypatch.setattr(voice_agent, "_resident_context", lambda phone: (resident, False))
    cases = _FakeCases()
    profiles = _FakeProfiles()
    response = voice_agent._connect_create_maintenance_case(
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
        cases_client=cases,
        profiles_client=profiles,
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


def test_handler_routes_case_action_to_native_writer(monkeypatch) -> None:
    expected = {"caseCreated": "true", "caseAction": "created", "caseId": "case-handler-001"}
    monkeypatch.setattr(voice_agent, "_connect_create_maintenance_case", lambda event: expected)

    response = voice_agent.handler(
        {"Details": {"Parameters": {"caseAction": "create"}}},
        None,
    )

    assert response == expected


def test_connect_case_action_updates_existing_case_with_idempotent_comment(monkeypatch) -> None:
    _case_env(monkeypatch)
    resident = {
        "resident_id": "resident-001",
        "property_id": "property-lakeview",
        "unit_id": "unit-001",
    }
    monkeypatch.setattr(voice_agent, "_resident_context", lambda phone: (resident, False))
    cases = _FakeExistingCases()
    result = voice_agent._connect_create_maintenance_case(
        {
            "Details": {
                "ContactData": {
                    "ContactId": "contact-existing-001",
                    "CustomerEndpoint": {"Address": "+19195550111"},
                },
                "Parameters": {
                    "caseAction": "create",
                    "caseDescription": "The bathroom sink is clogged",
                    "caseCategory": "plumbing",
                    "caseSeverity": "normal",
                },
            }
        },
        cases_client=cases,
        profiles_client=_FakeProfiles(),
    )

    assert result["caseAction"] == "updated"
    assert result["caseId"] == "case-existing-001"
    assert cases.calls == []
    assert cases.related_calls[0]["type"] == "Comment"


def test_non_connect_invocation_is_rejected() -> None:
    response = voice_agent.handler({"invocationSource": "FulfillmentCodeHook"}, None)

    assert response["caseAction"] == "unsupported_invocation"
    assert response["caseNeedsCsr"] == "true"


def test_emergency_case_action_routes_to_csr_before_any_write(monkeypatch) -> None:
    result = voice_agent._connect_create_maintenance_case(
        {
            "Details": {
                "ContactData": {"CustomerEndpoint": {"Address": "+19195550111"}},
                "Parameters": {
                    "caseAction": "create",
                    "caseDescription": "There is a gas odor in the kitchen",
                },
            }
        },
        cases_client=_FakeCases(),
        profiles_client=_FakeProfiles(),
    )

    assert result["caseCreated"] == "false"
    assert result["caseNeedsCsr"] == "true"


def test_case_contact_link_is_native_and_idempotent(monkeypatch) -> None:
    _case_env(monkeypatch)
    cases = _FakeCases()
    voice_agent._ensure_case_contact("case-voice-001", "contact-001", cases_client=cases)
    voice_agent._ensure_case_contact("case-voice-001", "contact-001", cases_client=cases)

    assert len(cases.related_calls) == 1
    assert cases.related_calls[0]["type"] == "Contact"
    assert cases.related_calls[0]["content"] == {
        "contact": {
            "contactArn": "arn:aws:connect:us-east-1:123456789012:instance/instance-voice/contact/contact-001",
        }
    }


def test_category_severity_and_summary_are_normalized() -> None:
    assert voice_agent._category("The heater is broken", "") == "hvac"
    assert voice_agent._category("The sink is leaking", "") == "plumbing"
    assert voice_agent._severity("There is an active water leak", "") == "emergency"
    assert voice_agent._severity("The refrigerator is not working", "") == "high"
    assert voice_agent._clean_agentcore_summary(
        "Summary: a cooling system failure.",
        "My air conditioner is not working",
    ) == "a cooling system failure"
    assert voice_agent._clean_agentcore_summary(
        "a cooling system failure for case 123",
        "My air conditioner is not working",
    ) == ""


def test_active_work_order_retries_eventual_case_visibility(monkeypatch) -> None:
    _case_env(monkeypatch)
    monkeypatch.setattr(voice_agent.time, "sleep", lambda _: None)

    result = voice_agent._active_work_order("resident-001", _EventuallyConsistentCases())

    assert result is not None
    assert result["case_id"] == "case-existing-001"


def test_scheduled_service_time_uses_work_order_schedule() -> None:
    assert voice_agent._scheduled_service_time(
        {"scheduled_for": "2026-11-27T10:00:00-05:00"}
    ) == "Friday, November 27 at 10 AM"

"""Opt-in live Amazon Lex V2 integration tests.

These tests call the deployed Lex V2 alias directly. They deliberately avoid
the Connect WebSocket and contact-flow transport so that Lex fulfillment,
knowledge retrieval, Case confirmation, and Case creation can be exercised in
seconds. A separate, short Connect smoke test is still appropriate when the
transport and contact-flow wiring itself needs verification.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from typing import Any

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

pytestmark = pytest.mark.live

CASE_OFFER_PROMPT = "Would you like me to create a maintenance request for this issue?"
FOLLOW_UP_PROMPT = "Do you have anything else I can help you with?"
CASE_QUESTION = (
    "My air conditioner is not cooling. What can I safely check, is repair covered, "
    "how long does service take, and can someone inspect it if it still fails?"
)
SIMPLE_CASE_QUESTION = "Please send someone to repair my refrigerator."
PREVENTIVE_QUESTION = "How do I maintain my air conditioner in the winter?"


@dataclass(frozen=True)
class LiveLexConfig:
    region: str
    profile: str | None
    bot_id: str
    alias_id: str
    locale_id: str
    timeout_seconds: int


@dataclass(frozen=True)
class LiveTranscript:
    session_id: str
    messages: tuple[tuple[str, str], ...]

    def system_text(self) -> str:
        return "\n".join(text for role, text in self.messages if role == "SYSTEM")

    def customer_text(self) -> str:
        return "\n".join(text for role, text in self.messages if role == "CUSTOMER")


def _live_config() -> LiveLexConfig:
    enabled = os.environ.get("HORIZON_RUN_LIVE_LEX_TESTS", "").casefold() in {
        "1",
        "true",
        "yes",
    }
    if not enabled:
        pytest.skip("set HORIZON_RUN_LIVE_LEX_TESTS=1 to run live Lex tests")

    required = {
        "HORIZON_LIVE_LEX_BOT_ID": os.environ.get("HORIZON_LIVE_LEX_BOT_ID", ""),
        "HORIZON_LIVE_LEX_ALIAS_ID": os.environ.get("HORIZON_LIVE_LEX_ALIAS_ID", ""),
    }
    missing = [name for name, value in required.items() if not value.strip()]
    if missing:
        pytest.fail(f"live Lex tests require: {', '.join(missing)}")

    try:
        timeout_seconds = int(os.environ.get("HORIZON_LIVE_LEX_TIMEOUT_SECONDS", "60"))
    except ValueError as exc:
        pytest.fail("HORIZON_LIVE_LEX_TIMEOUT_SECONDS must be an integer")
        raise AssertionError from exc

    return LiveLexConfig(
        region=os.environ.get("HORIZON_LIVE_AWS_REGION")
        or os.environ.get("AWS_REGION")
        or "us-east-1",
        profile=os.environ.get("HORIZON_LIVE_AWS_PROFILE") or os.environ.get("AWS_PROFILE"),
        bot_id=required["HORIZON_LIVE_LEX_BOT_ID"],
        alias_id=required["HORIZON_LIVE_LEX_ALIAS_ID"],
        locale_id=os.environ.get("HORIZON_LIVE_LEX_LOCALE_ID") or "en_US",
        timeout_seconds=max(10, timeout_seconds),
    )


def _response_messages(response: dict[str, Any]) -> list[str]:
    messages = response.get("messages") or []
    return [
        str(message.get("content") or "").strip()
        for message in messages
        if isinstance(message, dict) and str(message.get("content") or "").strip()
    ]


def _response_state(response: dict[str, Any]) -> tuple[str, str, dict[str, str]]:
    session_state = response.get("sessionState") or {}
    dialog_action = session_state.get("dialogAction") or {}
    intent = session_state.get("intent") or {}
    attributes = session_state.get("sessionAttributes") or {}
    return (
        str(dialog_action.get("type") or ""),
        str(intent.get("state") or ""),
        {str(key): str(value) for key, value in attributes.items()},
    )


def _recognize(
    client: Any,
    config: LiveLexConfig,
    session_id: str,
    text: str,
    *,
    initial: bool,
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "botId": config.bot_id,
        "botAliasId": config.alias_id,
        "localeId": config.locale_id,
        "sessionId": session_id,
        "text": text,
    }
    if initial:
        request["sessionState"] = {
            "sessionAttributes": {
                "channel": "chat",
                "phoneNumber": "+19195550122",
            # Keep the known resident identity but use a synthetic alternate
            # callback number so repeated direct-Lex runs do not follow an
            # already-active Case from an earlier run.
            "callbackNumberChoice": "another_number",
            "callbackPhone": "+19195550999",
            }
        }
    try:
        return client.recognize_text(**request)
    except (BotoCoreError, ClientError) as exc:
        pytest.fail(f"Lex recognize_text failed for {text!r}: {exc}")
        raise AssertionError from exc


def _run_live_lex(
    config: LiveLexConfig,
    question: str,
    *,
    confirm_case: bool,
    confirmation_text: str = "yes",
    follow_up_text: str | None = None,
) -> LiveTranscript:
    session = boto3.Session(profile_name=config.profile, region_name=config.region)
    client = session.client(
        "lexv2-runtime",
        config=Config(
            connect_timeout=10,
            read_timeout=config.timeout_seconds,
            retries={"max_attempts": 0},
        ),
    )
    session_id = f"horizon-live-lex-{uuid.uuid4().hex[:16]}"
    messages: list[tuple[str, str]] = [("CUSTOMER", question)]

    response = _recognize(client, config, session_id, question, initial=True)
    response_messages = _response_messages(response)
    dialog_state, intent_state, attributes = _response_state(response)
    if not response_messages:
        pytest.fail(
            "Lex returned no message for the initial request; "
            f"dialog_state={dialog_state!r}, intent_state={intent_state!r}, "
            f"session_attributes={attributes!r}"
        )
    messages.extend(("SYSTEM", message) for message in response_messages)

    system_text = "\n".join(response_messages)
    if confirm_case:
        if CASE_OFFER_PROMPT not in system_text:
            pytest.fail(
                "Lex did not return the Case offer; "
                f"dialog_state={dialog_state!r}, intent_state={intent_state!r}, "
                f"response={system_text!r}"
            )
        messages.append(("CUSTOMER", confirmation_text))
        response = _recognize(client, config, session_id, confirmation_text, initial=False)
        response_messages = _response_messages(response)
        if not response_messages:
            dialog_state, intent_state, attributes = _response_state(response)
            pytest.fail(
                "Lex returned no message for the Case confirmation; "
                f"dialog_state={dialog_state!r}, intent_state={intent_state!r}, "
                f"session_attributes={attributes!r}"
            )
        messages.extend(("SYSTEM", message) for message in response_messages)

    if follow_up_text is not None:
        messages.append(("CUSTOMER", follow_up_text))
        response = _recognize(client, config, session_id, follow_up_text, initial=False)
        response_messages = _response_messages(response)
        if not response_messages:
            dialog_state, intent_state, attributes = _response_state(response)
            pytest.fail(
                "Lex returned no message for the follow-up response; "
                f"dialog_state={dialog_state!r}, intent_state={intent_state!r}, "
                f"session_attributes={attributes!r}"
            )
        messages.extend(("SYSTEM", message) for message in response_messages)

    return LiveTranscript(session_id=session_id, messages=tuple(messages))


def test_live_short_utterance_clarifies_before_rag() -> None:
    transcript = _run_live_lex(
        _live_config(),
        "Give me maintenance for five types of equipment.",
        confirm_case=False,
    )

    system_text = transcript.system_text()
    clarification = system_text.splitlines()[-1].casefold()
    assert any(
        term in clarification
        for term in ("which equipment", "specific", "what kind", "describe", "more detail")
    )
    assert "air filter" not in clarification
    assert "circuit breaker" not in clarification
    assert CASE_OFFER_PROMPT not in system_text
    assert transcript.customer_text() == "Give me maintenance for five types of equipment."


def test_live_compound_rag_answers_and_confirms_case() -> None:
    transcript = _run_live_lex(_live_config(), CASE_QUESTION, confirm_case=True)

    system_text = transcript.system_text()
    normalized = system_text.casefold()
    existing_case_run = any(
        term in normalized
        for term in ("service call has been scheduled", "your service call is scheduled", "existing maintenance case")
    )
    if existing_case_run:
        assert any(term in normalized for term in ("maintenance case", "maintenance team member", "follow up"))
    else:
        assert any(
            term in normalized
            for term in ("thermostat", "breaker", "plugged", "power", "air filter", "filter", "vent", "door")
        )
    assert system_text.count(CASE_OFFER_PROMPT) == 1
    assert transcript.customer_text().splitlines()[-2:] == [CASE_QUESTION, "yes"]
    assert "maintenance case" in normalized


def test_live_simple_maintenance_request_offers_case() -> None:
    transcript = _run_live_lex(_live_config(), SIMPLE_CASE_QUESTION, confirm_case=True)

    system_text = transcript.system_text()
    assert system_text.count(CASE_OFFER_PROMPT) == 1
    assert transcript.customer_text().splitlines()[-2:] == [SIMPLE_CASE_QUESTION, "yes"]
    assert "maintenance case" in system_text.casefold()


def test_live_preventive_hvac_question_uses_kb_without_case_offer() -> None:
    transcript = _run_live_lex(
        _live_config(),
        PREVENTIVE_QUESTION,
        confirm_case=False,
        follow_up_text="no",
    )

    system_text = transcript.system_text()
    normalized = system_text.casefold()
    assert CASE_OFFER_PROMPT not in system_text
    answer = next(text for role, text in transcript.messages if role == "SYSTEM")
    assert FOLLOW_UP_PROMPT in answer
    answer = answer.partition(FOLLOW_UP_PROMPT)[0].strip()
    assert any(
        term in normalized
        for term in ("air filter", "filter", "thermostat", "circuit breaker", "routine maintenance", "winter", "vent")
    )
    assert len(answer) <= 640
    assert transcript.customer_text().splitlines()[-2:] == [PREVENTIVE_QUESTION, "no"]


def test_live_invalid_case_confirmation_is_concise() -> None:
    transcript = _run_live_lex(
        _live_config(),
        SIMPLE_CASE_QUESTION,
        confirm_case=True,
        confirmation_text="maybe",
    )

    system_text = transcript.system_text()
    assert "Please say yes or no." in system_text
    assert "Please answer yes if you want me" not in system_text
    assert transcript.customer_text().splitlines()[-2:] == [SIMPLE_CASE_QUESTION, "maybe"]

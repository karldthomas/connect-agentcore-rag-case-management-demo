from __future__ import annotations

import json

import pytest

from apps.api.case_media import CaseMediaConfigurationError, ConnectCaseMediaReader, _s3_location


class _Body:
    def __init__(self, value: str) -> None:
        self.value = value

    def read(self) -> bytes:
        return self.value.encode("utf-8")


class _Cases:
    def search_cases(self, **kwargs):
        return {
            "cases": [{"caseId": "case-001", "templateId": "template-001", "tags": {"type": "maintenance"}}]
        }

    def get_case(self, **kwargs):
        assert {item["id"] for item in kwargs["fields"]} >= {"title", "status", "reference_number"}
        return {
            "templateId": "template-001",
            "tags": {"type": "maintenance"},
            "fields": [{"id": "title", "value": {"stringValue": "A repair case"}}],
        }

    def search_related_items(self, **kwargs):
        assert "maxResults" not in kwargs
        return {
            "relatedItems": [
                {
                    "type": "Contact",
                    "associationTime": "2026-11-25T18:00:00+00:00",
                    "content": {
                        "contact": {
                            "contactArn": "arn:aws:connect:us-east-1:123:instance/i/contact/contact-001",
                        }
                    },
                },
                {"type": "Comment", "associationTime": "2026-11-25T18:01:00+00:00"},
            ]
        }


class _Connect:
    def describe_contact(self, **kwargs):
        return {
            "Contact": {
                "Id": "contact-001",
                "Channel": "VOICE",
                "InitiationTimestamp": "2026-11-25T18:00:00+00:00",
                "DisconnectTimestamp": "2026-11-25T18:03:00+00:00",
                "Recordings": [
                    {
                        "Status": "AVAILABLE",
                        "StorageType": "S3",
                        "Location": "s3://connect-media/recordings/contact-001.wav",
                        "MediaStreamType": "AUDIO",
                        "ParticipantType": "AGENT",
                        "StartTimestamp": "2026-11-25T18:00:00+00:00",
                        "StopTimestamp": "2026-11-25T18:03:00+00:00",
                    }
                ],
            }
        }

    def list_contact_references(self, **kwargs):
        return {
            "ReferenceSummaryList": [
                {
                    "ContactAnalysis": {
                        "Status": "AVAILABLE",
                        "Value": "s3://connect-media/transcripts/contact-001.json",
                    }
                }
            ]
        }


class _S3:
    def get_object(self, **kwargs):
        payload = {
            "Transcript": [
                {
                    "ParticipantRole": "CUSTOMER",
                    "Content": "My sink is clogged.",
                    "BeginOffsetMillis": 0,
                },
                {
                    "ParticipantRole": "AGENT",
                    "Content": "I will help with that.",
                    "BeginOffsetMillis": 1100,
                },
            ]
        }
        return {"Body": _Body(json.dumps(payload))}

    def generate_presigned_url(self, *args, **kwargs):
        return "https://signed.example/recording"


def test_case_media_reader_returns_case_contacts_transcript_and_recording(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_CASES_DOMAIN_ID", "domain-001")
    monkeypatch.setenv("HORIZON_CONNECT_INSTANCE_ID", "instance-001")
    monkeypatch.setenv("HORIZON_CONNECT_MEDIA_BUCKET_ARN", "arn:aws:s3:::connect-media")
    reader = ConnectCaseMediaReader(
        cases_client=_Cases(),
        connect_client=_Connect(),
        s3_client=_S3(),
    )

    result = reader.list_cases()

    assert result["count"] == 1
    case = result["cases"][0]
    assert case["case_id"] == "case-001"
    assert case["fields"] == [{"id": "title", "value": "A repair case"}]
    assert case["media"] == {
        "contact_count": 0,
        "recording_count": 0,
        "transcript_count": 0,
        "detail_available": True,
    }

    detail = reader.get_case("case-001")
    assert detail["media"] == {"contact_count": 1, "recording_count": 1, "transcript_count": 1}
    contact = detail["contacts"][0]
    assert contact["channel"] == "VOICE"
    assert contact["recordings"][0]["url"] == "https://signed.example/recording"
    assert contact["transcript"]["items"][0]["text"] == "My sink is clogged."
    assert detail["related_items"] == [{"type": "Comment", "association_time": "2026-11-25T18:01:00+00:00"}]


def test_case_media_reader_requires_cases_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HORIZON_CASES_DOMAIN_ID", raising=False)
    monkeypatch.setenv("HORIZON_CONNECT_INSTANCE_ID", "instance-001")
    reader = ConnectCaseMediaReader(cases_client=_Cases(), connect_client=_Connect(), s3_client=_S3())

    with pytest.raises(CaseMediaConfigurationError):
        reader.list_cases()


class _AutomatedInteractionConnect:
    def describe_contact(self, **kwargs):
        return {
            "Contact": {
                "Channel": "VOICE",
                "InitiationTimestamp": "2026-11-26T14:23:36+00:00",
                "Recordings": [
                    {
                        "Status": "AVAILABLE",
                        "StorageType": "S3",
                        "Location": "s3://connect-media/automated.json",
                        "MediaStreamType": "AUTOMATED_INTERACTION",
                    }
                ],
            }
        }

    def list_contact_references(self, **kwargs):
        return {"ReferenceSummaryList": []}


class _AutomatedInteractionS3:
    def get_object(self, **kwargs):
        payload = {
            "InteractionLogs": [
                {"LogType": "Event", "LogData": {"Content": "ignored"}},
                {
                    "LogType": "Message",
                    "Source": "Customer",
                    "AbsoluteTime": "2026-11-26T14:24:04.301Z",
                    "LogData": {"Content": "my air conditioner is not working"},
                },
                {
                    "LogType": "Message",
                    "Source": "Lex",
                    "AbsoluteTime": "2026-11-26T14:24:04.301Z",
                    "LogData": {"Content": "We will call you back."},
                },
            ]
        }
        return {"Body": _Body(json.dumps(payload))}


def test_automated_interaction_log_becomes_transcript(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_CASES_DOMAIN_ID", "domain-001")
    monkeypatch.setenv("HORIZON_CONNECT_INSTANCE_ID", "instance-001")
    monkeypatch.setenv("HORIZON_CONNECT_MEDIA_BUCKET_ARN", "arn:aws:s3:::connect-media")
    reader = ConnectCaseMediaReader(
        cases_client=_Cases(),
        connect_client=_AutomatedInteractionConnect(),
        s3_client=_AutomatedInteractionS3(),
    )

    contact = reader._contact_media(
        "arn:aws:connect:us-east-1:123:instance/i/contact/contact-001",
        {},
    )

    assert contact["recordings"] == []
    assert contact["transcript"]["status"] == "available"
    assert [item["speaker"] for item in contact["transcript"]["items"]] == ["Customer", "Lex"]
    assert contact["transcript"]["items"][0]["text"] == "my air conditioner is not working"


def test_connect_bucket_key_location_is_supported() -> None:
    assert _s3_location("connect-media/connect/recordings/call.wav") == (
        "connect-media",
        "connect/recordings/call.wav",
    )

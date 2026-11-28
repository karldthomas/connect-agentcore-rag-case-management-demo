"""Read-only Amazon Connect Case, contact, transcript, and recording access.

The POC deliberately exposes only the Connect Case and its native contact
media. Resident and property-management records remain outside this boundary.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import logging
import os
from typing import Any
from urllib.parse import urlparse

from botocore.exceptions import BotoCoreError, ClientError

LOGGER = logging.getLogger(__name__)
CASE_DISPLAY_FIELDS = [
    {"id": field_id}
    for field_id in (
        "title",
        "summary",
        "status",
        "created_datetime",
        "last_updated_datetime",
        "assigned_queue",
        "assigned_user",
        "reference_number",
    )
]
CASE_DISPLAY_FIELD_IDS = {item["id"] for item in CASE_DISPLAY_FIELDS}
DEFAULT_MAX_TRANSCRIPT_BYTES = 1_000_000
DEFAULT_MAX_TRANSCRIPT_ENTRIES = 500
DEFAULT_MAX_TRANSCRIPT_TEXT = 4_000


class CaseMediaConfigurationError(RuntimeError):
    """Raised when the read-only Connect media boundary is not configured."""


class CaseMediaServiceError(RuntimeError):
    """Raised when Connect or its media storage cannot be read safely."""


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(_env(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(value, maximum))


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _contact_id(contact_arn: str) -> str:
    value = str(contact_arn or "").rstrip("/")
    return value.rsplit("/", 1)[-1] if value else ""


def _s3_location(location: str) -> tuple[str, str] | None:
    """Parse Connect's S3 locations without accepting arbitrary URLs."""

    value = str(location or "").strip()
    if not value:
        return None

    if value.startswith("s3://"):
        parsed = urlparse(value)
        bucket = parsed.netloc.strip()
        key = parsed.path.lstrip("/")
    else:
        bucket, separator, key = value.partition("/")
        bucket = bucket.strip()
        key = key.strip() if separator else ""
    if not bucket or not key:
        return None
    return bucket, key


def _media_bucket_allowed(bucket: str) -> bool:
    """Require the deployment to name the Connect media bucket explicitly."""

    configured = _env("HORIZON_CONNECT_MEDIA_BUCKET_ARN")
    if not configured:
        return False
    allowed = {
        item.strip().removesuffix("/*").removesuffix("/").rsplit(":", 1)[-1]
        for item in configured.split(",")
        if item.strip()
    }
    return bucket in allowed


def _transcript_entries(payload: Any, contact_started_at: str | None) -> list[dict[str, Any]]:
    """Normalize Contact Lens or chat transcript JSON into UI-safe entries."""

    if isinstance(payload, dict):
        entries = payload.get("Transcript") or payload.get("transcript") or payload.get("messages")
    else:
        entries = payload
    if not isinstance(entries, list):
        return []

    result: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        text = entry.get("Content") or entry.get("content") or entry.get("Text") or entry.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        speaker = (
            entry.get("ParticipantRole")
            or entry.get("participantRole")
            or entry.get("ParticipantId")
            or entry.get("participantId")
            or entry.get("DisplayName")
            or entry.get("displayName")
            or "UNKNOWN"
        )
        offset = entry.get("BeginOffsetMillis")
        if offset is None:
            offset = entry.get("beginOffsetMillis")
        item: dict[str, Any] = {
            "speaker": str(speaker),
            "text": text.strip(),
        }
        if offset is not None:
            item["offset_ms"] = offset
        absolute = entry.get("AbsoluteTime") or entry.get("absoluteTime")
        if absolute:
            item["timestamp"] = _iso(absolute)
        elif contact_started_at and isinstance(offset, (int, float)):
            try:
                started = datetime.fromisoformat(contact_started_at.replace("Z", "+00:00"))
                item["timestamp"] = (started + timedelta(milliseconds=offset)).isoformat()
            except ValueError:
                pass
        result.append(item)
    return result


def _automated_interaction_entries(payload: Any) -> list[dict[str, Any]]:
    """Normalize Connect automated-interaction log messages as transcript entries."""

    if not isinstance(payload, dict):
        return []
    logs = payload.get("InteractionLogs")
    if not isinstance(logs, list):
        return []
    result: list[dict[str, Any]] = []
    for log in logs:
        if not isinstance(log, dict) or log.get("LogType") != "Message":
            continue
        data = log.get("LogData")
        if not isinstance(data, dict):
            continue
        content = data.get("Content")
        if not isinstance(content, str) or not content.strip():
            continue
        result.append(
            {
                "speaker": str(log.get("Source") or "UNKNOWN"),
                "text": content.strip(),
                "timestamp": _iso(log.get("AbsoluteTime")),
            }
        )
    return result


def _case_fields(payload: Any) -> list[dict[str, Any]]:
    """Return only safe, display-ready values from the requested Case fields."""

    if not isinstance(payload, list):
        return []
    result: list[dict[str, Any]] = []
    for field in payload:
        if not isinstance(field, dict):
            continue
        field_id = str(field.get("id") or "").strip()
        value = field.get("value")
        if not field_id or not isinstance(value, dict):
            continue
        normalized = next(
            (value[key] for key in ("stringValue", "doubleValue", "booleanValue", "userArnValue") if key in value),
            None,
        )
        if field_id in CASE_DISPLAY_FIELD_IDS:
            result.append({"id": field_id, "value": normalized})
    return result


class ConnectCaseMediaReader:
    """Small adapter over the native Cases, Connect, and S3 read APIs."""

    def __init__(
        self,
        *,
        cases_client: Any,
        connect_client: Any,
        s3_client: Any,
    ) -> None:
        self.cases = cases_client
        self.connect = connect_client
        self.s3 = s3_client

    @property
    def domain_id(self) -> str:
        value = _env("HORIZON_CASES_DOMAIN_ID")
        if not value:
            raise CaseMediaConfigurationError("HORIZON_CASES_DOMAIN_ID is not configured")
        return value

    @property
    def instance_id(self) -> str:
        value = _env("HORIZON_CONNECT_INSTANCE_ID")
        if not value:
            raise CaseMediaConfigurationError("HORIZON_CONNECT_INSTANCE_ID is not configured")
        return value

    def list_cases(self, limit: int = 50) -> dict[str, Any]:
        limit = max(1, min(int(limit), 100))
        cases: list[dict[str, Any]] = []
        next_token = ""
        while len(cases) < limit:
            request: dict[str, Any] = {
                "domainId": self.domain_id,
                "maxResults": min(100, limit - len(cases)),
            }
            if next_token:
                request["nextToken"] = next_token
            try:
                response = self.cases.search_cases(**request)
            except (BotoCoreError, ClientError) as exc:
                raise CaseMediaServiceError("Amazon Connect Cases could not be searched") from exc
            for summary in response.get("cases") or []:
                if not isinstance(summary, dict):
                    continue
                case_id = str(summary.get("caseId") or "").strip()
                if case_id:
                    cases.append(self.get_case(case_id, summary=summary, include_media=False))
                    if len(cases) >= limit:
                        break
            next_token = str(response.get("nextToken") or "").strip()
            if not next_token:
                break
        return {
            "source": "amazon-connect-cases",
            "count": len(cases),
            "cases": cases,
        }

    def get_case(
        self,
        case_id: str,
        *,
        summary: dict[str, Any] | None = None,
        include_media: bool = True,
    ) -> dict[str, Any]:
        case_id = str(case_id or "").strip()
        if not case_id:
            raise CaseMediaServiceError("case_id is required")
        try:
            response = self.cases.get_case(
                domainId=self.domain_id,
                caseId=case_id,
                fields=CASE_DISPLAY_FIELDS,
            )
        except (BotoCoreError, ClientError) as exc:
            raise CaseMediaServiceError("Amazon Connect Case could not be read") from exc

        case: dict[str, Any] = {
            "case_id": case_id,
            "template_id": response.get("templateId") or (summary or {}).get("templateId"),
            "tags": dict(response.get("tags") or (summary or {}).get("tags") or {}),
            "fields": _case_fields(response.get("fields")),
        }
        if not include_media:
            case["related_items"] = []
            case["contacts"] = []
            case["media"] = {
                "contact_count": 0,
                "recording_count": 0,
                "transcript_count": 0,
                "detail_available": True,
            }
            return case
        related_items, contacts = self._related_contacts(case_id)
        case["related_items"] = related_items
        case["contacts"] = contacts
        case["media"] = {
            "contact_count": len(contacts),
            "recording_count": sum(len(item.get("recordings") or []) for item in contacts),
            "transcript_count": sum(
                1 for item in contacts if (item.get("transcript") or {}).get("status") == "available"
            ),
        }
        return case

    def _related_contacts(self, case_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        related: list[dict[str, Any]] = []
        contacts: list[dict[str, Any]] = []
        next_token = ""
        while True:
            request: dict[str, Any] = {
                "domainId": self.domain_id,
                "caseId": case_id,
            }
            if next_token:
                request["nextToken"] = next_token
            try:
                response = self.cases.search_related_items(**request)
            except (BotoCoreError, ClientError) as exc:
                raise CaseMediaServiceError("Case related items could not be read") from exc
            for item in response.get("relatedItems") or []:
                if not isinstance(item, dict):
                    continue
                item_type = str(item.get("type") or "").strip()
                content = item.get("content") if isinstance(item.get("content"), dict) else {}
                contact = content.get("contact") if isinstance(content.get("contact"), dict) else {}
                contact_arn = str(contact.get("contactArn") or "").strip()
                if item_type == "Contact" and contact_arn:
                    root_contact_id = _contact_id(contact_arn)
                    associated = self._associated_contacts(root_contact_id)
                    candidates = [(contact_arn, item)]
                    candidates.extend(
                        (
                            str(associated_item.get("ContactArn") or ""),
                            {"associationTime": associated_item.get("InitiationTimestamp")},
                        )
                        for associated_item in associated
                        if str(associated_item.get("ContactArn") or "").strip()
                    )
                    seen_contact_ids: set[str] = set()
                    for candidate_arn, candidate_item in candidates:
                        candidate_id = _contact_id(candidate_arn)
                        if not candidate_id or candidate_id in seen_contact_ids:
                            continue
                        seen_contact_ids.add(candidate_id)
                        contacts.append(self._contact_media(candidate_arn, candidate_item))
                    continue
                # The POC keeps non-contact related items visible as a small
                # audit trail without exposing unrelated Case content.
                related.append(
                    {
                        "type": item_type or "Unknown",
                        "association_time": _iso(item.get("associationTime")),
                    }
                )
            next_token = str(response.get("nextToken") or "").strip()
            if not next_token:
                break
        return related, contacts

    def _associated_contacts(self, contact_id: str) -> list[dict[str, Any]]:
        list_associated = getattr(self.connect, "list_associated_contacts", None)
        if not callable(list_associated):
            return []
        associated: list[dict[str, Any]] = []
        next_token = ""
        while True:
            request: dict[str, Any] = {
                "InstanceId": self.instance_id,
                "ContactId": contact_id,
                "MaxResults": 100,
            }
            if next_token:
                request["NextToken"] = next_token
            try:
                response = list_associated(**request)
            except (BotoCoreError, ClientError, AttributeError) as exc:
                LOGGER.warning("associated contacts unavailable contact_id=%s error=%s", contact_id, type(exc).__name__)
                return associated
            associated.extend(item for item in response.get("ContactSummaryList") or [] if isinstance(item, dict))
            next_token = str(response.get("NextToken") or "").strip()
            if not next_token:
                return associated

    def _contact_media(self, contact_arn: str, related_item: dict[str, Any]) -> dict[str, Any]:
        contact_id = _contact_id(contact_arn)
        base: dict[str, Any] = {
            "contact_id": contact_id,
            "contact_arn": contact_arn,
            "channel": None,
            "initiated_at": None,
            "disconnected_at": None,
            "recordings": [],
            "transcript": {"status": "unavailable", "items": []},
            "associated_at": _iso(related_item.get("associationTime")),
        }
        if not contact_id:
            return base
        try:
            response = self.connect.describe_contact(
                InstanceId=self.instance_id,
                ContactId=contact_id,
            )
            contact = response.get("Contact") or {}
        except (BotoCoreError, ClientError) as exc:
            LOGGER.warning("contact media metadata unavailable contact_id=%s error=%s", contact_id, type(exc).__name__)
            base["transcript"] = {"status": "unavailable", "items": []}
            return base

        base.update(
            {
                "channel": contact.get("Channel"),
                "initiated_at": _iso(contact.get("InitiationTimestamp")),
                "disconnected_at": _iso(contact.get("DisconnectTimestamp")),
            }
        )
        recordings: list[dict[str, Any]] = []
        transcript_location = ""
        for recording in contact.get("Recordings") or []:
            if not isinstance(recording, dict):
                continue
            location = str(recording.get("Location") or "")
            entry: dict[str, Any] = {
                "status": recording.get("Status") or "UNKNOWN",
                "storage_type": recording.get("StorageType"),
                "media_stream_type": recording.get("MediaStreamType"),
                "participant_type": recording.get("ParticipantType"),
                "started_at": _iso(recording.get("StartTimestamp")),
                "stopped_at": _iso(recording.get("StopTimestamp")),
            }
            if recording.get("UnprocessedTranscriptLocation"):
                transcript_location = str(recording["UnprocessedTranscriptLocation"])
            if str(recording.get("MediaStreamType") or "").upper() == "AUTOMATED_INTERACTION":
                if str(entry["status"]).upper() == "AVAILABLE":
                    transcript_location = location
                continue
            if str(entry["status"]).upper() == "AVAILABLE":
                entry["url"] = self._presigned_url(location)
                entry["available"] = bool(entry.get("url"))
            else:
                entry["available"] = False
            recordings.append(entry)
        base["recordings"] = recordings

        reference_location, reference_status = self._contact_analysis_location(contact_id)
        transcript_location = reference_location or transcript_location
        if reference_status:
            base["transcript"] = {"status": reference_status.lower(), "items": []}
        if transcript_location and (not reference_status or reference_status.upper() == "AVAILABLE"):
            entries = self._load_transcript(transcript_location, base["initiated_at"])
            base["transcript"] = {
                "status": "available" if entries else "unavailable",
                "items": entries,
            }
        elif not reference_status and not transcript_location:
            base["transcript"] = {"status": "pending", "items": []}
        return base

    def _contact_analysis_location(self, contact_id: str) -> tuple[str, str]:
        next_token = ""
        while True:
            request: dict[str, Any] = {
                "InstanceId": self.instance_id,
                "ContactId": contact_id,
                "ReferenceTypes": ["CONTACT_ANALYSIS"],
            }
            if next_token:
                request["NextToken"] = next_token
            try:
                response = self.connect.list_contact_references(**request)
            except (BotoCoreError, ClientError) as exc:
                LOGGER.warning("contact analysis reference unavailable contact_id=%s error=%s", contact_id, type(exc).__name__)
                return "", ""
            for summary in response.get("ReferenceSummaryList") or []:
                if not isinstance(summary, dict):
                    continue
                reference = summary.get("ContactAnalysis")
                if not isinstance(reference, dict):
                    continue
                return str(reference.get("Value") or ""), str(reference.get("Status") or "")
            next_token = str(response.get("NextToken") or "").strip()
            if not next_token:
                break
        return "", ""

    def _load_transcript(self, location: str, contact_started_at: str | None) -> list[dict[str, Any]]:
        parsed = _s3_location(location)
        if parsed is None or not _media_bucket_allowed(parsed[0]):
            return []
        bucket, key = parsed
        max_bytes = _bounded_int(
            "HORIZON_MAX_TRANSCRIPT_BYTES",
            DEFAULT_MAX_TRANSCRIPT_BYTES,
            1_024,
            10_000_000,
        )
        try:
            response = self.s3.get_object(Bucket=bucket, Key=key)
            content_length = response.get("ContentLength")
            if content_length is not None and int(content_length) > max_bytes:
                LOGGER.warning("transcript object exceeds configured limit bucket=%s key=%s", bucket, key)
                return []
            body = response["Body"]
            try:
                raw_bytes = body.read(max_bytes + 1)
            except TypeError:  # pragma: no cover - compatibility with small local test doubles.
                raw_bytes = body.read()
            if len(raw_bytes) > max_bytes:
                LOGGER.warning("transcript object exceeds configured limit bucket=%s key=%s", bucket, key)
                return []
            raw = raw_bytes.decode("utf-8")
        except (BotoCoreError, ClientError, KeyError, UnicodeDecodeError) as exc:
            LOGGER.warning("transcript object unavailable bucket=%s key=%s error=%s", bucket, key, type(exc).__name__)
            return []
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = []
            for line in raw.splitlines():
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    LOGGER.warning("skipping malformed transcript line bucket=%s key=%s", bucket, key)
                    continue
                payload.append(item)
        entries = _transcript_entries(payload, contact_started_at)
        max_entries = _bounded_int(
            "HORIZON_MAX_TRANSCRIPT_ENTRIES",
            DEFAULT_MAX_TRANSCRIPT_ENTRIES,
            1,
            5_000,
        )
        for item in entries:
            item["text"] = str(item.get("text") or "")[:DEFAULT_MAX_TRANSCRIPT_TEXT]
        if entries:
            return entries[:max_entries]
        return _automated_interaction_entries(payload)[:max_entries]

    def _presigned_url(self, location: str) -> str | None:
        parsed = _s3_location(location)
        if parsed is None or not _media_bucket_allowed(parsed[0]):
            return None
        bucket, key = parsed
        try:
            return str(
                self.s3.generate_presigned_url(
                    "get_object",
                    Params={"Bucket": bucket, "Key": key},
                    ExpiresIn=_bounded_int("HORIZON_MEDIA_URL_TTL_SECONDS", 300, 60, 900),
                )
            )
        except (BotoCoreError, ClientError, ValueError) as exc:
            LOGGER.warning("recording URL unavailable bucket=%s key=%s error=%s", bucket, key, type(exc).__name__)
            return None

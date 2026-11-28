from __future__ import annotations

from botocore.exceptions import ClientError
import pytest

from apps.workflow import worker


def test_workflow_requires_contact_and_case_for_writeback() -> None:
    with pytest.raises(ValueError, match="contact_id"):
        worker.handler({}, None)
    with pytest.raises(ValueError, match="case_id"):
        worker.handler({"contact_id": "contact-001", "stage": "writeback"}, None)


def test_workflow_is_explicitly_dry_run_without_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HORIZON_INTERACTION_TABLE", raising=False)
    monkeypatch.delenv("HORIZON_CASE_LINK_TABLE", raising=False)

    result = worker.handler({"contact_id": "contact-001", "case_id": "case-001"}, None)

    assert result["status"] == "dry_run"
    assert result["next"] == "writeback"


class _Table:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.already_written = False

    def put_item(self, **kwargs):
        self.calls.append(kwargs)
        if self.already_written:
            raise ClientError(
                {
                    "Error": {
                        "Code": "ConditionalCheckFailedException",
                        "Message": "already written",
                    }
                },
                "PutItem",
            )
        self.already_written = True


class _Resource:
    def __init__(self) -> None:
        self.tables: dict[str, _Table] = {}

    def Table(self, name: str) -> _Table:
        return self.tables.setdefault(name, _Table())


def test_workflow_dynamodb_write_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_INTERACTION_TABLE", "interactions")
    monkeypatch.setenv("HORIZON_CASE_LINK_TABLE", "case-links")
    resource = _Resource()
    monkeypatch.setattr(worker, "_dynamo_resource", lambda: resource)

    first = worker.handler({"contact_id": "contact-001", "case_id": "case-001"}, None)
    second = worker.handler({"contact_id": "contact-001", "case_id": "case-001"}, None)

    assert first["status"] == second["status"] == "ok"
    assert first["applied"] is True
    assert second["applied"] is False
    assert len(resource.tables["interactions"].calls) == 2
    assert resource.tables["interactions"].calls[0]["ConditionExpression"] == "attribute_not_exists(ContactId)"

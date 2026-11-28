from __future__ import annotations

import json
from pathlib import Path

from scripts.generate_synthetic_knowledge import load_facts, render_corpus
from scripts.seed_knowledge import (
    _normalize_data_source_id,
    _object_specs,
    seed_corpus,
    sync_corpus,
    upload_corpus,
)


ROOT = Path(__file__).resolve().parents[2]
FACTS = ROOT / "sample-data/knowledge/facts.yaml"


def test_synthetic_corpus_has_expected_categories_and_count() -> None:
    payload = load_facts(FACTS)
    documents = payload["documents"]
    assert len(documents) == 32
    categories = {
        category: sum(item["category"] == category for item in documents)
        for category in {
            "coverage",
            "emergency",
            "service_process",
            "troubleshooting",
            "faq",
            "out_of_scope",
        }
    }
    assert categories == {
        "coverage": 8,
        "emergency": 6,
        "service_process": 6,
        "troubleshooting": 6,
        "faq": 4,
        "out_of_scope": 2,
    }


def test_rendered_corpus_is_deterministic_and_has_bedrock_sidecars(tmp_path: Path) -> None:
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_manifest = render_corpus(FACTS, first_dir)
    second_manifest = render_corpus(FACTS, second_dir)

    assert first_manifest == second_manifest
    assert first_manifest["document_count"] == 32
    assert len(list(first_dir.glob("*.md"))) == 32
    assert len(list(first_dir.glob("*.md.metadata.json"))) == 32
    assert "generated_at" not in (first_dir / "manifest.json").read_text(encoding="utf-8")

    first_files = sorted(path.name for path in first_dir.iterdir())
    second_files = sorted(path.name for path in second_dir.iterdir())
    assert first_files == second_files
    for filename in first_files:
        assert (first_dir / filename).read_bytes() == (second_dir / filename).read_bytes()

    metadata = json.loads((first_dir / "kb-coverage-hvac-filter-v1.md.metadata.json").read_text())
    assert metadata["metadataAttributes"]["category"] == "coverage"
    assert metadata["metadataAttributes"]["audience"] == "resident"


def test_seed_uploads_only_documents_and_sidecars(tmp_path: Path) -> None:
    output_dir = tmp_path / "rendered"
    manifest = render_corpus(FACTS, output_dir)
    objects = _object_specs(manifest, output_dir, "knowledge/v1/")
    assert len(objects) == 64
    assert all("manifest.json" not in item["key"] for item in objects)

    class FakeS3:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str, dict[str, object]]] = []

        def upload_file(self, path: str, bucket: str, key: str, *, ExtraArgs: dict[str, object]) -> None:
            self.calls.append((path, bucket, key, ExtraArgs))

    client = FakeS3()
    keys = upload_corpus(client, "synthetic-bucket", manifest, output_dir, "knowledge/v1/")
    assert keys == [item["key"] for item in objects]
    assert len(client.calls) == 64
    assert {call[1] for call in client.calls} == {"synthetic-bucket"}
    assert {call[3]["ContentType"] for call in client.calls} == {"text/markdown", "application/json"}


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, dict[str, object]] = {}
        self.uploaded: list[str] = []
        self.deleted: list[str] = []

    def list_objects_v2(self, *, Bucket: str, Prefix: str, **_: object) -> dict[str, object]:
        del Bucket
        return {"Contents": [{"Key": key} for key in sorted(self.objects) if key.startswith(Prefix)]}

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, object]:
        del Bucket
        return {"Metadata": self.objects[Key]["metadata"]}

    def upload_file(
        self,
        path: str,
        bucket: str,
        key: str,
        *,
        ExtraArgs: dict[str, object],
    ) -> None:
        del bucket
        self.objects[key] = {
            "content": Path(path).read_bytes(),
            "metadata": ExtraArgs["Metadata"],
        }
        self.uploaded.append(key)

    def delete_objects(self, *, Bucket: str, Delete: dict[str, object]) -> None:
        del Bucket
        for item in Delete["Objects"]:
            key = str(item["Key"])
            self.objects.pop(key, None)
            self.deleted.append(key)


def test_seed_sync_uploads_only_changes_and_removes_stale_objects(tmp_path: Path) -> None:
    output_dir = tmp_path / "rendered"
    manifest = render_corpus(FACTS, output_dir)
    client = FakeS3()
    client.objects["knowledge/v1/stale.md"] = {"metadata": {}, "content": b"stale"}

    first = sync_corpus(client, "synthetic-bucket", manifest, output_dir, "knowledge/v1/")
    assert first["changed"] is True
    assert len(first["uploaded_keys"]) == 64
    assert first["deleted_keys"] == ["knowledge/v1/stale.md"]

    client.uploaded.clear()
    client.deleted.clear()
    second = sync_corpus(client, "synthetic-bucket", manifest, output_dir, "knowledge/v1/")
    assert second == {
        "changed": False,
        "changed_keys": [],
        "uploaded_keys": [],
        "deleted_keys": [],
        "object_count": 64,
    }
    assert client.uploaded == []
    assert client.deleted == []


class FakeBedrock:
    def __init__(self) -> None:
        self.started = 0

    def list_ingestion_jobs(self, **_: object) -> dict[str, object]:
        return {
            "ingestionJobSummaries": [
                {"ingestionJobId": "job-1", "status": "COMPLETE", "startedAt": "2026-11-26T00:00:00Z"}
            ]
        }

    def start_ingestion_job(self, **_: object) -> dict[str, object]:
        self.started += 1
        return {"ingestionJob": {"ingestionJobId": "job-2", "status": "STARTING"}}


class FakeSession:
    def __init__(self, s3: FakeS3, bedrock: FakeBedrock) -> None:
        self.s3 = s3
        self.bedrock = bedrock

    def client(self, service: str) -> object:
        return self.s3 if service == "s3" else self.bedrock


def test_seed_skips_ingestion_when_corpus_is_unchanged(tmp_path: Path) -> None:
    output_dir = tmp_path / "rendered"
    s3 = FakeS3()
    bedrock = FakeBedrock()
    session = FakeSession(s3, bedrock)
    manifest = render_corpus(FACTS, output_dir)
    sync_corpus(s3, "synthetic-bucket", manifest, output_dir, "knowledge/v1/")

    result = seed_corpus(
        bucket="synthetic-bucket",
        output=output_dir,
        knowledge_base_id="kb-1",
        data_source_id="ds-1",
        start_ingestion=True,
        session=session,
    )

    assert result["changed"] is False
    assert result["ingestion_skipped"] is True
    assert result["ingestion_status"] == "COMPLETE"
    assert bedrock.started == 0


def test_seed_normalizes_cloudformation_composite_data_source_id(tmp_path: Path) -> None:
    assert _normalize_data_source_id("kb-1|ds-1") == "ds-1"
    assert _normalize_data_source_id("ds-1") == "ds-1"

    output_dir = tmp_path / "rendered"
    s3 = FakeS3()
    bedrock = FakeBedrock()
    session = FakeSession(s3, bedrock)
    manifest = render_corpus(FACTS, output_dir)
    sync_corpus(s3, "synthetic-bucket", manifest, output_dir, "knowledge/v1/")

    result = seed_corpus(
        bucket="synthetic-bucket",
        output=output_dir,
        knowledge_base_id="kb-1",
        data_source_id="kb-1|ds-1",
        start_ingestion=True,
        session=session,
    )

    assert result["ingestion_skipped"] is True

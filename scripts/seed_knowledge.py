"""Render, upload, and optionally ingest the synthetic Bedrock KB corpus."""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from pathlib import Path
from typing import Any

try:
    from .generate_synthetic_knowledge import DEFAULT_FACTS, DEFAULT_OUTPUT, render_corpus
except ImportError:  # pragma: no cover - supports direct ``python scripts/seed_knowledge.py`` use.
    from generate_synthetic_knowledge import DEFAULT_FACTS, DEFAULT_OUTPUT, render_corpus


ACTIVE_INGESTION_STATUSES = {"STARTING", "IN_PROGRESS"}


def _normalize_data_source_id(value: str | None) -> str:
    """Accept the composite identifier returned by CloudFormation Ref."""

    normalized = str(value or "").strip()
    return normalized.rsplit("|", 1)[-1] if "|" in normalized else normalized


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _object_specs(manifest: dict[str, Any], output_dir: Path, prefix: str) -> list[dict[str, str]]:
    normalized_prefix = prefix.strip("/")
    objects: list[dict[str, str]] = []
    for document in manifest["documents"]:
        for filename, content_type in (
            (document["markdown"], "text/markdown"),
            (document["metadata"], "application/json"),
        ):
            objects.append(
                {
                    "filename": filename,
                    "path": str(output_dir / filename),
                    "key": f"{normalized_prefix}/{filename}",
                    "content_type": content_type,
                    "sha256": _sha256(output_dir / filename),
                }
            )
    return objects


def upload_corpus(
    s3_client: Any,
    bucket: str,
    manifest: dict[str, Any],
    output_dir: Path,
    prefix: str,
    items: list[dict[str, str]] | None = None,
) -> list[str]:
    keys: list[str] = []
    selected_items = _object_specs(manifest, output_dir, prefix) if items is None else items
    for item in selected_items:
        s3_client.upload_file(
            item["path"],
            bucket,
            item["key"],
            ExtraArgs={
                "ContentType": item["content_type"],
                "Metadata": {"horizon-sha256": item["sha256"]},
            },
        )
        keys.append(item["key"])
    return keys


def _list_keys(s3_client: Any, bucket: str, prefix: str) -> list[str]:
    keys: list[str] = []
    continuation_token: str | None = None
    while True:
        request: dict[str, str] = {"Bucket": bucket, "Prefix": prefix.strip("/") + "/"}
        if continuation_token:
            request["ContinuationToken"] = continuation_token
        response = s3_client.list_objects_v2(**request)
        keys.extend(
            str(item["Key"])
            for item in response.get("Contents", [])
            if isinstance(item, dict) and item.get("Key")
        )
        if not response.get("IsTruncated"):
            return keys
        continuation_token = str(response.get("NextContinuationToken") or "")
        if not continuation_token:
            raise RuntimeError("S3 returned a truncated object listing without a continuation token")


def _remote_checksum(s3_client: Any, bucket: str, key: str) -> str:
    response = s3_client.head_object(Bucket=bucket, Key=key)
    metadata = response.get("Metadata") or {}
    normalized_metadata = {str(name).lower(): str(value) for name, value in metadata.items()}
    return normalized_metadata.get("horizon-sha256", "")


def _corpus_changes(
    s3_client: Any,
    bucket: str,
    objects: list[dict[str, str]],
    prefix: str,
) -> tuple[list[dict[str, str]], list[str]]:
    expected_by_key = {item["key"]: item for item in objects}
    remote_keys = set(_list_keys(s3_client, bucket, prefix))
    stale_keys = sorted(remote_keys - set(expected_by_key))
    changed_items = [
        item
        for item in objects
        if item["key"] not in remote_keys
        or _remote_checksum(s3_client, bucket, item["key"]) != item["sha256"]
    ]
    return changed_items, stale_keys


def _delete_keys(s3_client: Any, bucket: str, keys: list[str]) -> list[str]:
    for offset in range(0, len(keys), 1000):
        batch = keys[offset : offset + 1000]
        s3_client.delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True},
        )
    return keys


def sync_corpus(
    s3_client: Any,
    bucket: str,
    manifest: dict[str, Any],
    output_dir: Path,
    prefix: str,
) -> dict[str, Any]:
    """Make the managed S3 prefix exactly match the rendered corpus."""

    objects = _object_specs(manifest, output_dir, prefix)
    changed_items, stale_keys = _corpus_changes(s3_client, bucket, objects, prefix)
    deleted_keys = _delete_keys(s3_client, bucket, stale_keys) if stale_keys else []
    uploaded_keys = upload_corpus(
        s3_client,
        bucket,
        manifest,
        output_dir,
        prefix,
        items=changed_items,
    )
    return {
        "changed": bool(changed_items or stale_keys),
        "changed_keys": [item["key"] for item in changed_items],
        "uploaded_keys": uploaded_keys,
        "deleted_keys": deleted_keys,
        "object_count": len(objects),
    }


def _latest_ingestion_job(
    bedrock_client: Any,
    knowledge_base_id: str,
    data_source_id: str,
) -> dict[str, Any] | None:
    response = bedrock_client.list_ingestion_jobs(
        knowledgeBaseId=knowledge_base_id,
        dataSourceId=data_source_id,
        maxResults=10,
    )
    jobs = [job for job in response.get("ingestionJobSummaries", []) if isinstance(job, dict)]
    if not jobs:
        return None
    return max(jobs, key=lambda job: str(job.get("startedAt") or job.get("updatedAt") or ""))


def wait_for_ingestion(
    bedrock_client: Any,
    knowledge_base_id: str,
    data_source_id: str,
    ingestion_job_id: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    while True:
        response = bedrock_client.get_ingestion_job(
            knowledgeBaseId=knowledge_base_id,
            dataSourceId=data_source_id,
            ingestionJobId=ingestion_job_id,
        )
        job = response.get("ingestionJob", {})
        status = str(job.get("status", "UNKNOWN"))
        if status in {"COMPLETE", "FAILED", "STOPPED"}:
            return job
        if time.monotonic() >= deadline:
            raise TimeoutError(f"ingestion job {ingestion_job_id} did not finish in time")
        time.sleep(5)


def seed_corpus(
    *,
    bucket: str,
    region: str | None = None,
    profile: str | None = None,
    facts: Path = DEFAULT_FACTS,
    output: Path = DEFAULT_OUTPUT,
    prefix: str = "knowledge/v1/",
    knowledge_base_id: str | None = None,
    data_source_id: str | None = None,
    start_ingestion: bool = False,
    wait: bool = False,
    wait_seconds: int = 600,
    session: Any | None = None,
) -> dict[str, Any]:
    """Render, synchronize, and optionally ingest the synthetic corpus."""

    data_source_id = _normalize_data_source_id(data_source_id)
    if start_ingestion and (not knowledge_base_id or not data_source_id):
        raise ValueError("start_ingestion requires knowledge_base_id and data_source_id")
    if wait and not start_ingestion:
        raise ValueError("wait requires start_ingestion")

    manifest = render_corpus(facts, output)
    objects = _object_specs(manifest, output, prefix)
    result: dict[str, Any] = {
        "bucket": bucket,
        "prefix": prefix,
        "corpus_version": manifest["corpus_version"],
        "document_count": manifest["document_count"],
        "object_count": len(objects),
        "keys": [item["key"] for item in objects],
    }

    if session is None:
        import boto3

        session = boto3.Session(profile_name=profile, region_name=region)

    s3_client = session.client("s3")
    sync_result = sync_corpus(s3_client, bucket, manifest, output, prefix)
    result.update(sync_result)

    if not start_ingestion:
        return result

    bedrock = session.client("bedrock-agent")
    latest = _latest_ingestion_job(bedrock, str(knowledge_base_id), str(data_source_id))
    latest_status = str((latest or {}).get("status") or "")

    if latest and latest_status in ACTIVE_INGESTION_STATUSES:
        if not wait:
            raise RuntimeError(
                f"knowledge ingestion {latest.get('ingestionJobId')} is already {latest_status}; "
                "rerun with --wait before starting another job"
            )
        latest = wait_for_ingestion(
            bedrock,
            str(knowledge_base_id),
            str(data_source_id),
            str(latest["ingestionJobId"]),
            wait_seconds,
        )
        latest_status = str(latest.get("status") or "")

    if not sync_result["changed"] and latest_status == "COMPLETE":
        result.update(
            {
                "ingestion_skipped": True,
                "ingestion_skip_reason": "corpus_unchanged_and_latest_ingestion_complete",
                "ingestion_status": latest_status,
                "ingestion_job_id": latest.get("ingestionJobId") if latest else None,
            }
        )
        return result

    started = bedrock.start_ingestion_job(
        knowledgeBaseId=str(knowledge_base_id),
        dataSourceId=str(data_source_id),
    )
    job = started.get("ingestionJob", {})
    result["ingestion_job_id"] = job.get("ingestionJobId")
    result["ingestion_status"] = job.get("status")
    if wait:
        completed = wait_for_ingestion(
            bedrock,
            str(knowledge_base_id),
            str(data_source_id),
            str(job["ingestionJobId"]),
            wait_seconds,
        )
        result["ingestion_status"] = completed.get("status")
        result["ingestion_statistics"] = completed.get("statistics", {})
        if completed.get("status") != "COMPLETE":
            raise RuntimeError(f"knowledge ingestion did not complete: {completed.get('status')}")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", required=True, help="S3 source bucket from the 03-knowledge stack")
    parser.add_argument("--region", default=None)
    parser.add_argument("--profile", default=None)
    parser.add_argument("--facts", type=Path, default=DEFAULT_FACTS)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--prefix", default="knowledge/v1/")
    parser.add_argument("--knowledge-base-id")
    parser.add_argument("--data-source-id")
    parser.add_argument("--start-ingestion", action="store_true")
    parser.add_argument("--wait", action="store_true", help="Wait for a started ingestion job to finish")
    parser.add_argument("--wait-seconds", type=int, default=600)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.start_ingestion and (not args.knowledge_base_id or not args.data_source_id):
        parser.error("--start-ingestion requires --knowledge-base-id and --data-source-id")
    if args.wait and not args.start_ingestion:
        parser.error("--wait requires --start-ingestion")

    if args.dry_run:
        manifest = render_corpus(args.facts, args.output)
        objects = _object_specs(manifest, args.output, args.prefix)
        result: dict[str, Any] = {
            "bucket": args.bucket,
            "prefix": args.prefix,
            "corpus_version": manifest["corpus_version"],
            "document_count": manifest["document_count"],
            "object_count": len(objects),
            "keys": [item["key"] for item in objects],
        }
        result["dry_run"] = True
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0

    result = seed_corpus(
        bucket=args.bucket,
        region=args.region,
        profile=args.profile,
        facts=args.facts,
        output=args.output,
        prefix=args.prefix,
        knowledge_base_id=args.knowledge_base_id,
        data_source_id=args.data_source_id,
        start_ingestion=args.start_ingestion,
        wait=args.wait,
        wait_seconds=args.wait_seconds,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

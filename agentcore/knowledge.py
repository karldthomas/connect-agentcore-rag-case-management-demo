"""Read-only Bedrock Knowledge Base retrieval for the native MCP target."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urlparse


DEFAULT_NUMBER_OF_RESULTS = 5


@dataclass(frozen=True)
class KnowledgeCandidate:
    """A normalized, untrusted result returned by Bedrock Retrieve."""

    evidence_id: str
    text: str
    score: float
    title: str = ""
    uri: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


def _metadata_value(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _source_id(uri: str, text: str) -> str:
    parsed = urlparse(uri)
    path = unquote(parsed.path or uri)
    name = PurePosixPath(path).name
    if name:
        name = re.sub(r"\.md(?:\.metadata)?(?:\.json)?$", "", name)
        if name:
            return name[:160]
    return f"retrieval-{hashlib.sha256(f'{uri}|{text}'.encode('utf-8')).hexdigest()[:16]}"


class BedrockKnowledgeRetriever:
    """Call Bedrock Agent Runtime Retrieve and normalize its evidence."""

    def __init__(
        self,
        knowledge_base_id: str,
        *,
        client: Any = None,
        number_of_results: int = DEFAULT_NUMBER_OF_RESULTS,
    ) -> None:
        if not knowledge_base_id:
            raise ValueError("HORIZON_KNOWLEDGE_BASE_ID is not configured")
        if client is None:
            import boto3

            client = boto3.client("bedrock-agent-runtime")
        self.client = client
        self.knowledge_base_id = knowledge_base_id
        self.number_of_results = max(1, min(10, int(number_of_results)))

    def retrieve(self, question: str) -> list[KnowledgeCandidate]:
        response = self.client.retrieve(
            knowledgeBaseId=self.knowledge_base_id,
            retrievalQuery={"text": question[:2000]},
            retrievalConfiguration={
                "vectorSearchConfiguration": {"numberOfResults": self.number_of_results}
            },
        )
        candidates: list[KnowledgeCandidate] = []
        seen_ids: set[str] = set()
        for raw in response.get("retrievalResults") or []:
            if not isinstance(raw, dict):
                continue
            content = raw.get("content") if isinstance(raw.get("content"), dict) else {}
            text = str(content.get("text") or "").strip()
            if not text:
                continue
            location = raw.get("location") if isinstance(raw.get("location"), dict) else {}
            uri = ""
            for location_type in ("s3Location", "webLocation", "confluenceLocation"):
                location_value = location.get(location_type)
                if isinstance(location_value, dict):
                    uri = str(location_value.get("uri") or location_value.get("url") or "")
                    if uri:
                        break
            raw_metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            metadata = {
                str(key): _metadata_value(value)
                for key, value in raw_metadata.items()
            }
            evidence_id = str(
                metadata.get("document_id")
                or metadata.get("documentId")
                or _source_id(uri, text)
            ).strip()
            if not evidence_id or evidence_id in seen_ids:
                continue
            seen_ids.add(evidence_id)
            try:
                score = float(raw.get("score", 0.0))
            except (TypeError, ValueError):
                score = 0.0
            candidates.append(
                KnowledgeCandidate(
                    evidence_id=evidence_id,
                    text=text[:6000],
                    score=max(0.0, score),
                    title=str(metadata.get("title") or "").strip(),
                    uri=uri,
                    metadata=metadata,
                )
            )
        return candidates


def configured_retriever(*, client: Any = None) -> BedrockKnowledgeRetriever:
    """Build the native retrieval adapter from the Lambda environment."""

    knowledge_base_id = os.environ.get("HORIZON_KNOWLEDGE_BASE_ID", "").strip()
    try:
        number_of_results = int(os.environ.get("HORIZON_KNOWLEDGE_NUMBER_OF_RESULTS", "5"))
    except ValueError:
        number_of_results = DEFAULT_NUMBER_OF_RESULTS
    return BedrockKnowledgeRetriever(
        knowledge_base_id,
        client=client,
        number_of_results=number_of_results,
    )

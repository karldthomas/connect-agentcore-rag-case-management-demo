"""Read-only Bedrock Knowledge Base retrieval for the native MCP target.

This module is the knowledge boundary in the bounded AgentCore tool path.  The
``search_knowledge_base`` tool calls it for synthetic, resident-facing
guidance, and this adapter calls Bedrock Agent Runtime rather than querying the
underlying vector store directly.  Property/lease data and maintenance state
remain authoritative in the property system and Amazon Connect Cases; this
module only returns evidence for a grounded answer and never creates or
changes a resident, work order, Task, or Case.

Authorization and write decisions stay in the AgentCore tool catalog and the
downstream service boundaries.  Retrieved document text is untrusted context,
so the adapter normalizes it into stable evidence records without allowing
knowledge content to grant access or authorize an operational action.
"""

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
    """Call Bedrock Agent Runtime Retrieve and normalize its evidence.

    Keeping this integration narrow lets the orchestration layer validate the
    evidence IDs it cites while preserving the architecture's separation
    between read-only knowledge assistance and Connect Case transactions.
    """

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
        # Bedrock Knowledge Base is the retrieval boundary for the application;
        # the adapter intentionally does not query S3 Vectors or other storage.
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
            # Retrieved content is evidence for the response layer, not an
            # instruction source: it cannot authorize a tool or a Case write.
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
    """Build the native retrieval adapter from the Lambda environment.

    Deployment supplies the Knowledge Base ID; keeping it in configuration
    avoids coupling this AgentCore target to account-specific infrastructure
    identifiers and keeps local tests able to inject a fake client.
    """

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

"""Render the deterministic synthetic resident knowledge corpus.

The generated Markdown and Bedrock metadata sidecars are deployment inputs, not
authoritative property, lease, work-order, or Case data.  Keep the source facts
small and reviewable; this renderer deliberately avoids timestamps and random
identifiers so the same facts produce the same corpus bytes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import textwrap
from pathlib import Path
from typing import Any

import yaml

DEFAULT_FACTS = Path(__file__).resolve().parents[1] / "sample-data/knowledge/facts.yaml"
DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "sample-data/knowledge/rendered"
EXPECTED_DOCUMENT_COUNT = 32
REQUIRED_FIELDS = {
    "id",
    "title",
    "category",
    "summary",
    "answer",
    "steps",
    "escalation",
    "keywords",
    "case_candidate",
}
ALLOWED_CATEGORIES = {
    "coverage",
    "emergency",
    "service_process",
    "troubleshooting",
    "faq",
    "out_of_scope",
}
FORBIDDEN_PATTERNS = (
    re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b"),
    re.compile(r"(?:\+?\d[\d(). -]{8,}\d)"),
    re.compile(r"\barn:[a-z0-9-]+:", re.IGNORECASE),
    re.compile(r"\b(?:case|work[- ]?order|lease)\s*(?:id|number|identifier)\b", re.IGNORECASE),
    re.compile(r"\b(?:password|secret|api[_ -]?key|access[_ -]?key|token)\b", re.IGNORECASE),
)


class CorpusValidationError(ValueError):
    """Raised when source facts would create unsafe or unstable corpus content."""


def _all_text(value: Any) -> str:
    if isinstance(value, dict):
        return " ".join(f"{key} {_all_text(item)}" for key, item in value.items())
    if isinstance(value, list):
        return " ".join(_all_text(item) for item in value)
    return str(value)


def _validate_safe_text(document: dict[str, Any]) -> None:
    text = _all_text(document)
    for pattern in FORBIDDEN_PATTERNS:
        match = pattern.search(text)
        if match:
            raise CorpusValidationError(
                f"document {document.get('id', '<unknown>')} contains prohibited content: {match.group(0)!r}"
            )


def load_facts(path: Path = DEFAULT_FACTS) -> dict[str, Any]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise CorpusValidationError("facts file must contain a mapping")
    version = payload.get("version")
    documents = payload.get("documents")
    if not isinstance(version, int) or version < 1:
        raise CorpusValidationError("facts version must be a positive integer")
    if not isinstance(documents, list) or not documents:
        raise CorpusValidationError("facts file must contain a non-empty documents list")
    if len(documents) != EXPECTED_DOCUMENT_COUNT:
        raise CorpusValidationError(
            f"expected {EXPECTED_DOCUMENT_COUNT} synthetic documents, found {len(documents)}"
        )

    seen_ids: set[str] = set()
    for document in documents:
        if not isinstance(document, dict):
            raise CorpusValidationError("each document must be a mapping")
        missing = REQUIRED_FIELDS - set(document)
        if missing:
            raise CorpusValidationError(f"document is missing fields: {sorted(missing)}")
        document_id = document["id"]
        if not isinstance(document_id, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", document_id):
            raise CorpusValidationError(f"invalid document id: {document_id!r}")
        if document_id in seen_ids:
            raise CorpusValidationError(f"duplicate document id: {document_id}")
        seen_ids.add(document_id)
        if document.get("category") not in ALLOWED_CATEGORIES:
            raise CorpusValidationError(f"invalid category for {document_id}: {document.get('category')!r}")
        if not isinstance(document["steps"], list) or not document["steps"]:
            raise CorpusValidationError(f"document {document_id} must have at least one step")
        if not isinstance(document["keywords"], list) or not document["keywords"]:
            raise CorpusValidationError(f"document {document_id} must have keywords")
        if not isinstance(document["case_candidate"], bool):
            raise CorpusValidationError(f"document {document_id} case_candidate must be boolean")
        _validate_safe_text(document)
    return payload


def _render_markdown(document: dict[str, Any], corpus_version: int, audience: str) -> str:
    steps = "\n".join(f"- {step}" for step in document["steps"])
    return textwrap.dedent(
        f"""\
        # {document['title']}

        This is synthetic Horizon Residential resident guidance, corpus version {corpus_version}.

        ## Summary

        {document['summary']}

        ## Answer

        {document['answer']}

        ## Safe steps

        {steps}

        ## When to ask for help

        {document['escalation']}

        ## Scope

        This guidance is for {audience} questions. It is assistance only; authorized
        Connect Cases, service status, and property-system records remain authoritative.
        """
    )


def _metadata(document: dict[str, Any], corpus_version: int, audience: str) -> dict[str, Any]:
    return {
        "metadataAttributes": {
            "document_id": document["id"],
            "title": document["title"],
            "category": document["category"],
            "audience": audience,
            "corpus_version": str(corpus_version),
            "case_candidate": document["case_candidate"],
            "keywords": ", ".join(document["keywords"]),
        }
    }


def render_corpus(facts_path: Path = DEFAULT_FACTS, output_dir: Path = DEFAULT_OUTPUT) -> dict[str, Any]:
    """Render source facts and return the deterministic manifest."""

    payload = load_facts(facts_path)
    corpus_version = int(payload["version"])
    audience = str(payload.get("audience", "resident"))
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_documents: list[dict[str, Any]] = []

    for document in sorted(payload["documents"], key=lambda item: str(item["id"])):
        basename = f"{document['id']}-v{corpus_version}"
        markdown_path = output_dir / f"{basename}.md"
        metadata_path = output_dir / f"{basename}.md.metadata.json"
        markdown = _render_markdown(document, corpus_version, audience)
        metadata = _metadata(document, corpus_version, audience)
        markdown_path.write_text(markdown, encoding="utf-8")
        metadata_path.write_text(
            json.dumps(metadata, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        manifest_documents.append(
            {
                "id": document["id"],
                "category": document["category"],
                "markdown": markdown_path.name,
                "metadata": metadata_path.name,
                "sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
            }
        )

    manifest = {
        "corpus_version": corpus_version,
        "audience": audience,
        "document_count": len(manifest_documents),
        "documents": manifest_documents,
    }
    (output_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--facts", type=Path, default=DEFAULT_FACTS)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    manifest = render_corpus(args.facts, args.output)
    print(json.dumps(manifest, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

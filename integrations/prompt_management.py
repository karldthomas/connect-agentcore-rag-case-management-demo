"""Small runtime adapter for versioned Amazon Bedrock managed prompts.

The application keeps prompt content in Amazon Bedrock Prompt management and
passes the rendered, versioned template to the bounded AgentCore harness. This
module deliberately owns only prompt retrieval and variable substitution; it
does not invoke a model or grant a prompt authority to perform writes.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Protocol


class PromptManagementError(RuntimeError):
    """Raised when a managed prompt cannot be loaded or rendered safely."""


class PromptRenderer(Protocol):
    def render(self, prompt_arn: str, variables: Mapping[str, str]) -> str: ...


_VARIABLE_PATTERN = re.compile(r"\{\{\s*([A-Za-z0-9_-]+)\s*\}\}")


def _prompt_identifier_and_version(prompt_arn: str) -> tuple[str, str | None]:
    value = str(prompt_arn or "").strip()
    if not value:
        raise PromptManagementError("managed prompt ARN is required")
    resource = value.rsplit(":", 1)[-1]
    if resource.isdigit() and ":prompt/" in value:
        return value.rsplit(":", 1)[0], resource
    return value, None


def _variant_template(response: dict[str, Any]) -> str:
    variants = response.get("variants")
    if not isinstance(variants, list) or not variants:
        raise PromptManagementError("managed prompt did not return a variant")
    default_name = str(response.get("defaultVariant") or "").strip()
    variant = next(
        (
            item
            for item in variants
            if isinstance(item, dict) and (not default_name or item.get("name") == default_name)
        ),
        None,
    )
    if not isinstance(variant, dict):
        variant = next((item for item in variants if isinstance(item, dict)), None)
    configuration = variant.get("templateConfiguration") if isinstance(variant, dict) else None
    configuration = configuration if isinstance(configuration, dict) else {}
    text_configuration = configuration.get("text")
    if isinstance(text_configuration, dict) and text_configuration.get("text"):
        return str(text_configuration["text"])
    raise PromptManagementError("managed prompt variant is not a text template")


def _render_template(template: str, variables: Mapping[str, str]) -> str:
    normalized = {str(key): str(value) for key, value in variables.items()}

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in normalized:
            raise PromptManagementError(f"managed prompt variable is missing: {name}")
        return normalized[name]

    rendered = _VARIABLE_PATTERN.sub(replace, template)
    unresolved = _VARIABLE_PATTERN.findall(rendered)
    if unresolved:
        raise PromptManagementError(f"managed prompt variables remain unresolved: {unresolved}")
    return rendered


class BedrockManagedPromptRenderer:
    """Load immutable prompt versions from the Bedrock build-time endpoint."""

    def __init__(self, *, client: Any = None) -> None:
        if client is None:
            import boto3

            client = boto3.client("bedrock-agent")
        self.client = client
        self._templates: dict[str, str] = {}

    def render(self, prompt_arn: str, variables: Mapping[str, str]) -> str:
        prompt_arn = str(prompt_arn or "").strip()
        template = self._templates.get(prompt_arn)
        if template is None:
            prompt_identifier, prompt_version = _prompt_identifier_and_version(prompt_arn)
            request: dict[str, str] = {"promptIdentifier": prompt_identifier}
            if prompt_version:
                request["promptVersion"] = prompt_version
            try:
                response = self.client.get_prompt(**request)
            except Exception as exc:  # pragma: no cover - AWS service boundary.
                raise PromptManagementError("managed prompt could not be loaded") from exc
            if not isinstance(response, dict):
                raise PromptManagementError("managed prompt returned an unexpected payload")
            template = _variant_template(response)
            self._templates[prompt_arn] = template
        return _render_template(template, variables)

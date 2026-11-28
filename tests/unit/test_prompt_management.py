from __future__ import annotations

import pytest

from integrations.prompt_management import (
    BedrockManagedPromptRenderer,
    PromptManagementError,
    _prompt_identifier_and_version,
)


def test_prompt_version_arn_is_split_for_get_prompt() -> None:
    assert _prompt_identifier_and_version(
        "arn:aws:bedrock:us-east-1:123456789012:prompt/ABC1234567:4"
    ) == ("arn:aws:bedrock:us-east-1:123456789012:prompt/ABC1234567", "4")


def test_managed_prompt_renderer_loads_and_substitutes_a_versioned_template() -> None:
    class FakeBedrockAgent:
        def __init__(self) -> None:
            self.calls: list[dict[str, str]] = []

        def get_prompt(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "defaultVariant": "Default",
                "variants": [
                    {
                        "name": "Default",
                        "templateConfiguration": {
                            "text": {"text": "Route {{route}} for {{question}}."}
                        },
                    }
                ],
            }

    client = FakeBedrockAgent()
    renderer = BedrockManagedPromptRenderer(client=client)
    prompt_arn = "arn:aws:bedrock:us-east-1:123456789012:prompt/ABC1234567:4"

    assert renderer.render(prompt_arn, {"route": "FAQ", "question": "filter help"}) == (
        "Route FAQ for filter help."
    )
    assert renderer.render(prompt_arn, {"route": "CASE", "question": "repair"}) == (
        "Route CASE for repair."
    )
    assert client.calls == [
        {
            "promptIdentifier": "arn:aws:bedrock:us-east-1:123456789012:prompt/ABC1234567",
            "promptVersion": "4",
        }
    ]


def test_managed_prompt_renderer_rejects_missing_variables() -> None:
    class FakeBedrockAgent:
        def get_prompt(self, **kwargs):
            return {
                "variants": [
                    {
                        "name": "Default",
                        "templateConfiguration": {"text": {"text": "{{missing}}"}},
                    }
                ]
            }

    renderer = BedrockManagedPromptRenderer(client=FakeBedrockAgent())
    with pytest.raises(PromptManagementError, match="variable is missing"):
        renderer.render("arn:aws:bedrock:us-east-1:123456789012:prompt/ABC1234567:1", {})

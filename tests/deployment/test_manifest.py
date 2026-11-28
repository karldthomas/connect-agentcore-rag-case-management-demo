import json
from pathlib import Path
from types import SimpleNamespace

import infrastructure.cloudformation.orchestrate as orchestrate
from infrastructure.cloudformation.manifest import load_manifest
from infrastructure.cloudformation.orchestrate import _normalize_callback_url


def test_manifest_is_acyclic_and_preserves_connect_dependencies() -> None:
    manifest = load_manifest(Path("infrastructure/cloudformation/deployment.yaml"))
    ordered = manifest.ordered()
    assert ordered.index("01-state") < ordered.index("06-connect-config")
    assert ordered.index("04-connect") < ordered.index("05-agentcore")
    assert ordered.index("01-state") < ordered.index("05-prompts")
    assert ordered.index("05-prompts") < ordered.index("06-connect-config")
    assert ordered.index("05-agentcore") < ordered.index("06-connect-config")
    assert ordered.index("05-agentcore") < ordered.index("05-connect-ai") < ordered.index("06-connect-config")
    assert manifest.selected(start_stack="06-connect-config") == (
        "06-connect-config",
        "07-workflow",
        "08-application",
        "10-observability",
    )


def test_callback_url_is_normalized_for_cognito_registration() -> None:
    assert _normalize_callback_url("https://demo.example") == "https://demo.example/"
    assert _normalize_callback_url("https://demo.example///") == "https://demo.example/"
    assert _normalize_callback_url("") == ""


def test_sam_artifact_bucket_resolution_is_enabled_by_default() -> None:
    parser = orchestrate._build_parser()
    args = parser.parse_args(["--connect-instance-id", "instance-1"])
    assert args.resolve_s3 is True
    assert args.sam_use_container is True
    disabled = parser.parse_args(["--connect-instance-id", "instance-1", "--no-resolve-s3"])
    assert disabled.resolve_s3 is False
    no_container = parser.parse_args(["--connect-instance-id", "instance-1", "--no-sam-use-container"])
    assert no_container.sam_use_container is False
    prompts_only = parser.parse_args(["--connect-instance-id", "instance-1", "--prompts-only"])
    assert prompts_only.prompts_only is True


def test_prompts_only_deploys_only_the_prompt_stack_with_appconfig_inputs(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class FakeStack:
        id = "05-prompts"
        template = Path("infrastructure/cloudformation/stacks/05-prompts.yaml")

    class FakeManifest:
        def selected(self, stack_id: str | None, start_stack: str | None) -> tuple[str, ...]:
            assert stack_id is None
            assert start_stack is None
            return ("05-prompts",)

        def stack(self, stack_id: str) -> FakeStack:
            assert stack_id == "05-prompts"
            return FakeStack()

        def dependencies(self, stack_id: str) -> tuple[str, ...]:
            assert stack_id == "05-prompts"
            return ("01-state",)

        def stack_name(self, environment: str, stack_id: str, release_id: str) -> str:
            return f"horizon-{environment}-{stack_id}-{release_id}"

    deployment_calls: list[dict[str, str]] = []

    def fake_deploy(*_: object, parameters: dict[str, str], **__: object) -> None:
        deployment_calls.append(dict(parameters))

    def fake_outputs(_client: object, stack_name: str) -> dict[str, str]:
        if "01-state" in stack_name:
            return {
                "AppConfigApplicationId": "app-1",
                "AppConfigEnvironmentId": "env-1",
            }
        return {
            "PromptConfigPath": "/applications/app-1/environments/env-1/configurations/profile-1",
            "KnowledgeIntakePromptArn": "arn:intake-prompt",
        }

    monkeypatch.setattr(orchestrate, "load_manifest", lambda _: FakeManifest())
    monkeypatch.setattr(orchestrate, "_run_prompt_checks", lambda *_: None)
    monkeypatch.setattr(orchestrate, "_validate_templates", lambda *_: None)
    monkeypatch.setattr(orchestrate, "_check_identity", lambda *_: None)
    monkeypatch.setattr(orchestrate, "_aws_client", lambda *_: object())
    monkeypatch.setattr(orchestrate, "_outputs", fake_outputs)
    monkeypatch.setattr(orchestrate, "deploy", fake_deploy)

    args = SimpleNamespace(
        manifest=Path("infrastructure/cloudformation/deployment.yaml"),
        stack=None,
        start_stack=None,
        prompts_only=True,
        context_file=str(tmp_path / "deployment-context.json"),
        environment="dev",
        release_id="prompt-only",
        profile=None,
        region="us-east-1",
        connect_instance_id=None,
        connect_phone_number_id=None,
        connect_phone_number=None,
        connect_media_bucket_arn=None,
        cognito_callback_url=None,
        connect_csr_queue_id=None,
        manage_phone_number=False,
        phone_number_prefix="+1661",
        resolve_s3=False,
        skip_tests=False,
        skip_web=False,
        sam_use_container=True,
        plan=False,
    )

    orchestrate.deploy_all(args)

    assert len(deployment_calls) == 1
    assert deployment_calls[0]["AppConfigApplicationId"] == "app-1"
    assert deployment_calls[0]["AppConfigEnvironmentId"] == "env-1"


def test_deployment_registers_application_url_after_application_stack(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class FakeStack:
        id = "08-application"
        template = Path("infrastructure/cloudformation/stacks/08-application.yaml")

    class FakeManifest:
        def selected(self, stack_id: str | None, start_stack: str | None) -> tuple[str, ...]:
            del stack_id, start_stack
            return ("08-application",)

        def stack(self, stack_id: str) -> FakeStack:
            assert stack_id == "08-application"
            return FakeStack()

        def dependencies(self, stack_id: str) -> tuple[str, ...]:
            assert stack_id == "08-application"
            return ()

        def stack_name(self, environment: str, stack_id: str, release_id: str) -> str:
            return f"horizon-{environment}-{stack_id}-{release_id}"

    outputs = iter(
        (
            {
                "ApplicationApiUrl": "https://demo.lambda-url.us-east-1.on.aws/",
                "CognitoCallbackUrl": "http://localhost:3000/",
            },
            {
                "ApplicationApiUrl": "https://demo.lambda-url.us-east-1.on.aws/",
                "CognitoCallbackUrl": "https://demo.lambda-url.us-east-1.on.aws/",
            },
        )
    )
    deployment_calls: list[dict[str, str]] = []

    def fake_deploy(*_: object, parameters: dict[str, str], **__: object) -> None:
        deployment_calls.append(dict(parameters))

    monkeypatch.setattr(orchestrate, "load_manifest", lambda _: FakeManifest())
    monkeypatch.setattr(orchestrate, "_run_tests", lambda *_: None)
    monkeypatch.setattr(orchestrate, "_build_web", lambda *_: None)
    monkeypatch.setattr(orchestrate, "_validate_templates", lambda *_: None)
    monkeypatch.setattr(orchestrate, "_check_identity", lambda *_: None)
    monkeypatch.setattr(orchestrate, "_aws_client", lambda *_: object())
    monkeypatch.setattr(orchestrate, "_outputs", lambda *_: next(outputs))
    monkeypatch.setattr(orchestrate, "deploy", fake_deploy)

    args = SimpleNamespace(
        manifest=Path("infrastructure/cloudformation/deployment.yaml"),
        stack=None,
        start_stack=None,
        context_file=str(tmp_path / "deployment-context.json"),
        environment="dev",
        release_id="test",
        profile=None,
        region="us-east-1",
        connect_instance_id="instance-1",
        connect_phone_number_id=None,
        connect_phone_number=None,
        connect_media_bucket_arn=None,
        cognito_callback_url=None,
        connect_csr_queue_id=None,
        manage_phone_number=False,
        phone_number_prefix="+1661",
        resolve_s3=False,
        skip_tests=True,
        skip_web=True,
        plan=False,
    )

    result = orchestrate.deploy_all(args)

    assert len(deployment_calls) == 2
    assert "CognitoCallbackUrl" not in deployment_calls[0]
    assert deployment_calls[1]["CognitoCallbackUrl"] == "https://demo.lambda-url.us-east-1.on.aws/"
    assert result["CognitoCallbackUrl"] == "https://demo.lambda-url.us-east-1.on.aws/"


def test_deployment_forwards_agentcore_and_appconfig_outputs_to_connect_config(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class FakeStack:
        def __init__(self, stack_id: str) -> None:
            self.id = stack_id
            self.template = Path(f"infrastructure/cloudformation/stacks/{stack_id}.yaml")

    class FakeManifest:
        def selected(self, stack_id: str | None, start_stack: str | None) -> tuple[str, ...]:
            del stack_id, start_stack
            return ("05-agentcore", "06-connect-config")

        def stack(self, stack_id: str) -> FakeStack:
            return FakeStack(stack_id)

        def dependencies(self, stack_id: str) -> tuple[str, ...]:
            return () if stack_id == "05-agentcore" else ("05-agentcore",)

        def stack_name(self, environment: str, stack_id: str, release_id: str) -> str:
            return f"horizon-{environment}-{stack_id}-{release_id}"

    context_file = tmp_path / "deployment-context.json"
    context_file.write_text(
        json.dumps(
            {
                "CF_OUT_KnowledgeBaseId": "kb-1",
                "CF_OUT_AppConfigApplicationId": "app-1",
                "CF_OUT_AppConfigEnvironmentId": "env-1",
                "CF_OUT_KnowledgeAgentConfigProfileId": "profile-1",
                "CF_OUT_KnowledgeSessionTableName": "sessions",
                "CF_OUT_KnowledgeSessionTableArn": "arn:table:sessions",
            }
        ),
        encoding="utf-8",
    )
    deployment_calls: list[dict[str, str]] = []

    def fake_deploy(*_: object, parameters: dict[str, str], **__: object) -> None:
        deployment_calls.append(dict(parameters))

    monkeypatch.setattr(orchestrate, "load_manifest", lambda _: FakeManifest())
    monkeypatch.setattr(orchestrate, "_run_tests", lambda *_: None)
    monkeypatch.setattr(orchestrate, "_build_web", lambda *_: None)
    monkeypatch.setattr(orchestrate, "_validate_templates", lambda *_: None)
    monkeypatch.setattr(orchestrate, "_check_identity", lambda *_: None)
    monkeypatch.setattr(orchestrate, "_aws_client", lambda *_: object())
    monkeypatch.setattr(
        orchestrate,
        "_outputs",
        lambda _client, stack_name: (
            {
                "KnowledgeAgentHarnessArn": "arn:agent-harness",
                "KnowledgeHarnessArn": "arn:bounded-harness",
                "KnowledgeAgentPromptArn": "arn:agent-prompt",
                "MaintenanceTriagePromptArn": "arn:maintenance-prompt",
                "KnowledgeIntakePromptArn": "arn:intake-prompt",
                "KnowledgeSynthesisPromptArn": "arn:synthesis-prompt",
            }
            if "05-agentcore" in stack_name
            else {}
        ),
    )
    monkeypatch.setattr(orchestrate, "deploy", fake_deploy)

    args = SimpleNamespace(
        manifest=Path("infrastructure/cloudformation/deployment.yaml"),
        stack=None,
        start_stack=None,
        context_file=str(context_file),
        environment="dev",
        release_id="test",
        profile=None,
        region="us-east-1",
        connect_instance_id="instance-1",
        connect_phone_number_id=None,
        connect_phone_number=None,
        connect_media_bucket_arn=None,
        cognito_callback_url=None,
        connect_csr_queue_id=None,
        manage_phone_number=False,
        phone_number_prefix="+1661",
        resolve_s3=False,
        skip_tests=True,
        skip_web=True,
        plan=False,
    )

    orchestrate.deploy_all(args)

    assert deployment_calls[0]["KnowledgeBaseId"] == "kb-1"
    assert deployment_calls[1]["KnowledgeAgentCoreHarnessArn"] == "arn:bounded-harness"
    assert deployment_calls[1]["KnowledgeAgentCoreAgentHarnessArn"] == "arn:agent-harness"
    assert deployment_calls[1]["AppConfigApplicationId"] == "app-1"
    assert deployment_calls[1]["AppConfigEnvironmentId"] == "env-1"
    assert deployment_calls[1]["KnowledgeAgentConfigProfileId"] == "profile-1"
    assert deployment_calls[1]["KnowledgeAgentPromptArn"] == "arn:agent-prompt"

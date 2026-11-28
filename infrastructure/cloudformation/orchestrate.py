"""Manifest-driven Horizon deployment runner."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scripts.seed_knowledge import seed_corpus
from .manifest import Manifest, load_manifest
from .sam_deploy import deploy

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MANIFEST = Path(__file__).with_name("deployment.yaml")
BUILD = Path(__file__).with_name("build")


def _normalize_callback_url(value: str | None) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        return ""
    return normalized.rstrip("/") + "/"


def _run(command: list[str], *, env: dict[str, str], cwd: Path = ROOT) -> None:
    print("+ " + " ".join(command))
    subprocess.run(command, cwd=cwd, env=env, check=True)


def _save_context(path: Path, context: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(sorted(context.items())), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _load_context(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else {}


def _aws_client(service: str, region: str, profile: str | None):
    import boto3

    return boto3.Session(profile_name=profile, region_name=region).client(service)


def _outputs(client: Any, stack_name: str) -> dict[str, str]:
    try:
        response = client.describe_stacks(StackName=stack_name)
    except Exception as exc:
        error_code = getattr(exc, "response", {}).get("Error", {}).get("Code")
        error_message = getattr(exc, "response", {}).get("Error", {}).get("Message", "")
        if error_code == "ValidationError" and "does not exist" in error_message:
            print(f"! dependency stack not deployed yet; continuing without outputs: {stack_name}")
            return {}
        raise
    stack = response["Stacks"][0]
    return {
        str(item["OutputKey"]): str(item["OutputValue"])
        for item in stack.get("Outputs", [])
        if item.get("OutputValue") is not None
    }


def _check_identity(args: argparse.Namespace, env: dict[str, str]) -> None:
    _run(["aws", "sts", "get-caller-identity", "--region", args.region], env=env)


def _build_web(args: argparse.Namespace, env: dict[str, str]) -> None:
    if args.skip_web:
        return
    _run(["npm", "run", "build"], env=env, cwd=ROOT / "apps" / "web")


def _run_tests(args: argparse.Namespace, env: dict[str, str]) -> None:
    if args.skip_tests:
        return
    _run([sys.executable, "-m", "pytest", "-q"], env=env)


def _run_prompt_checks(args: argparse.Namespace, env: dict[str, str]) -> None:
    if args.skip_tests:
        return
    _run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "tests/unit/test_cloudformation_assets.py",
            "tests/deployment/test_manifest.py",
        ],
        env=env,
    )


def _validate_templates(manifest: Manifest, selected: tuple[str, ...], env: dict[str, str]) -> None:
    for stack_id in selected:
        template = manifest.stack(stack_id).template
        if not template.is_file():
            raise FileNotFoundError(f"missing CloudFormation template: {template}")
        _run(["sam", "validate", "--template-file", str(template)], env=env)


def deploy_all(args: argparse.Namespace) -> dict[str, Any]:
    manifest = load_manifest(args.manifest)
    prompts_only = bool(getattr(args, "prompts_only", False))
    if prompts_only and (args.stack or args.start_stack):
        raise ValueError("--prompts-only cannot be combined with --stack or --from")
    selected = (
        ("05-prompts",)
        if prompts_only
        else manifest.selected(args.stack, args.start_stack)
    )
    env = os.environ.copy()
    env.update({"AWS_REGION": args.region, "AWS_DEFAULT_REGION": args.region})
    if args.profile:
        env["AWS_PROFILE"] = args.profile
        for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
            env.pop(key, None)
    context_path = Path(args.context_file) if args.context_file else BUILD / f"deployment-context-{args.environment}.json"
    if not context_path.is_absolute():
        context_path = ROOT / context_path
    context = _load_context(context_path)
    context.update(
        {
            "EnvironmentName": args.environment,
            "ReleaseId": args.release_id,
            "DeploymentContractVersion": "horizon.v1",
            "AWSProfile": args.profile or "default",
            "AWSRegion": args.region,
            "ConnectInstanceId": args.connect_instance_id,
            "ConnectPhoneNumberId": args.connect_phone_number_id or "",
            "ConnectPhoneNumber": args.connect_phone_number or "",
            "ConnectAiAssistantArn": getattr(args, "connect_ai_assistant_arn", "") or "",
            "ConnectInstanceAlias": getattr(args, "connect_instance_alias", "") or "",
            "ConnectMcpIntegrationIdentifier": (
                getattr(args, "connect_mcp_integration_identifier", "")
                or f"horizon-{args.environment}-agentcore-mcp"
            ),
            "ConnectMediaBucketArn": args.connect_media_bucket_arn or "",
            "CognitoCallbackUrl": _normalize_callback_url(
                args.cognito_callback_url or context.get("CognitoCallbackUrl", "")
            ),
            "ConnectCsrQueueId": args.connect_csr_queue_id or "",
            "ManagePhoneNumber": str(args.manage_phone_number).lower(),
            "PhoneNumberPrefix": args.phone_number_prefix,
        }
    )
    if prompts_only:
        _run_prompt_checks(args, env)
    else:
        _run_tests(args, env)
        _build_web(args, env)
    _validate_templates(manifest, selected, env)
    if args.plan:
        print(
            json.dumps(
                {
                    "environment": args.environment,
                    "stacks": list(selected),
                    "context": str(context_path),
                    "connect_instance_id": args.connect_instance_id,
                    "automatic_steps": {
                        "03-knowledge": (
                            "sync corpus and ingest only when changed or not yet complete"
                        ),
                        "08-application": (
                            "register ApplicationApiUrl as Cognito callback and logout URL"
                        ),
                    },
                },
                indent=2,
            )
        )
        _save_context(context_path, context)
        return context
    _check_identity(args, env)
    cloudformation = _aws_client("cloudformation", args.region, args.profile)
    for stack_id in selected:
        stack = manifest.stack(stack_id)
        parameters = {
            "EnvironmentName": args.environment,
            "DeploymentContractVersion": "horizon.v1",
            "ReleaseId": args.release_id,
            "ConnectInstanceId": args.connect_instance_id,
            "ConnectPhoneNumberId": args.connect_phone_number_id or "",
            "ConnectPhoneNumber": args.connect_phone_number or "",
        }
        # Refresh dependency outputs before resolving parameter sources. This
        # matters for targeted retries that start with a saved context that
        # predates one of the dependency stack outputs.
        for dependency in manifest.dependencies(stack_id):
            dependency_name = manifest.stack_name(args.environment, dependency, args.release_id)
            for key, value in _outputs(cloudformation, dependency_name).items():
                context[f"CF_OUT_{key}"] = value
        if stack_id == "05-agentcore":
            knowledge_base_id = str(context.get("CF_OUT_KnowledgeBaseId") or "").strip()
            if knowledge_base_id:
                parameters["KnowledgeBaseId"] = knowledge_base_id
            instance_alias = str(getattr(args, "connect_instance_alias", "") or "").strip()
            if instance_alias:
                parameters["ConnectInstanceAlias"] = instance_alias
            integration_identifier = str(
                context.get("ConnectMcpIntegrationIdentifier") or ""
            ).strip()
            if integration_identifier:
                parameters["ConnectMcpIntegrationIdentifier"] = integration_identifier
        if stack_id == "05-prompts":
            parameter_sources = {
                "AppConfigApplicationId": ("CF_OUT_AppConfigApplicationId",),
                "AppConfigEnvironmentId": ("CF_OUT_AppConfigEnvironmentId",),
            }
            for parameter_name, context_keys in parameter_sources.items():
                value = next(
                    (
                        str(context.get(key) or "").strip()
                        for key in context_keys
                        if str(context.get(key) or "").strip()
                    ),
                    "",
                )
                if value:
                    parameters[parameter_name] = value
        if stack_id == "05-connect-ai":
            parameter_sources = {
                "AgentCoreGatewayUrl": ("CF_OUT_GatewayUrl",),
                "AgentCoreGatewayId": ("CF_OUT_GatewayId",),
                "ConnectAiAssistantArn": ("ConnectAiAssistantArn",),
                "ConnectMcpIntegrationIdentifier": ("ConnectMcpIntegrationIdentifier",),
            }
            for parameter_name, context_keys in parameter_sources.items():
                value = next(
                    (
                        str(context.get(key) or "").strip()
                        for key in context_keys
                        if str(context.get(key) or "").strip()
                    ),
                    "",
                )
                if value:
                    parameters[parameter_name] = value
        if stack_id == "06-connect-config":
            parameters.update(
                {
                    "ManagePhoneNumber": str(args.manage_phone_number).lower(),
                    "PhoneNumberPrefix": args.phone_number_prefix,
                    "ConnectCsrQueueId": args.connect_csr_queue_id or "",
                }
            )
            parameter_sources = {
                "PropertyApiUrl": ("CF_OUT_PropertyApiUrl",),
                "PropertyApiFunctionArn": ("CF_OUT_PropertyApiFunctionArn",),
                "AgentCoreHarnessArn": ("CF_OUT_HarnessArn",),
                "KnowledgeAgentCoreHarnessArn": ("CF_OUT_KnowledgeHarnessArn",),
                "KnowledgeAgentCoreAgentHarnessArn": ("CF_OUT_KnowledgeAgentHarnessArn",),
                "KnowledgeBaseId": ("CF_OUT_KnowledgeBaseId",),
                "KnowledgeSessionTableName": ("CF_OUT_KnowledgeSessionTableName",),
                "KnowledgeSessionTableArn": ("CF_OUT_KnowledgeSessionTableArn",),
                "AppConfigApplicationId": ("CF_OUT_AppConfigApplicationId",),
                "AppConfigEnvironmentId": ("CF_OUT_AppConfigEnvironmentId",),
                "KnowledgeAgentConfigProfileId": ("CF_OUT_KnowledgeAgentConfigProfileId",),
                "PromptConfigPath": ("CF_OUT_PromptConfigPath",),
                "MaintenanceTriagePromptArn": ("CF_OUT_MaintenanceTriagePromptArn",),
                "KnowledgeIntakePromptArn": ("CF_OUT_KnowledgeIntakePromptArn",),
                "KnowledgeSynthesisPromptArn": ("CF_OUT_KnowledgeSynthesisPromptArn",),
                "KnowledgeAgentPromptArn": ("CF_OUT_KnowledgeAgentPromptArn",),
                "ConnectAiAssistantArn": ("CF_OUT_ConnectAiAssistantArn",),
            }
            for parameter_name, context_keys in parameter_sources.items():
                value = next(
                    (
                        str(context.get(key) or "").strip()
                        for key in context_keys
                        if str(context.get(key) or "").strip()
                    ),
                    "",
                )
                if value:
                    parameters[parameter_name] = value
        if stack_id == "08-application":
            parameter_sources = {
                "PropertyApiUrl": ("CF_OUT_PropertyApiUrl",),
                "PropertyApiFunctionArn": ("CF_OUT_PropertyApiFunctionArn",),
                "CasesDomainId": ("CF_OUT_CasesDomainId",),
                "ConnectMediaBucketArn": ("ConnectMediaBucketArn",),
                "CognitoCallbackUrl": ("CognitoCallbackUrl",),
                "AgentCoreGatewayArn": ("CF_OUT_GatewayArn",),
                "AgentCoreHarnessArn": ("CF_OUT_HarnessArn",),
                "AgentCoreMemoryArn": ("CF_OUT_MemoryArn",),
            }
            for parameter_name, context_keys in parameter_sources.items():
                value = next(
                    (
                        str(context.get(key) or "").strip()
                        for key in context_keys
                        if str(context.get(key) or "").strip()
                    ),
                    "",
                )
                if value:
                    parameters[parameter_name] = value
        deploy(
            stack.template,
            stack_name=manifest.stack_name(args.environment, stack_id, args.release_id),
            region=args.region,
            profile=args.profile,
            parameters=parameters,
            resolve_s3=args.resolve_s3,
            use_container=getattr(args, "sam_use_container", True),
        )
        stack_name = manifest.stack_name(args.environment, stack_id, args.release_id)
        for key, value in _outputs(cloudformation, stack_name).items():
            context[f"CF_OUT_{key}"] = value
        context[f"STACK_{stack_id}_NAME"] = stack_name
        _save_context(context_path, context)

        if stack_id == "03-knowledge":
            knowledge_inputs = {
                "bucket": context.get("CF_OUT_KnowledgeBucketName", ""),
                "knowledge_base_id": context.get("CF_OUT_KnowledgeBaseId", ""),
                "data_source_id": context.get("CF_OUT_KnowledgeDataSourceId", ""),
            }
            missing = [name for name, value in knowledge_inputs.items() if not str(value).strip()]
            if missing:
                raise RuntimeError(
                    "03-knowledge did not return required outputs for corpus seeding: "
                    + ", ".join(missing)
                )
            seed_result = seed_corpus(
                bucket=str(knowledge_inputs["bucket"]),
                region=args.region,
                profile=args.profile,
                knowledge_base_id=str(knowledge_inputs["knowledge_base_id"]),
                data_source_id=str(knowledge_inputs["data_source_id"]),
                start_ingestion=True,
                wait=True,
            )
            context["KnowledgeSeed"] = seed_result
            _save_context(context_path, context)
            print(json.dumps({"knowledge_seed": seed_result}, indent=2, sort_keys=True))

        if stack_id == "08-application":
            application_url = _normalize_callback_url(context.get("CF_OUT_ApplicationApiUrl"))
            if not application_url:
                raise RuntimeError("08-application did not return ApplicationApiUrl")
            registered_callback = _normalize_callback_url(context.get("CF_OUT_CognitoCallbackUrl"))
            if registered_callback != application_url:
                callback_parameters = dict(parameters)
                callback_parameters["CognitoCallbackUrl"] = application_url
                print(
                    "+ registering the deployed application Function URL as the Cognito "
                    "callback/logout URL"
                )
                deploy(
                    stack.template,
                    stack_name=stack_name,
                    region=args.region,
                    profile=args.profile,
                    parameters=callback_parameters,
                    resolve_s3=args.resolve_s3,
                    use_container=getattr(args, "sam_use_container", True),
                )
                for key, value in _outputs(cloudformation, stack_name).items():
                    context[f"CF_OUT_{key}"] = value
            context["CognitoCallbackUrl"] = application_url
            _save_context(context_path, context)
    _save_context(context_path, context)
    print(f"Deployment context: {context_path}")
    return context


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--environment", default="dev")
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    parser.add_argument("--release-id", default=datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"))
    parser.add_argument("--context-file")
    parser.add_argument("--stack")
    parser.add_argument("--from", dest="start_stack")
    parser.add_argument("--connect-instance-id", default=os.environ.get("CONNECT_INSTANCE_ID"))
    parser.add_argument(
        "--connect-instance-alias",
        default=os.environ.get("CONNECT_INSTANCE_ALIAS"),
        help="Amazon Connect instance alias used for the AgentCore MCP gateway OIDC discovery URL.",
    )
    parser.add_argument("--connect-phone-number-id", default=os.environ.get("CONNECT_PHONE_NUMBER_ID"))
    parser.add_argument("--connect-phone-number", default=os.environ.get("CONNECT_PHONE_NUMBER"))
    parser.add_argument("--connect-media-bucket-arn", default=os.environ.get("CONNECT_MEDIA_BUCKET_ARN"))
    parser.add_argument("--cognito-callback-url", default=os.environ.get("COGNITO_CALLBACK_URL"))
    parser.add_argument("--connect-csr-queue-id", default=os.environ.get("CONNECT_CSR_QUEUE_ID"))
    parser.add_argument(
        "--connect-ai-assistant-arn",
        default=os.environ.get("CONNECT_AI_ASSISTANT_ARN"),
        help="ARN of the Wisdom Assistant already associated with the Connect instance.",
    )
    parser.add_argument(
        "--connect-mcp-integration-identifier",
        default=os.environ.get("CONNECT_MCP_INTEGRATION_IDENTIFIER"),
        help="Connect Customer MCP integration identifier and AgentCore JWT audience.",
    )
    parser.add_argument("--manage-phone-number", action="store_true")
    parser.add_argument("--phone-number-prefix", default="+1661")
    parser.add_argument(
        "--resolve-s3",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Use SAM's managed S3 artifact bucket (default: enabled).",
    )
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--skip-web", action="store_true")
    parser.add_argument(
        "--prompts-only",
        action="store_true",
        help=(
            "Deploy the independent Bedrock prompt stack and refresh only the Connect runtime configuration; "
            "skip the web build and run focused deployment-contract checks."
        ),
    )
    parser.add_argument(
        "--sam-use-container",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Build SAM functions in Docker containers (default: enabled).",
    )
    parser.add_argument("--plan", action="store_true")
    return parser


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    if not args.connect_instance_id and not args.prompts_only:
        parser.error("--connect-instance-id or CONNECT_INSTANCE_ID is required")
    if not args.connect_instance_alias and not args.prompts_only:
        parser.error("--connect-instance-alias or CONNECT_INSTANCE_ALIAS is required")
    if not args.connect_ai_assistant_arn and not args.prompts_only:
        parser.error("--connect-ai-assistant-arn or CONNECT_AI_ASSISTANT_ARN is required")
    deploy_all(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

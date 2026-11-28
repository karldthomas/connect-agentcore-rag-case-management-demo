"""One-stack CloudFormation/SAM adapter."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path


def _provided_parameters(parameters: dict[str, str]) -> dict[str, str]:
    """Return only parameter overrides with values accepted by SAM CLI."""

    return {
        key: value
        for key, value in parameters.items()
        if value is not None and str(value).strip()
    }


def _run(command: list[str], *, region: str, profile: str | None, cwd: Path | None = None) -> None:
    env = os.environ.copy()
    env["AWS_REGION"] = region
    env["AWS_DEFAULT_REGION"] = region
    if profile:
        env["AWS_PROFILE"] = profile
        for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
            env.pop(key, None)
    subprocess.run(command, check=True, env=env, cwd=cwd)


def deploy(
    template: Path,
    *,
    stack_name: str,
    region: str,
    profile: str | None,
    parameters: dict[str, str],
    resolve_s3: bool = False,
    use_container: bool = True,
) -> None:
    is_sam = "Transform:" in template.read_text(encoding="utf-8")
    deploy_template = template
    root = template.parents[3]
    if is_sam:
        build_root = Path(tempfile.gettempdir()) / "horizon-sam"
        build_name = re.sub(r"[^A-Za-z0-9_.-]", "-", stack_name)
        build_dir = build_root / build_name
        cache_dir = build_root / "cache"
        build_dir.mkdir(parents=True, exist_ok=True)
        cache_dir.mkdir(parents=True, exist_ok=True)
        build_command = [
            "sam",
            "build",
            "--template-file",
            str(template),
            "--build-dir",
            str(build_dir),
            "--cache-dir",
            str(cache_dir),
            "--cached",
        ]
        if use_container:
            build_command.insert(2, "--use-container")
        _run(build_command, region=region, profile=profile, cwd=root)
        deploy_template = build_dir / "template.yaml"
        if not deploy_template.is_file():
            raise RuntimeError(f"SAM build did not produce {deploy_template}")

    command = (
        ["sam", "deploy"]
        if is_sam
        else ["aws", "cloudformation", "deploy"]
    ) + [
        "--template-file",
        str(deploy_template),
        "--stack-name",
        stack_name,
        "--region",
        region,
        "--capabilities",
        "CAPABILITY_IAM",
    ]
    command.append("CAPABILITY_NAMED_IAM")
    command.extend(
        ["--no-confirm-changeset", "--no-fail-on-empty-changeset"]
        if is_sam
        else ["--no-fail-on-empty-changeset"]
    )
    if resolve_s3 and is_sam:
        command.append("--resolve-s3")
    elif is_sam:
        command.append("--resolve-image-repos")
    parameter_overrides = _provided_parameters(parameters)
    if parameter_overrides:
        command.extend(["--parameter-overrides"])
        command.extend(f"{key}={value}" for key, value in sorted(parameter_overrides.items()))
    _run(command, region=region, profile=profile, cwd=root)


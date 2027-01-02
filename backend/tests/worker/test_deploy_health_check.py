"""Deploy Backend names the API function for the shared workflow's health checks.

The shared deploy refuses a `smoke-invoke-function` that is not one of its deploy
targets, and skips the check before the alias moves when the input is empty.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Final, cast

import pytest
import yaml

WORKFLOW: Final[Path] = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "deploy-backend.yml"


def workflow_jobs() -> dict[str, dict[str, object]]:
    """The jobs Deploy Backend declares.

    Returns:
        Each job's definition by its id.
    """
    workflow = cast("dict[str, object]", yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")))
    return cast("dict[str, dict[str, object]]", workflow["jobs"])


def resolved_values(tmp_path: Path, *, production: bool) -> dict[str, str]:
    """Run the zip-gate step's own script and read what it outputs.

    Args:
        tmp_path: Where the step's output file is written.
        production: Whether to resolve production's values instead of staging's.

    Returns:
        Each step output by name.
    """
    steps = cast("list[dict[str, str]]", workflow_jobs()["zip-gate"]["steps"])
    script = next(step["run"] for step in steps if step.get("id") == "values")
    bash = shutil.which("bash")
    jq = shutil.which("jq")
    assert bash is not None
    assert jq is not None
    output = tmp_path / "output"
    subprocess.run(  # noqa: S603
        [bash, "-c", script],
        check=True,
        env={
            "PATH": f"{Path(jq).parent}:/usr/bin:/bin",
            "ENVIRONMENT": "production" if production else "staging",
            "IS_PRODUCTION": "true" if production else "false",
            "STAGING_ENABLED": "true",
            "ARTIFACT_BUCKET": "artifacts",
            "ENV_SLUG": "prod" if production else "staging",
            "GITHUB_OUTPUT": str(output),
        },
    )
    return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize(("production", "slug"), [(False, "staging"), (True, "prod")])
def test_the_health_checked_function_is_the_deployed_api(tmp_path: Path, *, production: bool, slug: str) -> None:
    """Each environment names its own API function, which is one of its deploy targets.

    Args:
        tmp_path: Where the step's output file is written.
        production: Whether production's values are resolved.
        slug: The environment's function name segment.
    """
    values = resolved_values(tmp_path, production=production)
    targets = cast("dict[str, list[str]]", json.loads(values["deploy-targets"]))

    assert values["api-function"] == f"webbpulse-terraform-{slug}-api"
    assert values["api-function"] in targets


def test_the_shared_deploy_receives_the_api_function() -> None:
    """The resolved function name reaches the shared workflow's `smoke-invoke-function`."""
    jobs = workflow_jobs()
    outputs = cast("dict[str, str]", jobs["zip-gate"]["outputs"])
    inputs = cast("dict[str, str]", jobs["zip-deploy"]["with"])

    assert outputs["api-function"] == "${{ steps.values.outputs.api-function }}"
    assert inputs["smoke-invoke-function"] == "${{ needs.zip-gate.outputs.api-function }}"

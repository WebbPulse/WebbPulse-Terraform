"""The deploy workflows put new code live only after the control plane's apply was waited for."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Final

import pytest
import yaml

from app.common.composition.permissions import PERMISSIONS_PATH

WORKFLOWS: Final[Path] = Path(__file__).resolve().parents[3] / ".github" / "workflows"
WAIT_WORKFLOW: Final = "WebbPulse/.github/.github/workflows/plane-apply-wait.yml@v3"


def jobs(workflow: str) -> dict[str, Any]:
    """The jobs of one workflow file."""
    parsed: dict[str, Any] = yaml.safe_load((WORKFLOWS / workflow).read_text())
    found: dict[str, Any] = parsed["jobs"]
    return found


@pytest.mark.parametrize(
    ("workflow", "live_job"),
    [("deploy-backend.yml", "zip-deploy"), ("deploy-runner.yml", "move-environment-tag")],
)
def test_new_code_goes_live_after_the_apply_wait(workflow: str, live_job: str) -> None:
    """The job that puts code live needs the wait, but a failed wait does not stop it."""
    found = jobs(workflow)
    wait = found["plane-apply"]
    assert wait["uses"] == WAIT_WORKFLOW
    assert wait["permissions"] == {"contents": "read", "checks": "read"}
    assert wait["with"]["plane-check-name"] == "webbpulse-terraform"
    assert "'WebbPulse-Terraform' || 'WebbPulse-Terraform-staging'" in wait["with"]["workspace"]
    assert "plane-apply" in found[live_job]["needs"]
    assert "!cancelled()" in found[live_job]["if"]
    assert "plane-apply" not in found[live_job]["if"]


def test_the_backend_deploy_smokes_the_permission_probe() -> None:
    """The deploy's smoke path is the probe, retried for as long as IAM takes to propagate."""
    inputs = jobs("deploy-backend.yml")["zip-deploy"]["with"]
    assert inputs["smoke-invoke-path"] == PERMISSIONS_PATH
    assert inputs["smoke-attempts"] >= 60

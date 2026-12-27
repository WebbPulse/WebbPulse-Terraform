"""Holding a finished plan to the policy sets its bundle carried.

The runner evaluates the policies, but it does not decide whether the run may go on. The
control plane records what each plan bundle carried, and a plan reported as successful
stands only when the uploaded results cover every policy on that record and none of the
mandatory ones failed. Levels are read from the record, never from the results.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal, TypedDict

from pydantic import BaseModel, ValidationError

from app.common.policies.sets import EnforcementLevel

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.common.policies.run_policies import BundlePolicySet
    from app.common.policies.sets import EffectivePolicySet

POLICY_SETS_ATTRIBUTE: Final = "evaluated_policy_sets"
"""The run attribute recording the sets its latest plan bundle carried."""

SET_WITHOUT_POLICIES: Final = "(no policies)"
"""The name the runner reports a set that declares no policy under, always as errored."""

type PolicyFailure = Literal["PolicyCheckFailed", "PolicyOverrideRequired"]


class RecordedPolicySet(TypedDict):
    """One policy set as a run records it.

    Attributes:
        policy_set_id: The set's id.
        name: The set's name.
        levels: Each policy's enforcement level, by policy name.
    """

    policy_set_id: str
    name: str
    levels: dict[str, EnforcementLevel]


class ReportedPolicy(BaseModel):
    """One policy's result as the runner uploads it."""

    policy_set_id: str
    policy_name: str
    enforcement_level: EnforcementLevel
    status: Literal["passed", "failed", "errored"]


class ReportedPolicies(BaseModel):
    """The `policy_results` artifact."""

    run_id: str
    outcome: Literal["passed", "soft_failed", "hard_failed"]
    results: list[ReportedPolicy]


@dataclass(frozen=True)
class PolicyRefusal:
    """Why a plan reported as successful does not stand."""

    error_name: PolicyFailure
    cause: str


def recorded_policy_sets(policy_sets: Sequence[BundlePolicySet | EffectivePolicySet]) -> list[RecordedPolicySet]:
    """What a run records of the sets its plan is judged against.

    Args:
        policy_sets: The sets the bundle carries, or the ones reaching the workspace.

    Returns:
        One entry per set. A set declaring no policy records the placeholder the runner
        reports for it, at the level that set fails at.
    """
    return [
        {
            "policy_set_id": entry["policy_set_id"],
            "name": entry["name"],
            "levels": {policy["name"]: policy["enforcement_level"] for policy in entry["policies"]}
            or {SET_WITHOUT_POLICIES: "soft-mandatory" if entry["overridable"] else "hard-mandatory"},
        }
        for entry in policy_sets
    ]


def _statuses(report: ReportedPolicies) -> Mapping[tuple[str, str], str]:
    """Each policy's status by set id and name, keeping a failure over a pass reported beside it."""
    statuses: dict[tuple[str, str], str] = {}
    for result in report.results:
        key = (result.policy_set_id, result.policy_name)
        if statuses.get(key, "passed") == "passed":
            statuses[key] = result.status
    return statuses


def _read_report(run_id: str, body: bytes | None) -> ReportedPolicies | PolicyRefusal:
    """The uploaded report, or why it cannot be used for `run_id`."""
    if body is None:
        return PolicyRefusal("PolicyCheckFailed", "the runner uploaded no policy results")
    try:
        report = ReportedPolicies.model_validate_json(body)
    except ValidationError:
        return PolicyRefusal("PolicyCheckFailed", "the policy results could not be read")
    if report.run_id != run_id:
        return PolicyRefusal("PolicyCheckFailed", "the policy results belong to another run")
    return report


def _judge(recorded: Sequence[RecordedPolicySet], report: ReportedPolicies) -> PolicyRefusal | None:
    """Why `report` does not clear the recorded sets, or `None` when it does."""
    statuses = _statuses(report)
    expected = [
        (f"{entry['name']}/{policy}", level, statuses.get((entry["policy_set_id"], policy)))
        for entry in recorded
        for policy, level in entry["levels"].items()
    ]
    missing = [name for name, _, status in expected if status is None]
    if missing:
        return PolicyRefusal("PolicyCheckFailed", f"the policy results leave out {', '.join(missing)}")
    blocking = [(name, level, status) for name, level, status in expected if status != "passed" and level != "advisory"]
    if blocking:
        hard = any(level == "hard-mandatory" for _, level, _ in blocking)
        return PolicyRefusal(
            "PolicyCheckFailed" if hard else "PolicyOverrideRequired",
            ", ".join(f"{name} {status}" for name, _, status in blocking),
        )
    if report.outcome != "passed":
        return PolicyRefusal("PolicyCheckFailed", f"the policy results report {report.outcome}")
    return None


def refuse_plan(run_id: str, recorded: Sequence[RecordedPolicySet], body: bytes | None) -> PolicyRefusal | None:
    """Why a successful plan must be refused, or `None` when its policies let it stand.

    Args:
        run_id: The run the plan belongs to.
        recorded: The sets the run recorded.
        body: The uploaded `policy_results` artifact, `None` when there is none.

    Returns:
        `PolicyCheckFailed` when the results are missing, unreadable, for another run or
        incomplete, or a hard-mandatory policy did not pass. `PolicyOverrideRequired`
        when only soft-mandatory policies did not.
    """
    if not recorded:
        return None
    report = _read_report(run_id, body)
    return report if isinstance(report, PolicyRefusal) else _judge(recorded, report)


__all__ = [
    "POLICY_SETS_ATTRIBUTE",
    "SET_WITHOUT_POLICIES",
    "PolicyRefusal",
    "RecordedPolicySet",
    "recorded_policy_sets",
    "refuse_plan",
]

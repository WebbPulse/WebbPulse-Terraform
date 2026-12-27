"""The run state machine's plan outcome, read from the definition terraform deploys.

The `PlanOutcome` choice is evaluated here against the output the API hands the
plan task, so a change to either side that stops a plan with changes reaching its
apply fails a test rather than a run.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Final

import pytest

DEFINITION: Final = Path(__file__).resolve().parents[4] / "terraform" / "state_machines" / "run.asl.json"
PLACEHOLDER: Final = re.compile(r"\$\{\w+\}")
NO_COUNTS: Final = {"add": 0, "change": 0, "destroy": 0}


def plan_outcome() -> dict[str, Any]:
    """The `PlanOutcome` choice state, with the template's placeholders filled."""
    states = json.loads(PLACEHOLDER.sub("0", DEFINITION.read_text()))["States"]
    return states["PlanOutcome"]


def lookup(document: dict[str, Any], path: str) -> tuple[bool, Any]:
    """Whether a `$.a.b` path is present in the document, and its value when it is."""
    current: Any = document
    for key in path.removeprefix("$.").split("."):
        if not isinstance(current, dict) or key not in current:
            return False, None
        current = current[key]
    return True, current


def matches(rule: dict[str, Any], document: dict[str, Any]) -> bool:
    """Evaluate one choice rule the way Step Functions does, for the operators the definition uses.

    Raises:
        KeyError: A comparison read a variable the document lacks, which Step
            Functions fails the execution for.
        ValueError: The rule uses an operator this evaluator does not know.
    """
    if "And" in rule:
        return all(matches(inner, document) for inner in rule["And"])
    present, value = lookup(document, rule["Variable"])
    if "IsPresent" in rule:
        return present is rule["IsPresent"]
    if not present:
        raise KeyError(rule["Variable"])
    if "BooleanEquals" in rule:
        return value is rule["BooleanEquals"]
    if "NumericEquals" in rule:
        return value == rule["NumericEquals"]
    msg = f"unsupported choice rule {sorted(rule)}"
    raise ValueError(msg)


def next_state(document: dict[str, Any]) -> str:
    """The state `PlanOutcome` moves an execution with this input to."""
    choice = plan_outcome()
    for rule in choice["Choices"]:
        if matches(rule, document):
            return rule["Next"]
    return choice["Default"]


@pytest.mark.parametrize(
    ("plan_only", "plan", "expected"),
    [
        (False, {"exit_code": 0, "changes": NO_COUNTS, "has_changes": True}, "AwaitConfirmation"),
        (False, {"exit_code": 0, "changes": NO_COUNTS, "has_changes": False}, "MarkPlannedAndFinished"),
        (False, {"exit_code": 0, "changes": {**NO_COUNTS, "add": 1}, "has_changes": True}, "AwaitConfirmation"),
        (True, {"exit_code": 0, "changes": NO_COUNTS, "has_changes": True}, "MarkPlannedAndFinished"),
        (False, {"exit_code": 0, "changes": NO_COUNTS}, "MarkPlannedAndFinished"),
        (False, {"exit_code": 0, "changes": {**NO_COUNTS, "destroy": 2}}, "AwaitConfirmation"),
    ],
    ids=["outputs-only", "nothing", "resources", "plan-only", "older-api-nothing", "older-api-resources"],
)
def test_the_plan_outcome_follows_the_reported_changes(plan_only, plan, expected) -> None:
    """A plan with changes, outputs included, waits for its apply; anything else finishes."""
    assert next_state({"plan_only": plan_only, "plan": plan}) == expected

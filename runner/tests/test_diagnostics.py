"""Reading a failed phase's error diagnostics from its transcript, and reporting them."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx
import pytest

from app.api import RunnerApi
from app.diagnostics import ELLIPSIS, parse_diagnostics
from app.main import report_failure, run
from app.models import (
    DIAGNOSTIC_DETAIL_MAX_LENGTH,
    DIAGNOSTIC_LOCATION_MAX_LENGTH,
    DIAGNOSTIC_SUMMARY_MAX_LENGTH,
    MAX_DIAGNOSTICS,
    Diagnostic,
    PhaseResult,
)
from tests.conftest import RUN_ID, RUN_TOKEN, ApiRecorder, bundle_payload, make_clients, make_env, make_transport

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

PRECONDITION = [
    "$ terraform plan -input=false",
    "null_resource.gate: Refreshing state... [id=1]",
    "Planning failed. Terraform encountered an error while generating this plan.",
    "",
    "Error: Resource precondition failed",
    "",
    "  with null_resource.gate,",
    '  on main.tf line 12, in resource "null_resource" "gate":',
    "  12:     condition     = var.replicas > 1",
    "    ├────────────────",
    "    │ var.replicas is 0",
    "",
    "At least two replicas are required in production.",
    "",
]


def test_a_precondition_failure_keeps_its_location_and_message() -> None:
    """The `with` and `on` lines become the address and location, and the error message is the detail."""
    [diagnostic] = parse_diagnostics(PRECONDITION)

    assert diagnostic == Diagnostic(
        summary="Resource precondition failed",
        detail="At least two replicas are required in production.",
        address="null_resource.gate",
        filename="main.tf",
        line=12,
        log_line=5,
    )


def test_snippet_and_expression_values_never_reach_the_detail() -> None:
    """The configuration the engine quotes, and the values of its expressions, are left out."""
    [diagnostic] = parse_diagnostics(PRECONDITION)

    assert "condition" not in diagnostic.detail
    assert "var.replicas is 0" not in diagnostic.detail


def test_a_provider_timeout_keeps_its_address() -> None:
    """An error from a provider names the resource it was for."""
    lines = [
        "$ terraform apply -input=false -lock-timeout=120s plan.tfplan",
        "aws_db_instance.main: Still creating... [40m0s elapsed]",
        "",
        "Error: waiting for RDS DB Instance (main) create: context deadline exceeded",
        "",
        "  with aws_db_instance.main,",
        '  on database.tf line 1, in resource "aws_db_instance" "main":',
        '   1: resource "aws_db_instance" "main" {',
        "",
    ]

    [diagnostic] = parse_diagnostics(lines)

    assert diagnostic.summary == "waiting for RDS DB Instance (main) create: context deadline exceeded"
    assert diagnostic.address == "aws_db_instance.main"
    assert (diagnostic.filename, diagnostic.line) == ("database.tf", 1)
    assert diagnostic.detail == ""
    assert diagnostic.log_line == 4


def test_every_error_is_kept_in_order() -> None:
    """Several diagnostics each keep their own detail, which ends where the next starts."""
    lines = [
        "Error: Missing required argument",
        "",
        '  on main.tf line 3, in module "network":',
        '   3: module "network" {',
        "",
        'The argument "cidr" is required, but no definition was found.',
        "",
        "Error: Unsupported attribute",
        "",
        "  on outputs.tf line 2:",
        "   2:   value = module.network.vpc",
        "",
        'This object does not have an attribute named "vpc".',
        "Did you mean vpc_id?",
    ]

    first, second = parse_diagnostics(lines)

    assert first.summary == "Missing required argument"
    assert first.detail == 'The argument "cidr" is required, but no definition was found.'
    assert first.address is None
    assert (first.filename, first.line, first.log_line) == ("main.tf", 3, 1)
    assert second.summary == "Unsupported attribute"
    assert second.detail == 'This object does not have an attribute named "vpc".\nDid you mean vpc_id?'
    assert (second.filename, second.line, second.log_line) == ("outputs.tf", 2, 8)


def test_the_box_framed_form_is_read_the_same_way() -> None:
    """A diagnostic framed in `╷`, `│ ` and `╵` reads as its plain form, and the box's end ends it."""
    lines = [
        "╷",
        "│ Error: Invalid count argument",
        "│ ",
        '│   on main.tf line 4, in resource "aws_instance" "web":',
        "│    4:   count = length(var.names)",
        "│     ├────────────────",
        "│     │ var.names is a list of string, known only after apply",
        "│ ",
        '│ The "count" value depends on resource attributes that cannot be determined',
        "│ until apply.",
        "╵",
        "Releasing state lock. This may take a few moments...",
    ]

    [diagnostic] = parse_diagnostics(lines)

    assert diagnostic.summary == "Invalid count argument"
    assert (diagnostic.filename, diagnostic.line, diagnostic.log_line) == ("main.tf", 4, 2)
    assert diagnostic.detail == (
        'The "count" value depends on resource attributes that cannot be determined\nuntil apply.'
    )


def test_warnings_are_skipped() -> None:
    """A warning and its detail are left out, and an error after it is still read."""
    lines = [
        "Warning: Deprecated attribute",
        "",
        "  on main.tf line 9:",
        "   9:   name = aws_s3_bucket.logs.acl",
        "",
        "The attribute is deprecated.",
        "",
        "Error: No valid credential sources found",
        "",
        "Please see the provider documentation.",
    ]

    [diagnostic] = parse_diagnostics(lines)

    assert diagnostic.summary == "No valid credential sources found"
    assert diagnostic.detail == "Please see the provider documentation."


def test_two_blank_lines_end_the_detail() -> None:
    """Whatever follows two blank lines belongs to no diagnostic, and a single blank keeps paragraphs."""
    lines = ["Error: Boom", "", "first paragraph", "", "second paragraph", "", "", "unrelated engine output"]

    [diagnostic] = parse_diagnostics(lines)

    assert diagnostic.detail == "first paragraph\n\nsecond paragraph"


def test_cloudwatch_blank_lines_count_as_blank() -> None:
    """CloudWatch stores an empty line as a space, which reads as blank."""
    [diagnostic] = parse_diagnostics(["Error: Boom", " ", "the detail", " ", " ", "after"])

    assert diagnostic.detail == "the detail"


def test_runner_lines_are_never_part_of_a_detail() -> None:
    """A note the runner writes ends the detail rather than joining it."""
    lines = ["Error: Boom", "", "the detail", "credentials refreshed until 2026-12-16T12:00:00Z", "more"]

    [diagnostic] = parse_diagnostics(lines)

    assert diagnostic.detail == "the detail"


def test_only_the_last_subcommand_counts() -> None:
    """An init that failed and was retried leaves nothing once a later subcommand runs."""
    lines = [
        "$ terraform init -input=false",
        "Error: Failed to query available provider packages",
        "",
        "502 Bad Gateway",
        "registry.terraform.io failed (502); running init again in 5s",
        "$ terraform init -input=false",
        "Terraform has been successfully initialized!",
        "$ terraform plan -input=false",
        "Error: Invalid reference",
    ]

    [diagnostic] = parse_diagnostics(lines)

    assert diagnostic.summary == "Invalid reference"
    assert diagnostic.log_line == 9


def test_fields_are_cut_to_their_bounds() -> None:
    """Every field is cut to the API's bound, ending in an ellipsis, so the API never refuses the result."""
    long_address = "module." + "a" * 400
    long_file = "b" * 400 + ".tf"
    lines = [
        "Error: " + "s" * 500,
        "",
        f"  with {long_address},",
        f"  on {long_file} line 7:",
        "   7: x",
        "",
        *(["d" * 100] * 30),
    ]

    [diagnostic] = parse_diagnostics(lines)

    assert len(diagnostic.summary) == DIAGNOSTIC_SUMMARY_MAX_LENGTH
    assert len(diagnostic.detail) == DIAGNOSTIC_DETAIL_MAX_LENGTH
    assert diagnostic.address is not None
    assert len(diagnostic.address) == DIAGNOSTIC_LOCATION_MAX_LENGTH
    assert diagnostic.filename is not None
    assert len(diagnostic.filename) == DIAGNOSTIC_LOCATION_MAX_LENGTH
    assert diagnostic.summary.endswith(ELLIPSIS)
    assert diagnostic.detail.endswith(ELLIPSIS)


def test_at_most_twenty_diagnostics_are_kept() -> None:
    """A phase reporting more errors keeps the first `MAX_DIAGNOSTICS`."""
    lines = [line for index in range(30) for line in (f"Error: error {index}", "")]

    found = parse_diagnostics(lines)

    assert len(found) == MAX_DIAGNOSTICS
    assert found[0].summary == "error 0"
    assert found[-1].summary == f"error {MAX_DIAGNOSTICS - 1}"


def test_a_transcript_without_errors_has_no_diagnostics() -> None:
    """A clean transcript yields nothing."""
    assert parse_diagnostics(["$ terraform plan", "No changes. Your infrastructure matches the configuration."]) == []


@pytest.mark.usefixtures("aws")
def test_a_failed_plan_posts_its_diagnostics(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """A plan exiting 1 posts the diagnostics it printed beside `PlanFailed`, with their log lines."""
    fake_engine(plan_exit=1, plan_output="\n".join(PRECONDITION[3:]))
    recorder = ApiRecorder()
    clients = make_clients(make_transport(bundle_payload(run_role_arn), config_tarball, recorder))

    assert run(make_env("plan"), clients, tmp_path) == 1

    [result] = recorder.phase_results
    assert result["error_name"] == "PlanFailed"
    [diagnostic] = result["diagnostics"]
    assert diagnostic["summary"] == "Resource precondition failed"
    assert diagnostic["address"] == "null_resource.gate"
    assert diagnostic["detail"] == "At least two replicas are required in production."
    assert diagnostic["log_line"] > 1


@pytest.mark.usefixtures("aws")
def test_a_failed_plan_without_errors_sends_no_diagnostics_key(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> None:
    """With nothing parsed, the payload is what an API that predates diagnostics reads."""
    fake_engine(plan_exit=1)
    recorder = ApiRecorder()
    clients = make_clients(make_transport(bundle_payload(run_role_arn), config_tarball, recorder))

    assert run(make_env("plan"), clients, tmp_path) == 1

    [result] = recorder.phase_results
    assert result["error_name"] == "PlanFailed"
    assert "diagnostics" not in result


def test_a_refused_report_is_posted_again_without_its_diagnostics() -> None:
    """An API refusing the diagnostics still learns the failure's name and cause."""
    posted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/runner-token"):
            return httpx.Response(200, json={"run_token": RUN_TOKEN})
        body: dict[str, object] = json.loads(request.content)
        posted.append(body)
        return httpx.Response(401 if "diagnostics" in body else 204)

    env = make_env("plan")
    api = RunnerApi(env, httpx.Client(transport=httpx.MockTransport(handler)))
    api.exchange_token({})
    found = [Diagnostic(summary="Boom", log_line=3)]

    report_failure(env, api, "PlanFailed", "plan exited 1", found)

    assert [("diagnostics" in body, body["error_name"]) for body in posted] == [
        (True, "PlanFailed"),
        (False, "PlanFailed"),
    ]


def test_a_phase_result_leaves_out_empty_diagnostics_and_unset_locations() -> None:
    """Only the fields a diagnostic has are posted."""
    posted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content))
        return httpx.Response(204)

    api = RunnerApi(make_env("plan"), httpx.Client(transport=httpx.MockTransport(handler)))
    api.post_phase_result(PhaseResult(run_id=RUN_ID, phase="plan", exit_code=0))
    api.post_phase_result(
        PhaseResult(run_id=RUN_ID, phase="plan", exit_code=1, diagnostics=[Diagnostic(summary="Boom", log_line=2)])
    )

    assert "diagnostics" not in posted[0]
    assert posted[1]["diagnostics"] == [{"summary": "Boom", "detail": "", "log_line": 2}]

"""Reporting VCS runs to GitHub: check runs, the aggregate check and the PR comment.

GitHub is replaced at the HTTP layer with `httpx.MockTransport`, so the real App
client signs a real App JWT, exchanges it for an installation token and sends the
real check run and comment calls. Runs and workspaces are written straight into
moto's tables, since what is under test is what a stored run reports, not how it
got there.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import boto3
import httpx
import pytest
from boto3.dynamodb.types import TypeSerializer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from vcs_helpers import BASE_SHA, HEAD_SHA, MERGE_SHA, REPO, REPOSITORY_ID
from webbpulse.dynamodb import new_ulid

from app.common.composition import settings as settings_module
from app.common.db import repositories
from app.common.db.tables import RUNS_COLLECTION
from app.common.github import loader
from app.domains.runs import check_text, reconcile, reporting
from app.domains.runs import service as runs_service
from app.domains.runs.consumers import dispatch, reports
from tests.conftest import ARTIFACTS_BUCKET, REGION, RUNNER_LOG_GROUP

if TYPE_CHECKING:
    from collections.abc import Iterator

APP_ID = 5150
INSTALLATION_ID = 777
FRONTEND = "https://staging.terraform.example.com"
PUSH_SHA = "d" * 40
OTHER_SHA = "e" * 40
CHECK = reporting.CHECK_NAME


@dataclass
class FakeGitHub:
    """The calls reporting makes, answered from plain dictionaries."""

    parents: dict[str, list[str]] = field(default_factory=dict)
    pull_heads: dict[int, str] = field(default_factory=dict)
    pull_commits: dict[int, list[str]] = field(default_factory=dict)
    compare: dict[str, str] = field(default_factory=dict)
    check_runs: list[dict[str, Any]] = field(default_factory=list)
    comments: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    messages: dict[str, str] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    pulls: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    failure: int | None = None
    retire_failure: int | None = None
    """Answers a PATCH that only rewrites a completed check's output with this status."""

    def writes(self) -> list[tuple[str, str]]:
        """Every non-GET call against a repository, as method and path."""
        return [
            (request.method, request.url.path)
            for request in self.requests
            if request.method != "GET" and request.url.path.startswith("/repos/")
        ]

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0912, PLR0911, C901
        """Answer one request as GitHub would."""
        self.requests.append(request)
        if self.failure is not None:
            return httpx.Response(self.failure, json={"message": "failed"})
        path = request.url.path
        base = f"/repos/{REPO}"
        if re.fullmatch(r"/app/installations/\d+/access_tokens", path):
            return httpx.Response(201, json={"token": "ghs_test", "expires_at": "2099-01-01T00:00:00Z"})
        if path == f"{base}/installation":
            return httpx.Response(200, json={"id": INSTALLATION_ID})
        if match := re.fullmatch(rf"{base}/compare/(.+)\.\.\.(\w+)", path):
            status = self.compare.get(match.group(2))
            return httpx.Response(200, json={"status": status}) if status else httpx.Response(404, json={})
        if match := re.fullmatch(rf"{base}/commits/(\w+)/check-runs", path):
            name = request.url.params.get("check_name")
            found = [run for run in self.check_runs if run["head_sha"] == match.group(1) and run["name"] == name]
            return httpx.Response(200, json={"total_count": len(found), "check_runs": found})
        if match := re.fullmatch(rf"{base}/commits/(\w+)/pulls", path):
            listed = self.pulls.get(match.group(1))
            return httpx.Response(200, json=listed) if listed is not None else httpx.Response(404, json={})
        if match := re.fullmatch(rf"{base}/commits/(\w+)", path):
            sha = match.group(1)
            parents = self.parents.get(sha)
            if parents is None and sha not in self.messages:
                return httpx.Response(404, json={})
            return httpx.Response(
                200,
                json={
                    "sha": sha,
                    "parents": [{"sha": parent} for parent in parents or []],
                    "commit": {"message": self.messages.get(sha, "Merge")},
                },
            )
        if match := re.fullmatch(rf"{base}/pulls/(\d+)/commits", path):
            return httpx.Response(200, json=[{"sha": sha} for sha in self.pull_commits.get(int(match.group(1)), [])])
        if match := re.fullmatch(rf"{base}/pulls/(\d+)", path):
            head = self.pull_heads.get(int(match.group(1)))
            return httpx.Response(200, json={"head": {"sha": head}}) if head else httpx.Response(404, json={})
        if path == f"{base}/check-runs" and request.method == "POST":
            body = json.loads(request.content)
            created = {"id": len(self.check_runs) + 1, "app": {"id": APP_ID}, "conclusion": None} | body
            self.check_runs.append(created)
            return httpx.Response(201, json=created)
        if (match := re.fullmatch(rf"{base}/check-runs/(\d+)", path)) and request.method == "PATCH":
            [found] = [run for run in self.check_runs if run["id"] == int(match.group(1))]
            body = json.loads(request.content)
            if found["status"] == "completed":
                if self.retire_failure is not None and set(body) == {"output"}:
                    return httpx.Response(self.retire_failure, json={"message": "failed"})
                body = {key: value for key, value in body.items() if key not in ("status", "conclusion")}
            found.update(body)
            return httpx.Response(200, json=found)
        if match := re.fullmatch(rf"{base}/issues/(\d+)/comments", path):
            listed = self.comments.setdefault(int(match.group(1)), [])
            if request.method == "GET":
                return httpx.Response(200, json=listed)
            created = {"id": 900 + len(listed), "user": {"type": "Bot"}, "html_url": "https://x"}
            created |= json.loads(request.content)
            listed.append(created)
            return httpx.Response(201, json=created)
        if (match := re.fullmatch(rf"{base}/issues/comments/(\d+)", path)) and request.method == "PATCH":
            for listed in self.comments.values():
                for comment in listed:
                    if comment["id"] == int(match.group(1)):
                        comment.update(json.loads(request.content))
                        return httpx.Response(200, json=comment)
        return httpx.Response(404, json={"message": "Not Found"})

    def named(self, name: str) -> list[dict[str, Any]]:
        """The check runs with this name, oldest first."""
        return [run for run in self.check_runs if run["name"] == name]


@pytest.fixture(scope="session")
def private_key_pem() -> str:
    """One RSA key for the whole session."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch, private_key_pem: str) -> Iterator[FakeGitHub]:
    """A configured App talking to a fake GitHub."""
    fake = FakeGitHub()
    monkeypatch.setattr(reporting, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(fake.handle)))
    monkeypatch.setenv("GITHUB_APP_ID", str(APP_ID))
    monkeypatch.setenv("GITHUB_PRIVATE_KEY", private_key_pem)
    monkeypatch.setenv("IDENTITY_FRONTEND_BASE_URL", FRONTEND)
    settings_module.reset_settings_cache()
    loader.invalidate()
    yield fake
    loader.invalidate()
    settings_module.reset_settings_cache()


def bind(settings: Any, workspace_id: str, name: str) -> None:
    """A workspace bound to the test repository by id."""
    repositories.workspaces(settings).put(
        {
            "workspace_id": workspace_id,
            "name": name,
            "vcs_repo": REPO,
            "vcs_repo_key": REPO.lower(),
            "vcs_repository_id": REPOSITORY_ID,
        }
    )


def store_run(settings: Any, run_id: str, workspace_id: str, status: str, **fields: Any) -> dict[str, Any]:
    """Write one run row, a push run unless `source` says otherwise."""
    source = fields.pop("source", "vcs_push")
    if source == "vcs_pr":
        vcs = {
            "repo": REPO,
            "repository_id": REPOSITORY_ID,
            "sha": MERGE_SHA,
            "ref": "refs/pull/7/merge",
            "pr_number": 7,
            "head_sha": fields.pop("head_sha", HEAD_SHA),
            "base_sha": BASE_SHA,
        }
    else:
        vcs = {
            "repo": REPO,
            "repository_id": REPOSITORY_ID,
            "sha": PUSH_SHA,
            "ref": "refs/heads/main",
            "branch": "main",
        }
    item = {
        "run_id": run_id,
        "workspace_id": workspace_id,
        "status": status,
        "plan_only": source == "vcs_pr",
        "source": source,
        "vcs": vcs,
        "message": "Push of ddddddd to main",
        "created_at": fields.pop("created_at", f"2026-09-26T00:00:0{run_id[-1]}Z"),
    } | fields
    repositories.runs(settings).put(item)
    return item


def set_status(settings: Any, run_id: str, status: str, **fields: Any) -> None:
    """Move a stored run to `status`."""
    row = repositories.runs(settings).get({"run_id": run_id}) or {}
    repositories.runs(settings).put(dict(row) | {"status": status} | fields)


@pytest.fixture
def push_ready(github: FakeGitHub, settings: Any) -> FakeGitHub:
    """One bound workspace, and a pushed commit the branch contains."""
    github.compare[PUSH_SHA] = "identical"
    bind(settings, "ws-1", "network")
    return github


@pytest.fixture
def pr_ready(github: FakeGitHub, settings: Any) -> FakeGitHub:
    """One bound workspace, and a pull request whose merge commit's head is `HEAD_SHA`."""
    github.parents[MERGE_SHA] = [BASE_SHA, HEAD_SHA]
    github.pull_heads[7] = HEAD_SHA
    github.pull_commits[7] = [HEAD_SHA]
    bind(settings, "ws-1", "network")
    return github


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("pending", ("queued", None, "Run queued")),
        ("planning", ("in_progress", None, "Planning")),
        ("planned", ("in_progress", None, "Planned")),
        ("applying", ("in_progress", None, "Applying")),
        ("awaiting_confirmation", ("completed", "action_required", "Run pending confirmation")),
        ("applied", ("completed", "success", "Applied")),
        ("planned_and_finished", ("completed", "success", "Planned and finished")),
        ("errored", ("completed", "failure", "Run errored")),
        ("cancelled", ("completed", "cancelled", "Run cancelled")),
        ("discarded", ("completed", "neutral", "Run discarded")),
    ],
)
def test_each_status_maps_to_a_check_state(status, expected):
    """The check run status, conclusion and title for every run status."""
    state = reporting.check_state({"status": status})
    assert (state.status, state.conclusion, state.title) == expected


def test_counts_are_worded_like_hcp_terraform():
    """Planned counts, no changes, and an apply's own counts once applied."""
    assert reporting.counts_line({"status": "planning"}) == "Plan not finished yet."
    assert reporting.counts_line({"status": "errored"}) == "Plan did not finish."
    planned = {"status": "planned_and_finished", "changes": {"add": 2, "change": 1, "destroy": 0}}
    assert reporting.counts_line(planned) == "Terraform plan: 2 to add, 1 to change, 0 to destroy."
    assert reporting.counts_line({"status": "planned", "changes": {"add": 0}}) == "Terraform plan: no changes."
    applied = planned | {"status": "applied", "apply_changes": {"add": 2, "change": 1, "destroy": 0}}
    assert reporting.counts_line(applied) == "Apply: 2 added, 1 changed, 0 destroyed."


def test_a_queued_push_run_creates_its_check_and_the_aggregate(push_ready, settings):
    """Both land on the pushed commit, the workspace check linking to the SPA run page."""
    store_run(settings, "run-1", "ws-1", "pending")
    assert reporting.report_run("run-1", settings=settings) is True

    [own] = push_ready.named("webbpulse-terraform/network")
    assert own["head_sha"] == PUSH_SHA
    assert own["status"] == "queued"
    assert own["external_id"] == "run-1"
    assert own["details_url"] == f"{FRONTEND}/workspaces/ws-1/runs/run-1"
    assert own["output"]["title"] == "Run queued"
    [overall] = push_ready.named("webbpulse-terraform")
    assert overall["status"] == "in_progress"
    assert "| network |" in overall["output"]["summary"]


def test_each_transition_updates_the_same_check(push_ready, settings):
    """No second check run is created, and the apply's counts reach the summary."""
    store_run(settings, "run-1", "ws-1", "planning")
    reporting.report_run("run-1", settings=settings)
    set_status(settings, "run-1", "applied", apply_changes={"add": 1, "change": 0, "destroy": 0})
    reporting.report_run("run-1", settings=settings)

    [own] = push_ready.named("webbpulse-terraform/network")
    assert (own["status"], own["conclusion"]) == ("completed", "success")
    assert own["output"]["summary"].startswith("Apply: 1 added, 0 changed, 0 destroyed.")
    [overall] = push_ready.named("webbpulse-terraform")
    assert (overall["status"], overall["conclusion"]) == ("completed", "success")


def test_a_held_push_run_asks_for_action_then_a_new_check_carries_the_apply(push_ready, settings, caplog):
    """`action_required` while held; once confirmed, new checks of the same names show progress.

    GitHub keeps a completed check completed, so the held checks keep their
    conclusion, are retired with a pointer to their successors, and the apply's
    later transitions update the new checks in place.
    """
    caplog.set_level(logging.INFO, logger=reporting.__name__)
    store_run(settings, "run-1", "ws-1", "awaiting_confirmation", changes={"add": 3, "change": 0, "destroy": 1})
    reporting.report_run("run-1", settings=settings)
    [held] = push_ready.named("webbpulse-terraform/network")
    assert (held["status"], held["conclusion"]) == ("completed", "action_required")
    assert held["output"]["title"] == "Run pending confirmation"
    assert held["output"]["summary"] == "Terraform plan: 3 to add, 0 to change, 1 to destroy."
    [overall] = push_ready.named("webbpulse-terraform")
    assert overall["conclusion"] == "action_required"

    set_status(settings, "run-1", "applying")
    assert reporting.report_run("run-1", settings=settings) is True
    old, applying = push_ready.named("webbpulse-terraform/network")
    assert old["id"] == held["id"]
    assert (old["status"], old["conclusion"]) == ("completed", "action_required")
    assert old["output"]["title"] == reporting.SUPERSEDED.title
    assert (applying["status"], applying["conclusion"], applying["external_id"]) == ("in_progress", None, "run-1")
    assert applying["output"]["title"] == "Applying"
    old_overall, new_overall = push_ready.named("webbpulse-terraform")
    assert (old_overall["status"], old_overall["conclusion"]) == ("completed", "action_required")
    assert (new_overall["status"], new_overall["conclusion"]) == ("in_progress", None)
    replaced = [record for record in caplog.records if getattr(record, "event", "") == "runs.report.check_replaced"]
    assert {getattr(record, "check_name", "") for record in replaced} == {"webbpulse-terraform/network", CHECK}

    set_status(settings, "run-1", "applied", apply_changes={"add": 3, "change": 0, "destroy": 1})
    reporting.report_run("run-1", settings=settings)
    _, applied = push_ready.named("webbpulse-terraform/network")
    assert (applied["id"], applied["status"], applied["conclusion"]) == (applying["id"], "completed", "success")
    _, finished = push_ready.named("webbpulse-terraform")
    assert (finished["id"], finished["conclusion"]) == (new_overall["id"], "success")
    assert [method for method, path in push_ready.writes() if path.endswith("/check-runs")] == ["POST"] * 4


def test_a_retirement_github_refuses_still_reports(push_ready, settings):
    """The new check is what matters, so a refused retirement of the old one is dropped."""
    push_ready.retire_failure = 422
    store_run(settings, "run-1", "ws-1", "awaiting_confirmation", changes={"add": 1, "change": 0, "destroy": 0})
    reporting.report_run("run-1", settings=settings)
    set_status(settings, "run-1", "applying")
    assert reporting.report_run("run-1", settings=settings) is True
    held, applying = push_ready.named("webbpulse-terraform/network")
    assert held["output"]["title"] == "Run pending confirmation"
    assert applying["status"] == "in_progress"


def test_the_aggregate_sums_every_bound_workspace(push_ready, settings):
    """One errored workspace fails the aggregate, and both appear in its table."""
    bind(settings, "ws-2", "compute")
    store_run(settings, "run-1", "ws-1", "applied")
    store_run(settings, "run-2", "ws-2", "errored", error="boom")
    reporting.report_run("run-2", settings=settings)

    [overall] = push_ready.named("webbpulse-terraform")
    assert overall["conclusion"] == "failure"
    assert "| compute |" in overall["output"]["summary"]
    assert "| network |" in overall["output"]["summary"]
    [own] = push_ready.named("webbpulse-terraform/compute")
    assert "boom" in own["output"]["summary"]


def test_a_pull_request_run_reports_on_its_head_and_comments_once(pr_ready, settings):
    """The check lands on the head, and a second report edits the one comment."""
    store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr")
    reporting.report_run("run-1", settings=settings)
    set_status(settings, "run-1", "planned_and_finished", changes={"add": 1, "change": 0, "destroy": 0})
    reporting.report_run("run-1", settings=settings)

    [own] = pr_ready.named("webbpulse-terraform/network")
    assert own["head_sha"] == HEAD_SHA
    assert own["conclusion"] == "success"
    [comment] = pr_ready.comments[7]
    assert comment["body"].startswith(reporting.COMMENT_MARKER)
    assert "Planned and finished" in comment["body"]
    assert "1 to add" in comment["body"]
    methods = [method for method, path in pr_ready.writes() if "/issues/" in path]
    assert methods == ["POST", "PATCH"]


def test_a_head_the_pull_request_has_moved_past_still_verifies(pr_ready, settings):
    """A head that is no longer the tip but is one of the pull request's commits."""
    pr_ready.pull_heads[7] = OTHER_SHA
    pr_ready.pull_commits[7] = [HEAD_SHA, OTHER_SHA]
    store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr")
    assert reporting.report_run("run-1", settings=settings) is True
    assert pr_ready.named("webbpulse-terraform/network")[0]["head_sha"] == HEAD_SHA


def test_a_forged_head_posts_nothing(pr_ready, settings):
    """A head that is not a parent of the signed merge commit gets no report."""
    store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr", head_sha=OTHER_SHA)
    assert reporting.report_run("run-1", settings=settings) is False
    assert pr_ready.writes() == []


def test_a_head_outside_the_pull_request_posts_nothing(pr_ready, settings):
    """The merge commit checks out but the head is no commit of that pull request."""
    pr_ready.pull_heads[7] = OTHER_SHA
    pr_ready.pull_commits[7] = [OTHER_SHA]
    store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr")
    assert reporting.report_run("run-1", settings=settings) is False
    assert pr_ready.writes() == []


def test_a_commit_off_the_pushed_branch_posts_nothing(push_ready, settings):
    """A branch that has diverged from the commit gets no report."""
    push_ready.compare[PUSH_SHA] = "diverged"
    store_run(settings, "run-1", "ws-1", "planning")
    assert reporting.report_run("run-1", settings=settings) is False
    assert push_ready.writes() == []


def test_a_human_comment_carrying_the_marker_is_left_alone(pr_ready, settings):
    """Only a bot's marked comment is edited."""
    pr_ready.comments[7] = [{"id": 5, "body": f"{reporting.COMMENT_MARKER} copied", "user": {"type": "User"}}]
    store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr")
    reporting.report_run("run-1", settings=settings)
    human, ours = pr_ready.comments[7]
    assert human["body"].endswith("copied")
    assert ours["user"]["type"] == "Bot"


def test_a_github_failure_is_swallowed(push_ready, settings):
    """A GitHub error is logged and the run is untouched."""
    push_ready.failure = 500
    store_run(settings, "run-1", "ws-1", "planning")
    assert reporting.report_run("run-1", settings=settings) is False
    assert (repositories.runs(settings).get({"run_id": "run-1"}) or {})["status"] == "planning"


def test_no_app_reports_nothing(settings, monkeypatch):
    """Without App credentials nothing is attempted."""
    monkeypatch.delenv("GITHUB_APP_ID", raising=False)
    monkeypatch.delenv("GITHUB_PRIVATE_KEY", raising=False)
    loader.invalidate()
    calls: list[Any] = []
    monkeypatch.setattr(reporting, "http_client", lambda: calls.append(1))
    bind(settings, "ws-1", "network")
    store_run(settings, "run-1", "ws-1", "planning")
    assert reporting.report_run("run-1", settings=settings) is False
    assert calls == []
    loader.invalidate()


def test_an_api_run_is_not_reported(push_ready, settings):
    """A run not started from VCS never reaches GitHub."""
    store_run(settings, "run-1", "ws-1", "planning", source="api")
    assert reporting.report_run("run-1", settings=settings) is False
    assert push_ready.requests == []


def stream_record(new: dict[str, Any], old: dict[str, Any] | None = None, event: str = "MODIFY") -> dict[str, Any]:
    """A DynamoDB Streams record for a runs table change."""
    serializer = TypeSerializer()
    images = {"NewImage": {key: serializer.serialize(value) for key, value in new.items()}}
    if old is not None:
        images["OldImage"] = {key: serializer.serialize(value) for key, value in old.items()}
    return {"eventID": "1", "eventName": event, "eventSource": "aws:dynamodb", "dynamodb": images}


def test_the_stream_reports_a_status_change(push_ready, settings):
    """A record whose status moved is reported through the events route's router."""
    run = store_run(settings, "run-1", "ws-1", "planning")
    record = stream_record(run, {**run, "status": "pending"})
    dispatch.route_record(record, settings=settings)
    assert push_ready.named("webbpulse-terraform/network")


@pytest.mark.usefixtures("push_ready")
def test_the_stream_reports_an_insert(settings):
    """A new run is reported as soon as it is written."""
    run = store_run(settings, "run-1", "ws-1", "pending")
    assert reports.handle_record(stream_record(run, event="INSERT"), settings=settings) is True


def test_the_stream_drops_records_that_change_nothing_reportable(push_ready, settings):
    """An unchanged status, an API run and a removal are all acknowledged unreported."""
    run = store_run(settings, "run-1", "ws-1", "planning")
    assert reports.handle_record(stream_record(run, dict(run)), settings=settings) is False
    api = {**run, "source": "api"}
    assert reports.handle_record(stream_record(api, {**api, "status": "pending"}), settings=settings) is False
    assert reports.handle_record(stream_record(run, run, event="REMOVE"), settings=settings) is False
    assert push_ready.requests == []


def dropped(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str, str]]:
    """Every `runs.report.dropped` line logged, as reason, run id and status."""
    return [
        (str(getattr(line, "reason", "")), str(getattr(line, "run_id", "")), str(getattr(line, "status", "")))
        for line in caplog.records
        if getattr(line, "event", "") == reports.DROPPED_EVENT and line.levelno == logging.INFO
    ]


def test_every_dropped_stream_record_is_logged_with_its_reason(push_ready, settings, caplog):
    """Each drop path logs at info under one event, so a silent drop can be told from no delivery."""
    caplog.set_level(logging.INFO, logger=reports.__name__)
    run = store_run(settings, "run-1", "ws-1", "applied")
    api = {**run, "source": "api"}
    nameless = {key: value for key, value in run.items() if key != "run_id"}

    reports.handle_record(stream_record(run, run, event="REMOVE"), settings=settings)
    reports.handle_record(stream_record(api, {**api, "status": "applying"}), settings=settings)
    reports.handle_record(stream_record(nameless, {**nameless, "status": "applying"}), settings=settings)
    reports.handle_record(stream_record(run, dict(run)), settings=settings)

    assert dropped(caplog) == [
        ("not_a_write", "run-1", "applied"),
        ("not_vcs", "run-1", "applied"),
        ("no_run_id", "", "applied"),
        ("status_unchanged", "run-1", "applied"),
    ]
    assert push_ready.requests == []


def test_a_terminal_transition_is_reported_and_its_repeat_write_is_logged(push_ready, settings, caplog):
    """`finish_run` then `MarkApplied` both write `applied`: the first reports, the second logs its drop."""
    caplog.set_level(logging.INFO, logger=reports.__name__)
    applying = store_run(settings, "run-1", "ws-1", "applying")
    applied = {**applying, "status": "applied", "finished_at": "2026-12-10T01:51:47Z"}
    set_status(settings, "run-1", "applied")

    assert reports.handle_record(stream_record(applied, applying), settings=settings) is True
    assert reports.handle_record(stream_record(applied, dict(applied)), settings=settings) is False

    [own] = push_ready.named("webbpulse-terraform/network")
    assert own["status"] == "completed"
    assert dropped(caplog) == [("status_unchanged", "run-1", "applied")]


def test_a_run_with_no_repository_logs_why_it_was_not_reported(push_ready, settings, caplog):
    """A VCS image missing its repository is skipped with an info line rather than silently."""
    caplog.set_level(logging.INFO, logger=reporting.__name__)
    run = store_run(settings, "run-1", "ws-1", "applied", vcs={})
    assert reports.handle_record(stream_record(run, {**run, "status": "applying"}), settings=settings) is False
    assert [getattr(line, "event", "") for line in caplog.records if line.name == reporting.__name__] == [
        "runs.report.no_repository"
    ]
    assert push_ready.requests == []


def test_an_unreadable_stream_record_is_dropped(settings):
    """A malformed image is logged and acknowledged, never raised."""
    record = {
        "eventID": "1",
        "eventName": "MODIFY",
        "eventSource": "aws:dynamodb",
        "dynamodb": {"NewImage": {"source": {"ZZ": "x"}}},
    }
    assert reports.handle_record(record, settings=settings) is False


def test_the_stream_reports_queued_before_planning(pr_ready, settings):
    """An insert read back as `planning` still shows queued first on its check, from its own image.

    The comment lists every run of the pull request from the table, so it shows the
    newer state the table already holds.
    """
    run = store_run(settings, "run-1", "ws-1", "pending", source="vcs_pr")
    set_status(settings, "run-1", "planning")
    planning = {**run, "status": "planning"}
    reports.handle_record(stream_record(run, event="INSERT"), settings=settings)
    [own] = pr_ready.named("webbpulse-terraform/network")
    assert own["status"] == "queued"
    assert "Planning" in pr_ready.comments[7][0]["body"]

    reports.handle_record(stream_record(planning, run), settings=settings)
    [own] = pr_ready.named("webbpulse-terraform/network")
    assert own["status"] == "in_progress"
    assert "Planning" in pr_ready.comments[7][0]["body"]


def test_the_comment_and_aggregate_use_the_reported_state_not_a_lagging_index(pr_ready, settings):
    """A stale sibling row is replaced by the run being reported."""
    store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr")
    finished = store_run(
        settings, "run-1", "ws-1", "planning", source="vcs_pr", changes={"add": 1, "change": 0, "destroy": 0}
    ) | {"status": "planned_and_finished"}
    assert reporting.report_run("run-1", image=finished, settings=settings) is True
    assert "Planned and finished" in pr_ready.comments[7][0]["body"]
    [overall] = pr_ready.named("webbpulse-terraform")
    assert overall["conclusion"] == "success"


SECOND_MERGE_SHA = "f" * 40


def store_second(settings: Any, run_id: str, workspace_id: str, status: str, **fields: Any) -> dict[str, Any]:
    """A pull request run on a second pushed commit, `OTHER_SHA`, merged as `SECOND_MERGE_SHA`."""
    run = store_run(settings, run_id, workspace_id, status, source="vcs_pr", head_sha=OTHER_SHA, **fields)
    vcs = dict(run["vcs"]) | {"sha": SECOND_MERGE_SHA}
    set_status(settings, run_id, status, vcs=vcs)
    return run | {"vcs": vcs}


def push_second(github: FakeGitHub) -> None:
    """The pull request moves on to `OTHER_SHA`, keeping `HEAD_SHA` as one of its commits."""
    github.parents[SECOND_MERGE_SHA] = [BASE_SHA, OTHER_SHA]
    github.pull_heads[7] = OTHER_SHA
    github.pull_commits[7] = [HEAD_SHA, OTHER_SHA]


def heading(body: str) -> str:
    """The comment's heading line."""
    return next(line for line in body.splitlines() if line.startswith("### "))


def test_two_quick_pushes_keep_one_current_comment(pr_ready, settings):
    """The first commit's runs finish after the second commit's comment exists.

    The comment stays on the newer commit, the older commit's runs move into the
    collapsed section and show finished there, and nothing settled shows queued
    or planning.
    """
    bind(settings, "ws-2", "compute")
    first = [
        store_run(settings, "run-1", "ws-1", "pending", source="vcs_pr"),
        store_run(settings, "run-2", "ws-2", "pending", source="vcs_pr"),
    ]
    for run in first:
        reports.handle_record(stream_record(run, event="INSERT"), settings=settings)
    [comment] = pr_ready.comments[7]
    assert heading(comment["body"]) == f"### WebbPulse Terraform runs for {HEAD_SHA[:7]}"

    push_second(pr_ready)
    second = [
        store_second(settings, "run-3", "ws-1", "pending"),
        store_second(settings, "run-4", "ws-2", "pending"),
    ]
    for run in second:
        reports.handle_record(stream_record(run, event="INSERT"), settings=settings)
    [comment] = pr_ready.comments[7]
    assert heading(comment["body"]) == f"### WebbPulse Terraform runs for {OTHER_SHA[:7]}"

    for run in first:
        set_status(settings, run["run_id"], "planned_and_finished", changes={"add": 1, "change": 0, "destroy": 0})
        finished = {**run, "status": "planned_and_finished", "changes": {"add": 1, "change": 0, "destroy": 0}}
        reports.handle_record(stream_record(finished, run), settings=settings)

    [comment] = pr_ready.comments[7]
    body = comment["body"]
    assert heading(body) == f"### WebbPulse Terraform runs for {OTHER_SHA[:7]}"
    current, earlier = body.split("<details>")
    assert current.count("Run queued") == 2
    assert "<summary>Earlier commits (1)</summary>" in earlier
    assert f"#### {HEAD_SHA[:7]}" in earlier
    assert earlier.count("Planned and finished") == 2
    assert "Run queued" not in earlier
    assert "Planning" not in earlier
    assert next(method for method, path in pr_ready.writes() if "/issues/" in path) == "POST"
    assert [method for method, path in pr_ready.writes() if "/issues/" in path].count("POST") == 1


def test_a_late_report_with_a_stale_image_never_regresses_the_comment(pr_ready, settings):
    """A report carrying an older image than the table shows the table's newer state."""
    run = store_run(settings, "run-1", "ws-1", "pending", source="vcs_pr")
    set_status(settings, "run-1", "planned_and_finished", changes={"add": 0, "change": 0, "destroy": 0})
    assert reporting.report_run("run-1", image=run, settings=settings) is True
    body = pr_ready.comments[7][0]["body"]
    assert "Planned and finished" in body
    assert "Run queued" not in body


def test_racing_duplicates_are_folded_into_the_oldest_comment(pr_ready, settings):
    """Two marked comments left by an earlier race: the oldest is kept current, the other points at it."""
    stale = f"{reporting.COMMENT_MARKER}\n### WebbPulse Terraform runs for {HEAD_SHA[:7]}\n\n| network | Planning |"
    pr_ready.comments[7] = [
        {"id": 10, "body": stale, "user": {"type": "Bot"}, "html_url": "https://github.com/c/10"},
        {"id": 11, "body": stale, "user": {"type": "Bot"}, "html_url": "https://github.com/c/11"},
    ]
    store_run(settings, "run-1", "ws-1", "planned_and_finished", source="vcs_pr")
    assert reporting.report_run("run-1", settings=settings) is True
    kept, duplicate = pr_ready.comments[7]
    assert "Planned and finished" in kept["body"]
    assert duplicate["body"].startswith(reporting.COMMENT_MARKER)
    assert "https://github.com/c/10" in duplicate["body"]
    assert "Planning" not in duplicate["body"]
    assert [method for method, path in pr_ready.writes() if "/issues/" in path] == ["PATCH", "PATCH"]


def claim(settings: Any, claimed_at: int) -> None:
    """A creation claim on pull request 7, as another report would leave it."""
    repositories.runs(settings).put(
        {"run_id": f"{reporting.COMMENT_CLAIM_PREFIX}{REPO.lower()}#7", "claimed_at": claimed_at}
    )


def test_a_report_that_loses_the_claim_edits_the_winners_comment(pr_ready, settings, monkeypatch):
    """Only the claim holder posts; the other waits for its comment and brings it up to date."""
    claim(settings, int(time.time()))

    def winner_posts(_seconds: float) -> None:
        """The claim holder's comment appears while this report waits."""
        if not pr_ready.comments.get(7):
            body = f"{reporting.COMMENT_MARKER}\nold"
            pr_ready.comments[7] = [{"id": 20, "body": body, "user": {"type": "Bot"}, "html_url": "https://x"}]

    monkeypatch.setattr(reporting, "pause", winner_posts)
    store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr")
    assert reporting.report_run("run-1", settings=settings) is True
    [comment] = pr_ready.comments[7]
    assert "Planning" in comment["body"]
    assert [method for method, path in pr_ready.writes() if "/issues/" in path] == ["PATCH"]


def test_a_report_that_loses_the_claim_and_sees_no_comment_posts_nothing(pr_ready, settings, monkeypatch):
    """The claim holder's own report carries the run, so the loser gives up rather than posting a second."""
    claim(settings, int(time.time()))
    waits: list[float] = []
    monkeypatch.setattr(reporting, "pause", waits.append)
    store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr")
    assert reporting.report_run("run-1", settings=settings) is True
    assert 7 not in pr_ready.comments or pr_ready.comments[7] == []
    assert sum(waits) == reporting.COMMENT_WAIT_SECONDS


def test_a_stale_claim_is_taken_over(pr_ready, settings):
    """A claim whose report died before posting does not block the comment for good."""
    claim(settings, int(time.time()) - reporting.COMMENT_CLAIM_SECONDS - 5)
    store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr")
    assert reporting.report_run("run-1", settings=settings) is True
    [comment] = pr_ready.comments[7]
    assert "Planning" in comment["body"]


def test_a_superseded_plan_is_marked_in_its_check_and_the_comment(pr_ready, settings):
    """A plan a newer commit cancelled says so, and a finished one carries the newer commit."""
    bind(settings, "ws-2", "compute")
    push_second(pr_ready)
    by = {"run_id": "run-3", "sha": OTHER_SHA}
    store_run(settings, "run-1", "ws-1", "cancelled", source="vcs_pr", superseded_by=by)
    store_run(
        settings,
        "run-2",
        "ws-2",
        "planned_and_finished",
        source="vcs_pr",
        superseded_by={"run_id": "run-4", "sha": OTHER_SHA},
    )
    store_second(settings, "run-3", "ws-1", "planning")
    assert reporting.report_run("run-1", settings=settings) is True
    [own] = pr_ready.named("webbpulse-terraform/network")
    assert (own["head_sha"], own["conclusion"]) == (HEAD_SHA, "cancelled")
    assert own["output"]["title"] == reporting.SUPERSEDED_TITLE
    body = pr_ready.comments[7][0]["body"]
    assert heading(body) == f"### WebbPulse Terraform runs for {OTHER_SHA[:7]}"
    _, earlier = body.split("<details>")
    assert earlier.count(f"(superseded by {OTHER_SHA[:7]})") == 2


@pytest.mark.usefixtures("pr_ready")
def test_the_stream_reports_a_run_newly_marked_superseded(settings):
    """The mark leaves the status alone, but the comment has to show it."""
    run = store_run(settings, "run-1", "ws-1", "planned_and_finished", source="vcs_pr")
    marked = {**run, "superseded_by": {"run_id": "run-3", "sha": OTHER_SHA}}
    assert reports.reportable_image(stream_record(marked, run)) is not None
    assert reports.reportable_image(stream_record(marked, marked)) is None


def test_earlier_commits_are_collapsed_newest_first_and_capped(settings):
    """Each earlier commit gets its own table under one collapsed section, the oldest beyond the cap left out."""
    runs = [
        {
            "run_id": f"run-{index:02d}",
            "workspace_id": "ws-1",
            "workspace_name": "network",
            "status": "planned_and_finished",
            "vcs": {"head_sha": f"{index:02d}" * 20},
        }
        for index in range(reporting.EARLIER_COMMITS_SHOWN + 3)
    ]
    head = runs[-1]["vcs"]["head_sha"]
    body = reporting.comment_body(runs, reporting.head_commit(runs), settings)
    assert heading(body) == f"### WebbPulse Terraform runs for {head[:7]}"
    shown = re.findall(r"^#### (\w+)$", body, flags=re.MULTILINE)
    assert shown == [(f"{index:02d}" * 20)[:7] for index in range(len(runs) - 2, 1, -1)]
    assert f"Earlier commits ({len(runs) - 1})" in body
    assert "2 older commits are not shown." in body


REPLAN_MERGE_SHA = "9" * 40


def store_replan(settings: Any, run_id: str, workspace_id: str, status: str, **fields: Any) -> dict[str, Any]:
    """A pull request run planning `HEAD_SHA` again, against a newer merge commit, `REPLAN_MERGE_SHA`."""
    run = store_run(settings, run_id, workspace_id, status, source="vcs_pr", **fields)
    vcs = dict(run["vcs"]) | {"sha": REPLAN_MERGE_SHA}
    set_status(settings, run_id, status, vcs=vcs)
    return run | {"vcs": vcs}


def aggregate_on(github: FakeGitHub, sha: str) -> dict[str, Any]:
    """The newest aggregate check run on `sha`."""
    return [run for run in github.named(CHECK) if run["head_sha"] == sha][-1]


def test_a_second_push_keeps_the_new_head_in_progress_until_its_plan_finishes(pr_ready, settings):
    """The first commit's plan finishing or being marked superseded never concludes the second commit's checks."""
    push_second(pr_ready)
    first = store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr")
    second = store_second(settings, "run-3", "ws-1", "planning")
    reports.handle_record(stream_record(second, event="INSERT"), settings=settings)
    assert aggregate_on(pr_ready, OTHER_SHA)["status"] == "in_progress"

    changes = {"add": 0, "change": 4, "destroy": 0}
    by = {"run_id": "run-3", "sha": OTHER_SHA}
    set_status(settings, "run-1", "planned_and_finished", changes=changes, superseded_by=by)
    finished = first | {"status": "planned_and_finished", "changes": changes, "superseded_by": by}
    reports.handle_record(stream_record(finished, first), settings=settings)

    assert aggregate_on(pr_ready, HEAD_SHA)["conclusion"] == "success"
    assert aggregate_on(pr_ready, OTHER_SHA)["status"] == "in_progress"
    newer = [run for run in pr_ready.named(f"{CHECK}/network") if run["head_sha"] == OTHER_SHA]
    assert [run["status"] for run in newer] == ["in_progress"]

    set_status(settings, "run-3", "planned_and_finished", changes=changes)
    done = second | {"status": "planned_and_finished", "changes": changes}
    reports.handle_record(stream_record(done, second), settings=settings)
    overall = aggregate_on(pr_ready, OTHER_SHA)
    assert (overall["status"], overall["conclusion"]) == ("completed", "success")
    current = pr_ready.comments[7][0]["body"].split("<details>")[0]
    assert "Planned and finished" in current
    assert "0 to add, 4 to change, 0 to destroy" in current


def test_an_older_plan_of_the_same_head_never_concludes_its_aggregate(pr_ready, settings):
    """A head planned again against a newer merge commit stays in progress while that newer plan runs."""
    pr_ready.parents[REPLAN_MERGE_SHA] = [BASE_SHA, HEAD_SHA]
    first = store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr")
    store_replan(settings, "run-3", "ws-1", "planning")
    assert reporting.report_run("run-3", settings=settings) is True
    assert aggregate_on(pr_ready, HEAD_SHA)["status"] == "in_progress"

    set_status(settings, "run-1", "planned_and_finished", changes={"add": 0, "change": 0, "destroy": 0})
    finished = first | {"status": "planned_and_finished", "changes": {"add": 0, "change": 0, "destroy": 0}}
    assert reporting.report_run("run-1", image=finished, settings=settings) is True

    overall = aggregate_on(pr_ready, HEAD_SHA)
    assert (overall["status"], overall["conclusion"]) == ("in_progress", None)
    assert "[Planning]" in overall["output"]["summary"]
    assert "/runs/run-3)" in overall["output"]["summary"]


def test_a_run_superseded_on_its_own_head_leaves_the_aggregate_to_its_successor(pr_ready, settings):
    """Its report can land before the index shows the newer run, so it writes no aggregate at all."""
    pr_ready.parents[REPLAN_MERGE_SHA] = [BASE_SHA, HEAD_SHA]
    successor = store_replan(settings, "run-3", "ws-1", "pending")
    repositories.runs(settings).delete({"run_id": "run-3"})
    assert reporting.report_run("run-3", image=successor, settings=settings) is True
    assert aggregate_on(pr_ready, HEAD_SHA)["status"] == "in_progress"

    store_run(
        settings,
        "run-1",
        "ws-1",
        "planned_and_finished",
        source="vcs_pr",
        changes={"add": 0, "change": 0, "destroy": 0},
        superseded_by={"run_id": "run-3", "sha": HEAD_SHA},
    )
    aggregate = aggregate_on(pr_ready, HEAD_SHA)
    before = len(pr_ready.writes())
    assert reporting.report_run("run-1", settings=settings) is True

    assert aggregate_on(pr_ready, HEAD_SHA) is aggregate
    assert aggregate["status"] == "in_progress"
    assert all(not path.endswith(f"/check-runs/{aggregate['id']}") for _, path in pr_ready.writes()[before:])


def retire_base(settings: Any, run_id: str) -> None:
    """Mark a pull request run retired by a move to a base its workspace no longer plans."""
    assert runs_service.mark_base_retired(run_id, "staging", HEAD_SHA, settings=settings) is True


def test_a_plan_a_base_change_retired_posts_neither_check_when_it_finishes(pr_ready, settings):
    """An old-base plan finishing in the race window leaves the head's checks to the new base."""
    bind(settings, "ws-2", "compute")
    pr_ready.parents[REPLAN_MERGE_SHA] = [BASE_SHA, HEAD_SHA]
    stale = store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr")
    retire_base(settings, "run-1")
    current = store_replan(settings, "run-3", "ws-2", "planning")
    reports.handle_record(stream_record(current, event="INSERT"), settings=settings)
    before = len(pr_ready.writes())

    changes = {"add": 1, "change": 0, "destroy": 0}
    set_status(settings, "run-1", "planned_and_finished", changes=changes)
    finished = runs_service.get_run("run-1", settings=settings)
    assert reports.handle_record(stream_record(finished, stale), settings=settings) is True

    assert pr_ready.named(f"{CHECK}/network") == []
    assert all("/check-runs" not in path for _, path in pr_ready.writes()[before:])
    overall = aggregate_on(pr_ready, HEAD_SHA)
    assert "/runs/run-1)" not in overall["output"]["summary"]


def test_the_aggregate_after_a_base_change_counts_only_the_current_base(pr_ready, settings):
    """A finished old-base plan on a workspace the new base skips never decides the aggregate."""
    bind(settings, "ws-2", "compute")
    pr_ready.parents[REPLAN_MERGE_SHA] = [BASE_SHA, HEAD_SHA]
    store_run(settings, "run-1", "ws-1", "errored", source="vcs_pr", error="The run failed.")
    retire_base(settings, "run-1")
    store_replan(settings, "run-3", "ws-2", "planned_and_finished", changes={"add": 0, "change": 0, "destroy": 0})

    assert reporting.report_run("run-3", settings=settings) is True

    overall = aggregate_on(pr_ready, HEAD_SHA)
    assert (overall["status"], overall["conclusion"]) == ("completed", "success")
    assert "/runs/run-3)" in overall["output"]["summary"]
    assert "/runs/run-1)" not in overall["output"]["summary"]


def test_the_head_commit_message_is_recorded_once(pr_ready, settings):
    """A pull request run keeps its head commit's message, read through the App once."""
    pr_ready.messages[HEAD_SHA] = "Add the bucket\n\nWith versioning."
    store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr")
    reporting.report_run("run-1", settings=settings)
    stored = repositories.runs(settings).get({"run_id": "run-1"}) or {}
    assert stored["vcs"]["commit_message"] == "Add the bucket\n\nWith versioning."
    assert stored["status"] == "planning"

    reads = len([r for r in pr_ready.requests if r.url.path.endswith(f"/commits/{HEAD_SHA}")])
    reporting.report_run("run-1", settings=settings)
    assert len([r for r in pr_ready.requests if r.url.path.endswith(f"/commits/{HEAD_SHA}")]) == reads


def test_a_push_commit_message_is_recorded(push_ready, settings):
    """A push run keeps the pushed commit's message."""
    push_ready.messages[PUSH_SHA] = "Tighten the policy"
    store_run(settings, "run-1", "ws-1", "planning")
    reporting.report_run("run-1", settings=settings)
    stored = repositories.runs(settings).get({"run_id": "run-1"}) or {}
    assert stored["vcs"]["commit_message"] == "Tighten the policy"


@pytest.mark.usefixtures("push_ready")
def test_an_unreadable_commit_still_reports(settings):
    """A commit GitHub will not answer for leaves no message but the check still lands."""
    store_run(settings, "run-1", "ws-1", "planning")
    assert reporting.report_run("run-1", settings=settings) is True
    stored = repositories.runs(settings).get({"run_id": "run-1"}) or {}
    assert "commit_message" not in stored["vcs"]


def test_a_push_merged_from_a_pull_request_links_it(push_ready, settings):
    """The pull request whose merge commit is the pushed commit is kept on the run, once."""
    push_ready.pulls[PUSH_SHA] = [
        {"number": 3, "html_url": f"https://github.com/{REPO}/pull/3", "merged_at": None, "merge_commit_sha": "x"},
        {
            "number": 4,
            "html_url": f"https://github.com/{REPO}/pull/4",
            "merged_at": "2026-09-26T00:00:00Z",
            "merge_commit_sha": PUSH_SHA,
        },
    ]
    store_run(settings, "run-1", "ws-1", "planning")
    reporting.report_run("run-1", settings=settings)
    stored = repositories.runs(settings).get({"run_id": "run-1"}) or {}
    assert stored["vcs"]["pull_request"] == {"number": 4, "url": f"https://github.com/{REPO}/pull/4"}
    assert stored["status"] == "planning"

    reads = len([r for r in push_ready.requests if r.url.path.endswith("/pulls")])
    reporting.report_run("run-1", settings=settings)
    assert len([r for r in push_ready.requests if r.url.path.endswith("/pulls")]) == reads


@pytest.mark.parametrize("pulls", [None, []])
def test_a_direct_push_or_an_unreadable_listing_links_nothing(push_ready, settings, pulls):
    """No pull request, or a listing GitHub will not answer, leaves no link and still reports."""
    if pulls is not None:
        push_ready.pulls[PUSH_SHA] = pulls
    store_run(settings, "run-1", "ws-1", "planning")
    assert reporting.report_run("run-1", settings=settings) is True
    stored = repositories.runs(settings).get({"run_id": "run-1"}) or {}
    assert "pull_request" not in stored["vcs"]


def test_a_pull_request_run_does_not_look_up_pull_requests(pr_ready, settings):
    """A pull request run already names its pull request."""
    store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr")
    reporting.report_run("run-1", settings=settings)
    assert not [r for r in pr_ready.requests if r.url.path.endswith("/pulls")]


SKIP = {"workspace_name": "roleless", "reason": "The workspace has no run role."}


def pr_upload(**fields: Any) -> dict[str, Any]:
    """An ingest record for a pull request upload."""
    return {
        "upload_id": "up-1",
        "event": "pull_request",
        "repo": REPO,
        "repository_id": REPOSITORY_ID,
        "sha": MERGE_SHA,
        "ref": "refs/pull/7/merge",
        "pr_number": 7,
        "head_sha": HEAD_SHA,
    } | fields


def push_upload() -> dict[str, Any]:
    """An ingest record for a push upload."""
    return {
        "upload_id": "up-2",
        "event": "push",
        "repo": REPO,
        "repository_id": REPOSITORY_ID,
        "sha": PUSH_SHA,
        "ref": "refs/heads/main",
        "branch": "main",
    }


@pytest.mark.parametrize(
    ("statuses", "skipped", "expected"),
    [
        ([], [], ("completed", "success", "No runs needed")),
        ([], [SKIP], ("completed", "failure", "Workspace could not run")),
        (["applied"], [SKIP], ("completed", "failure", "Workspace could not run")),
        (["planning"], [SKIP], ("completed", "failure", "Workspace could not run")),
        (["planning", "applied"], [], ("in_progress", None, "Runs in progress")),
        (["applied", "errored"], [], ("completed", "failure", "Runs errored")),
        (["applied", "awaiting_confirmation"], [], ("completed", "action_required", "Runs pending confirmation")),
        (["planned_and_finished", "applied"], [], ("completed", "success", "All runs finished")),
        (["applied", "discarded"], [], ("completed", "neutral", "Runs finished")),
    ],
)
def test_the_aggregate_state(statuses, skipped, expected):
    """No runs pass, a skip fails outright, and runs keep their summed semantics."""
    state = reporting.aggregate_state([{"status": status} for status in statuses], skipped)
    assert (state.status, state.conclusion, state.title) == expected


def test_skipped_workspaces_are_read_off_the_runs_once_each():
    """Every run from one upload carries the same skips; they are listed once, by name."""
    runs = [
        {"vcs": {"skipped": [SKIP]}},
        {"vcs": {"skipped": [SKIP, {"workspace_name": "alpha", "reason": "r"}]}},
        {"vcs": {}},
    ]
    assert reporting.skipped_workspaces(runs) == [{"workspace_name": "alpha", "reason": "r"}, SKIP]


def test_an_upload_with_no_runs_needed_passes_the_aggregate(pr_ready, settings):
    """The pull request's head gets a successful aggregate and nothing else."""
    assert reporting.report_upload(pr_upload(), [], settings=settings) is True
    [overall] = pr_ready.named(CHECK)
    assert overall["head_sha"] == HEAD_SHA
    assert (overall["status"], overall["conclusion"]) == ("completed", "success")
    assert overall["output"]["title"] == "No runs needed"
    assert len(pr_ready.check_runs) == 1
    assert 7 not in pr_ready.comments


def test_a_stacked_upload_concludes_the_aggregate_neutral(pr_ready, settings):
    """A stacked pull request names its chain on a neutral aggregate, never a green "No runs needed"."""
    stack = {
        "below": [{"number": Decimal(6), "branch": "tw/b"}, {"number": Decimal(5), "branch": "tw/a"}],
        "ends_at": "main",
        "outcome": "tracked",
    }
    assert reporting.report_upload(pr_upload(stack=stack), [], settings=settings) is True
    [overall] = pr_ready.named(CHECK)
    assert (overall["status"], overall["conclusion"]) == ("completed", "neutral")
    assert overall["output"]["title"] == reporting.STACKED_TITLE
    assert "Stacked on #6 (`tw/b`) → #5 (`tw/a`)." in overall["output"]["summary"]
    assert "retargeted onto `main`" in overall["output"]["summary"]
    assert len(pr_ready.check_runs) == 1


def test_an_unreadable_chain_concludes_the_aggregate_neutral(pr_ready, settings):
    """A chain GitHub would not answer for is still neutral, with the branch it stopped at."""
    stack = {"below": [], "ends_at": "tw/b", "outcome": "unreadable"}
    assert reporting.report_upload(pr_upload(stack=stack), [], settings=settings) is True
    [overall] = pr_ready.named(CHECK)
    assert overall["conclusion"] == "neutral"
    assert overall["output"]["title"] == reporting.STACKED_UNKNOWN_TITLE
    assert "`tw/b`" in overall["output"]["summary"]


@pytest.mark.parametrize("stack", [{"outcome": "sideways", "below": []}, {"outcome": "tracked"}, "tw/b"])
def test_a_malformed_stack_is_ignored(pr_ready, settings, stack):
    """A stack the record cannot be read back from falls back to "No runs needed"."""
    assert reporting.report_upload(pr_upload(stack=stack), [], settings=settings) is True
    [overall] = pr_ready.named(CHECK)
    assert overall["conclusion"] == "success"


def test_a_push_with_no_runs_needed_passes_the_aggregate(push_ready, settings):
    """A push that runs nothing concludes the aggregate on the pushed commit."""
    assert reporting.report_upload(push_upload(), [], settings=settings) is True
    [overall] = push_ready.named(CHECK)
    assert (overall["head_sha"], overall["conclusion"]) == (PUSH_SHA, "success")


def test_a_skipped_workspace_fails_the_aggregate_by_name(pr_ready, settings):
    """The aggregate, the workspace's own check and the comment all name the reason."""
    assert reporting.report_upload(pr_upload(), [SKIP], settings=settings) is True
    [overall] = pr_ready.named(CHECK)
    assert (overall["status"], overall["conclusion"]) == ("completed", "failure")
    assert "| roleless | Not run | The workspace has no run role. |" in overall["output"]["summary"]
    [own] = pr_ready.named(f"{CHECK}/roleless")
    assert (own["conclusion"], own["output"]["summary"]) == ("failure", SKIP["reason"])
    [comment] = pr_ready.comments[7]
    assert "roleless" in comment["body"]


def test_a_reported_upload_updates_the_same_aggregate(pr_ready, settings):
    """A redelivered upload lands on the aggregate already there."""
    reporting.report_upload(pr_upload(), [], settings=settings)
    reporting.report_upload(pr_upload(), [], settings=settings)
    assert len(pr_ready.named(CHECK)) == 1


def test_an_upload_on_a_forged_head_posts_nothing(pr_ready, settings):
    """The upload's head is verified the same way a run's is."""
    assert reporting.report_upload(pr_upload(head_sha=OTHER_SHA), [], settings=settings) is False
    assert pr_ready.writes() == []


def test_an_upload_report_swallows_github_failures(pr_ready, settings):
    """A GitHub error never reaches the ingest consumer."""
    pr_ready.failure = 500
    assert reporting.report_upload(pr_upload(), [], settings=settings) is False


def test_an_upload_report_without_an_app_posts_nothing(settings, monkeypatch):
    """No App credentials, no calls."""
    monkeypatch.delenv("GITHUB_APP_ID", raising=False)
    monkeypatch.delenv("GITHUB_PRIVATE_KEY", raising=False)
    loader.invalidate()
    calls: list[Any] = []
    monkeypatch.setattr(reporting, "http_client", lambda: calls.append(1))
    assert reporting.report_upload(pr_upload(), [], settings=settings) is False
    assert calls == []
    loader.invalidate()


def test_a_run_carrying_a_skip_keeps_the_aggregate_failing(pr_ready, settings):
    """A sibling that could not run fails the aggregate even once the run itself planned."""
    store_run(
        settings,
        "run-1",
        "ws-1",
        "planned_and_finished",
        source="vcs_pr",
        changes={"add": 0, "change": 0, "destroy": 0},
    )
    set_status(
        settings,
        "run-1",
        "planned_and_finished",
        vcs=(repositories.runs(settings).get({"run_id": "run-1"}) or {})["vcs"] | {"skipped": [SKIP]},
    )
    assert reporting.report_run("run-1", settings=settings) is True
    [own] = pr_ready.named("webbpulse-terraform/network")
    assert own["conclusion"] == "success"
    [overall] = pr_ready.named(CHECK)
    assert overall["conclusion"] == "failure"
    assert "| roleless | Not run |" in overall["output"]["summary"]
    assert "roleless" in pr_ready.comments[7][0]["body"]


def test_a_planned_pull_request_run_passes_the_aggregate(pr_ready, settings):
    """A pull request plan with changes is a success: only a failure blocks the merge."""
    store_run(
        settings,
        "run-1",
        "ws-1",
        "planned_and_finished",
        source="vcs_pr",
        changes={"add": 2, "change": 1, "destroy": 1},
    )
    reporting.report_run("run-1", settings=settings)
    [overall] = pr_ready.named(CHECK)
    assert (overall["status"], overall["conclusion"]) == ("completed", "success")


def upload_plan(run_id: str, resource_changes: list[dict[str, Any]]) -> None:
    """Put a plan JSON carrying `resource_changes` where the runner uploads it."""
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET,
        Key=runs_service.plan_json_key(run_id),
        Body=json.dumps({"resource_changes": resource_changes}).encode(),
        ContentType="application/json",
    )


def planned(address: str, actions: list[str], **change: Any) -> dict[str, Any]:
    """One raw `resource_changes` entry of a `terraform show -json` document."""
    return {"address": address, "mode": "managed", "change": {"actions": actions, **change}}


def test_a_finished_plan_lists_each_changed_address_in_its_check(pr_ready, settings):
    """The check text names every change by action, replace first, and never a value, sensitive or not."""
    store_run(
        settings,
        "run-1",
        "ws-1",
        "planned_and_finished",
        source="vcs_pr",
        message="Pull request #7 at aaaaaaa",
        changes={"add": 2, "change": 1, "destroy": 1},
    )
    upload_plan(
        "run-1",
        [
            planned("aws_s3_bucket.logs", ["create"], after={"bucket": "visible-name"}),
            planned("aws_db_instance.main", ["delete", "create"], after={"password": "hunter2"}),
            planned("aws_iam_role.ci", ["update"]),
            planned("aws_s3_bucket.same", ["no-op"]),
        ],
    )
    reporting.report_run("run-1", settings=settings)

    [own] = pr_ready.named("webbpulse-terraform/network")
    text = own["output"]["text"]
    assert text.startswith("Pull request #7 at aaaaaaa\n\n### Replace (1)\n\n- `-/+ aws_db_instance.main`")
    assert text.index("### Update (1)") < text.index("### Create (1)")
    assert "- `+ aws_s3_bucket.logs`" in text
    assert "aws_s3_bucket.same" not in text
    assert "hunter2" not in text
    assert "visible-name" not in text


def test_an_apply_run_s_check_names_the_resources_its_refresh_found_drifted(push_ready, settings):
    """The push run's plan refreshed, and its summary names each drifted address after the counts."""
    store_run(settings, "run-1", "ws-1", "awaiting_confirmation", changes={"add": 0, "change": 1, "destroy": 0})
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET,
        Key=runs_service.plan_json_key("run-1"),
        Body=json.dumps(
            {
                "resource_changes": [planned("aws_iam_role.ci", ["update"])],
                "resource_drift": [
                    planned("aws_iam_role.ci", ["update"]),
                    planned("aws_s3_bucket.logs", ["delete"]),
                    planned("aws_s3_bucket.same", ["no-op"]),
                ],
            }
        ).encode(),
        ContentType="application/json",
    )
    reporting.report_run("run-1", settings=settings)

    [own] = push_ready.named("webbpulse-terraform/network")
    assert own["output"]["summary"] == (
        "Terraform plan: 0 to add, 1 to change, 0 to destroy.\n\n"
        "Drift: the refresh found 2 resources changed outside Terraform.\n"
        "- `aws_iam_role.ci`\n"
        "- `aws_s3_bucket.logs`"
    )


def test_a_refreshing_plan_without_drift_says_nothing_about_it(push_ready, settings):
    """No drift line is added to a refreshing plan that found none."""
    store_run(settings, "run-1", "ws-1", "awaiting_confirmation", changes={"add": 3, "change": 0, "destroy": 1})
    upload_plan("run-1", [planned("aws_s3_bucket.logs", ["create"])])
    reporting.report_run("run-1", settings=settings)
    [own] = push_ready.named("webbpulse-terraform/network")
    assert own["output"]["summary"] == "Terraform plan: 3 to add, 0 to change, 1 to destroy."


def test_a_pull_request_plan_without_refresh_says_it_cannot_show_drift(pr_ready, settings):
    """A `-refresh=false` plan's summary says it compared against stored state rather than implying no drift."""
    store_run(
        settings,
        "run-1",
        "ws-1",
        "planned_and_finished",
        source="vcs_pr",
        refresh=False,
        changes={"add": 0, "change": 0, "destroy": 0},
    )
    upload_plan("run-1", [])
    reporting.report_run("run-1", settings=settings)
    [own] = pr_ready.named("webbpulse-terraform/network")
    summary = own["output"]["summary"]
    assert summary.startswith("Terraform plan: no changes.\n\nPlanned with `-refresh=false`")
    assert "not shown" in summary


def test_refresh_line_counts_drift_past_the_shown_limit():
    """Past `DRIFT_SHOWN` addresses the line counts the rest instead of naming them."""
    drifted = [f"aws_s3_bucket.b{index}" for index in range(reporting.DRIFT_SHOWN + 3)]
    line = reporting.refresh_line({"refresh": True}, drifted)
    assert line is not None
    assert line.endswith("- and 3 more")
    assert line.count("- `") == reporting.DRIFT_SHOWN


def test_a_run_whose_plan_has_not_finished_keeps_its_message_as_the_text(pr_ready, settings):
    """Before the plan finishes, or without its plan JSON, the text is the run's message alone."""
    store_run(settings, "run-1", "ws-1", "planning", source="vcs_pr", message="Pull request #7 at aaaaaaa")
    reporting.report_run("run-1", settings=settings)
    [own] = pr_ready.named("webbpulse-terraform/network")
    assert own["output"]["text"] == "Pull request #7 at aaaaaaa"


@pytest.mark.usefixtures("runner_log_group")
def test_an_errored_run_names_its_cause_in_the_check(pr_ready, settings):
    """The summary says the plan did not finish, keeps the run's error and quotes the log's first error."""
    store_run(
        settings,
        "run-1",
        "ws-1",
        "errored",
        source="vcs_pr",
        error="The run failed with InitFailed: init exited 1 after 3 attempts: registry.terraform.io failed (502).",
    )
    write_log(
        "run-1",
        "plan",
        [
            "Initializing provider plugins...",
            "╷",
            "│ Error: Failed to query available provider packages",
            "│ ",
            "│ Could not retrieve the list of available versions: 502 Bad Gateway",
            "╵",
            "Error: a later error",
        ],
    )
    reporting.report_run("run-1", settings=settings)

    [own] = pr_ready.named("webbpulse-terraform/network")
    summary = own["output"]["summary"]
    assert summary.startswith("Plan did not finish.\n\nThe run failed with InitFailed: init exited 1")
    assert summary.endswith("First error in the plan log: `Failed to query available provider packages`")
    assert "502 Bad Gateway" not in summary


@pytest.mark.usefixtures("runner_log_group")
def test_an_errored_apply_is_explained_from_the_apply_log(push_ready, settings):
    """A run that errored applying is explained from its apply log, not its clean plan log."""
    store_run(settings, "run-1", "ws-1", "errored", changes={"add": 1, "change": 0, "destroy": 0})
    write_log("run-1", "plan", ["Plan: 1 to add, 0 to change, 0 to destroy."])
    write_log("run-1", "apply", ["Error: creating S3 Bucket (logs): BucketAlreadyExists"])
    reporting.report_run("run-1", settings=settings)

    [own] = push_ready.named("webbpulse-terraform/network")
    assert own["output"]["summary"].endswith(
        "First error in the apply log: `creating S3 Bucket (logs): BucketAlreadyExists`"
    )


def test_an_errored_run_without_a_log_still_reports_its_error(push_ready, settings):
    """No log group or stream leaves the summary at the counts and the run's error."""
    store_run(settings, "run-1", "ws-1", "errored", error="The run failed with InitFailed.")
    reporting.report_run("run-1", settings=settings)
    [own] = push_ready.named("webbpulse-terraform/network")
    assert own["output"]["summary"] == "Plan did not finish.\n\nThe run failed with InitFailed."


def diagnostic(index: int, phase: str = "plan", **fields: Any) -> dict[str, Any]:
    """One stored diagnostic, numbered so a test can tell which were listed."""
    return {"phase": phase, "summary": f"Error number {index}", "detail": "", "log_line": index + 1, **fields}


@pytest.mark.usefixtures("runner_log_group")
def test_an_errored_run_lists_its_diagnostic_in_the_check(pr_ready, settings):
    """The summary keeps the run's error, then lists the diagnostic instead of the first log line."""
    store_run(
        settings,
        "run-1",
        "ws-1",
        "errored",
        source="vcs_pr",
        error="The run failed with PlanFailed.",
        diagnostics=[
            diagnostic(
                1,
                summary="Resource precondition failed",
                detail="At least two replicas are required.",
                address="null_resource.gate",
                filename="main.tf",
                line=Decimal(12),
            )
        ],
    )
    write_log("run-1", "plan", ["Error: Resource precondition failed"])
    reporting.report_run("run-1", settings=settings)

    [own] = pr_ready.named("webbpulse-terraform/network")
    assert own["output"]["summary"] == (
        "Plan did not finish.\n\nThe run failed with PlanFailed.\n\n"
        "**Resource precondition failed**\n"
        "`null_resource.gate` in `main.tf:12`\n"
        "```text\nAt least two replicas are required.\n```"
    )


def test_an_errored_run_lists_three_diagnostics_and_counts_the_rest(push_ready, settings):
    """Five diagnostics show the first three, the apply's first, and point at the run page for two."""
    stored = [diagnostic(1, "plan"), diagnostic(2, "plan"), *(diagnostic(index, "apply") for index in (3, 4, 5))]
    store_run(settings, "run-1", "ws-1", "errored", diagnostics=stored)
    reporting.report_run("run-1", settings=settings)

    [own] = push_ready.named("webbpulse-terraform/network")
    summary = own["output"]["summary"]
    assert [index for index in range(1, 6) if f"Error number {index}" in summary] == [3, 4, 5]
    assert summary.endswith("+2 more on the run page.")


def test_a_diagnostic_cannot_inject_markdown_into_the_check(push_ready, settings):
    """A summary renders as literal text and a detail cannot close its fence."""
    store_run(
        settings,
        "run-1",
        "ws-1",
        "errored",
        diagnostics=[diagnostic(1, summary="**bold** @octocat [x](https://e.invalid)", detail="```\n# heading")],
    )
    reporting.report_run("run-1", settings=settings)

    [own] = push_ready.named("webbpulse-terraform/network")
    summary = own["output"]["summary"]
    assert "**\\*\\*bold\\*\\* \\@octocat \\[x\\]\\(https\\:\\/\\/e\\.invalid\\)**" in summary
    assert "````text\n```\n# heading\n````" in summary


def test_a_long_detail_is_cut_in_the_check(push_ready, settings):
    """A detail longer than the check shows ends in an ellipsis."""
    store_run(settings, "run-1", "ws-1", "errored", diagnostics=[diagnostic(1, detail="d" * 2000)])
    reporting.report_run("run-1", settings=settings)

    [own] = push_ready.named("webbpulse-terraform/network")
    assert ("d" * (check_text.DIAGNOSTIC_DETAIL_SHOWN - 1) + "…\n```") in own["output"]["summary"]
    assert "d" * check_text.DIAGNOSTIC_DETAIL_SHOWN not in own["output"]["summary"]


def write_log(run_id: str, phase: str, messages: list[str]) -> None:
    """Put `messages` on the runner's log stream for one phase, as the runner writes them."""
    client = boto3.client("logs", region_name=REGION)
    stream = f"{run_id}/{phase}"
    client.create_log_stream(logGroupName=RUNNER_LOG_GROUP, logStreamName=stream)
    first = int(time.time() * 1000)
    client.put_log_events(
        logGroupName=RUNNER_LOG_GROUP,
        logStreamName=stream,
        logEvents=[{"timestamp": first + index, "message": message} for index, message in enumerate(messages)],
    )


SWEEP_NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def sweep_run(
    settings: Any, status: str, *, age: timedelta = timedelta(hours=1), fields: dict[str, Any] | None = None
) -> str:
    """Store a run the `by_recency` index lists, created `age` before `SWEEP_NOW`, and return its id."""
    created = SWEEP_NOW - age
    run_id = f"{runs_service.RUN_ID_PREFIX}{new_ulid(created)}"
    finished = {"finished_at": reconcile.iso_seconds(created + timedelta(minutes=5))} if status in TERMINAL else {}
    store_run(
        settings,
        run_id,
        "ws-1",
        status,
        collection=RUNS_COLLECTION,
        created_at=reconcile.iso_seconds(created),
        **(finished | (fields or {})),
    )
    return run_id


TERMINAL = runs_service.TERMINAL_STATUSES


def stored(settings: Any, run_id: str) -> dict[str, Any]:
    """The run row as stored."""
    return dict(repositories.runs(settings).get({"run_id": run_id}) or {})


@pytest.mark.usefixtures("push_ready")
def test_a_terminal_report_stamps_the_status_github_saw(settings):
    """A delivered terminal status is stamped; a delivered progress status is not."""
    store_run(settings, "run-1", "ws-1", "planning")
    reporting.report_run("run-1", settings=settings)
    assert runs_service.REPORTED_STATUS_ATTRIBUTE not in stored(settings, "run-1")

    set_status(settings, "run-1", "applied")
    assert reporting.report_run("run-1", settings=settings) is True
    assert stored(settings, "run-1")[runs_service.REPORTED_STATUS_ATTRIBUTE] == "applied"


def test_a_failed_terminal_report_is_not_stamped(push_ready, settings):
    """A GitHub failure leaves the run without the stamp, so the sweep retries it."""
    push_ready.failure = 500
    store_run(settings, "run-1", "ws-1", "errored")
    assert reporting.report_run("run-1", settings=settings) is False
    assert runs_service.REPORTED_STATUS_ATTRIBUTE not in stored(settings, "run-1")


def test_the_stamp_never_lands_on_a_status_the_run_has_left(settings):
    """A stamp for a status the run no longer holds is refused."""
    store_run(settings, "run-1", "ws-1", "applying")
    assert runs_service.mark_reported("run-1", "planned_and_finished", settings=settings) is False
    assert runs_service.REPORTED_STATUS_ATTRIBUTE not in stored(settings, "run-1")
    assert runs_service.mark_reported("run-1", "applying", settings=settings) is True
    assert runs_service.mark_reported("run-1", "applying", settings=settings) is False


def test_a_reconcile_attempt_is_never_counted_on_a_missing_run(settings):
    """Counting an attempt creates no row."""
    assert runs_service.record_reconcile_attempt("run-missing", settings=settings) is False
    assert repositories.runs(settings).get({"run_id": "run-missing"}) is None


def test_the_sweep_reports_a_terminal_run_the_stream_never_delivered(push_ready, settings):
    """A finished run with no stamp reaches GitHub in one sweep, then drops out of the next."""
    run_id = sweep_run(settings, "applied")

    assert reconcile.sweep(settings=settings, now=SWEEP_NOW) == {"found": 1, "reported": 1, "failed": 0}
    [own] = push_ready.named("webbpulse-terraform/network")
    assert (own["status"], own["conclusion"], own["external_id"]) == ("completed", "success", run_id)
    assert stored(settings, run_id)[runs_service.REPORTED_STATUS_ATTRIBUTE] == "applied"

    assert reconcile.sweep(settings=settings, now=SWEEP_NOW) == {"found": 0, "reported": 0, "failed": 0}


def test_the_sweep_retries_a_report_github_failed(push_ready, settings):
    """A terminal report GitHub refused once is counted, then delivered by the next sweep."""
    run_id = sweep_run(settings, "errored")
    push_ready.failure = 500
    assert reporting.report_run(run_id, settings=settings) is False

    assert reconcile.sweep(settings=settings, now=SWEEP_NOW) == {"found": 1, "reported": 0, "failed": 1}
    assert stored(settings, run_id)[runs_service.RECONCILE_ATTEMPTS_ATTRIBUTE] == 1

    push_ready.failure = None
    assert reconcile.sweep(settings=settings, now=SWEEP_NOW) == {"found": 1, "reported": 1, "failed": 0}
    [own] = push_ready.named("webbpulse-terraform/network")
    assert own["conclusion"] == "failure"
    assert stored(settings, run_id)[runs_service.REPORTED_STATUS_ATTRIBUTE] == "errored"


def test_the_sweep_gives_up_on_a_run_after_its_attempts(push_ready, settings):
    """A run every sweep fails on stops costing GitHub calls after `MAX_ATTEMPTS`."""
    sweep_run(settings, "errored", fields={runs_service.RECONCILE_ATTEMPTS_ATTRIBUTE: reconcile.MAX_ATTEMPTS})

    assert reconcile.sweep(settings=settings, now=SWEEP_NOW)["found"] == 0
    assert push_ready.requests == []


def test_one_sweep_reports_a_bounded_batch_oldest_first(settings):
    """At most `MAX_RUNS_PER_SWEEP` runs per sweep, the oldest first."""
    ages = [timedelta(minutes=10 + index) for index in range(reconcile.MAX_RUNS_PER_SWEEP + 3)]
    run_ids = [sweep_run(settings, "applied", age=age) for age in ages]

    found = reconcile.unreported_runs(now=SWEEP_NOW, settings=settings)

    assert found == sorted(run_ids)[: reconcile.MAX_RUNS_PER_SWEEP]


def test_the_sweep_skips_runs_it_has_no_business_reporting(settings):
    """Only finished, unstamped VCS runs inside the window and past the grace period are found."""
    wanted = sweep_run(settings, "planned_and_finished", fields={"source": "vcs_pr"})
    sweep_run(settings, "applying")
    sweep_run(settings, "applied", fields={"source": "api"})
    sweep_run(settings, "applied", fields={runs_service.REPORTED_STATUS_ATTRIBUTE: "applied"})
    sweep_run(settings, "applied", age=reconcile.CREATED_WITHIN + timedelta(hours=1))
    sweep_run(
        settings, "cancelled", age=timedelta(minutes=10), fields={"finished_at": reconcile.iso_seconds(SWEEP_NOW)}
    )
    restamped = sweep_run(settings, "errored", fields={runs_service.REPORTED_STATUS_ATTRIBUTE: "planned"})

    assert reconcile.unreported_runs(now=SWEEP_NOW, settings=settings) == sorted([wanted, restamped])


def test_the_window_floor_sorts_below_every_run_created_after_it():
    """The floor id is the smallest id a run created at that moment can take."""
    moment = SWEEP_NOW - timedelta(hours=3)
    floor = reconcile.run_id_floor(moment)
    assert floor <= f"{runs_service.RUN_ID_PREFIX}{new_ulid(moment)}"
    assert floor > f"{runs_service.RUN_ID_PREFIX}{new_ulid(moment - timedelta(milliseconds=1))}"

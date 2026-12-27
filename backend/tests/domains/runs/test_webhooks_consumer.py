"""The webhooks consumer: a verified delivery becoming the same upload a workflow made.

GitHub is replaced at the HTTP layer, the tarball included, so the real App client
mints a real App JWT and an installation token, and the archive arrives through
the same redirect codeload answers with. The ingest record and object land in moto,
and the existing ingest consumer is then driven on that object to prove the handoff.
"""

from __future__ import annotations

import io
import json
import re
import tarfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import boto3
import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from vcs_helpers import BASE_SHA, HEAD_SHA, MERGE_SHA, REPO, REPOSITORY_ID

from app.common.composition import settings as settings_module
from app.common.db import repositories
from app.common.github import loader
from app.common.github.webhooks import WEBHOOK_KIND, MalformedDeliveryError
from app.domains.runs import reporting, vcs
from app.domains.runs import service as runs_service
from app.domains.runs.consumers import dispatch, ingest, webhooks

if TYPE_CHECKING:
    from collections.abc import Iterator

APP_ID = 5150
INSTALLATION_ID = 777
ROLE = "arn:aws:iam::870550636948:role/webbpulse-terraform-test-run"
CODELOAD = "https://codeload.github.com/WebbPulse/example-infra/legacy.tar.gz/sha"


def github_tarball(prefix: str = "WebbPulse-example-infra-aaaaaaa") -> bytes:
    """An archive shaped like GitHub's: one top level directory, a link and a stray changed paths file."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        top = tarfile.TarInfo(prefix)
        top.type = tarfile.DIRTYPE
        archive.addfile(top)
        for name, content in {
            "main.tf": b'resource "null_resource" "x" {}\n',
            "infra/main.tf": b"# infra\n",
            ".webbpulse/changed-paths.txt": b"forged\n",
            "terraform.tfstate": b"{}",
        }.items():
            info = tarfile.TarInfo(f"{prefix}/{name}")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        link = tarfile.TarInfo(f"{prefix}/escape")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        archive.addfile(link)
    return buffer.getvalue()


@dataclass
class FakeGitHub:
    """The reads the consumer makes, answered from plain values."""

    pulls: list[dict[str, Any]] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)
    archive: bytes = field(default_factory=github_tarball)
    redirect: str = CODELOAD
    check_runs: list[dict[str, Any]] = field(default_factory=list)
    branch_tips: dict[str, str] = field(default_factory=dict)
    commit_pulls: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    commit_pulls_status: int = 200
    requests: list[httpx.Request] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: C901, PLR0911
        """Answer one request as GitHub would."""
        self.requests.append(request)
        path = request.url.path
        base = f"/repos/{REPO}"
        if request.url.host == "codeload.github.com":
            assert "authorization" not in request.headers
            return httpx.Response(200, content=self.archive)
        if re.fullmatch(r"/app/installations/\d+/access_tokens", path):
            return httpx.Response(201, json={"token": "ghs_test", "expires_at": "2099-01-01T00:00:00Z"})
        if path == f"{base}/installation":
            return httpx.Response(200, json={"id": INSTALLATION_ID})
        if re.fullmatch(rf"{base}/tarball/\w+", path):
            return httpx.Response(302, headers={"Location": self.redirect})
        if path == f"{base}/pulls/7/files":
            page = int(request.url.params.get("page", "1"))
            return httpx.Response(200, json=self.files[(page - 1) * 100 : page * 100])
        if path == f"{base}/pulls/7":
            answer = self.pulls.pop(0) if len(self.pulls) > 1 else self.pulls[0]
            return httpx.Response(200, json=answer)
        if match := re.fullmatch(rf"{base}/commits/(\w+)/check-runs", path):
            name = request.url.params.get("check_name")
            found = [run for run in self.check_runs if run["head_sha"] == match.group(1) and run["name"] == name]
            return httpx.Response(200, json={"total_count": len(found), "check_runs": found})
        if match := re.fullmatch(rf"{base}/commits/(\w+)/pulls", path):
            if self.commit_pulls_status != 200:
                return httpx.Response(self.commit_pulls_status, json={"message": "Server Error"})
            return httpx.Response(200, json=self.commit_pulls.get(match.group(1), []))
        if (match := re.fullmatch(rf"{base}/commits/(.+)", path)) and request.method == "GET":
            return httpx.Response(200, json={"sha": self.branch_tips.get(match.group(1), BASE_SHA), "parents": []})
        if path == f"{base}/check-runs" and request.method == "POST":
            created = {"id": len(self.check_runs) + 1, "app": {"id": APP_ID}} | json.loads(request.content)
            self.check_runs.append(created)
            return httpx.Response(201, json=created)
        if (match := re.fullmatch(rf"{base}/check-runs/(\d+)", path)) and request.method == "PATCH":
            [found] = [run for run in self.check_runs if run["id"] == int(match.group(1))]
            found.update(json.loads(request.content))
            return httpx.Response(200, json=found)
        return httpx.Response(404, json={"message": "Not Found"})

    def checks_named(self, name: str) -> list[dict[str, Any]]:
        """The check runs of one name, oldest first."""
        return [run for run in self.check_runs if run["name"] == name]

    def tarball_fetches(self) -> int:
        """How many times the archive was requested from the API."""
        return sum(1 for request in self.requests if "/tarball/" in request.url.path)


@pytest.fixture(scope="session")
def private_key_pem() -> str:
    """One RSA key for the whole session."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


@pytest.fixture
def bind(auth_client):
    """A factory creating a workspace bound to the test repository, before the App exists."""

    def create(name: str = "infra", **fields: Any) -> dict[str, Any]:
        payload = {
            "name": name,
            "engine_version": "1.11.4",
            "run_role_arn": ROLE,
            "vcs_repo": REPO,
            "tracked_branch": "main",
        } | fields
        response = auth_client.post("/api/v1/workspaces", json=payload)
        assert response.status_code == 201, response.text
        return response.json()

    return create


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch, private_key_pem: str) -> Iterator[Any]:
    """A factory that configures the App against a fake GitHub, called after binding."""

    def enable() -> FakeGitHub:
        fake = FakeGitHub()
        monkeypatch.setattr(reporting, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(fake.handle)))
        monkeypatch.setattr(webhooks, "sleep", lambda *_args, **_kwargs: None)
        monkeypatch.setenv("GITHUB_APP_ID", str(APP_ID))
        monkeypatch.setenv("GITHUB_PRIVATE_KEY", private_key_pem)
        settings_module.reset_settings_cache()
        loader.invalidate()
        return fake

    yield enable
    loader.invalidate()
    settings_module.reset_settings_cache()


@pytest.fixture(autouse=True)
def reported(monkeypatch):
    """The uploads reported as starting no run, as upload id and skipped workspaces."""
    calls: list[tuple[str, list[dict]]] = []

    def record(upload, skipped, **_kwargs):
        calls.append((str(upload["upload_id"]), [dict(item) for item in skipped]))
        return True

    monkeypatch.setattr(reporting, "report_upload", record)
    return calls


def push_message(delivery: str = "d-push", **overrides: Any) -> dict[str, Any]:
    """A queued push to main."""
    body = {
        "kind": WEBHOOK_KIND,
        "delivery": delivery,
        "event": "push",
        "repo": REPO,
        "repository_id": REPOSITORY_ID,
        "installation_id": INSTALLATION_ID,
        "actor": "octocat",
        "ref": "refs/heads/main",
        "sha": HEAD_SHA,
        "branch": "main",
        "paths": ["main.tf"],
        "received_at_ms": 1_790_000_000_000,
    }
    return body | overrides


def pr_message(delivery: str = "d-pr") -> dict[str, Any]:
    """A queued pull request 7 from a branch of the same repository."""
    return {
        "kind": WEBHOOK_KIND,
        "delivery": delivery,
        "event": "pull_request",
        "repo": REPO,
        "repository_id": REPOSITORY_ID,
        "installation_id": INSTALLATION_ID,
        "actor": "octocat",
        "ref": "refs/pull/7/merge",
        "pr_number": 7,
        "head_sha": HEAD_SHA,
        "base_sha": BASE_SHA,
        "base_branch": "main",
        "received_at_ms": 1_790_000_000_000,
    }


def consume(message: dict[str, Any], settings) -> str | None:
    """Hand one message to the consumer."""
    return webhooks.handle_record({"body": json.dumps(message)}, settings=settings)


def consumed(message: dict[str, Any], settings) -> str:
    """Hand one message to the consumer and require the upload id it wrote."""
    upload_id = consume(message, settings)
    assert upload_id is not None
    return upload_id


def members(settings, upload_id: str) -> dict[str, bytes]:
    """The files of the ingest object, by name."""
    body = boto3.client("s3", region_name="us-west-2").get_object(
        Bucket=settings.ARTIFACTS_BUCKET, Key=vcs.ingest_key(upload_id)
    )["Body"]
    found: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(body.read()), mode="r:gz") as archive:
        for member in archive.getmembers():
            handle = archive.extractfile(member) if member.isfile() else None
            found[member.name] = handle.read() if handle else b""
    return found


def ingested(settings, upload_id: str) -> list[str]:
    """Drive the ingest consumer on the object this upload wrote."""
    upload = repositories.vcs_uploads(settings).get({"upload_id": upload_id}) or {}
    body = {
        "kind": ingest.INGEST_KIND,
        "bucket": settings.ARTIFACTS_BUCKET,
        "key": vcs.ingest_key(upload_id),
        "size": int(upload["size_bytes"]),
    }
    return ingest.handle_record({"body": json.dumps(body)}, settings=settings)


@pytest.mark.usefixtures("state_machine")
def test_a_push_is_fetched_repacked_and_ingested(settings, bind, github):
    """The archive loses GitHub's top directory, links and state, gains the changed paths, and starts a run."""
    workspace = bind()
    fake = github()
    upload_id = consumed(push_message(), settings)
    assert upload_id == webhooks.upload_id_for("d-push")
    files = members(settings, upload_id)
    assert files[ingest.CHANGED_PATHS_MEMBER] == b"main.tf\n"
    assert "main.tf" in files
    assert "infra/main.tf" in files
    assert "escape" not in files
    assert "terraform.tfstate" not in files
    assert not any(name.startswith("WebbPulse-") for name in files)
    record = repositories.vcs_uploads(settings).get({"upload_id": upload_id}) or {}
    assert record["sha"] == HEAD_SHA
    assert record["branch"] == "main"
    assert record["source"] == "webhook"
    [run_id] = ingested(settings, upload_id)
    run = runs_service.get_run(run_id, settings=settings)
    assert run["workspace_id"] == workspace["workspace_id"]
    assert run["source"] == "vcs_push"
    assert fake.tarball_fetches() == 1


@pytest.mark.usefixtures("state_machine")
def test_a_redelivered_message_writes_nothing_twice(settings, bind, github):
    """The same delivery maps to the same upload, and a written one is not fetched again."""
    bind()
    fake = github()
    first = consumed(push_message(), settings)
    assert consume(push_message(), settings) == first
    assert fake.tarball_fetches() == 1


def test_a_push_to_an_untracked_branch_posts_no_check(settings, bind, github, reported):
    """A branch no workspace tracks gets no aggregate, no record and no fetch."""
    bind()
    fake = github()
    message = push_message(branch="feature", ref="refs/heads/feature")
    assert consume(message, settings) is None
    assert reported == []
    assert fake.tarball_fetches() == 0
    assert repositories.vcs_uploads(settings).get({"upload_id": webhooks.upload_id_for("d-push")}) is None


def test_a_push_to_a_tracked_branch_touching_no_watched_path_is_reported(settings, bind, github, reported):
    """The tracked branch still gets "No runs needed" when the push starts no run."""
    bind(working_directory="infra")
    fake = github()
    upload_id = consumed(push_message(paths=["README.md"]), settings)
    assert reported == [(upload_id, [])]
    assert fake.tarball_fetches() == 0
    assert consume(push_message(paths=["README.md"]), settings) == upload_id
    assert len(reported) == 1


def test_an_unbound_repository_push_posts_no_check(settings, github, reported):
    """With no bound workspace no branch is tracked, so a push posts nothing."""
    github()
    assert consume(push_message(), settings) is None
    assert reported == []


def test_an_unbound_repository_pull_request_is_still_reported(settings, github, reported):
    """A pull request always gets the aggregate, bound or not."""
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA}]
    fake.files = [{"filename": "README.md"}]
    upload_id = consumed(pr_message(), settings)
    assert reported == [(upload_id, [])]


def test_paths_outside_the_trigger_patterns_start_nothing(settings, bind, github, reported):
    """A push touching only other paths is reported and not fetched."""
    bind(working_directory="infra")
    fake = github()
    consume(push_message(paths=["docs/readme.md"]), settings)
    assert fake.tarball_fetches() == 0
    assert len(reported) == 1


@pytest.mark.usefixtures("state_machine")
def test_a_pull_request_waits_for_its_merge_commit(settings, bind, github):
    """Mergeable unknown is read again; the plan uses the merge commit and reports on the head."""
    bind()
    fake = github()
    fake.pulls = [
        {"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": None, "merge_commit_sha": None},
        {"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA},
    ]
    fake.files = [{"filename": "main.tf"}, {"filename": "new.tf", "previous_filename": "old.tf"}]
    upload_id = consumed(pr_message(), settings)
    record = repositories.vcs_uploads(settings).get({"upload_id": upload_id}) or {}
    assert record["sha"] == MERGE_SHA
    assert record["head_sha"] == HEAD_SHA
    assert record["pr_number"] == 7
    assert members(settings, upload_id)[ingest.CHANGED_PATHS_MEMBER] == b"main.tf\nnew.tf\nold.tf\n"
    assert any(f"/tarball/{MERGE_SHA}" in request.url.path for request in fake.requests)
    [run_id] = ingested(settings, upload_id)
    assert runs_service.get_run(run_id, settings=settings)["source"] == "vcs_pr"


def test_a_pull_request_into_staging_never_plans_a_workspace_tracking_main(settings, bind, github, reported):
    """A pull request into a branch no bound workspace tracks is reported as needing no runs."""
    bind("prod", tracked_branch="main")
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA}]
    fake.files = [{"filename": "main.tf"}]
    upload_id = consumed(pr_message() | {"base_branch": "staging", "default_branch": "main"}, settings)
    record = repositories.vcs_uploads(settings).get({"upload_id": upload_id}) or {}
    assert record["base_branch"] == "staging"
    assert record["report_only"] is True
    assert "stack" not in record
    assert reported == [(upload_id, [])]
    assert fake.tarball_fetches() == 0


TIP_A = "1" * 40
TIP_B = "2" * 40


def open_pull(number: int, head: str, base: str, *, state: str = "open") -> dict[str, Any]:
    """A pull request as GitHub lists it for a commit."""
    return {"number": number, "state": state, "head": {"ref": head, "sha": "f" * 40}, "base": {"ref": base}}


def stacked(
    settings, bind, github, base: str, *, stack_base: str | None = None, **fake_fields: Any
) -> tuple[FakeGitHub, dict[str, Any]]:
    """Bind `prod` on main, then consume pull request 7 into `base` with the fake answering `fake_fields`.

    `stack_base` is the native stack's base the delivery carries, when it carries one.

    Returns:
        The fake GitHub and the upload record written.
    """
    bind("prod", tracked_branch="main")
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA}]
    fake.files = [{"filename": "main.tf"}]
    for name, value in fake_fields.items():
        setattr(fake, name, value)
    message = pr_message() | {"base_branch": base, "default_branch": "main", "stack_base": stack_base}
    upload_id = consumed(message, settings)
    return fake, repositories.vcs_uploads(settings).get({"upload_id": upload_id}) or {}


@pytest.mark.usefixtures("state_machine")
def test_a_stack_whose_chain_reaches_a_tracked_branch_plans_on_it(settings, bind, github, reported):
    """Two open pull requests down, the chain reaches main, so prod plans the pull request's own merge commit."""
    fake, record = stacked(
        settings,
        bind,
        github,
        "tw/b",
        branch_tips={"tw/b": TIP_B, "tw/a": TIP_A},
        commit_pulls={
            TIP_B: [open_pull(4, "tw/b", "main", state="closed"), open_pull(6, "tw/b", "tw/a")],
            TIP_A: [open_pull(6, "tw/b", "tw/a"), open_pull(5, "tw/a", "main")],
        },
    )
    assert record["plan_base"] == "main"
    assert record["base_branch"] == "tw/b"
    assert "report_only" not in record
    assert "stack" not in record
    assert reported == []
    assert fake.tarball_fetches() == 1
    [run_id] = ingested(settings, str(record["upload_id"]))
    run = runs_service.get_run(run_id, settings=settings)
    assert run["source"] == "vcs_pr"
    assert run["vcs"]["sha"] == MERGE_SHA
    assert run["vcs"]["head_sha"] == HEAD_SHA


@pytest.mark.usefixtures("state_machine")
def test_a_native_stack_plans_on_its_stack_base_without_walking(settings, bind, github, reported):
    """GitHub's `stack_base` names main, so prod plans the pull request and no chain is read."""
    fake, record = stacked(settings, bind, github, "tw/b", stack_base="main")
    assert record["plan_base"] == "main"
    assert "stack" not in record
    assert reported == []
    assert not any("/commits/" in request.url.path for request in fake.requests)
    [run_id] = ingested(settings, str(record["upload_id"]))
    assert runs_service.get_run(run_id, settings=settings)["vcs"]["head_sha"] == HEAD_SHA


@pytest.mark.usefixtures("reported")
def test_a_native_stack_base_nothing_plans_falls_back_to_the_walk(settings, bind, github):
    """A stack base no workspace plans is not trusted to plan; the walked chain is recorded instead."""
    _, record = stacked(
        settings,
        bind,
        github,
        "tw/b",
        stack_base="feature",
        branch_tips={"tw/b": TIP_B},
        commit_pulls={TIP_B: [open_pull(6, "tw/b", "feature")]},
    )
    assert "plan_base" not in record
    assert record["report_only"] is True
    assert record["stack"]["outcome"] == "untracked"


@pytest.mark.usefixtures("reported")
def test_a_chain_deeper_than_the_walk_is_not_planned(settings, bind, github):
    """A chain that never reaches a planned branch within `MAX_STACK_DEPTH` hops stays neutral and unplanned."""
    depth = webhooks.MAX_STACK_DEPTH + 1
    branches = [f"tw/{index:02d}" for index in range(depth + 1)]
    tips = {branch: f"{index + 1:040x}" for index, branch in enumerate(branches)}
    pulls = {
        tips[branch]: [open_pull(100 + index, branch, branches[index + 1] if index < depth else "main")]
        for index, branch in enumerate(branches)
    }
    _, record = stacked(settings, bind, github, branches[0], branch_tips=tips, commit_pulls=pulls)
    assert "plan_base" not in record
    assert record["stack"]["outcome"] == "too_deep"
    assert len(record["stack"]["below"]) == webhooks.MAX_STACK_DEPTH


@pytest.mark.usefixtures("reported")
def test_a_stack_whose_chain_ends_at_an_untracked_branch_records_it(settings, bind, github):
    """The pull request below targets a branch no workspace plans and no open pull request heads."""
    _, record = stacked(
        settings,
        bind,
        github,
        "tw/b",
        branch_tips={"tw/b": TIP_B},
        commit_pulls={TIP_B: [open_pull(6, "tw/b", "feature")]},
    )
    assert record["stack"] == {"below": [{"number": 6, "branch": "tw/b"}], "ends_at": "feature", "outcome": "untracked"}


@pytest.mark.usefixtures("reported")
def test_a_base_no_open_pull_request_heads_is_not_a_stack(settings, bind, github):
    """A closed pull request headed by the base does not make a stack, so the upload stays "No runs needed"."""
    _, record = stacked(
        settings,
        bind,
        github,
        "tw/b",
        branch_tips={"tw/b": TIP_B},
        commit_pulls={TIP_B: [open_pull(6, "tw/b", "main", state="closed")]},
    )
    assert "stack" not in record


@pytest.mark.usefixtures("reported")
def test_a_looping_chain_stops(settings, bind, github):
    """Two pull requests based on each other's branches end the walk instead of looping."""
    _, record = stacked(
        settings,
        bind,
        github,
        "tw/b",
        branch_tips={"tw/b": TIP_B, "tw/a": TIP_A},
        commit_pulls={TIP_B: [open_pull(6, "tw/b", "tw/a")], TIP_A: [open_pull(5, "tw/a", "tw/b")]},
    )
    assert record["stack"]["outcome"] == "too_deep"
    assert [link["number"] for link in record["stack"]["below"]] == [6, 5]


@pytest.mark.usefixtures("reported")
def test_a_chain_past_the_depth_bound_stops(settings, bind, github, monkeypatch):
    """The walk follows at most `MAX_STACK_DEPTH` pull requests."""
    monkeypatch.setattr(webhooks, "MAX_STACK_DEPTH", 1)
    _, record = stacked(
        settings,
        bind,
        github,
        "tw/b",
        branch_tips={"tw/b": TIP_B, "tw/a": TIP_A},
        commit_pulls={TIP_B: [open_pull(6, "tw/b", "tw/a")], TIP_A: [open_pull(5, "tw/a", "main")]},
    )
    assert record["stack"] == {"below": [{"number": 6, "branch": "tw/b"}], "ends_at": "tw/a", "outcome": "too_deep"}


@pytest.mark.usefixtures("reported")
def test_an_unreadable_chain_is_recorded_rather_than_passed(settings, bind, github):
    """GitHub refusing the lookup records the chain as unreadable, never as not stacked."""
    _, record = stacked(settings, bind, github, "tw/b", commit_pulls_status=500)
    assert record["stack"] == {"below": [], "ends_at": "tw/b", "outcome": "unreadable"}


@pytest.mark.usefixtures("state_machine")
def test_a_planned_base_never_walks_the_chain(settings, bind, github):
    """A pull request into a tracked branch plans, and asks GitHub nothing about stacks."""
    bind("prod", tracked_branch="main")
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA}]
    fake.files = [{"filename": "main.tf"}]
    consumed(pr_message(), settings)
    assert not any(request.url.path.endswith("/pulls") for request in fake.requests)


def planned_check(name: str) -> dict[str, Any]:
    """A completed check this App posted on the head for a plan against the old base."""
    return {
        "id": 100,
        "app": {"id": APP_ID},
        "name": f"webbpulse-terraform/{name}",
        "head_sha": HEAD_SHA,
        "status": "completed",
        "conclusion": "success",
        "output": {"title": "Planned", "summary": "1 to add"},
    }


def retargeted(settings, bind, github, message: dict[str, Any]) -> tuple[FakeGitHub, str, str]:
    """Bind `prod` on main and `stage` on staging, then consume `message` for a pull request now into staging.

    Returns:
        The fake GitHub, the upload id and the `stage` workspace id.
    """
    bind("prod", tracked_branch="main")
    stage = bind("stage", tracked_branch="staging")
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA}]
    fake.files = [{"filename": "main.tf"}]
    fake.check_runs = [planned_check("prod")]
    upload_id = consumed(message | {"base_branch": "staging", "default_branch": "main"}, settings)
    return fake, upload_id, str(stage["workspace_id"])


@pytest.mark.usefixtures("state_machine")
def test_a_base_change_plans_the_new_base_and_retires_the_old_check(settings, bind, github):
    """Retargeted from main to staging, the staging workspace plans and prod's check turns neutral."""
    fake, upload_id, stage = retargeted(settings, bind, github, pr_message() | {"base_changed": True})
    [run_id] = ingested(settings, upload_id)
    run = runs_service.get_run(run_id, settings=settings)
    assert run["source"] == "vcs_pr"
    assert run["workspace_id"] == stage
    old, new = fake.checks_named("webbpulse-terraform/prod")
    assert new["status"] == "completed"
    assert new["conclusion"] == "neutral"
    assert new["head_sha"] == HEAD_SHA
    assert new["output"]["title"] == webhooks.BASE_CHANGED_OUTPUT.title
    assert old["conclusion"] == "success"
    assert old["output"]["title"] == reporting.SUPERSEDED.title
    assert fake.checks_named("webbpulse-terraform/stage") == []


def old_base_run(settings, run_id: str, workspace_id: str, status: str) -> None:
    """Store a plan pull request 7 started against its old base."""
    repositories.runs(settings).put(
        {
            "run_id": run_id,
            "workspace_id": workspace_id,
            "status": status,
            "plan_only": True,
            "source": "vcs_pr",
            "vcs": {
                "repo": REPO,
                "repository_id": REPOSITORY_ID,
                "sha": MERGE_SHA,
                "head_sha": HEAD_SHA,
                "pr_number": 7,
            },
            "created_at": "2026-12-10T00:00:00Z",
        }
    )


@pytest.mark.usefixtures("state_machine")
def test_a_base_change_retires_the_old_base_plans_of_workspaces_it_no_longer_plans(settings, bind, github):
    """A queued or planning old-base plan is cancelled, a finished one only marked, and the new base's untouched."""
    prod = str(bind("prod", tracked_branch="main")["workspace_id"])
    stage = str(bind("stage", tracked_branch="staging")["workspace_id"])
    old_base_run(settings, "run-01M9A000000000000000000001", prod, "pending")
    old_base_run(settings, "run-01M9A000000000000000000002", prod, "planning")
    old_base_run(settings, "run-01M9A000000000000000000003", prod, "errored")
    old_base_run(settings, "run-01M9A000000000000000000004", stage, "planning")
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA}]
    fake.files = [{"filename": "main.tf"}]
    message = pr_message() | {"base_branch": "staging", "default_branch": "main", "base_changed": True}
    consumed(message, settings)

    def stored(suffix: str) -> dict[str, Any]:
        """The stored old-base run with this id suffix."""
        return runs_service.get_run(f"run-01M9A00000000000000000000{suffix}", settings=settings)

    retired = {"base_branch": "staging", "head_sha": HEAD_SHA}
    assert [(stored(n)["status"], stored(n).get("base_retired")) for n in "123"] == [
        ("cancelled", retired),
        ("cancelled", retired),
        ("errored", retired),
    ]
    assert stored("4")["status"] == "planning"
    assert "base_retired" not in stored("4")


@pytest.mark.usefixtures("state_machine")
def test_a_new_head_leaves_old_plans_unretired(settings, bind, github):
    """Only a base change retires plans; an ordinary delivery leaves them to the newer runs."""
    prod = str(bind("prod", tracked_branch="main")["workspace_id"])
    bind("stage", tracked_branch="staging")
    old_base_run(settings, "run-01M9A000000000000000000001", prod, "planning")
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA}]
    fake.files = [{"filename": "main.tf"}]
    consumed(pr_message() | {"base_branch": "staging", "default_branch": "main"}, settings)
    run = runs_service.get_run("run-01M9A000000000000000000001", settings=settings)
    assert run["status"] == "planning"
    assert "base_retired" not in run


@pytest.mark.usefixtures("state_machine")
def test_a_new_head_leaves_other_workspaces_checks_alone(settings, bind, github):
    """Only a base change retires checks; an ordinary pull request delivery never touches them."""
    fake, _, _ = retargeted(settings, bind, github, pr_message())
    [check] = fake.checks_named("webbpulse-terraform/prod")
    assert check["conclusion"] == "success"
    assert check["output"]["title"] == "Planned"


@pytest.mark.usefixtures("state_machine")
def test_a_stacked_pull_request_retargeted_onto_its_plan_base_retires_nothing(settings, bind, github):
    """Planned on main through its stack, then moved from `tw/a` onto main, prod's plan and check stand."""
    prod = str(bind("prod", tracked_branch="main")["workspace_id"])
    old_base_run(settings, "run-01M9A000000000000000000001", prod, "planning")
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA}]
    fake.files = [{"filename": "main.tf"}]
    fake.check_runs = [planned_check("prod")]
    message = pr_message() | {"base_branch": "main", "default_branch": "main", "base_changed": True}
    upload_id = consumed(message, settings)
    run = runs_service.get_run("run-01M9A000000000000000000001", settings=settings)
    assert run["status"] == "planning"
    assert "base_retired" not in run
    assert [check["conclusion"] for check in fake.checks_named("webbpulse-terraform/prod")] == ["success"]
    record = repositories.vcs_uploads(settings).get({"upload_id": upload_id}) or {}
    assert "plan_base" not in record


@pytest.mark.usefixtures("state_machine")
def test_joining_a_native_stack_retires_nothing_its_stack_base_plans(settings, bind, github):
    """A `stacked` delivery on `tw/a` whose stack targets main keeps prod's plan and check."""
    prod = str(bind("prod", tracked_branch="main")["workspace_id"])
    old_base_run(settings, "run-01M9A000000000000000000001", prod, "planning")
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA}]
    fake.files = [{"filename": "main.tf"}]
    fake.check_runs = [planned_check("prod")]
    message = pr_message() | {
        "base_branch": "tw/a",
        "default_branch": "main",
        "base_changed": True,
        "stack_base": "main",
    }
    consumed(message, settings)
    run = runs_service.get_run("run-01M9A000000000000000000001", settings=settings)
    assert "base_retired" not in run
    assert [check["conclusion"] for check in fake.checks_named("webbpulse-terraform/prod")] == ["success"]


def test_a_base_change_to_a_base_nothing_plans_is_reported_and_retires(settings, bind, github, reported):
    """Moved to a base no workspace tracks, the aggregate says no runs and the old plan's check turns neutral."""
    bind("prod", tracked_branch="main")
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA}]
    fake.files = [{"filename": "main.tf"}]
    fake.check_runs = [planned_check("prod")]
    message = pr_message() | {"base_branch": "feature-base", "default_branch": "main", "base_changed": True}
    upload_id = consumed(message, settings)
    assert reported == [(upload_id, [])]
    assert fake.tarball_fetches() == 0
    assert [check["conclusion"] for check in fake.checks_named("webbpulse-terraform/prod")] == ["success", "neutral"]


def test_a_pull_request_still_computing_is_retried(settings, bind, github):
    """A merge state that never settles raises, so SQS delivers the message again."""
    bind()
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": None, "merge_commit_sha": None}]
    with pytest.raises(webhooks.MergeStatePendingError):
        consume(pr_message(), settings)


@pytest.mark.parametrize(
    "pull",
    [
        {"state": "open", "head": {"sha": "f" * 40}, "mergeable": True, "merge_commit_sha": MERGE_SHA},
        {"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": False, "merge_commit_sha": None},
        {"state": "closed", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA},
    ],
    ids=["head-moved", "conflicts", "closed"],
)
def test_a_pull_request_github_has_moved_past_is_dropped(settings, bind, github, reported, pull):
    """A newer head, a conflict or a closed request leave nothing behind."""
    bind()
    fake = github()
    fake.pulls = [pull]
    assert consume(pr_message(), settings) is None
    assert reported == []
    assert fake.tarball_fetches() == 0


@pytest.mark.usefixtures("state_machine")
def test_a_flagged_workspace_plans_a_pull_request_touching_no_watched_path(settings, bind, github):
    """`pr_plans_ignore_triggers` fetches and plans an application only pull request."""
    workspace = bind(working_directory="infra", pr_plans_ignore_triggers=True)
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA}]
    fake.files = [{"filename": "app/main.py"}]
    upload_id = consumed(pr_message(), settings)
    record = repositories.vcs_uploads(settings).get({"upload_id": upload_id}) or {}
    assert "report_only" not in record
    [run_id] = ingested(settings, upload_id)
    run = runs_service.get_run(run_id, settings=settings)
    assert run["workspace_id"] == workspace["workspace_id"]
    assert run["plan_only"] is True


def test_a_flagged_workspace_still_filters_pushes(settings, bind, github, reported):
    """A push touching no watched path is reported as needing no runs and never fetched."""
    bind(working_directory="infra", pr_plans_ignore_triggers=True)
    fake = github()
    upload_id = consumed(push_message(paths=["app/main.py"]), settings)
    assert reported == [(upload_id, [])]
    assert fake.tarball_fetches() == 0


def failed_checks(fake: FakeGitHub) -> dict[str, tuple[str, str]]:
    """Every check posted on the head, by name, as its conclusion and title."""
    return {
        run["name"]: (run["conclusion"], run["output"]["title"])
        for run in fake.check_runs
        if run["head_sha"] == HEAD_SHA
    }


def test_a_conflicted_pull_request_fails_a_flagged_workspace_check(settings, bind, github, reported):
    """A pull request with no merge commit to plan fails the flagged workspace's check and the aggregate."""
    bind("prod", pr_plans_ignore_triggers=True)
    bind("other")
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": False, "merge_commit_sha": None}]
    assert consume(pr_message(), settings) is None
    assert failed_checks(fake) == {
        "webbpulse-terraform/prod": ("failure", reporting.DROPPED_TITLE),
        "webbpulse-terraform": ("failure", "Workspace could not run"),
    }
    [check] = fake.checks_named("webbpulse-terraform/prod")
    assert check["output"]["summary"] == webhooks.UNMERGEABLE_REASON
    assert fake.tarball_fetches() == 0
    assert reported == []


def queued(message: dict[str, Any], receives: int) -> dict[str, Any]:
    """The SQS record for `message` on its `receives`th receive."""
    return {"body": json.dumps(message), "attributes": {"ApproximateReceiveCount": str(receives)}}


def test_a_merge_commit_that_never_settles_fails_on_the_last_receive(settings, bind, github):
    """The last receive before the dead letter queue fails the flagged check, then still raises."""
    bind("prod", pr_plans_ignore_triggers=True)
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": None, "merge_commit_sha": None}]
    with pytest.raises(webhooks.MergeStatePendingError):
        webhooks.handle_record(queued(pr_message(), webhooks.MAX_RECEIVES - 1), settings=settings)
    assert fake.check_runs == []
    with pytest.raises(webhooks.MergeStatePendingError):
        webhooks.handle_record(queued(pr_message(), webhooks.MAX_RECEIVES), settings=settings)
    conclusion, title = failed_checks(fake)["webbpulse-terraform/prod"]
    assert (conclusion, title) == ("failure", reporting.DROPPED_TITLE)
    [check] = fake.checks_named("webbpulse-terraform/prod")
    assert "MergeStatePendingError" in check["output"]["summary"]


def test_an_unflagged_workspace_posts_nothing_on_the_last_receive(settings, bind, github):
    """Without the flag a parked delivery posts no check, as before."""
    bind("prod")
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": None, "merge_commit_sha": None}]
    with pytest.raises(webhooks.MergeStatePendingError):
        webhooks.handle_record(queued(pr_message(), webhooks.MAX_RECEIVES), settings=settings)
    assert fake.check_runs == []


def test_a_push_posts_nothing_on_the_last_receive(settings, bind, github):
    """The flag covers pull requests only, so a parked push posts no check."""
    bind("prod", pr_plans_ignore_triggers=True)
    fake = github()
    fake.redirect = "https://attacker.example.com/archive.tar.gz"
    with pytest.raises(webhooks.TarballUnavailableError):
        webhooks.handle_record(queued(push_message(), webhooks.MAX_RECEIVES), settings=settings)
    assert fake.check_runs == []


def test_a_head_moved_on_is_not_failed_on_the_last_receive(settings, bind, github):
    """A newer head owns the checks, so a parked delivery for the old head posts nothing."""
    bind("prod", pr_plans_ignore_triggers=True)
    fake = github()
    pending = {"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": None, "merge_commit_sha": None}
    moved = {"state": "open", "head": {"sha": "f" * 40}, "mergeable": True, "merge_commit_sha": MERGE_SHA}
    fake.pulls = [pending] * webhooks.MERGEABLE_ATTEMPTS + [moved]
    with pytest.raises(webhooks.MergeStatePendingError):
        webhooks.handle_record(queued(pr_message(), webhooks.MAX_RECEIVES), settings=settings)
    assert fake.check_runs == []


@pytest.mark.usefixtures("state_machine")
def test_a_capped_file_listing_means_every_path(settings, bind, github):
    """Past the listing cap the changed paths are `*`."""
    bind()
    fake = github()
    fake.pulls = [{"state": "open", "head": {"sha": HEAD_SHA}, "mergeable": True, "merge_commit_sha": MERGE_SHA}]
    fake.files = [{"filename": f"f{index}.tf"} for index in range(500)]
    upload_id = consumed(pr_message(), settings)
    assert members(settings, upload_id)[ingest.CHANGED_PATHS_MEMBER] == b"*\n"


def test_a_redirect_off_codeload_is_refused(settings, bind, github):
    """The archive is only followed to GitHub's own download host."""
    bind()
    fake = github()
    fake.redirect = "https://attacker.example.com/archive.tar.gz"
    with pytest.raises(webhooks.TarballUnavailableError):
        consume(push_message(), settings)


@pytest.mark.usefixtures("state_machine")
def test_the_events_route_hands_the_kind_to_this_consumer(settings, bind, github):
    """The dispatcher knows the kind, so the runs function consumes the queue."""
    bind()
    github()
    dispatch.route_record({"body": json.dumps(push_message())}, settings=settings)
    assert repositories.vcs_uploads(settings).get({"upload_id": webhooks.upload_id_for("d-push")})


def test_a_malformed_message_is_refused(settings):
    """A body lacking its event's fields parks on the dead letter queue."""
    with pytest.raises(MalformedDeliveryError):
        consume({"kind": WEBHOOK_KIND, "event": "push"}, settings)


def rerun_message(delivery: str = "d-rerun", workspace: str | None = "a") -> dict[str, Any]:
    """A re-run of pull request 7's head, received after `pr_message`, scoped to `workspace` when given."""
    check = f"webbpulse-terraform/{workspace}" if workspace else "webbpulse-terraform"
    return pr_message(delivery) | {
        "rerun_check": check,
        "rerun_workspace": workspace,
        "received_at_ms": 1_790_000_060_000,
    }


def open_head(fake: FakeGitHub, head: str = HEAD_SHA, state: str = "open") -> None:
    """Answer pull request 7 as open at `head`, mergeable, with one changed file."""
    fake.pulls = [{"state": state, "head": {"sha": head}, "mergeable": True, "merge_commit_sha": MERGE_SHA}]
    fake.files = [{"filename": "main.tf"}]


@pytest.mark.usefixtures("state_machine")
def test_a_workspace_check_rerun_plans_that_workspace_alone(settings, bind, github):
    """Re-running `webbpulse-terraform/a` plans the same head on `a` and leaves `b` alone."""
    a = bind("a")
    bind("b")
    open_head(github())
    upload_id = consumed(rerun_message(), settings)
    record = repositories.vcs_uploads(settings).get({"upload_id": upload_id}) or {}
    assert record["rerun_workspace"] == "a"
    [run_id] = ingested(settings, upload_id)
    run = runs_service.get_run(run_id, settings=settings)
    assert run["workspace_id"] == a["workspace_id"]
    assert run["source"] == "vcs_pr"
    assert run["vcs"]["head_sha"] == HEAD_SHA


@pytest.mark.usefixtures("state_machine")
def test_a_suite_rerun_replans_every_workspace(settings, bind, github):
    """Re-running every check plans each workspace the pull request triggers."""
    bind("a")
    bind("b")
    open_head(github())
    assert len(ingested(settings, consumed(rerun_message(workspace=None), settings))) == 2


@pytest.mark.usefixtures("state_machine")
def test_a_rerun_supersedes_the_plan_it_replaces(settings, bind, github):
    """The earlier plan of the same head is marked superseded by the re-run, so the aggregate counts the new one."""
    bind("a")
    fake = github()
    open_head(fake)
    [first] = ingested(settings, consumed(pr_message(), settings))
    [second] = ingested(settings, consumed(rerun_message(), settings))
    assert second > first
    old = runs_service.get_run(first, settings=settings)
    assert old["superseded_by"] == {"run_id": second, "sha": HEAD_SHA}
    assert fake.tarball_fetches() == 2


def test_a_rerun_of_a_commit_the_pull_request_moved_past_is_concluded_neutral(settings, bind, github, reported):
    """A re-run of an old head plans nothing and its check turns neutral, naming the new head."""
    bind("a")
    fake = github()
    open_head(fake, head="f" * 40)
    fake.check_runs = [planned_check("a") | {"conclusion": "failure"}]
    assert consume(rerun_message(), settings) is None
    old, new = fake.checks_named("webbpulse-terraform/a")
    assert new["head_sha"] == HEAD_SHA
    assert new["status"] == "completed"
    assert new["conclusion"] == "neutral"
    assert new["output"]["title"] == webhooks.MOVED_ON_TITLE
    assert "fffffff" in new["output"]["summary"]
    assert old["output"]["title"] == reporting.SUPERSEDED.title
    assert fake.tarball_fetches() == 0
    assert reported == []


def test_a_rerun_on_a_closed_pull_request_posts_nothing(settings, bind, github, reported):
    """A closed pull request is not planned and its checks are left as they were."""
    bind("a")
    fake = github()
    open_head(fake, state="closed")
    assert consume(rerun_message(), settings) is None
    assert fake.check_runs == []
    assert reported == []


def test_a_rerun_of_a_workspace_no_longer_planned_is_dropped(settings, bind, github, reported):
    """A scoped re-run whose workspace the pull request no longer triggers neither plans nor rewrites the aggregate."""
    bind("a", working_directory="infra")
    fake = github()
    open_head(fake)
    assert consume(rerun_message(), settings) is None
    assert reported == []
    assert fake.tarball_fetches() == 0

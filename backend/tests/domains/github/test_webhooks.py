"""The webhook route: the signature gate in front of it and the message it queues.

Deliveries are signed with a known secret the way GitHub signs them, and the queue
is moto's, so what is under test is what a real delivery produces: a refusal before
any handler runs, an acknowledgement, or exactly one compact message.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import boto3
import pytest

from app.common.composition import settings as settings_module
from app.common.github import loader
from app.common.github.webhooks import (
    MAX_BODY_BYTES,
    MAX_DELIVERY_AGE,
    TAG_KIND,
    WEBHOOK_KIND,
    WEBHOOK_PATH,
    MalformedDeliveryError,
    delivery_message,
    is_stale,
    parse_message,
    parse_tag_message,
    tag_message,
)
from app.domains.github import webhooks_router
from app.domains.runs.vcs import RECORD_TTL
from tests.domains.github.conftest import APP_ID

if TYPE_CHECKING:
    from collections.abc import Iterator

SECRET = "test-webhook-secret"  # noqa: S105
REPO = "WebbPulse/example-infra"
REPOSITORY_ID = 424242
INSTALLATION_ID = 777
SHA = "a" * 40
BEFORE = "b" * 40


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch, private_key_pem: str) -> Iterator[str]:
    """A webhooks queue and an App whose webhook secret is `SECRET`, wired into the settings."""
    url = boto3.client("sqs", region_name="us-west-2").create_queue(QueueName="webhooks")["QueueUrl"]
    monkeypatch.setenv("GITHUB_WEBHOOKS_QUEUE_URL", url)
    monkeypatch.setenv("GITHUB_APP_ID", str(APP_ID))
    monkeypatch.setenv("GITHUB_PRIVATE_KEY", private_key_pem)
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(webhooks_router, "PULL_REQUEST_DELAY_SECONDS", 0)
    settings_module.reset_settings_cache()
    loader.invalidate()
    yield url
    loader.invalidate()
    settings_module.reset_settings_cache()


@pytest.fixture
def registry_queue(monkeypatch: pytest.MonkeyPatch, queue: str) -> Iterator[str]:  # noqa: ARG001
    """The registry's ingest queue, wired into the settings alongside the webhooks queue."""
    url = boto3.client("sqs", region_name="us-west-2").create_queue(QueueName="registry-ingest")["QueueUrl"]
    monkeypatch.setenv("REGISTRY_INGEST_QUEUE_URL", url)
    settings_module.reset_settings_cache()
    yield url
    settings_module.reset_settings_cache()


def queued(url: str) -> list[dict[str, Any]]:
    """Every message on the queue, with any delay ignored."""
    client = boto3.client("sqs", region_name="us-west-2")
    messages = client.receive_message(QueueUrl=url, MaxNumberOfMessages=10).get("Messages", [])
    return [json.loads(message.get("Body", "")) for message in messages]


def push(**overrides: Any) -> dict[str, Any]:
    """A push payload to main from a repository the App is installed on."""
    body = {
        "ref": "refs/heads/main",
        "before": BEFORE,
        "after": SHA,
        "created": False,
        "deleted": False,
        "forced": False,
        "commits": [
            {"added": ["infra/new.tf"], "removed": [], "modified": ["infra/main.tf"]},
            {"added": [], "removed": ["old.tf"], "modified": ["infra/main.tf"]},
        ],
        "repository": {"id": REPOSITORY_ID, "full_name": REPO, "pushed_at": int(time.time())},
        "installation": {"id": INSTALLATION_ID},
        "sender": {"login": "octocat"},
    }
    return body | overrides


def pull_request(action: str = "opened", head_repository: int = REPOSITORY_ID) -> dict[str, Any]:
    """A pull request payload from a branch of `head_repository`."""
    return {
        "action": action,
        "number": 7,
        "pull_request": {
            "number": 7,
            "head": {"sha": SHA, "ref": "feature", "repo": {"id": head_repository}},
            "base": {"sha": BEFORE, "ref": "main", "repo": {"id": REPOSITORY_ID}},
            "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "repository": {"id": REPOSITORY_ID, "full_name": REPO, "default_branch": "staging"},
        "installation": {"id": INSTALLATION_ID},
        "sender": {"login": "octocat"},
    }


def send(  # noqa: PLR0913
    client, event: str, payload: Any, *, secret: str | None = SECRET, delivery: str = "d-1", raw: bytes | None = None
):
    """Post one delivery signed with `secret`, or unsigned when it is `None`."""
    body = raw if raw is not None else json.dumps(payload).encode()
    headers = {"X-GitHub-Event": event, "X-GitHub-Delivery": delivery, "Content-Type": "application/json"}
    if secret is not None:
        headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post(WEBHOOK_PATH, content=body, headers=headers)


def test_an_unsigned_delivery_is_refused(client, queue):
    """No signature header is a 401 in the API's error envelope, and nothing is queued."""
    response = send(client, "push", push(), secret=None)
    assert response.status_code == 401
    assert response.json()["error_code"] == "GITHUB_WEBHOOK_REFUSED"
    assert queued(queue) == []


def test_a_delivery_signed_with_another_secret_is_refused(client, queue):
    """A signature under the wrong secret is a 401."""
    assert send(client, "push", push(), secret="not-the-secret").status_code == 401  # noqa: S106
    assert queued(queue) == []


@pytest.mark.usefixtures("queue")
def test_a_bad_signature_never_reaches_the_handler(client, monkeypatch):
    """The gate answers before routing, so even a body the handler would reject is a 401."""
    monkeypatch.setattr(webhooks_router, "delivery_message", lambda *_args, **_kwargs: pytest.fail("handler ran"))
    assert send(client, "push", None, secret="wrong", raw=b"not json").status_code == 401  # noqa: S106


def test_with_no_secret_configured_every_delivery_is_refused(client, queue, monkeypatch):
    """An App without a webhook secret accepts nothing, however the delivery is signed."""
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET")
    loader.invalidate()
    response = send(client, "push", push())
    assert response.status_code == 503
    assert response.json()["error_code"] == "GITHUB_WEBHOOK_REFUSED"
    assert queued(queue) == []


def test_a_delivery_over_the_body_cap_is_refused_unread(client, queue, monkeypatch):
    """A body past `MAX_BODY_BYTES` is a 413, even when correctly signed, and nothing is queued."""
    monkeypatch.setattr(webhooks_router, "delivery_message", lambda *_args, **_kwargs: pytest.fail("handler ran"))
    oversized = b"x" * (MAX_BODY_BYTES + 1)
    response = send(client, "push", None, raw=oversized)
    assert response.status_code == 413
    assert response.json()["error_code"] == "GITHUB_WEBHOOK_REFUSED"
    assert queued(queue) == []


@pytest.mark.usefixtures("queue")
def test_a_delivery_at_the_body_cap_reaches_the_signature_check(client):
    """A body of exactly `MAX_BODY_BYTES` is read and judged on its signature, not its size."""
    at_cap = b"x" * MAX_BODY_BYTES
    assert send(client, "push", None, secret="wrong", raw=at_cap).status_code == 401  # noqa: S106


def test_the_gate_lets_other_paths_through(client, queue):
    """Only the webhook path is guarded; an unsigned post beneath it reaches routing and 404s."""
    response = client.post(f"{WEBHOOK_PATH}/elsewhere", content=b"{}")
    assert response.status_code == 404
    assert queued(queue) == []


def test_a_signed_push_is_queued_with_its_changed_paths(client, queue):
    """The message carries the repository, the commit, the branch and the union of changed paths."""
    response = send(client, "push", push())
    assert response.status_code == 202
    [message] = queued(queue)
    assert message["kind"] == WEBHOOK_KIND
    assert message["delivery"] == "d-1"
    assert message["repo"] == REPO
    assert message["repository_id"] == str(REPOSITORY_ID)
    assert message["installation_id"] == INSTALLATION_ID
    assert message["sha"] == SHA
    assert message["branch"] == "main"
    assert message["paths"] == ["infra/main.tf", "infra/new.tf", "old.tf"]
    assert message["received_at_ms"] > 0
    assert parse_message({"body": json.dumps(message)})["sha"] == SHA


def test_a_signed_pull_request_is_queued_against_its_merge_ref(client, queue):
    """A pull request message names the merge ref, the number and the unverified head."""
    assert send(client, "pull_request", pull_request()).status_code == 202
    [message] = queued(queue)
    assert message["ref"] == "refs/pull/7/merge"
    assert message["pr_number"] == 7
    assert message["head_sha"] == SHA
    assert message["base_branch"] == "main"
    assert message["default_branch"] == "staging"


def test_a_base_branch_change_is_queued_as_one(client, queue):
    """Moving a pull request to another base queues it against the new base, marked as a base change."""
    payload = pull_request(action="edited") | {
        "changes": {"base": {"ref": {"from": "tw/stack-01"}, "sha": {"from": BEFORE}}}
    }
    assert send(client, "pull_request", payload).status_code == 202
    [message] = queued(queue)
    assert message["base_changed"] is True
    assert message["base_branch"] == "main"
    assert message["head_sha"] == SHA
    assert parse_message({"body": json.dumps(message)})["pr_number"] == 7


@pytest.mark.parametrize(
    "changes",
    [{"title": {"from": "Old title"}}, {"body": {"from": "Old body"}}, {}],
    ids=["title", "body", "no-changes"],
)
def test_an_edit_that_keeps_the_base_queues_nothing(client, queue, changes):
    """A title or body edit changes no plan, so it is acknowledged and dropped."""
    assert send(client, "pull_request", pull_request(action="edited") | {"changes": changes}).status_code == 202
    assert queued(queue) == []


def test_a_native_stack_carries_its_stack_base():
    """A pull request in a native stack carries the branch the whole stack targets."""
    payload = pull_request()
    payload["pull_request"]["base"]["ref"] = "tw/stack-01"
    payload["pull_request"]["stack"] = {"number": 3, "position": 2, "size": 3, "base": {"ref": "main", "sha": BEFORE}}
    message = delivery_message("pull_request", "d-1", payload)
    assert message is not None
    assert message["base_branch"] == "tw/stack-01"
    assert message["stack_base"] == "main"
    assert message["base_changed"] is False


@pytest.mark.parametrize("stack", [None, {}, {"base": None}, {"base": {"ref": ""}}, "main"])
def test_a_pull_request_outside_a_stack_has_no_stack_base(stack):
    """No stack, or one without a base branch, carries no `stack_base`."""
    payload = pull_request()
    payload["pull_request"]["stack"] = stack
    message = delivery_message("pull_request", "d-1", payload)
    assert message is not None
    assert message["stack_base"] is None


def test_joining_a_stack_is_queued_as_a_base_change(client, queue):
    """The `stacked` action re-plans the pull request against its stack's base, like a retarget."""
    payload = pull_request(action="stacked")
    payload["pull_request"]["stack"] = {"base": {"ref": "staging"}}
    assert send(client, "pull_request", payload).status_code == 202
    [message] = queued(queue)
    assert message["base_changed"] is True
    assert message["stack_base"] == "staging"


def test_an_ordinary_pull_request_is_not_a_base_change():
    """Opening a pull request is not marked as a base change."""
    message = delivery_message("pull_request", "d-1", pull_request())
    assert message is not None
    assert message["base_changed"] is False


def test_a_ping_is_answered_and_not_queued(client, queue):
    """GitHub's ping on hook setup gets a 200."""
    assert send(client, "ping", {"zen": "Keep it logically awesome."}).status_code == 200
    assert queued(queue) == []


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("pull_request", pull_request(head_repository=999)),
        ("pull_request", pull_request(action="closed")),
        ("push", push(ref="refs/tags/v1.0.0")),
        ("push", push(ref="refs/tags/release-1")),
        ("push", push(deleted=True, after="0" * 40)),
        ("issues", {"action": "opened", "repository": {"id": REPOSITORY_ID, "full_name": REPO}}),
    ],
    ids=["fork", "closed", "tag", "non-semver-tag", "branch-deleted", "other-event"],
)
def test_deliveries_the_bridge_ignores_are_acknowledged(client, queue, event, payload):
    """A fork's pull request, a closed one, a tag, a deleted branch and other events queue nothing for runs."""
    assert send(client, event, payload).status_code == 202
    assert queued(queue) == []


@pytest.mark.usefixtures("queue")
def test_a_signed_body_that_is_not_json_is_a_400(client):
    """A verified but unreadable body is refused by the handler."""
    assert send(client, "push", None, raw=b"not json").status_code == 400


@pytest.mark.usefixtures("queue")
def test_the_gate_leaves_other_routes_alone(auth_client):
    """Only the webhook path is guarded; the rest of the github domain answers as before."""
    assert auth_client.get("/api/v1/github/app").status_code == 200
    assert auth_client.post("/api/v1/github/webhooks/other").status_code == 404


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"created": True}, None),
        ({"forced": True}, None),
        ({"before": "0" * 40}, None),
        ({"commits": []}, None),
    ],
    ids=["new-branch", "forced", "zero-before", "no-commits"],
)
def test_a_push_the_payload_cannot_diff_means_every_path(overrides, expected):
    """A new branch, a forced push and an empty commit list all mean every path."""
    message = delivery_message("push", "d-1", push(**overrides))
    assert message is not None
    assert message["paths"] is expected


def test_a_large_message_drops_its_paths(client, queue):
    """A message past the queue budget goes out saying every path."""
    commits = [{"added": [f"dir/{index:05d}-{'x' * 80}.tf"], "removed": [], "modified": []} for index in range(2500)]
    assert send(client, "push", push(commits=commits)).status_code == 202
    [message] = queued(queue)
    assert message["paths"] is None


def test_a_semver_tag_push_goes_to_the_registry_queue(client, queue, registry_queue):
    """A version tag is queued for the registry and never for the runs function."""
    response = send(client, "push", push(ref="refs/tags/v1.2.3", head_commit={"id": SHA}))
    assert response.status_code == 202
    assert queued(queue) == []
    [message] = queued(registry_queue)
    assert message["kind"] == TAG_KIND
    assert message["tag"] == "v1.2.3"
    assert message["version"] == "1.2.3"
    assert message["sha"] == SHA
    assert message["repository_id"] == str(REPOSITORY_ID)
    assert message["installation_id"] == INSTALLATION_ID
    assert parse_tag_message({"body": json.dumps(message)})["version"] == "1.2.3"


def test_a_tag_ref_with_a_trailing_newline_is_not_queued(client, queue, registry_queue):
    """`$` would let `refs/tags/v1.2.3\\n` through; the whole ref must be the tag."""
    response = send(client, "push", push(ref="refs/tags/v1.2.3\n", head_commit={"id": SHA}))
    assert response.status_code == 202
    assert queued(registry_queue) == []
    assert queued(queue) == []


@pytest.mark.parametrize(
    ("ref", "version"),
    [("refs/tags/v1.0.0", "1.0.0"), ("refs/tags/v2.0.0-rc.1", "2.0.0-rc.1"), ("refs/tags/v0.10.3", "0.10.3")],
)
def test_v_prefixed_version_tags_publish(ref, version):
    """`vX.Y.Z` names a version, prereleases included."""
    message = tag_message("push", "d-1", push(ref=ref))
    assert message is not None
    assert message["version"] == version


@pytest.mark.parametrize(
    "ref",
    [
        "refs/tags/release-1",
        "refs/tags/v1.0",
        "refs/tags/v01.0.0",
        "refs/tags/latest",
        "refs/heads/v1.0.0",
        "refs/tags/2.99.0",
        "refs/tags/1.0.0-rc.1",
        "refs/tags/v1.0.0\n",
    ],
)
def test_other_refs_are_not_versions(ref):
    """Anything but a `v`-prefixed semantic version tag publishes nothing, a bare `X.Y.Z` included."""
    assert tag_message("push", "d-1", push(ref=ref)) is None


def test_a_commit_sha_with_a_trailing_newline_is_refused_at_the_boundary():
    """`$` would let a sha ending in a newline through; the whole value must be the sha."""
    padded = f"{SHA}\n"
    assert tag_message("push", "d-1", push(ref="refs/tags/v1.2.3", after=padded, head_commit={"id": padded})) is None
    message = tag_message("push", "d-1", push(ref="refs/tags/v1.2.3", head_commit={"id": SHA}))
    assert message is not None
    with pytest.raises(MalformedDeliveryError):
        parse_tag_message({"body": json.dumps({**message, "sha": padded})})


def test_a_deleted_tag_publishes_and_unpublishes_nothing(client, queue, registry_queue):
    """Deleting a tag is acknowledged and queues nothing anywhere."""
    payload = push(ref="refs/tags/v1.2.3", deleted=True, after="0" * 40)
    assert send(client, "push", payload).status_code == 202
    assert queued(queue) == []
    assert queued(registry_queue) == []


@pytest.mark.usefixtures("queue")
def test_an_annotated_tag_publishes_its_commit(client, registry_queue):
    """For an annotated tag `after` is the tag object, so the head commit names the commit."""
    tag_object = "e" * 40
    assert (
        send(client, "push", push(ref="refs/tags/v1.2.3", after=tag_object, head_commit={"id": SHA})).status_code == 202
    )
    [message] = queued(registry_queue)
    assert message["sha"] == SHA


def test_a_tag_with_no_registry_here_is_acknowledged(client, queue):
    """An environment without the registry queue drops the tag rather than failing the delivery."""
    assert send(client, "push", push(ref="refs/tags/v1.2.3")).status_code == 202
    assert queued(queue) == []


def test_a_tag_message_missing_a_field_is_malformed():
    """A message the route did not build parks on the dead letter queue."""
    with pytest.raises(MalformedDeliveryError):
        parse_tag_message({"body": json.dumps({"kind": TAG_KIND, "repo": REPO})})
    with pytest.raises(MalformedDeliveryError):
        parse_tag_message({"body": json.dumps({"kind": WEBHOOK_KIND})})


def aged(payload: dict[str, Any], age: timedelta) -> dict[str, Any]:
    """A push payload whose GitHub push time is `age` ago."""
    repository = {**payload["repository"], "pushed_at": int(time.time() - age.total_seconds())}
    return {**payload, "repository": repository}


def test_a_push_older_than_the_redelivery_window_is_dropped(client, queue):
    """A captured push replayed after its dedupe record could expire is acknowledged and never queued."""
    payload = aged(push(), MAX_DELIVERY_AGE + timedelta(minutes=1))
    assert send(client, "push", payload, delivery="replayed").status_code == 202
    assert queued(queue) == []


def test_a_redelivery_inside_the_window_is_queued(client, queue):
    """GitHub's own redelivery of a two day old push still reaches the consumer, whose dedupe settles it."""
    payload = aged(push(), timedelta(days=2))
    assert send(client, "push", payload, delivery="redelivered").status_code == 202
    assert [message["delivery"] for message in queued(queue)] == ["redelivered"]


def test_a_push_with_no_event_time_is_dropped(client, queue):
    """A body that gives no time cannot be placed inside the window, so it is refused."""
    payload = push()
    payload["repository"] = {"id": REPOSITORY_ID, "full_name": REPO}
    assert send(client, "push", payload).status_code == 202
    assert queued(queue) == []


@pytest.mark.usefixtures("queue")
def test_a_stale_tag_push_never_reaches_the_registry(client, registry_queue):
    """The window covers the registry's tag pushes too."""
    payload = aged(push(ref="refs/tags/v1.2.3"), timedelta(days=30))
    assert send(client, "push", payload).status_code == 202
    assert queued(registry_queue) == []


def test_a_stale_pull_request_is_dropped(client, queue):
    """A pull request carries its time in `updated_at`."""
    payload = pull_request()
    payload["pull_request"]["updated_at"] = "2020-01-01T00:00:00Z"
    assert send(client, "pull_request", payload).status_code == 202
    assert queued(queue) == []


def test_a_release_is_placed_by_its_published_time():
    """A release is judged by `published_at`, and a missing or unreadable time is stale."""
    now = datetime(2026, 9, 28, tzinfo=UTC)
    fresh = {"release": {"published_at": "2026-09-27T12:00:00Z"}}
    old = {"release": {"published_at": "2026-09-20T12:00:00Z"}}
    assert not is_stale("release", fresh, now)
    assert is_stale("release", old, now)
    assert is_stale("release", {"release": {"published_at": "yesterday"}}, now)
    assert is_stale("release", {}, now)


def test_the_dedupe_record_outlives_the_window():
    """A replay inside the window must find its record, so the record lasts longer than the window."""

    assert RECORD_TTL > MAX_DELIVERY_AGE


def rerequested(
    event: str = "check_run",
    *,
    name: str = "webbpulse-terraform/infra",
    head_repository: int = REPOSITORY_ID,
    head: str = SHA,
    action: str = "rerequested",
) -> dict[str, Any]:
    """A `check_run` or `check_suite` re-run of the App's check on pull request 7's head."""
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    pulls = [
        {
            "number": 7,
            "head": {"sha": head, "ref": "feature", "repo": {"id": head_repository}},
            "base": {"sha": BEFORE, "ref": "main", "repo": {"id": REPOSITORY_ID}},
        }
    ]
    check: dict[str, Any] = {"head_sha": SHA, "pull_requests": pulls}
    if event == "check_run":
        check |= {"name": name, "status": "completed", "conclusion": "failure", "completed_at": now}
    else:
        check |= {"updated_at": now}
    return {
        "action": action,
        event: check,
        "repository": {"id": REPOSITORY_ID, "full_name": REPO, "default_branch": "staging"},
        "installation": {"id": INSTALLATION_ID},
        "sender": {"login": "octocat"},
    }


def test_a_rerun_of_a_workspace_check_is_queued_as_its_pull_request(client, queue):
    """Re-running `webbpulse-terraform/<workspace>` plans the pull request's head again, scoped to that workspace."""
    assert send(client, "check_run", rerequested(), delivery="d-rerun").status_code == 202
    [message] = queued(queue)
    assert message["event"] == "pull_request"
    assert message["ref"] == "refs/pull/7/merge"
    assert message["pr_number"] == 7
    assert message["head_sha"] == SHA
    assert message["base_branch"] == "main"
    assert message["default_branch"] == "staging"
    assert message["base_changed"] is False
    assert message["rerun_check"] == "webbpulse-terraform/infra"
    assert message["rerun_workspace"] == "infra"
    assert parse_message({"body": json.dumps(message)})["delivery"] == "d-rerun"


@pytest.mark.parametrize(
    ("event", "name"), [("check_suite", "ignored"), ("check_run", "webbpulse-terraform")], ids=["suite", "aggregate"]
)
def test_a_rerun_of_the_suite_or_aggregate_replans_every_workspace(client, queue, event, name):
    """ "Re-run all checks", or the aggregate check, is queued unscoped under the aggregate's name."""
    assert send(client, event, rerequested(event, name=name)).status_code == 202
    [message] = queued(queue)
    assert message["rerun_check"] == "webbpulse-terraform"
    assert message["rerun_workspace"] is None
    assert message["pr_number"] == 7


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("check_run", rerequested(head_repository=999)),
        ("check_run", rerequested(name="ci/build")),
        ("check_run", rerequested(name="webbpulse-terraform/")),
        ("check_run", rerequested(action="created")),
        ("check_suite", rerequested("check_suite", action="requested")),
        ("check_run", {**rerequested(), "check_run": {**rerequested()["check_run"], "pull_requests": []}}),
    ],
    ids=["fork", "other-check", "empty-workspace", "created", "suite-requested", "no-pull-request"],
)
def test_reruns_the_bridge_ignores_are_acknowledged(client, queue, event, payload):
    """A fork's check, another check, an action other than a re-run and a check with no pull request queue nothing."""
    assert send(client, event, payload).status_code == 202
    assert queued(queue) == []


def test_a_rerun_prefers_the_pull_request_still_headed_by_the_commit():
    """Of several pull requests listed, the one whose head is still the check's commit is planned."""
    payload = rerequested()
    moved = {
        **payload["check_run"]["pull_requests"][0],
        "number": 3,
        "head": {"sha": BEFORE, "repo": {"id": REPOSITORY_ID}},
    }
    payload["check_run"]["pull_requests"].insert(0, moved)
    message = delivery_message("check_run", "d-1", payload)
    assert message is not None
    assert message["pr_number"] == 7


def test_a_rerun_of_a_check_older_than_the_window_is_dropped(client, queue):
    """A re-run is placed by its check's `completed_at`, so a replayed old body is refused."""
    payload = rerequested()
    payload["check_run"]["completed_at"] = "2020-01-01T00:00:00Z"
    assert send(client, "check_run", payload).status_code == 202
    assert queued(queue) == []

"""GitHub App webhooks: the signature gate in front of the route, and the queued message.

The webhook route has no authorizer, since GitHub cannot present one. What stands in
for it is `webbpulse.http.GitHubSignatureMiddleware`, the outermost layer of the
application that serves the route, guarding `WEBHOOK_PATH` with `webhook_secret` and a
`MAX_BODY_BYTES` cap. It reads the raw body, checks `X-Hub-Signature-256` against the
`GITHUB_WEBHOOK_SECRET` key of the `app` secret, and answers 401 before any routing,
parsing or handler runs. With no secret configured every delivery is refused with a 503.

A verified delivery the bridge acts on becomes one compact message, built from the
signed payload alone. A branch push or a pull request goes to the webhooks queue
through `delivery_message`, and the runs function reads it back with
`parse_message`. A push of a `v`-prefixed semantic version tag goes to the registry's ingest
queue through `tag_message`, and the registry function reads it back with
`parse_tag_message`; a published release goes the same way through
`release_message` and `parse_release_message`. Both sides live here so the functions share the shape without
importing each other.

A person pressing "Re-run" on one of the App's `webbpulse-terraform` checks, or "Re-run
all checks" on its suite, arrives as `check_run` or `check_suite` `rerequested`, which
GitHub sends only to the App that owns the check. It is queued as the pull request
message the check's head belongs to, so it plans again through the same path a push to
the pull request takes, under the same fork rule.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from webbpulse.integrations.github import GitHubNotConfigured

from .loader import github_app_settings

if TYPE_CHECKING:
    from app.common.composition.settings import Settings

MAX_PUSH_COMMITS: Final = 2048
"""The most commits GitHub lists in one push payload; a list that long may be truncated."""

_log = logging.getLogger(__name__)

WEBHOOK_PATH: Final = "/api/v1/github/webhooks"
"""Where GitHub posts deliveries, and the one path the signature gate guards."""

WEBHOOK_KIND: Final = "github_webhook"
"""The `kind` a queued delivery carries, which the runs function routes on."""

TAG_KIND: Final = "module_tag"
"""The `kind` a queued tag push carries, which the registry function routes on."""

RELEASE_KIND: Final = "provider_release"
"""The `kind` a queued release carries, which the registry function routes on."""

SIGNATURE_HEADER: Final = "x-hub-signature-256"
EVENT_HEADER: Final = "x-github-event"
DELIVERY_HEADER: Final = "x-github-delivery"

MAX_BODY_BYTES: Final = 10 * 1024 * 1024
"""API Gateway's own payload ceiling, so nothing larger can arrive in production."""

MAX_CHANGED_PATHS: Final = 3000
"""More changed paths than this and the message says every path instead."""

PUSH: Final = "push"
PULL_REQUEST: Final = "pull_request"
PING: Final = "ping"
RELEASE: Final = "release"
CHECK_RUN: Final = "check_run"
CHECK_SUITE: Final = "check_suite"

RERUN_EVENTS: Final = frozenset({CHECK_RUN, CHECK_SUITE})
"""The check events a person's "Re-run" arrives as."""

REREQUESTED: Final = "rerequested"
"""The check action GitHub sends the owning App when a person asks for its check again."""

CHECK_NAME: Final = "webbpulse-terraform"
"""The aggregate check's name, and the prefix of every workspace check the App posts."""

PULL_REQUEST_ACTIONS: Final = frozenset({"opened", "synchronize", "reopened"})
"""The pull request actions that change what a speculative plan would read."""

EDITED: Final = "edited"
"""The pull request action GitHub sends for a title, body or base branch change. Only a
base branch change is acted on, since it changes which workspaces plan the pull request."""

STACKED: Final = "stacked"
"""The pull request action GitHub sends when a pull request joins a native stack. It is
acted on like a base branch change, since the stack's base then decides what plans it."""

ZERO_SHA: Final = "0" * 40

MAX_DELIVERY_AGE: Final = timedelta(days=3)
"""The oldest event a delivery may carry. GitHub signs the body but not a time, and
redelivers only deliveries from the past three days, so an older signed body can only
be a replay. The runs dedupe record outlives this window."""

EVENT_TIME_FIELDS: Final = {
    PUSH: ("repository", "pushed_at"),
    PULL_REQUEST: ("pull_request", "updated_at"),
    RELEASE: ("release", "published_at"),
    CHECK_RUN: ("check_run", "completed_at"),
    CHECK_SUITE: ("check_suite", "updated_at"),
}
"""Where each acted on event carries the time GitHub recorded it."""

_BRANCH_REF = re.compile(r"^refs/heads/(?P<branch>.+)$")
_SEMVER_TAG_REF = re.compile(
    r"^refs/tags/(?P<tag>v?(?P<version>(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?))$"
)
_MODULE_TAG_REF = re.compile(
    r"^refs/tags/(?P<tag>v(?P<version>(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?))\Z"
)
_DELIVERY = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")


class MalformedDeliveryError(Exception):
    """A queued delivery this consumer cannot read."""


def webhook_secret(settings: Settings) -> str | None:
    """The webhook secret from the `app` secret, or `None` while there is none."""
    try:
        app = github_app_settings(settings.app_secret_arn, region_name=settings.AWS_REGION_NAME)
    except GitHubNotConfigured:
        return None
    if app.webhook_secret is None:
        return None
    value = app.webhook_secret.get_secret_value()
    return value or None


def _repository(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The repository fields every message carries."""
    repository = payload.get("repository") or {}
    installation = payload.get("installation") or {}
    return {
        "repo": str(repository.get("full_name") or ""),
        "repository_id": str(repository.get("id") or ""),
        "installation_id": int(installation.get("id") or 0),
        "actor": str((payload.get("sender") or {}).get("login") or "github"),
    }


def _push_paths(payload: Mapping[str, Any]) -> list[str] | None:
    """The paths a push changed, or `None` for every path.

    A new branch, a forced push and a push GitHub truncated compare against nothing
    the bridge can trust, so each of them means every path.
    """
    if payload.get("created") or payload.get("forced") or str(payload.get("before", "")) == ZERO_SHA:
        return None
    commits = payload.get("commits")
    if not isinstance(commits, list) or not commits or len(commits) >= MAX_PUSH_COMMITS:
        return None
    paths: set[str] = set()
    for commit in commits:
        if not isinstance(commit, Mapping):
            return None
        for field in ("added", "removed", "modified"):
            paths.update(str(path) for path in commit.get(field) or [])
        if len(paths) > MAX_CHANGED_PATHS:
            return None
    return sorted(paths)


def delivery_message(event: str, delivery: str, payload: Mapping[str, Any]) -> dict[str, Any] | None:  # noqa: PLR0911
    """The queued message for one verified delivery, or `None` when the bridge ignores it.

    A branch push that deleted nothing, and a pull request opened, reopened, pushed
    to or moved to another base branch from a branch of the same repository, are acted
    on. A base branch change, or joining a native stack, is marked `base_changed`, so the
    consumer also retires the checks of workspaces the new base no longer plans; a title
    or body edit is ignored. A pull request in a native stack carries the branch the whole
    stack targets as `stack_base`.
    A pull request from a fork is ignored, because its speculative plan would run fork
    code under the workspace's run role. A re-run of one of the App's checks is queued
    as its pull request's message, through `rerun_message`.
    """
    if not _DELIVERY.match(delivery):
        return None
    base = {"kind": WEBHOOK_KIND, "delivery": delivery, "event": event, **_repository(payload)}
    if not base["repo"] or not base["repository_id"] or not base["installation_id"]:
        return None
    if event == PUSH:
        ref = str(payload.get("ref") or "")
        sha = str(payload.get("after") or "")
        if payload.get("deleted") or not _SHA.match(sha) or sha == ZERO_SHA:
            return None
        branch = _BRANCH_REF.match(ref)
        if branch is None:
            return None
        return {**base, "ref": ref, "sha": sha, "branch": branch.group("branch"), "paths": _push_paths(payload)}
    if event == PULL_REQUEST:
        return _pull_request_message(delivery, base, payload)
    if event in RERUN_EVENTS:
        return rerun_message(event, delivery, base, payload)
    return None


def _pull_request_message(delivery: str, base: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """The queued message for a pull request delivery, or `None` when the bridge ignores it."""
    base_changed = _base_changed(payload) or str(payload.get("action")) == STACKED
    if str(payload.get("action")) not in PULL_REQUEST_ACTIONS and not base_changed:
        return None
    pull = payload.get("pull_request") or {}
    head = pull.get("head") or {}
    base_ref = pull.get("base") or {}
    head_repository = (head.get("repo") or {}).get("id")
    if str(head_repository or "") != base["repository_id"]:
        _log.info("Ignored a pull request from a fork.", extra={"event": "github.webhook.fork", "delivery": delivery})
        return None
    number = pull.get("number") or payload.get("number")
    head_sha = str(head.get("sha") or "")
    if not isinstance(number, int) or number <= 0 or not _SHA.match(head_sha):
        return None
    return {
        **base,
        "ref": f"refs/pull/{number}/merge",
        "pr_number": number,
        "head_sha": head_sha,
        "base_sha": str(base_ref.get("sha") or "") or None,
        "base_branch": str(base_ref.get("ref") or "") or None,
        "default_branch": str((payload.get("repository") or {}).get("default_branch") or "") or None,
        "base_changed": base_changed,
        "stack_base": _stack_base(pull),
    }


def _stack_base(pull: Mapping[str, Any]) -> str | None:
    """The branch a native stack targets as a whole, from `pull_request.stack.base.ref`, or `None` outside one."""
    stack = pull.get("stack")
    if not isinstance(stack, Mapping):
        return None
    base = stack.get("base")
    if not isinstance(base, Mapping):
        return None
    return str(base.get("ref") or "") or None


def _rerun_check(event: str, check: Mapping[str, Any]) -> tuple[str, str | None] | None:
    """The check a re-run names and the workspace it is scoped to, or `None` for another App's check.

    A workspace check `webbpulse-terraform/<name>` scopes the re-run to that workspace;
    the aggregate, or the whole suite, re-plans every workspace the pull request triggers.
    """
    if event == CHECK_SUITE:
        return CHECK_NAME, None
    name = str(check.get("name") or "")
    if name == CHECK_NAME:
        return name, None
    workspace = name.removeprefix(f"{CHECK_NAME}/")
    if workspace == name or not workspace:
        return None
    return name, workspace


def _rerun_pull(check: Mapping[str, Any], repository_id: str, head_sha: str) -> Mapping[str, Any] | None:
    """The pull request of the same repository a re-run check belongs to, or `None` when there is none.

    GitHub lists no pull request for a check whose head is a fork's branch, and one
    whose head or base is another repository is never taken, so a fork's code is never
    planned. The pull request whose head is still the check's commit is preferred; any
    other is taken so the consumer can say the pull request has moved on.
    """
    same: list[Mapping[str, Any]] = []
    for pull in check.get("pull_requests") or []:
        if not isinstance(pull, Mapping):
            continue
        head = pull.get("head") or {}
        base = pull.get("base") or {}
        if str((head.get("repo") or {}).get("id") or "") != repository_id:
            continue
        if str((base.get("repo") or {}).get("id") or "") != repository_id:
            continue
        if isinstance(pull.get("number"), int) and pull["number"] > 0:
            same.append(pull)
    return next((pull for pull in same if str((pull.get("head") or {}).get("sha")) == head_sha), None) or (
        same[0] if same else None
    )


def rerun_message(
    event: str, delivery: str, base: Mapping[str, Any], payload: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The pull request message a `rerequested` check or suite queues, or `None` when there is nothing to re-plan.

    The message plans the check's head again on a fresh upload, `rerun_check` naming
    the check asked for and `rerun_workspace` the one workspace a workspace check
    scopes it to. Any other action, a check another App posted, a head that is not a
    commit, and a check with no pull request of the same repository are ignored.

    Args:
        event: `check_run` or `check_suite`.
        delivery: The delivery id.
        base: The fields every message carries.
        payload: The signed delivery.

    Returns:
        The queued message, or `None`.
    """
    if str(payload.get("action")) != REREQUESTED:
        return None
    check = payload.get(event)
    if not isinstance(check, Mapping):
        return None
    named = _rerun_check(event, check)
    head_sha = str(check.get("head_sha") or "")
    if named is None or not _SHA.match(head_sha):
        return None
    pull = _rerun_pull(check, str(base["repository_id"]), head_sha)
    if pull is None:
        _log.info(
            "Ignored a re-run with no pull request of the same repository.",
            extra={"event": "github.webhook.rerun_unplannable", "delivery": delivery},
        )
        return None
    number = int(pull["number"])
    base_ref = pull.get("base") or {}
    return {
        **base,
        "event": PULL_REQUEST,
        "ref": f"refs/pull/{number}/merge",
        "pr_number": number,
        "head_sha": head_sha,
        "base_sha": str(base_ref.get("sha") or "") or None,
        "base_branch": str(base_ref.get("ref") or "") or None,
        "default_branch": str((payload.get("repository") or {}).get("default_branch") or "") or None,
        "base_changed": False,
        "rerun_check": named[0],
        "rerun_workspace": named[1],
    }


def _base_changed(payload: Mapping[str, Any]) -> bool:
    """Whether a pull request delivery is an edit that moved the pull request to another base branch."""
    if str(payload.get("action")) != EDITED:
        return False
    changes = payload.get("changes")
    return isinstance(changes, Mapping) and isinstance(changes.get("base"), Mapping)


def _timestamp(raw: object) -> datetime | None:
    """An aware datetime from GitHub's epoch seconds or ISO 8601 form, or `None`."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(raw, UTC)
    if isinstance(raw, str) and raw:
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def event_time(event: str, payload: Mapping[str, Any]) -> datetime | None:
    """When GitHub says the delivered event happened, read from the signed payload.

    A push carries `repository.pushed_at`, a pull request `pull_request.updated_at`
    and a release `release.published_at`, each set by GitHub, never by the pusher.
    """
    field = EVENT_TIME_FIELDS.get(event)
    if field is None:
        return None
    holder = payload.get(field[0])
    return _timestamp(holder.get(field[1])) if isinstance(holder, Mapping) else None


def is_stale(event: str, payload: Mapping[str, Any], now: datetime | None = None) -> bool:
    """Whether a delivery is older than `MAX_DELIVERY_AGE`, or carries no event time at all."""
    happened = event_time(event, payload)
    if happened is None:
        return True
    return (now or datetime.now(UTC)) - happened > MAX_DELIVERY_AGE


def semver_version(tag: str) -> str | None:
    """The version a `vX.Y.Z` or `X.Y.Z` tag name names, or `None` for any other tag.

    The provider registry's reading of a release tag. A module version publishes only
    from a `v`-prefixed tag, which `module_tag_version` reads.

    Args:
        tag: The tag name, without `refs/tags/`.

    Returns:
        The version without any `v`, or `None` when the tag is not a semantic version.
    """
    match = _SEMVER_TAG_REF.match(f"refs/tags/{tag}")
    return match.group("version") if match else None


def module_tag_version(tag: str) -> str | None:
    """The module version a `vX.Y.Z` tag name publishes, or `None` for any other tag.

    A bare `X.Y.Z` names no module version, so a tag outside the `v` namespace the tag
    ruleset protects cannot publish one.

    Args:
        tag: The tag name, without `refs/tags/`.

    Returns:
        The version without its `v`, or `None` when the tag is not a `v`-prefixed
        semantic version.
    """
    match = _MODULE_TAG_REF.fullmatch(f"refs/tags/{tag}")
    return match.group("version") if match else None


def tag_message(event: str, delivery: str, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """The registry message for a push of a `v`-prefixed semantic version tag, or `None` for anything else.

    `vX.Y.Z` publishes, a prerelease suffix included; a bare `X.Y.Z` does not. A deleted tag
    publishes nothing and unpublishes nothing, and any other tag is ignored. The
    commit is the push's head commit, since for an annotated tag `after` names the
    tag object rather than the commit it points at.
    """
    if event != PUSH or not _DELIVERY.match(delivery) or payload.get("deleted"):
        return None
    match = _MODULE_TAG_REF.fullmatch(str(payload.get("ref") or ""))
    if match is None:
        return None
    base = _repository(payload)
    if not base["repo"] or not base["repository_id"] or not base["installation_id"]:
        return None
    head = payload.get("head_commit") or {}
    sha = str(head.get("id") or "") if isinstance(head, Mapping) else ""
    if not _SHA.match(sha):
        sha = str(payload.get("after") or "")
    if not _SHA.match(sha) or sha == ZERO_SHA:
        return None
    return {
        "kind": TAG_KIND,
        "delivery": delivery,
        "event": event,
        **base,
        "ref": str(payload["ref"]),
        "tag": match.group("tag"),
        "version": match.group("version"),
        "sha": sha,
    }


def release_message(event: str, delivery: str, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """The registry message for a published release with a semantic version tag, or `None`.

    A release goes to the provider registry: `published` fires once when a release,
    prerelease or not, leaves draft. Every other action and any other tag is ignored.
    """
    if event != RELEASE or not _DELIVERY.match(delivery) or payload.get("action") != "published":
        return None
    release = payload.get("release") or {}
    if not isinstance(release, Mapping) or release.get("draft"):
        return None
    tag = str(release.get("tag_name") or "")
    version = semver_version(tag)
    if version is None:
        return None
    base = _repository(payload)
    if not base["repo"] or not base["repository_id"] or not base["installation_id"]:
        return None
    return {"kind": RELEASE_KIND, "delivery": delivery, "event": event, **base, "tag": tag, "version": version}


def parse_release_message(record: Mapping[str, Any]) -> dict[str, Any]:
    """The queued release one SQS record carries.

    Raises:
        MalformedDeliveryError: The body is not a `provider_release` message with every
            field it needs, so it parks on the dead letter queue.
    """
    raw = record.get("body")
    try:
        body = json.loads(raw) if isinstance(raw, str) else None
    except ValueError as error:
        msg = "The body is not JSON."
        raise MalformedDeliveryError(msg) from error
    if not isinstance(body, dict) or body.get("kind") != RELEASE_KIND:
        msg = f"The body is not a {RELEASE_KIND} message."
        raise MalformedDeliveryError(msg)
    required = ["delivery", "repo", "repository_id", "installation_id", "tag", "version", "actor"]
    missing = [name for name in required if not body.get(name)]
    if missing:
        msg = f"The message lacks {', '.join(missing)}."
        raise MalformedDeliveryError(msg)
    return body


def parse_tag_message(record: Mapping[str, Any]) -> dict[str, Any]:
    """The queued tag push one SQS record carries.

    Raises:
        MalformedDeliveryError: The body is not a `module_tag` message with every field
            it needs, so it parks on the dead letter queue.
    """
    raw = record.get("body")
    try:
        body = json.loads(raw) if isinstance(raw, str) else None
    except ValueError as error:
        msg = "The body is not JSON."
        raise MalformedDeliveryError(msg) from error
    if not isinstance(body, dict) or body.get("kind") != TAG_KIND:
        msg = f"The body is not a {TAG_KIND} message."
        raise MalformedDeliveryError(msg)
    required = ["delivery", "repo", "repository_id", "installation_id", "tag", "version", "sha", "actor"]
    missing = [name for name in required if not body.get(name)]
    if missing:
        msg = f"The message lacks {', '.join(missing)}."
        raise MalformedDeliveryError(msg)
    if not _SHA.match(str(body["sha"])):
        msg = "The message names no commit."
        raise MalformedDeliveryError(msg)
    return body


def parse_message(record: Mapping[str, Any]) -> dict[str, Any]:
    """The queued delivery one SQS record carries.

    Raises:
        MalformedDeliveryError: The body is not a `github_webhook` message with the fields
            its event needs, so it parks on the dead letter queue.
    """
    raw = record.get("body")
    try:
        body = json.loads(raw) if isinstance(raw, str) else None
    except ValueError as error:
        msg = "The body is not JSON."
        raise MalformedDeliveryError(msg) from error
    if not isinstance(body, dict) or body.get("kind") != WEBHOOK_KIND:
        msg = "The body is not a github_webhook message."
        raise MalformedDeliveryError(msg)
    required = ["delivery", "event", "repo", "repository_id", "installation_id", "ref", "actor"]
    if body.get("event") == PUSH:
        required += ["sha", "branch"]
    elif body.get("event") == PULL_REQUEST:
        required += ["pr_number", "head_sha"]
    else:
        msg = "The message names no event the bridge handles."
        raise MalformedDeliveryError(msg)
    missing = [name for name in required if not body.get(name)]
    if missing:
        msg = f"The message lacks {', '.join(missing)}."
        raise MalformedDeliveryError(msg)
    return body


__all__ = [
    "CHECK_NAME",
    "CHECK_RUN",
    "CHECK_SUITE",
    "DELIVERY_HEADER",
    "EDITED",
    "EVENT_HEADER",
    "MAX_CHANGED_PATHS",
    "PING",
    "PULL_REQUEST",
    "PUSH",
    "RELEASE",
    "RELEASE_KIND",
    "REREQUESTED",
    "RERUN_EVENTS",
    "SIGNATURE_HEADER",
    "STACKED",
    "TAG_KIND",
    "WEBHOOK_KIND",
    "WEBHOOK_PATH",
    "MalformedDeliveryError",
    "delivery_message",
    "module_tag_version",
    "parse_message",
    "parse_release_message",
    "parse_tag_message",
    "release_message",
    "rerun_message",
    "semver_version",
    "tag_message",
    "webhook_secret",
]

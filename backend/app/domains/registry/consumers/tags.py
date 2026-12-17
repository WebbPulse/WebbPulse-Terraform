"""The tag consumer: a semantic version tag push publishing that version of each connected module.

The webhook route queues a `module_tag` message for a push of `vX.Y.Z`. Only a
`v`-prefixed tag publishes, since that is the namespace the tag ruleset protects,
and only when the tagged commit is on the repository's default branch, so a tag
pushed on an unmerged commit publishes nothing. Either refusal is logged as
`registry.tag.refused` and acknowledged; a fault asking GitHub about the commit
raises so the message is retried, and nothing publishes meanwhile.

For every module connected to the repository, the version row is claimed
`pending`, the archive at the tag's commit is read through the App's installation
token, repacked with the module at its root, stored under `registry/modules/` and
the row moved to `published`.

A tag sync queues the same message for each tag it imports, carrying a `module`
partition key so only that module publishes it; everything past that is shared,
so a tag the webhook and a sync both deliver publishes once.

Delivery is at least once and GitHub may redeliver. A version already published
is left alone, so a redelivery, or the same version tagged again, changes
nothing. An archive that fails a check marks the version `failed` and is
acknowledged, since retrying cannot change a commit's bytes; a fault reaching
GitHub, S3 or DynamoDB raises so the message is retried and eventually parked.
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import boto3
import httpx
from boto3.dynamodb.conditions import Attr
from webbpulse.dynamodb import ConditionFailed, now_iso
from webbpulse.integrations.github import GitHubAppClient, GitHubError, GitHubNotConfigured

from app.common.composition.settings import Settings, get_settings
from app.common.db import repositories
from app.common.github.archive import download_tarball
from app.common.github.loader import github_app_settings
from app.common.github.webhooks import TAG_KIND, module_tag_version, parse_tag_message
from app.domains.registry import service
from app.domains.registry.archive import InvalidModuleArchive, repack
from app.domains.registry.schemas.registry import MAX_MODULE_BYTES

if TYPE_CHECKING:
    from collections.abc import Mapping

    from mypy_boto3_s3.client import S3Client

_log = logging.getLogger(__name__)

KIND: Final = TAG_KIND
READ_TIMEOUT_SECONDS: Final = 30.0
MAX_ARCHIVE_BYTES: Final = 200_000_000
"""The largest repository archive fetched, so the download and the repack both fit
in the function's temporary storage."""

SKIPPED: Final = "skipped"
REFUSED_EVENT: Final = "registry.tag.refused"
ON_DEFAULT_BRANCH: Final = frozenset({"behind", "identical"})
"""The compare statuses of `default_branch...sha` that put the commit on the default branch."""


class AncestryUnavailableError(Exception):
    """GitHub did not say whether the tagged commit is on the default branch, so SQS retries."""


def _default_branch(app: GitHubAppClient, message: Mapping[str, Any]) -> str | None:
    """The default branch of the tagged repository as the App's installation sees it.

    Args:
        app: The App client the installation token comes from.
        message: The tag message naming the repository and installation.

    Returns:
        The branch name, or `None` when the installation no longer lists the repository.
    """
    listed = app.list_installation_repositories(message["installation_id"])
    for item in listed:
        if str(item.get("id") or "") == str(message["repository_id"]):
            branch = item.get("default_branch")
            return str(branch) if branch else None
    return None


def ancestry(app: GitHubAppClient, message: Mapping[str, Any]) -> tuple[str | None, str]:
    """Where the tagged commit stands against the repository's default branch.

    Args:
        app: The App client the installation token comes from.
        message: The tag message naming the repository, installation and commit.

    Returns:
        The default branch and the compare status of `default_branch...sha`, the
        commit being on the branch only when the status is in `ON_DEFAULT_BRANCH`.
        With no default branch known the branch is `None` and the status empty.

    Raises:
        AncestryUnavailableError: The API refused or did not answer.
    """
    repository = str(message["repo"])
    try:
        branch = _default_branch(app, message)
        if branch is None:
            return None, ""
        comparison = app.compare_commits(
            repository, branch, str(message["sha"]), installation_id=message["installation_id"]
        )
    except (GitHubError, ValueError) as error:
        msg = f"comparing the tagged commit of {repository} with its default branch failed: {error}"
        raise AncestryUnavailableError(msg) from error
    return branch, comparison.status


def http_client() -> httpx.Client:
    """The HTTP client GitHub calls go through. The seam the tests replace."""
    return httpx.Client(timeout=READ_TIMEOUT_SECONDS, follow_redirects=False)


def _s3(settings: Settings) -> S3Client:
    """An S3 client. Imported late so nothing connects at import."""
    return boto3.client("s3", region_name=settings.AWS_REGION_NAME or None, endpoint_url=settings.s3_endpoint_url)


def _claim(module: Mapping[str, Any], message: Mapping[str, Any], *, settings: Settings) -> bool:
    """Write the version row `pending` for this tag, unless the version is already published."""
    namespace, name, provider = str(module["namespace"]), str(module["name"]), str(module["provider"])
    try:
        repositories.registry(settings).put(
            {
                "pk": service.module_pk(namespace, name, provider),
                "sk": service.version_sk(str(message["version"])),
                "namespace": namespace,
                "name": name,
                "provider": provider,
                "version": str(message["version"]),
                "status": service.PENDING,
                "repository": str(message["repo"]),
                "tag": str(message["tag"]),
                "sha": str(message["sha"]),
                "actor": str(message["actor"]),
                "delivery": str(message["delivery"]),
                "created_at": now_iso(),
            },
            condition=Attr("pk").not_exists() | Attr("status").ne(service.PUBLISHED),
        )
    except ConditionFailed:
        return False
    return True


def _settle(row_key: Mapping[str, str], sha: str, values: Mapping[str, Any], *, settings: Settings) -> bool:
    """Move a claimed version on, unless it was published meanwhile or reclaimed for another commit."""
    names = {"#status": "status"}
    assignments = ["#status = :status"]
    expression_values: dict[str, Any] = {":status": values["status"]}
    for field, value in values.items():
        if field == "status":
            continue
        names[f"#{field}"] = field
        assignments.append(f"#{field} = :{field}")
        expression_values[f":{field}"] = value
    try:
        repositories.registry(settings).update(
            row_key,
            update_expression="SET " + ", ".join(assignments),
            expression_names=names,
            expression_values=expression_values,
            condition=Attr("sha").eq(sha) & Attr("status").ne(service.PUBLISHED),
        )
    except ConditionFailed:
        return False
    return True


def _document(packed: Path, module: Mapping[str, Any], version: str, *, settings: Settings) -> None:
    """Store the version's documentation. Never fails the publish: the page extracts it on a first view."""
    try:
        service.store_docs(
            packed,
            str(module["namespace"]),
            str(module["name"]),
            str(module["provider"]),
            version,
            settings=settings,
        )
    except Exception as error:  # noqa: BLE001
        _log.warning(
            "Published a version without its documentation.",
            extra={"event": "registry.docs.unextracted", "version": version},
            exc_info=error,
        )


def publish(
    module: Mapping[str, Any],
    message: Mapping[str, Any],
    app: GitHubAppClient,
    *,
    settings: Settings,
) -> str:
    """Publish the tagged version of one module, returning `published`, `failed` or `skipped`."""
    namespace, name, provider = str(module["namespace"]), str(module["name"]), str(module["provider"])
    version, sha = str(message["version"]), str(message["sha"])
    address = f"{namespace}/{name}/{provider}"
    extra = {"module_address": address, "version": version, "delivery": message["delivery"]}
    if not _claim(module, message, settings=settings):
        _log.info("Skipped a version already published.", extra={"event": "registry.tag.published_already", **extra})
        return SKIPPED
    row_key = {"pk": service.module_pk(namespace, name, provider), "sk": service.version_sk(version)}
    with tempfile.TemporaryDirectory() as scratch:
        downloaded = Path(scratch) / "github.tar.gz"
        packed = Path(scratch) / "module.tar.gz"
        download_tarball(
            app,
            installation_id=str(message["installation_id"]),
            repository=str(message["repo"]),
            ref=sha,
            target=downloaded,
            max_bytes=MAX_ARCHIVE_BYTES,
        )
        try:
            size = _repacked_size(downloaded, packed)
        except InvalidModuleArchive as error:
            _settle(
                row_key, sha, {"status": service.FAILED, "error": str(error), "failed_at": now_iso()}, settings=settings
            )
            _log.info(
                "Rejected a tagged module version.",
                extra={"event": "registry.tag.rejected", "reason": str(error), **extra},
            )
            return service.FAILED
        destination = service.module_key(namespace, name, provider, version)
        _s3(settings).upload_file(
            str(packed),
            settings.ARTIFACTS_BUCKET,
            destination,
            ExtraArgs={"ContentType": service.MODULE_CONTENT_TYPE},
        )
        _document(packed, module, version, settings=settings)
    settled = _settle(
        row_key,
        sha,
        {"status": service.PUBLISHED, "key": destination, "size_bytes": size, "published_at": now_iso(), "error": None},
        settings=settings,
    )
    if not settled:
        return SKIPPED
    _log.info("Published a module version from a tag.", extra={"event": "registry.tag.published", **extra})
    return service.PUBLISHED


def _repacked_size(downloaded: Path, packed: Path) -> int:
    """Repack the downloaded tarball into the module archive and return its size.

    Raises:
        InvalidModuleArchive: The tarball does not repack, or the module is too large.
    """
    repack(downloaded, packed)
    size = packed.stat().st_size
    if size > MAX_MODULE_BYTES:
        msg = f"the module is larger than {MAX_MODULE_BYTES} bytes"
        raise InvalidModuleArchive(msg)
    return size


def handle_record(record: Mapping[str, Any], *, settings: Settings | None = None) -> dict[str, str]:
    """Publish the tagged version of every module connected to the repository, or only the one it names.

    Returns each module address against its outcome; a repository with no
    connected module, an environment with no App, a tag without the `v` prefix and
    a commit off the default branch all publish nothing.

    Args:
        record: The SQS record carrying the `module_tag` message.
        settings: The settings to run under, the process's own when `None`.

    Returns:
        Each module address against `published`, `failed` or `skipped`.

    Raises:
        MalformedDeliveryError: The body is not a `module_tag` message.
        AncestryUnavailableError: GitHub did not say whether the commit is on the
            default branch, so SQS retries.
        TarballUnavailableError: GitHub did not hand over the archive, so SQS retries.
    """
    resolved = settings or get_settings()
    message = parse_tag_message(record)
    extra = {"delivery": message["delivery"], "repository": message["repo"], "tag": message["tag"]}
    if module_tag_version(str(message["tag"])) != str(message["version"]):
        _log.warning(
            "Refused a tag outside the v namespace.",
            extra={"event": REFUSED_EVENT, "reason": "unprefixed_tag", "sha": message["sha"], **extra},
        )
        return {}
    modules = service.connected_modules(str(message["repository_id"]), settings=resolved)
    if message.get("module"):
        modules = [row for row in modules if str(row["pk"]) == str(message["module"])]
    if not modules:
        _log.info(
            "No module is connected to the tagged repository.", extra={"event": "registry.tag.unconnected", **extra}
        )
        return {}
    try:
        credentials = github_app_settings(resolved.app_secret_arn, region_name=resolved.AWS_REGION_NAME)
    except GitHubNotConfigured:
        _log.warning("No GitHub App to read the tag through.", extra={"event": "registry.tag.no_app", **extra})
        return {}
    outcomes: dict[str, str] = {}
    with http_client() as http, GitHubAppClient.from_settings(credentials, client=http) as app:
        try:
            branch, status = ancestry(app, message)
        except AncestryUnavailableError:
            _log.warning(
                "Could not confirm the tagged commit is on the default branch.",
                extra={"event": "registry.tag.ancestry_unavailable", "sha": message["sha"], **extra},
            )
            raise
        if status not in ON_DEFAULT_BRANCH:
            _log.warning(
                "Refused a tag on a commit off the default branch.",
                extra={
                    "event": REFUSED_EVENT,
                    "reason": "not_on_default_branch",
                    "sha": message["sha"],
                    "default_branch": branch,
                    "comparison": status,
                    **extra,
                },
            )
            return {}
        for module in sorted(modules, key=lambda row: str(row["pk"])):
            address = f"{module['namespace']}/{module['name']}/{module['provider']}"
            outcomes[address] = publish(module, message, app, settings=resolved)
    return outcomes


__all__ = [
    "KIND",
    "MAX_ARCHIVE_BYTES",
    "ON_DEFAULT_BRANCH",
    "REFUSED_EVENT",
    "SKIPPED",
    "AncestryUnavailableError",
    "ancestry",
    "handle_record",
    "http_client",
    "publish",
]

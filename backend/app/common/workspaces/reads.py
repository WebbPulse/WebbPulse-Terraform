"""Reading a workspace, its variables and its config versions.

Both deployed functions land here. The workspaces domain reads these rows to
serve its own routes and writes them through its own service; the runs domain
reads them to validate a create and to build the runner bundle, under a role
whose grant on these three tables is read only.

Every function is a read. `reconcile_config_version` decides that a `pending` row
whose object is in the bucket now reads `uploaded`, and returns that row, but it
never writes the flip back: persisting it is a workspaces-domain write, and the
workspaces service passes its own writer in when it wants it.
"""

from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, TypedDict

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError
from webbpulse.pagination import iter_all

from app.common.composition.settings import Settings, get_settings
from app.common.core import variable_cipher
from app.common.db import repositories
from app.common.db.tables import CONFIG_VERSIONS_BY_WORKSPACE_INDEX

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from mypy_boto3_s3.client import S3Client

WORKSPACE_ID_PREFIX: Final = "ws-"
CONFIG_VERSION_ID_PREFIX: Final = "cv-"

UPLOAD_TOO_LARGE: Final = "too_large"
"""The `upload_error` of a config version whose object exceeded its `max_bytes`."""

CONFIG_SOURCE_API: Final = "api"
CONFIG_SOURCE_VCS_PUSH: Final = "vcs_push"
CONFIG_SOURCE_VCS_PR: Final = "vcs_pr"
CONFIG_SOURCE_AWS_CONNECT: Final = "aws_connect"
"""The empty starter configuration Quick setup writes to verify a role on a workspace with no upload."""

VCS_CONFIG_SOURCES: Final = frozenset({"vcs", CONFIG_SOURCE_VCS_PUSH, CONFIG_SOURCE_VCS_PR})
"""The config version sources ingest writes from a signed GitHub delivery. `vcs` is the
single source rows carried before ingest told a push from a pull request."""


class SensitiveVariableKeys(TypedDict):
    """The keys of the variables the runner masks, by the bundle's two categories.

    `terraform` covers both the literal and the HCL terraform variables, since an
    HCL variable is a terraform variable whose value is an expression.
    """

    terraform: list[str]
    env: list[str]


@dataclass(frozen=True, slots=True)
class ResolvedVariables:
    """One workspace's variables with their plaintext values, and which of them are sensitive.

    Attributes:
        values: The values by bucket, `terraform`, `env` and `hcl`, keyed by variable key.
        sensitive: The keys whose values are sensitive, read from the same rows the
            values were.
    """

    values: dict[str, dict[str, str]]
    sensitive: SensitiveVariableKeys


class WorkspaceNotFoundError(Exception):
    """No workspace with this id."""


class ConfigVersionNotFoundError(Exception):
    """No config version with this id, or it belongs to another workspace."""


class VariableNotFoundError(Exception):
    """No variable with this key on this workspace."""


class RunRoleMissingError(Exception):
    """The workspace carries no run role, so there is nothing to assume."""


def config_key(workspace_id: str, config_version_id: str) -> str:
    """The artifacts bucket key one config tarball occupies.

    The contract fixes this layout, and the runner's presigned GET is minted from
    the same function, so the two cannot drift.
    """
    return f"configs/{workspace_id}/{config_version_id}.tar.gz"


def get_workspace(workspace_id: str, *, settings: Settings | None = None, consistent: bool = False) -> dict[str, Any]:
    """One workspace by id, or `WorkspaceNotFoundError`; `consistent` reads past any write still propagating."""
    resolved = settings or get_settings()
    item = repositories.workspaces(resolved).get({"workspace_id": workspace_id}, consistent=consistent)
    if item is None:
        raise WorkspaceNotFoundError(workspace_id)
    return item


def allows_destroy_plan(workspace: Mapping[str, Any]) -> bool:
    """Whether the workspace accepts destroy runs, HCP's `allow-destroy-plan`.

    Args:
        workspace: The stored workspace row.

    Returns:
        The stored setting, and True for a row written before the setting existed.
    """
    return bool(workspace.get("allow_destroy_plan", True))


def get_variable(
    workspace_id: str,
    key: str,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """One stored variable row, or `VariableNotFoundError`."""
    resolved = settings or get_settings()
    item = repositories.variables(resolved).get({"workspace_id": workspace_id, "key": key})
    if item is None:
        raise VariableNotFoundError(key)
    return item


def list_variables(workspace_id: str, *, settings: Settings | None = None) -> list[dict[str, Any]]:
    """Every stored variable row on one workspace, by key."""
    resolved = settings or get_settings()
    get_workspace(workspace_id, settings=resolved)
    return list(
        iter_all(
            repositories.variables(resolved).query_pages(Key("workspace_id").eq(workspace_id)),
            reason="completeness-check",
        )
    )


def resolve_variables(workspace_id: str, *, settings: Settings | None = None) -> ResolvedVariables:
    """Every variable on one workspace with its plaintext value and its sensitivity.

    The one place a sealed value is opened, and it feeds the run bundle alone. Each
    key's sensitivity is decided by the same row its value comes from, in the same
    pass, so a value and its flag cannot come from different sources. A key is
    listed as sensitive unless its row was read as plain, so a key whose
    sensitivity is not established is masked rather than shown.

    Args:
        workspace_id: The workspace whose variables are read.
        settings: The deployment settings, read from the environment when omitted.

    Returns:
        The values, split as `resolved_variables` documents, and the sensitive keys
        by category.

    Raises:
        WorkspaceNotFoundError: No workspace with this id.
    """
    resolved = settings or get_settings()
    values: dict[str, dict[str, str]] = {"terraform": {}, "env": {}, "hcl": {}}
    plain: set[tuple[str, str]] = set()
    for item in list_variables(workspace_id, settings=resolved):
        key = str(item["key"])
        category = str(item.get("category", "terraform"))
        sensitive = bool(item.get("sensitive", False))
        if sensitive:
            value = variable_cipher.open_sealed(item, workspace_id=workspace_id, key=key, settings=resolved)
        else:
            value = str(item.get("value", ""))
            plain.add((category, key))
        bucket = "hcl" if category == "terraform" and bool(item.get("hcl", False)) else category
        values.setdefault(bucket, {})[key] = value
    terraform_keys = [*values["terraform"], *values["hcl"]]
    return ResolvedVariables(
        values=values,
        sensitive=SensitiveVariableKeys(
            terraform=sorted(key for key in terraform_keys if ("terraform", key) not in plain),
            env=sorted(key for key in values["env"] if ("env", key) not in plain),
        ),
    )


def resolved_variables(
    workspace_id: str,
    *,
    settings: Settings | None = None,
) -> dict[str, dict[str, str]]:
    """Every variable on one workspace with its plaintext value, split by category.

    The return shape is `{"terraform": {...}, "env": {...}, "hcl": {...}}`. The first
    two are what the runner needs to build its variable file and its process
    environment; `hcl` holds the terraform variables whose value is an HCL
    expression rather than a literal, under the same keys, so the runner can put
    each one in the file the engine parses it from. Values are opened by
    `resolve_variables`.

    A key never appears in both `terraform` and `hcl`: an HCL variable is routed
    to `hcl` alone, so a runner that ignored the new bucket would drop it rather
    than pass the raw expression off as a literal string.

    A row written before the flag existed carries no `hcl` attribute and reads as
    a literal, which is what it has always been.
    """
    return resolve_variables(workspace_id, settings=settings).values


def s3_client(settings: Settings) -> S3Client:
    """An S3 client. Imported late so nothing connects at import."""
    return boto3.client(
        "s3",
        region_name=settings.AWS_REGION_NAME or None,
        endpoint_url=settings.s3_endpoint_url,
    )


def config_object_size(key: str, *, settings: Settings) -> int | None:
    """The config tarball's size in the artifacts bucket, or None while it is absent.

    A HEAD rather than a GET, so deciding that a multi-megabyte tarball arrived
    costs one metadata call. Any error other than an absent object propagates:
    a denied HEAD is a broken deployment, and swallowing it would report every
    uploaded config version as still pending.
    """
    try:
        head = s3_client(settings).head_object(Bucket=settings.ARTIFACTS_BUCKET, Key=key)
    except ClientError as error:
        status = int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))
        if status == HTTPStatus.NOT_FOUND or error.response.get("Error", {}).get("Code") in (
            "404",
            "NoSuchKey",
            "NotFound",
        ):
            return None
        raise
    return int(head.get("ContentLength", 0))


def config_object_exists(key: str, *, settings: Settings) -> bool:
    """Whether the config tarball is in the artifacts bucket."""
    return config_object_size(key, settings=settings) is not None


def reconcile_config_version(
    item: dict[str, Any],
    *,
    persist: Callable[[str], None] | None = None,
    reject: Callable[[str, str], None] | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Move a `pending` row to `uploaded` once its object is in the bucket.

    S3 tells the control plane nothing when a presigned PUT completes, so the row
    a client uploaded against stays `pending` until something looks. Every read
    looks, which is what makes the status a caller sees reflect the bucket rather
    than the moment the URL was minted.

    A row already `uploaded`, or one already refused, is returned untouched, so the
    HEAD is spent only on rows that could still change.

    A row carrying `max_bytes` was handed a URL that signs no length, as the
    `tfe.v2` upload is, so the ceiling is checked here instead: an object over it
    reads with `upload_error` set and never as `uploaded`, so no run can use it.

    Nothing here writes. With no `persist` the bucket is still consulted and the
    returned row still reads `uploaded`, which is what the runs function needs:
    its role holds a read only grant on this table by design. The workspaces
    domain owns the writes and hands in its own writers: `persist` is called with
    the config version id once the object is found, and `reject` with the id and
    the object key when the object is over its ceiling.
    """
    if str(item.get("status", "")) != "pending" or item.get("upload_error"):
        return item

    resolved = settings or get_settings()
    key = str(item.get("key", ""))
    size = config_object_size(key, settings=resolved) if key else None
    if size is None:
        return item

    ceiling = item.get("max_bytes")
    if ceiling is not None and size > int(ceiling):
        if reject is not None:
            reject(str(item["config_version_id"]), key)
        return dict(item) | {"upload_error": UPLOAD_TOO_LARGE}

    if persist is not None:
        persist(str(item["config_version_id"]))
    return dict(item) | {"status": "uploaded"}


def find_config_version(
    config_version_id: str,
    *,
    persist: Callable[[str], None] | None = None,
    reject: Callable[[str, str], None] | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """One config version by id alone, reconciled, or `ConfigVersionNotFoundError`.

    For `tfe.v2`, whose paths name a config version without its workspace; the
    caller checks the workspace it belongs to.
    """
    resolved = settings or get_settings()
    item = repositories.config_versions(resolved).get({"config_version_id": config_version_id})
    if item is None:
        raise ConfigVersionNotFoundError(config_version_id)
    return reconcile_config_version(item, persist=persist, reject=reject, settings=resolved)


def get_config_version(
    workspace_id: str,
    config_version_id: str,
    *,
    persist: Callable[[str], None] | None = None,
    reject: Callable[[str, str], None] | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """One config version, or `ConfigVersionNotFoundError`.

    A row belonging to another workspace reads as absent rather than as a 403, so
    nothing here confirms that an id a caller guessed exists elsewhere.

    `persist` is handed to `reconcile_config_version`: a caller reading these rows
    under a read only grant, as the runs function does, passes none and gets the
    bucket's truth without the write.
    """
    resolved = settings or get_settings()
    item = repositories.config_versions(resolved).get({"config_version_id": config_version_id})
    if item is None or str(item.get("workspace_id")) != workspace_id:
        raise ConfigVersionNotFoundError(config_version_id)
    return reconcile_config_version(item, persist=persist, reject=reject, settings=resolved)


def latest_config_version(
    workspace_id: str,
    *,
    accepts: Callable[[Mapping[str, Any]], bool] | None = None,
    settings: Settings | None = None,
) -> dict[str, Any] | None:
    """The workspace's newest uploaded config version, reconciled, or `None` when it has none.

    Nothing is written, as with every read here. A row `accepts` turns down is skipped
    before the bucket is consulted, so a pending upload the caller could not use costs
    no HEAD.

    Args:
        workspace_id: The workspace whose config versions are read, which is not checked to exist.
        accepts: Whether the caller can use a stored row. Every row when omitted.
        settings: The deployment settings, read from the environment when omitted.

    Returns:
        The newest accepted row whose tarball is in the bucket.
    """
    resolved = settings or get_settings()
    for item in iter_all(
        repositories.config_versions(resolved).query_pages(
            Key("workspace_id").eq(workspace_id),
            index_name=CONFIG_VERSIONS_BY_WORKSPACE_INDEX,
            ascending=False,
        ),
        reason="lookup-without-index",
    ):
        if accepts is not None and not accepts(item):
            continue
        reconciled = reconcile_config_version(item, settings=resolved)
        if str(reconciled.get("status", "")) == "uploaded":
            return reconciled
    return None

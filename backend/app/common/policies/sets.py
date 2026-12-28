"""OPA policy sets: their stored rows, their versions settling, and the sets effective for a workspace.

One table holds three kinds of row under a `pk`/`sk` key. A set is `pk = polset-<ulid>`,
`sk = set`; each uploaded version sits under its set as `sk = version#polsetver-<ulid>`
and carries `policy_set_version_id` for the `by_version` index; and a name claim,
`pk = name#<casefolded name>`, `sk = name`, keeps two sets from sharing a name.

A set attaches at three scopes: the organization (`global`), projects (`project_ids`)
and workspaces (`workspace_ids`). `effective_policy_sets` is what the runs domain reads
after a plan (TF-132): every set reaching a workspace through any scope, each policy's
enforcement resolved to one of the three levels the runner acts on, and the source to
fetch the bundle from. A set with no usable source is still returned with `source`
`None`, so the caller fails closed rather than skipping enforcement.

S3 tells the plane nothing when a presigned PUT lands, so a `pending` version is
settled whenever something reads it: the version read, and the resolver for the
set's newest version. Settling records the S3 version it saw, and that version is the
only one ever evaluated: the upload URL outlives the settling and signs no version, so
a later PUT to the same key must change nothing.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import suppress
from http import HTTPStatus
from typing import Final, Literal, TypedDict, cast

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError
from webbpulse.dynamodb import ConditionFailed, now_iso
from webbpulse.pagination import iter_all

from app.common.composition.settings import Settings, get_settings
from app.common.db import repositories
from app.common.db.tables import POLICY_SETS_BY_VERSION_INDEX
from app.common.policies.paths import is_safe_policies_path, is_safe_repository
from app.common.workspaces.projects import project_of
from app.common.workspaces.reads import s3_client

POLICY_SET_ID_PREFIX: Final = "polset-"
POLICY_SET_VERSION_ID_PREFIX: Final = "polsetver-"

POLICY_SET_ID_PATTERN: Final = r"^polset-[0-9A-HJKMNP-TV-Z]{26}$"
POLICY_SET_VERSION_ID_PATTERN: Final = r"^polsetver-[0-9A-HJKMNP-TV-Z]{26}$"

SET_SORT_KEY: Final = "set"
"""The `sk` of a set's own row."""

VERSION_SORT_PREFIX: Final = "version#"
"""The `sk` prefix of a version row, followed by its version id."""

NAME_CLAIM_PREFIX: Final = "name#"
"""The `pk` prefix of a name claim, followed by the casefolded name."""

NAME_CLAIM_SORT_KEY: Final = "name"

OPA_KIND: Final = "opa"
"""The one policy kind the plane evaluates. Sentinel sets are refused."""

UPLOAD_SOURCE: Final = "tfe-api"
"""A version's `source` when its bundle was uploaded through the API, as HCP names it."""

POLICY_BUNDLE_MAX_BYTES: Final = 10_000_000
"""The ceiling on an uploaded policy bundle. Rego bundles are small; the URL signs no length,
so the ceiling is checked once the object lands."""

POLICY_BUNDLE_TOO_LARGE: Final = "The policy bundle is larger than 10 MB."

type VersionStatus = Literal["pending", "ready", "errored"]

type EnforcementLevel = Literal["advisory", "soft-mandatory", "hard-mandatory"]
"""What a failing policy does to a run: nothing, a run an admin may override, or an errored run."""

type DeclaredEnforcementLevel = Literal["advisory", "mandatory", "soft-mandatory", "hard-mandatory"]
"""A level as a set may declare it. HCP's OPA `mandatory` is soft when the set is
`overridable` and hard otherwise."""

DECLARED_ENFORCEMENT_LEVELS: Final[tuple[DeclaredEnforcementLevel, ...]] = (
    "advisory",
    "mandatory",
    "soft-mandatory",
    "hard-mandatory",
)

type AttachmentScope = Literal["organization", "project", "workspace"]


class StoredPolicy(TypedDict):
    """One policy in a set, as stored.

    Attributes:
        name: The policy's name, unique within its set.
        query: The OPA query evaluated against the plan, such as `data.terraform.deny`.
        enforcement_level: The level as declared.
    """

    name: str
    query: str
    enforcement_level: DeclaredEnforcementLevel


class VcsRepo(TypedDict):
    """The repository a VCS-backed set reads its policies from.

    Attributes:
        identifier: The repository as `owner/name`.
        branch: The ref to read, empty for the default branch.
        ingress_submodules: Whether submodules are fetched with it.
    """

    identifier: str
    branch: str
    ingress_submodules: bool


class ResolvedPolicy(TypedDict):
    """One policy as the runner evaluates it.

    Attributes:
        name: The policy's name.
        query: The OPA query.
        enforcement_level: The level resolved against the set's `overridable`.
    """

    name: str
    query: str
    enforcement_level: EnforcementLevel


class UploadSource(TypedDict):
    """A bundle uploaded through the API, in the artifacts bucket.

    Attributes:
        type: Always `upload`.
        policy_set_version_id: The ready version the bundle belongs to.
        bucket: The artifacts bucket.
        key: The bundle's object key.
        object_version_id: The S3 version the upload settled on, the only one to read.
    """

    type: Literal["upload"]
    policy_set_version_id: str
    bucket: str
    key: str
    object_version_id: str


class LandedBundle(TypedDict):
    """An uploaded bundle as the bucket holds it.

    Attributes:
        object_version_id: The S3 version id of the object the HEAD saw.
        size_bytes: Its size.
    """

    object_version_id: str
    size_bytes: int


class VcsSource(TypedDict):
    """Policies read from a repository at run time.

    Attributes:
        type: Always `vcs`.
        identifier: The repository as `owner/name`.
        branch: The ref, empty for the default branch.
        policies_path: The directory within the repository holding the policies.
        ingress_submodules: Whether submodules are fetched.
    """

    type: Literal["vcs"]
    identifier: str
    branch: str
    policies_path: str
    ingress_submodules: bool


type PolicySource = UploadSource | VcsSource


class EffectivePolicySet(TypedDict):
    """One set reaching a workspace, everything the runner needs to evaluate it.

    Attributes:
        policy_set_id: The set's id.
        name: The set's name.
        kind: Always `opa`.
        overridable: Whether a failed mandatory policy can be overridden.
        attached_via: Every scope the set reaches the workspace through.
        policies: Each policy with its resolved enforcement level.
        policies_path: The directory within the bundle or repository holding the policies.
        policy_tool_version: The OPA version the set asks for, empty for the runner's pinned one.
        source: Where the bundle comes from, or `None` when the set has no ready version and no repository.
    """

    policy_set_id: str
    name: str
    kind: str
    overridable: bool
    attached_via: list[AttachmentScope]
    policies: list[ResolvedPolicy]
    policies_path: str
    policy_tool_version: str
    source: PolicySource | None


class PolicySetNotFoundError(Exception):
    """No policy set with this id."""


class PolicySetVersionNotFoundError(Exception):
    """No policy set version with this id."""


def set_key(policy_set_id: str) -> dict[str, str]:
    """The primary key of a set's own row."""
    return {"pk": policy_set_id, "sk": SET_SORT_KEY}


def version_key(policy_set_id: str, policy_set_version_id: str) -> dict[str, str]:
    """The primary key of one version row."""
    return {"pk": policy_set_id, "sk": f"{VERSION_SORT_PREFIX}{policy_set_version_id}"}


def name_key(name: str) -> str:
    """The form a set name is compared in for uniqueness."""
    return name.casefold()


def name_claim_key(name: str) -> dict[str, str]:
    """The primary key of the row claiming `name`."""
    return {"pk": f"{NAME_CLAIM_PREFIX}{name_key(name)}", "sk": NAME_CLAIM_SORT_KEY}


def bundle_key(policy_set_id: str, policy_set_version_id: str) -> str:
    """The artifacts bucket key one version's bundle occupies."""
    return f"policy-sets/{policy_set_id}/{policy_set_version_id}.tar.gz"


def stored_ids(value: object) -> list[str]:
    """A stored string set as a sorted list; an absent attribute reads as empty."""
    if not isinstance(value, set | list | tuple):
        return []
    return sorted({str(entry) for entry in cast("Sequence[object]", list(value))})


def stored_policies(value: object) -> list[StoredPolicy]:
    """A set's stored `policies` list, skipping any malformed entry."""
    if not isinstance(value, list):
        return []
    policies: list[StoredPolicy] = []
    for entry in cast("list[object]", value):
        if not isinstance(entry, Mapping):
            continue
        fields = cast("Mapping[str, object]", entry)
        level = str(fields.get("enforcement_level", ""))
        name = str(fields.get("name", "") or "")
        query = str(fields.get("query", "") or "")
        if not name or not query or level not in DECLARED_ENFORCEMENT_LEVELS:
            continue
        policies.append({"name": name, "query": query, "enforcement_level": cast("DeclaredEnforcementLevel", level)})
    return policies


def stored_vcs_repo(value: object) -> VcsRepo | None:
    """A set's stored repository, or `None` when it reads from uploads."""
    if not isinstance(value, Mapping):
        return None
    fields = cast("Mapping[str, object]", value)
    identifier = str(fields.get("identifier", "") or "")
    if not identifier:
        return None
    return {
        "identifier": identifier,
        "branch": str(fields.get("branch", "") or ""),
        "ingress_submodules": bool(fields.get("ingress_submodules", False)),
    }


def resolve_enforcement(level: DeclaredEnforcementLevel, *, overridable: bool) -> EnforcementLevel:
    """One of the three levels the runner acts on.

    Args:
        level: The level as declared.
        overridable: The set's `overridable`, which decides HCP's `mandatory`.

    Returns:
        `advisory`, `soft-mandatory` or `hard-mandatory`.
    """
    if level == "mandatory":
        return "soft-mandatory" if overridable else "hard-mandatory"
    return level


def get_set_row(policy_set_id: str, *, settings: Settings | None = None) -> dict[str, object]:
    """One set's row, or `PolicySetNotFoundError`."""
    resolved = settings or get_settings()
    item = repositories.policy_sets(resolved).get(set_key(policy_set_id))
    if item is None:
        raise PolicySetNotFoundError(policy_set_id)
    return item


def list_set_rows(*, settings: Settings | None = None) -> list[dict[str, object]]:
    """Every set's row, ordered by name ignoring case.

    A scan, since an organization holds a handful of sets and the table has no
    collection key every set shares.
    """
    resolved = settings or get_settings()
    rows = iter_all(
        repositories.policy_sets(resolved).scan_pages(filter_expression=Attr("sk").eq(SET_SORT_KEY)),
        reason="completeness-check",
    )
    return sorted(rows, key=lambda row: (str(row.get("name_key", "")), str(row["pk"])))


def find_version_row(policy_set_version_id: str, *, settings: Settings | None = None) -> dict[str, object]:
    """One version's row by its id alone, or `PolicySetVersionNotFoundError`."""
    resolved = settings or get_settings()
    page = repositories.policy_sets(resolved).query(
        Key("policy_set_version_id").eq(policy_set_version_id),
        index_name=POLICY_SETS_BY_VERSION_INDEX,
        limit=1,
    )
    if not page.items:
        raise PolicySetVersionNotFoundError(policy_set_version_id)
    return page.items[0]


def _landed_bundle(key: str, *, settings: Settings) -> LandedBundle | None:
    """The bundle at `key` with its S3 version, or None while it is absent or carries no version.

    An object without a version id cannot be pinned, so it is treated as not landed
    rather than read by key. Any error other than an absent object propagates, since a
    denied HEAD is a broken deployment.
    """
    try:
        head = s3_client(settings).head_object(Bucket=settings.ARTIFACTS_BUCKET, Key=key)
    except ClientError as error:
        status = int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))
        code = error.response.get("Error", {}).get("Code")
        if status == HTTPStatus.NOT_FOUND or code in {"404", "NoSuchKey", "NotFound"}:
            return None
        raise
    object_version_id = head.get("VersionId", "")
    if object_version_id in {"", "null"}:
        return None
    return {"object_version_id": object_version_id, "size_bytes": head["ContentLength"]}


def _mark_ready(item: Mapping[str, object], bundle: LandedBundle, *, settings: Settings) -> dict[str, object]:
    """Move a pending version to `ready`, pinned to `bundle`, and make it current if it is the newest ready."""
    policy_set_id = str(item["pk"])
    version_id = str(item["policy_set_version_id"])
    now = now_iso()
    repository = repositories.policy_sets(settings)
    try:
        repository.update(
            version_key(policy_set_id, version_id),
            update_expression=(
                "SET #status = :ready, ready_at = :now, updated_at = :now, "
                "object_version_id = :object_version_id, size_bytes = :size_bytes"
            ),
            expression_names={"#status": "status"},
            expression_values={
                ":ready": "ready",
                ":now": now,
                ":object_version_id": bundle["object_version_id"],
                ":size_bytes": bundle["size_bytes"],
            },
            condition=Attr("status").eq("pending"),
        )
    except ConditionFailed:
        current = repository.get(version_key(policy_set_id, version_id), consistent=True)
        return dict(current) if current is not None else dict(item)
    with suppress(ConditionFailed):
        repository.update(
            set_key(policy_set_id),
            update_expression="SET current_version_id = :id",
            expression_values={":id": version_id},
            condition=Attr("pk").exists()
            & (Attr("current_version_id").not_exists() | Attr("current_version_id").lt(version_id)),
        )
    return dict(item) | {"status": "ready", "ready_at": now, "updated_at": now, **bundle}


def _mark_errored(item: Mapping[str, object], message: str, *, settings: Settings) -> dict[str, object]:
    """Refuse a pending version's bundle and delete the object, so no run can evaluate it."""
    policy_set_id = str(item["pk"])
    version_id = str(item["policy_set_version_id"])
    now = now_iso()
    try:
        repositories.policy_sets(settings).update(
            version_key(policy_set_id, version_id),
            update_expression="SET #status = :errored, #error = :message, errored_at = :now, updated_at = :now",
            expression_names={"#status": "status", "#error": "error"},
            expression_values={":errored": "errored", ":message": message, ":now": now},
            condition=Attr("status").eq("pending"),
        )
    except ConditionFailed:
        current = repositories.policy_sets(settings).get(version_key(policy_set_id, version_id), consistent=True)
        return dict(current) if current is not None else dict(item)
    s3_client(settings).delete_object(Bucket=settings.ARTIFACTS_BUCKET, Key=str(item.get("key", "")))
    return dict(item) | {"status": "errored", "error": message, "errored_at": now, "updated_at": now}


def settle_version(item: Mapping[str, object], *, settings: Settings | None = None) -> dict[str, object]:
    """A version row with its status brought up to date with the bucket.

    A `pending` row whose object has landed turns `ready`, pinned to the S3 version the
    HEAD saw, or `errored` when the object is over `POLICY_BUNDLE_MAX_BYTES`. Anything
    else is returned untouched, so the HEAD is spent only on rows that could still
    change and a PUT after `ready` never moves the pin.
    """
    if str(item.get("status", "")) != "pending":
        return dict(item)
    resolved = settings or get_settings()
    key = str(item.get("key", "") or "")
    bundle = _landed_bundle(key, settings=resolved) if key else None
    if bundle is None:
        return dict(item)
    ceiling = int(str(item.get("max_bytes", POLICY_BUNDLE_MAX_BYTES)))
    if bundle["size_bytes"] > ceiling:
        return _mark_errored(item, POLICY_BUNDLE_TOO_LARGE, settings=resolved)
    return _mark_ready(item, bundle, settings=resolved)


def _newest_ready_version(row: Mapping[str, object], *, settings: Settings) -> dict[str, object] | None:
    """The set's current version, after settling a newer pending one that may have landed."""
    policy_set_id = str(row["pk"])
    repository = repositories.policy_sets(settings)
    newest_id = str(row.get("newest_version_id", "") or "")
    current_id = str(row.get("current_version_id", "") or "")
    if newest_id and newest_id != current_id:
        newest = repository.get(version_key(policy_set_id, newest_id))
        settled = settle_version(newest, settings=settings) if newest is not None else None
        if settled is not None and settled.get("status") == "ready":
            return settled
    if not current_id:
        return None
    current = repository.get(version_key(policy_set_id, current_id))
    if current is None or str(current.get("status", "")) != "ready":
        return None
    return current


def _source(row: Mapping[str, object], *, settings: Settings) -> PolicySource | None:
    """Where the runner fetches a set's policies from, or `None` when nothing is usable.

    A stored path or repository that could climb out of its directory, and a version
    settled before S3 versions were recorded, are both unusable.
    """
    policies_path = str(row.get("policies_path", "") or "")
    if not is_safe_policies_path(policies_path):
        return None
    repo = stored_vcs_repo(row.get("vcs_repo"))
    if repo is not None:
        if not is_safe_repository(repo["identifier"]):
            return None
        return {
            "type": "vcs",
            "identifier": repo["identifier"],
            "branch": repo["branch"],
            "policies_path": policies_path,
            "ingress_submodules": repo["ingress_submodules"],
        }
    version = _newest_ready_version(row, settings=settings)
    object_version_id = str(version.get("object_version_id", "") or "") if version is not None else ""
    if version is None or not object_version_id:
        return None
    return {
        "type": "upload",
        "policy_set_version_id": str(version["policy_set_version_id"]),
        "bucket": settings.ARTIFACTS_BUCKET,
        "key": str(version["key"]),
        "object_version_id": object_version_id,
    }


def attachment_scopes(row: Mapping[str, object], *, workspace_id: str, project_id: str) -> list[AttachmentScope]:
    """Every scope a set reaches one workspace through, broadest first.

    Args:
        row: The set's row.
        workspace_id: The workspace's id.
        project_id: The project the workspace sits in, `prj-default` included.

    Returns:
        `organization`, `project` and `workspace` as they apply; empty when the set does not reach it.
    """
    scopes: list[AttachmentScope] = []
    if bool(row.get("global", False)):
        scopes.append("organization")
    if project_id in stored_ids(row.get("project_ids")):
        scopes.append("project")
    if workspace_id in stored_ids(row.get("workspace_ids")):
        scopes.append("workspace")
    return scopes


def effective_policy_sets(
    workspace: Mapping[str, object], *, settings: Settings | None = None
) -> list[EffectivePolicySet]:
    """The policy sets a run on this workspace evaluates, ordered by set name.

    Args:
        workspace: The stored workspace row; its `project_id` decides project attachments.
        settings: The settings to read with, the process's when omitted.

    Returns:
        Each set reaching the workspace at any scope. Empty when none does, which is how
        the runs domain knows to skip the policy stage.
    """
    resolved = settings or get_settings()
    workspace_id = str(workspace.get("workspace_id", ""))
    project_id = project_of(dict(workspace))
    effective: list[EffectivePolicySet] = []
    for row in list_set_rows(settings=resolved):
        scopes = attachment_scopes(row, workspace_id=workspace_id, project_id=project_id)
        if not scopes:
            continue
        overridable = bool(row.get("overridable", False))
        effective.append(
            {
                "policy_set_id": str(row["pk"]),
                "name": str(row.get("name", "")),
                "kind": str(row.get("kind", OPA_KIND)),
                "overridable": overridable,
                "attached_via": scopes,
                "policies": [
                    {
                        "name": policy["name"],
                        "query": policy["query"],
                        "enforcement_level": resolve_enforcement(policy["enforcement_level"], overridable=overridable),
                    }
                    for policy in stored_policies(row.get("policies"))
                ],
                "policies_path": str(row.get("policies_path", "") or ""),
                "policy_tool_version": str(row.get("policy_tool_version", "") or ""),
                "source": _source(row, settings=resolved),
            }
        )
    return effective


__all__ = [
    "DECLARED_ENFORCEMENT_LEVELS",
    "NAME_CLAIM_PREFIX",
    "OPA_KIND",
    "POLICY_BUNDLE_MAX_BYTES",
    "POLICY_BUNDLE_TOO_LARGE",
    "POLICY_SET_ID_PATTERN",
    "POLICY_SET_ID_PREFIX",
    "POLICY_SET_VERSION_ID_PATTERN",
    "POLICY_SET_VERSION_ID_PREFIX",
    "SET_SORT_KEY",
    "UPLOAD_SOURCE",
    "VERSION_SORT_PREFIX",
    "AttachmentScope",
    "DeclaredEnforcementLevel",
    "EffectivePolicySet",
    "EnforcementLevel",
    "PolicySetNotFoundError",
    "PolicySetVersionNotFoundError",
    "PolicySource",
    "ResolvedPolicy",
    "StoredPolicy",
    "UploadSource",
    "VcsRepo",
    "VcsSource",
    "VersionStatus",
    "attachment_scopes",
    "bundle_key",
    "effective_policy_sets",
    "find_version_row",
    "get_set_row",
    "list_set_rows",
    "name_claim_key",
    "name_key",
    "resolve_enforcement",
    "set_key",
    "settle_version",
    "stored_ids",
    "stored_policies",
    "stored_vcs_repo",
    "version_key",
]

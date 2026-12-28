"""Policy set writes: create, edit and delete a set, attach and detach it, and open a version upload.

Every write goes through here so the name claim, the attachment sets and the version
pointers stay consistent. Reads that other domains share live in `app.common.policies`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, cast

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.config import Config
from webbpulse.dynamodb import ConditionFailed, TransactionCanceled, new_ulid, now_iso
from webbpulse.pagination import iter_all

from app.common.composition.settings import Settings, get_settings
from app.common.db import repositories
from app.common.policies.paths import is_safe_policies_path, is_safe_repository
from app.common.policies.sets import (
    DECLARED_ENFORCEMENT_LEVELS,
    OPA_KIND,
    POLICY_BUNDLE_MAX_BYTES,
    POLICY_SET_ID_PREFIX,
    POLICY_SET_VERSION_ID_PREFIX,
    UPLOAD_SOURCE,
    AttachmentScope,
    DeclaredEnforcementLevel,
    PolicySetNotFoundError,
    StoredPolicy,
    VcsRepo,
    bundle_key,
    get_set_row,
    name_claim_key,
    name_key,
    set_key,
    stored_vcs_repo,
    version_key,
)
from app.common.workspaces.projects import DEFAULT_PROJECT_ID, PROJECT_ID_PATTERN
from app.common.workspaces.reads import WorkspaceNotFoundError, get_workspace, s3_client

if TYPE_CHECKING:
    from mypy_boto3_s3.type_defs import ObjectIdentifierTypeDef

NAME_PATTERN: Final = re.compile(r"^[A-Za-z0-9_-]{1,90}$")
"""What a set name may hold, as HCP allows: letters, digits, hyphens and underscores."""

WORKSPACE_ID_PATTERN: Final = re.compile(r"^ws-[0-9A-HJKMNP-TV-Z]{26}$")
PROJECT_ID_RE: Final = re.compile(PROJECT_ID_PATTERN)
TOOL_VERSION_PATTERN: Final = re.compile(r"^(latest|\d+\.\d+\.\d+)?$")

DESCRIPTION_MAX_LENGTH: Final = 1000
POLICIES_PATH_MAX_LENGTH: Final = 512
POLICY_QUERY_MAX_LENGTH: Final = 512
MAX_POLICIES: Final = 100
MAX_ATTACHMENTS_PER_REQUEST: Final = 100
"""The most ids one attach or detach request may name, which bounds the existence reads it costs."""

UPLOAD_EXPIRES_IN: Final = 900
"""How long a version's upload URL lives, in seconds."""

INVALID_CODE: Final = "POLICY_SET_INVALID"
KIND_UNSUPPORTED_CODE: Final = "POLICY_KIND_UNSUPPORTED"
VCS_BACKED_CODE: Final = "POLICY_SET_VCS_BACKED"
TARGET_NOT_FOUND_CODE: Final = "POLICY_SET_TARGET_NOT_FOUND"


class PolicySetNameTakenError(Exception):
    """Another set holds this name, ignoring case."""


class PolicySetInvalidError(Exception):
    """A request body a set cannot be stored from, carrying the stable code it is refused with."""

    def __init__(self, message: str, code: str = INVALID_CODE) -> None:
        """Record the message and the code.

        Args:
            message: What is wrong, as the CLI shows it.
            code: The stable error code.
        """
        super().__init__(message)
        self.code = code


class AttachmentTargetNotFoundError(Exception):
    """A workspace or project an attach names does not exist."""


@dataclass(frozen=True, slots=True)
class PolicySetFields:
    """The writable fields of a set, already validated, each `None` when the request left it out.

    Attributes:
        name: The set's name.
        description: Free text.
        is_global: Whether the set applies to every workspace.
        overridable: Whether a failed mandatory policy may be overridden.
        agent_enabled: Echoed for go-tfe; the plane always evaluates in the runner.
        policy_tool_version: The OPA version asked for, empty for the runner's pinned one.
        policies_path: The directory holding the policies within the bundle or repository.
        policies: Each policy and its enforcement level.
        vcs_repo: The repository, or `None` to leave it untouched.
        clear_vcs_repo: Whether the request set `vcs-repo` to null.
    """

    name: str | None = None
    description: str | None = None
    is_global: bool | None = None
    overridable: bool | None = None
    agent_enabled: bool | None = None
    policy_tool_version: str | None = None
    policies_path: str | None = None
    policies: list[StoredPolicy] | None = None
    vcs_repo: VcsRepo | None = None
    clear_vcs_repo: bool = False

    def values(self) -> dict[str, object]:
        """The stored attribute names and values the request sets."""
        candidates: dict[str, object | None] = {
            "name": self.name,
            "description": self.description,
            "global": self.is_global,
            "overridable": self.overridable,
            "agent_enabled": self.agent_enabled,
            "policy_tool_version": self.policy_tool_version,
            "policies_path": self.policies_path,
            "policies": self.policies,
            "vcs_repo": self.vcs_repo,
        }
        values = {name: value for name, value in candidates.items() if value is not None}
        if self.name is not None:
            values["name_key"] = name_key(self.name)
        return values


def _bool(attributes: Mapping[str, object], name: str) -> bool | None:
    """An optional boolean attribute, refusing anything else."""
    if name not in attributes or attributes[name] is None:
        return None
    value = attributes[name]
    if not isinstance(value, bool):
        msg = f"`{name}` must be a boolean."
        raise PolicySetInvalidError(msg)
    return value


def _string(attributes: Mapping[str, object], name: str, *, max_length: int) -> str | None:
    """An optional string attribute no longer than `max_length`."""
    if name not in attributes or attributes[name] is None:
        return None
    value = attributes[name]
    if not isinstance(value, str) or len(value) > max_length:
        msg = f"`{name}` must be a string of at most {max_length} characters."
        raise PolicySetInvalidError(msg)
    return value


def parse_policies(value: object) -> list[StoredPolicy]:
    """The `policies` extension attribute: each policy's name, OPA query and enforcement level.

    Args:
        value: The attribute as sent, a list of `{name, query, enforcement-level}` objects.

    Returns:
        The policies in the order sent. `enforcement-level` defaults to `advisory`.

    Raises:
        PolicySetInvalidError: When the value is not such a list, a name repeats, or a level is unknown.
    """
    if not isinstance(value, list):
        msg = "`policies` must be a list of objects with `name`, `query` and `enforcement-level`."
        raise PolicySetInvalidError(msg)
    entries = cast("list[object]", value)
    if len(entries) > MAX_POLICIES:
        msg = f"A policy set holds at most {MAX_POLICIES} policies."
        raise PolicySetInvalidError(msg)
    policies: list[StoredPolicy] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            msg = "Each policy must be an object."
            raise PolicySetInvalidError(msg)
        fields = cast("Mapping[str, object]", entry)
        name = fields.get("name")
        query = fields.get("query")
        level = fields.get("enforcement-level", "advisory")
        if not isinstance(name, str) or not NAME_PATTERN.match(name):
            msg = "Each policy needs a `name` of letters, digits, hyphens and underscores."
            raise PolicySetInvalidError(msg)
        if not isinstance(query, str) or not query.strip() or len(query) > POLICY_QUERY_MAX_LENGTH:
            msg = f"Policy `{name}` needs a `query`, such as `data.terraform.deny`."
            raise PolicySetInvalidError(msg)
        if level not in DECLARED_ENFORCEMENT_LEVELS:
            allowed = ", ".join(DECLARED_ENFORCEMENT_LEVELS)
            msg = f"Policy `{name}` has an unknown `enforcement-level`; use one of {allowed}."
            raise PolicySetInvalidError(msg)
        if name.casefold() in seen:
            msg = f"Policy `{name}` is listed twice."
            raise PolicySetInvalidError(msg)
        seen.add(name.casefold())
        policies.append(
            {"name": name, "query": query.strip(), "enforcement_level": cast("DeclaredEnforcementLevel", level)}
        )
    return policies


def parse_vcs_repo(value: object) -> VcsRepo:
    """The `vcs-repo` attribute: the repository a set reads its policies from.

    Args:
        value: The attribute as sent, an object with `identifier` and optional `branch`
            and `ingress-submodules`.

    Returns:
        The stored repository.

    Raises:
        PolicySetInvalidError: When the value is not such an object.
    """
    if not isinstance(value, Mapping):
        msg = "`vcs-repo` must be an object with an `identifier`."
        raise PolicySetInvalidError(msg)
    fields = cast("Mapping[str, object]", value)
    identifier = fields.get("identifier")
    branch = fields.get("branch") or ""
    submodules = fields.get("ingress-submodules", False)
    if not isinstance(identifier, str) or not is_safe_repository(identifier):
        msg = "`vcs-repo.identifier` must name a repository as `owner/name`."
        raise PolicySetInvalidError(msg)
    if not isinstance(branch, str) or len(branch) > POLICIES_PATH_MAX_LENGTH:
        msg = "`vcs-repo.branch` must be a string."
        raise PolicySetInvalidError(msg)
    if not isinstance(submodules, bool):
        msg = "`vcs-repo.ingress-submodules` must be a boolean."
        raise PolicySetInvalidError(msg)
    return {"identifier": identifier, "branch": branch, "ingress_submodules": submodules}


def parse_fields(attributes: Mapping[str, object]) -> PolicySetFields:
    """The writable fields a create or edit body sets, validated.

    Args:
        attributes: The request's `data.attributes`.

    Returns:
        The fields, each `None` when the body left it out.

    Raises:
        PolicySetInvalidError: When a field is malformed or `kind` is anything but `opa`.
    """
    kind = attributes.get("kind")
    if kind is not None and kind != OPA_KIND:
        msg = "Only OPA policy sets are supported; set `kind` to `opa`."
        raise PolicySetInvalidError(msg, KIND_UNSUPPORTED_CODE)
    raw_name = attributes.get("name")
    if raw_name is not None and (not isinstance(raw_name, str) or not NAME_PATTERN.match(raw_name)):
        msg = "`name` must be 1 to 90 letters, digits, hyphens or underscores."
        raise PolicySetInvalidError(msg)
    name = raw_name if isinstance(raw_name, str) else None
    tool_version = _string(attributes, "policy-tool-version", max_length=32)
    if tool_version is not None and not TOOL_VERSION_PATTERN.match(tool_version):
        msg = "`policy-tool-version` must be `latest` or a version such as `0.61.0`."
        raise PolicySetInvalidError(msg)
    policies_path = _string(attributes, "policies-path", max_length=POLICIES_PATH_MAX_LENGTH)
    if policies_path is not None and not is_safe_policies_path(policies_path):
        msg = "`policies-path` must be a relative path with no `..` segment."
        raise PolicySetInvalidError(msg)
    raw_policies = attributes.get("policies")
    has_vcs = "vcs-repo" in attributes
    raw_vcs = attributes.get("vcs-repo")
    return PolicySetFields(
        name=name,
        description=_string(attributes, "description", max_length=DESCRIPTION_MAX_LENGTH),
        is_global=_bool(attributes, "global"),
        overridable=_bool(attributes, "overridable"),
        agent_enabled=_bool(attributes, "agent-enabled"),
        policy_tool_version=tool_version,
        policies_path=policies_path,
        policies=parse_policies(raw_policies) if raw_policies is not None else None,
        vcs_repo=parse_vcs_repo(raw_vcs) if raw_vcs is not None else None,
        clear_vcs_repo=has_vcs and raw_vcs is None,
    )


def _check_ids(ids: Sequence[str], scope: AttachmentScope) -> list[str]:
    """`ids` deduplicated and checked against their scope's id shape."""
    pattern = WORKSPACE_ID_PATTERN if scope == "workspace" else PROJECT_ID_RE
    unique = sorted(set(ids))
    if not unique:
        msg = f"Name at least one {scope}."
        raise PolicySetInvalidError(msg)
    if len(unique) > MAX_ATTACHMENTS_PER_REQUEST:
        msg = f"Name at most {MAX_ATTACHMENTS_PER_REQUEST} {scope}s at a time."
        raise PolicySetInvalidError(msg)
    for entry in unique:
        if not pattern.match(entry):
            msg = f"`{entry}` is not a {scope} id."
            raise PolicySetInvalidError(msg)
    return unique


def _require_targets(ids: Sequence[str], scope: AttachmentScope, *, settings: Settings) -> None:
    """Refuse an attach naming a workspace or project that does not exist."""
    for entry in ids:
        if scope == "workspace":
            try:
                get_workspace(entry, settings=settings)
            except WorkspaceNotFoundError as error:
                raise AttachmentTargetNotFoundError(entry) from error
        elif entry != DEFAULT_PROJECT_ID and repositories.projects(settings).get({"project_id": entry}) is None:
            raise AttachmentTargetNotFoundError(entry)


def create_policy_set(
    fields: PolicySetFields,
    *,
    workspace_ids: Sequence[str] = (),
    project_ids: Sequence[str] = (),
    settings: Settings | None = None,
) -> dict[str, object]:
    """Store a new set and claim its name, both in one transaction.

    Args:
        fields: The validated body; `name` is required.
        workspace_ids: Workspaces to attach the set to at once.
        project_ids: Projects to attach the set to at once.
        settings: The settings to write with, the process's when omitted.

    Returns:
        The stored row.

    Raises:
        PolicySetInvalidError: When the name is missing or an id is malformed.
        AttachmentTargetNotFoundError: When a named workspace or project does not exist.
        PolicySetNameTakenError: When another set holds the name.
    """
    resolved = settings or get_settings()
    if fields.name is None:
        msg = "A policy set needs a `name`."
        raise PolicySetInvalidError(msg)
    workspaces = _check_ids(workspace_ids, "workspace") if workspace_ids else []
    projects = _check_ids(project_ids, "project") if project_ids else []
    _require_targets(workspaces, "workspace", settings=resolved)
    _require_targets(projects, "project", settings=resolved)
    policy_set_id = f"{POLICY_SET_ID_PREFIX}{new_ulid()}"
    now = now_iso()
    item: dict[str, object] = {
        **set_key(policy_set_id),
        "policy_set_id": policy_set_id,
        "kind": OPA_KIND,
        "description": "",
        "global": False,
        "overridable": False,
        "agent_enabled": False,
        "policy_tool_version": "",
        "policies_path": "",
        "policies": [],
        **fields.values(),
        "created_at": now,
        "updated_at": now,
    }
    if workspaces:
        item["workspace_ids"] = set(workspaces)
    if projects:
        item["project_ids"] = set(projects)
    repository = repositories.policy_sets(resolved)
    claim = {**name_claim_key(fields.name), "policy_set_id": policy_set_id}
    try:
        repository.transact_write(
            [
                repository.put_action(claim, condition=Attr("pk").not_exists()),
                repository.put_action(item, condition=Attr("pk").not_exists()),
            ]
        )
    except TransactionCanceled as error:
        if error.conditional_check_failed:
            raise PolicySetNameTakenError(fields.name) from error
        raise
    return item


def update_policy_set(
    policy_set_id: str, fields: PolicySetFields, *, settings: Settings | None = None
) -> dict[str, object]:
    """Change a set's writable fields, moving its name claim when the name changes.

    Args:
        policy_set_id: The set to change.
        fields: The validated body; fields left out stay as they are.
        settings: The settings to write with, the process's when omitted.

    Returns:
        The stored row after the change.

    Raises:
        PolicySetNotFoundError: When no such set exists.
        PolicySetNameTakenError: When another set holds the new name.
    """
    resolved = settings or get_settings()
    current = get_set_row(policy_set_id, settings=resolved)
    values = fields.values() | {"updated_at": now_iso()}
    removals = ["vcs_repo"] if fields.clear_vcs_repo and "vcs_repo" in current else []
    repository = repositories.policy_sets(resolved)
    exists = Attr("pk").exists()
    old_name = str(current.get("name", ""))
    renamed = fields.name is not None and name_key(fields.name) != name_key(old_name)
    if not renamed:
        try:
            repository.update_attributes(
                set_key(policy_set_id), set_values=values, remove_names=removals or None, condition=exists
            )
        except ConditionFailed as error:
            raise PolicySetNotFoundError(policy_set_id) from error
        return get_set_row(policy_set_id, settings=resolved)
    new_name = cast("str", fields.name)
    try:
        repository.transact_write(
            [
                repository.update_attributes_action(
                    set_key(policy_set_id), set_values=values, remove_names=removals or None, condition=exists
                ),
                repository.delete_action(name_claim_key(old_name), condition=Attr("policy_set_id").eq(policy_set_id)),
                repository.put_action(
                    {**name_claim_key(new_name), "policy_set_id": policy_set_id},
                    condition=Attr("pk").not_exists(),
                ),
            ]
        )
    except TransactionCanceled as error:
        if error.conditional_check_failed:
            raise PolicySetNameTakenError(new_name) from error
        raise
    return get_set_row(policy_set_id, settings=resolved)


def delete_policy_set(policy_set_id: str, *, settings: Settings | None = None) -> dict[str, object]:
    """Delete a set, every version row, its name claim and every uploaded bundle.

    The set row goes first, so no resolver reads a half-deleted set.

    Args:
        policy_set_id: The set to delete.
        settings: The settings to write with, the process's when omitted.

    Returns:
        The row as it was before the delete.

    Raises:
        PolicySetNotFoundError: When no such set exists.
    """
    resolved = settings or get_settings()
    current = get_set_row(policy_set_id, settings=resolved)
    repository = repositories.policy_sets(resolved)
    try:
        repository.delete(set_key(policy_set_id), condition=Attr("pk").exists())
    except ConditionFailed as error:
        raise PolicySetNotFoundError(policy_set_id) from error
    rows = iter_all(repository.query_pages(Key("pk").eq(policy_set_id)), reason="cleanup-sweep")
    keys: list[Mapping[str, object]] = [{"pk": row["pk"], "sk": row["sk"]} for row in rows]
    keys.append(name_claim_key(str(current.get("name", ""))))
    repository.delete_many(keys)
    _delete_bundles(policy_set_id, settings=resolved)
    return current


def _delete_bundles(policy_set_id: str, *, settings: Settings) -> None:
    """Delete every uploaded bundle of one set from the artifacts bucket."""
    client = s3_client(settings)
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=settings.ARTIFACTS_BUCKET, Prefix=f"policy-sets/{policy_set_id}/"):
        objects: list[ObjectIdentifierTypeDef] = [
            {"Key": entry["Key"]} for entry in page.get("Contents", []) if "Key" in entry
        ]
        if objects:
            client.delete_objects(Bucket=settings.ARTIFACTS_BUCKET, Delete={"Objects": objects, "Quiet": True})


def change_attachments(
    policy_set_id: str,
    scope: AttachmentScope,
    ids: Sequence[str],
    *,
    attach: bool,
    settings: Settings | None = None,
) -> list[str]:
    """Attach a set to workspaces or projects, or detach it, as one atomic set update.

    Args:
        policy_set_id: The set to change.
        scope: `workspace` or `project`.
        ids: The workspace or project ids.
        attach: True to attach, False to detach.
        settings: The settings to write with, the process's when omitted.

    Returns:
        The ids the request named, deduplicated.

    Raises:
        PolicySetInvalidError: When an id is malformed, or none or too many are named.
        PolicySetNotFoundError: When no such set exists.
        AttachmentTargetNotFoundError: When an attach names a workspace or project that does not exist.
    """
    if scope == "organization":
        msg = "The organization scope is the set's `global` attribute."
        raise PolicySetInvalidError(msg)
    resolved = settings or get_settings()
    unique = _check_ids(ids, scope)
    get_set_row(policy_set_id, settings=resolved)
    if attach:
        _require_targets(unique, scope, settings=resolved)
    attribute = "workspace_ids" if scope == "workspace" else "project_ids"
    operation = "ADD" if attach else "DELETE"
    try:
        repositories.policy_sets(resolved).update(
            set_key(policy_set_id),
            update_expression=f"{operation} #ids :ids SET updated_at = :now",
            expression_names={"#ids": attribute},
            expression_values={":ids": set(unique), ":now": now_iso()},
            condition=Attr("pk").exists(),
        )
    except ConditionFailed as error:
        raise PolicySetNotFoundError(policy_set_id) from error
    return unique


def _presigned_upload_url(key: str, *, settings: Settings) -> str:
    """A PUT URL for `key` signing only the host, since go-tfe uploads with no auth or content type."""
    client = boto3.client(
        "s3",
        region_name=settings.AWS_REGION_NAME or None,
        endpoint_url=settings.s3_endpoint_url,
        config=Config(signature_version="s3v4"),
    )
    url = client.generate_presigned_url(
        ClientMethod="put_object",
        Params={"Bucket": settings.ARTIFACTS_BUCKET, "Key": key},
        ExpiresIn=UPLOAD_EXPIRES_IN,
        HttpMethod="PUT",
    )
    return str(url)


def create_policy_set_version(policy_set_id: str, *, settings: Settings | None = None) -> tuple[dict[str, object], str]:
    """Store a pending version of a set and the URL its bundle is uploaded to.

    The version turns `ready` the first time it is read after the bundle lands, and
    the set's newest version points at it from now on.

    Args:
        policy_set_id: The set the version belongs to.
        settings: The settings to write with, the process's when omitted.

    Returns:
        The stored version row and its upload URL.

    Raises:
        PolicySetNotFoundError: When no such set exists.
        PolicySetInvalidError: When the set reads its policies from a repository.
    """
    resolved = settings or get_settings()
    current = get_set_row(policy_set_id, settings=resolved)
    if stored_vcs_repo(current.get("vcs_repo")) is not None:
        msg = "This policy set reads its policies from a repository, so it takes no uploaded versions."
        raise PolicySetInvalidError(msg, VCS_BACKED_CODE)
    version_id = f"{POLICY_SET_VERSION_ID_PREFIX}{new_ulid()}"
    now = now_iso()
    key = bundle_key(policy_set_id, version_id)
    item: dict[str, object] = {
        **version_key(policy_set_id, version_id),
        "policy_set_version_id": version_id,
        "source": UPLOAD_SOURCE,
        "status": "pending",
        "key": key,
        "max_bytes": POLICY_BUNDLE_MAX_BYTES,
        "pending_at": now,
        "created_at": now,
        "updated_at": now,
    }
    repository = repositories.policy_sets(resolved)
    try:
        repository.transact_write(
            [
                repository.put_action(item, condition=Attr("pk").not_exists()),
                repository.update_attributes_action(
                    set_key(policy_set_id),
                    set_values={"newest_version_id": version_id, "updated_at": now},
                    condition=Attr("pk").exists(),
                ),
            ]
        )
    except TransactionCanceled as error:
        if error.conditional_check_failed:
            raise PolicySetNotFoundError(policy_set_id) from error
        raise
    return item, _presigned_upload_url(key, settings=resolved)


__all__ = [
    "INVALID_CODE",
    "KIND_UNSUPPORTED_CODE",
    "TARGET_NOT_FOUND_CODE",
    "VCS_BACKED_CODE",
    "AttachmentTargetNotFoundError",
    "PolicySetFields",
    "PolicySetInvalidError",
    "PolicySetNameTakenError",
    "change_attachments",
    "create_policy_set",
    "create_policy_set_version",
    "delete_policy_set",
    "parse_fields",
    "parse_policies",
    "parse_vcs_repo",
    "update_policy_set",
]

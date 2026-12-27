"""Every DynamoDB table this control plane owns, as a `webbpulse.dynamodb.TableSpec`.

One registry, so the test suite, the local table script and the Terraform stack
describe the same shapes. Table names come from the environment rather than from
a prefix, because the stack names each table explicitly in the contract.
"""

from __future__ import annotations

from typing import Final

from webbpulse.dynamodb import IndexSpec, KeyAttribute, TableSpec, table_name

WORKSPACES: Final = "workspaces"
RUNS: Final = "runs"
VARIABLES: Final = "variables"
CONFIG_VERSIONS: Final = "config-versions"
USERS: Final = "users"
GITHUB: Final = "github"
VCS_UPLOADS: Final = "vcs-uploads"
REGISTRY: Final = "registry"
NOTIFICATION_CONFIGURATIONS: Final = "notification-configurations"
PROJECTS: Final = "projects"
AUDIT: Final = "audit"
POLICY_SETS: Final = "policy-sets"

WORKSPACES_BY_NAME_INDEX: Final = "by_name"
"""The GSI enforcing one workspace per name, and resolving a name to a workspace."""

WORKSPACES_BY_VCS_REPO_INDEX: Final = "by_vcs_repo"
"""The GSI finding the workspaces bound to a repository by its lowercased `owner/name`."""

WORKSPACES_BY_VCS_REPOSITORY_ID_INDEX: Final = "by_vcs_repository_id"
"""The GSI finding the workspaces bound to a repository by its GitHub id, which a
rename leaves unchanged."""

VCS_UPLOADS_TTL_ATTRIBUTE: Final = "expires_at"
"""The epoch seconds attribute DynamoDB expires an ingest record on."""

PROJECTS_BY_NAME_INDEX: Final = "by_name"
"""The GSI enforcing one project per name, compared without case through `name_key`."""

RUNS_BY_WORKSPACE_INDEX: Final = "by_workspace"
"""The GSI listing one workspace's runs, newest last by `created_at`."""

RUNS_BY_RECENCY_INDEX: Final = "by_recency"
"""The GSI listing every workspace's runs together, newest last by `run_id`.

Partitioned on the constant `collection` attribute, since a cross-workspace list has
no natural key to group on and run volume sits far under one partition's ceiling.
`run_id` is a ULID, so it orders by creation time on its own.
"""

RUNS_COLLECTION: Final = "run"
"""The one value `collection` holds. Stamped on every run row at create and never
on the semaphore row, so the reserved row stays out of `by_recency`."""

CONFIG_VERSIONS_BY_WORKSPACE_INDEX: Final = "by_workspace"
"""The GSI listing one workspace's config versions, newest last by `created_at`."""

USERS_BY_EMAIL_INDEX: Final = "email_lower-index"
"""The GSI resolving a lowercased address to its user, which is how sign-in looks one up."""

AUDIT_TARGET_INDEX: Final = "target_key-event_id-index"
"""The GSI listing one target's audit events, newest last by `event_id`, as `webbpulse.audit` names it."""

AUDIT_TTL_ATTRIBUTE: Final = "expires_at"
"""The epoch seconds attribute DynamoDB expires an audit event on. Terraform enables it."""

POLICY_SETS_BY_VERSION_INDEX: Final = "by_version"
"""The GSI resolving a policy set version id to its row, which only version rows carry."""

SEMAPHORE_RUN_ID: Final = "run-semaphore"
"""The runs table row holding the environment-wide concurrency count.

A row in the runs table rather than a table of its own, because a single counter
does not justify a table and the contract pins it here.
"""

GITHUB_TTL_ATTRIBUTE: Final = "expires_at"
"""The GitHub table's TTL attribute. Terraform enables it; a read checks it too,
because DynamoDB deletes expired rows up to days late."""

REGISTRY_TTL_ATTRIBUTE: Final = "expires_at"
"""The epoch seconds attribute DynamoDB expires a registry row on. Terraform enables it."""

TABLE_SPECS: Final[dict[str, TableSpec]] = {
    WORKSPACES: TableSpec(
        logical_name=WORKSPACES,
        partition_key=KeyAttribute("workspace_id"),
        gsis=(
            IndexSpec(WORKSPACES_BY_NAME_INDEX, KeyAttribute("name")),
            IndexSpec(WORKSPACES_BY_VCS_REPO_INDEX, KeyAttribute("vcs_repo_key")),
            IndexSpec(WORKSPACES_BY_VCS_REPOSITORY_ID_INDEX, KeyAttribute("vcs_repository_id")),
        ),
    ),
    RUNS: TableSpec(
        logical_name=RUNS,
        partition_key=KeyAttribute("run_id"),
        gsis=(
            IndexSpec(RUNS_BY_WORKSPACE_INDEX, KeyAttribute("workspace_id"), KeyAttribute("created_at")),
            IndexSpec(RUNS_BY_RECENCY_INDEX, KeyAttribute("collection"), KeyAttribute("run_id")),
        ),
    ),
    VARIABLES: TableSpec(
        logical_name=VARIABLES,
        partition_key=KeyAttribute("workspace_id"),
        sort_key=KeyAttribute("key"),
    ),
    CONFIG_VERSIONS: TableSpec(
        logical_name=CONFIG_VERSIONS,
        partition_key=KeyAttribute("config_version_id"),
        gsis=(
            IndexSpec(
                CONFIG_VERSIONS_BY_WORKSPACE_INDEX,
                KeyAttribute("workspace_id"),
                KeyAttribute("created_at"),
            ),
        ),
    ),
    USERS: TableSpec(
        logical_name=USERS,
        partition_key=KeyAttribute("id"),
        gsis=(IndexSpec(USERS_BY_EMAIL_INDEX, KeyAttribute("email_lower")),),
    ),
    GITHUB: TableSpec(
        logical_name=GITHUB,
        partition_key=KeyAttribute("pk"),
        sort_key=KeyAttribute("sk"),
        ttl_attribute=GITHUB_TTL_ATTRIBUTE,
    ),
    VCS_UPLOADS: TableSpec(
        logical_name=VCS_UPLOADS,
        partition_key=KeyAttribute("upload_id"),
        ttl_attribute=VCS_UPLOADS_TTL_ATTRIBUTE,
    ),
    REGISTRY: TableSpec(
        logical_name=REGISTRY,
        partition_key=KeyAttribute("pk"),
        sort_key=KeyAttribute("sk"),
        ttl_attribute=REGISTRY_TTL_ATTRIBUTE,
    ),
    NOTIFICATION_CONFIGURATIONS: TableSpec(
        logical_name=NOTIFICATION_CONFIGURATIONS,
        partition_key=KeyAttribute("workspace_id"),
        sort_key=KeyAttribute("notification_id"),
    ),
    PROJECTS: TableSpec(
        logical_name=PROJECTS,
        partition_key=KeyAttribute("project_id"),
        gsis=(IndexSpec(PROJECTS_BY_NAME_INDEX, KeyAttribute("name_key")),),
    ),
    AUDIT: TableSpec(
        logical_name=AUDIT,
        partition_key=KeyAttribute("tenant_id"),
        sort_key=KeyAttribute("event_id"),
        gsis=(IndexSpec(AUDIT_TARGET_INDEX, KeyAttribute("target_key"), KeyAttribute("event_id")),),
        ttl_attribute=AUDIT_TTL_ATTRIBUTE,
    ),
    POLICY_SETS: TableSpec(
        logical_name=POLICY_SETS,
        partition_key=KeyAttribute("pk"),
        sort_key=KeyAttribute("sk"),
        gsis=(IndexSpec(POLICY_SETS_BY_VERSION_INDEX, KeyAttribute("policy_set_version_id")),),
    ),
}
"""Every table's keys, indexes and TTL, keyed by logical name.

Streams are left to Terraform, which attaches the consumers that read them.
"""

ALL_TABLES: Final = (
    WORKSPACES,
    RUNS,
    VARIABLES,
    CONFIG_VERSIONS,
    USERS,
    GITHUB,
    VCS_UPLOADS,
    REGISTRY,
    NOTIFICATION_CONFIGURATIONS,
    PROJECTS,
    AUDIT,
    POLICY_SETS,
)
"""Every logical table, in creation order. The suite and the local script walk it."""


def local_prefix(environment: str = "development") -> str:
    """The table name prefix of one environment when nothing has named its tables.

    Args:
        environment: The environment name, such as `development` or `test`.

    Returns:
        `webbpulse-terraform-<environment>`, the prefix the contract names tables under.
    """
    return f"webbpulse-terraform-{environment}"


def local_table_name(logical_name: str, environment: str = "development") -> str:
    """The name a table takes when nothing in the environment has named it.

    The contract names each table `webbpulse-terraform-<env>-<logical>`, and the
    local script and the suite derive the same shape rather than restating it.

    Args:
        logical_name: The table's logical name, one of `ALL_TABLES`.
        environment: The environment name.

    Returns:
        The physical table name.
    """
    return table_name(logical_name, local_prefix(environment))

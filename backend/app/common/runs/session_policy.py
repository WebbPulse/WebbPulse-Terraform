"""The session policies the control plane attaches when it vends a run phase's credentials.

A session policy only ever narrows a role. The plan phase's workspace session is
the AWS managed `ReadOnlyAccess`, passed as a session policy ARN rather than
written inline, because IAM rejects a wildcard in an action's service portion:
`*:Get*` is malformed and only the bare `*` may stand for every service. A plan
therefore reads as widely as the role allows and writes nothing, so a provider
bug or a malicious module cannot mutate an account during what the caller was
told is a read-only operation. The apply phase's session is not narrowed at all:
its boundary is the workspace's run role.

`ReadOnlyAccess` holds no `sts:AssumeRole`, so a plan whose providers assume a
role in another account would fail. A workspace may therefore name exact reader
roles in `plan_assume_role_arns`, and a plan's session then also carries an
inline document allowing `sts:AssumeRole` on those ARNs alone. One entry may
instead name a role across every account, `arn:aws:iam::*:role/<exact name>`,
such as `OrganizationAccountReadOnlyRole`, because listing that role in each
account overflows the session policy. Those entries get a statement of their own
conditioned on `aws:ResourceOrgID`, so the plan reaches the role only in accounts
of the control plane's organization. Session policies
passed together are one boundary, so the session may do what either allows and
the role permits. A writer role never belongs on the list: plans select readers,
applies the writers.

A plan also reads secret values, which `ReadOnlyAccess` withholds: it lacks
`secretsmanager:GetSecretValue` and `kms:Decrypt`. Refreshing a secret version
or a SecureString parameter, and any ephemeral secret read, needs both, so a plan
session carries an inline grant for them. `kms:Decrypt` is limited by
`kms:ViaService` to Secrets Manager and SSM, so the plan cannot decrypt arbitrary
ciphertext directly. SSM reads need no statement: `ReadOnlyAccess` already holds
`ssm:Get*`.

`ReadOnlyAccess` also omits some plain reads a refresh needs, such as every
CodeArtifact package group action, so a plan session always carries a statement
allowing exactly those reads. The secret statements, the omitted reads and the
reader role statement share one inline document.

Which secrets the grant reaches depends on the run. A workspace may name secret
ARN patterns in `plan_secret_arns`; when it does, every plan of it reads those
secrets and no others. When it names none, a confirmable plan reads any secret
the run role can, because its apply holds the role's full rights anyway, and a
speculative plan, a `plan_only` run or a pull request plan, reads none.
State is not the run role's business. The S3 backend gets its own credentials,
from the control plane's state role narrowed by `state_policy` to one workspace's
prefix, so a run can reach its own state and nothing else in the bucket, and a
plan can take the lock but not rewrite the state.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

if TYPE_CHECKING:
    from collections.abc import Sequence

Phase = Literal["plan", "apply"]
"""A run phase, the same values as the runs domain's own `Phase`."""

PLAN_SESSION_POLICY_ARNS: Final = ("arn:aws:iam::aws:policy/ReadOnlyAccess",)
"""The managed policies a plan's workspace session is limited to.

`ReadOnlyAccess` is AWS's own enumeration of every non mutating action across
every service, which is the thing an inline document cannot express.
"""

SESSION_POLICY_PLAINTEXT_LIMIT: Final = 2048
"""The characters STS accepts across the inline document and managed ARNs of one session."""


@dataclass(frozen=True)
class SessionPolicy:
    """One phase's session policy, in both forms `AssumeRole` accepts.

    Attributes:
        document: The inline policy, passed as `Policy`, or None for none.
        policy_arns: The managed policies, passed as `PolicyArns`.
    """

    document: dict[str, Any] | None
    policy_arns: tuple[str, ...]


ANY_SECRET_ARN: Final = "arn:aws:secretsmanager:*:*:secret:*"  # noqa: S105
"""The secrets a confirmable plan of a workspace with no `plan_secret_arns` may read."""


def plan_secret_statements(secret_arns: Sequence[str] | None) -> tuple[dict[str, Any], ...]:
    """The statements letting a plan read secret values: `secret_arns`, any secret for None, nothing when empty."""
    if secret_arns is None:
        resource: str | list[str] = ANY_SECRET_ARN
    else:
        arns = list(dict.fromkeys(arn for arn in secret_arns if arn))
        if not arns:
            return ()
        resource = arns
    return (
        {
            "Sid": "PlanReadSecretValues",
            "Effect": "Allow",
            "Action": "secretsmanager:GetSecretValue",
            "Resource": resource,
        },
        {
            "Sid": "PlanDecryptViaSecretsAndSsm",
            "Effect": "Allow",
            "Action": "kms:Decrypt",
            "Resource": "*",
            "Condition": {"StringLike": {"kms:ViaService": ["secretsmanager.*.amazonaws.com", "ssm.*.amazonaws.com"]}},
        },
    )


PLAN_EXTRA_READ_ACTIONS: Final = (
    "codeartifact:DescribePackageGroup",
    "codeartifact:GetAssociatedPackageGroup",
    "codeartifact:ListAllowedRepositoriesForGroup",
    "codeartifact:ListAssociatedPackages",
    "codeartifact:ListPackageGroups",
    "codeartifact:ListSubPackageGroups",
)
"""Read actions a refresh needs that `ReadOnlyAccess` omits, granted to every plan."""


def plan_extra_read_statement() -> dict[str, Any]:
    """The statement letting a plan make the reads `ReadOnlyAccess` omits, `PLAN_EXTRA_READ_ACTIONS`."""
    return {
        "Sid": "PlanReadsReadOnlyAccessOmits",
        "Effect": "Allow",
        "Action": list(PLAN_EXTRA_READ_ACTIONS),
        "Resource": "*",
    }


def plan_secret_arns_for(secret_arns: Sequence[str], *, speculative: bool) -> list[str] | None:
    """The secrets one plan may read: the workspace's list, else none when speculative and any otherwise."""
    named = [arn for arn in secret_arns if arn]
    if named:
        return named
    return [] if speculative else None


ORGANIZATION_ROLE_ARN_PATTERN: Final = re.compile(r"^arn:aws:iam::\*:role/[A-Za-z0-9+=,.@_/-]+$")
"""A reader role named in every account of the organization: the account is `*`, the path and name exact."""

ORGANIZATION_ID_PATTERN: Final = re.compile(r"^o-[a-z0-9]{10,32}$")
"""An AWS Organizations organization id, the value `aws:ResourceOrgID` is compared with."""


class OrganizationIdRequiredError(ValueError):
    """An organization wide reader role was named but no organization id is configured to bound it."""


def is_organization_role_arn(arn: str) -> bool:
    """Whether `arn` names one role in every account of the organization rather than one exact role."""
    return bool(ORGANIZATION_ROLE_ARN_PATTERN.match(arn))


def plan_assume_statement(role_arns: Sequence[str]) -> dict[str, Any] | None:
    """The statement letting a plan assume exactly the exact ARNs in `role_arns`, or None when there are none.

    Organization wide entries are left to `plan_assume_organization_statement`.
    """
    arns = list(dict.fromkeys(arn for arn in role_arns if arn and not is_organization_role_arn(arn)))
    if not arns:
        return None
    return {
        "Sid": "PlanAssumeReaderRoles",
        "Effect": "Allow",
        "Action": "sts:AssumeRole",
        "Resource": arns,
    }


def plan_assume_organization_statement(role_arns: Sequence[str], organization_id: str) -> dict[str, Any] | None:
    """The statement letting a plan assume the organization wide entries of `role_arns` inside one organization.

    Args:
        role_arns: The workspace's reader roles; only `arn:aws:iam::*:role/<name>` entries count here.
        organization_id: The organization the roles must belong to, matched with `aws:ResourceOrgID`.

    Returns:
        The statement, or None when `role_arns` holds no organization wide entry.

    Raises:
        OrganizationIdRequiredError: An organization wide entry is present and `organization_id` is not a
            valid organization id, since rendering it unconditioned would reach any account.
    """
    arns = list(dict.fromkeys(arn for arn in role_arns if arn and is_organization_role_arn(arn)))
    if not arns:
        return None
    if not ORGANIZATION_ID_PATTERN.match(organization_id):
        msg = "an organization wide reader role needs the control plane's ORGANIZATION_ID"
        raise OrganizationIdRequiredError(msg)
    return {
        "Sid": "PlanAssumeOrganizationReaderRoles",
        "Effect": "Allow",
        "Action": "sts:AssumeRole",
        "Resource": arns,
        "Condition": {"StringEquals": {"aws:ResourceOrgID": organization_id}},
    }


def plan_document(
    role_arns: Sequence[str] = (), secret_arns: Sequence[str] | None = None, *, organization_id: str = ""
) -> dict[str, Any]:
    """The inline document of a plan session.

    It holds the secret reads `plan_secret_statements` gives `secret_arns`, the
    reads `ReadOnlyAccess` omits, plus `sts:AssumeRole` on the exact `role_arns`
    and, in a statement of its own bounded to `organization_id`, on the
    organization wide ones.

    Raises:
        OrganizationIdRequiredError: `role_arns` holds an organization wide entry and no organization id is set.
    """
    statements = [dict(statement) for statement in plan_secret_statements(secret_arns)]
    statements.append(plan_extra_read_statement())
    assume = plan_assume_statement(role_arns)
    if assume is not None:
        statements.append(assume)
    organization_assume = plan_assume_organization_statement(role_arns, organization_id)
    if organization_assume is not None:
        statements.append(organization_assume)
    return {"Version": "2012-10-17", "Statement": statements}


def encode(document: dict[str, Any]) -> str:
    """A policy document as compact JSON, the form sent to STS and counted against its limit."""
    return json.dumps(document, separators=(",", ":"))


def plaintext_size(policy: SessionPolicy) -> int:
    """The characters a session policy spends of `SESSION_POLICY_PLAINTEXT_LIMIT`."""
    inline = len(encode(policy.document)) if policy.document is not None else 0
    return inline + sum(len(arn) for arn in policy.policy_arns)


def for_phase(
    phase: Phase,
    plan_assume_role_arns: Sequence[str] = (),
    *,
    plan_secret_arns: Sequence[str] | None = None,
    organization_id: str = "",
) -> SessionPolicy:
    """The workspace session policy for one phase.

    A plan is `ReadOnlyAccess` plus an inline document allowing reads of the
    secrets `plan_secret_arns` names (any for None, none when empty), the reads
    `ReadOnlyAccess` omits and, when
    the workspace names any, `sts:AssumeRole` on its reader roles, organization
    wide ones bounded to `organization_id`. An apply is the role itself, and
    neither list applies to it.

    Raises:
        OrganizationIdRequiredError: A plan names an organization wide reader role and no organization id is set.
    """
    if phase == "plan":
        return SessionPolicy(
            document=plan_document(plan_assume_role_arns, plan_secret_arns, organization_id=organization_id),
            policy_arns=PLAN_SESSION_POLICY_ARNS,
        )
    return SessionPolicy(document=None, policy_arns=())


def plan_policy_fits(
    plan_assume_role_arns: Sequence[str], plan_secret_arns: Sequence[str], *, organization_id: str = ""
) -> bool:
    """Whether every plan session of a workspace with these lists stays within `SESSION_POLICY_PLAINTEXT_LIMIT`.

    The organization wide statement and its condition are counted, so the organization id is needed whenever
    the readers hold an organization wide entry.

    Raises:
        OrganizationIdRequiredError: The readers hold an organization wide entry and no organization id is set.
    """
    candidates = [list(plan_secret_arns)] if any(plan_secret_arns) else [None, []]
    return all(
        plaintext_size(
            for_phase("plan", plan_assume_role_arns, plan_secret_arns=secrets, organization_id=organization_id)
        )
        <= SESSION_POLICY_PLAINTEXT_LIMIT
        for secrets in candidates
    )


def state_prefix(workspace_id: str) -> str:
    """The key prefix every object of one workspace's state lives under."""
    return f"workspaces/{workspace_id}/"


LOCK_FILE_SUFFIX: Final = ".tflock"
"""The suffix of the S3 backend's native lock object, the only one a plan writes."""


def state_policy(state_bucket: str, workspace_id: str, kms_key_arn: str, phase: Phase) -> dict[str, Any]:
    """The session policy that narrows the state role to one workspace and phase.

    Objects are reachable only under the workspace's own prefix, which holds the
    state, its lock and, since the runner points `workspace_key_prefix` there
    too, any CLI workspace states. Listing is allowed only for that prefix, so
    another workspace's keys cannot even be named. A plan persists no state, so
    it may read the state but write and delete only lock objects; an apply may
    write the state itself. The key grant is the state key alone.

    Args:
        state_bucket: The state bucket.
        workspace_id: The workspace the run belongs to.
        kms_key_arn: The state bucket's KMS key.
        phase: The phase the credentials are for.
    """
    prefix = state_prefix(workspace_id)
    objects = f"arn:aws:s3:::{state_bucket}/{prefix}*"
    if phase == "apply":
        writes: list[dict[str, Any]] = [
            {
                "Sid": "WorkspaceStateWrites",
                "Effect": "Allow",
                "Action": ["s3:PutObject", "s3:DeleteObject"],
                "Resource": [objects],
            }
        ]
    else:
        writes = [
            {
                "Sid": "WorkspaceStateLocks",
                "Effect": "Allow",
                "Action": ["s3:PutObject", "s3:DeleteObject"],
                "Resource": [f"{objects}{LOCK_FILE_SUFFIX}"],
            }
        ]
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "WorkspaceStateReads",
                "Effect": "Allow",
                "Action": ["s3:GetObject"],
                "Resource": [objects],
            },
            *writes,
            {
                "Sid": "ListWorkspaceState",
                "Effect": "Allow",
                "Action": ["s3:ListBucket"],
                "Resource": [f"arn:aws:s3:::{state_bucket}"],
                "Condition": {"StringLike": {"s3:prefix": [f"{prefix}*"]}},
            },
            {
                "Sid": "StateEncryption",
                "Effect": "Allow",
                "Action": ["kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey", "kms:DescribeKey"],
                "Resource": [kms_key_arn],
            },
        ],
    }


__all__ = [
    "ANY_SECRET_ARN",
    "LOCK_FILE_SUFFIX",
    "ORGANIZATION_ID_PATTERN",
    "ORGANIZATION_ROLE_ARN_PATTERN",
    "PLAN_EXTRA_READ_ACTIONS",
    "PLAN_SESSION_POLICY_ARNS",
    "SESSION_POLICY_PLAINTEXT_LIMIT",
    "OrganizationIdRequiredError",
    "SessionPolicy",
    "encode",
    "for_phase",
    "is_organization_role_arn",
    "plaintext_size",
    "plan_assume_organization_statement",
    "plan_assume_statement",
    "plan_document",
    "plan_extra_read_statement",
    "plan_policy_fits",
    "plan_secret_arns_for",
    "plan_secret_statements",
    "state_policy",
    "state_prefix",
]

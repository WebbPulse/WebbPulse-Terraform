"""Coverage for the session policies a run phase's vended credentials carry."""

from __future__ import annotations

import re
from typing import Any

import pytest

from app.common.runs import session_policy

ACTION_PATTERN = re.compile(r"^[a-z0-9-]+:[A-Za-z0-9*?]+$")
"""What IAM accepts for an action other than the bare `*`.

The service portion takes no wildcard, which is the rule that made `*:Get*`
a MalformedPolicyDocumentException and broke every plan.
"""

BUCKET = "webbpulse-terraform-test-state"
WORKSPACE_ID = "ws-1"
KMS_KEY = "arn:aws:kms:us-west-2:870550636948:key/state"


def statements(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """A policy's statements keyed by Sid."""
    return {statement["Sid"]: statement for statement in document["Statement"]}


def actions(document: dict[str, Any]) -> list[str]:
    """Every action named anywhere in a policy document, flattened."""
    collected: list[str] = []
    for statement in document["Statement"]:
        action = statement["Action"]
        collected.extend([action] if isinstance(action, str) else action)
    return collected


def plan_document(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """A plan's inline document, asserting it has one."""
    document = session_policy.plan_document(*args, **kwargs)
    assert document is not None
    return document


SECRET_SIDS = ["PlanReadSecretValues", "PlanDecryptViaSecretsAndSsm"]
EXTRA_READS_SID = "PlanReadsReadOnlyAccessOmits"
PLAN_SIDS = [*SECRET_SIDS, EXTRA_READS_SID]

PACKAGE_GROUP_READS = [
    "codeartifact:DescribePackageGroup",
    "codeartifact:GetAssociatedPackageGroup",
    "codeartifact:ListAllowedRepositoriesForGroup",
    "codeartifact:ListAssociatedPackages",
    "codeartifact:ListPackageGroups",
    "codeartifact:ListSubPackageGroups",
]

READ_ONLY_ACTION = re.compile(
    r"^(secretsmanager:GetSecretValue|kms:Decrypt|sts:AssumeRole"
    r"|codeartifact:(Describe|Get|List)[A-Za-z]+)$"
)
"""The only actions a plan's inline document may name: reads, plus assuming a listed reader."""


def test_the_plan_phase_is_read_only_access_plus_secret_and_omitted_reads() -> None:
    """A plan's workspace session is ReadOnlyAccess and an inline document holding the secret and omitted reads."""
    policy = session_policy.for_phase("plan")
    assert policy.policy_arns == ("arn:aws:iam::aws:policy/ReadOnlyAccess",)
    assert policy.document is not None
    assert list(statements(policy.document)) == PLAN_SIDS


def test_every_plan_may_read_codeartifact_package_groups() -> None:
    """The package group reads ReadOnlyAccess omits are granted on any resource, and nothing else is."""
    assert statements(plan_document())[EXTRA_READS_SID] == {
        "Sid": EXTRA_READS_SID,
        "Effect": "Allow",
        "Action": PACKAGE_GROUP_READS,
        "Resource": "*",
    }


@pytest.mark.parametrize("secret_arns", [None, [], ["arn:aws:secretsmanager:*:870550636948:secret:example-*"]])
def test_the_omitted_reads_ride_every_plan_shape(secret_arns: list[str] | None) -> None:
    """A speculative plan reading no secret, a listed plan and an unlisted plan all carry the package group reads."""
    document = session_policy.for_phase("plan", plan_secret_arns=secret_arns).document
    assert document is not None
    assert statements(document)[EXTRA_READS_SID]["Action"] == PACKAGE_GROUP_READS


def test_the_omitted_reads_are_not_shared_mutable_state() -> None:
    """Editing one returned document's omitted reads leaves the next plan's untouched."""
    first = plan_document()
    statements(first)[EXTRA_READS_SID]["Action"].append("codeartifact:DeletePackageGroup")
    assert statements(plan_document())[EXTRA_READS_SID]["Action"] == PACKAGE_GROUP_READS


def test_the_plan_may_read_any_secret_value() -> None:
    """GetSecretValue covers every secret the run role reaches, and nothing else in Secrets Manager."""
    statement = statements(plan_document())["PlanReadSecretValues"]
    assert statement == {
        "Sid": "PlanReadSecretValues",
        "Effect": "Allow",
        "Action": "secretsmanager:GetSecretValue",
        "Resource": "arn:aws:secretsmanager:*:*:secret:*",
    }


def test_the_plan_decrypts_only_through_secrets_manager_and_ssm() -> None:
    """kms:Decrypt carries a ViaService condition, so the plan cannot call KMS on ciphertext directly."""
    statement = statements(plan_document())["PlanDecryptViaSecretsAndSsm"]
    assert statement["Action"] == "kms:Decrypt"
    assert statement["Condition"] == {
        "StringLike": {"kms:ViaService": ["secretsmanager.*.amazonaws.com", "ssm.*.amazonaws.com"]}
    }


def test_the_plan_document_names_no_write_action() -> None:
    """Every action in the plan's inline document is a read or a reader assume, and each is a valid IAM action."""
    document = plan_document([READER])
    for statement in document["Statement"]:
        assert statement["Effect"] == "Allow"
        assert "NotAction" not in statement and "NotResource" not in statement
    for action in actions(document):
        assert ACTION_PATTERN.match(action), action
        assert READ_ONLY_ACTION.match(action), action


def test_the_secret_statements_are_not_shared_mutable_state() -> None:
    """Editing one returned document leaves the next plan's untouched."""
    first = plan_document()
    first["Statement"][0]["Resource"] = "*"
    assert plan_document()["Statement"][0]["Resource"] == "arn:aws:secretsmanager:*:*:secret:*"


def test_the_apply_phase_narrows_nothing() -> None:
    """An apply is bounded by the run role alone."""
    policy = session_policy.for_phase("apply")
    assert policy.policy_arns == ()
    assert policy.document is None


@pytest.mark.parametrize("phase", ["plan", "apply"])
def test_every_state_action_is_a_valid_iam_action(phase: str) -> None:
    """Each action names a real service prefix with no wildcard."""
    for action in actions(session_policy.state_policy(BUCKET, WORKSPACE_ID, KMS_KEY, phase)):  # type: ignore[arg-type]
        assert ACTION_PATTERN.match(action), action


@pytest.mark.parametrize("malformed", ["*:Get*", "*:Describe*", "*:List*"])
def test_the_validity_check_rejects_the_shape_that_broke_staging(malformed: str) -> None:
    """The guard itself fails on the exact actions STS rejected."""
    assert not ACTION_PATTERN.match(malformed)


@pytest.mark.parametrize("phase", ["plan", "apply"])
def test_state_objects_are_scoped_to_the_workspace_prefix(phase: str) -> None:
    """Every object resource sits under `workspaces/<id>/`, and listing is limited to that prefix."""
    document = session_policy.state_policy(BUCKET, WORKSPACE_ID, KMS_KEY, phase)  # type: ignore[arg-type]
    by_sid = statements(document)
    prefix = f"arn:aws:s3:::{BUCKET}/workspaces/{WORKSPACE_ID}/"
    for sid, statement in by_sid.items():
        if sid in ("ListWorkspaceState", "StateEncryption"):
            continue
        for resource in statement["Resource"]:
            assert resource.startswith(prefix), resource
    listing = by_sid["ListWorkspaceState"]
    assert listing["Resource"] == [f"arn:aws:s3:::{BUCKET}"]
    assert listing["Condition"] == {"StringLike": {"s3:prefix": [f"workspaces/{WORKSPACE_ID}/*"]}}
    assert by_sid["StateEncryption"]["Resource"] == [KMS_KEY]
    assert not any("*" == action or action.endswith(":*") for action in actions(document))


def test_a_plan_may_write_only_lock_objects() -> None:
    """A plan reads state and takes the lock, but cannot rewrite the state itself."""
    by_sid = statements(session_policy.state_policy(BUCKET, WORKSPACE_ID, KMS_KEY, "plan"))
    assert "WorkspaceStateWrites" not in by_sid
    assert by_sid["WorkspaceStateLocks"]["Resource"] == [f"arn:aws:s3:::{BUCKET}/workspaces/{WORKSPACE_ID}/*.tflock"]


def test_an_apply_may_write_the_workspace_state() -> None:
    """An apply writes and deletes objects under its own prefix."""
    by_sid = statements(session_policy.state_policy(BUCKET, WORKSPACE_ID, KMS_KEY, "apply"))
    assert by_sid["WorkspaceStateWrites"]["Resource"] == [f"arn:aws:s3:::{BUCKET}/workspaces/{WORKSPACE_ID}/*"]
    assert set(by_sid["WorkspaceStateWrites"]["Action"]) == {"s3:PutObject", "s3:DeleteObject"}


def test_another_workspace_prefix_is_not_a_prefix_match() -> None:
    """`ws-1` does not reach `ws-10`, because the prefix ends in a slash."""
    document = session_policy.state_policy(BUCKET, WORKSPACE_ID, KMS_KEY, "apply")
    for statement in document["Statement"]:
        for resource in statement["Resource"]:
            assert "workspaces/ws-1*" not in resource


READER = "arn:aws:iam::488386929690:role/WebbPulse-Terraform-Route53-Reader"
OTHER_READER = "arn:aws:iam::123456789012:role/Other-Reader"


def test_a_plan_with_reader_roles_may_assume_exactly_those() -> None:
    """The plan keeps ReadOnlyAccess and the secret reads, and gains `sts:AssumeRole` on the named ARNs."""
    policy = session_policy.for_phase("plan", [READER, OTHER_READER, READER])
    assert policy.policy_arns == ("arn:aws:iam::aws:policy/ReadOnlyAccess",)
    assert policy.document is not None
    by_sid = statements(policy.document)
    assert list(by_sid) == [*PLAN_SIDS, "PlanAssumeReaderRoles"]
    assert by_sid["PlanAssumeReaderRoles"] == {
        "Sid": "PlanAssumeReaderRoles",
        "Effect": "Allow",
        "Action": "sts:AssumeRole",
        "Resource": [READER, OTHER_READER],
    }


def test_an_empty_reader_list_adds_no_assume_statement() -> None:
    """No reader roles means the secret and omitted reads alone."""
    for arns in ([], [""]):
        document = session_policy.for_phase("plan", arns).document
        assert document is not None
        assert list(statements(document)) == PLAN_SIDS


def test_the_apply_phase_ignores_reader_roles() -> None:
    """An apply is bounded by the run role alone, list or not."""
    policy = session_policy.for_phase("apply", [READER])
    assert policy.policy_arns == ()
    assert policy.document is None


def test_a_realistic_organization_reader_list_fits_the_session_policy_limit() -> None:
    """Twelve readers, one per workload account plus the factory secrets reader, pass validation and fit."""
    from app.domains.workspaces.schemas.workspace import validate_plan_assume_role_arns

    arns = [f"arn:aws:iam::{index:012d}:role/OrganizationAccountReadOnlyRole" for index in range(1, 12)]
    arns.append("arn:aws:iam::870550636948:role/webbpulse-terraform-factory-secrets-reader")
    assert validate_plan_assume_role_arns(arns) == arns
    assert session_policy.plan_policy_fits(arns, [])


def test_the_largest_allowed_reader_list_passes_validation_but_not_the_size_check() -> None:
    """The count and length caps admit a list too long for STS, so the size check is what refuses it."""
    from app.domains.workspaces.schemas.workspace import (
        PLAN_ASSUME_ROLE_ARN_MAX_LENGTH,
        PLAN_ASSUME_ROLE_ARNS_MAX,
        validate_plan_assume_role_arns,
    )

    head = "arn:aws:iam::123456789012:role/"
    arns = [
        f"{head}{index:02d}{'r' * (PLAN_ASSUME_ROLE_ARN_MAX_LENGTH - len(head) - 2)}"
        for index in range(PLAN_ASSUME_ROLE_ARNS_MAX)
    ]
    assert PLAN_ASSUME_ROLE_ARNS_MAX == 25
    assert all(len(arn) == PLAN_ASSUME_ROLE_ARN_MAX_LENGTH for arn in arns)
    assert validate_plan_assume_role_arns(arns) == arns
    assert not session_policy.plan_policy_fits(arns, [])


def test_a_reader_arn_past_the_cap_is_refused() -> None:
    """One character over the length cap fails validation."""
    from app.domains.workspaces.schemas.workspace import (
        PLAN_ASSUME_ROLE_ARN_MAX_LENGTH,
        validate_plan_assume_role_arns,
    )

    head = "arn:aws:iam::123456789012:role/"
    with pytest.raises(ValueError):
        validate_plan_assume_role_arns([head + "r" * (PLAN_ASSUME_ROLE_ARN_MAX_LENGTH - len(head) + 1)])


SECRET = "arn:aws:secretsmanager:us-west-2:870550636948:secret:example-prod/app-*"


def test_a_named_list_is_all_a_plan_reads() -> None:
    """The secret statement names the list instead of every secret."""
    policy = session_policy.for_phase("plan", plan_secret_arns=[SECRET, SECRET])
    assert policy.document is not None
    assert statements(policy.document)["PlanReadSecretValues"]["Resource"] == [SECRET]
    assert list(statements(policy.document)) == PLAN_SIDS


def test_an_empty_list_reads_no_secret() -> None:
    """No secrets means neither the read nor the decrypt, leaving the omitted reads and any readers."""
    document = session_policy.for_phase("plan", plan_secret_arns=[]).document
    assert document is not None
    assert list(statements(document)) == [EXTRA_READS_SID]
    document = session_policy.for_phase("plan", [READER], plan_secret_arns=[]).document
    assert document is not None
    assert list(statements(document)) == [EXTRA_READS_SID, "PlanAssumeReaderRoles"]


@pytest.mark.parametrize(
    ("listed", "speculative", "expected"),
    [
        ([], False, None),
        ([], True, []),
        ([SECRET], False, [SECRET]),
        ([SECRET], True, [SECRET]),
    ],
)
def test_which_secrets_a_plan_reads(listed: list[str], speculative: bool, expected: list[str] | None) -> None:
    """A list bounds every plan; without one a confirmable plan reads any and a speculative plan none."""
    assert session_policy.plan_secret_arns_for(listed, speculative=speculative) == expected


def test_the_budget_check_covers_both_unlisted_shapes() -> None:
    """The largest reader list fits beside the wildcard, and long secret patterns tip it over."""
    from app.domains.workspaces.schemas.workspace import PLAN_ASSUME_ROLE_ARN_MAX_LENGTH

    head = "arn:aws:iam::123456789012:role/"
    readers = [f"{head}{index:02d}{'r' * (PLAN_ASSUME_ROLE_ARN_MAX_LENGTH - len(head) - 2)}" for index in range(10)]
    secrets = [f"arn:aws:secretsmanager:us-west-2:870550636948:secret:{index}{'s' * 130}" for index in range(3)]
    assert session_policy.plan_policy_fits(readers, [])
    assert session_policy.plan_policy_fits([], secrets)
    assert not session_policy.plan_policy_fits(readers, secrets)


ORGANIZATION_ID = "o-dagzjjexew"
ORGANIZATION_READER = "arn:aws:iam::*:role/OrganizationAccountReadOnlyRole"


def test_an_organization_reader_gets_its_own_statement_bounded_to_the_organization() -> None:
    """An account wildcard entry is assumable only inside the organization; exact readers keep their statement."""
    document = plan_document([READER, ORGANIZATION_READER, OTHER_READER], [], organization_id=ORGANIZATION_ID)
    by_sid = statements(document)
    assert list(by_sid) == [EXTRA_READS_SID, "PlanAssumeReaderRoles", "PlanAssumeOrganizationReaderRoles"]
    assert by_sid["PlanAssumeReaderRoles"]["Resource"] == [READER, OTHER_READER]
    assert "Condition" not in by_sid["PlanAssumeReaderRoles"]
    assert by_sid["PlanAssumeOrganizationReaderRoles"] == {
        "Sid": "PlanAssumeOrganizationReaderRoles",
        "Effect": "Allow",
        "Action": "sts:AssumeRole",
        "Resource": [ORGANIZATION_READER],
        "Condition": {"StringEquals": {"aws:ResourceOrgID": ORGANIZATION_ID}},
    }
    assert all(READ_ONLY_ACTION.match(action) for action in actions(document))


def test_only_organization_readers_render_no_exact_statement() -> None:
    """A list of organization wide entries alone carries no unconditioned assume statement."""
    document = plan_document([ORGANIZATION_READER], [], organization_id=ORGANIZATION_ID)
    assert list(statements(document)) == [EXTRA_READS_SID, "PlanAssumeOrganizationReaderRoles"]


@pytest.mark.parametrize("organization_id", ["", "not-an-org", "o-short"])
def test_an_organization_reader_without_an_organization_id_is_never_rendered(organization_id: str) -> None:
    """With no valid organization id the policy refuses to render rather than drop the condition."""
    with pytest.raises(session_policy.OrganizationIdRequired):
        session_policy.for_phase("plan", [ORGANIZATION_READER], organization_id=organization_id)
    with pytest.raises(session_policy.OrganizationIdRequired):
        session_policy.plan_policy_fits([ORGANIZATION_READER], [], organization_id=organization_id)


def test_the_apply_phase_ignores_organization_readers() -> None:
    """An apply carries no session policy, so it needs no organization id either."""
    policy = session_policy.for_phase("apply", [ORGANIZATION_READER])
    assert policy.document is None


def test_the_platform_reader_set_fits_only_with_the_organization_wildcard() -> None:
    """Nineteen per account readers beside the plan secrets overflow; the wildcard beside two exact readers fits."""
    from app.domains.workspaces.schemas.workspace import validate_plan_assume_role_arns

    secrets = [f"arn:aws:secretsmanager:us-west-2:870550636948:secret:{index}{'s' * 100}" for index in range(3)]
    per_account = [f"arn:aws:iam::{index:012d}:role/OrganizationAccountReadOnlyRole" for index in range(1, 20)]
    assert not session_policy.plan_policy_fits(per_account, secrets, organization_id=ORGANIZATION_ID)
    readers = [
        ORGANIZATION_READER,
        "arn:aws:iam::870550636948:role/webbpulse-terraform-factory-secrets-reader",
        "arn:aws:iam::488386929690:role/WebbPulse-Platform-Terraform-Route53-Reader",
    ]
    assert validate_plan_assume_role_arns(readers) == readers
    assert session_policy.plan_policy_fits(readers, [], organization_id=ORGANIZATION_ID)
    assert session_policy.plan_policy_fits(readers, secrets, organization_id=ORGANIZATION_ID)
    policy = session_policy.for_phase("plan", readers, plan_secret_arns=None, organization_id=ORGANIZATION_ID)
    assert session_policy.plaintext_size(policy) <= session_policy.SESSION_POLICY_PLAINTEXT_LIMIT


@pytest.mark.parametrize(
    "arn",
    [
        ORGANIZATION_READER,
        "arn:aws:iam::*:role/path/OrganizationAccountReadOnlyRole",
    ],
)
def test_an_account_wildcard_with_an_exact_role_name_passes_validation(arn: str) -> None:
    """The account field alone may be `*`."""
    from app.domains.workspaces.schemas.workspace import validate_plan_assume_role_arns

    assert validate_plan_assume_role_arns([arn]) == [arn]


@pytest.mark.parametrize(
    "arn",
    [
        "arn:aws:iam::*:role/*",
        "arn:aws:iam::*:role/OrganizationAccount*",
        "arn:aws:iam::*:role/Reader-?",
        "arn:aws:iam::*:role/*/OrganizationAccountReadOnlyRole",
        "arn:aws:iam::*:role/path?/OrganizationAccountReadOnlyRole",
        "arn:aws:iam::*:role/",
        "arn:aws:iam::**:role/OrganizationAccountReadOnlyRole",
        "arn:aws:iam::?:role/OrganizationAccountReadOnlyRole",
        "arn:aws:iam::48838692969*:role/OrganizationAccountReadOnlyRole",
        "arn:aws:iam:*:*:role/OrganizationAccountReadOnlyRole",
        "arn:aws:*::*:role/OrganizationAccountReadOnlyRole",
        "arn:*:iam::*:role/OrganizationAccountReadOnlyRole",
        "arn:aws:iam::*:*/OrganizationAccountReadOnlyRole",
        "arn:aws:iam::*:user/OrganizationAccountReadOnlyRole",
    ],
)
def test_every_other_wildcard_placement_is_refused(arn: str) -> None:
    """A wildcard in the role name, the path or any field but the account fails validation."""
    from app.domains.workspaces.schemas.workspace import validate_plan_assume_role_arns

    with pytest.raises(ValueError):
        validate_plan_assume_role_arns([arn])

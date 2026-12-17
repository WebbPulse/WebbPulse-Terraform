"""Vending a run phase its AWS credentials, so no runner task can reach a workspace role itself.

Everything the engine can execute during a plan can also reach the runner task's
own role, through the container credential endpoint. That role therefore holds
nothing but its log stream. Instead the runs function, when it serves the phase's
bundle, assumes the dedicated vending role, which is the only principal a
workspace run role trusts, and from there assumes two roles:

- the workspace's run role, with the workspace id as the external id and the
  phase's session policy, whose keys reach the providers;
- the control plane's state role, narrowed by a session policy to this
  workspace's state prefix, whose keys only the S3 backend reads.

A workspace with a separate plan role, which Quick setup creates beside the run
role, gets that role's keys for a plan instead, and the run role is not assumed at
all during the plan, so a plan never holds a session of a role that can write and a
run role's trust can admit apply sessions alone. A plan then proves the plan role's
trust and the first apply proves the run role's.

Every run role and plan role session carries four session tags, `run_phase`,
`organization`, `project` and `workspace`, which a trust requires through
`aws:RequestTag/<key>` the way an HCP trust matches its OIDC subject: the workspace
on every role, `apply` on a run role that has a plan role beside it, and `plan` on
the plan role. A role whose trust does not allow `sts:TagSession` refuses the
request, and nothing is retried untagged.

Both sessions last at most an hour, the role chaining ceiling, which a long
phase outlives. The runner therefore asks for a fresh pair before they expire
through `POST /runs/{id}/credentials`, which vends again exactly as the bundle
did, for the phase the run is still in.

Google and Azure are reached the way HCP Terraform's dynamic credentials reach
them: the control plane is an OIDC issuer, and a workspace that sets
`TFC_GCP_PROVIDER_AUTH` or `TFC_AZURE_PROVIDER_AUTH` gets an identity token per
phase, signed with the issuer's KMS key, which the cloud trades for its own
credentials. The tokens are minted beside the AWS sessions and refreshed with
them.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import boto3
from botocore.exceptions import ClientError

from app.common.runs import session_policy
from app.common.tfe.resources import ORGANIZATION

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from mypy_boto3_kms.client import KMSClient
    from mypy_boto3_sts.client import STSClient
    from mypy_boto3_sts.type_defs import AssumeRoleResponseTypeDef, TagTypeDef

    from app.common.composition.settings import Settings

    from .schemas.run import Phase

VENDING_SESSION_NAME: Final = "webbpulse-terraform-vending"
"""The session name the runs function holds the vending role under."""

_log = logging.getLogger(__name__)


class VendingUnavailableError(Exception):
    """This deployment names no vending or state role, so no phase can get credentials."""


class RunRoleAssumeFailedError(Exception):
    """The workspace's run role refused the vending role, which is the run role check's failure."""


class StateCredentialsFailedError(Exception):
    """The state role could not be assumed, which is a fault in this deployment, not the workspace's."""


class WorkloadIdentityMisconfiguredError(Exception):
    """The workspace asks for Google or Azure workload identity without what that needs."""


class WorkloadIdentityUnavailableError(VendingUnavailableError):
    """This deployment has no OIDC issuer, or its signing key refused, so no token can be minted."""


@dataclass(frozen=True)
class VendedCredentials:
    """One session's keys, as the bundle hands them to the runner."""

    access_key_id: str
    secret_access_key: str
    session_token: str
    expiration: str

    def as_dict(self) -> dict[str, str]:
        """The keys as the bundle's JSON object."""
        return {
            "access_key_id": self.access_key_id,
            "secret_access_key": self.secret_access_key,
            "session_token": self.session_token,
            "expiration": self.expiration,
        }


def _credentials(response: AssumeRoleResponseTypeDef) -> VendedCredentials:
    """The keys an `AssumeRole` response carries."""
    raw = response["Credentials"]
    expiration = raw.get("Expiration")
    return VendedCredentials(
        access_key_id=str(raw["AccessKeyId"]),
        secret_access_key=str(raw["SecretAccessKey"]),
        session_token=str(raw["SessionToken"]),
        expiration=expiration.isoformat() if hasattr(expiration, "isoformat") else str(expiration or ""),
    )


def _sts(settings: Settings, credentials: VendedCredentials | None = None) -> STSClient:
    """An STS client, as the function's own role or as the given session. Imported late."""
    region = settings.AWS_REGION_NAME or None
    if credentials is None:
        return boto3.client("sts", region_name=region)
    return boto3.client(
        "sts",
        region_name=region,
        aws_access_key_id=credentials.access_key_id,
        aws_secret_access_key=credentials.secret_access_key,
        aws_session_token=credentials.session_token,
    )


def _error_text(error: Exception) -> str:
    """A botocore failure as its code and message, which carry no key material."""
    if isinstance(error, ClientError):
        detail = error.response.get("Error", {})
        return f"{detail.get('Code', 'ClientError')}: {detail.get('Message', '')}".strip()
    return type(error).__name__


def session_name(run_id: str, phase: Phase) -> str:
    """The session name a phase's sessions carry, so CloudTrail names the run."""
    return f"{run_id}-{phase}"[:64]


def run_role_session_name(run_id: str, phase: Phase, workspace_name: str) -> str:
    """The run role session name, `<run>-<phase>@<workspace name>`, cut to STS's 64 characters.

    Workspace names are immutable, unique and never carry `@`, so a trust policy can
    match `sts:RoleSessionName` against a name prefix the way an HCP trust matches the
    workspace in its OIDC subject, and CloudTrail in the target account names the workspace.
    """
    return f"{session_name(run_id, phase)}@{workspace_name}"[:64]


def run_role_request(  # noqa: PLR0913
    role_arn: str,
    workspace_id: str,
    run_id: str,
    phase: Phase,
    *,
    duration_seconds: int,
    workspace_name: str,
    plan_assume_role_arns: Sequence[str] = (),
    plan_secret_arns: Sequence[str] | None = None,
    organization_id: str = "",
) -> dict[str, Any]:
    """The `AssumeRole` request for a workspace's run role in one phase.

    `organization_id` bounds any organization wide reader role in `plan_assume_role_arns`.

    Raises:
        session_policy.OrganizationIdRequiredError: A plan names an organization wide reader role and
            `organization_id` is unset.
    """
    policy = session_policy.for_phase(
        phase, plan_assume_role_arns, plan_secret_arns=plan_secret_arns, organization_id=organization_id
    )
    request: dict[str, Any] = {
        "RoleArn": role_arn,
        "RoleSessionName": run_role_session_name(run_id, phase, workspace_name),
        "ExternalId": workspace_id,
        "DurationSeconds": duration_seconds,
    }
    if policy.document is not None:
        request["Policy"] = session_policy.encode(policy.document)
    if policy.policy_arns:
        request["PolicyArns"] = [{"arn": arn} for arn in policy.policy_arns]
    return request


def session_tags(workspace_id: str, phase: Phase, project_id: str) -> list[TagTypeDef]:
    """The session tags of a run role or plan role session, which trusts may require."""
    tags = {"run_phase": phase, "organization": ORGANIZATION, "project": project_id, "workspace": workspace_id}
    return [{"Key": key, "Value": value} for key, value in tags.items() if value]


def state_role_request(workspace_id: str, run_id: str, phase: Phase, *, settings: Settings) -> dict[str, Any]:
    """The `AssumeRole` request for the state role, narrowed to one workspace's prefix."""
    return {
        "RoleArn": settings.RUN_STATE_ROLE_ARN,
        "RoleSessionName": session_name(run_id, phase),
        "DurationSeconds": settings.run_credentials_duration_seconds,
        "Policy": json.dumps(
            session_policy.state_policy(settings.STATE_BUCKET, workspace_id, settings.STATE_KMS_KEY_ARN, phase)
        ),
    }


def vend(  # noqa: PLR0913
    *,
    role_arn: str,
    workspace_id: str,
    run_id: str,
    phase: Phase,
    settings: Settings,
    workspace_name: str,
    plan_assume_role_arns: Sequence[str] = (),
    plan_role_arn: str = "",
    plan_secret_arns: Sequence[str] | None = None,
    project_id: str = "",
) -> tuple[VendedCredentials, VendedCredentials]:
    """The provider and state credentials for one phase of one run.

    `plan_assume_role_arns` are the reader roles a plan session may assume, and
    `plan_secret_arns` the secrets it may read (any for None, none when empty);
    an apply ignores both. `workspace_name` is carried in the run role's session name,
    and `project_id` in the `project` session tag.
    A `plan_role_arn` is what a plan's provider keys come from, and the run role
    is then not assumed during the plan at all. An organization wide reader role
    is bounded to `settings.ORGANIZATION_ID`.

    Raises:
        VendingUnavailableError: No vending or state role is configured.
        RunRoleAssumeFailedError: The workspace's run role is unset, the role the phase
            assumes refused the vending role, or a plan names an organization wide
            reader role with no organization id configured.
        StateCredentialsFailedError: The vending role could not reach the state role.
    """
    if not settings.RUN_CREDENTIALS_ROLE_ARN or not settings.RUN_STATE_ROLE_ARN:
        msg = "RUN_CREDENTIALS_ROLE_ARN and RUN_STATE_ROLE_ARN must both be set"
        raise VendingUnavailableError(msg)
    if not role_arn:
        msg = "The workspace has no run role."
        raise RunRoleAssumeFailedError(msg)
    try:
        vending = _credentials(
            _sts(settings).assume_role(
                RoleArn=settings.RUN_CREDENTIALS_ROLE_ARN,
                RoleSessionName=VENDING_SESSION_NAME,
                DurationSeconds=settings.run_credentials_duration_seconds,
            )
        )
    except Exception as error:
        msg = f"the vending role could not be assumed: {_error_text(error)}"
        raise VendingUnavailableError(msg) from error
    client = _sts(settings, vending)
    separate = phase == "plan" and bool(plan_role_arn)
    try:
        request = run_role_request(
            plan_role_arn if separate else role_arn,
            workspace_id,
            run_id,
            phase,
            duration_seconds=settings.run_credentials_duration_seconds,
            workspace_name=workspace_name,
            plan_assume_role_arns=plan_assume_role_arns,
            plan_secret_arns=plan_secret_arns,
            organization_id=settings.ORGANIZATION_ID,
        )
    except session_policy.OrganizationIdRequiredError as error:
        msg = (
            "The workspace names an organization wide reader role, but the control plane has no ORGANIZATION_ID "
            "to bound it to."
        )
        raise RunRoleAssumeFailedError(msg) from error
    try:
        provider = _credentials(client.assume_role(**request, Tags=session_tags(workspace_id, phase, project_id)))
    except Exception as error:
        refused = "assume plan role failed" if separate else "assume role failed"
        msg = f"{refused}: {_error_text(error)}"
        raise RunRoleAssumeFailedError(msg) from error
    try:
        state = _credentials(client.assume_role(**state_role_request(workspace_id, run_id, phase, settings=settings)))
    except Exception as error:
        msg = f"the state role could not be assumed: {_error_text(error)}"
        raise StateCredentialsFailedError(msg) from error
    _log.info(
        "Vended a run phase its credentials.",
        extra={"event": "runs.credentials.vended", "run_id": run_id, "phase": phase, "workspace_id": workspace_id},
    )
    return provider, state


WORKLOAD_IDENTITY_LIFETIME_SECONDS: Final = 3600
"""How long a workload identity token is valid, HCP's hour. The runner refreshes it with the AWS sessions."""

KMS_SIGNING_ALGORITHM: Final = "RSASSA_PKCS1_V1_5_SHA_256"
"""The KMS algorithm behind RS256."""

KMS_RAW_MESSAGE_LIMIT: Final = 4096
"""The largest message KMS signs raw; a longer signing input is sent as its SHA-256 digest."""

AZURE_DEFAULT_AUDIENCE: Final = "api://AzureADTokenExchange"
"""The audience an Azure federated identity credential expects unless the workspace names another."""

GCP_AUDIENCE_PREFIX: Final = "//iam.googleapis.com/"
"""What a Google workload identity provider's full resource name is prefixed with as an audience."""


def _flag(environment: Mapping[str, str], key: str) -> bool:
    """Whether a workspace variable is set to true, as HCP reads its `TFC_*_PROVIDER_AUTH` flags."""
    return environment.get(key, "").strip().lower() == "true"


def _phase_value(environment: Mapping[str, str], provider: str, suffix: str, phase: Phase) -> str:
    """HCP's per phase override, `TFC_<P>_<PHASE>_<suffix>`, falling back to `TFC_<P>_RUN_<suffix>`."""
    specific = environment.get(f"TFC_{provider}_{phase.upper()}_{suffix}", "").strip()
    return specific or environment.get(f"TFC_{provider}_RUN_{suffix}", "").strip()


def _b64url(data: bytes) -> str:
    """Base64url without padding, as JOSE encodes each part."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _json_part(value: Mapping[str, Any]) -> str:
    """One JOSE header or claims part."""
    return _b64url(json.dumps(value, separators=(",", ":"), sort_keys=True).encode())


def key_id(key_arn: str) -> str:
    """The `kid` a KMS key is published under by the issuer: its key id."""
    return key_arn.rsplit("/", 1)[-1]


def workload_identity_claims(  # noqa: PLR0913
    *,
    issuer: str,
    audience: str,
    workspace_id: str,
    workspace_name: str,
    run_id: str,
    phase: Phase,
    now: int,
) -> dict[str, Any]:
    """The claims of one phase's identity token, named as HCP Terraform names them."""
    return {
        "iss": issuer,
        "sub": f"workspace:{workspace_id}:run_phase:{phase}",
        "aud": audience,
        "iat": now,
        "nbf": now,
        "exp": now + WORKLOAD_IDENTITY_LIFETIME_SECONDS,
        "jti": uuid.uuid4().hex,
        "terraform_workspace_id": workspace_id,
        "terraform_workspace_name": workspace_name,
        "terraform_run_id": run_id,
        "terraform_run_phase": phase,
    }


def _kms(settings: Settings) -> KMSClient:
    """A KMS client as the function's own role. Imported late."""
    return boto3.client("kms", region_name=settings.AWS_REGION_NAME or None)


def sign_token(claims: Mapping[str, Any], *, key_arn: str, kms: KMSClient) -> str:
    """A compact RS256 JWT over `claims`, signed by KMS so the private key never leaves it."""
    header = {"alg": "RS256", "kid": key_id(key_arn), "typ": "JWT"}
    signing_input = f"{_json_part(header)}.{_json_part(claims)}"
    message = signing_input.encode("ascii")
    if len(message) <= KMS_RAW_MESSAGE_LIMIT:
        request = {"Message": message, "MessageType": "RAW"}
    else:
        request = {"Message": hashlib.sha256(message).digest(), "MessageType": "DIGEST"}
    response = kms.sign(KeyId=key_arn, SigningAlgorithm=KMS_SIGNING_ALGORITHM, **request)
    return f"{signing_input}.{_b64url(bytes(response['Signature']))}"


def _requested(environment: Mapping[str, str], phase: Phase) -> dict[str, dict[str, str]]:
    """What each requested cloud needs besides its token, checked before anything is signed.

    Raises:
        WorkloadIdentityMisconfiguredError: A requested cloud lacks its provider or client id.
    """
    wanted: dict[str, dict[str, str]] = {}
    if _flag(environment, "TFC_GCP_PROVIDER_AUTH"):
        provider_name = environment.get("TFC_GCP_WORKLOAD_PROVIDER_NAME", "").strip().strip("/")
        if not provider_name:
            msg = "TFC_GCP_PROVIDER_AUTH is true but TFC_GCP_WORKLOAD_PROVIDER_NAME is not set."
            raise WorkloadIdentityMisconfiguredError(msg)
        provider_audience = f"{GCP_AUDIENCE_PREFIX}{provider_name}"
        wanted["gcp"] = {
            "token_audience": environment.get("TFC_GCP_WORKLOAD_IDENTITY_AUDIENCE", "").strip() or provider_audience,
            "audience": provider_audience,
            "service_account_email": _phase_value(environment, "GCP", "SERVICE_ACCOUNT_EMAIL", phase),
        }
    if _flag(environment, "TFC_AZURE_PROVIDER_AUTH"):
        client_id = _phase_value(environment, "AZURE", "CLIENT_ID", phase)
        if not client_id:
            msg = (
                f"TFC_AZURE_PROVIDER_AUTH is true but neither TFC_AZURE_RUN_CLIENT_ID nor "
                f"TFC_AZURE_{phase.upper()}_CLIENT_ID is set."
            )
            raise WorkloadIdentityMisconfiguredError(msg)
        wanted["azure"] = {
            "token_audience": environment.get("TFC_AZURE_WORKLOAD_IDENTITY_AUDIENCE", "").strip()
            or AZURE_DEFAULT_AUDIENCE,
            "client_id": client_id,
        }
    return wanted


def mint_workload_identity(  # noqa: PLR0913
    *,
    environment: Mapping[str, str],
    workspace_id: str,
    workspace_name: str,
    run_id: str,
    phase: Phase,
    settings: Settings,
    now: int | None = None,
    kms: KMSClient | None = None,
) -> dict[str, dict[str, str]] | None:
    """One phase's Google and Azure identity tokens, for the clouds the workspace asks for.

    None when it asks for neither. Each entry carries the token, its expiry and
    what the runner needs to hand it to the provider: the workload provider
    audience and service account for Google, the client id for Azure. Nothing
    about a token is logged.

    Raises:
        WorkloadIdentityMisconfiguredError: A requested cloud lacks its provider or client id.
        WorkloadIdentityUnavailableError: There is no issuer, or KMS refused to sign.
    """
    wanted = _requested(environment, phase)
    if not wanted:
        return None
    if not settings.OIDC_ISSUER_URL or not settings.OIDC_SIGNING_KEY_ARN:
        msg = "This control plane has no OIDC issuer, so Google and Azure workload identity are unavailable."
        raise WorkloadIdentityUnavailableError(msg)
    issued_at = int(time.time()) if now is None else now
    expiration = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(issued_at + WORKLOAD_IDENTITY_LIFETIME_SECONDS))
    client = kms or _kms(settings)
    minted: dict[str, dict[str, str]] = {}
    for cloud, details in wanted.items():
        claims = workload_identity_claims(
            issuer=settings.OIDC_ISSUER_URL.rstrip("/"),
            audience=details["token_audience"],
            workspace_id=workspace_id,
            workspace_name=workspace_name,
            run_id=run_id,
            phase=phase,
            now=issued_at,
        )
        try:
            token = sign_token(claims, key_arn=settings.OIDC_SIGNING_KEY_ARN, kms=client)
        except Exception as error:
            msg = f"the OIDC signing key could not sign: {_error_text(error)}"
            raise WorkloadIdentityUnavailableError(msg) from error
        entry = {key: value for key, value in details.items() if key != "token_audience"}
        minted[cloud] = {"token": token, "expiration": expiration, **entry}
    _log.info(
        "Minted a run phase its workload identity tokens.",
        extra={
            "event": "runs.workload_identity.minted",
            "run_id": run_id,
            "phase": phase,
            "workspace_id": workspace_id,
            "clouds": sorted(minted),
        },
    )
    return minted


__all__ = [
    "RunRoleAssumeFailedError",
    "StateCredentialsFailedError",
    "VendedCredentials",
    "VendingUnavailableError",
    "WorkloadIdentityMisconfiguredError",
    "WorkloadIdentityUnavailableError",
    "key_id",
    "mint_workload_identity",
    "run_role_request",
    "session_name",
    "session_tags",
    "sign_token",
    "state_role_request",
    "vend",
    "workload_identity_claims",
]

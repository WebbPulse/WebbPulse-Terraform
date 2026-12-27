"""The policy sets one run evaluates, as its runner bundle carries them.

The runner holds no access to the artifacts bucket, so each uploaded bundle travels as
a presigned GET. The URL signs the S3 version the set's upload settled on: the upload
URL signs only the bucket and key, so whoever holds it can overwrite a ready bundle
until it expires, and a read by key alone would evaluate whatever they put there.

A set nothing can be fetched for still travels, with no `source_url` and the reason, so
the runner fails its policies rather than skipping them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, TypedDict

import boto3
from botocore.config import Config

from app.common.composition.settings import Settings, get_settings
from app.common.policies.sets import EffectivePolicySet, ResolvedPolicy, UploadSource, effective_policy_sets

if TYPE_CHECKING:
    from collections.abc import Mapping

    from mypy_boto3_s3.client import S3Client

POLICY_BUNDLE_URL_TTL: Final = 900
"""How long a bundle's download URL lives, in seconds. The runner spends it before the plan
starts, once it has fetched the configuration and installed the engine."""

NO_USABLE_VERSION: Final = "the set has no usable uploaded version, so upload a new one"
REPOSITORY_NOT_SUPPORTED: Final = "sets read from a repository cannot be evaluated yet"


class BundlePolicySet(TypedDict):
    """One policy set as the runner reads it from its bundle.

    Attributes:
        policy_set_id: The set's id.
        name: The set's name.
        overridable: Whether a failed mandatory policy can be overridden.
        policies: Each policy with its resolved enforcement level.
        policies_path: The directory within the bundle holding the policies, empty for its root.
        policy_tool_version: The OPA version the set asks for, empty for the runner's own.
        source_url: The presigned GET of the pinned bundle version, or `None` when there is none to fetch.
        unavailable_reason: Why there is no `source_url`, empty when there is one.
    """

    policy_set_id: str
    name: str
    overridable: bool
    policies: list[ResolvedPolicy]
    policies_path: str
    policy_tool_version: str
    source_url: str | None
    unavailable_reason: str


def _presigner(settings: Settings) -> S3Client:
    """An S3 client that signs with SigV4, since `presigned_get` cannot sign a `VersionId`."""
    return boto3.client(
        "s3",
        region_name=settings.AWS_REGION_NAME or None,
        endpoint_url=settings.s3_endpoint_url,
        config=Config(signature_version="s3v4"),
    )


def _bundle_url(source: UploadSource, *, client: S3Client) -> str:
    """A GET URL for exactly the S3 version the upload settled on."""
    return client.generate_presigned_url(
        ClientMethod="get_object",
        Params={"Bucket": source["bucket"], "Key": source["key"], "VersionId": source["object_version_id"]},
        ExpiresIn=POLICY_BUNDLE_URL_TTL,
        HttpMethod="GET",
    )


def _bundle_entry(entry: EffectivePolicySet, *, client: S3Client) -> BundlePolicySet:
    """One effective set with its source turned into a URL, or the reason it has none."""
    source = entry["source"]
    source_url: str | None = None
    reason = ""
    if source is None:
        reason = NO_USABLE_VERSION
    elif source["type"] == "vcs":
        reason = REPOSITORY_NOT_SUPPORTED
    else:
        source_url = _bundle_url(source, client=client)
    return {
        "policy_set_id": entry["policy_set_id"],
        "name": entry["name"],
        "overridable": entry["overridable"],
        "policies": entry["policies"],
        "policies_path": entry["policies_path"],
        "policy_tool_version": entry["policy_tool_version"],
        "source_url": source_url,
        "unavailable_reason": reason,
    }


def bundle_policy_sets(
    workspace: Mapping[str, object], *, phase: str, settings: Settings | None = None
) -> list[BundlePolicySet]:
    """The `policy_sets` field of a run's bundle.

    Args:
        workspace: The stored workspace row.
        phase: The phase the bundle is for. Only a plan is evaluated.
        settings: The settings to read with, the process's when omitted.

    Returns:
        Every set reaching the workspace. Empty for an apply and when no set is
        attached, which is how the runner knows to evaluate nothing.
    """
    if phase != "plan":
        return []
    resolved = settings or get_settings()
    effective = effective_policy_sets(workspace, settings=resolved)
    if not effective:
        return []
    client = _presigner(resolved)
    return [_bundle_entry(entry, client=client) for entry in effective]


__all__ = [
    "NO_USABLE_VERSION",
    "POLICY_BUNDLE_URL_TTL",
    "REPOSITORY_NOT_SUPPORTED",
    "BundlePolicySet",
    "bundle_policy_sets",
]

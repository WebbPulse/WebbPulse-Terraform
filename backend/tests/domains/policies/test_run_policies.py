"""What a run's bundle carries for the policy sets reaching its workspace."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import boto3
import pytest

from app.common.db import repositories
from app.common.policies.run_policies import NO_USABLE_VERSION, REPOSITORY_NOT_SUPPORTED, bundle_policy_sets
from app.common.policies.sets import bundle_key, find_version_row, version_key
from tests.conftest import ARTIFACTS_BUCKET, REGION
from tests.domains.policies.test_effective_policy_sets import _attach, _set, _upload, _workspace_row

if TYPE_CHECKING:
    from app.common.policies.run_policies import BundlePolicySet

API = "/api/v2"


def _signed_version(entry: BundlePolicySet) -> str:
    """The S3 version id a set's download URL signs."""
    assert entry["source_url"] is not None
    (version,) = parse_qs(urlparse(entry["source_url"]).query)["versionId"]
    return version


def _read_signed(entry: BundlePolicySet) -> bytes:
    """The object a set's download URL names, read as S3 resolves its key and version."""
    assert entry["source_url"] is not None
    key = urlparse(entry["source_url"]).path.removeprefix(f"/{ARTIFACTS_BUCKET}").lstrip("/")
    found = boto3.client("s3", region_name=REGION).get_object(
        Bucket=ARTIFACTS_BUCKET, Key=key, VersionId=_signed_version(entry)
    )
    return found["Body"].read()


@pytest.fixture
def attached(auth_client, workspace) -> dict[str, Any]:
    """A set with one policy and a ready bundle, attached to the workspace."""
    policies = [{"name": "deny", "query": "data.terraform.deny", "enforcement-level": "mandatory"}]
    policy_set_id = _set(auth_client, "guard", policies=policies, **{"policies-path": "opa"})
    _attach(auth_client, policy_set_id, "workspaces", workspace["workspace_id"])
    return {
        "row": _workspace_row(workspace["workspace_id"]),
        "policy_set_id": policy_set_id,
        "version_id": _upload(auth_client, policy_set_id),
    }


def test_nothing_attached_adds_nothing(workspace):
    """A run with no attached set gets an empty field, so its runner evaluates nothing."""
    assert bundle_policy_sets(_workspace_row(workspace["workspace_id"]), phase="plan") == []


def test_an_apply_evaluates_nothing(attached):
    """The plan was already judged, so the apply's bundle carries no set."""
    assert bundle_policy_sets(attached["row"], phase="apply") == []


def test_a_ready_set_travels_with_a_url_for_its_settled_version(attached):
    """The runner gets the resolved policies and a URL that signs the recorded S3 version."""
    (entry,) = bundle_policy_sets(attached["row"], phase="plan")
    assert entry["policy_set_id"] == attached["policy_set_id"]
    assert entry["policies"] == [
        {"name": "deny", "query": "data.terraform.deny", "enforcement_level": "hard-mandatory"}
    ]
    assert entry["policies_path"] == "opa"
    assert entry["unavailable_reason"] == ""
    assert _signed_version(entry) == find_version_row(attached["version_id"])["object_version_id"]


def test_a_put_after_ready_does_not_change_what_a_run_reads(auth_client, attached):
    """The upload URL outlives settling, so an overwrite through it must never reach a run."""
    (before,) = bundle_policy_sets(attached["row"], phase="plan")
    boto3.client("s3", region_name=REGION).put_object(
        Bucket=ARTIFACTS_BUCKET,
        Key=bundle_key(attached["policy_set_id"], attached["version_id"]),
        Body=b"overwritten",
    )
    status = auth_client.get(f"{API}/policy-set-versions/{attached['version_id']}")
    assert status.json()["data"]["attributes"]["status"] == "ready"
    (after,) = bundle_policy_sets(attached["row"], phase="plan")
    assert _signed_version(after) == _signed_version(before)
    assert _read_signed(after) == b"bundle"


def test_a_set_without_a_pinned_version_travels_with_the_reason(attached):
    """A version ready before S3 versions were recorded is not fetched, and says what to do."""
    repositories.policy_sets().update_attributes(
        version_key(attached["policy_set_id"], attached["version_id"]), set_values={"object_version_id": ""}
    )
    (entry,) = bundle_policy_sets(attached["row"], phase="plan")
    assert entry["source_url"] is None
    assert entry["unavailable_reason"] == NO_USABLE_VERSION


def test_a_repository_set_travels_with_the_reason(auth_client, workspace):
    """Repository sets are not fetched yet, so they reach the runner as unavailable rather than missing."""
    policy_set_id = _set(auth_client, "from-git", **{"vcs-repo": {"identifier": "WebbPulse/policies"}})
    _attach(auth_client, policy_set_id, "workspaces", workspace["workspace_id"])
    (entry,) = bundle_policy_sets(_workspace_row(workspace["workspace_id"]), phase="plan")
    assert entry["source_url"] is None
    assert entry["unavailable_reason"] == REPOSITORY_NOT_SUPPORTED


def test_an_object_the_bucket_did_not_version_stays_pending(auth_client):
    """Without a version id there is nothing to pin, so the upload never becomes ready."""
    client = boto3.client("s3", region_name=REGION)
    client.put_bucket_versioning(Bucket=ARTIFACTS_BUCKET, VersioningConfiguration={"Status": "Suspended"})
    policy_set_id = _set(auth_client, "unversioned")
    version_id = auth_client.post(f"{API}/policy-sets/{policy_set_id}/versions").json()["data"]["id"]
    client.put_object(Bucket=ARTIFACTS_BUCKET, Key=bundle_key(policy_set_id, version_id), Body=b"bundle")
    read = auth_client.get(f"{API}/policy-set-versions/{version_id}").json()["data"]["attributes"]
    assert read["status"] == "pending"

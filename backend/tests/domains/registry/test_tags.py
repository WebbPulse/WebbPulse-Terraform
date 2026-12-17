"""The tag consumer: a semantic version tag publishing the tagged commit of each connected module."""

from __future__ import annotations

import io
import json
import logging
import tarfile

import boto3
import pytest

from app.common.composition import settings as settings_module
from app.common.db import repositories
from app.common.github import loader
from app.common.github.archive import TarballUnavailableError
from app.common.github.webhooks import MalformedDeliveryError
from app.domains.registry import service
from app.domains.registry.consumers import dispatch, tags
from tests.domains.registry.conftest import BRANCH_HEAD, REPO, REPOSITORY_ID, SHA, github_tarball, tag_record

ADDRESS = "WebbPulse/example/aws"


def _row(settings, version: str) -> dict:
    """The stored version row."""
    key = {"pk": service.module_pk("WebbPulse", "example", "aws"), "sk": service.version_sk(version)}
    return repositories.registry(settings).get(key) or {}


def _refusals(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The structured refusals the consumer logged."""
    return [record for record in caplog.records if getattr(record, "event", "") == tags.REFUSED_EVENT]


def _members(settings, version: str) -> list[str]:
    """The names inside the stored module tarball."""
    body = boto3.client("s3", region_name="us-west-2").get_object(
        Bucket=settings.ARTIFACTS_BUCKET, Key=service.module_key("WebbPulse", "example", "aws", version)
    )["Body"]
    with tarfile.open(fileobj=io.BytesIO(body.read()), mode="r:gz") as archive:
        return sorted(archive.getnames())


@pytest.mark.usefixtures("module")
def test_a_tag_publishes_the_module_at_its_root(publish, github, settings):
    """GitHub's top directory is stripped, so Terraform finds the root module."""
    assert publish("1.2.3") == {ADDRESS: "published"}

    row = _row(settings, "1.2.3")
    assert row["status"] == "published"
    assert row["sha"] == SHA
    assert row["tag"] == "v1.2.3"
    assert row["error"] is None
    assert _members(settings, "1.2.3") == ["main.tf", "modules/child/main.tf"]
    assert any(f"/tarball/{SHA}" in request.url.path for request in github.requests)


@pytest.mark.usefixtures("module")
def test_a_bare_version_tag_publishes_nothing(publish, github, settings, caplog):
    """`2.99.0` sits outside the protected `v` namespace, so it is refused and logged."""
    caplog.set_level(logging.WARNING, logger=tags.__name__)

    assert publish("2.99.0", prefix="") == {}

    assert _row(settings, "2.99.0") == {}
    assert github.tarball_fetches() == 0
    [refusal] = _refusals(caplog)
    assert getattr(refusal, "reason", "") == "unprefixed_tag"
    assert getattr(refusal, "tag", "") == "2.99.0"


@pytest.mark.usefixtures("module")
@pytest.mark.parametrize("comparison", ["ahead", "diverged"])
def test_a_tag_on_a_commit_off_the_default_branch_publishes_nothing(publish, github, settings, caplog, comparison):
    """A `v` tag pushed on an unmerged commit is refused before anything is claimed or fetched."""
    caplog.set_level(logging.WARNING, logger=tags.__name__)
    github.comparison = comparison

    assert publish("2.99.0") == {}

    assert _row(settings, "2.99.0") == {}
    assert github.tarball_fetches() == 0
    [refusal] = _refusals(caplog)
    assert getattr(refusal, "reason", "") == "not_on_default_branch"
    assert getattr(refusal, "comparison", "") == comparison
    assert getattr(refusal, "default_branch", "") == "main"


@pytest.mark.usefixtures("module")
@pytest.mark.parametrize("comparison", ["behind", "identical"])
def test_a_tag_on_the_default_branch_publishes(publish, github, settings, comparison):
    """The commit is compared against the default branch, and one on it publishes."""
    github.comparison = comparison

    assert publish("1.2.3") == {ADDRESS: "published"}

    assert github.comparisons() == [f"{BRANCH_HEAD}...{SHA}"]
    assert _row(settings, "1.2.3")["status"] == "published"


@pytest.mark.usefixtures("module")
def test_the_default_branch_is_compared_by_its_resolved_head(publish, github):
    """The base is the sha `refs/heads/main` resolves to, never the bare name a tag could shadow."""
    publish("1.2.3")

    assert github.paths("/commits/") == [f"/repos/{REPO}/commits/refs/heads/main"]
    assert github.comparisons() == [f"{BRANCH_HEAD}...{SHA}"]
    assert not any(spec.startswith("main") for spec in github.comparisons())


@pytest.mark.usefixtures("module")
def test_the_listed_repository_name_is_used_for_every_call(publish, github, settings):
    """A message naming the repository by a stale name still reads the one its id lists as."""
    renamed = "WebbPulse/terraform-aws-renamed"
    github.repositories = [{"id": REPOSITORY_ID, "full_name": renamed, "default_branch": "trunk"}]

    assert publish("1.2.3") == {ADDRESS: "published"}

    assert github.paths("/commits/") == [f"/repos/{renamed}/commits/refs/heads/trunk"]
    assert github.paths("/compare/") == [f"/repos/{renamed}/compare/{BRANCH_HEAD}...{SHA}"]
    assert github.paths("/tarball/") == [f"/repos/{renamed}/tarball/{SHA}"]
    assert _row(settings, "1.2.3")["status"] == "published"


@pytest.mark.usefixtures("module")
def test_the_tarball_is_fetched_at_the_compared_commit(publish, github):
    """The archive read is the commit the guard placed on the default branch."""
    other = "a" * 40

    publish("1.2.3", sha=other)

    [compared] = github.comparisons()
    [tarball] = github.paths("/tarball/")
    assert compared.split("...", 1)[1] == other
    assert tarball.rsplit("/", 1)[1] == other


@pytest.mark.usefixtures("module")
@pytest.mark.parametrize("comparison", ["", "unknown"])
def test_an_unrecognised_comparison_publishes_nothing(publish, github, settings, caplog, comparison):
    """Only a status known to place the commit on the default branch publishes."""
    caplog.set_level(logging.WARNING, logger=tags.__name__)
    github.comparison = comparison

    assert publish("1.2.3") == {}

    assert _row(settings, "1.2.3") == {}
    assert github.tarball_fetches() == 0
    [refusal] = _refusals(caplog)
    assert getattr(refusal, "reason", "") == tags.NOT_ON_DEFAULT_BRANCH


@pytest.mark.usefixtures("module")
@pytest.mark.parametrize("status", [404, 422])
def test_a_commit_github_does_not_know_is_refused_and_acknowledged(publish, github, settings, caplog, status):
    """A missing commit cannot appear on a retry, so it is refused rather than raised."""
    caplog.set_level(logging.WARNING, logger=tags.__name__)
    github.compare_status = status

    assert publish("1.2.3") == {}

    assert _row(settings, "1.2.3") == {}
    assert github.tarball_fetches() == 0
    [refusal] = _refusals(caplog)
    assert getattr(refusal, "reason", "") == tags.COMMIT_UNKNOWN
    assert getattr(refusal, "default_branch_sha", "") == BRANCH_HEAD


@pytest.mark.usefixtures("module")
@pytest.mark.parametrize(
    ("status", "headers"),
    [(429, {"retry-after": "1"}), (403, {"x-ratelimit-remaining": "0"}), (403, {"retry-after": "1"})],
)
def test_a_rate_limited_comparison_raises_for_a_retry(publish, github, settings, status, headers):
    """A rate limit says nothing about the commit, so the guard fails closed."""
    github.compare_status = status
    github.compare_headers = headers

    with pytest.raises(tags.AncestryUnavailableError):
        publish("1.2.3")

    assert _row(settings, "1.2.3") == {}
    assert github.tarball_fetches() == 0


@pytest.mark.usefixtures("module")
def test_a_forbidden_comparison_raises_for_a_retry(publish, github, settings):
    """A 403 that is not a rate limit is not taken as an unknown commit."""
    github.compare_status = 403

    with pytest.raises(tags.AncestryUnavailableError):
        publish("1.2.3")

    assert _row(settings, "1.2.3") == {}


@pytest.mark.usefixtures("module")
@pytest.mark.parametrize("status", [403, 404, 502])
def test_a_failed_installation_listing_raises_for_a_retry(publish, github, settings, status):
    """Without the listing there is no default branch to compare against, so nothing publishes."""
    github.listing_status = status

    with pytest.raises(tags.AncestryUnavailableError):
        publish("1.2.3")

    assert _row(settings, "1.2.3") == {}
    assert github.comparisons() == []
    assert github.tarball_fetches() == 0


@pytest.mark.usefixtures("module")
def test_github_refusing_the_comparison_raises_for_a_retry(publish, github, settings):
    """Unable to place the commit, the consumer publishes nothing and leaves the message on the queue."""
    github.compare_status = 500

    with pytest.raises(tags.AncestryUnavailableError):
        publish("1.2.3")

    assert _row(settings, "1.2.3") == {}
    assert github.tarball_fetches() == 0


@pytest.mark.usefixtures("module")
def test_a_repository_the_installation_no_longer_lists_publishes_nothing(publish, github, settings, caplog):
    """With no default branch to compare against, the tag is refused."""
    caplog.set_level(logging.WARNING, logger=tags.__name__)
    github.repositories = []

    assert publish("1.2.3") == {}

    assert _row(settings, "1.2.3") == {}
    assert getattr(_refusals(caplog)[0], "reason", "") == "not_on_default_branch"


@pytest.mark.usefixtures("module")
def test_a_redelivery_changes_nothing(publish, github, settings):
    """A published version is immutable, so the second delivery fetches nothing."""
    publish("1.2.3")
    published_at = _row(settings, "1.2.3")["published_at"]

    assert publish("1.2.3", delivery="d-2") == {ADDRESS: tags.SKIPPED}
    assert publish("1.2.3", sha="f" * 40, delivery="d-3") == {ADDRESS: tags.SKIPPED}
    assert github.tarball_fetches() == 1
    assert _row(settings, "1.2.3")["published_at"] == published_at
    assert _row(settings, "1.2.3")["sha"] == SHA


def test_an_unconnected_repository_publishes_nothing(github, publish):
    """A tag on a repository no module is connected to is acknowledged."""
    assert publish("1.2.3") == {}
    assert github.tarball_fetches() == 0


@pytest.mark.usefixtures("module")
def test_a_repository_with_no_root_terraform_fails_the_version(publish, github, settings):
    """The failure is recorded rather than retried, since the commit cannot change."""
    github.archive = github_tarball({"README.md": "hello", "modules/child/main.tf": ""})

    assert publish("1.2.3") == {ADDRESS: "failed"}

    row = _row(settings, "1.2.3")
    assert row["status"] == "failed"
    assert "no .tf file" in row["error"]


@pytest.mark.usefixtures("module")
def test_an_archive_escaping_its_root_fails_the_version(publish, github, settings):
    """A member naming `..` never reaches the bucket."""

    def escape(archive: tarfile.TarFile) -> None:
        """Add a member climbing out of the module."""
        info = tarfile.TarInfo("WebbPulse-terraform-aws-example-ddddddd/../evil.tf")
        archive.addfile(info, io.BytesIO(b""))

    github.archive = github_tarball(extra=escape)

    assert publish("1.2.3") == {ADDRESS: "failed"}
    assert "escapes" in _row(settings, "1.2.3")["error"]


@pytest.mark.usefixtures("module", "settings")
def test_a_garbled_archive_fails_the_version(publish, github):
    """Bytes that are not a gzipped tar are rejected."""
    github.archive = b"not a tarball"

    assert publish("1.2.3") == {ADDRESS: "failed"}


@pytest.mark.usefixtures("module")
def test_links_state_and_git_are_left_out(publish, github, settings):
    """Only regular files and directories of the module are served."""

    def extras(archive: tarfile.TarFile) -> None:
        """Add a symlink, a state file and a .git directory."""
        link = tarfile.TarInfo("WebbPulse-terraform-aws-example-ddddddd/link.tf")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        archive.addfile(link)
        for name in ("terraform.tfstate", "terraform.tfstate.backup", ".git/config", ".terraform/x"):
            info = tarfile.TarInfo(f"WebbPulse-terraform-aws-example-ddddddd/{name}")
            archive.addfile(info, io.BytesIO(b""))

    github.archive = github_tarball({"main.tf": ""}, extra=extras)

    assert publish("1.2.3") == {ADDRESS: "published"}
    assert _members(settings, "1.2.3") == ["main.tf"]


@pytest.mark.usefixtures("module")
def test_a_failed_version_can_be_tagged_again(publish, github, settings):
    """Retagging a fixed commit replaces a failure."""
    github.archive = github_tarball({"README.md": ""})
    publish("1.2.3")
    github.archive = github_tarball()

    assert publish("1.2.3", sha="f" * 40, delivery="d-2") == {ADDRESS: "published"}
    assert _row(settings, "1.2.3")["sha"] == "f" * 40


@pytest.mark.usefixtures("module")
def test_github_refusing_the_archive_raises_for_a_retry(publish, github, settings):
    """A transient fault leaves the version pending and the message on the queue."""
    github.redirect = "https://evil.example.com/archive.tar.gz"

    with pytest.raises(TarballUnavailableError):
        publish("1.2.3")
    assert _row(settings, "1.2.3")["status"] == "pending"

    github.redirect = "https://codeload.github.com/x"
    assert publish("1.2.3") == {ADDRESS: "published"}


@pytest.mark.usefixtures("github")
def test_every_connected_module_publishes(auth_client, publish):
    """Two modules on one repository each get the version."""
    for body in (
        {"vcs_repo": "WebbPulse/terraform-aws-example"},
        {"vcs_repo": "WebbPulse/terraform-aws-example", "name": "other", "provider": "null"},
    ):
        assert auth_client.post("/api/v1/registry/modules", json=body).status_code == 201

    assert publish("1.0.0") == {ADDRESS: "published", "WebbPulse/other/null": "published"}


@pytest.mark.usefixtures("module")
def test_no_app_publishes_nothing(publish, monkeypatch):
    """A module connected before the App went away is left alone."""

    monkeypatch.delenv("GITHUB_APP_ID")
    settings_module.reset_settings_cache()
    loader.invalidate()

    assert publish("1.2.3") == {}


@pytest.mark.usefixtures("module", "github")
def test_dispatch_routes_the_tag_message(settings):
    """The consumer route hands a `module_tag` body to the tag consumer."""
    dispatch.route_record(tag_record("3.0.0"), settings=settings)
    assert _row(settings, "3.0.0")["status"] == "published"


def test_dispatch_refuses_an_unknown_kind(settings):
    """The retired upload message parks on the dead letter queue."""
    with pytest.raises(dispatch.UnknownRecordKindError):
        dispatch.route_record({"body": json.dumps({"kind": "module_ingested"})}, settings=settings)


def test_a_message_of_another_kind_is_malformed(settings):
    """Anything but a tag message is refused."""
    with pytest.raises(MalformedDeliveryError):
        tags.handle_record({"body": json.dumps({"kind": "module_ingested"})}, settings=settings)

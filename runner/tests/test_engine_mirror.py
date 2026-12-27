"""The S3 engine release mirror that keeps a pinned version installable while its upstream is down."""

from __future__ import annotations

import dataclasses
import platform
from pathlib import Path
from typing import TYPE_CHECKING

import boto3
import httpx
import pytest

from app import install
from app.engine_mirror import EngineMirror
from app.install import InstallError
from app.main import run
from tests.conftest import (
    ApiRecorder,
    ReleaseSigner,
    bundle_payload,
    engine_release,
    make_clients,
    make_env,
    make_signer,
    make_transport,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from mypy_boto3_s3.client import S3Client
else:
    S3Client = object

BUCKET = "webbpulse-terraform-test-provider-mirror"
VERSION = "1.14.8"
URLS = install.release_urls("terraform", VERSION, install.ARCHITECTURES[platform.machine().lower()])


@pytest.fixture
def s3(aws: None) -> S3Client:  # noqa: ARG001
    """A moto S3 client with the mirror bucket created.

    Args:
        aws: The moto backed AWS environment.

    Returns:
        The client.
    """
    client = boto3.client("s3", region_name="us-west-2")  # pyright: ignore[reportUnknownMemberType]
    client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
    return client


def serving(releases: dict[str, bytes], requested: list[str]) -> httpx.Client:
    """An HTTP client serving release files by URL and recording every request.

    Args:
        releases: The files served, keyed by URL.
        requested: Where each requested URL is appended.

    Returns:
        The client.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve one release file.

        Args:
            request: The request.

        Returns:
            The file, or a 404.
        """
        requested.append(str(request.url))
        served = releases.get(str(request.url))
        return httpx.Response(404) if served is None else httpx.Response(200, content=served)

    return httpx.Client(transport=httpx.MockTransport(handler))


def unreachable(requested: list[str]) -> httpx.Client:
    """An HTTP client for which every upstream fails to connect.

    Args:
        requested: Where each requested URL is appended.

    Returns:
        The client.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail to connect.

        Args:
            request: The request.

        Raises:
            httpx.ConnectError: Always.
        """
        requested.append(str(request.url))
        msg = "upstream unreachable"
        raise httpx.ConnectError(msg, request=request)

    return httpx.Client(transport=httpx.MockTransport(handler))


def kept_keys(s3: S3Client) -> set[str]:
    """Every key in the mirror bucket.

    Args:
        s3: The S3 client.

    Returns:
        The keys.
    """
    return {item.get("Key", "") for item in s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])}


def archive_key(releases: dict[str, bytes]) -> str:
    """The key the test release's archive is kept under.

    Args:
        releases: The release's files, keyed by URL.

    Returns:
        The object key.
    """
    digest = install.expected_sum(releases[URLS.sums].decode(), URLS.archive_name)
    return EngineMirror.archive_key("terraform", VERSION, digest, URLS.archive_name)


def test_a_miss_downloads_the_release_and_keeps_it(s3: S3Client, tmp_path: Path, release_signer: ReleaseSigner) -> None:
    """A release the bucket lacks comes from upstream and is kept under its signed SHA256."""
    releases = engine_release("terraform", VERSION, b"terraform binary", release_signer)
    requested: list[str] = []
    logged: list[str] = []
    mirror = EngineMirror(s3, BUCKET, logged.append)

    binary = install.install(
        "terraform", VERSION, tmp_path, serving(releases, requested), store=mirror, log=logged.append
    )

    assert Path(binary).read_bytes() == b"terraform binary"
    assert set(requested) == {URLS.sums, URLS.signature, URLS.archive}
    assert kept_keys(s3) == {
        archive_key(releases),
        EngineMirror.file_key("terraform", VERSION, URLS.sums),
        EngineMirror.file_key("terraform", VERSION, URLS.signature),
    }
    assert f"engine mirror kept terraform {VERSION}" in logged


def test_a_hit_installs_with_the_upstream_unreachable(
    s3: S3Client, tmp_path: Path, release_signer: ReleaseSigner
) -> None:
    """Once kept, a release installs and verifies without a single upstream request."""
    releases = engine_release("terraform", VERSION, b"terraform binary", release_signer)
    mirror = EngineMirror(s3, BUCKET, lambda _: None)
    install.install("terraform", VERSION, tmp_path / "first", serving(releases, []), store=mirror)
    requested: list[str] = []
    logged: list[str] = []

    binary = install.install(
        "terraform", VERSION, tmp_path / "second", unreachable(requested), store=mirror, log=logged.append
    )

    assert Path(binary).read_bytes() == b"terraform binary"
    assert requested == []
    assert f"engine mirror restored terraform {VERSION}" in logged


def test_a_kept_archive_that_fails_its_checksum_is_discarded_for_upstream(
    s3: S3Client, tmp_path: Path, release_signer: ReleaseSigner
) -> None:
    """A tampered archive in the bucket never runs; the release is downloaded and kept again."""
    releases = engine_release("terraform", VERSION, b"terraform binary", release_signer)
    mirror = EngineMirror(s3, BUCKET, lambda _: None)
    install.install("terraform", VERSION, tmp_path / "first", serving(releases, []), store=mirror)
    s3.put_object(Bucket=BUCKET, Key=archive_key(releases), Body=b"tampered")
    requested: list[str] = []
    logged: list[str] = []

    binary = install.install(
        "terraform", VERSION, tmp_path / "second", serving(releases, requested), store=mirror, log=logged.append
    )

    assert Path(binary).read_bytes() == b"terraform binary"
    assert URLS.archive in requested
    assert any(line.startswith(f"engine mirror discarded terraform {VERSION}") for line in logged)
    assert s3.get_object(Bucket=BUCKET, Key=archive_key(releases))["Body"].read() == releases[URLS.archive]


def test_a_kept_archive_that_fails_its_checksum_fails_the_install_while_upstream_is_down(
    s3: S3Client, tmp_path: Path, release_signer: ReleaseSigner
) -> None:
    """With the bucket's copy tampered and upstream down, the install fails rather than run it."""
    releases = engine_release("terraform", VERSION, b"terraform binary", release_signer)
    mirror = EngineMirror(s3, BUCKET, lambda _: None)
    install.install("terraform", VERSION, tmp_path / "first", serving(releases, []), store=mirror)
    s3.put_object(Bucket=BUCKET, Key=archive_key(releases), Body=b"tampered")

    with pytest.raises(InstallError, match="failed: ConnectError"):
        install.install("terraform", VERSION, tmp_path / "second", unreachable([]), store=mirror)
    assert not (tmp_path / "second" / "terraform" / VERSION / "terraform").exists()


def test_kept_checksums_signed_by_another_key_are_discarded(
    s3: S3Client, tmp_path: Path, release_signer: ReleaseSigner
) -> None:
    """A SUMS file and archive that agree in the bucket still never run unless the pinned key signed them."""
    impostor = make_signer(tmp_path / "impostor")
    forged = engine_release("terraform", VERSION, b"forged binary", impostor)
    mirror = EngineMirror(s3, BUCKET, lambda _: None)
    mirror.keep(
        "terraform",
        VERSION,
        URLS,
        install.ReleaseFiles(forged[URLS.sums], forged[URLS.signature], forged[URLS.archive]),
    )
    releases = engine_release("terraform", VERSION, b"terraform binary", release_signer)
    logged: list[str] = []

    binary = install.install(
        "terraform", VERSION, tmp_path / "work", serving(releases, []), store=mirror, log=logged.append
    )

    assert Path(binary).read_bytes() == b"terraform binary"
    assert any("not signed by the pinned release key" in line for line in logged)


@pytest.mark.usefixtures("tmp_path")
def test_a_partly_kept_release_is_a_miss(s3: S3Client, release_signer: ReleaseSigner) -> None:
    """An archive kept without its SUMS file is not restored."""
    releases = engine_release("terraform", VERSION, b"terraform binary", release_signer)
    s3.put_object(Bucket=BUCKET, Key=archive_key(releases), Body=releases[URLS.archive])
    mirror = EngineMirror(s3, BUCKET, lambda _: None)

    assert mirror.load("terraform", VERSION, URLS) is None


@pytest.mark.usefixtures("aws")
def test_an_unreadable_bucket_leaves_the_install_to_upstream(tmp_path: Path, release_signer: ReleaseSigner) -> None:
    """A mirror whose bucket refuses every call is skipped and the release still installs."""
    releases = engine_release("terraform", VERSION, b"terraform binary", release_signer)
    logged: list[str] = []
    mirror = EngineMirror(boto3.client("s3", region_name="us-west-2"), "absent-bucket", logged.append)  # pyright: ignore[reportUnknownMemberType]

    binary = install.install("terraform", VERSION, tmp_path, serving(releases, []), store=mirror, log=logged.append)

    assert Path(binary).read_bytes() == b"terraform binary"
    assert f"engine mirror skipped terraform {VERSION}: NoSuchBucket" in logged
    assert f"engine mirror did not keep terraform {VERSION}: NoSuchBucket" in logged


def test_a_run_installs_a_kept_pin_with_releases_unreachable(  # noqa: PLR0917, PLR0913
    s3: S3Client,
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    release_signer: ReleaseSigner,
) -> None:
    """A run with the mirror bucket set installs a non-baked pin from it when upstream cannot be reached."""
    fake_engine()
    release_directory = fake_engine(version=VERSION, directory=tmp_path / "release")
    releases = engine_release("terraform", VERSION, (release_directory / "terraform").read_bytes(), release_signer)
    mirror = EngineMirror(s3, BUCKET, lambda _: None)
    mirror.keep(
        "terraform",
        VERSION,
        URLS,
        install.ReleaseFiles(releases[URLS.sums], releases[URLS.signature], releases[URLS.archive]),
    )
    recorder = ApiRecorder()
    inner = make_transport(bundle_payload(run_role_arn, engine_version=VERSION), config_tarball, recorder)

    def handler(request: httpx.Request) -> httpx.Response:
        """Refuse every release host and serve the rest of the run.

        Args:
            request: The request.

        Returns:
            The run's response.

        Raises:
            httpx.ConnectError: For a release host.
        """
        if request.url.host in ("releases.hashicorp.com", "github.com"):
            msg = "upstream unreachable"
            raise httpx.ConnectError(msg, request=request)
        return inner.handle_request(request)

    env = make_env("plan").model_copy(update={"provider_mirror_bucket": BUCKET})
    clients = dataclasses.replace(make_clients(httpx.MockTransport(handler)), s3=s3)

    assert run(env, clients, tmp_path / "work") == 0
    log = recorder.uploads["/runs/plan.log"].decode()
    assert f"engine mirror restored terraform {VERSION}" in log
    assert f"using terraform {VERSION}" in log

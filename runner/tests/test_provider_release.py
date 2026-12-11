"""Fetching locked providers from their release downloads, and seeding the mirror with them."""

from __future__ import annotations

import hashlib
import io
import zipfile
from typing import TYPE_CHECKING

import boto3
import httpx
import pytest

from app.provider_mirror import LockedProvider, ProviderMirror, parse_lock_file
from app.provider_release import ReleaseError, ReleaseSource, release_for
from app.provider_seed import merge
from tests.conftest import ReleaseSigner, make_signer
from tests.test_provider_mirror import expected_hash, lock_file

if TYPE_CHECKING:
    from pathlib import Path

    from mypy_boto3_s3.client import S3Client
else:
    S3Client = object

BUCKET = "webbpulse-terraform-test-provider-mirror"
TARGET = "linux_arm64"
FILES: dict[str, str] = {"terraform-provider-azuread_v3.9.0_x5": "provider binary", "LICENSE.txt": "license text"}
PACKAGE = expected_hash(FILES)
HASHICORP = "registry.terraform.io/hashicorp/azuread"
PARTNER = "registry.terraform.io/integrations/github"
VERSION = "3.9.0"


def zipped(files: dict[str, str]) -> bytes:
    """A provider archive as the publishers release it.

    Args:
        files: Each file's name and contents.

    Returns:
        The zip bytes.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, content in files.items():
            bundle.writestr(name, content)
    return buffer.getvalue()


ARCHIVE = zipped(FILES)
ARCHIVE_SUM = hashlib.sha256(ARCHIVE).hexdigest()


def locked(
    address: str, *, archives: tuple[str, ...] = (ARCHIVE_SUM,), hashes: tuple[str, ...] = (PACKAGE,)
) -> LockedProvider:
    """A locked provider trusting the test archive by default.

    Args:
        address: The provider source address.
        archives: The `zh:` digests the lock records.
        hashes: The `h1:` hashes the lock records.

    Returns:
        The locked provider.
    """
    return LockedProvider(address, VERSION, hashes, archives)


def releases(signer: ReleaseSigner, *, archive: bytes = ARCHIVE, listed: bytes = ARCHIVE) -> httpx.MockTransport:
    """Release downloads for the HashiCorp and partner test providers.

    Args:
        signer: The key that signs the HashiCorp SHA256SUMS.
        archive: The archive both hosts serve.
        listed: The archive whose digest the SHA256SUMS lists.

    Returns:
        A transport answering the release URLs and 404 for anything else.
    """
    hashicorp = release_for(locked(HASHICORP), TARGET)
    partner = release_for(locked(PARTNER), TARGET)
    sums = f"{hashlib.sha256(listed).hexdigest()}  {hashicorp.archive_name}\n".encode()
    files: dict[str, bytes] = {
        hashicorp.archive: archive,
        hashicorp.sums: sums,
        str(hashicorp.signature): signer.sign(sums),
        partner.archive: archive,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve a release file, or 404."""
        body = files.get(str(request.url))
        return httpx.Response(404) if body is None else httpx.Response(200, content=body)

    return httpx.MockTransport(handler)


@pytest.fixture
def s3(aws: None) -> S3Client:  # noqa: ARG001
    """A moto S3 client with the mirror bucket created."""
    client = boto3.client("s3", region_name="us-west-2")  # pyright: ignore[reportUnknownMemberType]
    client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
    return client


def test_release_for_names_hashicorp_releases_and_partner_github_releases() -> None:
    """HashiCorp packages come from releases.hashicorp.com with a signature, others from GitHub without one."""
    hashicorp = release_for(locked(HASHICORP), TARGET)
    partner = release_for(locked(PARTNER), TARGET)

    assert hashicorp.archive == (
        "https://releases.hashicorp.com/terraform-provider-azuread/3.9.0/terraform-provider-azuread_3.9.0_linux_arm64.zip"
    )
    assert hashicorp.signature == hashicorp.sums + ".sig"
    assert partner.archive == (
        "https://github.com/integrations/terraform-provider-github/releases/download/v3.9.0/"
        "terraform-provider-github_3.9.0_linux_arm64.zip"
    )
    assert partner.signature is None


def test_release_for_refuses_a_private_registry() -> None:
    """A provider from a private registry is never fetched from public release downloads."""
    with pytest.raises(ReleaseError):
        release_for(locked("terraform.webbpulse.com/webbpulse/webbpulse"), TARGET)


def test_parse_lock_file_keeps_archive_hashes() -> None:
    """The lock file's `zh:` hashes are kept as lowercase hex digests."""
    (provider,) = parse_lock_file(lock_file(HASHICORP, VERSION, PACKAGE, f"zh:{ARCHIVE_SUM.upper()}", "zh:short"))

    assert provider.hashes == (PACKAGE,)
    assert provider.archives == (ARCHIVE_SUM,)


def test_fetch_unpacks_a_signed_hashicorp_package(release_signer: ReleaseSigner, tmp_path: Path) -> None:
    """A HashiCorp package listed in signed SUMS and recorded by the lock file is unpacked."""
    source = ReleaseSource(httpx.Client(transport=releases(release_signer)))

    assert source.fetch(locked(HASHICORP), TARGET, tmp_path / "package") == PACKAGE
    assert (tmp_path / "package" / "LICENSE.txt").read_text() == "license text"


def test_fetch_refuses_sums_signed_by_another_key(tmp_path: Path) -> None:
    """SUMS signed by a key other than the pinned one are refused even when every digest agrees."""
    source = ReleaseSource(httpx.Client(transport=releases(make_signer(tmp_path / "impostor"))))

    with pytest.raises(ReleaseError, match="not signed by the pinned release key"):
        source.fetch(locked(HASHICORP), TARGET, tmp_path / "package")


def test_fetch_refuses_an_archive_the_signed_sums_do_not_list(release_signer: ReleaseSigner, tmp_path: Path) -> None:
    """An archive whose digest differs from the signed SUMS is refused."""
    source = ReleaseSource(httpx.Client(transport=releases(release_signer, listed=zipped({"other": "bytes"}))))

    with pytest.raises(ReleaseError, match="signed SHA256SUMS"):
        source.fetch(locked(HASHICORP), TARGET, tmp_path / "package")


def test_fetch_accepts_a_partner_package_the_lock_file_records(release_signer: ReleaseSigner, tmp_path: Path) -> None:
    """A package with no pinned publisher key is accepted on the lock file's `zh:` and `h1:` hashes."""
    source = ReleaseSource(httpx.Client(transport=releases(release_signer)))

    assert source.fetch(locked(PARTNER), TARGET, tmp_path / "package") == PACKAGE


def test_fetch_refuses_an_archive_the_lock_file_does_not_record(release_signer: ReleaseSigner, tmp_path: Path) -> None:
    """A partner archive whose digest is not a `zh:` hash in the lock file is refused."""
    source = ReleaseSource(httpx.Client(transport=releases(release_signer)))

    with pytest.raises(ReleaseError, match="not an archive the lock file records"):
        source.fetch(locked(PARTNER, archives=("0" * 64,)), TARGET, tmp_path / "package")


def test_fetch_refuses_a_package_whose_files_the_lock_file_does_not_record(
    release_signer: ReleaseSigner, tmp_path: Path
) -> None:
    """An archive the lock file trusts but whose files hash to no locked `h1:` is refused."""
    source = ReleaseSource(httpx.Client(transport=releases(release_signer)))

    with pytest.raises(ReleaseError, match="does not record"):
        source.fetch(locked(PARTNER, hashes=(expected_hash({"other": "bytes"}),)), TARGET, tmp_path / "package")


@pytest.mark.usefixtures("release_signer")
def test_fetch_reports_a_failed_download(tmp_path: Path) -> None:
    """A release download that is not a 200 is a `ReleaseError`."""
    source = ReleaseSource(httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(502))))

    with pytest.raises(ReleaseError, match="returned 502"):
        source.fetch(locked(PARTNER), TARGET, tmp_path / "package")


def test_restore_fetches_a_provider_the_bucket_lacks_and_keeps_it(
    s3: S3Client, release_signer: ReleaseSigner, tmp_path: Path
) -> None:
    """A locked provider missing from the bucket is fetched, routed off the registry and kept for the next run."""
    lines: list[str] = []
    mirror = ProviderMirror(
        s3, BUCKET, lines.append, TARGET, ReleaseSource(httpx.Client(transport=releases(release_signer)))
    )
    working = tmp_path / "work"
    working.mkdir()
    (working / ".terraform.lock.hcl").write_text(lock_file(HASHICORP, VERSION, PACKAGE, f"zh:{ARCHIVE_SUM}"))
    run_directory = tmp_path / "run"
    run_directory.mkdir()

    variables = mirror.restore(working, run_directory)

    assert "TF_CLI_CONFIG_FILE" in variables
    assert (run_directory / "provider-mirror" / HASHICORP / VERSION / TARGET / "LICENSE.txt").exists()
    assert f"provider mirror fetched {HASHICORP} {VERSION} from its release downloads" in lines
    key = mirror.key(locked(HASHICORP), PACKAGE)
    assert key is not None
    assert s3.head_object(Bucket=BUCKET, Key=key)["ContentLength"] > 0


def test_restore_leaves_init_to_the_registry_when_the_fetch_fails(s3: S3Client, tmp_path: Path) -> None:
    """A provider neither the bucket nor the release downloads can supply is left to `init`."""
    lines: list[str] = []
    failing = ReleaseSource(httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(502))))
    mirror = ProviderMirror(s3, BUCKET, lines.append, TARGET, failing)
    working = tmp_path / "work"
    working.mkdir()
    (working / ".terraform.lock.hcl").write_text(lock_file(HASHICORP, VERSION, PACKAGE, f"zh:{ARCHIVE_SUM}"))

    assert mirror.restore(working, tmp_path) == {}
    assert any(line.startswith(f"provider mirror could not fetch {HASHICORP}") for line in lines)


def test_seed_keeps_missing_providers_and_skips_present_ones(
    s3: S3Client, release_signer: ReleaseSigner, tmp_path: Path
) -> None:
    """Seeding uploads what the bucket lacks, leaves what it holds and reports what could not be fetched."""
    mirror = ProviderMirror(s3, BUCKET, print, TARGET, ReleaseSource(httpx.Client(transport=releases(release_signer))))
    missing = LockedProvider("registry.terraform.io/hashicorp/absent", VERSION, (PACKAGE,), (ARCHIVE_SUM,))
    private = LockedProvider("terraform.webbpulse.com/webbpulse/webbpulse", VERSION, (PACKAGE,), (ARCHIVE_SUM,))

    first = mirror.seed([locked(HASHICORP), missing, private], tmp_path)
    second = mirror.seed([locked(HASHICORP)], tmp_path)

    assert [(result.provider.address, result.outcome) for result in first] == [
        (HASHICORP, "seeded"),
        ("registry.terraform.io/hashicorp/absent", "failed"),
    ]
    assert [result.outcome for result in second] == ["present"]


def test_merge_trusts_every_hash_any_lock_file_records() -> None:
    """Two lock files selecting the same version merge into one entry carrying both sets of hashes."""
    one = LockedProvider(HASHICORP, VERSION, ("h1:a",), ("aa",))
    two = LockedProvider(HASHICORP, VERSION, ("h1:b", "h1:a"), ("bb",))
    other = LockedProvider(PARTNER, VERSION, ("h1:c",), ())

    assert merge([other, one, two]) == [
        LockedProvider(HASHICORP, VERSION, ("h1:a", "h1:b"), ("aa", "bb")),
        other,
    ]

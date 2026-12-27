"""The S3 provider mirror and the registry outage handling around `init`."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import io
import tarfile
from pathlib import Path
from typing import TYPE_CHECKING

import boto3
import pytest

from app import engine
from app.engine import InitOutcome, registry_outage
from app.main import run
from app.models import RunnerEnv
from app.provider_mirror import (
    CLI_CONFIG_VARIABLE,
    LockedProvider,
    MirrorError,
    ProviderMirror,
    package_hash,
    parse_lock_file,
    target_platform,
)
from tests.conftest import ApiRecorder, bundle_payload, make_clients, make_env, make_transport

if TYPE_CHECKING:
    from collections.abc import Callable

    from mypy_boto3_s3.client import S3Client
else:
    S3Client = object

BUCKET = "webbpulse-terraform-test-provider-mirror"
ADDRESS = "registry.terraform.io/hashicorp/null"
VERSION = "3.2.4"
PACKAGE_FILES: dict[str, str] = {
    "terraform-provider-null_v3.2.4_x5": "provider binary",
    "LICENSE.txt": "license text",
}
REGISTRY_502 = (
    "Error while installing hashicorp/azuread v3.9.0: could not query provider registry for\n"
    "registry.terraform.io/hashicorp/azuread: the request failed after 2 attempts, please try again later:\n"
    "502 Bad Gateway returned from registry.terraform.io"
)
TARGET = target_platform()


def lock_file(address: str, version: str, *hashes: str) -> str:
    """A `.terraform.lock.hcl` selecting one provider, as `init` writes it.

    Args:
        address: The provider source address.
        version: The selected version.
        hashes: The hashes to record.

    Returns:
        The lock file's text.
    """
    listed = "".join(f'    "{value}",\n' for value in hashes)
    return (
        '# This file is maintained automatically by "terraform init".\n\n'
        f'provider "{address}" {{\n'
        f'  version     = "{version}"\n'
        f'  constraints = "{version}"\n'
        f"  hashes = [\n{listed}  ]\n"
        "}\n"
    )


def write_package(directory: Path, files: dict[str, str] = PACKAGE_FILES) -> Path:
    """Write an unpacked provider package.

    Args:
        directory: Where the package goes.
        files: Each file's name and contents.

    Returns:
        The package directory.
    """
    directory.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (directory / name).write_text(content)
    return directory


def expected_hash(files: dict[str, str]) -> str:
    """Go's `dirhash.Hash1` over a package, computed from its definition.

    Args:
        files: Each file's name and contents.

    Returns:
        The `h1:` hash.
    """
    lines = "".join(
        f"{hashlib.sha256(content.encode()).hexdigest()}  {name}\n" for name, content in sorted(files.items())
    )
    return "h1:" + base64.b64encode(hashlib.sha256(lines.encode()).digest()).decode()


PACKAGE_HASH = expected_hash(PACKAGE_FILES)
OTHER_HASH = expected_hash({"other": "bytes"})


@pytest.fixture
def s3(aws: None) -> S3Client:  # noqa: ARG001
    """A moto S3 client with the mirror bucket created."""
    client = boto3.client("s3", region_name="us-west-2")  # pyright: ignore[reportUnknownMemberType]
    client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
    return client


def mirror_key(package: str = PACKAGE_HASH, address: str = ADDRESS) -> str:
    """The key a package of the test provider is kept under.

    Args:
        package: The package's `h1:` hash.
        address: The provider source address.

    Returns:
        The object key.
    """
    digest = base64.b64decode(package.removeprefix("h1:")).hex()
    return f"providers/{address}/{VERSION}/{TARGET}/{digest}.tar.gz"


def archive(files: dict[str, str]) -> bytes:
    """A gzipped tar of package files, the form the mirror keeps.

    Args:
        files: Each file's name and contents.

    Returns:
        The archive bytes.
    """
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as handle:
        for name, content in files.items():
            payload = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            handle.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def test_parse_lock_file_keeps_h1_hashes_of_well_formed_providers() -> None:
    """Only `h1:` hashes are kept, and an entry with a malformed address or version is dropped."""
    text = (
        lock_file(ADDRESS, VERSION, PACKAGE_HASH, "zh:abc123")
        + lock_file("registry.terraform.io/../etc", "1.0.0", PACKAGE_HASH)
        + lock_file("registry.terraform.io/hashicorp/aws", "latest", PACKAGE_HASH)
    )

    assert parse_lock_file(text) == [LockedProvider(ADDRESS, VERSION, (PACKAGE_HASH,))]


def test_package_hash_is_go_dirhash(tmp_path: Path) -> None:
    """The hash is the one the engine records, over files sorted by slash separated name."""
    files = {**PACKAGE_FILES, "docs/README.md": "readme"}
    package = write_package(tmp_path / "package", {})
    (package / "docs").mkdir()
    for name, content in files.items():
        (package / name).write_text(content)

    assert package_hash(package) == expected_hash(files)


def test_package_hash_refuses_a_link(tmp_path: Path) -> None:
    """A package holding a link is never hashed, so it is never uploaded."""
    package = write_package(tmp_path / "package")
    (package / "stolen").symlink_to(tmp_path / "secret")
    (tmp_path / "secret").write_text("secret")

    with pytest.raises(MirrorError):
        package_hash(package)


def test_target_platform_names_the_linux_architecture() -> None:
    """The engine's platform names cover both image architectures and refuse others."""
    assert target_platform("aarch64") == "linux_arm64"
    assert target_platform("x86_64") == "linux_amd64"
    with pytest.raises(MirrorError):
        target_platform("riscv64")


def test_capture_uploads_a_locked_package_once(s3: S3Client, tmp_path: Path) -> None:
    """A cached package whose hash the lock records is uploaded under that hash, and only once."""
    working = tmp_path / "working"
    working.mkdir()
    (working / ".terraform.lock.hcl").write_text(lock_file(ADDRESS, VERSION, PACKAGE_HASH))
    cache = tmp_path / "cache"
    write_package(cache / ADDRESS / VERSION / TARGET)
    mirror = ProviderMirror(s3, BUCKET, lambda _line: None)

    assert mirror.capture(working, cache, tmp_path) == 1
    assert mirror.capture(working, cache, tmp_path) == 0
    body = s3.get_object(Bucket=BUCKET, Key=mirror_key())["Body"].read()
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as handle:
        assert sorted(handle.getnames()) == sorted(PACKAGE_FILES)


def test_capture_skips_a_package_the_lock_does_not_trust(s3: S3Client, tmp_path: Path) -> None:
    """A cached package hashing to anything the lock does not record is never uploaded."""
    working = tmp_path / "working"
    working.mkdir()
    (working / ".terraform.lock.hcl").write_text(lock_file(ADDRESS, VERSION, OTHER_HASH))
    cache = tmp_path / "cache"
    write_package(cache / ADDRESS / VERSION / TARGET)

    assert ProviderMirror(s3, BUCKET, lambda _line: None).capture(working, cache, tmp_path) == 0
    assert s3.list_objects_v2(Bucket=BUCKET).get("KeyCount") == 0


def test_capture_skips_private_registries(s3: S3Client, tmp_path: Path) -> None:
    """A provider from a private registry is never shared through the mirror."""
    address = "registry.terraform.webbpulse.com/webbpulse/webbpulse"
    working = tmp_path / "working"
    working.mkdir()
    (working / ".terraform.lock.hcl").write_text(lock_file(address, VERSION, PACKAGE_HASH))
    cache = tmp_path / "cache"
    write_package(cache / address / VERSION / TARGET)

    assert ProviderMirror(s3, BUCKET, lambda _line: None).capture(working, cache, tmp_path) == 0


def test_capture_does_not_follow_a_linked_cache_directory(s3: S3Client, tmp_path: Path) -> None:
    """A cache path the engine replaced with a link is not read."""
    working = tmp_path / "working"
    working.mkdir()
    (working / ".terraform.lock.hcl").write_text(lock_file(ADDRESS, VERSION, PACKAGE_HASH))
    elsewhere = write_package(tmp_path / "elsewhere" / VERSION / TARGET).parent.parent
    cache = tmp_path / "cache"
    (cache / "registry.terraform.io" / "hashicorp").mkdir(parents=True)
    (cache / ADDRESS).symlink_to(elsewhere)

    assert ProviderMirror(s3, BUCKET, lambda _line: None).capture(working, cache, tmp_path) == 0


def test_restore_unpacks_a_locked_package_and_routes_it_off_the_registry(s3: S3Client, tmp_path: Path) -> None:
    """A held package is unpacked and the CLI config installs it from the mirror and nothing else directly."""
    s3.put_object(Bucket=BUCKET, Key=mirror_key(), Body=archive(PACKAGE_FILES))
    working = tmp_path / "working"
    working.mkdir()
    (working / ".terraform.lock.hcl").write_text(lock_file(ADDRESS, VERSION, OTHER_HASH, PACKAGE_HASH))
    lines: list[str] = []

    environment = ProviderMirror(s3, BUCKET, lines.append).restore(working, tmp_path)

    config = Path(environment[CLI_CONFIG_VARIABLE]).read_text()
    mirror = tmp_path / "provider-mirror"
    assert f'path    = "{mirror}"' in config
    assert f'include = ["{ADDRESS}"]' in config
    assert f'exclude = ["{ADDRESS}"]' in config
    assert package_hash(mirror / ADDRESS / VERSION / TARGET) == PACKAGE_HASH
    assert any("restored 1 provider" in line for line in lines)


def test_restore_discards_a_package_that_does_not_match_its_key(s3: S3Client, tmp_path: Path) -> None:
    """Bytes stored under a hash they do not have are dropped and the provider installs directly."""
    s3.put_object(Bucket=BUCKET, Key=mirror_key(), Body=archive({"tampered": "bytes"}))
    working = tmp_path / "working"
    working.mkdir()
    (working / ".terraform.lock.hcl").write_text(lock_file(ADDRESS, VERSION, PACKAGE_HASH))

    assert ProviderMirror(s3, BUCKET, lambda _line: None).restore(working, tmp_path) == {}
    assert not (tmp_path / "provider-mirror" / ADDRESS / VERSION / TARGET).exists()


def test_restore_without_a_lock_file_changes_nothing(s3: S3Client, tmp_path: Path) -> None:
    """A configuration with no lock file installs directly, with no CLI config."""
    assert ProviderMirror(s3, BUCKET, lambda _line: None).restore(tmp_path, tmp_path) == {}


def test_registry_outage_names_the_failing_host_across_wrapped_lines() -> None:
    """The engine's wrapped diagnostic still names the host and status, and a config error names none."""
    assert registry_outage(REGISTRY_502.splitlines()) == "registry.terraform.io failed (502 Bad Gateway)"
    assert (
        registry_outage(["unsuccessful request to https://releases.hashicorp.com/x.zip: 504 Gateway Timeout"])
        == "releases.hashicorp.com failed (504 Gateway Timeout)"
    )
    assert registry_outage(["Error: Unsupported argument", 'An argument named "foo" is not expected here.']) is None


def test_init_outcome_names_the_upstream_outage() -> None:
    """A failure after an outage says the registry, not the workspace, is at fault."""
    cause = InitOutcome(1, 3, "registry.terraform.io failed (502 Bad Gateway)").describe()

    assert cause.startswith("init exited 1 after 3 attempts: registry.terraform.io failed (502 Bad Gateway)")
    assert "not this workspace's configuration" in cause
    assert InitOutcome(3, 1).describe() == "init exited 3"


def mirror_config_tarball(lock: str | None) -> bytes:
    """A configuration tarball, holding a lock file when one is given.

    Args:
        lock: The lock file's text, or None.

    Returns:
        The gzipped tarball.
    """
    files = {"main.tf": 'terraform {\n  required_version = ">= 1.11"\n}\n'}
    if lock is not None:
        files[".terraform.lock.hcl"] = lock
    return archive(files)


@pytest.mark.usefixtures("aws")
def test_init_is_retried_through_a_registry_outage(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An init that fails on a registry 502 runs again and the plan goes ahead once it passes."""
    monkeypatch.setattr(engine, "INIT_RETRY_DELAYS", (0.0, 0.0))
    fake_engine(init_failures=2, init_failure_output=REGISTRY_502)
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)

    assert run(make_env("plan"), make_clients(transport), tmp_path) == 0
    log = recorder.uploads["/runs/plan.log"].decode()
    assert "init attempt 3" in log
    assert "registry.terraform.io failed (502 Bad Gateway); running init again in 0s" in log


@pytest.mark.usefixtures("aws")
def test_init_that_outlasts_the_retries_names_the_outage(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When every attempt hits the outage, the failure names the registry, not the configuration."""
    monkeypatch.setattr(engine, "INIT_RETRY_DELAYS", (0.0, 0.0))
    fake_engine(init_failures=5, init_failure_output=REGISTRY_502)
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)

    assert run(make_env("plan"), make_clients(transport), tmp_path) == 1
    assert recorder.failure_names() == ["InitFailed"]
    assert (tmp_path / "fake-bin" / "init-count").read_text() == "3"
    cause = str(recorder.phase_results[0]["error"])
    assert cause.startswith("init exited 1 after 3 attempts: registry.terraform.io failed (502 Bad Gateway)")


@pytest.mark.usefixtures("aws")
def test_a_configuration_failure_is_not_retried(
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An init failure that names no registry fails at once with the plain cause."""
    monkeypatch.setattr(engine, "INIT_RETRY_DELAYS", (0.0, 0.0))
    fake_engine(init_failures=5, init_failure_output="Error: Unsupported argument")
    recorder = ApiRecorder()
    transport = make_transport(bundle_payload(run_role_arn), config_tarball, recorder)

    assert run(make_env("plan"), make_clients(transport), tmp_path) == 1
    assert recorder.phase_results[0]["error"] == "init exited 1"
    assert (tmp_path / "fake-bin" / "init-count").read_text() == "1"


def test_a_run_keeps_its_providers_and_the_next_run_installs_them_from_the_mirror(
    s3: S3Client,
    run_role_arn: str,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first run uploads what init cached, and the next run's init is pointed at the mirror."""
    monkeypatch.setitem(engine.BASE_ENVIRONMENT, "TF_PLUGIN_CACHE_DIR", str(tmp_path / "cache-one"))
    lock = lock_file(ADDRESS, VERSION, PACKAGE_HASH)
    package_path = f"{ADDRESS}/{VERSION}/{TARGET}"
    fake_engine(
        init_writes=((".terraform.lock.hcl", lock),),
        cache_writes=tuple((f"{package_path}/{name}", content) for name, content in PACKAGE_FILES.items()),
    )
    env = make_env("plan").model_copy(update={"provider_mirror_bucket": BUCKET})
    first = ApiRecorder()
    clients = dataclasses.replace(
        make_clients(make_transport(bundle_payload(run_role_arn), mirror_config_tarball(None), first)), s3=s3
    )
    first_directory = tmp_path / "first"
    first_directory.mkdir()

    assert run(env, clients, first_directory) == 0
    assert s3.head_object(Bucket=BUCKET, Key=mirror_key())["ContentLength"] > 0
    assert "provider mirror kept 1 new provider package(s)" in first.uploads["/runs/plan.log"].decode()

    monkeypatch.setitem(engine.BASE_ENVIRONMENT, "TF_PLUGIN_CACHE_DIR", str(tmp_path / "cache-two"))
    second = ApiRecorder()
    clients = dataclasses.replace(
        make_clients(make_transport(bundle_payload(run_role_arn), mirror_config_tarball(lock), second)), s3=s3
    )
    second_directory = tmp_path / "second"
    second_directory.mkdir()

    assert run(env, clients, second_directory) == 0
    log = second.uploads["/runs/plan.log"].decode()
    assert f"provider mirror restored 1 provider(s): {ADDRESS}" in log
    assert f'cli config     include = ["{ADDRESS}"]' in log
    assert f'cli config     exclude = ["{ADDRESS}"]' in log
    assert "plan holds TF_CLI_CONFIG_FILE" not in log


def test_runner_env_reads_the_mirror_bucket() -> None:
    """The task definition's bucket turns the mirror on, and its absence leaves it off."""
    environ = {
        "RUN_ID": "run-1",
        "PHASE": "plan",
        "TASK_TOKEN": "task-token",
        "API_BASE_URL": "https://api.example.invalid",
        "RUNNER_LOG_GROUP": "group",
    }

    assert RunnerEnv.from_environ({**environ, "PROVIDER_MIRROR_BUCKET": BUCKET}).provider_mirror_bucket == BUCKET
    assert RunnerEnv.from_environ(environ).provider_mirror_bucket == ""


def test_an_interrupt_cuts_the_wait_between_init_attempts() -> None:
    """A stop during the pause between attempts ends the wait at once."""
    interrupt = engine.Interrupt()

    assert interrupt.wait(0) is False
    interrupt.trigger("the task was asked to stop")
    assert interrupt.wait(60) is True

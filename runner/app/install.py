"""Installing the engine version a workspace pins when the image bakes a different one.

The image carries one Terraform and one OpenTofu release. A workspace that pins
another version gets that release downloaded into the run's temporary directory
and run from there, the way HCP Terraform runs the version a workspace names
rather than whatever it has. As HCP does, the release's SHA256SUMS file must carry
a good detached signature from the publisher's release key, which the image bakes
with its fingerprint pinned, before the archive is checked against it.

A release mirror (`app.engine_mirror`) keeps each verified release's SUMS file,
signature and archive, so a pin installed once installs again while its upstream
is down. A restored release is verified exactly as a downloaded one is, so the
mirror only spares the download and is never trusted on its own.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol, cast

import httpx

from app.engine import EngineError, resolve_binary

SUMS_LINE_FIELDS: Final = 2
"""A SUMS line is a digest and a file name."""

VALIDSIG_MIN_FIELDS: Final = 3
"""A `VALIDSIG` status line carries at least its tag, its name and a fingerprint."""

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.logs import LogSink
    from app.models import Engine

VERSION_PATTERN = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?$")
ARCHITECTURES = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "amd64", "amd64": "amd64"}
DOWNLOAD_TIMEOUT = httpx.Timeout(30.0, read=300.0)
KEYRING_DIRECTORY = Path(os.environ.get("ENGINE_KEYRING_DIRECTORY", "/usr/local/share/webbpulse-runner/keys"))
SIGNING_KEYS: dict[Engine, str] = {
    "terraform": "C874011F0AB405110D02105534365D9472D7468F",
    "tofu": "E3E6E43D84CB852EADB0051D0C0AF313E5FD9F80",
}


class InstallError(RuntimeError):
    """The pinned engine version could not be resolved, fetched or verified."""


@dataclass(frozen=True)
class ReleaseUrls:
    """Where one release's archive, SHA256SUMS file and SUMS signature are published."""

    archive: str
    sums: str
    signature: str
    archive_name: str


@dataclass(frozen=True)
class ReleaseFiles:
    """The three files one release is installed from.

    Attributes:
        sums: The SHA256SUMS file.
        signature: Its detached signature.
        archive: The release archive for this architecture.
    """

    sums: bytes
    signature: bytes
    archive: bytes


class ReleaseStore(Protocol):
    """Somewhere a verified release is kept and later restored from instead of its upstream."""

    def load(self, engine: Engine, version: str, urls: ReleaseUrls) -> ReleaseFiles | None:
        """The release's files as they were kept, unverified.

        Args:
            engine: The engine.
            version: The release version.
            urls: The release's upstream locations, which name its files.

        Returns:
            The kept files, or None when the store holds no complete copy or cannot be read.
        """
        ...

    def keep(self, engine: Engine, version: str, urls: ReleaseUrls, files: ReleaseFiles) -> None:
        """Keep a release's verified files, best effort.

        Args:
            engine: The engine.
            version: The release version.
            urls: The release's upstream locations, which name its files.
            files: The files, already verified.
        """
        ...


def release_urls(engine: Engine, version: str, architecture: str) -> ReleaseUrls:
    """The download locations for one engine release on this architecture."""
    if engine == "terraform":
        base = f"https://releases.hashicorp.com/terraform/{version}"
        archive = f"terraform_{version}_linux_{architecture}.zip"
        sums = f"{base}/terraform_{version}_SHA256SUMS"
        return ReleaseUrls(f"{base}/{archive}", sums, f"{sums}.sig", archive)
    base = f"https://github.com/opentofu/opentofu/releases/download/v{version}"
    archive = f"tofu_{version}_linux_{architecture}.zip"
    sums = f"{base}/tofu_{version}_SHA256SUMS"
    return ReleaseUrls(f"{base}/{archive}", sums, f"{sums}.gpgsig", archive)


def keyring_path(engine: Engine) -> Path:
    """The baked keyring holding one engine publisher's release key."""
    return KEYRING_DIRECTORY / f"{engine}.gpg"


def verify_signature(engine: Engine, sums: bytes, signature: bytes) -> None:
    """Require a good signature over `sums` from the publisher key pinned for `engine`.

    `gpgv` checks the detached signature against the baked keyring alone, and the
    primary key fingerprint it reports must equal the pinned one, so neither a
    swapped keyring nor a signature from another key passes.
    """
    keyring = keyring_path(engine)
    if not keyring.is_file():
        msg = f"no release key is baked for {engine} at {keyring}"
        raise InstallError(msg)
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        sums_file = home / "SHA256SUMS"
        signature_file = home / "SHA256SUMS.sig"
        sums_file.write_bytes(sums)
        signature_file.write_bytes(signature)
        try:
            completed = subprocess.run(  # noqa: S603
                [  # noqa: S607
                    "gpgv",
                    "--homedir",
                    str(home),
                    "--keyring",
                    str(keyring.resolve()),
                    "--status-fd",
                    "1",
                    str(signature_file),
                    str(sums_file),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as error:
            msg = f"gpgv could not run: {type(error).__name__}"
            raise InstallError(msg) from error
    primaries = {
        fields[-1].upper()
        for fields in (line.split() for line in completed.stdout.splitlines())
        if len(fields) >= VALIDSIG_MIN_FIELDS and fields[:2] == ["[GNUPG:]", "VALIDSIG"]
    }
    if completed.returncode != 0 or primaries != {SIGNING_KEYS[engine]}:
        msg = f"the {engine} release checksums are not signed by the pinned release key"
        raise InstallError(msg)


def binary_version(binary: str) -> str | None:
    """The version a binary reports through `version -json`, or None when it cannot say."""
    try:
        completed = subprocess.run(  # noqa: S603
            [binary, "version", "-json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    try:
        document: object = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(document, dict):
        return None
    reported: object = cast("dict[str, object]", document).get("terraform_version")
    return reported if isinstance(reported, str) and reported else None


def _architecture() -> str:
    """The release architecture name for this machine."""
    machine = platform.machine().lower()
    architecture = ARCHITECTURES.get(machine)
    if architecture is None:
        msg = f"no engine release for architecture {machine}"
        raise InstallError(msg)
    return architecture


def _fetch(client: httpx.Client, url: str) -> bytes:
    """GET one release file, raising `InstallError` on anything but a 200."""
    try:
        response = client.get(url, timeout=DOWNLOAD_TIMEOUT, follow_redirects=True)
    except httpx.HTTPError as error:
        msg = f"download of {url} failed: {type(error).__name__}"
        raise InstallError(msg) from error
    if response.status_code != HTTPStatus.OK:
        msg = f"download of {url} returned {response.status_code}"
        raise InstallError(msg)
    return response.content


def expected_sum(sums: str, archive: str) -> str:
    """The SHA256 the release's SUMS file lists for one archive.

    Args:
        sums: The SHA256SUMS file's text.
        archive: The archive's file name.

    Returns:
        The lowercase hex digest.

    Raises:
        InstallError: The archive is not listed.
    """
    for line in sums.splitlines():
        parts = line.split()
        if len(parts) == SUMS_LINE_FIELDS and parts[1].lstrip("*") == archive:
            return parts[0].lower()
    msg = f"{archive} is not listed in the release checksums"
    raise InstallError(msg)


def verified_archive(engine: Engine, archive_name: str, files: ReleaseFiles) -> bytes:
    """The release archive, once its SUMS file is signed by the pinned key and lists the archive's SHA256.

    Args:
        engine: The engine whose pinned release key must have signed the SUMS file.
        archive_name: The archive's file name in the SUMS file.
        files: The release's files, from upstream or a mirror.

    Returns:
        The archive's bytes.

    Raises:
        InstallError: The signature, the listing or the checksum does not verify.
    """
    verify_signature(engine, files.sums, files.signature)
    _check_archive(files.sums, archive_name, files.archive)
    return files.archive


def _check_archive(sums: bytes, archive_name: str, archive: bytes) -> None:
    """Require the archive's SHA256 to be the one an already verified SUMS file lists for it.

    Args:
        sums: The SHA256SUMS file, whose signature has been verified.
        archive_name: The archive's file name in it.
        archive: The archive's bytes.

    Raises:
        InstallError: The archive is not listed or its checksum differs.
    """
    expected = expected_sum(sums.decode(errors="replace"), archive_name)
    if hashlib.sha256(archive).hexdigest() != expected:
        msg = f"{archive_name} does not match its published checksum"
        raise InstallError(msg)


def _download(client: httpx.Client, engine: Engine, urls: ReleaseUrls) -> tuple[ReleaseFiles, bytes]:
    """Download one release from upstream and verify it.

    Args:
        client: The HTTP client.
        engine: The engine.
        urls: The release's upstream locations.

    Returns:
        The downloaded files and the verified archive.

    Raises:
        InstallError: A file could not be downloaded or the release does not verify.
    """
    sums = _fetch(client, urls.sums)
    signature = _fetch(client, urls.signature)
    verify_signature(engine, sums, signature)
    archive = _fetch(client, urls.archive)
    _check_archive(sums, urls.archive_name, archive)
    return ReleaseFiles(sums, signature, archive), archive


def _restore(
    store: ReleaseStore, engine: Engine, version: str, urls: ReleaseUrls, log: Callable[[str], None]
) -> bytes | None:
    """The verified archive from a release store, or None when it holds no copy that verifies.

    Args:
        store: The release store.
        engine: The engine.
        version: The release version.
        urls: The release's upstream locations.
        log: Where a discarded copy is reported.

    Returns:
        The archive, or None.
    """
    files = store.load(engine, version, urls)
    if files is None:
        return None
    try:
        archive = verified_archive(engine, urls.archive_name, files)
    except InstallError as error:
        log(f"engine mirror discarded {engine} {version}: {error}")
        return None
    log(f"engine mirror restored {engine} {version}")
    return archive


def _ignore(_message: str) -> None:
    """Drop a progress message.

    Args:
        _message: The message.
    """


def install(  # noqa: PLR0913
    engine: Engine,
    version: str,
    directory: Path,
    client: httpx.Client,
    *,
    store: ReleaseStore | None = None,
    log: Callable[[str], None] = _ignore,
) -> str:
    """Restore or download, verify and unpack one engine release, returning the binary's path.

    A release the store holds is restored and verified without touching upstream.
    Otherwise it is downloaded and verified, then kept in the store.

    Args:
        engine: The engine.
        version: The exact release version.
        directory: Where releases are unpacked, one directory per engine and version.
        client: The HTTP client for upstream downloads.
        store: Where verified releases are kept and restored from, none when None.
        log: Where mirror progress is reported.

    Returns:
        The path of the unpacked binary.

    Raises:
        InstallError: The release could not be restored or downloaded, or does not verify.
    """
    urls = release_urls(engine, version, _architecture())
    archive_name = urls.archive_name
    archive = _restore(store, engine, version, urls, log) if store is not None else None
    if archive is None:
        files, archive = _download(client, engine, urls)
        if store is not None:
            store.keep(engine, version, urls, files)
    target = directory / engine / version
    target.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            payload = bundle.read(engine)
    except (zipfile.BadZipFile, KeyError) as error:
        msg = f"{archive_name} carries no {engine} binary"
        raise InstallError(msg) from error
    binary = target / engine
    binary.write_bytes(payload)
    binary.chmod(0o755)
    return str(binary)


def ensure_engine(  # noqa: PLR0917, PLR0913
    engine: Engine,
    version: str | None,
    directory: Path,
    client: httpx.Client,
    sink: LogSink,
    store: ReleaseStore | None = None,
) -> str:
    """The binary to run for a workspace's pinned version, installing it when the image lacks it.

    No pin, or a pin equal to the baked release, runs the binary on PATH. Any other
    pin must be an exact release version, since a constraint has nothing to resolve
    it against here. A release `store` holds is restored from it instead of
    upstream, and a downloaded one is kept in it.
    """
    try:
        baked = resolve_binary(engine)
    except EngineError as error:
        raise InstallError(str(error)) from error
    wanted = (version or "").strip().removeprefix("v")
    baked_version = binary_version(baked)
    if not wanted or wanted == baked_version:
        sink.write(f"using {engine} {baked_version or 'unknown version'}")
        return baked
    if not VERSION_PATTERN.match(wanted):
        msg = f"engine version {wanted!r} is not an exact release version"
        raise InstallError(msg)
    sink.write(f"installing {engine} {wanted}")
    binary = install(engine, wanted, directory, client, store=store, log=sink.write)
    sink.write(f"using {engine} {binary_version(binary) or wanted}")
    return binary

"""Fetching a locked provider package from its publisher's release downloads instead of a registry.

The registry only answers where a package lives; the package itself is served
from the publisher's release downloads. When the registry is down, `init`
cannot install a provider the mirror lacks even though the package is still
reachable. This module downloads it from the release downloads directly:
`releases.hashicorp.com` for the `hashicorp` namespace and the publisher's
GitHub releases for every other namespace.

A package is only accepted when the lock file already trusts it. Its archive
must hash to one of the lock file's `zh:` hashes, and its unpacked files must
hash to one of its `h1:` hashes. A HashiCorp package must also be listed in a
SHA256SUMS file carrying a good signature from HashiCorp's pinned release key.
"""

from __future__ import annotations

import hashlib
import io
import stat
import zipfile
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import Final

import httpx

from app.install import InstallError, verify_signature
from app.provider_mirror import MIRRORED_HOSTS, LockedProvider, MirrorError, package_hash

SUMS_LINE_FIELDS: Final = 2
"""A SUMS line is a digest and a file name."""

HASHICORP_NAMESPACE = "hashicorp"
"""The namespace whose packages are published on `releases.hashicorp.com` and signed by HashiCorp."""

DOWNLOAD_TIMEOUT = httpx.Timeout(30.0, read=300.0)
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024


class ReleaseError(MirrorError):
    """A provider package could not be fetched from its release downloads, or did not verify."""


@dataclass(frozen=True)
class ProviderRelease:
    """Where one provider package and its checksums are published.

    Attributes:
        archive: The package archive's URL.
        archive_name: The archive's file name as SHA256SUMS lists it.
        sums: The SHA256SUMS file's URL.
        signature: The detached signature over SHA256SUMS, or None when the publisher's key is not pinned.
    """

    archive: str
    archive_name: str
    sums: str
    signature: str | None


def release_for(provider: LockedProvider, target: str) -> ProviderRelease:
    """The release downloads one locked provider package is published at.

    Args:
        provider: The locked provider.
        target: The `<os>_<arch>` platform the package is built for.

    Returns:
        The package's release locations.

    Raises:
        ReleaseError: The provider is not from a public registry.
    """
    if provider.host not in MIRRORED_HOSTS:
        msg = f"{provider.address} is not from a public registry"
        raise ReleaseError(msg)
    _, namespace, kind = provider.address.split("/")
    name = f"terraform-provider-{kind}"
    archive_name = f"{name}_{provider.version}_{target}.zip"
    sums_name = f"{name}_{provider.version}_SHA256SUMS"
    if namespace == HASHICORP_NAMESPACE:
        base = f"https://releases.hashicorp.com/{name}/{provider.version}"
        return ProviderRelease(f"{base}/{archive_name}", archive_name, f"{base}/{sums_name}", f"{base}/{sums_name}.sig")
    base = f"https://github.com/{namespace}/{name}/releases/download/v{provider.version}"
    return ProviderRelease(f"{base}/{archive_name}", archive_name, f"{base}/{sums_name}", None)


def listed_sum(sums: str, archive_name: str) -> str:
    """The SHA-256 a SHA256SUMS file lists for one archive.

    Args:
        sums: The SHA256SUMS file's text.
        archive_name: The archive's file name.

    Returns:
        The lowercase hex digest.

    Raises:
        ReleaseError: The archive is not listed.
    """
    for line in sums.splitlines():
        parts = line.split()
        if len(parts) == SUMS_LINE_FIELDS and parts[1].lstrip("*") == archive_name:
            return parts[0].lower()
    msg = f"{archive_name} is not listed in its SHA256SUMS"
    raise ReleaseError(msg)


def unpack(archive: bytes, destination: Path) -> None:
    """Unpack a provider archive's regular files into an empty directory.

    Args:
        archive: The zip archive.
        destination: The directory, created when missing.

    Raises:
        ReleaseError: The archive is not a zip, or holds a link or a path that leaves the directory.
    """
    destination.mkdir(mode=0o755, parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            for entry in bundle.infolist():
                if entry.is_dir():
                    continue
                path = PurePosixPath(entry.filename)
                mode = entry.external_attr >> 16
                kind = stat.S_IFMT(mode)
                if path.is_absolute() or ".." in path.parts or (kind and kind != stat.S_IFREG):
                    msg = f"{entry.filename} is not a plain file inside the package"
                    raise ReleaseError(msg)
                target = destination.joinpath(*path.parts)
                target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                target.write_bytes(bundle.read(entry))
                target.chmod(0o755 if mode & stat.S_IXUSR or path.name.startswith("terraform-provider-") else 0o644)
    except zipfile.BadZipFile as error:
        msg = "the package is not a zip archive"
        raise ReleaseError(msg) from error


class ReleaseSource:
    """Downloads and verifies locked provider packages from their publishers' release downloads."""

    def __init__(self, client: httpx.Client) -> None:
        """Bind the source to an HTTP client.

        Args:
            client: The client the downloads go through.
        """
        self._client = client

    def fetch(self, provider: LockedProvider, target: str, destination: Path) -> str:
        """Download one locked provider package, verify it and unpack it.

        Args:
            provider: The locked provider, whose `zh:` and `h1:` hashes the package must match.
            target: The `<os>_<arch>` platform to fetch.
            destination: An empty directory the package is unpacked into.

        Returns:
            The unpacked package's `h1:` hash, which the lock file records.

        Raises:
            ReleaseError: The package could not be downloaded, or does not verify.
        """
        release = release_for(provider, target)
        archive = self._download(release.archive)
        digest = hashlib.sha256(archive).hexdigest()
        if release.signature is not None:
            sums = self._download(release.sums)
            try:
                verify_signature("terraform", sums, self._download(release.signature))
            except InstallError as error:
                msg = f"{release.archive_name}: {error}"
                raise ReleaseError(msg) from error
            if listed_sum(sums.decode(errors="replace"), release.archive_name) != digest:
                msg = f"{release.archive_name} does not match its signed SHA256SUMS"
                raise ReleaseError(msg)
        if digest not in provider.archives:
            msg = f"{release.archive_name} is not an archive the lock file records"
            raise ReleaseError(msg)
        unpack(archive, destination)
        try:
            package = package_hash(destination)
        except MirrorError as error:
            raise ReleaseError(str(error)) from error
        if package not in provider.hashes:
            msg = f"{release.archive_name} unpacks to a package the lock file does not record"
            raise ReleaseError(msg)
        return package

    def _download(self, url: str) -> bytes:
        """GET one release file.

        Args:
            url: The file's URL.

        Returns:
            Its bytes.

        Raises:
            ReleaseError: The request failed, did not return 200, or was too large.
        """
        try:
            response = self._client.get(url, timeout=DOWNLOAD_TIMEOUT, follow_redirects=True)
        except httpx.HTTPError as error:
            msg = f"download of {url} failed: {type(error).__name__}"
            raise ReleaseError(msg) from error
        if response.status_code != HTTPStatus.OK:
            msg = f"download of {url} returned {response.status_code}"
            raise ReleaseError(msg)
        if len(response.content) > MAX_ARCHIVE_BYTES:
            msg = f"download of {url} is too large"
            raise ReleaseError(msg)
        return response.content

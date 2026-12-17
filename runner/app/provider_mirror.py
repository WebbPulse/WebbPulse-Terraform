"""A provider cache in S3 that keeps `init` off a public registry for providers a run has installed before.

Every run starts on a fresh task with an empty plugin cache, so every `init`
downloads every provider and a registry outage fails every run. After a
successful `init` the runner uploads each public provider package the engine
unpacked into its plugin cache, keyed by the package's `h1:` hash, once that hash
is one the configuration's `.terraform.lock.hcl` records. Before the next
`init` the runner restores each locked provider whose hash it holds into a local
filesystem mirror, checks the unpacked files hash to the key again, and writes a
CLI configuration that installs those providers from the mirror and everything
else directly, so a restored provider never touches the registry at all.

A key is the package's own hash, so an upload can only ever serve a lock file
that already trusts exactly those bytes, and the engine checks the mirror against
the lock file once more as it installs. Only providers from the public registries
are kept, so nothing from a private registry is shared between workspaces.
A locked provider the bucket lacks can be fetched from its publisher's release
downloads instead (`app.provider_release`), checked against the lock file's
hashes, and kept, so a registry outage does not fail `init` for a provider no
earlier run installed. `seed` does the same ahead of time for a list of lock
files. Everything here is best effort: a mirror that cannot be read or written
leaves `init` to install directly, as it would without one.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, Protocol

from botocore.exceptions import BotoCoreError, ClientError

SHA256_DIGEST_BYTES: Final = 32
"""The length of an `h1:` hash, which is a SHA256 digest."""

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from mypy_boto3_s3.client import S3Client
else:
    S3Client = object

LOCK_FILE = ".terraform.lock.hcl"
"""The dependency lock file `init` reads and writes in the working directory."""

MIRRORED_HOSTS: frozenset[str] = frozenset({"registry.terraform.io", "registry.opentofu.org"})
"""The public registries whose providers the mirror keeps."""

KEY_PREFIX = "providers"
"""Where the mirror's packages live in its bucket."""

CLI_CONFIG_VARIABLE = "TF_CLI_CONFIG_FILE"
"""The variable that points the engine at a CLI configuration file."""

ARCHITECTURES: dict[str, str] = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "amd64", "amd64": "amd64"}
"""The engine's name for each machine architecture the runner image is built for."""

PROVIDER_BLOCK = re.compile(r'^provider\s+"(?P<address>[^"]+)"\s*\{(?P<body>.*?)^\}', re.MULTILINE | re.DOTALL)
VERSION_ATTRIBUTE = re.compile(r'^\s*version\s*=\s*"(?P<version>[^"]+)"', re.MULTILINE)
HASHES_ATTRIBUTE = re.compile(r"^\s*hashes\s*=\s*\[(?P<hashes>.*?)\]", re.MULTILINE | re.DOTALL)
QUOTED = re.compile(r'"([^"]+)"')
ADDRESS = re.compile(r"^[a-z0-9.-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+$")
VERSION = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?$")
ARCHIVE_HASH = re.compile(r"^zh:[0-9a-fA-F]{64}$")
MAX_LOCK_FILE_BYTES = 1024 * 1024


class MirrorError(RuntimeError):
    """A provider package could not be hashed, packed, unpacked or fetched safely."""


class PackageSource(Protocol):
    """Somewhere other than the bucket a locked provider package can be fetched from."""

    def fetch(self, provider: LockedProvider, target: str, destination: Path) -> str:
        """Fetch, verify and unpack one locked provider package.

        Args:
            provider: The locked provider.
            target: The `<os>_<arch>` platform to fetch.
            destination: An empty directory the package is unpacked into.

        Returns:
            The unpacked package's `h1:` hash, one the lock file records.

        Raises:
            MirrorError: The package could not be fetched or does not verify.
        """
        ...


SeedOutcome = Literal["present", "seeded", "failed"]


@dataclass(frozen=True)
class SeedResult:
    """What `ProviderMirror.seed` did for one locked provider.

    Attributes:
        provider: The locked provider.
        outcome: `present` when the bucket already held it, `seeded` when it was fetched and kept, else `failed`.
        detail: The kept object key, or why it failed.
    """

    provider: LockedProvider
    outcome: SeedOutcome
    detail: str


@dataclass(frozen=True)
class LockedProvider:
    """One provider the lock file selects.

    Attributes:
        address: The provider's source address, `<host>/<namespace>/<type>`.
        version: The selected version.
        hashes: The `h1:` package hashes the lock file accepts for it.
        archives: The lowercase hex SHA-256 of each package archive the lock file's `zh:` hashes accept.
    """

    address: str
    version: str
    hashes: tuple[str, ...]
    archives: tuple[str, ...] = ()

    @property
    def host(self) -> str:
        """The registry host the provider is installed from."""
        return self.address.split("/", 1)[0]

    def package_path(self, target: str) -> str:
        """The package's relative path in a plugin cache or unpacked mirror.

        Args:
            target: The `<os>_<arch>` platform the package is built for.

        Returns:
            `<host>/<namespace>/<type>/<version>/<target>`.
        """
        return f"{self.address}/{self.version}/{target}"


def target_platform(machine: str | None = None) -> str:
    """The engine's name for the platform the runner runs on.

    Args:
        machine: The machine architecture, this host's when None.

    Returns:
        `linux_arm64` or `linux_amd64`.

    Raises:
        MirrorError: The architecture is not one the runner is built for.
    """
    name = machine or platform.machine()
    architecture = ARCHITECTURES.get(name.lower())
    if architecture is None:
        msg = f"no provider platform for {name}"
        raise MirrorError(msg)
    return f"linux_{architecture}"


def parse_lock_file(text: str) -> list[LockedProvider]:
    """Read the providers a `.terraform.lock.hcl` selects, keeping only well formed entries.

    Args:
        text: The lock file's contents.

    Returns:
        Each provider with a valid address and version, and its `h1:` and `zh:` hashes.
    """
    providers: list[LockedProvider] = []
    for block in PROVIDER_BLOCK.finditer(text):
        address = block.group("address")
        version_match = VERSION_ATTRIBUTE.search(block.group("body"))
        if version_match is None or not ADDRESS.match(address) or not VERSION.match(version_match.group("version")):
            continue
        hashes_match = HASHES_ATTRIBUTE.search(block.group("body"))
        found = QUOTED.findall(hashes_match.group("hashes")) if hashes_match else []
        hashes = tuple(value for value in found if value.startswith("h1:"))
        archives = tuple(value.removeprefix("zh:").lower() for value in found if ARCHIVE_HASH.match(value))
        providers.append(LockedProvider(address, version_match.group("version"), hashes, archives))
    return providers


def read_lock_file(directory: Path) -> list[LockedProvider]:
    """Read the lock file in a working directory the engine user may have written.

    The file is opened without following a link and must be a regular file, so
    nothing but the lock file itself is ever read.

    Args:
        directory: The working directory.

    Returns:
        The providers the lock file selects, none when there is no readable lock file.
    """
    try:
        descriptor = os.open(directory / LOCK_FILE, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return []
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return []
        raw = handle.read(MAX_LOCK_FILE_BYTES + 1)
    if len(raw) > MAX_LOCK_FILE_BYTES:
        return []
    return parse_lock_file(raw.decode("utf-8", errors="replace"))


def _package_files(directory: Path) -> Iterator[tuple[str, Path]]:
    """Every file in an unpacked package, as its slash separated relative name and its path.

    Args:
        directory: The package directory.

    Yields:
        Each regular file's relative name and path, in no particular order.

    Raises:
        MirrorError: The package holds a link, a special file or a file with more than one link.
    """
    for root, directories, files in os.walk(directory, followlinks=False):
        base = Path(root)
        for name in [*directories, *files]:
            path = base / name
            status = path.lstat()
            if stat.S_ISDIR(status.st_mode):
                continue
            if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
                msg = f"{path.relative_to(directory)} is not a plain file"
                raise MirrorError(msg)
            yield path.relative_to(directory).as_posix(), path


def _file_digest(path: Path) -> str:
    """The hex SHA-256 of one file, opened without following a link.

    Args:
        path: The file.

    Returns:
        The digest in lowercase hex.
    """
    digest = hashlib.sha256()
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def package_hash(directory: Path) -> str:
    """The `h1:` hash of an unpacked provider package, as the engine computes it.

    It is Go's `dirhash.Hash1`: the SHA-256 of one `<sha256>  <name>` line per
    file, sorted by name, base64 encoded.

    Args:
        directory: The unpacked package.

    Returns:
        The hash, prefixed `h1:`.

    Raises:
        MirrorError: The package is not a directory of plain files.
    """
    if not _is_plain_directory(directory):
        msg = f"{directory.name} is not a directory"
        raise MirrorError(msg)
    summary = hashlib.sha256()
    for name, path in sorted(_package_files(directory)):
        if "\n" in name:
            msg = "a package file name holds a newline"
            raise MirrorError(msg)
        summary.update(f"{_file_digest(path)}  {name}\n".encode())
    return "h1:" + base64.b64encode(summary.digest()).decode()


def hash_key(package: str) -> str | None:
    """The hex form of an `h1:` hash, safe in an object key, or None when it is malformed.

    Args:
        package: An `h1:` hash.

    Returns:
        The 64 character hex digest, or None.
    """
    try:
        digest = base64.b64decode(package.removeprefix("h1:"), validate=True)
    except (binascii.Error, ValueError):
        return None
    return digest.hex() if package.startswith("h1:") and len(digest) == SHA256_DIGEST_BYTES else None


def _is_plain_directory(path: Path) -> bool:
    """Whether a path is a directory and not a link to one.

    Args:
        path: The path.

    Returns:
        True for a real directory.
    """
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except OSError:
        return False


def _within(root: Path, relative: str) -> Path | None:
    """`root / relative` when no component between them is a link, else None.

    Args:
        root: A directory.
        relative: A slash separated path under it.

    Returns:
        The joined path, or None when a component is missing or a link.
    """
    path = root
    for part in relative.split("/"):
        path = path / part
        if not _is_plain_directory(path):
            return None
    return path


def cli_config(mirror_directory: Path, addresses: Sequence[str]) -> str:
    """A CLI configuration installing `addresses` from the mirror alone and the rest directly.

    Args:
        mirror_directory: The unpacked filesystem mirror.
        addresses: The provider source addresses the mirror holds.

    Returns:
        The configuration's HCL.
    """
    listed = ", ".join(json.dumps(address) for address in sorted(addresses))
    return (
        "provider_installation {\n"
        "  filesystem_mirror {\n"
        f"    path    = {json.dumps(str(mirror_directory))}\n"
        f"    include = [{listed}]\n"
        "  }\n"
        "  direct {\n"
        f"    exclude = [{listed}]\n"
        "  }\n"
        "}\n"
    )


class ProviderMirror:
    """Restores locked providers from, and captures installed ones into, an S3 bucket."""

    def __init__(
        self,
        client: S3Client,
        bucket: str,
        log: Callable[[str], None],
        target: str | None = None,
        source: PackageSource | None = None,
    ) -> None:
        """Bind the mirror to a bucket.

        Args:
            client: An S3 client allowed to read and write under `KEY_PREFIX`.
            bucket: The mirror bucket.
            log: Where progress and best effort failures are reported.
            target: The provider platform, this host's when None.
            source: Where a locked provider the bucket lacks is fetched from, none when None.
        """
        self._client = client
        self._bucket = bucket
        self._log = log
        self._target = target or target_platform()
        self._source = source

    def key(self, provider: LockedProvider, package: str) -> str | None:
        """The object key a provider package is kept under.

        Args:
            provider: The locked provider.
            package: One of its `h1:` hashes.

        Returns:
            The key, or None when the hash is malformed.
        """
        digest = hash_key(package)
        if digest is None:
            return None
        return f"{KEY_PREFIX}/{provider.package_path(self._target)}/{digest}.tar.gz"

    def _mirrored(self, providers: Sequence[LockedProvider]) -> list[LockedProvider]:
        """The providers from a public registry, which are the only ones the mirror keeps.

        Args:
            providers: The lock file's providers.

        Returns:
            Those whose host the mirror keeps.
        """
        return [provider for provider in providers if provider.host in MIRRORED_HOSTS]

    def restore(self, working_directory: Path, run_directory: Path) -> dict[str, str]:
        """Unpack every locked provider the bucket holds and point `init` at them.

        Args:
            working_directory: Where the lock file is.
            run_directory: A directory only the runner writes, which the engine user can traverse.

        Returns:
            The `TF_CLI_CONFIG_FILE` variable for `init`, empty when nothing was restored.
        """
        mirror_directory = run_directory / "provider-mirror"
        restored: list[str] = []
        for provider in self._mirrored(read_lock_file(working_directory)):
            try:
                if self._restore_one(provider, mirror_directory, run_directory):
                    restored.append(provider.address)
            except (BotoCoreError, ClientError, OSError, tarfile.TarError, MirrorError) as error:
                self._log(f"provider mirror skipped {provider.address} {provider.version}: {type(error).__name__}")
        if not restored:
            return {}
        config = run_directory / "provider-mirror.tfrc"
        config.write_text(cli_config(mirror_directory, restored))
        config.chmod(0o644)
        self._log(f"provider mirror restored {len(restored)} provider(s): {', '.join(sorted(restored))}")
        return {CLI_CONFIG_VARIABLE: str(config)}

    def _restore_one(self, provider: LockedProvider, mirror_directory: Path, run_directory: Path) -> bool:
        """Unpack one provider from the first of its locked hashes the bucket holds, else from the source.

        Args:
            provider: The locked provider.
            mirror_directory: The filesystem mirror's root.
            run_directory: Where the download is staged.

        Returns:
            Whether a package was unpacked and hashed to its key.
        """
        destination = mirror_directory / provider.package_path(self._target)
        for package in provider.hashes:
            key = self.key(provider, package)
            if key is None:
                continue
            with tempfile.NamedTemporaryFile(dir=run_directory, suffix=".tar.gz") as staged:
                try:
                    self._client.download_fileobj(self._bucket, key, staged)
                except ClientError:
                    continue
                staged.flush()
                shutil.rmtree(destination, ignore_errors=True)
                destination.mkdir(mode=0o755, parents=True)
                with tarfile.open(staged.name, "r:gz") as archive:
                    archive.extractall(destination, filter="data")
            if package_hash(destination) == package:
                return True
            shutil.rmtree(destination, ignore_errors=True)
            self._log(f"provider mirror discarded {provider.address} {provider.version}: its files do not match")
        return self._restore_from_source(provider, destination, run_directory)

    def _restore_from_source(self, provider: LockedProvider, destination: Path, run_directory: Path) -> bool:
        """Fetch one provider the bucket lacks from the source into the mirror, and keep it in the bucket.

        Args:
            provider: The locked provider.
            destination: Its directory in the filesystem mirror.
            run_directory: Where the upload is staged.

        Returns:
            Whether a verified package was unpacked.
        """
        if self._source is None:
            return False
        shutil.rmtree(destination, ignore_errors=True)
        try:
            package = self._source.fetch(provider, self._target, destination)
        except MirrorError as error:
            shutil.rmtree(destination, ignore_errors=True)
            self._log(f"provider mirror could not fetch {provider.address} {provider.version}: {error}")
            return False
        self._log(f"provider mirror fetched {provider.address} {provider.version} from its release downloads")
        key = self.key(provider, package)
        if key is not None:
            try:
                self._upload(key, destination, run_directory)
            except (BotoCoreError, ClientError, OSError, tarfile.TarError, MirrorError) as error:
                self._log(f"provider mirror did not keep {provider.address} {provider.version}: {type(error).__name__}")
        return True

    def seed(self, providers: Sequence[LockedProvider], run_directory: Path) -> list[SeedResult]:
        """Fetch every public locked provider the bucket lacks from the source and keep it.

        Args:
            providers: The locked providers, from any number of lock files.
            run_directory: Where packages are unpacked and staged.

        Returns:
            One result per public provider, in the order given.

        Raises:
            MirrorError: The mirror has no source to fetch from.
        """
        if self._source is None:
            msg = "seeding needs a package source"
            raise MirrorError(msg)
        results: list[SeedResult] = []
        for provider in self._mirrored(providers):
            try:
                results.append(self._seed_one(provider, self._source, run_directory))
            except (BotoCoreError, ClientError, OSError, tarfile.TarError, MirrorError) as error:
                results.append(SeedResult(provider, "failed", str(error) or type(error).__name__))
        return results

    def _seed_one(self, provider: LockedProvider, source: PackageSource, run_directory: Path) -> SeedResult:
        """Keep one locked provider in the bucket unless one of its locked hashes is already there.

        Args:
            provider: The locked provider.
            source: Where the package is fetched from.
            run_directory: Where the package is unpacked and staged.

        Returns:
            The result for this provider.
        """
        for package in provider.hashes:
            key = self.key(provider, package)
            if key is not None and self._exists(key):
                return SeedResult(provider, "present", key)
        with tempfile.TemporaryDirectory(dir=run_directory) as scratch:
            destination = Path(scratch) / "package"
            package = source.fetch(provider, self._target, destination)
            key = self.key(provider, package)
            if key is None:
                return SeedResult(provider, "failed", f"{package} is not a well formed hash")
            self._upload(key, destination, run_directory)
        return SeedResult(provider, "seeded", key)

    def capture(self, working_directory: Path, cache_directory: Path, run_directory: Path) -> int:
        """Upload every locked provider package `init` left in the plugin cache that the bucket lacks.

        Run it only after `init` succeeded and the engine user was swept, so
        nothing changes the cache while it is read.

        Args:
            working_directory: Where the lock file `init` wrote is.
            cache_directory: The engine's plugin cache.
            run_directory: Where the archive is staged.

        Returns:
            How many packages were uploaded.
        """
        uploaded = 0
        for provider in self._mirrored(read_lock_file(working_directory)):
            try:
                uploaded += self._capture_one(provider, cache_directory, run_directory)
            except (BotoCoreError, ClientError, OSError, tarfile.TarError, MirrorError) as error:
                self._log(f"provider mirror did not keep {provider.address} {provider.version}: {type(error).__name__}")
        if uploaded:
            self._log(f"provider mirror kept {uploaded} new provider package(s)")
        return uploaded

    def _capture_one(self, provider: LockedProvider, cache_directory: Path, run_directory: Path) -> int:
        """Upload one provider's cached package when it hashes to a locked hash the bucket lacks.

        Args:
            provider: The locked provider.
            cache_directory: The engine's plugin cache.
            run_directory: Where the archive is staged.

        Returns:
            1 when the package was uploaded, else 0.
        """
        source = _within(cache_directory, provider.package_path(self._target))
        if source is None:
            return 0
        package = package_hash(source)
        key = self.key(provider, package) if package in provider.hashes else None
        if key is None or self._exists(key):
            return 0
        self._upload(key, source, run_directory)
        return 1

    def _upload(self, key: str, package_directory: Path, run_directory: Path) -> None:
        """Pack an unpacked provider package and upload it under a key.

        Args:
            key: The object key.
            package_directory: The unpacked package.
            run_directory: Where the archive is staged.
        """
        with tempfile.NamedTemporaryFile(dir=run_directory, suffix=".tar.gz") as staged:
            with tarfile.open(fileobj=staged, mode="w:gz") as archive:
                for name, path in sorted(_package_files(package_directory)):
                    _add_file(archive, name, path)
            staged.flush()
            staged.seek(0)
            self._client.upload_fileobj(staged, self._bucket, key)

    def _exists(self, key: str) -> bool:
        """Whether the bucket already holds a key.

        Args:
            key: The object key.

        Returns:
            True when it does.

        Raises:
            ClientError: The bucket refused the check for a reason other than a missing key.
        """
        try:
            self._client.head_object(Bucket=self._bucket, Key=key)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return False
            raise
        return True


def _add_file(archive: tarfile.TarFile, name: str, path: Path) -> None:
    """Add one file to an archive from a descriptor opened without following a link.

    Args:
        archive: The archive being written.
        name: The file's name in the archive.
        path: The file.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as handle:
        status = os.fstat(handle.fileno())
        info = tarfile.TarInfo(name)
        info.size = status.st_size
        info.mode = 0o755 if status.st_mode & stat.S_IXUSR else 0o644
        info.mtime = 0
        archive.addfile(info, handle)

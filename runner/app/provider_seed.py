r"""Seed the provider mirror with every provider some lock files select, from the publishers' release downloads.

Run it with an operator's SSO profile against a plane's mirror bucket:

    AWS_PROFILE=WebbPulse-Terraform-Production/AdministratorAccess \\
        uv run python -m app.provider_seed --bucket <bucket> path/to/.terraform.lock.hcl \\
        --git ../../WebbPulse-Platform@origin/main

Each lock file is given as a path, or read from every `.terraform.lock.hcl`
committed at a git ref with `--git <repository>@<ref>`. Providers the bucket
already holds are left alone, so it is safe to run again. HashiCorp's keyring
is read from `ENGINE_KEYRING_DIRECTORY`, as in the runner image.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import boto3
import httpx

from app.provider_mirror import LockedProvider, ProviderMirror, SeedResult, parse_lock_file
from app.provider_release import ReleaseSource

if TYPE_CHECKING:
    from collections.abc import Sequence

LOCK_FILE_NAME = ".terraform.lock.hcl"


def merge(providers: Sequence[LockedProvider]) -> list[LockedProvider]:
    """One entry per provider version, trusting every hash any lock file records for it.

    Args:
        providers: Locked providers from any number of lock files.

    Returns:
        The merged providers, sorted by address and version.
    """
    merged: dict[tuple[str, str], LockedProvider] = {}
    for provider in providers:
        key = (provider.address, provider.version)
        known = merged.get(key)
        if known is None:
            merged[key] = provider
            continue
        merged[key] = LockedProvider(
            provider.address,
            provider.version,
            tuple(dict.fromkeys([*known.hashes, *provider.hashes])),
            tuple(dict.fromkeys([*known.archives, *provider.archives])),
        )
    return [merged[key] for key in sorted(merged)]


def git_lock_files(spec: str) -> list[str]:
    """The text of every lock file committed at a git ref, outside `.terraform` and worktree directories.

    Args:
        spec: `<repository path>@<ref>`.

    Returns:
        Each lock file's contents.

    Raises:
        ValueError: The spec has no `@`.
        subprocess.CalledProcessError: git could not read the ref.
    """
    repository, separator, ref = spec.rpartition("@")
    if not separator or not repository or not ref:
        msg = f"{spec} is not <repository>@<ref>"
        raise ValueError(msg)
    listing = subprocess.run(  # noqa: S603
        ["git", "-C", repository, "ls-tree", "-r", "--name-only", ref],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    names = [
        name
        for name in listing
        if Path(name).name == LOCK_FILE_NAME and ".terraform" not in Path(name).parts[:-1] and ".claude" not in name
    ]
    return [
        subprocess.run(  # noqa: S603
            ["git", "-C", repository, "show", f"{ref}:{name}"],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for name in names
    ]


def report(results: Sequence[SeedResult]) -> int:
    """Print one line per provider and a summary.

    Args:
        results: The seed results.

    Returns:
        0 when nothing failed, else 1.
    """
    for result in results:
        print(f"{result.outcome:8} {result.provider.address} {result.provider.version}: {result.detail}")  # noqa: T201
    failed = sum(result.outcome == "failed" for result in results)
    seeded = sum(result.outcome == "seeded" for result in results)
    present = len(results) - seeded - failed
    print(f"{len(results)} provider version(s): {seeded} seeded, {present} present, {failed} failed")  # noqa: T201
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    """Seed a mirror bucket from the command line.

    Args:
        argv: The arguments, `sys.argv[1:]` when None.

    Returns:
        The process exit code.
    """
    parser = argparse.ArgumentParser(prog="python -m app.provider_seed", description=__doc__)
    parser.add_argument("--bucket", required=True, help="the provider mirror bucket")
    parser.add_argument("--region", default="us-west-2", help="the bucket's region")
    parser.add_argument("--target", default="linux_arm64", help="the runner platform to seed")
    parser.add_argument("--git", action="append", default=[], help="<repository>@<ref> to read lock files from")
    parser.add_argument("lock_files", nargs="*", type=Path, help="lock files to read")
    arguments = parser.parse_args(argv)
    texts = [path.read_text() for path in arguments.lock_files]
    for spec in arguments.git:
        texts.extend(git_lock_files(spec))
    providers = merge([provider for text in texts for provider in parse_lock_file(text)])
    client = boto3.session.Session(region_name=arguments.region).client("s3")  # pyright: ignore[reportUnknownMemberType]
    with httpx.Client() as http, tempfile.TemporaryDirectory() as scratch:
        mirror = ProviderMirror(client, arguments.bucket, print, arguments.target, ReleaseSource(http))
        return report(mirror.seed(providers, Path(scratch)))


if __name__ == "__main__":
    sys.exit(main())

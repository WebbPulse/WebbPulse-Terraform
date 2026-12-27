"""Which paths and repository names a policy set may carry.

The runner joins `policies_path` onto an unpacked bundle, and a repository value
becomes part of a clone URL, so a value that climbs out of either is refused where it
is written and again where it is read, before anything is fetched or unpacked.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Final

REPOSITORY_PATTERN: Final = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
PARENT: Final = ".."
UNSAFE_CHARACTERS: Final = re.compile(r"[\x00-\x1f\x7f\\]")
"""Control characters and the backslash, which some tools read as a separator."""


def is_safe_policies_path(value: str) -> bool:
    """Whether a path stays inside the directory it is joined to.

    Args:
        value: The path as sent or stored. Empty names the directory itself.

    Returns:
        False for an absolute path, one with a `..` segment, or one with a backslash
        or control character.
    """
    path = PurePosixPath(value)
    return not path.is_absolute() and PARENT not in path.parts and UNSAFE_CHARACTERS.search(value) is None


def is_safe_repository(value: str) -> bool:
    """Whether a value names one repository as `owner/name` and nothing else.

    Args:
        value: The repository as sent or stored.

    Returns:
        False for anything but two plain segments, or when `..` appears or a segment is `.`.
    """
    return REPOSITORY_PATTERN.fullmatch(value) is not None and PARENT not in value and "." not in value.split("/")


__all__ = ["is_safe_policies_path", "is_safe_repository"]

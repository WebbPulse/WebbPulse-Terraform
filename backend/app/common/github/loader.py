"""The GitHub App settings, read from the `app` secret at most `TTL_SECONDS` old.

The secret is read through `webbpulse.security.app_secrets` with a TTL, so a warm
function sees App credentials written after its cold start within a minute. A secret
that does not exist yet is cached as empty for the same time, so a page polling an
unconfigured App costs one read a minute. `invalidate` drops the cached read at once,
for the function that just wrote it.
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING, Final

from webbpulse.integrations.github import GitHubAppSettings, load_github_app_settings
from webbpulse.security import app_secrets, invalidate_secret

if TYPE_CHECKING:
    from collections.abc import Callable

TTL_SECONDS: Final = 60.0


def github_app_settings(
    secret_arn: str,
    *,
    region_name: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    ttl_seconds: float = TTL_SECONDS,
) -> GitHubAppSettings:
    """Resolve the App settings for `secret_arn` from a read at most `ttl_seconds` old.

    A non-empty environment variable wins over the secret key of the same name, so a
    local run can override a deployed value. An empty `secret_arn` reads the environment
    alone, which is the local path.

    Args:
        secret_arn: The `app` secret holding the App id and private key, or "" for none.
        region_name: Region for the shared Secrets Manager client.
        clock: The monotonic clock the TTL is measured on, for tests.
        ttl_seconds: The oldest cached read of the secret to accept, in seconds.

    Returns:
        The validated App settings.

    Raises:
        GitHubNotConfigured: When neither the secret nor the environment carries a valid
            App id and private key; the message names keys, never values.
    """
    values = app_secrets(
        secret_arn,
        region_name=region_name,
        ttl_seconds=ttl_seconds,
        cache_misses=True,
        clock=clock,
    )
    overrides = {name: value for name, value in os.environ.items() if value.strip()}
    return load_github_app_settings("", environ={**values, **overrides})


def invalidate(secret_arn: str | None = None) -> None:
    """Forget the cached read of `secret_arn`, or of every secret.

    Args:
        secret_arn: The secret to forget, or None to forget them all.
    """
    invalidate_secret(secret_arn)

"""Reading a repository's releases and their assets through the App's installation.

Every call goes through `GitHubAppClient`, which retries a transient failure, sends
the installation token only to the API and follows an asset redirect without it,
and only to GitHub's own asset hosts. A missing or draft release is
`ReleaseNotFoundError`; any other failure is the retryable `ReleaseUnavailableError`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from webbpulse.integrations.github import GitHubAppClient, GitHubError, GitHubNotFound, Release

if TYPE_CHECKING:
    from pathlib import Path


class ReleaseUnavailableError(Exception):
    """GitHub did not answer about the release or hand over an asset, so the caller retries."""


class ReleaseNotFoundError(Exception):
    """The repository has no published release at the tag."""


def list_releases(
    app: GitHubAppClient, *, installation_id: int | str, repository: str, max_pages: int
) -> list[Release]:
    """Each release of `repository`, newest first, reading at most `max_pages` pages.

    Raises:
        ReleaseUnavailableError: The API refused or did not answer.
    """
    try:
        return app.list_releases(repository, max_pages=max_pages, installation_id=installation_id)
    except (GitHubError, ValueError) as error:
        msg = f"listing the releases of {repository} failed: {error}"
        raise ReleaseUnavailableError(msg) from error


def get_release(app: GitHubAppClient, *, installation_id: int | str, repository: str, tag: str) -> Release:
    """The published release of `repository` at `tag`.

    Raises:
        ReleaseNotFoundError: There is no such release, or it is still a draft.
        ReleaseUnavailableError: The API refused or did not answer.
    """
    try:
        release = app.get_release_by_tag(repository, tag, installation_id=installation_id)
    except (GitHubNotFound, ValueError) as error:
        raise ReleaseNotFoundError(tag) from error
    except GitHubError as error:
        msg = f"reading the release {tag} of {repository} failed: {error}"
        raise ReleaseUnavailableError(msg) from error
    if release.draft:
        raise ReleaseNotFoundError(tag)
    return release


def download_asset(  # noqa: PLR0913
    app: GitHubAppClient,
    *,
    installation_id: int | str,
    repository: str,
    asset_id: int | str,
    target: Path,
    max_bytes: int,
) -> str:
    """Fetch one release asset into `target`, returning its hex SHA-256.

    Raises:
        ReleaseUnavailableError: The API or the asset host refused, the redirect pointed
            somewhere unexpected, or the asset outgrew `max_bytes`.
    """
    try:
        download = app.download_release_asset(
            repository, asset_id, target, max_bytes=max_bytes, installation_id=installation_id
        )
    except (GitHubError, ValueError) as error:
        msg = f"fetching asset {asset_id} of {repository} failed: {error}"
        raise ReleaseUnavailableError(msg) from error
    return download.sha256


__all__ = ["ReleaseNotFoundError", "ReleaseUnavailableError", "download_asset", "get_release", "list_releases"]

"""Request and response models for the registry's module routes."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

MAX_MODULE_BYTES = 100_000_000
"""The ceiling on one module tarball."""

VersionStatus = Literal["pending", "published", "failed"]


class ModuleCreate(BaseModel):
    """A module to connect to a GitHub repository the App is installed on.

    Like HCP Terraform's publish from VCS: from then on a push of a `vX.Y.Z` or
    `X.Y.Z` tag to the repository publishes that version. The namespace is the
    repository owner. A name and provider left out come from a
    `terraform-<provider>-<name>` repository name.
    """

    vcs_repo: str = Field(min_length=3, max_length=200, pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    """The repository as `owner/name`."""
    name: str | None = Field(default=None, min_length=1, max_length=64)
    provider: str | None = Field(default=None, min_length=1, max_length=64)
    import_tags: bool = True
    """Import the repository's existing `vX.Y.Z` and `X.Y.Z` tags; false leaves them for a resync."""


class ModuleVersion(BaseModel):
    """One version of a module and where its publishing stands."""

    version: str
    status: VersionStatus
    error: str | None = None
    repository: str
    tag: str | None = None
    sha: str
    actor: str
    created_at: str
    published_at: str | None = None
    size_bytes: int | None = None


class Module(BaseModel):
    """One module and every version published or attempted for it, newest first."""

    namespace: str
    name: str
    provider: str
    source: str
    """The address a module block's `source` names, without the registry host."""
    vcs_repo: str | None = None
    """The connected repository; `None` for a module with versions but no connection."""
    created_at: str | None = None
    versions: list[ModuleVersion]


class ModuleInput(BaseModel):
    """One input variable, as a module page lists it."""

    name: str
    type: str | None = None
    description: str | None = None
    default: str | None = None
    """The default rendered as HCL; `None` when the input is required."""
    required: bool
    sensitive: bool = False


class ModuleOutput(BaseModel):
    """One output value."""

    name: str
    description: str | None = None
    sensitive: bool = False


class ModuleProvider(BaseModel):
    """One provider requirement from `required_providers`."""

    name: str
    source: str | None = None
    version: str | None = None


class ModuleResource(BaseModel):
    """One managed resource the module declares."""

    type: str
    name: str


class Submodule(BaseModel):
    """A module under `modules/`, which a source reaches with `//modules/<name>`."""

    name: str
    path: str
    readme: str | None = None
    inputs: list[ModuleInput]
    outputs: list[ModuleOutput]
    providers: list[ModuleProvider]
    resources: list[ModuleResource]


class ModuleDocs(BaseModel):
    """What a published version documents, read from its tarball when it published."""

    readme: str | None = None
    inputs: list[ModuleInput]
    outputs: list[ModuleOutput]
    providers: list[ModuleProvider]
    resources: list[ModuleResource]
    submodules: list[Submodule]
    parse_errors: list[str]
    """Files left out because they did not parse or passed the size bounds."""


class ModuleVersionDetail(BaseModel):
    """One version of a module with its documentation, for the module page."""

    namespace: str
    name: str
    provider: str
    source: str
    vcs_repo: str | None = None
    created_at: str | None = None
    version: ModuleVersion
    docs: ModuleDocs | None = None
    """`None` for a version not published, or whose documentation could not be read."""


class ModuleSync(BaseModel):
    """A queued import of a module's existing tags."""

    source: str
    delivery: str
    """The id the sync and every tag message it queues carry, for tracing."""


class ModuleList(BaseModel):
    """Every module in the registry."""

    modules: list[Module]


__all__ = [
    "MAX_MODULE_BYTES",
    "Module",
    "ModuleCreate",
    "ModuleDocs",
    "ModuleInput",
    "ModuleList",
    "ModuleOutput",
    "ModuleProvider",
    "ModuleResource",
    "ModuleSync",
    "ModuleVersion",
    "ModuleVersionDetail",
    "Submodule",
    "VersionStatus",
]

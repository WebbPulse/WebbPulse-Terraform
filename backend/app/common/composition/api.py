"""The API function's entrypoint: every domain's routes on one application under the Lambda Web Adapter.

Root A (`app.py`) serves the same surface for local work and the suite, but it is
built at import, before any tracing is configured, and it carries the local
authorizer hook. This is its deployable twin: the same `DOMAINS`, through the same
`build_domain_app`, with no local authorizer, and served by `domain_entrypoint`'s
`main`, which configures JSON logging, then tracing, then checks every domain's
secrets before building, exactly as each domain function's entrypoint does.

`backend/run.sh` runs this module, and `webbpulse.lambda_entry.run_uvicorn` binds
`AWS_LWA_PORT`, the port the adapter's readiness check polls.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from webbpulse.composition import Domain, check_secrets, domain_entrypoint

from .permissions import permissions_router
from .settings import Settings, get_settings
from .wiring import DOMAINS, SERVICE_NAME_TEMPLATE, build_domain_app

if TYPE_CHECKING:  # pragma: no cover
    from fastapi import FastAPI

API: Final = Domain(
    name="api",
    title="WebbPulse Terraform control plane",
    service_name_template=SERVICE_NAME_TEMPLATE,
)
"""The API function's descriptor, which names its service and serves every registry row."""


def build_app(settings: Settings | None = None) -> FastAPI:
    """Every domain's routers on one application, without the local authorizer.

    Args:
        settings: The settings to build against; the process settings when omitted.

    Returns:
        The whole surface, in `wiring.DOMAINS` order, and the deploy's permission probe.
    """
    app = build_domain_app(
        list(DOMAINS.values()),
        settings=settings,
        title=API.app_title,
        service_name=API.service_name,
        description="Workspaces, variables, config versions and runs.",
    )
    app.include_router(permissions_router(settings or get_settings()))
    return app


def _build(domain: Domain) -> FastAPI:  # noqa: ARG001
    """Build the whole surface for `domain_entrypoint`, which hands over the API descriptor.

    Args:
        domain: The API descriptor, which carries no routers of its own.

    Returns:
        The whole surface against the process settings.
    """
    return build_app()


def _check(domain: Domain, settings: Settings) -> tuple[str, ...]:  # noqa: ARG001
    """Check the secrets every served domain names, not only the API descriptor's.

    Args:
        domain: The API descriptor.
        settings: The process settings.

    Returns:
        The secret names that were checked.
    """
    return check_secrets(DOMAINS.values(), settings)


_, main = domain_entrypoint(API, build=_build, settings=get_settings, check=_check)

if __name__ == "__main__":
    main()

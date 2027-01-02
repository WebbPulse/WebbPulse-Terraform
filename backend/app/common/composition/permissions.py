"""The deploy's permission probe: can this function's role read every table it is configured with?

A release can ship code that reads a new table while the grant on that table is
still propagating through IAM. The deploy invokes the new version with this path
before any alias moves, so the old version keeps serving until the grant works.
The path is not declared on API Gateway, so only a direct invoke reaches it.

One read per table stands for the table's whole grant, because Terraform grants
every action on every table in a single policy. A new table is covered as soon as
it is added to `physical_names`.
"""

from __future__ import annotations

import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from webbpulse.dynamodb import Repository

from app.common.db.repositories import physical_names

if TYPE_CHECKING:  # pragma: no cover
    from .settings import Settings

_log = logging.getLogger(__name__)

PERMISSIONS_PATH: Final = "/health/permissions"
"""The path the deploy invokes the new version with."""

NOT_READY_CODES: Final = frozenset({"AccessDeniedException", "ResourceNotFoundException"})
"""The DynamoDB errors that prove a grant or a table is missing."""


def _probe(physical_name: str, settings: Settings) -> str | None:
    """Read at most one item from a table.

    Args:
        physical_name: The table's deployed name.
        settings: The settings naming the region and the endpoint.

    Returns:
        The error's name, or `None` when the read worked.
    """
    repository = Repository(
        physical_name,
        prefix="",
        region_name=settings.AWS_REGION_NAME or None,
        endpoint_url=settings.dynamodb_endpoint_url,
    )
    try:
        repository.table.scan(Limit=1)
    except ClientError as error:
        return str(error.response.get("Error", {}).get("Code", "")) or type(error).__name__
    except BotoCoreError as error:
        return type(error).__name__
    return None


def permissions_router(settings: Settings) -> APIRouter:
    """A router exposing the permission probe, left out of the OpenAPI document.

    Args:
        settings: The settings naming the tables to read.

    Returns:
        The router, whose one route answers 503 only while a table is proven denied
        or missing. Any other failure is reported and logged but answers 200, so a
        throttle never holds a deploy. The body names logical tables only.
    """
    router = APIRouter()

    @router.get(PERMISSIONS_PATH, include_in_schema=False)
    def check_permissions() -> JSONResponse:
        """Read every configured table once and report the ones that failed."""
        failed: dict[str, str] = {}
        for logical_name, physical_name in physical_names(settings).items():
            code = _probe(physical_name, settings)
            if code is not None:
                failed[logical_name] = code
        ready = NOT_READY_CODES.isdisjoint(failed.values())
        if failed:
            _log.warning("permission probe failed", extra={"event": "permission_probe.failed", "tables": failed})
        return JSONResponse(
            {"status": "ok" if ready else "not_ready", "failed": failed},
            status_code=HTTPStatus.OK if ready else HTTPStatus.SERVICE_UNAVAILABLE,
        )

    return router


__all__ = ["NOT_READY_CODES", "PERMISSIONS_PATH", "permissions_router"]

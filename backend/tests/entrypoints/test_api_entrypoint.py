"""The API function's entrypoint, which serves Root A's whole surface under the adapter.

It must serve exactly what Root A serves, answer the adapter's readiness path, and
carry none of Root A's local-only wiring.
"""

from __future__ import annotations

import stat
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from app.common.composition import api

if TYPE_CHECKING:
    from fastapi import FastAPI

    from app.common.composition.settings import Settings

RUN_SH = Path(__file__).resolve().parents[2] / "run.sh"


def _paths(app: FastAPI) -> set[str]:
    """Every route path an app documents, read after startup."""
    with TestClient(app) as client:
        return set(client.get("/openapi.json").json()["paths"])


def test_the_api_serves_the_whole_surface(app: FastAPI, settings: Settings) -> None:
    """The API function's routes are Root A's routes."""
    assert _paths(api.build_app(settings)) == _paths(app)


def test_the_api_answers_the_readiness_path(settings: Settings) -> None:
    """The adapter polls `/health` before it forwards anything."""
    with TestClient(api.build_app(settings)) as client:
        assert client.get("/health").status_code == 200


def test_the_api_names_its_own_service() -> None:
    """Terraform sets `SERVICE_NAME` to the same string."""
    assert api.API.service_name == "webbpulse-terraform-api"


@pytest.mark.usefixtures("settings")
def test_main_serves_the_whole_surface(monkeypatch: pytest.MonkeyPatch) -> None:
    """`main` hands uvicorn the whole surface rather than an empty API descriptor's app."""
    served: list[FastAPI] = []
    monkeypatch.setattr("webbpulse.lambda_entry.run_uvicorn", served.append)
    monkeypatch.setattr("webbpulse.composition.configure_logging", lambda *_args, **_kwargs: None)

    api.main()

    assert len(served) == 1
    assert "/api/v1/workspaces" in _paths(served[0])


def test_run_sh_starts_the_api_entrypoint() -> None:
    """The zip function's handler is `run.sh`, which must be executable and exec this module."""
    assert RUN_SH.stat().st_mode & stat.S_IXUSR
    assert "exec python -m app.common.composition.api" in RUN_SH.read_text()

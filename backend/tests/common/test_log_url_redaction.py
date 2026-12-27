"""A plan or apply log token reaches no access log, span or log line (TF-427)."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from webbpulse.http import create_app

from app.common.composition.wiring import build_domain_app
from app.common.core.log_url_redaction import (
    HTTP_LOGGER,
    LogUrlSpanMiddleware,
    LogUrlTokenFilter,
    install_log_filter,
    redact_log_tokens,
)

if TYPE_CHECKING:
    from fastapi import FastAPI

TERRAFORM: Path = Path(__file__).resolve().parents[3] / "terraform"

TOKEN: str = "1766900000.q7Zk-example_signature"  # noqa: S105

LOG_PATHS: tuple[str, ...] = (f"/api/v2/plans/plan-1/logs/{TOKEN}", f"/api/v2/applies/apply-1/logs/{TOKEN}")


def _failing_app() -> FastAPI:
    """An application on the shared error handlers whose log routes always raise."""
    app = create_app(title="redaction", version="0")

    @app.get("/api/v2/{kind}/{phase_id}/logs/{token}")
    def read_log(kind: str, phase_id: str, token: str) -> None:
        """Fail the way an unforeseen fault would."""
        msg = f"{kind} {phase_id} failed after {len(token)} characters"
        raise RuntimeError(msg)

    app.add_middleware(LogUrlSpanMiddleware)
    return app


def test_the_api_access_log_records_the_route_and_never_the_path() -> None:
    """The stage's format names the route template and no variable holding the raw path."""
    source = (TERRAFORM / "apigateway.tf").read_text()
    module = re.search(r'module "api" \{(.*?)\n\}', source, re.DOTALL)
    assert module is not None
    declared = re.search(r"access_log_format = \{(.*?)\n  \}", module.group(1), re.DOTALL)
    assert declared is not None
    fields = dict(re.findall(r'(\w+)\s*=\s*"([^"]+)"', declared.group(1)))
    assert fields["routeKey"] == "$context.routeKey"
    assert not [value for value in fields.values() if "path" in value.lower()]


@pytest.mark.parametrize("path", LOG_PATHS)
def test_a_log_url_keeps_its_phase_and_loses_its_token(path: str) -> None:
    """Only the token goes, wherever the URL is quoted."""
    text = redact_log_tokens(f"GET https://api.example.com{path}?limit=10&offset=0 failed")
    assert TOKEN not in text
    assert text.endswith("/logs/{token}?limit=10&offset=0 failed")


def test_other_paths_are_left_alone() -> None:
    """A path with no log token reads as it was."""
    path = "/api/v1/runs/run-1/logs"
    assert redact_log_tokens(path) == path


@pytest.mark.parametrize("path", LOG_PATHS)
def test_no_exported_span_carries_the_token(path: str) -> None:
    """The server span is exported with the template's placeholder in every URL attribute."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = _failing_app()
    FastAPIInstrumentor.instrument_app(app, tracer_provider=provider)
    TestClient(app, raise_server_exceptions=False).get(path, params={"limit": 10})
    exported = "".join(span.to_json() for span in exporter.get_finished_spans())
    assert "/logs/{token}" in exported
    assert TOKEN not in exported


@pytest.mark.parametrize("path", LOG_PATHS)
def test_an_unhandled_error_logs_no_token(path: str, caplog: pytest.LogCaptureFixture) -> None:
    """The shared 500 handler's record names the phase without its token."""
    install_log_filter()
    with caplog.at_level(logging.INFO, logger=HTTP_LOGGER):
        response = TestClient(_failing_app(), raise_server_exceptions=False).get(path)
    assert response.status_code == 500
    fields = [str(record.__dict__) for record in caplog.records if record.name == HTTP_LOGGER]
    assert any("/logs/{token}" in field for field in fields)
    assert not [field for field in fields if TOKEN in field]


def test_the_runs_application_installs_both_guards() -> None:
    """The deployed composition carries the middleware and exactly one filter."""
    app = build_domain_app("runs")
    build_domain_app("runs")
    assert LogUrlSpanMiddleware in [middleware.cls for middleware in app.user_middleware]
    filters = logging.getLogger(HTTP_LOGGER).filters
    assert sum(isinstance(existing, LogUrlTokenFilter) for existing in filters) == 1

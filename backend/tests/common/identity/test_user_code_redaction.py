"""A device login's user code reaches no span or log line (TF-433)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from webbpulse.identity import device_grant

from app.common.composition.settings import reset_settings_cache
from app.common.composition.wiring import build_domain_app

if TYPE_CHECKING:
    import io
    from collections.abc import Iterator

    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

USER_CODE: str = "BCDF-GHJK"


@pytest.fixture
def device_client(
    monkeypatch: pytest.MonkeyPatch, identity_environment: None, spans: InMemorySpanExporter
) -> Iterator[TestClient]:
    """The deployed workspaces application with device login on, traced into `spans`.

    The test client's own request log is silenced, since the deployed function has none.
    """
    del identity_environment, spans
    monkeypatch.setattr(logging.getLogger("httpx2"), "disabled", True)
    monkeypatch.setenv("IDENTITY_DEVICE_GRANT_ENABLED", "true")
    monkeypatch.setenv("IDENTITY_FRONTEND_BASE_URL", "https://terraform.example.test")
    reset_settings_cache()
    yield TestClient(build_domain_app("workspaces"), raise_server_exceptions=False, follow_redirects=False)
    reset_settings_cache()


def assert_recorded_without_the_code(spans: InMemorySpanExporter, log_output: io.StringIO) -> None:
    """The request was traced and logged, the rest of its query was kept, and the code was not."""
    exported = "".join(span.to_json() for span in spans.get_finished_spans())
    logged = log_output.getvalue()
    assert "/api/auth/device" in exported
    assert "hint=kept" in exported
    assert "/api/auth/device" in logged
    assert USER_CODE not in exported
    assert USER_CODE not in logged


@pytest.mark.parametrize("name", ["user_code", "user%5Fcode"])
def test_opening_a_device_login_records_no_user_code(
    name: str, device_client: TestClient, spans: InMemorySpanExporter, log_output: io.StringIO
) -> None:
    """The route still reads the code and carries it through sign-in, but records it nowhere."""
    response = device_client.get(f"/api/auth/device?{name}={USER_CODE}&hint=kept")
    assert response.status_code == 302
    assert USER_CODE in response.headers["location"]
    assert_recorded_without_the_code(spans, log_output)


def test_a_failed_device_login_page_records_no_user_code(
    device_client: TestClient,
    spans: InMemorySpanExporter,
    log_output: io.StringIO,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unhandled fault on the page logs and traces the error without the code."""

    def fail(_: str) -> str:
        """Fail the way an unforeseen fault would."""
        msg = "unforeseen"
        raise RuntimeError(msg)

    monkeypatch.setattr(device_grant, "normalize_user_code", fail)
    response = device_client.get(f"/api/auth/device?user_code={USER_CODE}&hint=kept")
    assert response.status_code == 500
    assert_recorded_without_the_code(spans, log_output)

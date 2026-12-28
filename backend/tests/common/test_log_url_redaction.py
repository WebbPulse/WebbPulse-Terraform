"""A plan or apply log token reaches no access log, span or log line (TF-427, TF-432)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from app.common.composition.settings import get_settings
from app.common.composition.wiring import build_domain_app
from app.domains.runs import tfe_runs

if TYPE_CHECKING:
    import io

    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

TERRAFORM: Path = Path(__file__).resolve().parents[3] / "terraform"

ULID: str = "01M4MERJW1XV5D79VDF213GY5V"

PHASES: tuple[str, ...] = (f"plans/plan-{ULID}", f"applies/apply-{ULID}")


def test_the_api_access_log_records_the_route_and_never_the_path() -> None:
    """The stage's format names the route template and no variable holding the raw path or query."""
    source = (TERRAFORM / "apigateway.tf").read_text()
    module = re.search(r'module "api" \{(.*?)\n\}', source, re.DOTALL)
    assert module is not None
    declared = re.search(r"access_log_format = \{(.*?)\n  \}", module.group(1), re.DOTALL)
    assert declared is not None
    fields = dict(re.findall(r'(\w+)\s*=\s*"([^"]+)"', declared.group(1)))
    assert fields["routeKey"] == "$context.routeKey"
    assert not [value for value in fields.values() if "path" in value.lower() or "query" in value.lower()]


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("suffix", ["", "/unrouted"])
def test_a_failed_log_read_exports_and_logs_no_token(
    phase: str,
    suffix: str,
    spans: InMemorySpanExporter,
    log_output: io.StringIO,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runs application keeps a signed token out of its spans and logs, routed or not."""

    def fail(*_: object) -> bool:
        """Fail the way an unforeseen fault would."""
        msg = "unforeseen"
        raise RuntimeError(msg)

    kind, _, phase_id = phase.partition("/")
    token = tfe_runs.log_token(phase_id, get_settings())
    monkeypatch.setattr(tfe_runs, "verify_log_token", fail)
    client = TestClient(build_domain_app("runs"), raise_server_exceptions=False)
    response = client.get(f"/api/v2/{phase}/logs/{token}{suffix}", params={"limit": 10})
    assert response.status_code == (404 if suffix else 500)
    exported = "".join(span.to_json() for span in spans.get_finished_spans())
    logged = log_output.getvalue()
    assert f"/api/v2/{kind}/" in exported
    assert f"/api/v2/{kind}/" in logged
    assert token not in exported
    assert token not in logged

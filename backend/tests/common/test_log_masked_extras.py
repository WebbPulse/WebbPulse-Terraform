"""The log fields an alarm or a person reads are not ones the formatter masks.

The package's formatter writes `[redacted]` for any extra named like a secret, `key`,
`state` and `code` among them. A metric filter on such a field would never match again,
and a dropped message would no longer say which object it was about.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from webbpulse.logging import JsonFormatter
from webbpulse.url_redaction import is_sensitive_name

from app.domains.registry.consumers import providers
from app.domains.runs.consumers import ingest
from tests.conftest import ARTIFACTS_BUCKET

if TYPE_CHECKING:
    from collections.abc import Callable

TERRAFORM: Path = Path(__file__).resolve().parents[3] / "terraform"

FILTER_FIELD: re.Pattern[str] = re.compile(r"\$\.([A-Za-z0-9_.]+)")


def filter_fields(source: str) -> list[str]:
    """Every log field a metric or subscription filter in one Terraform file selects on."""
    patterns = re.findall(r"^\s*(?:filter_)?pattern\s*=\s*(\".*\")\s*$", source, re.MULTILINE)
    return [part for pattern in patterns for field in FILTER_FIELD.findall(pattern) for part in field.split(".")]


def test_no_terraform_log_filter_reads_a_masked_field() -> None:
    """Each field an alarm depends on still reaches CloudWatch with its value."""
    fields = [name for path in sorted(TERRAFORM.glob("*.tf")) for name in filter_fields(path.read_text())]
    assert "event" in fields
    assert [name for name in fields if is_sensitive_name(name)] == []


def test_the_stuck_run_filter_matches_the_formatted_line() -> None:
    """The one field the stuck run alarm selects on comes out of the formatter unmasked."""
    event = re.search(r'stuck_runs_event\s*=\s*"([^"]+)"', (TERRAFORM / "stuck_runs.tf").read_text())
    assert event is not None
    record = logging.makeLogRecord({"msg": "stuck", "event": event.group(1), "state": "planning"})
    line = json.loads(JsonFormatter().format(record))
    assert line["event"] == event.group(1)
    assert line["state"] == "[redacted]"


def _ingest_record(key: str) -> dict[str, Any]:
    """A config ingest message as SQS hands it to the runs worker."""
    body = {"kind": ingest.INGEST_KIND, "bucket": ARTIFACTS_BUCKET, "key": key, "size": 1}
    return {"messageId": "m-1", "body": json.dumps(body)}


def _upload_record(key: str) -> dict[str, Any]:
    """A provider upload message as SQS hands it to the registry worker."""
    body = {"kind": providers.UPLOAD, "bucket": ARTIFACTS_BUCKET, "key": key}
    return {"messageId": "m-1", "body": json.dumps(body)}


@pytest.mark.parametrize(
    ("handle", "record", "event"),
    [
        (ingest.handle_record, _ingest_record, "runs.ingest.ignored"),
        (providers.handle_upload, _upload_record, "registry.upload.ignored"),
    ],
    ids=["ingest", "provider-upload"],
)
def test_an_ignored_object_is_named_in_the_log(
    caplog: pytest.LogCaptureFixture,
    handle: Callable[[dict[str, Any]], object],
    record: Callable[[str], dict[str, Any]],
    event: str,
) -> None:
    """The warning for a dropped message still says which object it was about."""
    with caplog.at_level(logging.WARNING):
        handle(record("elsewhere/object.txt"))
    lines = [json.loads(JsonFormatter().format(entry)) for entry in caplog.records]
    assert [line["object_key"] for line in lines if line.get("event") == event] == ["elsewhere/object.txt"]

"""The one-off backfill giving legacy config versions a source and a `vcs` map (TF-279)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import boto3
import pytest

from app.common.db import repositories
from app.common.db.tables import CONFIG_VERSIONS, RUNS, local_table_name
from scripts.backfill_config_version_provenance import backfill_source, backfill_vcs, vcs_from_run
from tests.conftest import ENVIRONMENT, REGION
from tests.domains.runs.aws_calls import recorded_operations, writes

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.service_resource import Table

REPO = "WebbPulse/example"
SHA = "b" * 40


def _table(logical: str) -> Table:
    """One of the plane's tables as a boto3 resource, the way the script is handed it."""
    return boto3.resource("dynamodb", region_name=REGION).Table(local_table_name(logical, ENVIRONMENT))


def _config_version(suffix: str, **fields: Any) -> str:
    """Store a config version row carrying only `fields` beyond its keys, and return its id."""
    config_version_id = f"cv-01M9F6SVKRX9CC5R6HTEZB16{suffix}"
    repositories.config_versions().put(
        {
            "config_version_id": config_version_id,
            "workspace_id": "ws-1",
            "key": f"configs/ws-1/{config_version_id}.tar.gz",
            "status": "uploaded",
            "size_bytes": 10,
            "created_at": "2026-10-06T05:00:00+00:00",
            **fields,
        }
    )
    return config_version_id


def _row(config_version_id: str) -> dict[str, Any]:
    """A stored config version row."""
    row = repositories.config_versions().get({"config_version_id": config_version_id})
    assert row is not None
    return row


def _run(run_id: str, config_version_id: str, vcs: dict[str, Any] | None) -> None:
    """Store a run row naming `config_version_id`, with `vcs` when given."""
    item: dict[str, Any] = {"run_id": run_id, "workspace_id": "ws-1", "config_version_id": config_version_id}
    if vcs is not None:
        item["vcs"] = vcs
    _table(RUNS).put_item(Item=item)


def test_source_backfill_marks_only_rows_with_no_source_and_is_idempotent() -> None:
    """A native upload's row becomes `source: api`; a row that has a source is left alone."""
    native = _config_version("A1")
    pushed = _config_version("A2", source="vcs_push")
    table = _table(CONFIG_VERSIONS)

    with recorded_operations(table.meta.client) as operations:
        dry = backfill_source(table)
    assert writes(operations) == []
    assert (dry["eligible"], dry["updated"]) == (1, 0)
    assert "source" not in _row(native)

    after = None
    updated = 0
    for _ in range(10):
        result = backfill_source(table, write=True, page_size=1, max_pages=1, after=after)
        updated += result["updated"]
        after = result["next_after"]
        if after is None:
            break

    assert updated == 1
    assert _row(native)["source"] == "api"
    assert _row(pushed)["source"] == "vcs_push"
    assert backfill_source(table, write=True)["updated"] == 0


def test_vcs_backfill_rebuilds_a_missing_map_from_a_run() -> None:
    """A VCS row with no `vcs` map takes its repository, commit and pull request from a run on it."""
    missing = _config_version("B1", source="vcs_pr", speculative=True)
    present = _config_version(
        "B2", source="vcs_push", vcs={"repo": REPO, "repository_id": "1", "sha": "c" * 40, "branch": "main"}
    )
    uploaded = _config_version("B3", source="api")
    run_vcs = {"repo": REPO, "repository_id": "42", "sha": SHA, "ref": "refs/pull/7/merge", "pr_number": 7}
    _run("run-1", missing, run_vcs)
    _run("run-2", present, {"repo": REPO, "repository_id": "1", "sha": SHA, "branch": "other"})
    _run("run-3", uploaded, {"repo": REPO, "repository_id": "1", "sha": SHA, "branch": "main"})
    table = _table(CONFIG_VERSIONS)
    runs = _table(RUNS)

    dry = backfill_vcs(table, runs)
    assert (dry["candidates"], dry["eligible"], dry["updated"]) == (3, 1, 0)
    assert "vcs" not in _row(missing)

    written = backfill_vcs(table, runs, write=True)

    assert written["updated"] == 1
    assert _row(missing)["vcs"] == {
        "repo": REPO,
        "repository_id": "42",
        "sha": SHA,
        "branch": None,
        "pr_number": 7,
    }
    assert _row(present)["vcs"]["sha"] == "c" * 40
    assert "vcs" not in _row(uploaded)
    assert backfill_vcs(table, runs, write=True)["updated"] == 0


def test_a_run_with_no_commit_gives_no_map() -> None:
    """A run that names no repository and commit cannot rebuild anything."""
    assert vcs_from_run({"vcs": {"repo": REPO}}) is None
    assert vcs_from_run({}) is None


@pytest.mark.parametrize(("page_size", "max_pages"), [(0, 1), (1001, 1), (1, 0), (1, 101)])
def test_out_of_range_bounds_are_refused(page_size: int, max_pages: int) -> None:
    """Both modes refuse a page size or page count past what one call may read."""
    table = _table(CONFIG_VERSIONS)
    with pytest.raises(ValueError, match="page_size"):
        backfill_source(table, page_size=page_size, max_pages=max_pages)
    with pytest.raises(ValueError, match="page_size"):
        backfill_vcs(table, _table(RUNS), page_size=page_size, max_pages=max_pages)

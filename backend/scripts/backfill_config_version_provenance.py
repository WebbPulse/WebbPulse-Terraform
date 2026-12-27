r"""One-off: give legacy config versions the provenance new rows carry (TF-279).

Two gaps, each its own mode:

- `source`: native API uploads were written with no `source`, so a row without
  one is set to `api`, the only path that ever left it out.
- `vcs`: config versions ingested on 2026-10-06/07 carry a VCS source but no
  `vcs` map, and their `vcs-uploads` rows have expired. A run on the same config
  version still holds the repository, commit, branch and pull request, so the map
  is rebuilt from the first such run the runs table scan meets.

Neither mode invents a `created_by`: who uploaded a legacy row was never stored.

Run by hand from `backend/`. Dry run by default; `--write` applies updates
conditioned on the gap still being there, so a rerun or an overlapping run
changes nothing twice. Each call scans at most `--max-pages` pages; continue
with `--after NEXT_AFTER` until it prints null. The `vcs` mode scans the runs
table with the same bounds and updates config versions by id.

AWS profile: a dry run needs only `WebbPulse-Terraform-<Env>/AgentToolkit` (read-only
Scan); `--write` needs `WebbPulse-Terraform-<Env>/AdministratorAccess`, because no
scoped write permission set exists.

    uv run python -m scripts.backfill_config_version_provenance source --table TABLE --region us-west-2 [--write]
    uv run python -m scripts.backfill_config_version_provenance vcs --table TABLE --runs-table RUNS \\
        --region us-west-2 [--write]
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterator, Mapping
from itertools import islice
from typing import TYPE_CHECKING, Any, Final

import boto3
from boto3.dynamodb.conditions import Attr

from app.common.workspaces.reads import CONFIG_SOURCE_API, VCS_CONFIG_SOURCES

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.service_resource import Table
    from mypy_boto3_dynamodb.type_defs import ScanOutputTypeDef

MAX_PAGE_SIZE: Final = 1000
"""The largest DynamoDB page the backfill reads at once."""

MAX_PAGES: Final = 100
"""The most pages one backfill invocation reads."""

VCS_FIELDS: Final = ("repo", "repository_id", "sha", "branch", "pr_number")
"""The keys a config version's `vcs` map holds, the shape ingest writes."""


def _check_bounds(page_size: int, max_pages: int) -> None:
    """Refuse a page size or page count outside what one call may read.

    Args:
        page_size: Rows per scan page.
        max_pages: Scan pages this call reads.

    Raises:
        ValueError: Either bound is out of range.
    """
    if not 1 <= page_size <= MAX_PAGE_SIZE or not 1 <= max_pages <= MAX_PAGES:
        msg = "page_size must be 1..1000 and max_pages must be 1..100"
        raise ValueError(msg)


def _pages(
    table: Table, projection: str, *, page_size: int, max_pages: int, after: Mapping[str, Any] | None
) -> Iterator[ScanOutputTypeDef]:
    """Scan pages of `table`, at most `max_pages` of them, starting after `after`.

    Args:
        table: A boto3 `Table` resource.
        projection: The projection expression, with `#source` standing for `source`.
        page_size: Rows per scan page.
        max_pages: Scan pages to read.
        after: The exclusive start key, or `None` to start at the beginning.

    Yields:
        Each raw scan page.
    """
    arguments: dict[str, Any] = {
        "TableName": table.name,
        "ProjectionExpression": projection,
        "ConsistentRead": True,
        "PaginationConfig": {"PageSize": page_size},
    }
    if "#source" in projection:
        arguments["ExpressionAttributeNames"] = {"#source": "source"}
    if after is not None:
        arguments["ExclusiveStartKey"] = dict(after)
    yield from islice(table.meta.client.get_paginator("scan").paginate(**arguments), max_pages)


def backfill_source(
    table: Table,
    *,
    write: bool = False,
    page_size: int = 100,
    max_pages: int = 10,
    after: str | None = None,
) -> dict[str, Any]:
    """Set `source: api` on every config version that carries no source.

    Args:
        table: The config versions table, as a boto3 `Table` resource.
        write: Apply the updates rather than only counting them.
        page_size: Rows per scan page, 1 to 1000.
        max_pages: Scan pages this call reads, 1 to 100.
        after: The `next_after` an earlier call printed, to continue from it.

    Returns:
        `scanned`, `eligible` and `updated` counts, and the `next_after` key, `None`
        once the scan is done.
    """
    _check_bounds(page_size, max_pages)
    start = {"config_version_id": after} if after is not None else None
    result: dict[str, Any] = {"scanned": 0, "eligible": 0, "updated": 0, "next_after": None}
    for page in _pages(table, "config_version_id, #source", page_size=page_size, max_pages=max_pages, after=start):
        result["scanned"] += page["ScannedCount"]
        for item in page.get("Items", []):
            if item.get("source"):
                continue
            result["eligible"] += 1
            if not write:
                continue
            try:
                table.update_item(
                    Key={"config_version_id": item["config_version_id"]},
                    UpdateExpression="SET #source = :source",
                    ExpressionAttributeNames={"#source": "source"},
                    ExpressionAttributeValues={":source": CONFIG_SOURCE_API},
                    ConditionExpression=Attr("config_version_id").exists() & Attr("source").not_exists(),
                )
            except table.meta.client.exceptions.ConditionalCheckFailedException:
                continue
            result["updated"] += 1
        result["next_after"] = page.get("LastEvaluatedKey", {}).get("config_version_id")
    return result


def vcs_from_run(run: Mapping[str, Any]) -> dict[str, Any] | None:
    """The config version `vcs` map a run's own `vcs` block gives, or `None` when it has none.

    Args:
        run: A scanned run row.

    Returns:
        The map in ingest's shape, or `None` when the run carries no repository and commit.
    """
    vcs = run.get("vcs")
    if not isinstance(vcs, Mapping) or not vcs.get("repo") or not vcs.get("sha"):
        return None
    pr_number = vcs.get("pr_number")
    return {
        "repo": str(vcs["repo"]),
        "repository_id": str(vcs.get("repository_id") or ""),
        "sha": str(vcs["sha"]),
        "branch": vcs.get("branch") or None,
        "pr_number": int(pr_number) if pr_number else None,
    }


def backfill_vcs(  # noqa: PLR0913
    table: Table,
    runs_table: Table,
    *,
    write: bool = False,
    page_size: int = 100,
    max_pages: int = 10,
    after: str | None = None,
) -> dict[str, Any]:
    """Rebuild a VCS config version's missing `vcs` map from a run on it.

    Args:
        table: The config versions table, as a boto3 `Table` resource.
        runs_table: The runs table, as a boto3 `Table` resource, scanned for runs naming a config version.
        write: Apply the updates rather than only counting them.
        page_size: Rows per runs scan page, 1 to 1000.
        max_pages: Runs scan pages this call reads, 1 to 100.
        after: The `next_after` an earlier call printed, a run id, to continue the runs scan from it.

    Returns:
        `scanned` runs, `candidates` runs carrying a usable `vcs` block, `eligible` config
        versions still missing their map, `updated` counts, and `next_after`, `None` once
        the runs scan is done.
    """
    _check_bounds(page_size, max_pages)
    start = {"run_id": after} if after is not None else None
    result: dict[str, Any] = {"scanned": 0, "candidates": 0, "eligible": 0, "updated": 0, "next_after": None}
    seen: set[str] = set()
    for page in _pages(
        runs_table, "run_id, config_version_id, vcs", page_size=page_size, max_pages=max_pages, after=start
    ):
        result["scanned"] += page["ScannedCount"]
        for run in page.get("Items", []):
            config_version_id = str(run.get("config_version_id") or "")
            vcs = vcs_from_run(run)
            if not config_version_id or vcs is None or config_version_id in seen:
                continue
            result["candidates"] += 1
            seen.add(config_version_id)
            row = table.get_item(Key={"config_version_id": config_version_id}, ConsistentRead=True).get("Item")
            if row is None or row.get("vcs") or str(row.get("source", "")) not in VCS_CONFIG_SOURCES:
                continue
            result["eligible"] += 1
            if not write:
                continue
            try:
                table.update_item(
                    Key={"config_version_id": config_version_id},
                    UpdateExpression="SET vcs = :vcs",
                    ExpressionAttributeValues={":vcs": vcs},
                    ConditionExpression=Attr("config_version_id").exists() & Attr("vcs").not_exists(),
                )
            except table.meta.client.exceptions.ConditionalCheckFailedException:
                continue
            result["updated"] += 1
        result["next_after"] = page.get("LastEvaluatedKey", {}).get("run_id")
    return result


def main() -> None:
    """Require an explicit mode, table and region; only --write enables conditional updates."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("source", "vcs"))
    parser.add_argument("--table", required=True)
    parser.add_argument("--runs-table", help="the runs table, which the vcs mode scans")
    parser.add_argument("--region", required=True)
    parser.add_argument(
        "--write",
        action="store_true",
        help="apply updates; needs WebbPulse-Terraform-<Env>/AdministratorAccess (dry runs need AgentToolkit)",
    )
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--max-pages", type=int, default=10)
    parser.add_argument("--after")
    args = parser.parse_args()
    resource = boto3.resource("dynamodb", region_name=args.region)
    table = resource.Table(args.table)
    bounds = {"write": args.write, "page_size": args.page_size, "max_pages": args.max_pages, "after": args.after}
    if args.mode == "source":
        print(json.dumps(backfill_source(table, **bounds)))
        return
    if not args.runs_table:
        parser.error("the vcs mode needs --runs-table")
    print(json.dumps(backfill_vcs(table, resource.Table(args.runs_table), **bounds)))


if __name__ == "__main__":
    main()

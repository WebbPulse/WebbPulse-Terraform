"""One-off: split ingested config versions' `vcs` source into `vcs_pr` and `vcs_push` (TF-275).

Ingest wrote every config version from GitHub as `source = vcs` with no `speculative`
flag, so nothing but `vcs.pr_number` told a pull request's code from merged code.
A row with a pull request number becomes `vcs_pr` and speculative; any other `vcs`
row becomes `vcs_push` and not speculative. Rows of any other source are skipped.

Run by hand from `backend/`. Dry run by default; `--write` applies updates
conditioned on the row still reading `source = vcs`, so a rerun or an overlapping
run changes nothing twice. Each call scans at most `--max-pages` pages; continue
with `--after NEXT_AFTER` until it prints null.

AWS profile: a dry run needs only `WebbPulse-Terraform-<Env>/AgentToolkit` (read-only
Scan); `--write` needs `WebbPulse-Terraform-<Env>/AdministratorAccess`, because no
scoped write permission set exists.

    uv run python -m scripts.backfill_config_version_source --table TABLE --region us-west-2 [--write]
"""

import argparse
import json
from collections.abc import Mapping
from itertools import islice
from typing import Any, Final

import boto3
from boto3.dynamodb.conditions import Attr

from app.common.workspaces.reads import CONFIG_SOURCE_VCS_PR, CONFIG_SOURCE_VCS_PUSH

MAX_PAGE_SIZE: Final = 1000
"""The largest DynamoDB page the backfill reads at once."""

MAX_PAGES: Final = 100
"""The most pages one backfill invocation reads."""

LEGACY_SOURCE = "vcs"


def target(item: Mapping[str, Any]) -> tuple[str, bool] | None:
    """The source and speculative flag a legacy `vcs` row should carry, or `None` to skip it.

    Args:
        item: A scanned config version row.

    Returns:
        `(source, speculative)` for a `vcs` row, else `None`.
    """
    if str(item.get("source", "")) != LEGACY_SOURCE:
        return None
    vcs = item.get("vcs")
    pr_number = vcs.get("pr_number") if isinstance(vcs, Mapping) else None
    if pr_number:
        return CONFIG_SOURCE_VCS_PR, True
    return CONFIG_SOURCE_VCS_PUSH, False


def backfill(
    table: object,
    *,
    write: bool = False,
    page_size: int = 100,
    max_pages: int = 10,
    after: str | None = None,
) -> dict[str, Any]:
    """Process bounded scan pages and return a restart key plus non-sensitive counts.

    Args:
        table: The config versions table, as a boto3 `Table` resource.
        write: Apply the updates rather than only counting them.
        page_size: Rows per scan page, 1 to 1000.
        max_pages: Scan pages this call reads, 1 to 100.
        after: The `next_after` an earlier call printed, to continue from it.

    Returns:
        `scanned`, `eligible`, `pull_requests`, `pushes` and `updated` counts, and the
        `next_after` key, `None` once the scan is done.

    Raises:
        ValueError: `page_size` or `max_pages` is out of range.
    """
    if not 1 <= page_size <= MAX_PAGE_SIZE or not 1 <= max_pages <= MAX_PAGES:
        msg = "page_size must be 1..1000 and max_pages must be 1..100"
        raise ValueError(msg)
    arguments: dict[str, Any] = {
        "TableName": table.name,
        "ProjectionExpression": "config_version_id, #source, vcs",
        "ExpressionAttributeNames": {"#source": "source"},
        "ConsistentRead": True,
        "PaginationConfig": {"PageSize": page_size},
    }
    if after is not None:
        arguments["ExclusiveStartKey"] = {"config_version_id": after}
    pages = table.meta.client.get_paginator("scan").paginate(**arguments)
    result: dict[str, Any] = {
        "scanned": 0,
        "eligible": 0,
        "pull_requests": 0,
        "pushes": 0,
        "updated": 0,
        "next_after": None,
    }
    for page in islice(pages, max_pages):
        result["scanned"] += page["ScannedCount"]
        for item in page.get("Items", []):
            found = target(item)
            if found is None:
                continue
            source, speculative = found
            result["eligible"] += 1
            result["pull_requests" if speculative else "pushes"] += 1
            if not write:
                continue
            try:
                table.update_item(
                    Key={"config_version_id": item["config_version_id"]},
                    UpdateExpression="SET #source = :source, speculative = :speculative",
                    ExpressionAttributeNames={"#source": "source"},
                    ExpressionAttributeValues={":source": source, ":speculative": speculative},
                    ConditionExpression=Attr("config_version_id").exists() & Attr("source").eq(LEGACY_SOURCE),
                )
            except table.meta.client.exceptions.ConditionalCheckFailedException:
                continue
            result["updated"] += 1
        result["next_after"] = page.get("LastEvaluatedKey", {}).get("config_version_id")
    return result


def main() -> None:
    """Require an explicit table and region; only --write enables conditional updates."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--table", required=True)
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
    table = boto3.resource("dynamodb", region_name=args.region).Table(args.table)
    print(
        json.dumps(
            backfill(table, write=args.write, page_size=args.page_size, max_pages=args.max_pages, after=args.after)
        )
    )


if __name__ == "__main__":
    main()

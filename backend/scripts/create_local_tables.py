"""Create every DynamoDB table against a local DynamoDB.

The product tables come from `TABLE_SPECS` through `webbpulse.dynamodb.create_tables`,
which also turns on the TTL each spec declares, as Terraform does. The identity
module's own tables, several of which do expire, and the limiter's `rate-limits` table are
created by Terraform in a deployed environment and by this script locally, so a local stack
can sign a user in, and answer a limited route, without a deploy.
"""

import argparse
import os
import sys
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError
from webbpulse.identity import storage

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import contextlib

from webbpulse.dynamodb import KeyAttribute, TableResolver, TableSpec, create_tables, table_name
from webbpulse.ratelimit import RATE_LIMIT_TABLE, TTL_ATTRIBUTE

from app.common.db.tables import ALL_TABLES, TABLE_SPECS, local_prefix

RATE_LIMITS: TableSpec = TableSpec(RATE_LIMIT_TABLE, partition_key=KeyAttribute("pk"), ttl_attribute=TTL_ATTRIBUTE)


def parse_args() -> argparse.Namespace:
    """Parse the environment, endpoint and region for the local DynamoDB."""
    parser = argparse.ArgumentParser(description="Create DynamoDB tables locally")
    parser.add_argument("--environment", default=os.environ.get("ENVIRONMENT", "development"))
    parser.add_argument(
        "--endpoint-url",
        default=os.environ.get("DYNAMODB_ENDPOINT_URL", "http://localhost:8002"),
    )
    parser.add_argument("--region", default=os.environ.get("AWS_DEFAULT_REGION", "us-west-2"))
    parser.add_argument(
        "--identity-table-prefix",
        default=os.environ.get("IDENTITY_TABLE_PREFIX", ""),
        help="Prefix the identity module's tables carry. Empty derives it from the environment.",
    )
    return parser.parse_args()


def _create(client: object, physical: str, definition: dict[str, Any]) -> bool:
    """Create one table, returning whether it was new rather than already present."""
    try:
        client.create_table(**definition)
        client.get_waiter("table_exists").wait(TableName=physical)
    except ClientError as error:
        if error.response["Error"]["Code"] != "ResourceInUseException":
            raise
        print(f"exists  {physical}")
        return False
    print(f"created {physical}")
    return True


def create_identity_tables(prefix: str, endpoint_url: str | None, region: str) -> list[str]:
    """Create the identity module's own tables, which Terraform owns in a deployed stack.

    A local stack has no Terraform, so without these a login has nowhere to read a
    credential from and the whole identity surface is unusable.
    """
    client = boto3.client("dynamodb", endpoint_url=endpoint_url, region_name=region)
    created = []
    for spec in storage.TABLES:
        definition = dict(spec.create_table_request(prefix))
        ttl = spec.time_to_live_request(prefix)
        physical = definition["TableName"]
        if _create(client, physical, definition) and ttl is not None:
            with contextlib.suppress(ClientError):
                client.update_time_to_live(**ttl)
        if physical not in created and definition:
            created.append(physical)
    return created


def create_rate_limit_table(prefix: str, endpoint_url: str | None, region: str) -> list[str]:
    """Create the shared limiter's table, without which every limited route answers 429.

    Args:
        prefix: The prefix the limiter is built with, which is the identity tables' own.
        endpoint_url: The local DynamoDB endpoint, or `None` for the default one.
        region: The region the client signs for.

    Returns:
        The physical name of the table when this call created it, else an empty list.
    """
    client = boto3.client("dynamodb", endpoint_url=endpoint_url, region_name=region)
    physical = table_name(RATE_LIMIT_TABLE, prefix)
    if not _create(client, physical, dict(RATE_LIMITS.create_table_request(prefix))):
        return []
    with contextlib.suppress(ClientError):
        client.update_time_to_live(
            TableName=physical, TimeToLiveSpecification={"Enabled": True, "AttributeName": TTL_ATTRIBUTE}
        )
    return [physical]


def create_product_tables(environment: str, endpoint_url: str, region: str) -> list[str]:
    """Create any missing product table, leaving existing ones alone so reruns are safe.

    Args:
        environment: The environment whose `local_prefix` names the tables.
        endpoint_url: The local DynamoDB endpoint.
        region: The region the client signs for.

    Returns:
        The physical names of the tables this call created.
    """
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "local")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "local")
    prefix = local_prefix(environment)
    resolver = TableResolver(prefix, region_name=region, endpoint_url=endpoint_url)
    created = create_tables(resolver.client, TABLE_SPECS.values(), prefix)
    for spec in TABLE_SPECS.values():
        physical = resolver.name(spec)
        print(f"{'created' if physical in created else 'exists '} {physical}")
    return created


def main() -> None:
    """Create the product and identity tables and report how many were new."""
    args = parse_args()
    created = create_product_tables(args.environment, args.endpoint_url, args.region)
    print(f"{len(created)} table(s) created, {len(ALL_TABLES) - len(created)} already present")

    prefix = args.identity_table_prefix or f"webbpulse-terraform-{args.environment}"
    identity = create_identity_tables(prefix, args.endpoint_url, args.region)
    print(f"{len(identity)} identity table(s) present under {prefix}")
    limits = create_rate_limit_table(prefix, args.endpoint_url, args.region)
    print(f"{len(limits)} rate limit table(s) created under {prefix}")


if __name__ == "__main__":
    main()

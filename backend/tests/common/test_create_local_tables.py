"""The local table script creates what a sign-in and a limited route need, TTLs included."""

from __future__ import annotations

import boto3
from webbpulse.identity import storage
from webbpulse.ratelimit import RATE_LIMIT_TABLE, TTL_ATTRIBUTE, RateLimiter

from scripts.create_local_tables import create_identity_tables, create_rate_limit_table
from tests.conftest import REGION

PREFIX = "webbpulse-terraform-scripttest"


def test_every_identity_table_with_a_ttl_has_it_enabled() -> None:
    """Each identity spec naming a TTL attribute is created with that TTL turned on."""
    create_identity_tables(PREFIX, None, REGION)
    client = boto3.client("dynamodb", region_name=REGION)
    expiring = [spec for spec in storage.TABLES if spec.ttl_attribute is not None]
    assert expiring
    for spec in expiring:
        description = client.describe_time_to_live(TableName=spec.table_name(PREFIX))["TimeToLiveDescription"]
        assert description.get("TimeToLiveStatus") == "ENABLED", spec.logical_name
        assert description.get("AttributeName") == spec.ttl_attribute, spec.logical_name


def test_the_limiter_counts_in_the_table_the_script_creates() -> None:
    """A limited route works on a local stack, and a second run leaves the table alone."""
    physical = f"{PREFIX}-{RATE_LIMIT_TABLE}"
    assert create_rate_limit_table(PREFIX, None, REGION) == [physical]
    assert create_rate_limit_table(PREFIX, None, REGION) == []
    client = boto3.client("dynamodb", region_name=REGION)
    description = client.describe_time_to_live(TableName=physical)["TimeToLiveDescription"]
    assert description.get("AttributeName") == TTL_ATTRIBUTE
    decision = RateLimiter(prefix=PREFIX, region_name=REGION).check("caller", limit=1, window_seconds=60)
    assert decision.allowed
    assert not decision.failed_closed

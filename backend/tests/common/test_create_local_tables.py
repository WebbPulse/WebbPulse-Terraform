"""The local table script gives the identity tables the TTL their specs declare."""

from __future__ import annotations

import boto3
from webbpulse.identity import storage

from scripts.create_local_tables import create_identity_tables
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

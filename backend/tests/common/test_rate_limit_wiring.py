"""The identity rate limiter reaches a table Terraform actually creates.

`webbpulse.ratelimit.RateLimiter` names its table from the `DYNAMODB_TABLE_PREFIX`
environment variable, not from this project's settings. A deployed function that cannot
use that table refuses to start, and one that loses it answers every limited route with a
429, so a gap here is an outage and the wiring is asserted before it can deploy.
"""

from __future__ import annotations

import re
from pathlib import Path

import boto3
import pytest
from webbpulse.dynamodb import TABLE_PREFIX_ENV
from webbpulse.ratelimit import (
    RATE_LIMIT_TABLE,
    RateLimiter,
    RateLimitTableUnavailableError,
    require_rate_limit_table,
)

from tests.conftest import REGION

TERRAFORM = Path(__file__).resolve().parents[3] / "terraform"

PREFIX = "webbpulse-terraform-prod"


def test_the_limiter_names_its_table_from_the_stack_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the variable Terraform sets, the limiter targets `<prefix>-rate-limits`."""
    monkeypatch.setenv(TABLE_PREFIX_ENV, PREFIX)
    assert RateLimiter(region_name="us-west-2").table_name == f"{PREFIX}-{RATE_LIMIT_TABLE}"


def test_terraform_sets_the_prefix_variable_from_the_stack_prefix() -> None:
    """The -api function's environment carries the prefix under the package's name."""
    source = (TERRAFORM / "app_runtime.tf").read_text()
    assert re.search(rf"^\s*{TABLE_PREFIX_ENV}\s*=\s*local\.prefix\s*$", source, re.MULTILINE)


def test_terraform_creates_the_rate_limit_table() -> None:
    """The table exists under the package's logical name, keyed on `pk` with a TTL."""
    source = (TERRAFORM / "dynamodb.tf").read_text()
    block = re.search(rf'"{RATE_LIMIT_TABLE}"\s*=\s*\{{(.*?)\n    \}}', source, re.DOTALL)
    assert block is not None
    assert 'hash_key = "pk"' in block.group(1)
    assert 'ttl_attribute          = "expires_at"' in block.group(1)


@pytest.fixture
def deployed(monkeypatch: pytest.MonkeyPatch) -> str:
    """Look like a deployed function with its own prefix, and name the table it should use."""
    prefix = "webbpulse-terraform-startup"
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", f"{prefix}-api")
    monkeypatch.setenv(TABLE_PREFIX_ENV, prefix)
    return f"{prefix}-{RATE_LIMIT_TABLE}"


def test_a_deployed_function_does_not_start_without_its_table(deployed: str) -> None:
    """A missing table stops the function at startup, naming the table to create."""
    with pytest.raises(RateLimitTableUnavailableError, match=deployed):
        require_rate_limit_table()


def test_a_deployed_function_does_not_start_without_a_prefix(deployed: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unset prefix stops the function rather than counting in a bare `rate-limits`."""
    del deployed
    monkeypatch.delenv(TABLE_PREFIX_ENV)
    with pytest.raises(RateLimitTableUnavailableError, match=TABLE_PREFIX_ENV):
        require_rate_limit_table()


def test_a_deployed_function_starts_and_counts_once_its_table_exists(deployed: str) -> None:
    """The table Terraform creates is all the startup check and the counter need."""
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName=deployed,
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    require_rate_limit_table()
    assert RateLimiter(region_name=REGION).check("caller", limit=1, window_seconds=60).allowed


def test_the_api_and_worker_roles_may_count_and_record_attempts() -> None:
    """Both roles get the app tables and every identity table, `login-attempts` included.

    The limiter needs `GetItem` for its startup check and `UpdateItem` to count, and the
    lockout needs `PutItem` for the pending row it writes before checking a password.
    """
    runtime = (TERRAFORM / "app_runtime.tf").read_text()
    actions = re.search(r"dynamodb_write_actions\s*=\s*\[(.*?)\]", runtime, re.DOTALL)
    assert actions is not None
    assert {"dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"} <= set(
        re.findall(r'"([^"]+)"', actions.group(1))
    )
    identity = (TERRAFORM / "identity.tf").read_text()
    assert re.search(r"^\s*table_policy_actions\s*=\s*local\.dynamodb_write_actions\s*$", identity, re.MULTILINE)
    roles = re.search(r"additional_identity_roles\s*=(.*?)\n  \}", identity, re.DOTALL)
    assert roles is not None
    assert "module.lambda_api[0].role_name" in roles.group(1)
    assert "module.lambda_api[0].worker_role_name" in roles.group(1)
    assert "grants" not in roles.group(1)


def test_the_identity_function_may_write_the_rate_limit_table() -> None:
    """The -api function serves identity, so its write tables include the limiter's."""
    source = (TERRAFORM / "app_runtime.tf").read_text()
    tables = re.search(r"lambda_api_tables\s*=\s*\[(.*?)\]", source, re.DOTALL)
    assert tables is not None
    assert f'"{RATE_LIMIT_TABLE}"' in tables.group(1)

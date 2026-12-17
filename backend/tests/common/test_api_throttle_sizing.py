"""The API stage throttle never refuses the estate's own run traffic (TF-365).

API Gateway's stage throttle is a token bucket: `throttling_burst_limit` tokens,
refilled at `throttling_rate_limit` a second, one per request, and a request that
finds the bucket empty is a 429 that never reaches Lambda. These tests read the
values Terraform sets and replay run traffic through that bucket.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

TERRAFORM = Path(__file__).resolve().parents[3] / "terraform"

ESTATE_WORKSPACES: int = 22
"""Workspaces on the production plane on 2026-12-17, every one of which may plan at once."""

PEAK_REQUESTS_PER_RUN_SECOND: int = 82
"""The busiest second of any single run in the seven days before 2026-12-17, from the access log."""

MARGIN: int = 3
"""Headroom over the whole estate running at its peak together."""

ACCOUNT_RATE_LIMIT: int = 10_000
"""API Gateway's regional request rate per account; a stage above it is never reached."""

ACCOUNT_BURST_LIMIT: int = 5_000
"""API Gateway's regional burst per account; a stage above it is never reached."""

TICKS_PER_SECOND: int = 1_000

INCIDENT_SECONDS: tuple[int, ...] = (122, 116, 104)
"""Requests per second at 2026-12-17 09:53:04-06Z, when five concurrent runs drew 81 429s."""


@dataclass(frozen=True)
class StageThrottle:
    """The stage throttle as Terraform sets it.

    Attributes:
        burst: Tokens the bucket holds when full.
        rate: Tokens added each second.
    """

    burst: int
    rate: int


def _api_stage_throttle() -> StageThrottle:
    """Read the product API's stage throttle from `apigateway.tf`.

    Returns:
        The burst and rate limits on the `api` module.
    """
    source = (TERRAFORM / "apigateway.tf").read_text()
    module = re.search(r'module "api" \{(.*?)\n\}', source, re.DOTALL)
    assert module is not None
    burst = re.search(r"^\s*throttling_burst_limit\s*=\s*(\d+)\s*$", module.group(1), re.MULTILINE)
    rate = re.search(r"^\s*throttling_rate_limit\s*=\s*(\d+)\s*$", module.group(1), re.MULTILINE)
    assert burst is not None
    assert rate is not None
    return StageThrottle(burst=int(burst.group(1)), rate=int(rate.group(1)))


def _throttled(throttle: StageThrottle, requests_per_second: list[int]) -> int:
    """Count the requests a full token bucket refuses for the given traffic.

    Each second's requests arrive evenly across that second.

    Args:
        throttle: The bucket's size and refill rate.
        requests_per_second: Requests arriving in each consecutive second.

    Returns:
        How many requests found the bucket empty.
    """
    tokens = float(throttle.burst)
    refused = 0
    for count in requests_per_second:
        arrivals = [
            (count * (tick + 1)) // TICKS_PER_SECOND - (count * tick) // TICKS_PER_SECOND
            for tick in range(TICKS_PER_SECOND)
        ]
        for arriving in arrivals:
            tokens = min(float(throttle.burst), tokens + throttle.rate / TICKS_PER_SECOND)
            for _ in range(arriving):
                if tokens >= 1:
                    tokens -= 1
                else:
                    refused += 1
    return refused


def test_the_whole_estate_planning_at_once_with_margin_is_never_throttled() -> None:
    """Every workspace at its peak run rate, tripled, for a minute gets no 429."""
    load = ESTATE_WORKSPACES * PEAK_REQUESTS_PER_RUN_SECOND * MARGIN

    assert _throttled(_api_stage_throttle(), [load] * 60) == 0


def test_the_burst_that_errored_platform_plans_is_not_throttled() -> None:
    """The traffic that drew 429s for WebbPulse-Platform's parallel plans now passes."""
    assert _throttled(StageThrottle(burst=100, rate=50), list(INCIDENT_SECONDS)) > 0
    assert _throttled(_api_stage_throttle(), list(INCIDENT_SECONDS)) == 0


def test_the_stage_throttle_stays_within_the_account_ceiling() -> None:
    """A stage limit above the account's regional limit would not be the limit that fires."""
    throttle = _api_stage_throttle()

    assert throttle.rate <= ACCOUNT_RATE_LIMIT
    assert throttle.burst <= ACCOUNT_BURST_LIMIT

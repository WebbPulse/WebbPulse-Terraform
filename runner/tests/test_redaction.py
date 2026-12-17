"""Which values the runner masks: sensitive variables and credentials, never ordinary values."""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.logs import REDACTED, Redactor, encoded_forms
from app.models import Bundle, looks_like_credential
from tests.conftest import (
    PROVIDER_SECRET_ACCESS_KEY,
    PROVIDER_SESSION_TOKEN,
    REGISTRY_HOST,
    REGISTRY_TOKEN,
    SECRET_ENVVAR,
    SECRET_TFVAR,
    STATE_SECRET_ACCESS_KEY,
    STATE_SESSION_TOKEN,
    bundle_payload,
)

MULTI_LINE_SECRET = "-----BEGIN KEY-----\nfirst-secret-line-abc\nsecond-secret-line-def\n-----END KEY-----"  # noqa: S105
QUOTED_SECRET = 'pa"ss\\word-with-${template}-and-%{directive}'  # noqa: S105


def flagged_payload(run_role_arn: str, **overrides: Any) -> dict[str, Any]:
    """A bundle that says which variables are sensitive, with ordinary values beside the secrets.

    Args:
        run_role_arn: The run role the bundle names.
        **overrides: Top level fields to replace.

    Returns:
        The bundle payload.
    """
    payload = bundle_payload(run_role_arn) | {
        "environment_variables": {
            "PROVIDER_VALUE": SECRET_ENVVAR,
            "ENVIRONMENT": "staging",
            "STAGING_PROFILE": "full",
        },
        "terraform_variables": {
            "db_value": SECRET_TFVAR,
            "multi_line": MULTI_LINE_SECRET,
            "quoted": QUOTED_SECRET,
            "environment": "staging",
            "enabled": "true",
            "instance_count": 2,
        },
        "hcl_variables": {
            "secret_list": '["secret-list-member-abcdefghij"]',
            "public_list": '["public-list-member-abcdefghij"]',
        },
        "sensitive_variables": {
            "terraform": ["db_value", "multi_line", "quoted", "secret_list"],
            "env": ["PROVIDER_VALUE"],
        },
        "registry": {"host": REGISTRY_HOST, "token": REGISTRY_TOKEN},
    }
    return payload | overrides


@pytest.fixture
def flagged_redactor(run_role_arn: str) -> Redactor:
    """A redactor loaded from a bundle that flags its sensitive variables.

    Args:
        run_role_arn: The run role the bundle names.

    Returns:
        The redactor.
    """
    return Redactor(Bundle.model_validate(flagged_payload(run_role_arn)).sensitive_values())


@pytest.mark.parametrize(
    "line",
    [
        'carmodpicker-staging-api:live and Name = "carmodpicker-staging-transactional"',
        "Downloading platform-modules/aws 1.8.0 for staging_dns...",
        "Successfully configured the backend",
        "force_delete = false -> true",
        "public-list-member-abcdefghij",
    ],
)
def test_non_sensitive_values_are_shown(flagged_redactor: Redactor, line: str) -> None:
    """A value not flagged sensitive, such as `staging`, `full` or `true`, is printed as is."""
    assert flagged_redactor.scrub(line) == line


@pytest.mark.parametrize(
    "secret",
    [
        SECRET_TFVAR,
        SECRET_ENVVAR,
        "secret-list-member-abcdefghij",
        QUOTED_SECRET,
        PROVIDER_SECRET_ACCESS_KEY,
        PROVIDER_SESSION_TOKEN,
        STATE_SECRET_ACCESS_KEY,
        STATE_SESSION_TOKEN,
        REGISTRY_TOKEN,
    ],
)
def test_sensitive_values_and_credentials_stay_masked(flagged_redactor: Redactor, secret: str) -> None:
    """Flagged variables and every credential the bundle carries are masked, alone or inside other text."""
    assert flagged_redactor.scrub(secret) == REDACTED
    assert flagged_redactor.scrub(f"prefix{secret}suffix") == f"prefix{REDACTED}suffix"


def test_a_sensitive_value_stays_masked_json_and_hcl_encoded(flagged_redactor: Redactor) -> None:
    """The engine prints strings quoted, which escapes quotes, backslashes and templates."""
    json_line = f"value = {json.dumps(QUOTED_SECRET)}"
    hcl_line = 'value = "' + json.dumps(QUOTED_SECRET)[1:-1].replace("${", "$${").replace("%{", "%%{") + '"'
    for line in (json_line, hcl_line):
        scrubbed = flagged_redactor.scrub(line)
        assert "ss\\" not in scrubbed
        assert "word-with" not in scrubbed


def test_a_multi_line_sensitive_value_stays_masked(flagged_redactor: Redactor) -> None:
    """The log is scrubbed a line at a time, so each line of a multi-line value is masked on its own."""
    for line in MULTI_LINE_SECRET.splitlines():
        assert flagged_redactor.scrub(f"    {line}") == f"    {REDACTED}"
    assert "secret-line" not in flagged_redactor.scrub(json.dumps(MULTI_LINE_SECRET))


def test_a_variable_named_like_a_credential_is_masked_without_the_flag(run_role_arn: str) -> None:
    """A provider key stored as a plain environment variable is still masked."""
    payload = flagged_payload(
        run_role_arn,
        environment_variables={"CLOUDFLARE_API_TOKEN": "cf-token-not-flagged-123", "ENVIRONMENT": "staging"},
        terraform_variables={"db_password": "db-password-not-flagged", "environment": "staging"},
        sensitive_variables={"terraform": [], "env": []},
    )
    redactor = Redactor(Bundle.model_validate(payload).sensitive_values())
    assert redactor.scrub("cf-token-not-flagged-123") == REDACTED
    assert redactor.scrub("db-password-not-flagged") == REDACTED
    assert redactor.scrub("staging") == "staging"


def test_a_bundle_without_flags_masks_every_variable(run_role_arn: str) -> None:
    """A control plane that predates the flags gets today's behaviour, so either may deploy first."""
    payload = flagged_payload(run_role_arn)
    del payload["sensitive_variables"]
    redactor = Redactor(Bundle.model_validate(payload).sensitive_values())
    assert redactor.scrub("staging") == REDACTED
    assert redactor.scrub("public-list-member-abcdefghij") == REDACTED
    assert redactor.scrub(SECRET_TFVAR) == REDACTED


def test_run_variables_are_always_masked(run_role_arn: str) -> None:
    """Run variables carry no flag, so their values are masked whatever the bundle says."""
    payload = flagged_payload(run_role_arn, run_variables={"region_name": '"run-variable-value"'})
    redactor = Redactor(Bundle.model_validate(payload).sensitive_values())
    assert redactor.scrub("run-variable-value") == REDACTED


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("AWS_SECRET_ACCESS_KEY", True),
        ("CLOUDFLARE_API_TOKEN", True),
        ("apiKey", True),
        ("db-password", True),
        ("GOOGLE_CREDENTIALS", True),
        ("environment", False),
        ("STAGING_PROFILE", False),
        ("instance_count", False),
    ],
)
def test_credential_names_are_recognised(name: str, *, expected: bool) -> None:
    """Case and separators are ignored when a name is checked for a credential marker."""
    assert looks_like_credential(name) is expected


def test_encoded_forms_cover_lines_and_escapes() -> None:
    """A value's lines and its JSON and HCL escaped bodies are all registered."""
    forms = encoded_forms('a"b\nline-two ${x}')
    assert forms[0] == 'a"b\nline-two ${x}'
    assert "line-two ${x}" in forms
    assert 'a\\"b\\nline-two ${x}' in forms
    assert 'a\\"b\\nline-two $${x}' in forms
    assert len(forms) == len(set(forms))

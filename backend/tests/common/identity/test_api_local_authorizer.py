"""The API function's app carries none of Root A's local-only wiring.

Root A installs the local stand-in for the gateway's JWT authorizer when the
environment is local and an issuer is set. The deployable app is built from the same
registry but must never install it, whatever the environment says.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from webbpulse.identity import LOCAL_ENVIRONMENT, LocalAuthorizerMiddleware

from app.common.composition import api
from app.common.composition import app as root_a
from app.common.composition import settings as settings_module

if TYPE_CHECKING:
    import pytest


def _has_local_authorizer(built: object) -> bool:
    """Whether an app's middleware stack holds the local authorizer."""
    stack = getattr(built, "user_middleware", [])
    return any(middleware.cls is LocalAuthorizerMiddleware for middleware in stack)


def test_only_root_a_installs_the_local_authorizer(identity_environment: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """With a local environment and an issuer, Root A stands in for the gateway and the API app does not."""
    del identity_environment
    settings = settings_module.get_settings()
    monkeypatch.setattr(settings, "ENVIRONMENT", LOCAL_ENVIRONMENT)

    assert _has_local_authorizer(root_a.build_app(settings))
    assert not _has_local_authorizer(api.build_app(settings))

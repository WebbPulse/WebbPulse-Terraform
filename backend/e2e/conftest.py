"""The control plane's e2e plugin: the deployed document, the UI contract and cleanup.

Everything the shared `webbpulse.e2e` plugin needs that only this product can answer. The
OpenAPI document is built from this commit's own app factory, so the suite compares the
gateway against the code that was deployed rather than against a checked-in copy.

Nothing here prints a password, a token or a gate value.
"""

from __future__ import annotations

import os
import secrets
import time
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any

import boto3
import pytest
from runs_cleanup import end_runs_for_workspace
from webbpulse.e2e import (
    GATE_HEADER,
    Click,
    ExpectText,
    ExpectUrl,
    ExpectVisible,
    Fill,
    Goto,
    Journey,
    LoginForm,
    Record,
    RouteSpec,
)
from webbpulse.e2e.client import DEFAULT_PER_MINUTE, E2EClient
from webbpulse.e2e.identity import login, step_up
from webbpulse.e2e.journeys import expand

from app.common.composition.app import build_app

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

pytest_plugins = ["webbpulse.e2e"]

MANAGES_RESOURCES_CODE = "WORKSPACE_MANAGES_RESOURCES"
"""The code a safe delete is refused with while the workspace's state tracks resources."""

RUN_ROLE_ARN_VARIABLE = "E2E_RUN_ROLE_ARN"

JOURNEY_RUN_ROLE_ARN_VARIABLE = "E2E_JOURNEY_RUN_ROLE_ARN"

STALE_SECONDS = 3600

E2E_PROJECT_NAME = "e2e"
"""The project every workspace the suite creates lives in.

The staging e2e run role trusts only sessions tagged with this project, a row the
environment's Terraform writes, so a run of a workspace outside it is refused."""

_DOCUMENT_ENVIRONMENT = {
    "ENVIRONMENT": "staging",
    "IDENTITY_ENVIRONMENT": "local",
    "IDENTITY_SIGNER": "local",
    "IDENTITY_LOCAL_SIGNER_SEED": "openapi-build-only-seed",
    "IDENTITY_SIGNING_KEY_ARNS": '["arn:aws:kms:us-west-2:000000000000:key/openapi-build-only"]',
    "IDENTITY_ISSUER": "https://api.staging.terraform.webbpulse.com/api/auth",
    "IDENTITY_AUDIENCE": "webbpulse-terraform-staging-api",
    "IDENTITY_TABLE_PREFIX": "webbpulse-terraform-staging",
    "IDENTITY_REGISTRATION_ENABLED": "false",
    "IDENTITY_EPHEMERAL_USERS_ENABLED": "true",
    "IDENTITY_PASSKEYS_ENABLED": "true",
    "IDENTITY_PASSKEYS_PASSWORDLESS": "true",
    "IDENTITY_WEBAUTHN_ORIGINS": '["https://staging.terraform.webbpulse.com"]',
}


_PRODUCTION_DOCUMENT_FLAGS = {
    "IDENTITY_EPHEMERAL_USERS_ENABLED": "false",
}


def _document_settings(environment: str) -> dict[str, str]:
    """The settings the document is built with, carrying the deployed environment's flags.

    Terraform declares the ephemeral user routes outside production only, so a production
    run builds its document with them off; otherwise the coverage and reachability groups
    would expect routes production deliberately does not serve. Passkeys are on everywhere.
    """
    settings = dict(_DOCUMENT_ENVIRONMENT)
    if environment.strip().lower() == "production":
        settings.update(_PRODUCTION_DOCUMENT_FLAGS)
    return settings


@contextmanager
def _document_environment() -> Iterator[None]:
    """Run a block with the settings the app factory needs to build offline.

    The identity package builds a signing client while mounting its routes, so a real
    KMS client would be constructed and the document could not be built without AWS
    credentials. The local signer avoids that, and the package itself refuses the local
    signer in production, so this can never be what a deployed function runs.
    """
    settings = _document_settings(os.environ.get("E2E_ENVIRONMENT", ""))
    previous = {name: os.environ.get(name) for name in settings}
    os.environ.update(settings)
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def e2e_openapi_document() -> dict[str, Any]:
    """This commit's OpenAPI document, built with no AWS call."""
    with _document_environment():
        return dict(build_app().openapi())


@pytest.fixture(scope="session")
def openapi_document() -> dict[str, Any]:
    """The document the coverage and reachability groups read."""
    return e2e_openapi_document()


def pytest_e2e_login_form(env: Any) -> Any:
    """The sign-in locators, which are CSS rather than test ids.

    The frontend carries no `data-testid` attributes, so every locator here is a CSS
    selector over the markup the pages already render.

    The signed-in chrome renders twice, as a rail for wide viewports and a header for
    narrow ones, and only one of the two is ever visible. These select the rail, which
    is the copy shown at the viewport the browser suite runs at, so the marker the
    plugin waits on is the one actually on screen.
    """

    del env
    return LoginForm(
        path="/sign-in",
        email="input[type=email]",
        password="input[type=password]",  # noqa: S106
        submit="button[type=submit]:has-text('Sign in')",
        signed_in_marker="aside nav[aria-label='Primary'] a[href='/workspaces']",
        sign_out="aside button:has-text('Sign out')",
        signed_out_marker="button[type=submit]:has-text('Sign in')",
        protected_redirect="/sign-in",
        guest_redirect="/workspaces",
    )


def pytest_e2e_routes(env: Any) -> Any:
    """Every route the SPA mounts, and who may see it."""

    del env
    return [
        RouteSpec(path="/sign-in", access="guest-only", name="sign-in"),
        RouteSpec(path="/workspaces", access="protected", name="workspaces"),
        RouteSpec(path="/runs", access="protected", name="runs"),
    ]


def pytest_e2e_journeys(env: Any) -> Any:
    """The UI journeys that would have caught the regressions found by hand.

    Each journey creates its own workspace and then proves one outcome about it. They
    cannot share one, because the journeys are separate parametrised cases distributed by
    `--dist loadgroup` and each xdist worker signs in as an ephemeral user of its own, so
    a row one journey creates is neither ordered before nor even visible to the other.

    The locators are roles and accessible names rather than structure, so restyling the
    shell or the table does not break them. The "New workspace" link opens the stepped
    `/workspaces/new` page, where the CLI-driven workflow tile goes straight to the
    settings form, and creating a workspace navigates to its detail page, which is where
    the run role ARN is saved through the setup checklist.

    The names are resolved here from the run's own prefix rather than left as `{run_id}`,
    because only `Fill`, `ExpectText` and `ExpectUrl` expand that placeholder: a `Click`
    locator carrying it would be searched for literally and never match a row.
    """

    if not resolve_journey_run_role_arn(env):
        return []

    prefix = getattr(env, "resource_prefix", "") or "e2e-{run_id}-"
    created = f"{prefix}ui-created"
    opened = f"{prefix}ui-opened"

    def create(name: str) -> list[Any]:
        """The steps that walk the stepped new workspace page to create `name`."""
        return [
            Goto("/workspaces"),
            Click("a:has-text('New workspace')"),
            ExpectUrl(r"/workspaces/new"),
            Click("button:has-text('CLI-driven workflow')"),
            ExpectVisible("form[aria-label='Create a workspace']"),
            Fill('form[aria-label="Create a workspace"] >> internal:label="Workspace name"i', name),
            Record({"kind": "workspace-name", "name": name}),
            Click("form[aria-label='Create a workspace'] button:has-text('Create workspace')"),
            ExpectUrl(r"/workspaces/ws-"),
        ]

    return [
        Journey(
            name="create a workspace through the form",
            signed_in=True,
            mutates=True,
            steps=[
                *create(created),
                ExpectText("h1", created),
                Goto("/workspaces"),
                ExpectText("table[aria-label='Workspaces']", created),
            ],
        ),
        Journey(
            name="open a workspace detail page",
            signed_in=True,
            mutates=True,
            steps=[
                *create(opened),
                Goto("/workspaces"),
                Click(f"table[aria-label='Workspaces'] a:has-text('{opened}')"),
                ExpectUrl(r"/workspaces/ws-"),
                ExpectText("h1", opened),
                ExpectVisible("section[aria-labelledby='setup-checklist-title']"),
                ExpectVisible("form[aria-label='Connect AWS']"),
                ExpectVisible("nav[aria-label='Workspace sections']"),
            ],
        ),
    ]


def _cleanup_client(env: Any) -> Any:
    """An authenticated client for the sweep, built outside the fixture graph.

    The cleanup hook runs at session start, before any fixture has signed in, and at
    session end, after they have torn down, so it cannot borrow the `api` fixture.
    """

    gate: dict[str, str] = {}
    if env.gate_ssm_parameter:
        parameter = (
            boto3.session.Session(region_name=env.aws_region)
            .client("ssm")
            .get_parameter(Name=env.gate_ssm_parameter, WithDecryption=True)
        )
        gate = {GATE_HEADER: str(parameter["Parameter"].get("Value", ""))}

    client = E2EClient(base_url=env.api_base_url, gate_headers=gate, per_minute=DEFAULT_PER_MINUTE)
    try:
        return login(client, env.user_email, env.user_password).client
    except Exception:  # noqa: BLE001
        client.close()
        return None


def _delete_workspace(client: Any, workspace_id: str) -> str:
    """End this workspace's runs, then safe delete it, describing failures rather than raising.

    The runs go first because an unfinished run refuses the delete. A safe delete that
    is refused because state still tracks resources falls back to a force delete, so
    no state object is left behind either way, but it is still reported as a failure:
    a case that ends managing resources did not clean up after itself.
    """
    problems = [f"{workspace_id}: run {item}" for item in end_runs_for_workspace(client, workspace_id)]
    path = f"/api/v1/workspaces/{workspace_id}"
    try:
        response = client.delete(path)
        if response.status_code == 409 and _error_code(response) == MANAGES_RESOURCES_CODE:
            problems.append(f"{workspace_id} still managed resources, so it was force deleted")
            response = client.delete(path, params={"force": "true"})
    except Exception as error:  # noqa: BLE001
        problems.append(f"{workspace_id} ({type(error).__name__})")
        return "; ".join(problems)
    if response.status_code not in (200, 204, 404):
        problems.append(f"{workspace_id} ({response.status_code} {_error_code(response) or ''})".strip())
    return "; ".join(problems)


def _error_code(response: Any) -> str:
    """The `error_code` a refusal carries, or an empty string when it carries none."""
    try:
        body = response.json()
    except ValueError:
        return ""
    return str(body.get("error_code") or "") if isinstance(body, dict) else ""


def _workspace_ids(client: Any) -> list[dict[str, Any]]:
    """Every workspace this user can see, or an empty list when the read fails."""
    try:
        response = client.get("/api/v1/workspaces")
    except Exception:  # noqa: BLE001
        return []
    if response.status_code != 200:
        return []
    body = response.json()
    items = body.get("items", body) if isinstance(body, dict) else body
    return [dict(item) for item in items] if isinstance(items, list) else []


def _is_stale(item: dict[str, Any]) -> bool:
    """Whether a workspace is an e2e leftover old enough to sweep."""
    name = str(item.get("name", ""))
    if not name.startswith("e2e-"):
        return False
    created = item.get("created_at")
    if not created:
        return True
    try:
        stamp = datetime.fromisoformat(str(created))
    except ValueError:
        return True
    return (time.time() - stamp.timestamp()) > STALE_SECONDS


def pytest_e2e_cleanup(env: Any, phase: str, created: Sequence[Any]) -> Any:
    """End this run's runs and delete its workspaces at the end, and stale ones at the start.

    A workspace delete refuses while a run is unfinished, so every non-terminal run is
    cancelled or discarded and waited out first, and the delete then takes the finished
    runs, the current state and the variables with it. Nothing a case started is still
    executing once this returns.
    """
    if env.read_only:
        return ""

    client = _cleanup_client(env)
    if client is None:
        return "the cleanup client could not sign in, so nothing was swept"

    try:
        failures: list[str] = []
        listed = _workspace_ids(client)

        if phase == "start":
            targets = [str(item["workspace_id"]) for item in listed if _is_stale(item)]
        else:
            recorded = {
                expand(str(item.get("name")), env.run_id)
                for item in created
                if isinstance(item, dict) and item.get("kind") == "workspace-name"
            }
            direct = [
                str(item.get("id"))
                for item in created
                if isinstance(item, dict) and item.get("kind") == "workspace" and item.get("id")
            ]
            targets = direct + [str(item["workspace_id"]) for item in listed if str(item.get("name", "")) in recorded]

        for workspace_id in dict.fromkeys(targets):
            failure = _delete_workspace(client, workspace_id)
            if failure:
                failures.append(failure)

        if failures:
            return f"{len(failures)} workspace(s) could not be deleted: {', '.join(failures)}"
        return ""
    finally:
        client.close()


@pytest.fixture(scope="session")
def ephemeral_user_attributes() -> dict[str, Any]:
    """The attributes this run's own login user is created with.

    This product grants write scopes only to a user whose row carries `is_admin`, so a
    user created without it would hold read scopes alone and every write journey would
    be refused. The plugin owns the fixture's lifecycle and passes this through.
    """
    return {"is_admin": True, "email_verified": True}


def resolve_run_role_arn(env: Any) -> str:
    """The ARN of the run role a created workspace carries, or an empty string.

    Read from `E2E_RUN_ROLE_ARN` alone. The reusable workflow forwards every `E2E_*`
    Environment variable, so the ARN the environment was applied with arrives directly
    and nothing has to be rebuilt from an account id and a naming convention that
    Terraform is free to change.
    """
    del env
    return os.environ.get(RUN_ROLE_ARN_VARIABLE, "").strip()


def resolve_journey_run_role_arn(env: Any) -> str:
    """The ARN that decides whether the browser journeys are declared.

    The journeys never submit an ARN: the create form no longer carries one, and the role
    is saved afterwards through the setup checklist. So any syntactically real ARN is
    enough to declare them, and the local stack sets `E2E_JOURNEY_RUN_ROLE_ARN` to a
    placeholder to exercise them on every pull request.

    It is a separate variable from `E2E_RUN_ROLE_ARN` on purpose. That one also gates the
    API run lifecycle cases, which upload a configuration to S3 and really do assume the
    role, and the local stack has neither, so pointing it at a placeholder would turn
    their skips into failures.
    """
    return os.environ.get(JOURNEY_RUN_ROLE_ARN_VARIABLE, "").strip() or resolve_run_role_arn(env)


@pytest.fixture(scope="session")
def run_role_arn(e2e_env: Any) -> str:
    """The run role ARN a created workspace carries, skipping when there is none."""
    value = resolve_run_role_arn(e2e_env)
    if not value:
        pytest.skip("no e2e run role is available, so no workspace can be created")
    return value


@pytest.fixture(scope="session")
def step_up_again(user_session: Any, credentials: Any) -> Callable[[], Any]:
    """Step the run's login up and hand back its client, for a gated call made long after the case began.

    `stepped_up_session` steps up once, when a case starts, but a plan and an apply can
    outlast the step-up window, and a module scoped fixture cannot use a function scoped
    one. So a gated call that comes late steps up again right before it is sent.
    """

    def again() -> Any:
        """Step up now and return the shared authenticated client."""
        return step_up(user_session, credentials.password).client

    return again


@pytest.fixture(scope="session")
def e2e_project_id(api: Any) -> str:
    """The id of the `e2e` project, created where the environment has none, as on a local stack.

    Workers start at once under xdist, so a create that loses the race to another
    worker reads the project back rather than failing.
    """

    def find() -> str:
        """The project's id, or an empty string when there is none."""
        listed = api.get("/api/v1/projects")
        if listed.status_code != 200:
            pytest.fail(f"listing projects answered {listed.status_code}: {listed.text[:400]}")
        for project in listed.json().get("items", []):
            if str(project.get("name", "")).casefold() == E2E_PROJECT_NAME:
                return str(project["project_id"])
        return ""

    found = find()
    if found:
        return found
    created = api.post("/api/v1/projects", json={"name": E2E_PROJECT_NAME})
    if created.status_code in (200, 201):
        return str(created.json()["project_id"])
    found = find()
    if created.status_code == 409 and found:
        return found
    pytest.fail(f"creating the e2e project answered {created.status_code}: {created.text[:400]}")


@pytest.fixture
def make_workspace(  # noqa: PLR0917, PLR0913
    api: Any,
    e2e_env: Any,
    run_role_arn: str,
    e2e_project_id: str,
    created_resources: list[Any],
    step_up_again: Callable[[], Any],
) -> Iterator[Callable[[], dict[str, Any]]]:
    """Hand out workspaces this run owns, each registered for cleanup before it is used.

    Teardown ends every run the case left behind and safe deletes each workspace,
    whether the case passed or failed, so no execution, state object or run row
    outlives it. A workspace still managing resources is force deleted and the
    teardown fails, naming it. The delete is step-up gated, so teardown steps up first.

    Yields:
        A function that creates one workspace in the `e2e` project and returns its body.
    """
    workspace_ids: list[str] = []

    def make() -> dict[str, Any]:
        """Create one workspace and return its body."""
        body = {
            "name": f"{e2e_env.resource_prefix}{secrets.token_hex(3)}",
            "engine": "terraform",
            "engine_version": "1.11.0",
            "run_role_arn": run_role_arn,
            "project_id": e2e_project_id,
        }
        response = api.post("/api/v1/workspaces", json=body)
        if response.status_code not in (200, 201):
            pytest.fail(f"creating the workspace answered {response.status_code}: {response.text[:400]}")
        created = dict(response.json())
        created_resources.append({"kind": "workspace", "id": created["workspace_id"]})
        workspace_ids.append(str(created["workspace_id"]))
        return created

    try:
        yield make
    finally:
        outcomes = [_delete_workspace(step_up_again(), workspace_id) for workspace_id in workspace_ids]
        failure = "; ".join(outcome for outcome in outcomes if outcome)
        if failure:
            pytest.fail(f"e2e teardown did not leave the workspace cleanly deleted: {failure}")


@pytest.fixture
def workspace(make_workspace: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """One workspace this run owns, deleted on teardown by `make_workspace`."""
    return make_workspace()

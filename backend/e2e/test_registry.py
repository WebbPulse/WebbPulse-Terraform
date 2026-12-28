"""The module registry protocol against the deployed staging stage.

Read only against a durable fixture: `WebbPulse/registry-proof/null` 0.1.0, published
from the `v0.1.0` tag in `WebbPulse/webbpulse-terraform-staging-e2e` by the Actions
upload route that tag webhook publishing has since replaced. The tag points at commit
`a8e56530de047bac44a2b5404dadd461a254f3e2` on the `registry-proof` branch, which holds
the module under `registry-proof/`. The version rows remain with no module row, so no
repository is connected to it and nothing republishes it. Keep the branch, the tag and
the rows: a published version is immutable, so these cases always compare against the
same bytes, and a new fixture needs a new version.

The cases mint `wpk_` keys through `POST /api/v1/api-keys` as the run's signed-in user
and revoke them on teardown, whatever the outcome. The protocol routes are exposed past
the staging gate with no gateway authorizer, so they are called with plain `httpx` and
no gate header, exactly as `terraform init` calls them. Skipped outside staging, since
only staging carries the fixture, and on the read-only production smoke because a key
is minted. No key, token or download URL is ever printed.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tarfile
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin

import httpx
import pytest
from terraform_cli import find_or_fetch_terraform

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

REGISTRY_HOST = "staging.terraform.webbpulse.com"
API_HOST = "api.staging.terraform.webbpulse.com"
NAMESPACE, NAME, PROVIDER = "WebbPulse", "registry-proof", "null"
VERSION = "0.1.0"
FIXTURE_REPOSITORY = "WebbPulse/webbpulse-terraform-staging-e2e"
FIXTURE_SHA = "a8e56530de047bac44a2b5404dadd461a254f3e2"
FIXTURE_TAG = f"v{VERSION}"
FIXTURE_DIRECTORY = "registry-proof"
FIXTURE_MAIN_TF_SHA256 = "76a7940e7cae6081a3b7a8c84571d4ab6b3ae3eb51f4917c510aa66d1450f1a1"
REGISTRY_READ = "registry:read"
OTHER_SCOPE = "workspaces:read"
TOKEN_VARIABLE = "TF_TOKEN_" + REGISTRY_HOST.replace(".", "_").replace("-", "__")
MODULES_URL = f"https://{API_HOST}/v1/modules/{NAMESPACE}/{NAME}/{PROVIDER}"
TIMEOUT_SECONDS = 30
INIT_TIMEOUT_SECONDS = 300

pytestmark = [
    pytest.mark.e2e_writes,
    pytest.mark.xdist_group("registry"),
    pytest.mark.skipif(
        os.environ.get("E2E_ENVIRONMENT", "").strip().lower() != "staging",
        reason="the registry fixture module is published on staging only",
    ),
]


def _mint(api: Any, e2e_env: Any, label: str, scopes: list[str]) -> dict[str, Any]:
    """Mint one key carrying `scopes`, failing without ever echoing a minted plaintext."""
    response = api.post("/api/v1/api-keys", json={"name": f"{e2e_env.resource_prefix}{label}", "scopes": scopes})
    if response.status_code != 201:
        pytest.fail(f"minting the {label} key answered {response.status_code}: {response.text[:400]}")
    body = dict(response.json())
    assert body["key"].startswith("wpk_"), "the minted key is not a wpk_ key"
    assert sorted(body["scopes"]) == sorted(scopes), f"the {label} key carries {body['scopes']}"
    return body


@pytest.fixture(scope="module")
def registry_keys(e2e_env: Any, step_up_again: Callable[[], Any]) -> Iterator[dict[str, dict[str, Any]]]:
    """A `registry:read` key and a key without it, both revoked on teardown.

    Minting and revoking are step-up gated, so each side steps up first.
    """
    minted: dict[str, dict[str, Any]] = {}
    try:
        api = step_up_again()
        minted["read"] = _mint(api, e2e_env, "registry-read", [REGISTRY_READ])
        minted["other"] = _mint(api, e2e_env, "registry-none", [OTHER_SCOPE])
        yield minted
    finally:
        failures = []
        api = step_up_again()
        for label, body in minted.items():
            response = api.delete(f"/api/v1/api-keys/{body['key_id']}")
            if response.status_code != 200 or not response.json().get("revoked_at"):
                failures.append(f"{label} ({response.status_code})")
        if failures:
            pytest.fail(f"e2e teardown could not revoke the registry keys: {', '.join(failures)}")


def _get(url: str, key: str | None = None) -> httpx.Response:
    """A plain GET, as Terraform sends it, with the key as a bearer when given."""
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return httpx.get(url, headers=headers, timeout=TIMEOUT_SECONDS, follow_redirects=False)


def _download_url(key: str) -> str:
    """The `X-Terraform-Get` location the download route answers for the fixture, resolved as Terraform does.

    Terraform prints this location when a fetch fails, so it must hold no AWS signature.
    """
    route = f"{MODULES_URL}/{VERSION}/download"
    response = _get(route, key)
    assert response.status_code == 204, f"download answered {response.status_code}: {response.text[:400]}"
    location = response.headers.get("X-Terraform-Get", "")
    assert location.startswith("./download?"), "download carried no location relative to its own route"
    assert "x-amz-" not in location.lower(), "download carried an AWS signature"
    return urljoin(route, location)


def _matches_fixture(content: bytes) -> bool:
    """Whether `content` is the fixture's `main.tf` at commit `FIXTURE_SHA`.

    Args:
        content: The bytes of a `main.tf` read from a tarball or an installed module.

    Returns:
        True when its SHA-256 equals the pinned digest of the tagged fixture file.
    """
    return hashlib.sha256(content).hexdigest() == FIXTURE_MAIN_TF_SHA256


def _terraform_files(payload: bytes) -> dict[str, bytes]:
    """Every `.tf` file in a gzipped tarball, by its path relative to the module root."""
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.isfile() and member.name.endswith(".tf"):
                extracted = archive.extractfile(member)
                assert extracted is not None
                files[member.name.removeprefix("./")] = extracted.read()
    return files


@pytest.fixture(scope="session")
def terraform_binary(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A `terraform` executable, the one on PATH or the pinned release."""
    return find_or_fetch_terraform(tmp_path_factory)


def test_discovery_is_anonymous_and_points_at_the_api_host() -> None:
    """Service discovery on the SPA host answers without credentials or a gate cookie."""
    response = _get(f"https://{REGISTRY_HOST}/.well-known/terraform.json")
    assert response.status_code == 200, f"discovery answered {response.status_code}: {response.text[:400]}"
    assert response.json().get("modules.v1") == f"https://{API_HOST}/v1/modules/"


def test_versions_lists_the_fixture(registry_keys: dict[str, dict[str, Any]]) -> None:
    """A `registry:read` key sees the published fixture version."""
    response = _get(f"{MODULES_URL}/versions", registry_keys["read"]["key"])
    assert response.status_code == 200, f"versions answered {response.status_code}: {response.text[:400]}"
    versions = [item["version"] for module in response.json()["modules"] for item in module["versions"]]
    assert VERSION in versions, f"versions listed {versions}"


def test_download_serves_the_published_bytes(api: Any, registry_keys: dict[str, dict[str, Any]]) -> None:
    """The tarball behind `X-Terraform-Get` is the one the fixture tag published.

    The location works once, so a copy of it in a log is worthless. The tarball's length
    is the size the ingest recorded, the listing attributes it to the tag's commit in the
    fixture repository, and its only Terraform file is that commit's.
    """
    listing = api.get("/api/v1/registry/modules")
    assert listing.status_code == 200, f"the module listing answered {listing.status_code}: {listing.text[:400]}"
    source = f"{NAMESPACE}/{NAME}/{PROVIDER}".lower()
    modules = [module for module in listing.json()["modules"] if module["source"].lower() == source]
    assert modules, f"the listing has no {source}"
    rows = [row for row in modules[0]["versions"] if row["version"] == VERSION]
    assert rows, f"the listing has no {source} {VERSION}"
    row = rows[0]
    assert row["status"] == "published", f"{VERSION} is {row['status']}"
    assert row["repository"].lower() == FIXTURE_REPOSITORY.lower()
    assert row["sha"] == FIXTURE_SHA

    url = _download_url(registry_keys["read"]["key"])
    tarball = _get(url)
    assert tarball.status_code == 200, f"fetching the tarball answered {tarball.status_code}"
    replayed = _get(url)
    assert replayed.status_code == 401, f"replaying the location answered {replayed.status_code}"
    assert len(tarball.content) == row["size_bytes"], (
        f"the tarball is {len(tarball.content)} bytes, the ingest recorded {row['size_bytes']}"
    )
    files = _terraform_files(tarball.content)
    assert sorted(files) == ["main.tf"], f"the tarball holds {sorted(files)}"
    assert _matches_fixture(files["main.tf"]), "the tarball's main.tf differs from the tagged fixture"


@pytest.mark.parametrize("route", ["versions", f"{VERSION}/download"])
def test_protocol_refuses_without_registry_read(registry_keys: dict[str, dict[str, Any]], route: str) -> None:
    """No key, and a key lacking `registry:read`, are both refused."""
    url = f"{MODULES_URL}/{route}"
    missing = _get(url)
    assert missing.status_code in (401, 403), f"{route} with no key answered {missing.status_code}"
    assert "X-Terraform-Get" not in missing.headers
    unscoped = _get(url, registry_keys["other"]["key"])
    assert unscoped.status_code in (401, 403), f"{route} with an unscoped key answered {unscoped.status_code}"
    assert "X-Terraform-Get" not in unscoped.headers


def test_terraform_init_resolves_the_module(
    registry_keys: dict[str, dict[str, Any]], terraform_binary: str, tmp_path: Path
) -> None:
    """A real `terraform init` installs the fixture from the SPA host's module source.

    The token is set only as `TF_TOKEN_<SPA host>`, and the protocol routes on the API
    host refuse a request without a `registry:read` key, so an install proves Terraform
    carried that host's credential to the API host discovery named. The CLI config is an
    empty file so no credential from the runner's home can stand in for it. The module
    must land under `.terraform/modules` with the tagged fixture's exact bytes.
    """
    key = registry_keys["read"]["key"]
    workdir = tmp_path / "root"
    workdir.mkdir()
    (workdir / "main.tf").write_text(
        f'module "proof" {{\n  source  = "{REGISTRY_HOST}/{NAMESPACE}/{NAME}/{PROVIDER}"\n  version = "{VERSION}"\n}}\n'
    )
    config = tmp_path / "terraformrc"
    config.write_text("")
    env = {name: value for name, value in os.environ.items() if not name.startswith("TF_")}
    env.update({"TF_CLI_CONFIG_FILE": str(config), "TF_IN_AUTOMATION": "1", TOKEN_VARIABLE: key})

    result = subprocess.run(  # noqa: S603
        [terraform_binary, "init", "-input=false", "-no-color"],
        cwd=workdir,
        env=env,
        capture_output=True,
        text=True,
        timeout=INIT_TIMEOUT_SECONDS,
        check=False,
    )
    output = (result.stdout + result.stderr).replace(key, "[redacted]")
    assert result.returncode == 0, f"terraform init exited {result.returncode}: {output[-2000:]}"

    modules_root = (workdir / ".terraform" / "modules").resolve()
    manifest = json.loads((modules_root / "modules.json").read_text())
    installed = [module for module in manifest["Modules"] if module.get("Key") == "proof"]
    assert installed, f"terraform init installed no proof module: {output[-2000:]}"
    assert installed[0]["Source"] == f"{REGISTRY_HOST}/{NAMESPACE}/{NAME}/{PROVIDER}"
    assert installed[0]["Version"] == VERSION
    module_dir = (workdir / installed[0]["Dir"]).resolve()
    assert module_dir.is_relative_to(modules_root), f"the module landed at {installed[0]['Dir']}"
    tf_files = sorted(path.relative_to(module_dir).as_posix() for path in module_dir.rglob("*.tf"))
    assert tf_files == ["main.tf"], f"the installed module holds {tf_files}"
    assert _matches_fixture((module_dir / "main.tf").read_bytes()), "the installed main.tf differs from the fixture"

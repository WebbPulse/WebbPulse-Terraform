"""Provider files and large archives, streamed for a single-use ticket.

The API issues the ticket and the function in `terraform/registry_downloads` redeems it,
so these tests take a location from the real route and fetch it from that function's own
server, loaded from the terraform directory it deploys from.
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import boto3
import httpx
import pytest

from app.common.composition import settings as settings_module
from app.common.core.auth import REGISTRY_READ
from app.common.db import repositories
from app.domains.registry import downloads, providers, service

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from types import ModuleType

    from fastapi.testclient import TestClient

    from app.common.composition.settings import Settings

TERRAFORM = Path(__file__).resolve().parents[4] / "terraform"
HANDLER = TERRAFORM / "registry_downloads" / "handler.py"
STREAM_ID = "abcdefghijklmnopqrstuvwxyz012345"
STREAM_HOST = f"{STREAM_ID}.lambda-url.us-west-2.on.aws"
MODULE_DOWNLOAD = "/v1/modules/WebbPulse/example/aws/1.2.3/download"
PROVIDER_DOWNLOAD = "/v1/providers/WebbPulse/webbpulse/0.1.0/download/linux/amd64"
FILES = {
    "download_url": ("terraform-provider-webbpulse_0.1.0_linux_amd64.zip", b"zip bytes" * 400_000),
    "shasums_url": ("terraform-provider-webbpulse_0.1.0_SHA256SUMS", b"sums"),
    "shasums_signature_url": ("terraform-provider-webbpulse_0.1.0_SHA256SUMS.sig", b"signature"),
}


@pytest.fixture
def streaming(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Settings of a deployment whose streaming function exists."""
    monkeypatch.setenv("REGISTRY_STREAM_ID", STREAM_ID)
    settings_module.get_settings.cache_clear()
    assert settings.ARTIFACTS_BUCKET == settings_module.get_settings().ARTIFACTS_BUCKET
    return settings_module.get_settings()


@pytest.fixture
def reader(streaming: Settings, scoped_client: Callable[..., Any]) -> Iterator[TestClient]:  # noqa: ARG001
    """A client holding only `registry:read`."""
    with scoped_client(REGISTRY_READ) as client:
        yield client


@pytest.fixture(scope="module")
def handler() -> ModuleType:
    """The streaming function's handler, loaded by path since it deploys as a lone directory."""
    spec = importlib.util.spec_from_file_location("registry_downloads_handler", HANDLER)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def stream(handler: ModuleType, settings: Settings) -> Iterator[httpx.Client]:
    """A client of the function's own server, reading the same table and bucket as the API."""
    server = handler.DownloadServer(
        ("127.0.0.1", 0),
        dynamodb=boto3.client("dynamodb", region_name="us-west-2"),
        s3=boto3.client("s3", region_name="us-west-2"),
        table=repositories.registry(settings).table.name,
        bucket=settings.ARTIFACTS_BUCKET,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    with httpx.Client(base_url=f"http://127.0.0.1:{server.server_address[1]}", trust_env=False) as client:
        yield client
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def provider_release(settings: Settings) -> None:
    """One published provider version with its three files stored."""
    keys = {name: providers.artifact_key("WebbPulse", "webbpulse", "0.1.0", name) for name, _ in FILES.values()}
    s3 = boto3.client("s3", region_name="us-west-2")
    for name, content in FILES.values():
        s3.put_object(Bucket=settings.ARTIFACTS_BUCKET, Key=keys[name], Body=content)
    zip_name, zip_bytes = FILES["download_url"]
    repositories.registry(settings).put(
        {
            "pk": providers.provider_pk("WebbPulse", "webbpulse"),
            "sk": service.version_sk("0.1.0"),
            "namespace": "WebbPulse",
            "type": "webbpulse",
            "version": "0.1.0",
            "status": service.PUBLISHED,
            "protocols": ["6.0"],
            "platforms": [
                {
                    "os": "linux",
                    "arch": "amd64",
                    "filename": zip_name,
                    "shasum": hashlib.sha256(zip_bytes).hexdigest(),
                    "key": keys[zip_name],
                }
            ],
            "shasums_key": keys[FILES["shasums_url"][0]],
            "signature_key": keys[FILES["shasums_signature_url"][0]],
            "key_id": "ABCD",
            "ascii_armor": "armored",
        }
    )


@pytest.fixture
def module_location(
    module: Any,  # noqa: ARG001
    publish: Callable[[str], dict[str, str]],
    reader: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    """The location of a published module archive too large for the API function to answer with."""
    publish("1.2.3")
    monkeypatch.setattr(downloads, "MAX_SERVED_BYTES", 1)
    response = reader.get(MODULE_DOWNLOAD)
    assert response.status_code == 204, response.text
    return response.headers["X-Terraform-Get"]


def fetch(stream: httpx.Client, location: str, method: str = "GET") -> httpx.Response:
    """Request a location from the function as Go does, the URL's password as basic authorization."""
    parts = urlsplit(location)
    assert parts.scheme == "https"
    assert parts.hostname == STREAM_HOST
    target = f"{parts.path}?{parts.query}" if parts.query else parts.path
    auth = (parts.username, parts.password) if parts.username and parts.password else None
    return stream.request(method, target, auth=auth)


@pytest.mark.usefixtures("provider_release")
def test_every_provider_file_streams_from_a_location_with_no_aws_parameters(
    reader: TestClient, stream: httpx.Client
) -> None:
    """Terraform gets the exact bytes, and the ticket sits only where Go redacts it."""
    response = reader.get(PROVIDER_DOWNLOAD)

    assert response.status_code == 200, response.text
    assert "X-Amz-" not in response.text
    body = response.json()
    passwords = {urlsplit(body[field]).password for field in FILES}
    assert len(passwords) == len(FILES)
    for field, (name, content) in FILES.items():
        assert not urlsplit(body[field]).query
        assert urlsplit(body[field]).path == f"/{name}"
        fetched = fetch(stream, body[field])
        assert fetched.status_code == 200
        assert fetched.content == content
        assert fetched.headers["Cache-Control"] == "no-store"


@pytest.mark.usefixtures("provider_release")
def test_a_provider_location_works_once(reader: TestClient, stream: httpx.Client) -> None:
    """Whoever reads a used location out of a log gets nothing."""
    location = reader.get(PROVIDER_DOWNLOAD).json()["download_url"]

    assert fetch(stream, location).status_code == 200
    replayed = fetch(stream, location)

    assert replayed.status_code == 401
    assert replayed.content == b""


def test_a_large_module_streams_once_and_a_probe_does_not_spend_its_ticket(
    module_location: str, stream: httpx.Client, settings: Settings
) -> None:
    """Terraform's getter may send HEAD before GET, and unpacks by the `archive` parameter."""
    assert "X-Amz-" not in module_location
    assert parse_qs(urlsplit(module_location).query)["archive"] == ["tar.gz"]

    assert fetch(stream, module_location, "HEAD").status_code == 405
    fetched = fetch(stream, module_location)

    assert fetched.status_code == 200
    assert fetched.headers["Content-Type"] == service.MODULE_CONTENT_TYPE
    assert fetched.content == service.archive("WebbPulse", "example", "aws", "1.2.3", settings=settings)
    assert fetch(stream, module_location).status_code == 401


def test_an_expired_ticket_is_refused(
    module_location: str, stream: httpx.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DynamoDB may keep a dead row for days, so the function checks the time itself."""
    later = time.time() + downloads.TICKET_TTL + 1
    monkeypatch.setattr(time, "time", lambda: later)

    assert fetch(stream, module_location).status_code == 401


def test_a_ticket_for_the_api_route_is_worthless_on_the_function(
    module: Any,  # noqa: ARG001
    publish: Callable[[str], dict[str, str]],
    reader: TestClient,
    stream: httpx.Client,
) -> None:
    """The two kinds of ticket are stored apart, so neither side redeems the other's."""
    publish("1.2.3")
    location = reader.get(MODULE_DOWNLOAD).headers["X-Terraform-Get"]

    assert stream.get("/1.2.3.tar.gz?" + urlsplit(location).query).status_code == 401
    assert reader.get(MODULE_DOWNLOAD + "?" + urlsplit(location).query).status_code == 200


@pytest.mark.parametrize(
    "authorization", [None, "Bearer abc", "Basic !!", "Basic dGlja2V0Og==", "Basic dGlja2V0Ondyb25n"]
)
def test_a_request_without_a_live_ticket_is_refused(stream: httpx.Client, authorization: str | None) -> None:
    """Missing, malformed, empty and unknown tickets all look the same from outside."""
    headers = {"Authorization": authorization} if authorization else {}

    response = stream.get("/file.zip", headers=headers)

    assert response.status_code == 401
    assert response.content == b""


def test_a_missing_object_answers_502_and_logs_no_ticket(
    module_location: str, stream: httpx.Client, settings: Settings, capfd: pytest.CaptureFixture[str]
) -> None:
    """The log names the failure, never the request that met it."""
    key = service.published_key("WebbPulse", "example", "aws", "1.2.3", settings=settings)
    boto3.client("s3", region_name="us-west-2").delete_object(Bucket=settings.ARTIFACTS_BUCKET, Key=key)

    assert fetch(stream, module_location).status_code == 502

    captured = capfd.readouterr()
    assert "registry.stream_object_unreadable" in captured.out
    assert parse_qs(urlsplit(module_location).query)["token"][0] not in captured.out + captured.err
    assert fetch(stream, module_location).status_code == 401


def test_the_health_path_answers_without_a_ticket(stream: httpx.Client) -> None:
    """The Web Adapter polls it before letting requests through."""
    assert stream.get("/health").status_code == 200


def test_the_public_function_reserves_a_bounded_concurrency() -> None:
    """Anonymous callers can hold at most a fixed, validated share of the account's concurrency."""
    source = (TERRAFORM / "registry_downloads.tf").read_text()
    function = re.search(r'resource "aws_lambda_function" "registry_downloads" \{(.*?)\n\}', source, re.DOTALL)
    assert function is not None
    assert re.search(
        r"^\s*reserved_concurrent_executions\s*=\s*var\.registry_downloads_concurrency\s*$",
        function.group(1),
        re.MULTILINE,
    )
    variable = re.search(r'variable "registry_downloads_concurrency" \{(.*?)\n\}', source, re.DOTALL)
    assert variable is not None
    default = re.search(r"^\s*default\s*=\s*(\d+)\s*$", variable.group(1), re.MULTILINE)
    assert default is not None
    assert 1 <= int(default.group(1)) <= 50
    assert "var.registry_downloads_concurrency >= 1" in variable.group(1)

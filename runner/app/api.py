"""The runner's half of the runs domain API and the presigned artifact transfers."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, cast

import httpx

from app.models import ArtifactKind, ArtifactUpload, Bundle, PhaseResult, RefreshedCredentials, RunnerEnv

if TYPE_CHECKING:
    from pathlib import Path

DEFAULT_TIMEOUT = httpx.Timeout(30.0, read=120.0)


class ApiError(RuntimeError):
    """The runs domain rejected a call or could not be reached.

    `error_code` is the machine readable code a rejection's detail carried, empty
    when it carried none.
    """

    def __init__(self, message: str, error_code: str = "") -> None:
        """Carry the API's message and its short error code, empty when it named none."""
        super().__init__(message)
        self.error_code = error_code


class HeartbeatRefusedError(ApiError):
    """The control plane says the phase is no longer this task's to run."""


class CredentialsRefusedError(ApiError):
    """The control plane will not vend this phase another session."""


REFUSED_HEARTBEAT_STATUSES = frozenset({401, 403, 404, 409})
"""Heartbeat answers that mean the run ended or moved on, as opposed to a passing outage."""


def _rejection_field(response: httpx.Response, field: str) -> str:
    """One string field of a rejection's body, empty when the body has none.

    The API's error envelope carries its fields at the top level; a bare FastAPI
    detail object is read too.
    """
    try:
        body: object = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    envelope = cast("dict[str, object]", body)
    detail = envelope.get("detail")
    source = cast("dict[str, object]", detail) if isinstance(detail, dict) else envelope
    value = source.get(field)
    return value if isinstance(value, str) else ""


def _error_code(response: httpx.Response) -> str:
    """The `error_code` of a rejection, empty when the body has none."""
    return _rejection_field(response, "error_code")


REJECTION_MESSAGE_MAX_LENGTH = 1024
"""How much of a rejection's message a failure's cause keeps."""


def _error_message(response: httpx.Response) -> str:
    """The `message` of a rejection, whitespace collapsed and capped, empty when the body has none."""
    return " ".join(_rejection_field(response, "message").split())[:REJECTION_MESSAGE_MAX_LENGTH]


class RunnerApi:
    """Fetches the bundle, moves artifacts over presigned URLs and posts the result."""

    def __init__(self, env: RunnerEnv, client: httpx.Client) -> None:
        """Bind the client to the runner's environment and HTTP client."""
        self._env = env
        self._client = client
        self._token = ""

    @property
    def has_token(self) -> bool:
        """Whether the exchange has given this client a run token to call the API with."""
        return bool(self._token)

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    def exchange_token(self, signed_headers: dict[str, str]) -> str:
        """Trade the task's signed identity for the run token and use it from now on."""
        url = f"{self._env.api_base_url}/api/v1/runs/{self._env.run_id}/runner-token"
        try:
            response = self._client.post(url, json={"headers": signed_headers})
        except httpx.HTTPError as error:
            msg = f"run token exchange failed: {type(error).__name__}"
            raise ApiError(msg) from error
        if response.status_code != HTTPStatus.OK:
            msg = f"run token exchange returned {response.status_code}"
            raise ApiError(msg)
        try:
            token = str(response.json()["run_token"])
        except (ValueError, KeyError, TypeError) as error:
            msg = "run token exchange returned no token"
            raise ApiError(msg) from error
        if not token:
            msg = "run token exchange returned no token"
            raise ApiError(msg)
        self._token = token
        return token

    def fetch_bundle(self) -> Bundle:
        """Read the phase bundle, raising `ApiError` on any non success response."""
        url = f"{self._env.api_base_url}/api/v1/runs/{self._env.run_id}/bundle"
        try:
            response = self._client.get(url, headers=self._headers)
        except httpx.HTTPError as error:
            msg = f"bundle fetch failed: {type(error).__name__}"
            raise ApiError(msg) from error
        if response.status_code != HTTPStatus.OK:
            message = _error_message(response)
            msg = f"bundle fetch returned {response.status_code}" + (f": {message}" if message else "")
            raise ApiError(msg, _error_code(response))
        try:
            return Bundle.model_validate(response.json())
        except ValueError as error:
            msg = "bundle payload was not a valid bundle"
            raise ApiError(msg) from error

    def post_phase_result(self, result: PhaseResult) -> None:
        """Report the phase outcome, raising `ApiError` when the API rejects it.

        `None` fields are left out rather than sent as null, which the API's
        phase result schema reads as absent and so as the empty default. Empty
        `diagnostics` are left out too, so a successful phase's payload is what an
        API that predates them reads.
        """
        url = f"{self._env.api_base_url}/api/v1/runs/{self._env.run_id}/phase-result"
        excluded = None if result.diagnostics else {"diagnostics"}
        payload = result.model_dump(mode="json", exclude_none=True, exclude=excluded)
        try:
            response = self._client.post(url, headers=self._headers, json=payload)
        except httpx.HTTPError as error:
            msg = f"phase result post failed: {type(error).__name__}"
            raise ApiError(msg) from error
        if response.status_code >= HTTPStatus.BAD_REQUEST:
            message = _error_message(response)
            msg = f"phase result post returned {response.status_code}" + (f": {message}" if message else "")
            raise ApiError(msg, _error_code(response))

    def heartbeat(self) -> None:
        """Tell the control plane this phase is still running.

        A refusal the run itself caused raises `HeartbeatRefusedError`; an outage or a
        server error raises a plain `ApiError`, which the next beat may outlive.
        """
        url = f"{self._env.api_base_url}/api/v1/runs/{self._env.run_id}/heartbeat"
        try:
            response = self._client.post(url, headers=self._headers, json={"phase": self._env.phase})
        except httpx.HTTPError as error:
            msg = f"heartbeat failed: {type(error).__name__}"
            raise ApiError(msg) from error
        if response.status_code in REFUSED_HEARTBEAT_STATUSES:
            code = _error_code(response)
            raise HeartbeatRefusedError(f"heartbeat refused with {response.status_code} {code}".rstrip(), code)
        if response.status_code >= HTTPStatus.BAD_REQUEST:
            msg = f"heartbeat returned {response.status_code}"
            raise ApiError(msg)

    def refresh_credentials(self) -> RefreshedCredentials:
        """Ask for fresh run role and state sessions for this phase.

        A refusal the run itself caused raises `CredentialsRefusedError`; an outage or a
        server error raises a plain `ApiError`, which a later attempt may outlive.
        Nothing about the keys goes into either error.
        """
        url = f"{self._env.api_base_url}/api/v1/runs/{self._env.run_id}/credentials"
        try:
            response = self._client.post(url, headers=self._headers, json={"phase": self._env.phase})
        except httpx.HTTPError as error:
            msg = f"credential refresh failed: {type(error).__name__}"
            raise ApiError(msg) from error
        if response.status_code in REFUSED_HEARTBEAT_STATUSES:
            code = _error_code(response)
            raise CredentialsRefusedError(
                f"credential refresh refused with {response.status_code} {code}".rstrip(), code
            )
        if response.status_code != HTTPStatus.OK:
            msg = f"credential refresh returned {response.status_code}"
            raise ApiError(msg)
        try:
            return RefreshedCredentials.model_validate(response.json())
        except ValueError as error:
            msg = "credential refresh returned no usable credentials"
            raise ApiError(msg) from error

    def download(self, url: str, destination: Path) -> Path:
        """Stream a presigned GET to disk."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._client.stream("GET", url) as response:
                if response.status_code != HTTPStatus.OK:
                    msg = f"download returned {response.status_code}"
                    raise ApiError(msg)
                with destination.open("wb") as handle:
                    for chunk in response.iter_bytes():
                        handle.write(chunk)
        except httpx.HTTPError as error:
            msg = f"download failed: {type(error).__name__}"
            raise ApiError(msg) from error
        return destination

    def request_upload(self, artifact: ArtifactKind, size_bytes: int) -> ArtifactUpload:
        """Ask the runs domain where one artifact of a known size goes.

        The size has to be the exact byte count: the API signs it as
        `Content-Length`, so a URL minted for one length authorises no other.
        """
        url = f"{self._env.api_base_url}/api/v1/runs/{self._env.run_id}/artifact-uploads"
        payload = {"artifact": artifact, "size_bytes": size_bytes}
        try:
            response = self._client.post(url, headers=self._headers, json=payload)
        except httpx.HTTPError as error:
            msg = f"{artifact} upload request failed: {type(error).__name__}"
            raise ApiError(msg) from error
        if response.status_code >= HTTPStatus.BAD_REQUEST:
            msg = f"{artifact} upload request returned {response.status_code}"
            raise ApiError(msg)
        try:
            return ArtifactUpload.model_validate(response.json())
        except ValueError as error:
            msg = f"{artifact} upload request returned no usable url"
            raise ApiError(msg) from error

    def upload_artifact(self, artifact: ArtifactKind, body: bytes) -> bool:
        """Request a URL for exactly these bytes and PUT them with its headers.

        The headers come back signed, so they are sent verbatim and nothing is
        added: a `Content-Length` that differs from the signed one is refused by
        S3, which is what made a fixed ceiling unusable here.
        """
        upload = self.request_upload(artifact, len(body))
        try:
            response = self._client.put(upload.url, content=body, headers=upload.headers)
        except httpx.HTTPError as error:
            msg = f"{artifact} upload failed: {type(error).__name__}"
            raise ApiError(msg) from error
        if response.status_code >= HTTPStatus.BAD_REQUEST:
            msg = f"{artifact} upload returned {response.status_code}"
            raise ApiError(msg)
        return True

    def upload_file(self, artifact: ArtifactKind, source: Path) -> bool:
        """Upload one artifact from disk, reporting whether there was a file to send."""
        if not source.exists():
            return False
        return self.upload_artifact(artifact, source.read_bytes())

    def upload_text(self, artifact: ArtifactKind, body: str) -> bool:
        """Upload one artifact held in memory."""
        return self.upload_artifact(artifact, body.encode())


def build_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """An httpx client with the runner's timeouts, or one wired to a test transport."""
    if transport is not None:
        return httpx.Client(transport=transport, timeout=DEFAULT_TIMEOUT)
    return httpx.Client(timeout=DEFAULT_TIMEOUT, follow_redirects=True)

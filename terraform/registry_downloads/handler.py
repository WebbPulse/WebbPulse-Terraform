"""Streams one registry file to whoever holds its single-use ticket.

Provider zips and large module archives do not fit the API function's buffered
response, so the API answers Terraform with a location on this function instead. The
function URL is open to anyone and the ticket is the whole authorization: random,
stored only as a hash, bound to one object, deleted by the first request that presents
it and dead at its `expires_at`. The API writes tickets in
`backend/app/domains/registry/downloads.py`.

A provider's location carries the ticket as the password in the URL, which Go sends as
basic authorization and leaves out when it prints a failed request. A module's carries
it as the `token` query parameter, since Terraform prints that location either way.

It runs as a plain HTTP server behind the Lambda Web Adapter in response streaming
mode. No request line, header or ticket is ever logged.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import sys
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Final, NamedTuple
from urllib.parse import parse_qs, urlsplit

import boto3
from botocore.exceptions import BotoCoreError, ClientError

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.client import DynamoDBClient
    from mypy_boto3_s3.client import S3Client

TICKET_PK_PREFIX: Final = "STREAM#"
TICKET_SK: Final = "DOWNLOAD"
CHUNK_BYTES: Final = 1 << 20
HEALTH_PATH: Final = "/health"


class Grant(NamedTuple):
    """The one object a spent ticket buys."""

    key: str
    content_type: str


def presented_ticket(target: str, authorization: str | None) -> str | None:
    """The ticket a request carries, or None.

    Args:
        target: The request target, path and query.
        authorization: The `Authorization` header, if there is one.

    Returns:
        The `token` query parameter, else the basic authorization password.
    """
    tokens = parse_qs(urlsplit(target).query).get("token")
    if tokens:
        return tokens[0]
    scheme, _, encoded = (authorization or "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(encoded, validate=True).decode()
    except (binascii.Error, UnicodeDecodeError):
        return None
    return decoded.partition(":")[2] or None


def spend(dynamodb: DynamoDBClient, table: str, ticket: str) -> Grant | None:
    """Delete one ticket and return what it buys, so only one request can ever hold it.

    The expiry is checked here because DynamoDB deletes expired rows late.

    Args:
        dynamodb: The DynamoDB client.
        table: The registry table's name.
        ticket: The presented ticket.

    Returns:
        The grant, or None for a ticket that is unknown, spent or expired.
    """
    digest = hashlib.sha256(ticket.encode()).hexdigest()
    row = dynamodb.delete_item(
        TableName=table,
        Key={"pk": {"S": TICKET_PK_PREFIX + digest}, "sk": {"S": TICKET_SK}},
        ReturnValues="ALL_OLD",
    ).get("Attributes")
    if not row or int(row["expires_at"].get("N", "0")) <= time.time():
        return None
    return Grant(row["object_key"].get("S", ""), row["content_type"].get("S", ""))


class DownloadServer(ThreadingHTTPServer):
    """An HTTP server holding the clients and names every request shares."""

    daemon_threads = True

    def __init__(
        self, address: tuple[str, int], *, dynamodb: DynamoDBClient, s3: S3Client, table: str, bucket: str
    ) -> None:
        """Bind to `address` and keep what a request needs to redeem a ticket."""
        super().__init__(address, DownloadHandler)
        self.dynamodb = dynamodb
        self.s3 = s3
        self.table = table
        self.bucket = bucket


class DownloadHandler(BaseHTTPRequestHandler):
    """Answers a ticket with its object, and everything else with a bare status."""

    protocol_version = "HTTP/1.1"

    @property
    def downloads(self) -> DownloadServer:
        """The server holding this request's clients.

        Raises:
            TypeError: The handler was mounted on some other server.
        """
        if not isinstance(self.server, DownloadServer):
            raise TypeError
        return self.server

    def do_GET(self) -> None:
        """Spend the presented ticket and stream the object it buys.

        Every refused ticket gets the same 401, so nothing tells a spent one from a wrong one.
        """
        if self.path == HEALTH_PATH:
            self._refuse(HTTPStatus.OK)
            return
        ticket = presented_ticket(self.path, self.headers.get("Authorization"))
        try:
            grant = spend(self.downloads.dynamodb, self.downloads.table, ticket) if ticket else None
        except (BotoCoreError, ClientError) as error:
            self._fail("registry.stream_ticket_unreadable", error)
            return
        if grant is None:
            self._refuse(HTTPStatus.UNAUTHORIZED)
            return
        self._stream(grant)

    def do_HEAD(self) -> None:
        """Refuse without touching the ticket, since module fetches probe with HEAD first."""
        self._refuse(HTTPStatus.METHOD_NOT_ALLOWED)

    def _stream(self, grant: Grant) -> None:
        """Copy one object to the caller, dropping the connection if S3 fails part way."""
        try:
            stored = self.downloads.s3.get_object(Bucket=self.downloads.bucket, Key=grant.key)
        except (BotoCoreError, ClientError) as error:
            self._fail("registry.stream_object_unreadable", error)
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", grant.content_type)
        self.send_header("Content-Length", str(stored["ContentLength"]))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            for chunk in stored["Body"].iter_chunks(CHUNK_BYTES):
                self.wfile.write(chunk)
        except (BotoCoreError, OSError) as error:
            self.close_connection = True
            _log("registry.stream_interrupted", error)

    def _fail(self, event: str, error: Exception) -> None:
        """Record why a request could not be served and answer 502."""
        _log(event, error)
        self._refuse(HTTPStatus.BAD_GATEWAY)

    def _refuse(self, status: HTTPStatus) -> None:
        """Answer a bodyless status."""
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Log nothing, because the default line prints the request target and its ticket."""


def _log(event: str, error: Exception) -> None:
    """Write one JSON line naming the failure's type, never the request."""
    code = error.response.get("Error", {}).get("Code") if isinstance(error, ClientError) else None
    sys.stdout.write(json.dumps({"level": "ERROR", "event": event, "error": code or type(error).__name__}) + "\n")
    sys.stdout.flush()


def main() -> None:
    """Serve on the Web Adapter's port until the function stops."""
    DownloadServer(
        ("127.0.0.1", int(os.environ["AWS_LWA_PORT"])),
        dynamodb=boto3.client("dynamodb"),
        s3=boto3.client("s3"),
        table=os.environ["REGISTRY_TABLE"],
        bucket=os.environ["ARTIFACTS_BUCKET"],
    ).serve_forever()


if __name__ == "__main__":
    main()

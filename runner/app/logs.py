"""Redaction and the CloudWatch Logs sink the engine's output is streamed to."""

from __future__ import annotations

import contextlib
import json
import sys
import threading
import time
from typing import TYPE_CHECKING, Protocol, Self

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from types import TracebackType

    from mypy_boto3_logs.client import CloudWatchLogsClient
else:
    CloudWatchLogsClient = object

REDACTED = "[redacted]"
MIN_REDACTABLE_LENGTH = 4
MAX_BATCH_EVENTS = 500


def encoded_forms(secret: str) -> list[str]:
    """The ways one value can appear in a log line, the value itself first.

    The log is scrubbed a line at a time, so a multi-line value is also covered by
    each of its lines. The engine and the providers print strings JSON or HCL
    quoted, which escapes quotes, backslashes, control characters and template
    sequences, so those spellings are covered too.

    Args:
        secret: The value to mask.

    Returns:
        The value, each of its non-blank lines stripped, and its JSON and HCL
        escaped bodies, without duplicates.
    """
    forms = [secret]
    forms.extend(line.strip() for line in secret.splitlines())
    json_ascii = json.dumps(secret)[1:-1]
    json_unicode = json.dumps(secret, ensure_ascii=False)[1:-1]
    hcl = json_unicode.replace("${", "$${").replace("%{", "%%{")
    forms.extend([json_ascii, json_unicode, hcl])
    return list(dict.fromkeys(form for form in forms if form))


class Redactor:
    """Replaces known sensitive values with a placeholder before anything is emitted.

    Values can be added from another thread while lines are scrubbed: an addition
    swaps in a new list, so a scrub in flight reads a complete one.
    """

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        """Redact every non-empty value in `secrets`."""
        self._lock = threading.Lock()
        self._secrets: list[str] = []
        for secret in secrets:
            self.add(secret)

    def add(self, secret: str | None) -> None:
        """Register one more value to mask, with every encoded form of it.

        Forms too short to be meaningful are ignored, as is an empty value.

        Args:
            secret: The value to mask.
        """
        if not secret:
            return
        forms = [form for form in encoded_forms(secret) if len(form) >= MIN_REDACTABLE_LENGTH]
        with self._lock:
            new = [form for form in forms if form not in self._secrets]
            if new:
                self._secrets = sorted([*self._secrets, *new], key=len, reverse=True)

    def extend(self, secrets: Iterable[str]) -> None:
        """Register several values to mask."""
        for secret in secrets:
            self.add(secret)

    def scrub(self, text: str) -> str:
        """Mask every registered value found in the text."""
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, REDACTED)
        return text


class LogSink(Protocol):
    """Anything the engine's output can be written to line by line."""

    def write(self, line: str) -> None:
        """Emit one already redacted line."""

    def flush(self) -> None:
        """Push anything buffered."""


class CloudWatchLogSink:
    """Writes redacted lines to a `<run_id>/<phase>` stream and mirrors them to stdout.

    The engine's output and the credential refresher's notes arrive on different
    threads, so writes and flushes take one lock.
    """

    def __init__(
        self,
        client: CloudWatchLogsClient,
        log_group: str,
        stream_name: str,
        redactor: Redactor,
        *,
        mirror_to_stdout: bool = True,
    ) -> None:
        """Deliver to `stream_name` in `log_group`, redacting each line with `redactor` first."""
        self._client = client
        self._log_group = log_group
        self._stream_name = stream_name
        self._redactor = redactor
        self._mirror = mirror_to_stdout
        self._pending: list[dict[str, object]] = []
        self._lines: list[str] = []
        self._stream_ready = False
        self._lock = threading.RLock()

    @property
    def lines(self) -> Sequence[str]:
        """Every redacted line written so far, for the uploaded log artifact."""
        return self._lines

    def text(self) -> str:
        """The captured log as a single document."""
        with self._lock:
            return "\n".join(self._lines) + ("\n" if self._lines else "")

    def scrub(self, text: str) -> str:
        """`text` with every known sensitive value masked, for what leaves the runner another way."""
        return self._redactor.scrub(text)

    def _ensure_stream(self) -> None:
        if self._stream_ready:
            return
        with contextlib.suppress(self._client.exceptions.ResourceAlreadyExistsException):
            self._client.create_log_stream(logGroupName=self._log_group, logStreamName=self._stream_name)
        self._stream_ready = True

    def write(self, line: str) -> None:
        """Redact, keep, mirror and buffer one line."""
        scrubbed = self._redactor.scrub(line.rstrip("\n"))
        with self._lock:
            self._lines.append(scrubbed)
            if self._mirror:
                print(scrubbed, flush=True)  # noqa: T201
            self._pending.append({"timestamp": int(time.time() * 1000), "message": scrubbed or " "})
            if len(self._pending) >= MAX_BATCH_EVENTS:
                self.flush()

    def flush(self) -> None:
        """Send the buffered events, dropping the batch rather than failing the phase."""
        with self._lock:
            self._send()

    def _send(self) -> None:
        if not self._pending:
            return
        batch = self._pending
        self._pending = []
        try:
            self._ensure_stream()
            self._client.put_log_events(
                logGroupName=self._log_group,
                logStreamName=self._stream_name,
                logEvents=batch,  # type: ignore[arg-type]
            )
        except Exception as error:  # noqa: BLE001
            print(f"log delivery failed: {type(error).__name__}", file=sys.stderr, flush=True)  # noqa: T201

    def __enter__(self) -> Self:
        """Enter the sink so the buffer is flushed on the way out."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Flush whatever is still buffered."""
        self.flush()

"""The running phase's log, kept in storage as a growing copy the control plane streams from."""

from __future__ import annotations

import sys
import threading
from typing import TYPE_CHECKING, Self

from app.api import ApiError

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import TracebackType

LIVE_LOG_INTERVAL_SECONDS = 2.0
"""How long the log is left to grow between uploads."""

FINAL_UPLOAD_ATTEMPTS = 2
"""How many times the last copy is tried, since nothing uploads a newer one after it."""


class LiveLog:
    """Uploads the whole log so far whenever it has grown, on a daemon thread, and once more at the end.

    Each copy extends the one before it and one thread uploads them in turn, so a
    byte offset into the stored log names the same byte in every later copy and in
    the final transcript. CloudWatch gives no such promise: a batch of events can
    become readable after the batch that followed it. A failed upload is printed and
    made good by the next one, and never fails the phase.
    """

    def __init__(
        self, read: Callable[[], str], upload: Callable[[str], object], interval: float = LIVE_LOG_INTERVAL_SECONDS
    ) -> None:
        """Upload what `read` returns through `upload`, at most every `interval` seconds."""
        self._read = read
        self._upload = upload
        self._interval = interval
        self._uploaded = ""
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="live-log", daemon=True)

    def _loop(self) -> None:
        """Upload on every interval until stopped."""
        while not self._stopped.wait(self._interval):
            self._publish()

    def _publish(self) -> bool:
        """Upload the log if it has grown, reporting whether the stored copy is now current."""
        text = self._read()
        if text == self._uploaded:
            return True
        try:
            self._upload(text)
        except ApiError as error:
            print(f"live log not delivered: {error}", file=sys.stderr, flush=True)  # noqa: T201
            return False
        self._uploaded = text
        return True

    def __enter__(self) -> Self:
        """Start uploading."""
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Wait for an upload in flight, then store the complete log, letting any exception propagate."""
        self._stopped.set()
        self._thread.join()
        for _ in range(FINAL_UPLOAD_ATTEMPTS):
            if self._publish():
                return

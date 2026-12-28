"""The running phase's log, kept in storage as a growing copy the control plane streams from."""

from __future__ import annotations

import sys
import threading
import time
from typing import TYPE_CHECKING, Self

from app.api import ApiError

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import TracebackType

SHORT_LOG_INTERVAL_SECONDS = 2.0
"""How long a log of up to `LONG_LOG_CHARACTERS` is left to grow between uploads."""

LONG_LOG_INTERVAL_SECONDS = 10.0
"""How long a longer log is left to grow, since every upload stores the whole of it again."""

LONG_LOG_CHARACTERS = 1024 * 1024
"""The length past which a log is uploaded less often."""

FINAL_UPLOAD_ATTEMPTS = 2
"""How many times the last copy is tried, since nothing uploads a newer one after it."""

STOP_DEADLINE_SECONDS = 15.0
"""How long the end of a phase waits for an upload in flight and every final attempt together."""


def upload_interval(length: int) -> float:
    """How many seconds a log of `length` characters is left to grow before its next upload."""
    return SHORT_LOG_INTERVAL_SECONDS if length <= LONG_LOG_CHARACTERS else LONG_LOG_INTERVAL_SECONDS


class LiveLog:
    """Uploads the whole log so far whenever it has grown, on a daemon thread, and once more at the end.

    Each copy extends the one before it and only the thread uploads them, in turn, so a
    byte offset into the stored log names the same byte in every later copy and in
    the final transcript. CloudWatch gives no such promise: a batch of events can
    become readable after the batch that followed it. A failed upload is printed and
    made good by the next one, and never fails the phase or holds up its end for
    longer than the stop deadline.
    """

    def __init__(
        self,
        read: Callable[[], str],
        upload: Callable[[str], object],
        interval: Callable[[int], float] = upload_interval,
        stop_deadline: float = STOP_DEADLINE_SECONDS,
    ) -> None:
        """Store what `read` returns through `upload`.

        Args:
            read: Returns the whole log so far.
            upload: Stores one copy of it.
            interval: The seconds to wait before the next upload, given the log's length.
            stop_deadline: The most seconds leaving the context may take.
        """
        self._read = read
        self._upload = upload
        self._interval = interval
        self._stop_deadline = stop_deadline
        self._uploaded = ""
        self._length = 0
        self._give_up_at = 0.0
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="live-log", daemon=True)

    def _loop(self) -> None:
        """Upload on every interval until stopped, then store the complete log."""
        while not self._stopped.wait(self._interval(self._length)):
            self._publish()
        for _ in range(FINAL_UPLOAD_ATTEMPTS):
            if time.monotonic() >= self._give_up_at or self._publish():
                return

    def _publish(self) -> bool:
        """Upload the log if it has grown, reporting whether the stored copy is now current."""
        try:
            text = self._read()
            self._length = len(text)
            if text != self._uploaded:
                self._upload(text)
                self._uploaded = text
        except ApiError as error:
            print(f"live log not delivered: {error}", file=sys.stderr, flush=True)  # noqa: T201
            return False
        except Exception as error:  # noqa: BLE001
            print(f"live log not delivered: {type(error).__name__}", file=sys.stderr, flush=True)  # noqa: T201
            return False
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
        """Wait, up to the stop deadline, for the complete log to be stored, letting any exception propagate."""
        self._give_up_at = time.monotonic() + self._stop_deadline
        self._stopped.set()
        self._thread.join(timeout=self._stop_deadline)
        if self._thread.is_alive():
            print("live log not finished in time, leaving it behind", file=sys.stderr, flush=True)  # noqa: T201

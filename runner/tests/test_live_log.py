"""The live copy of the log: what it stores, when, and what a phase leaves behind."""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING

import pytest

from app.api import ApiError
from app.live_log import LONG_LOG_CHARACTERS, LiveLog, upload_interval
from app.main import run
from tests.conftest import SECRET_TFVAR, ApiRecorder, bundle_payload, make_clients, make_env, make_transport

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def never(_length: int) -> float:
    """An interval no test reaches."""
    return 3600.0


def at_once(_length: int) -> float:
    """An interval short enough for a test to see several uploads."""
    return 0.01


def test_a_growing_log_is_uploaded_while_it_runs_and_only_when_it_grew() -> None:
    """Each growth is stored once, and every copy extends the one before it."""
    lines = ["one\n"]
    uploads: list[str] = []
    stored = threading.Event()

    def upload(text: str) -> None:
        """Keep one copy."""
        uploads.append(text)
        stored.set()

    with LiveLog(lambda: "".join(lines), upload, interval=at_once):
        assert stored.wait(5)
        stored.clear()
        lines.append("two\n")
        assert stored.wait(5)
        time.sleep(0.05)
    assert uploads == ["one\n", "one\ntwo\n"]


def test_the_end_of_the_log_is_stored_even_when_the_phase_raises() -> None:
    """Lines written since the last upload are stored on the way out."""
    uploads: list[str] = []
    with pytest.raises(ValueError, match="boom"), LiveLog(lambda: "Error: bad\n", uploads.append, interval=never):
        raise ValueError("boom")  # noqa: EM101
    assert uploads == ["Error: bad\n"]


@pytest.mark.parametrize(("failures", "stored"), [(1, ["all\n"]), (5, [])])
def test_a_failed_last_upload_is_tried_once_more_and_never_raises(failures: int, stored: list[str]) -> None:
    """One failure is retried and a lasting one is dropped."""
    attempts: list[str] = []
    uploads: list[str] = []

    def upload(text: str) -> None:
        """Fail the first `failures` uploads."""
        attempts.append(text)
        if len(attempts) <= failures:
            msg = "nope"
            raise ApiError(msg)
        uploads.append(text)

    with LiveLog(lambda: "all\n", upload, interval=never):
        pass
    assert uploads == stored
    assert len(attempts) == 2


@pytest.mark.parametrize("error", [ApiError("nope"), RuntimeError("broken")])
def test_a_failed_upload_mid_run_is_made_good_by_the_next_one(error: Exception) -> None:
    """Whatever an upload raises, the uploader lives on and stores the log while the phase still runs."""
    attempts: list[str] = []
    stored = threading.Event()

    def upload(text: str) -> None:
        """Fail the first upload only."""
        attempts.append(text)
        if len(attempts) == 1:
            raise error
        stored.set()

    with LiveLog(lambda: "one\n", upload, interval=at_once):
        assert stored.wait(5)
    assert attempts == ["one\n", "one\n"]


def test_an_unexpected_upload_error_does_not_replace_the_phases_own() -> None:
    """The phase's error is the one that propagates."""

    def upload(_text: str) -> None:
        """Fail in a way the API client never does."""
        msg = "broken"
        raise RuntimeError(msg)

    with pytest.raises(ValueError, match="boom"), LiveLog(lambda: "one\n", upload, interval=never):
        raise ValueError("boom")  # noqa: EM101


def test_a_hanging_upload_does_not_hold_up_the_end_of_the_phase() -> None:
    """Leaving gives up at the deadline, and the abandoned upload is not tried again."""
    release = threading.Event()
    finished = threading.Event()
    attempts: list[str] = []

    def upload(text: str) -> None:
        """Hang until released, then fail."""
        attempts.append(text)
        release.wait(10)
        finished.set()
        msg = "nope"
        raise ApiError(msg)

    started = time.monotonic()
    with LiveLog(lambda: "one\n", upload, interval=never, stop_deadline=0.1):
        pass
    assert time.monotonic() - started < 5
    release.set()
    assert finished.wait(5)
    time.sleep(0.05)
    assert attempts == ["one\n"]


def test_a_long_log_is_uploaded_less_often() -> None:
    """Every upload stores the whole log again, so a long one waits longer."""
    assert upload_interval(0) == upload_interval(LONG_LOG_CHARACTERS) == 2.0
    assert upload_interval(LONG_LOG_CHARACTERS + 1) == 10.0


@pytest.mark.usefixtures("aws")
def test_a_finished_plan_leaves_a_live_log_its_transcript_starts_with(
    run_role_arn: str, config_tarball: bytes, fake_engine: Callable[..., Path], tmp_path: Path
) -> None:
    """The live copy is a prefix of the transcript, so offsets survive the switch, and holds no secret."""
    fake_engine()
    recorder = ApiRecorder()
    clients = make_clients(make_transport(bundle_payload(run_role_arn), config_tarball, recorder))
    assert run(make_env("plan"), clients, tmp_path) == 0
    live = recorder.uploads["/runs/plan.live.log"]
    assert live
    assert recorder.uploads["/runs/plan.log"].startswith(live)
    assert SECRET_TFVAR.encode() not in live


@pytest.mark.usefixtures("aws")
def test_a_failed_plan_stores_its_whole_log(
    run_role_arn: str, config_tarball: bytes, fake_engine: Callable[..., Path], tmp_path: Path
) -> None:
    """A failed plan uploads no transcript, so its live log carries the output up to the failure."""
    fake_engine(plan_exit=1)
    recorder = ApiRecorder()
    clients = make_clients(make_transport(bundle_payload(run_role_arn), config_tarball, recorder))
    assert run(make_env("plan"), clients, tmp_path) == 1
    assert "/runs/plan.log" not in recorder.uploads
    assert b"$ terraform plan" in recorder.uploads["/runs/plan.live.log"]


@pytest.mark.usefixtures("aws")
def test_a_refused_live_log_does_not_fail_the_plan(
    run_role_arn: str, config_tarball: bytes, fake_engine: Callable[..., Path], tmp_path: Path
) -> None:
    """A control plane that does not know the live log still gets its plan."""
    fake_engine()
    recorder = ApiRecorder()
    transport = make_transport(
        bundle_payload(run_role_arn), config_tarball, recorder, refused_uploads=frozenset({"live_log"})
    )
    assert run(make_env("plan"), make_clients(transport), tmp_path) == 0
    assert "/runs/plan.log" in recorder.uploads

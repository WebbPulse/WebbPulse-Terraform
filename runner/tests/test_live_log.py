"""The live copy of the log: what it stores, when, and what a phase leaves behind."""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING

import pytest

from app.api import ApiError
from app.live_log import LiveLog
from app.main import run
from tests.conftest import SECRET_TFVAR, ApiRecorder, bundle_payload, make_clients, make_env, make_transport

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

NEVER = 3600.0


def test_a_growing_log_is_uploaded_while_it_runs_and_only_when_it_grew() -> None:
    """Each growth is stored once, and every copy extends the one before it."""
    lines = ["one\n"]
    uploads: list[str] = []
    stored = threading.Event()

    def upload(text: str) -> None:
        """Keep one copy."""
        uploads.append(text)
        stored.set()

    with LiveLog(lambda: "".join(lines), upload, interval=0.01):
        assert stored.wait(5)
        stored.clear()
        lines.append("two\n")
        assert stored.wait(5)
        time.sleep(0.05)
    assert uploads == ["one\n", "one\ntwo\n"]


def test_the_end_of_the_log_is_stored_even_when_the_phase_raises() -> None:
    """Lines written since the last upload are stored on the way out."""
    uploads: list[str] = []
    with pytest.raises(ValueError, match="boom"), LiveLog(lambda: "Error: bad\n", uploads.append, interval=NEVER):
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

    with LiveLog(lambda: "all\n", upload, interval=NEVER):
        pass
    assert uploads == stored
    assert len(attempts) == 2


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

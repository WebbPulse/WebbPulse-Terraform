"""The plan judged against attached policy sets: outcomes, refusals and what a bundle may hold."""

from __future__ import annotations

import io
import json
import os
import sys
import tarfile
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from app import policies
from app.main import run
from app.policies import PolicyBundleError, PolicyResult, outcome_of, unpack_bundle
from tests.conftest import (
    RUN_ID,
    SECRET_ENVVAR,
    WORKSPACE_ID,
    ApiRecorder,
    bundle_payload,
    make_clients,
    make_env,
    make_transport,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from app.models import EnforcementLevel
    from app.policies import PolicyStatus

POLICY_URL = "https://policies.example.invalid/bundle.tar.gz?versionId=v1"
RESULTS_PATH = "/runs/policy-results.json"
PLAN_JSON_PATH = "/runs/plan.json"

FAKE_OPA = """#!{python}
import json, os, sys

if sys.argv[1:] == ["capabilities", "--current"]:
    print(json.dumps({{"builtins": [{{"name": "count"}}, {{"name": "http.send"}}, {{"name": "opa.runtime"}}]}}))
    sys.exit(0)
options = dict(argument.lstrip("-").split("=", 1) for argument in sys.argv[2:-2] if "=" in argument)
query = sys.argv[-1]
if sys.argv[-2] != "--" or options["data"] != ".":
    sys.exit(3)
if query == "data.probe":
    seen = {{
        "input": json.load(open(options["input"])),
        "capabilities": json.load(open(options["capabilities"])),
        "environment": sorted(set(os.environ) - {{"__CF_USER_TEXT_ENCODING", "LC_CTYPE"}}),
    }}
    open({probe!r}, "w").write(json.dumps(seen))
answer = json.load(open("answers.json"))[query]
print(json.dumps(answer))
sys.exit(2 if "errors" in answer else 0)
"""


def answered(value: object) -> dict[str, Any]:
    """What OPA prints for a query holding one value."""
    return {"result": [{"expressions": [{"value": value, "text": "q"}]}]}


ANSWERS: dict[str, dict[str, Any]] = {
    "data.pass": answered([]),
    "data.probe": answered([]),
    "data.fail": answered(["bucket is public", {"address": "aws_s3_bucket.a"}]),
    "data.secret": answered([f"found {SECRET_ENVVAR}"]),
    "data.undefined": {},
    "data.boolean": answered(True),  # noqa: FBT003
    "data.many": {"result": [answered([])["result"][0], answered([])["result"][0]]},
    "data.error": {"errors": [{"message": "undefined function http.send"}]},
}


def archive(entries: list[tuple[tarfile.TarInfo, bytes]]) -> bytes:
    """A gzipped tar of exactly these members."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as handle:
        for info, content in entries:
            info.size = len(content)
            handle.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def member(name: str, *, kind: bytes = tarfile.REGTYPE, link: str = "") -> tarfile.TarInfo:
    """A tar member of one kind."""
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = link
    return info


def policy_archive(directory: str = "") -> bytes:
    """A bundle whose answers the fake OPA reads, under `directory`."""
    return archive([(member(f"{directory}answers.json"), json.dumps(ANSWERS).encode())])


def policy_set(*rules: tuple[str, str], **fields: Any) -> dict[str, Any]:
    """An attached set as the API sends it, one policy per query and level."""
    return {
        "policy_set_id": "polset-1",
        "name": "guard",
        "overridable": False,
        "policies": [{"name": query, "query": query, "enforcement_level": level} for query, level in rules],
        "policies_path": "",
        "policy_tool_version": "",
        "source_url": POLICY_URL,
        "unavailable_reason": "",
        **fields,
    }


@pytest.fixture
def probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Puts a fake `opa` on PATH and names the file it records a `data.probe` evaluation in."""
    directory = tmp_path / "fake-opa"
    directory.mkdir()
    seen = tmp_path / "probe.json"
    binary = directory / "opa"
    binary.write_text(FAKE_OPA.format(python=sys.executable, probe=str(seen)))
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    return seen


type RunPlan = Callable[..., tuple[int, ApiRecorder]]


@pytest.fixture
def run_plan(  # noqa: PLR0913, PLR0917
    aws: None,  # noqa: ARG001
    probe: Path,  # noqa: ARG001
    run_role_arn: str,
    config_tarball: bytes,
    fake_engine: Callable[..., Path],
    tmp_path: Path,
) -> RunPlan:
    """Runs a plan phase whose bundle carries the given sets."""

    def go(
        *sets: dict[str, Any],
        policy_bundle: bytes | None = None,
        refused_uploads: frozenset[str] = frozenset(),
        **fields: Any,
    ) -> tuple[int, ApiRecorder]:
        fake_engine()
        recorder = ApiRecorder()
        payload = bundle_payload(run_role_arn) | {"policy_sets": list(sets)} | fields
        served = make_transport(payload, config_tarball, recorder, refused_uploads=refused_uploads)
        content = policy_archive() if policy_bundle is None else policy_bundle

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "policies.example.invalid":
                return httpx.Response(200, content=content) if content else httpx.Response(403)
            return served.handle_request(request)

        directory = tmp_path / "run"
        directory.mkdir()
        return run(make_env("plan"), make_clients(httpx.MockTransport(handler)), directory), recorder

    return go


def results(recorder: ApiRecorder) -> dict[str, Any]:
    """The uploaded policy report."""
    return json.loads(recorder.uploads[RESULTS_PATH])


def test_a_run_without_sets_evaluates_nothing(run_plan: RunPlan) -> None:
    """The stage leaves no artifact and the plan is reported as it always was."""
    exit_code, recorder = run_plan()
    assert exit_code == 0
    assert RESULTS_PATH not in recorder.uploads
    assert "policy" not in recorder.uploads["/runs/plan.log"].decode()
    assert recorder.phase_results[0]["has_changes"] is True


def test_an_advisory_failure_lets_the_run_continue(run_plan: RunPlan) -> None:
    """Passing policies and a failed advisory one leave the plan standing, with every result kept."""
    exit_code, recorder = run_plan(policy_set(("data.pass", "hard-mandatory"), ("data.fail", "advisory")))
    assert exit_code == 0
    assert recorder.failure_names() == []
    report = results(recorder)
    assert report["run_id"] == RUN_ID
    assert report["outcome"] == "passed"
    assert [(entry["policy_name"], entry["status"]) for entry in report["results"]] == [
        ("data.pass", "passed"),
        ("data.fail", "failed"),
    ]
    assert report["results"][1]["messages"] == ["bucket is public", '{"address": "aws_s3_bucket.a"}']
    log = recorder.uploads["/runs/plan.log"].decode()
    assert "policy guard/data.fail (advisory): failed\n  - bucket is public" in log


@pytest.mark.parametrize(
    ("level", "error", "outcome"),
    [
        ("soft-mandatory", "PolicyOverrideRequired", "soft_failed"),
        ("hard-mandatory", "PolicyCheckFailed", "hard_failed"),
    ],
)
def test_a_mandatory_failure_stops_the_run(run_plan: RunPlan, level: str, error: str, outcome: str) -> None:
    """The run fails under a name saying which level blocked it, after the plan and results are kept."""
    exit_code, recorder = run_plan(policy_set(("data.fail", level), ("data.fail", "advisory")))
    assert exit_code == 1
    assert recorder.failure_names() == [error]
    assert recorder.phase_results[0]["error"] == "guard/data.fail failed"
    assert results(recorder)["outcome"] == outcome
    assert PLAN_JSON_PATH in recorder.uploads
    assert "/runs/workdir.tar.gz" not in recorder.uploads


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        ("data.undefined", "undefined"),
        ("data.boolean", "one list"),
        ("data.many", "one list"),
        ("data.error", "undefined function http.send"),
        ("data.crash", "did not answer"),
    ],
)
def test_a_policy_that_cannot_be_judged_fails(run_plan: RunPlan, query: str, reason: str) -> None:
    """Anything but one list of violations is an error at the policy's level, never a pass."""
    exit_code, recorder = run_plan(policy_set((query, "hard-mandatory")))
    assert exit_code == 1
    assert recorder.failure_names() == ["PolicyCheckFailed"]
    (entry,) = results(recorder)["results"]
    assert entry["status"] == "errored"
    assert reason in entry["messages"][0]


def test_an_unjudged_advisory_policy_does_not_block(run_plan: RunPlan) -> None:
    """An advisory policy blocks nothing, whether it failed or could not run."""
    exit_code, recorder = run_plan(policy_set(("data.error", "advisory")))
    assert exit_code == 0
    assert results(recorder)["results"][0]["status"] == "errored"


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"source_url": None, "unavailable_reason": "no usable version"}, "no usable version"),
        ({"policies_path": "../config"}, "escapes"),
        ({"policies_path": "/etc"}, "escapes"),
        ({"policies_path": "missing"}, "no directory"),
    ],
)
def test_a_set_that_cannot_be_read_fails_its_policies(run_plan: RunPlan, fields: dict[str, Any], reason: str) -> None:
    """A set with no bundle, or a path outside it, blocks as its policies would."""
    exit_code, recorder = run_plan(policy_set(("data.pass", "hard-mandatory"), **fields))
    assert exit_code == 1
    assert reason in results(recorder)["results"][0]["messages"][0]


def test_a_refused_download_fails_the_sets_policies(run_plan: RunPlan) -> None:
    """A bundle S3 will not serve, such as an expired version, blocks the run."""
    exit_code, recorder = run_plan(policy_set(("data.pass", "hard-mandatory")), policy_bundle=b"")
    assert exit_code == 1
    assert "403" in results(recorder)["results"][0]["messages"][0]


def test_a_set_with_no_policies_blocks(run_plan: RunPlan) -> None:
    """An attached set that enforces nothing is reported rather than passed."""
    exit_code, recorder = run_plan(policy_set())
    assert exit_code == 1
    assert results(recorder)["results"][0]["policy_name"] == policies.SET_WITHOUT_POLICIES


def test_policies_are_read_from_the_sets_path(run_plan: RunPlan) -> None:
    """`policies_path` names the directory in the bundle OPA loads."""
    rules = policy_set(("data.pass", "hard-mandatory"), policies_path="opa")
    exit_code, _ = run_plan(rules, policy_bundle=policy_archive("opa/"))
    assert exit_code == 0


def test_opa_sees_both_input_shapes_and_nothing_else(run_plan: RunPlan, probe: Path) -> None:
    """Rego for `show -json` and for HCP both find the plan, with no environment or network."""
    exit_code, recorder = run_plan(policy_set(("data.probe", "hard-mandatory")))
    assert exit_code == 0
    seen = json.loads(probe.read_text())
    plan = json.loads(recorder.uploads[PLAN_JSON_PATH])
    assert seen["input"]["resource_changes"] == plan["resource_changes"]
    assert seen["input"]["plan"] == plan
    assert seen["input"]["run"]["id"] == RUN_ID
    assert seen["input"]["run"]["workspace"]["id"] == WORKSPACE_ID
    assert seen["capabilities"] == {"builtins": [{"name": "count"}], "allow_net": []}
    assert seen["environment"] == []


def test_a_missing_opa_blocks(run_plan: RunPlan, monkeypatch: pytest.MonkeyPatch) -> None:
    """An image without OPA cannot pass a policy."""
    monkeypatch.setattr(policies, "OPA_BINARY", "opa-that-is-not-installed")
    exit_code, recorder = run_plan(policy_set(("data.pass", "hard-mandatory")))
    assert exit_code == 1
    assert results(recorder)["results"][0]["messages"] == ["opa is not on PATH"]


def test_sensitive_values_are_masked_in_the_results(run_plan: RunPlan) -> None:
    """A violation quoting a sensitive variable leaves neither in the log nor the artifact."""
    _, recorder = run_plan(policy_set(("data.secret", "advisory")))
    assert results(recorder)["results"][0]["messages"] == ["found [redacted]"]
    assert all(SECRET_ENVVAR.encode() not in body for body in recorder.uploads.values())


@pytest.mark.parametrize(
    ("query", "level", "error_name"),
    [
        ("data.pass", "hard-mandatory", "PolicyCheckFailed"),
        ("data.fail", "advisory", "PolicyCheckFailed"),
        ("data.fail", "soft-mandatory", "PolicyOverrideRequired"),
        ("data.fail", "hard-mandatory", "PolicyCheckFailed"),
    ],
)
def test_a_refused_results_upload_fails_the_plan(
    run_plan: RunPlan, query: str, level: EnforcementLevel, error_name: str
) -> None:
    """The control plane judges the results, so a plan it never got them for cannot succeed."""
    refused = frozenset({"policy_results"})
    exit_code, recorder = run_plan(policy_set((query, level)), refused_uploads=refused)
    assert exit_code == 1
    assert recorder.failure_names() == [error_name]


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([], "passed"),
        ([("advisory", "failed"), ("hard-mandatory", "passed")], "passed"),
        ([("advisory", "failed"), ("soft-mandatory", "errored")], "soft_failed"),
        ([("hard-mandatory", "failed"), ("soft-mandatory", "failed")], "hard_failed"),
    ],
)
def test_the_strictest_failed_level_decides(
    statuses: list[tuple[EnforcementLevel, PolicyStatus]], expected: str
) -> None:
    """A hard failure outranks a soft one, and an advisory one never counts."""
    judged = [
        PolicyResult(policy_set_id="p", policy_set_name="s", policy_name="n", enforcement_level=level, status=status)
        for level, status in statuses
    ]
    assert outcome_of(judged) == expected


@pytest.mark.parametrize(
    "info",
    [
        member("../escape.rego"),
        member("opa/../../escape.rego"),
        member("/absolute.rego"),
        member("..\\escape.rego"),
        member("link.rego", kind=tarfile.SYMTYPE, link="/etc/passwd"),
        member("inside.rego", kind=tarfile.SYMTYPE, link="policy.rego"),
        member("hard.rego", kind=tarfile.LNKTYPE, link="policy.rego"),
        member("pipe.rego", kind=tarfile.FIFOTYPE),
        member("policy.rego"),
    ],
    ids=["parent", "nested-parent", "absolute", "backslash", "symlink", "inner-symlink", "hardlink", "fifo", "repeat"],
)
def test_an_unsafe_member_refuses_the_bundle(info: tarfile.TarInfo, tmp_path: Path) -> None:
    """Nothing outside the directory is ever written, and no link or device is created."""
    source = tmp_path / "bundle.tar.gz"
    source.write_bytes(archive([(member("policy.rego"), b"package a"), (info, b"")]))
    before = set(tmp_path.iterdir())
    with pytest.raises(PolicyBundleError):
        unpack_bundle(source, tmp_path / "out")
    assert set(tmp_path.iterdir()) - before == {tmp_path / "out"}
    assert [entry.name for entry in (tmp_path / "out").rglob("*")] == ["policy.rego"]
    assert (tmp_path / "out" / "policy.rego").is_file()


def test_a_member_cannot_be_written_through_a_link(tmp_path: Path) -> None:
    """A link followed by a file under it is refused at the link."""
    outside = tmp_path / "outside"
    outside.mkdir()
    source = tmp_path / "bundle.tar.gz"
    link = member("opa", kind=tarfile.SYMTYPE, link=str(outside))
    source.write_bytes(archive([(link, b""), (member("opa/planted.rego"), b"package a")]))
    with pytest.raises(PolicyBundleError):
        unpack_bundle(source, tmp_path / "out")
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("limit", ["MAX_BUNDLE_BYTES", "MAX_UNPACKED_BYTES", "MAX_MEMBERS"])
def test_a_bundle_over_a_limit_is_refused(limit: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Archive size, unpacked size and member count are each bounded."""
    monkeypatch.setattr(policies, limit, 1)
    source = tmp_path / "bundle.tar.gz"
    source.write_bytes(archive([(member("a.rego"), b"package a"), (member("b.rego"), b"package b")]))
    with pytest.raises(PolicyBundleError):
        unpack_bundle(source, tmp_path / "out")


def test_a_corrupt_bundle_is_refused(tmp_path: Path) -> None:
    """Bytes that are not a gzipped tar are a refusal, not a crash."""
    source = tmp_path / "bundle.tar.gz"
    source.write_bytes(b"not an archive")
    with pytest.raises(PolicyBundleError, match="could not be unpacked"):
        unpack_bundle(source, tmp_path / "out")

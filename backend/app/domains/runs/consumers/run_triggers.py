"""Run triggers: an apply that changed a watched output queues a run on each downstream workspace.

Reads the runs stream. When a run turns `applied`, the upstream workspace's triggers
are read from its row, and its state's outputs are compared with those of the last
state version written before the run started. A trigger whose watched outputs did
not change does nothing.

A fired trigger queues one run on its downstream, planning the newest commit of the
downstream's tracked branch, fetched through the GitHub App into a config version of
its own. At most one triggered run waits per downstream: a slot row in the runs table
names it, and a trigger that finds a pending run there adds itself to that run's
`triggered_by` instead of queueing another. Run and config version ids derive from
the upstream run and the downstream, so a redelivered record queues nothing twice.

Nothing here raises. A failure is logged as `runs.run_trigger.failed` and the
record still succeeds, because a retry would send the other stream consumers'
notifications again.
"""

from __future__ import annotations

import json
import logging
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import boto3
from boto3.dynamodb.conditions import Attr
from webbpulse.dynamodb import ConditionFailed, now_iso
from webbpulse.events import deserialize_image

from app.common import provenance
from app.common.composition.settings import Settings, get_settings
from app.common.db import repositories
from app.common.db.tables import RUNS_COLLECTION
from app.common.github.archive import download_tarball
from app.common.workspaces import reads as workspace_reads
from app.common.workspaces.run_triggers import StoredRunTrigger, changed_outputs, output_digests, workspace_triggers
from app.domains.runs import reporting, service

from . import ingest, webhooks

if TYPE_CHECKING:
    from collections.abc import Mapping

    from mypy_boto3_s3 import S3Client

_log = logging.getLogger(__name__)

APPLIED: Final = "applied"
"""The run status whose arrival evaluates the workspace's triggers."""

SOURCE: Final = "run_trigger"
"""The `source` every triggered run carries."""

ACTOR: Final = {"kind": "system", "id": "run-trigger", "display_name": "Run trigger"}
"""Who a triggered run names as having started it."""

SLOT_ATTEMPTS: Final = 3
"""How many times a trigger re-reads the downstream's slot after losing a race for it."""

FAILED_EVENT: Final = "runs.run_trigger.failed"
"""The log event of a trigger that could not be evaluated or fired."""


class SlotContentionError(Exception):
    """Other triggers kept claiming the downstream's slot, so this one queued nothing."""


class StateUnreadableError(Exception):
    """A state version was too large or not JSON, so its outputs cannot be compared."""


def slot_key(workspace_id: str) -> str:
    """The runs table key of the row naming the downstream's waiting triggered run."""
    return f"{service.RUN_TRIGGER_SLOT_PREFIX}{workspace_id}"


def applied_run(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The run a stream record shows turning `applied`, or `None` for any other record."""
    if str(record.get("eventName", "")) != "MODIFY":
        return None
    new = deserialize_image(record, "NewImage")
    if new.get("collection") != RUNS_COLLECTION or new.get("status") != APPLIED or not new.get("workspace_id"):
        return None
    old = deserialize_image(record, "OldImage")
    if old.get("status") == APPLIED:
        return None
    return dict(new)


def handle_record(record: Mapping[str, Any], *, settings: Settings | None = None) -> list[str]:
    """Fire the triggers of the run this record shows applying. Never raises.

    Returns:
        The downstream run ids queued or folded into, one per fired trigger.
    """
    try:
        run = applied_run(record)
        if run is None:
            return []
        return evaluate(run, settings=settings or get_settings())
    except Exception:  # noqa: BLE001
        _log.exception("Evaluating run triggers failed.", extra={"event": FAILED_EVENT})
        return []


def evaluate(run: Mapping[str, Any], *, settings: Settings) -> list[str]:
    """Fire every trigger of the run's workspace whose watched outputs the apply changed.

    A trigger that fails is logged and skipped, so its siblings still fire.

    Returns:
        The downstream run ids queued or folded into.

    Raises:
        WorkspaceNotFoundError: The upstream workspace is gone.
        StateUnreadableError: A state version's outputs cannot be read.
    """
    workspace_id = str(run["workspace_id"])
    upstream = workspace_reads.get_workspace(workspace_id, settings=settings, consistent=True)
    triggers = workspace_triggers(upstream)
    if not triggers:
        return []
    cutoff = str(run.get("started_at") or run.get("created_at") or "")
    previous, current = _output_digests(workspace_id, cutoff, settings=settings)
    fired: list[str] = []
    for trigger in triggers:
        changed = changed_outputs(previous, current, trigger["watched_outputs"])
        extra = {
            "workspace_id": workspace_id,
            "run_id": str(run["run_id"]),
            "trigger_id": trigger["trigger_id"],
            "downstream_workspace_id": trigger["downstream_workspace_id"],
        }
        if not changed:
            _log.info("No watched output changed.", extra={"event": "runs.run_trigger.unchanged", **extra})
            continue
        try:
            downstream_run = fire(upstream, run, trigger, changed, settings=settings)
        except Exception:  # noqa: BLE001
            _log.exception("Firing a run trigger failed.", extra={"event": FAILED_EVENT, **extra})
            continue
        if downstream_run is not None:
            _log.info(
                "Fired a run trigger.",
                extra={
                    "event": "runs.run_trigger.fired",
                    "downstream_run_id": downstream_run,
                    "outputs": changed,
                    **extra,
                },
            )
            fired.append(downstream_run)
    return fired


def _output_digests(workspace_id: str, cutoff: str, *, settings: Settings) -> tuple[dict[str, str], dict[str, str]]:
    """The output digests of the last state before `cutoff` and of the current state.

    S3 keeps a version's time to the second, so only a version from an earlier second
    than `cutoff` counts as before it. A version written in the second the run started
    therefore reads as the apply's, which can fire a trigger but never misses one.

    A workspace with no state before the run compares against no outputs, so its
    first apply fires every trigger whose watched outputs it wrote.

    Raises:
        StateUnreadableError: A state version's outputs cannot be read.
    """
    key = service.state_key(workspace_id)
    client = _s3(settings)
    newest: str | None = None
    before: str | None = None
    since = datetime.fromisoformat(cutoff).replace(microsecond=0) if cutoff else None
    paginator = client.get_paginator("list_object_versions")
    for page in paginator.paginate(Bucket=settings.STATE_BUCKET, Prefix=key):
        for version in page.get("Versions", []):
            if version.get("Key") != key:
                continue
            version_id = str(version.get("VersionId") or "")
            if newest is None:
                newest = version_id
            modified = version.get("LastModified")
            if before is None and since is not None and modified is not None and modified < since:
                before = version_id
        if before is not None:
            break
    current = _outputs(client, key, newest, settings=settings) if newest else {}
    previous = _outputs(client, key, before, settings=settings) if before else {}
    return previous, current


def _outputs(client: S3Client, key: str, version_id: str, *, settings: Settings) -> dict[str, str]:
    """The output digests of one state version.

    Raises:
        StateUnreadableError: The version is larger than the read ceiling or not a JSON object.
    """
    obj = client.get_object(Bucket=settings.STATE_BUCKET, Key=key, VersionId=version_id)
    with obj["Body"] as body:
        content = body.read(service.STATE_READ_CEILING + 1)
    if len(content) > service.STATE_READ_CEILING:
        raise StateUnreadableError(version_id)
    try:
        parsed: object = json.loads(content.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError) as error:
        raise StateUnreadableError(version_id) from error
    if not isinstance(parsed, dict):
        raise StateUnreadableError(version_id)
    return output_digests(parsed.get("outputs"))


def _millis(run: Mapping[str, Any]) -> int:
    """The time the ids of the runs this apply triggers carry, fixed by the applied record."""
    stamp = str(run.get("finished_at") or run.get("updated_at") or run.get("created_at") or "")
    if not stamp:
        return int(datetime.now(UTC).timestamp() * 1000)
    return int(datetime.fromisoformat(stamp).timestamp() * 1000)


def fire(
    upstream: Mapping[str, Any],
    run: Mapping[str, Any],
    trigger: StoredRunTrigger,
    changed: list[str],
    *,
    settings: Settings,
) -> str | None:
    """Queue a run on the trigger's downstream, or fold this apply into the one already waiting there.

    Args:
        upstream: The upstream workspace row.
        run: The upstream run that applied.
        trigger: The trigger that fired.
        changed: The watched outputs the apply changed.
        settings: The resolved settings.

    Returns:
        The downstream run id, or `None` when the downstream can no longer take a triggered run.

    Raises:
        SlotContentionError: Other triggers kept claiming the slot.
    """
    downstream_id = trigger["downstream_workspace_id"]
    upstream_run_id = str(run["run_id"])
    extra = {"trigger_id": trigger["trigger_id"], "downstream_workspace_id": downstream_id}
    try:
        downstream = workspace_reads.get_workspace(downstream_id, settings=settings, consistent=True)
    except workspace_reads.WorkspaceNotFoundError:
        _log.info(
            "Skipped a trigger whose downstream is gone.", extra={"event": "runs.run_trigger.no_downstream", **extra}
        )
        return None
    if not downstream.get("vcs_repo") or not downstream.get("tracked_branch"):
        _log.info(
            "Skipped a trigger whose downstream tracks no branch.",
            extra={"event": "runs.run_trigger.unbound_downstream", **extra},
        )
        return None
    millis = _millis(run)
    seed = f"run-trigger:{upstream_run_id}:{downstream_id}"
    run_id = ingest.deterministic_id(service.RUN_ID_PREFIX, millis, f"run:{seed}")
    entry = {
        "workspace_id": str(upstream["workspace_id"]),
        "run_id": upstream_run_id,
        "trigger_id": trigger["trigger_id"],
        "outputs": changed,
    }
    try:
        service.get_run(run_id, consistent=True, settings=settings)
    except service.RunNotFoundError:
        pass
    else:
        _resume(run_id, settings=settings)
        return run_id
    waiting = _take_slot(downstream_id, run_id, upstream_run_id, entry, settings=settings)
    if waiting is not None:
        return waiting
    config_version_id = ingest.deterministic_id("cv-", millis, f"cv:{seed}")
    vcs = _ensure_config_version(downstream, config_version_id, upstream_run_id, settings=settings)
    if vcs is None:
        return None
    name = str(upstream.get("name") or upstream["workspace_id"])
    try:
        service.create_run(
            {
                "workspace_id": downstream_id,
                "config_version_id": config_version_id,
                "plan_only": False,
                "refresh": True,
                "message": f"Triggered by {name} run {upstream_run_id}: {', '.join(changed)} changed",
            },
            actor=ACTOR,
            run_id=run_id,
            source=SOURCE,
            vcs=vcs,
            triggered_by={upstream_run_id: entry},
            created_by=provenance.system(str(ACTOR["id"]), "run_trigger", upstream_run_id),
            settings=settings,
        )
    except ConditionFailed:
        _resume(run_id, settings=settings)
    return run_id


def _take_slot(
    downstream_id: str, run_id: str, upstream_run_id: str, entry: Mapping[str, Any], *, settings: Settings
) -> str | None:
    """Fold into the downstream's waiting triggered run, or claim the slot for `run_id`.

    Returns:
        The waiting run this apply folded into, or `None` once the slot names `run_id`.

    Raises:
        SlotContentionError: Other triggers kept claiming the slot.
    """
    runs = repositories.runs(settings)
    key = {"run_id": slot_key(downstream_id)}
    for _attempt in range(SLOT_ATTEMPTS):
        slot = runs.get(key, consistent=True) or {}
        waiting = str(slot.get("waiting_run_id") or "") or None
        if waiting is not None:
            if waiting == run_id:
                return None
            if _folded(waiting, upstream_run_id, entry, settings=settings):
                return waiting
        condition = Attr("waiting_run_id").not_exists() if waiting is None else Attr("waiting_run_id").eq(waiting)
        try:
            runs.update(
                key,
                update_expression="SET waiting_run_id = :run",
                expression_values={":run": run_id},
                condition=condition,
            )
        except ConditionFailed:
            continue
        return None
    raise SlotContentionError(downstream_id)


def _folded(waiting: str, upstream_run_id: str, entry: Mapping[str, Any], *, settings: Settings) -> bool:
    """Record this apply on the waiting run, if that run has not started. Whether it now carries it.

    A run that already carries this upstream run counts as folded whatever its
    status, so a redelivered record never queues a second run.
    """
    try:
        existing = service.get_run(waiting, consistent=True, settings=settings)
    except service.RunNotFoundError:
        return False
    if upstream_run_id in (existing.get("triggered_by") or {}):
        return True
    try:
        repositories.runs(settings).update(
            {"run_id": waiting},
            update_expression="SET triggered_by.#upstream = :entry",
            expression_names={"#upstream": upstream_run_id},
            expression_values={":entry": dict(entry)},
            condition=Attr("status").eq("pending") & Attr("triggered_by").exists(),
        )
    except ConditionFailed:
        return False
    return True


def _resume(run_id: str, *, settings: Settings) -> None:
    """Start a run an earlier delivery stored but never started."""
    run = service.get_run(run_id, consistent=True, settings=settings)
    if str(run.get("status", "")) == "pending" and not run.get("execution_arn") and not run.get("queued_behind"):
        service.start_run(run_id, settings=settings)


def _ensure_config_version(
    downstream: Mapping[str, Any], config_version_id: str, upstream_run_id: str, *, settings: Settings
) -> dict[str, Any] | None:
    """Make the config version a triggered run plans: the newest commit of the downstream's tracked branch.

    An existing row means an earlier delivery already uploaded it, and its commit is reused.
    A new row's `created_by` names the upstream run whose outputs triggered it.

    Returns:
        The run's `vcs` block, or `None` when there is no GitHub App to fetch through.
    """
    workspace_id = str(downstream["workspace_id"])
    repo = str(downstream["vcs_repo"])
    branch = str(downstream["tracked_branch"])
    table = repositories.config_versions(settings)
    existing = table.get({"config_version_id": config_version_id}, consistent=True)
    if existing is not None:
        stored = existing.get("vcs") or {}
        return _run_vcs(str(stored["repo"]), str(stored["repository_id"]), str(stored["sha"]), branch)
    with reporting.app_reader(repo, settings) as reader:
        if reader is None:
            _log.warning(
                "No GitHub App to fetch a triggered run's commit through.",
                extra={"event": "runs.run_trigger.no_app", "downstream_workspace_id": workspace_id},
            )
            return None
        tip = reader.client.get_commit(repo, branch, installation_id=reader.installation)
        repository_id = str(downstream.get("vcs_repository_id") or "") or str(
            reader.client.get_repository(repo, installation_id=reader.installation).id
        )
        key = workspace_reads.config_key(workspace_id, config_version_id)
        with tempfile.TemporaryDirectory() as scratch:
            downloaded = Path(scratch) / "github.tar.gz"
            packed = Path(scratch) / "configuration.tar.gz"
            download_tarball(
                reader.client,
                installation_id=reader.installation,
                repository=repo,
                ref=tip.sha,
                target=downloaded,
                max_bytes=webhooks.MAX_TARBALL_BYTES,
            )
            webhooks.repack(downloaded, packed, None)
            downloaded.unlink()
            size = packed.stat().st_size
            _s3(settings).upload_file(
                str(packed), settings.ARTIFACTS_BUCKET, key, ExtraArgs={"ContentType": "application/gzip"}
            )
    item = {
        "config_version_id": config_version_id,
        "workspace_id": workspace_id,
        "key": key,
        "status": "uploaded",
        "size_bytes": size,
        "source": ingest.SOURCE_PUSH,
        "speculative": False,
        provenance.PROVENANCE_FIELD: dict(provenance.system(str(ACTOR["id"]), "run_trigger", upstream_run_id)),
        "created_at": now_iso(),
        "vcs": {"repo": repo, "repository_id": repository_id, "sha": tip.sha, "branch": branch, "pr_number": None},
    }
    try:
        table.put(item, condition=Attr("config_version_id").not_exists())
    except ConditionFailed:
        stored = (table.get({"config_version_id": config_version_id}, consistent=True) or item).get("vcs") or {}
        return _run_vcs(str(stored["repo"]), str(stored["repository_id"]), str(stored["sha"]), branch)
    return _run_vcs(repo, repository_id, tip.sha, branch)


def _run_vcs(repo: str, repository_id: str, sha: str, branch: str) -> dict[str, Any]:
    """A triggered run's `vcs` block: the tracked branch commit it plans."""
    return {"repo": repo, "repository_id": repository_id, "sha": sha, "ref": f"refs/heads/{branch}", "branch": branch}


def _s3(settings: Settings) -> S3Client:
    """An S3 client. Imported late so nothing connects at import."""
    return boto3.client("s3", region_name=settings.AWS_REGION_NAME or None, endpoint_url=settings.s3_endpoint_url)


__all__ = ["applied_run", "evaluate", "fire", "handle_record", "slot_key"]

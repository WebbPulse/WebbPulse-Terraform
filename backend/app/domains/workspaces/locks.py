"""Workspace locks for `tfe.v2`, held in the S3 backend's own native lockfile.

A run's engine locks state by writing `terraform.tfstate.tflock` beside the state
with `If-None-Match: *`, and waits on it with `-lock-timeout`. A CLI lock here is the
same object written the same way, so the CLI and a run exclude each other through one
lock with no second record to drift: whichever write lands first holds it.

A lockfile this module wrote names its holder in `LOCK_OWNER_FIELD`, the caller's
subject. One without that field was written by a run's engine, which is how unlock
tells "is locked by User" from "is locked by Run", the two phrases go-tfe maps.
"""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, Any, Final

import boto3
from botocore.exceptions import ClientError
from webbpulse.dynamodb import now_iso

from app.common.composition.settings import Settings, get_settings
from app.common.runs.workspace_runs import RunStillActiveError, require_no_active_run
from app.common.workspaces.reads import get_workspace

from .state_versions import StateBucketMissingError, state_key

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client
    from mypy_boto3_s3.type_defs import DeleteObjectRequestTypeDef, PutObjectRequestTypeDef

LOCK_SUFFIX: Final = ".tflock"
"""What the S3 backend appends to the state key for its native lockfile."""

LOCK_OWNER_FIELD: Final = "WebbPulseLockedBy"
"""The lockfile field naming the subject that took a CLI lock. The engine ignores it."""

LOCK_OPERATION: Final = "tfe.v2 workspace lock"
"""The `Operation` a run's engine prints when it finds the workspace locked from the CLI."""

LOCK_READ_CEILING: Final = 64 * 1024
"""The most of a lockfile read back. A lock body is a few hundred bytes."""


class WorkspaceLockedError(Exception):
    """The lockfile is already there, so the workspace is locked."""


class WorkspaceNotLockedError(Exception):
    """There is no lockfile to remove."""


class LockedByRunError(Exception):
    """A run holds the lock, or is executing, so the CLI may not take or drop it."""


class LockChangedError(Exception):
    """The lockfile changed between reading and removing it, so nothing was removed."""


class LockedByOtherError(Exception):
    """Another subject took the CLI lock, so this caller may not unlock it."""

    def __init__(self, holder: str) -> None:
        """Keep the holder, for the message the CLI shows."""
        super().__init__(holder)
        self.holder = holder


def lock_key(workspace_id: str) -> str:
    """The lockfile key, the one the runner's S3 backend writes for this workspace."""
    return f"{state_key(workspace_id)}{LOCK_SUFFIX}"


def _bucket(settings: Settings) -> str:
    """The state bucket, or `StateBucketMissingError`."""
    if not settings.STATE_BUCKET:
        msg = "STATE_BUCKET is unset, so no workspace can be locked."
        raise StateBucketMissingError(msg)
    return settings.STATE_BUCKET


def _s3(settings: Settings) -> S3Client:
    """An S3 client. Imported late so nothing connects at import."""
    return boto3.client(
        "s3",
        region_name=settings.AWS_REGION_NAME or None,
        endpoint_url=settings.s3_endpoint_url,
    )


def _error_code(error: Exception) -> str:
    """The S3 error code and HTTP status of a botocore `ClientError`, joined."""
    response = getattr(error, "response", {}) or {}
    code = str(response.get("Error", {}).get("Code", ""))
    status = str(response.get("ResponseMetadata", {}).get("HTTPStatusCode", ""))
    return f"{code}:{status}"


def _read(workspace_id: str, settings: Settings) -> tuple[dict[str, Any] | None, str | None]:
    """The lockfile's body and ETag, `({}, etag)` when unreadable, or `(None, None)` when absent."""
    try:
        response = _s3(settings).get_object(Bucket=_bucket(settings), Key=lock_key(workspace_id))
    except ClientError as error:
        code = _error_code(error)
        if code.startswith(("NoSuchKey:", "404:")) or code.endswith(":404"):
            return None, None
        raise
    etag = response.get("ETag")
    body = response["Body"].read(LOCK_READ_CEILING)
    try:
        parsed = json.loads(body)
    except ValueError:
        return {}, etag
    return (parsed if isinstance(parsed, dict) else {}), etag


def read_lock(workspace_id: str, *, settings: Settings | None = None) -> dict[str, Any] | None:
    """The lockfile's body, `{}` when it is there but unreadable, or None when absent."""
    return _read(workspace_id, settings or get_settings())[0]


def is_locked(workspace_id: str, *, settings: Settings | None = None) -> bool:
    """Whether the workspace's lockfile is there, which is what `locked` renders."""
    resolved = settings or get_settings()
    if not resolved.STATE_BUCKET:
        return False
    try:
        _s3(resolved).head_object(Bucket=resolved.STATE_BUCKET, Key=lock_key(workspace_id))
    except ClientError as error:
        code = _error_code(error)
        if code.startswith(("NoSuchKey:", "404:", "NotFound:")) or code.endswith(":404"):
            return False
        raise
    return True


def lock(workspace_id: str, subject: str, reason: str, *, settings: Settings | None = None) -> None:
    """Write the lockfile for `subject`, refused while a run is going or another lock holds.

    A plan only run never takes the lockfile, so one going does not refuse the lock.

    The write is conditional on no object being there, the same condition the engine
    writes under, so a run and the CLI racing for the lock cannot both win.
    """
    resolved = settings or get_settings()
    get_workspace(workspace_id, settings=resolved)
    try:
        require_no_active_run(workspace_id, ignore_plan_only=True, settings=resolved)
    except RunStillActiveError as error:
        raise LockedByRunError(error.run_id) from error

    bucket = _bucket(resolved)
    key = lock_key(workspace_id)
    body = {
        "ID": str(uuid.uuid4()),
        "Operation": LOCK_OPERATION,
        "Info": reason,
        "Who": subject,
        "Version": "",
        "Created": now_iso(),
        "Path": f"{bucket}/{key}",
        LOCK_OWNER_FIELD: subject,
    }
    request: PutObjectRequestTypeDef = {
        "Bucket": bucket,
        "Key": key,
        "Body": json.dumps(body).encode(),
        "ContentType": "application/json",
        "IfNoneMatch": "*",
        "ServerSideEncryption": "aws:kms",
    }
    if resolved.STATE_KMS_KEY_ARN:
        request["SSEKMSKeyId"] = resolved.STATE_KMS_KEY_ARN
    try:
        _s3(resolved).put_object(**request)
    except ClientError as error:
        code = _error_code(error)
        if code.startswith(("PreconditionFailed:", "ConditionalRequestConflict:")) or code.endswith((":412", ":409")):
            raise WorkspaceLockedError(workspace_id) from error
        raise


def _delete(workspace_id: str, settings: Settings, etag: str | None) -> None:
    """Remove the lockfile only if it is still the one read, leaving a delete marker.

    The delete is conditional on the ETag read, so a lock a run took in between is
    never removed: a changed lockfile is `LockChangedError` and a vanished one
    `WorkspaceNotLockedError`.
    """
    request: DeleteObjectRequestTypeDef = {"Bucket": _bucket(settings), "Key": lock_key(workspace_id)}
    if etag:
        request["IfMatch"] = etag
    try:
        _s3(settings).delete_object(**request)
    except ClientError as error:
        code = _error_code(error)
        if code.startswith(("NoSuchKey:", "404:")) or code.endswith(":404"):
            raise WorkspaceNotLockedError(workspace_id) from error
        if code.startswith(("PreconditionFailed:", "ConditionalRequestConflict:")) or code.endswith((":412", ":409")):
            raise LockChangedError(workspace_id) from error
        raise


def unlock(workspace_id: str, subject: str, *, settings: Settings | None = None) -> None:
    """Remove a CLI lock this subject holds.

    A lock written by a run's engine, or by another subject, is refused: only the
    holder unlocks, and `force-unlock` is the way past a lock someone else left.
    """
    resolved = settings or get_settings()
    get_workspace(workspace_id, settings=resolved)
    held, etag = _read(workspace_id, resolved)
    if held is None:
        raise WorkspaceNotLockedError(workspace_id)
    holder = held.get(LOCK_OWNER_FIELD)
    if not holder:
        raise LockedByRunError(str(held.get("ID") or ""))
    if str(holder) != subject:
        raise LockedByOtherError(str(holder))
    _delete(workspace_id, resolved, etag)


def force_unlock(workspace_id: str, *, settings: Settings | None = None) -> None:
    """Remove whatever lockfile is there, unless a run is still going.

    This is the way past a lock a crashed runner or another person left. A run that is
    still going may be holding its lock right now, so that is refused rather than
    letting two writers at the state. A plan only run holds no lock, so it is not counted.
    """
    resolved = settings or get_settings()
    get_workspace(workspace_id, settings=resolved)
    held, etag = _read(workspace_id, resolved)
    if held is None:
        raise WorkspaceNotLockedError(workspace_id)
    try:
        require_no_active_run(workspace_id, ignore_plan_only=True, settings=resolved)
    except RunStillActiveError as error:
        raise LockedByRunError(error.run_id) from error
    _delete(workspace_id, resolved, etag)


def lock_holder(workspace_id: str, *, settings: Settings | None = None) -> str | None:
    """The subject holding a CLI lock on the workspace, or None for no lock or a run's."""
    held = read_lock(workspace_id, settings=settings)
    if not held:
        return None
    holder = held.get(LOCK_OWNER_FIELD)
    return str(holder) if holder else None

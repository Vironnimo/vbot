"""Finish durable update checkpoints with their source version's database declarations."""

from __future__ import annotations

import logging
import math
import os
import time
from contextlib import nullcontext
from pathlib import Path

import psutil  # type: ignore[import-untyped]

from cli.application.operations import spawn_update_process, worker_alive, worker_identity_alive
from cli.application.state import (
    ApplicationError,
    ApplicationLockBusyError,
    Installation,
    Operation,
    contained,
    ensure_not_removing,
    exclusive,
    load_operation,
    operations,
    read_json,
    safe_id,
    write_json,
)
from core.database import DatabaseCorruptError, DatabaseError
from core.utils.server_control import process_started

_LOGGER = logging.getLogger("vbot.application.update")
FINALIZATION_LOCK = "checkpoint-finalization"
_ATTEMPT = "checkpoint-finalization.json"
_STARTUP_LOG = "checkpoint-finalization-startup.log"
_SETTLE_TIMEOUT_SECONDS = 3600.0
_sleep = time.sleep
_MAY_HAVE_CAPTURED = {
    "stopping",
    "activating",
    "verifying",
    "completed",
    "needs_attention",
    "failed",
    "rolled_back",
}


def supported(release: dict[str, object]) -> bool:
    protocol = release.get("deferred_update_checkpoint_protocol")
    return type(protocol) is int and protocol == 1


def _data_dir(install: Installation) -> Path:
    assert install.server_data_directory is not None
    return Path(install.server_data_directory)


def has_pending(install: Installation) -> bool:
    if not install.owns_server:
        return False
    from core.database._update_checkpoint import raw_update_checkpoint_ids

    try:
        return bool(raw_update_checkpoint_ids(_data_dir(install)))
    except (DatabaseError, OSError, ValueError) as exc:
        raise ApplicationError(f"Could not inspect pending update checkpoints: {exc}") from exc


def require_settled_for_removal(install: Installation) -> None:
    """Keep the original worker installed while its preserved data needs it."""
    if has_pending(install):
        raise ApplicationError(
            "An update checkpoint is still pending. Finish it by running "
            "`vbot uninstall --app-only --yes` from your terminal"
        )


def _pending_id(install: Installation, operation: Operation) -> str | None:
    from core.database.update_rollback import find_update_snapshot, has_raw_update_checkpoint

    data_dir = _data_dir(install)
    snapshot_id = operation.data_snapshot
    if snapshot_id is None and operation.phase in _MAY_HAVE_CAPTURED and has_pending(install):
        # Capture publication precedes the app record write. A lost worker can
        # leave an exact, operation-bound raw checkpoint without that pointer.
        snapshot_id = find_update_snapshot(data_dir, operation.id)
    if snapshot_id is None or not has_raw_update_checkpoint(data_dir, operation.id, snapshot_id):
        return None
    return snapshot_id


def _pending(
    install: Installation, snapshot_ids: set[str] | None = None, *, skip_damaged: bool = False
) -> tuple[list[tuple[Operation, str]], bool]:
    """Associate raw captures and report whether any eligible capture still exists."""
    from core.database._update_checkpoint import (
        raw_update_checkpoint_ids,
        read_raw_update_checkpoint,
    )
    from core.database.marker import operation_lock

    data_dir = _data_dir(install)
    if snapshot_ids is None:
        snapshot_ids = raw_update_checkpoint_ids(data_dir)
    if not snapshot_ids:
        return [], False
    with operation_lock(data_dir):
        checkpoints = []
        for snapshot_id in sorted(snapshot_ids):
            try:
                record = read_raw_update_checkpoint(data_dir, snapshot_id)
            except DatabaseCorruptError:
                if not skip_damaged:
                    raise
                continue
            if record is not None:
                checkpoints.append(record)
    if not checkpoints:
        return [], False
    raw = {item.operation_id: item.snapshot_id for item in checkpoints}
    if len(raw) != len(checkpoints):
        raise ApplicationError("An update operation has conflicting pending checkpoints")
    records = []
    for operation in operations(install):
        captured_id = raw.get(operation.id)
        if captured_id is None:
            continue
        if operation.data_snapshot not in {None, captured_id}:
            raise ApplicationError("An update's saved checkpoint id differs from its capture")
        records.append((operation, captured_id))
    return records, True


def snapshot_state(install: Installation, operation: Operation) -> str | None:
    """Report durable checkpoint publication without launching or finishing work."""
    snapshot_id = operation.data_snapshot
    if not install.owns_server or snapshot_id is None:
        return None
    from core.database._update_checkpoint_health import read_checkpoint_verification_failure
    from core.database.snapshots import read_manifest, snapshot_root
    from core.database.update_rollback import has_raw_update_checkpoint

    data_dir = _data_dir(install)
    try:
        if has_raw_update_checkpoint(data_dir, operation.id, snapshot_id):
            if read_checkpoint_verification_failure(data_dir, snapshot_id) is not None:
                return "verification_failed"
            return "pending_verification"
        manifest = read_manifest(data_dir, snapshot_root(data_dir) / snapshot_id)
        if manifest is not None and manifest.update_checkpoint_sha256 is not None:
            return "verified"
    except DatabaseError, OSError:
        return "unavailable"
    except ValueError:
        # Older operation records predate the deferred checkpoint id format.
        return None
    return None


def _attempt(install: Installation) -> tuple[str | None, int | None, float | None]:
    try:
        record = read_json(contained(install.root, _ATTEMPT))
    except ApplicationError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return None, None, None
        raise
    operation_id = safe_id(record.get("operation"))
    pid, started = record.get("pid"), record.get("started")
    if (
        type(pid) is not int
        or pid <= 0
        or (type(started) is not float and type(started) is not int)
        or not math.isfinite(started)
    ):
        raise ApplicationError("Invalid checkpoint finalization worker identity")
    return operation_id, pid, float(started)


def _dispatch(install: Installation, operation: Operation) -> tuple[int, float]:
    previous = operation.previous_version
    if previous is None or not supported(
        read_json(install.version(previous) / "release.json", limit=32 * 1024**2)
    ):
        raise ApplicationError("The checkpoint's original application version is unavailable")
    pid, started = spawn_update_process(
        install, ["--finalize-checkpoint", operation.id], _STARTUP_LOG, version_id=previous
    )
    write_json(
        contained(install.root, _ATTEMPT),
        {"operation": operation.id, "pid": pid, "started": started},
    )
    return pid, started


def _running_source(install: Installation, operation: Operation) -> bool:
    previous = operation.previous_version
    return previous is not None and Path(__file__).resolve().is_relative_to(
        (install.version(previous) / "app").resolve()
    )


def _update_worker_alive(operation: Operation) -> bool:
    if not operation.terminal:
        return worker_alive(operation)
    return worker_identity_alive(
        operation.worker_pid, operation.worker_created, allow_unverified=False
    )


def _dispatch_if_idle(install: Installation, operation: Operation) -> bool:
    _id, pid, started = _attempt(install)
    if (
        not worker_identity_alive(pid, started, allow_unverified=False)
        and _pending_id(install, operation) is not None
    ):
        _dispatch(install, operation)
        return True
    return False


def resume_pending_checkpoints(install: Installation, retried_legacy: set[str]) -> bool:
    """Resume after normal startup and report whether another observation is needed."""
    if not install.owns_server:
        return False
    from core.database._update_checkpoint import raw_update_checkpoint_ids
    from core.database._update_checkpoint_health import read_checkpoint_verification_failure

    data_dir = _data_dir(install)
    try:
        # Check health before opening captured metadata: that metadata can itself
        # have failed verification. One damaged capture must not block another.
        remaining: set[str] = set()
        legacy: set[str] = set()
        for snapshot_id in raw_update_checkpoint_ids(data_dir):
            try:
                failure = read_checkpoint_verification_failure(data_dir, snapshot_id)
            except DatabaseCorruptError:
                # The status is unreadable. Keep this capture for an explicit
                # attempt and let other captures proceed independently.
                continue
            if failure is not None:
                if failure["retry"] == "explicit":
                    continue
                if failure["retry"] == "once":
                    if snapshot_id in retried_legacy:
                        continue
                    legacy.add(snapshot_id)
            remaining.add(snapshot_id)
        if not remaining:
            return False
        with exclusive(install.root, "dispatch", timeout=1):
            ensure_not_removing(install.root)
            active = install.version().name
            records, pending = _pending(install, remaining, skip_damaged=True)
            for operation, snapshot_id in records:
                if (
                    active not in {operation.candidate_version, operation.previous_version}
                    or operation.phase not in _MAY_HAVE_CAPTURED
                ):
                    continue
                if not _update_worker_alive(operation):
                    dispatched = _dispatch_if_idle(install, operation)
                    if dispatched and snapshot_id in legacy:
                        retried_legacy.add(snapshot_id)
                break
            # Publication can precede the operation record. Keep watching raw
            # captures that cannot be associated with an eligible operation yet.
            return pending
    except ApplicationError, DatabaseError, OSError, ValueError:
        _LOGGER.warning("Deferred update checkpoint could not be resumed", exc_info=True)
        return True


def settle_before_switch(install: Installation) -> None:
    """Publish earlier checkpoints and wait for the source workers to finish."""
    from core.database._update_checkpoint import raw_update_checkpoint_ids
    from core.database.update_rollback import has_raw_update_checkpoint

    data_dir = _data_dir(install)
    deadline = time.monotonic() + _SETTLE_TIMEOUT_SECONDS
    try:
        records, _ = _pending(install)
        for operation, snapshot_id in records:
            dispatched = False
            while has_raw_update_checkpoint(data_dir, operation.id, snapshot_id):
                with exclusive(install.root, "dispatch", timeout=5):
                    ensure_not_removing(install.root)
                    _id, pid, started = _attempt(install)
                    if not _update_worker_alive(operation) and not worker_identity_alive(
                        pid, started, allow_unverified=False
                    ):
                        if not has_raw_update_checkpoint(data_dir, operation.id, snapshot_id):
                            break
                        if dispatched:
                            raise ApplicationError(
                                f"The checkpoint {snapshot_id} could not be verified. "
                                f"See {_STARTUP_LOG} and retry the update"
                            )
                        _dispatch(install, operation)
                        dispatched = True
                if time.monotonic() >= deadline:
                    raise ApplicationError(f"Timed out while verifying checkpoint {snapshot_id}")
                _sleep(0.25)
        if raw_update_checkpoint_ids(data_dir):
            raise ApplicationError(
                "A pending update checkpoint could not be associated with this installation"
            )
        _wait_for_finalizers(install, deadline)
    except ApplicationError:
        raise
    except (DatabaseError, OSError, ValueError) as exc:
        raise ApplicationError(f"Could not finish the pending update checkpoint: {exc}") from exc


def _wait_for_finalizers(install: Installation, deadline: float) -> None:
    # Publication retires raw bytes before the worker deletes them. A raw
    # capture may therefore already be absent at the first observation.
    with exclusive(install.root, "dispatch", timeout=5):
        _id, pid, started = _attempt(install)
        workers = [
            (operation.worker_pid, operation.worker_created)
            for operation in operations(install)
            if operation.terminal
            and operation.phase in _MAY_HAVE_CAPTURED
            and operation.data_snapshot is not None
            and operation.worker_pid is not None
            and operation.worker_pid != os.getpid()
        ]
    if pid is not None:
        workers.append((pid, started))
    # A stale PID may now belong to a protected system process. Only wait
    # for identified processes here. The lease below still fences cleanup.
    while any(
        worker_identity_alive(pid, started, allow_unverified=False) for pid, started in workers
    ):
        if time.monotonic() >= deadline:
            raise ApplicationError("Timed out while waiting for the update checkpoint worker")
        _sleep(0.25)
    with exclusive(
        install.root,
        FINALIZATION_LOCK,
        timeout=max(0.0, min(5.0, deadline - time.monotonic())),
        create_root=False,
        busy_message="An update checkpoint is being finalized. Retry when it finishes.",
    ):
        pass


def finish(install: Installation, operation: Operation) -> None:
    """Verify one checkpoint with the source version that took it."""
    from core.database._update_finalization import finalize_update_snapshot
    from core.runtime.databases import canonical_database_specs

    with exclusive(
        install.root, FINALIZATION_LOCK, timeout=_SETTLE_TIMEOUT_SECONDS, create_root=False
    ):
        ensure_not_removing(install.root)
        if (snapshot_id := _pending_id(install, operation)) is None:
            return
        data_dir = _data_dir(install)
        finalize_update_snapshot(data_dir, snapshot_id, specs=canonical_database_specs(data_dir))
        _LOGGER.info(
            "Verified deferred update checkpoint (operation=%s snapshot=%s)",
            operation.id,
            snapshot_id,
        )
        release_obsolete_claims(install)


def finish_after_worker(install: Installation, operation: Operation) -> None:
    """Finish locally or delegate to the source if this operation was recovered."""
    if _pending_id(install, operation) is None:
        return
    if operation.phase == "needs_attention":
        from core.database.marker import read_maintenance

        if read_maintenance(_data_dir(install)) is not None:
            return
    if _running_source(install, operation):
        finish(install, operation)
        return
    with exclusive(install.root, "dispatch", timeout=5):
        ensure_not_removing(install.root)
        _dispatch_if_idle(install, operation)


def release_obsolete_claims(install: Installation, *, operation_locked: bool = False) -> None:
    """Best-effort cleanup after a terminal operation or successful finalization."""
    from cli.application.rollback import release_unused_snapshot_claims

    try:
        with nullcontext() if operation_locked else exclusive(install.root, create_root=False):
            if not has_pending(install):
                release_unused_snapshot_claims(install)
    except ApplicationLockBusyError:
        # A switch settling an older checkpoint owns this lock and cleans up
        # the claims itself after the finalizer exits.
        return
    except ApplicationError, DatabaseError, OSError, ValueError:
        _LOGGER.warning("Kept application data snapshot claims after cleanup failed", exc_info=True)


def run(install: Installation, operation_id: str) -> None:
    """Enter from the original version's independent update worker."""
    with exclusive(install.root, "dispatch", timeout=5):
        recorded, pid, started = _attempt(install)
        if (
            recorded != operation_id
            or pid != os.getpid()
            or started is None
            or abs(started - process_started(psutil.Process())) >= 0.001
        ):
            raise ApplicationError("The checkpoint finalization worker is no longer authorized")
        operation = load_operation(install, operation_id)
        if not _running_source(install, operation):
            raise ApplicationError("The checkpoint worker is not running its source version")
    finish(install, operation)

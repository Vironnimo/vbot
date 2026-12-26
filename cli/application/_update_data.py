"""Offline snapshot, restore and data admission for application version switches."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from cli.application import processes
from cli.application.state import ApplicationError, Installation, Operation
from core.database import (
    DatabaseError,
    DatabaseSpec,
    UpdateRollbackRefusedError,
    UpdateSnapshot,
    create_update_snapshot,
    data_changed_since,
    find_update_snapshot,
    read_maintenance,
    restore_update_snapshot,
)
from core.utils.file_status import exists_strict
from core.utils.server_control import (
    ServerAdmissionBusyError,
    live_server_ports,
    offline_data_change,
)

_LOGGER = logging.getLogger("vbot.application.update")
#: How long a just-stopped verification server or its helper may need to release its locks.
_CLAIM_SETTLE_SECONDS = 10.0


def data_directory(install: Installation) -> Path:
    return Path(processes.target(install).data_dir)


def _live_servers(data_dir: Path) -> str | None:
    """Describe servers still claiming ``data_dir`` once a just-stopped one let go.

    Windows may release the lifetime claim of an exited process with a short
    delay, so a held claim is re-checked for ``_CLAIM_SETTLE_SECONDS``. A
    check that fails counts as a running server.
    """
    deadline = time.monotonic() + _CLAIM_SETTLE_SECONDS
    while True:
        try:
            ports = live_server_ports(data_dir)
        except OSError as exc:
            return f"the servers running on the data directory could not be checked ({exc})"
        if not ports:
            return None
        if time.monotonic() >= deadline:
            return (
                "a vBot server is running on the data directory (port "
                + ", ".join(str(port) for port in ports)
                + ")"
            )
        time.sleep(0.25)


def _database_specs(data_dir: Path) -> tuple[DatabaseSpec, ...]:
    """The canonical database declarations of this version, for owner facts.

    Extension databases have none here (declaring them would run Extension
    code); the snapshot verifies them by kernel identity and integrity only.
    """
    from core.runtime.databases import canonical_database_specs

    return canonical_database_specs(data_dir)


def take_update_snapshot(
    install: Installation, operation: Operation, *, deferred: bool
) -> UpdateSnapshot | None:
    """Capture the stopped server's data and save the exact recovery id before startup."""
    data_dir = data_directory(install)
    running = _live_servers(data_dir)
    if running is not None:
        raise ApplicationError(f"The data snapshot needs a stopped server, but {running}")
    try:
        snapshot = None
        if exists_strict(data_dir):
            with offline_data_change(data_dir):
                capture = create_update_snapshot
                if deferred:
                    from core.database.update_rollback import capture_update_checkpoint

                    capture = capture_update_checkpoint
                snapshot = capture(
                    data_dir,
                    operation_id=operation.id,
                    specs=_database_specs(data_dir),
                    retain_as=operation.id,
                )
        operation.data_snapshot = snapshot.snapshot_id if snapshot is not None else None
        operation.save(install)
        return snapshot
    except (DatabaseError, OSError, ValueError) as exc:
        raise ApplicationError(f"The pre-update data snapshot failed: {exc}") from exc


def data_fence(install: Installation, snapshot: UpdateSnapshot | None) -> str | None:
    """Why the candidate must not start on this data, or ``None``."""
    data_dir = data_directory(install)
    running = _live_servers(data_dir)
    if running is not None:
        return running
    if snapshot is None:
        return None
    try:
        change = data_changed_since(data_dir, snapshot)
    except DatabaseError as exc:
        return f"the data could not be compared with the pre-update snapshot: {exc}"
    return None if change is None else f"the data changed after the pre-update snapshot: {change}"


def roll_back_data(
    install: Installation, operation: Operation, snapshot: UpdateSnapshot | None
) -> str:
    """Restore the pre-update data after a failed candidate when that is provably safe.

    Returns a sentence for the operation message. Raises ``ApplicationError``
    when a restore started but did not complete; the maintenance guard then
    keeps every version from opening the half-restored data.
    """
    if snapshot is None:
        return "No database was registered, so no data snapshot was restored."
    data_dir = data_directory(install)
    kind = "safety" if operation.data_restore_started else "pre-update"
    running = _live_servers(data_dir)
    if running is not None:
        raise _restore_conflict(snapshot.snapshot_id, running, kind=kind)
    with _offline_restore(data_dir, snapshot.snapshot_id, kind=kind):
        return _restore_failed_candidate_data(data_dir, operation, snapshot)


def _restore_failed_candidate_data(
    data_dir: Path, operation: Operation, snapshot: UpdateSnapshot
) -> str:
    from core.database.update_rollback import data_stamp, describe_change
    from core.sessions._space_reclaim import clear_update_compaction

    snapshot_id = snapshot.snapshot_id
    not_restored = (
        f"The data snapshot {snapshot_id} was not restored automatically: {{reason}}; "
        "the data may still hold changes made by the new version."
    )
    after_candidate = None
    try:
        if snapshot.raw:
            after_candidate = data_stamp(data_dir)
            change = describe_change(snapshot.stamp, after_candidate)
        else:
            change = data_changed_since(data_dir, snapshot)
    except DatabaseError as exc:
        if snapshot.raw:
            raise _restore_conflict(snapshot_id, str(exc), kind="pre-update") from exc
        change = "the data could not be compared"
    if change is None:
        _LOGGER.info(
            "Update data snapshot not needed; the candidate left the data unchanged"
            " (operation=%s snapshot=%s)",
            operation.id,
            snapshot_id,
        )
        return f"The new version left the data unchanged; snapshot {snapshot_id} was not needed."
    if snapshot.raw:
        from core.database.update_rollback import finalize_update_snapshot

        try:
            snapshot = finalize_update_snapshot(data_dir, snapshot, specs=_database_specs(data_dir))
        except (DatabaseError, OSError, ValueError) as exc:
            raise ApplicationError(
                f"The new version failed its startup check ({operation.error}). "
                f"The pre-update checkpoint {snapshot_id} could not be verified and no restore "
                f"started: {exc}. Inspect the preserved data with `vbot data-store status`"
            ) from exc
    try:
        if operation.data_restore_started:
            # This operation deliberately retired newer database registrations.
            # The ordinary automatic rollback fence correctly refuses those;
            # the captured safety snapshot restores them through operator restore.
            from core.database.recovery import restore_data_snapshot
            from core.database.snapshots import snapshot_root

            before_recovery = data_stamp(data_dir)

            def admit_recovery() -> None:
                refusal = _live_servers(data_dir) or describe_change(
                    before_recovery, data_stamp(data_dir)
                )
                if refusal is not None:
                    raise _restore_conflict(snapshot_id, refusal, kind="safety")

            restore_data_snapshot(
                data_dir,
                snapshot_root(data_dir) / snapshot.snapshot_id,
                specs=_database_specs(data_dir),
                documents=True,
                retire_unlisted=True,
                cause="failed user-selected application rollback",
                before_restore=admit_recovery,
            )
        elif after_candidate is None:
            restore_update_snapshot(data_dir, snapshot, specs=_database_specs(data_dir))
        else:

            def admit_deferred_restore() -> None:
                # Compaction is independent of the live data lock. Prove that
                # nobody changed the data before applying the verified snapshot.
                assert after_candidate is not None
                try:
                    refusal = _live_servers(data_dir) or describe_change(
                        after_candidate, data_stamp(data_dir)
                    )
                except DatabaseError as exc:
                    raise _restore_conflict(snapshot_id, str(exc), kind="pre-update") from exc
                if refusal is not None:
                    raise _restore_conflict(snapshot_id, refusal, kind="pre-update")

            restore_update_snapshot(
                data_dir,
                snapshot,
                specs=_database_specs(data_dir),
                before_restore=admit_deferred_restore,
            )
    except UpdateRollbackRefusedError as exc:
        _log_data_kept(operation, snapshot_id, str(exc))
        return not_restored.format(reason=str(exc))
    except _RestoreConflictError:
        raise
    except (DatabaseError, OSError, ValueError) as exc:
        raise ApplicationError(
            f"The new version failed its startup check ({operation.error}), and restoring "
            f"the data snapshot {snapshot_id} did not complete: {exc}. Run "
            f"`vbot data-store snapshot restore {snapshot_id} --all --yes` before starting vBot"
        ) from exc
    clear_update_compaction(data_dir, operation.id)
    _LOGGER.warning(
        "Update data restored from its pre-update snapshot (operation=%s snapshot=%s)",
        operation.id,
        snapshot_id,
    )
    return f"The data was restored from snapshot {snapshot_id}, taken before the update."


@contextmanager
def _offline_restore(data_dir: Path, snapshot_id: str, *, kind: str) -> Iterator[None]:
    """Keep new servers off the data through restore planning and replacement."""
    deadline = time.monotonic() + _CLAIM_SETTLE_SECONDS
    with ExitStack() as admission:
        while True:
            try:
                admission.enter_context(offline_data_change(data_dir))
            except ServerAdmissionBusyError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _restore_conflict(snapshot_id, str(exc), kind=kind) from exc
                time.sleep(min(0.25, remaining))
            except OSError as exc:
                raise _restore_conflict(snapshot_id, str(exc), kind=kind) from exc
            else:
                break
        yield


class _RestoreConflictError(ApplicationError):
    """Restore admission failed before data replacement."""


def _restore_conflict(snapshot_id: str, reason: str, *, kind: str) -> _RestoreConflictError:
    return _RestoreConflictError(
        f"The {kind} snapshot {snapshot_id} was not restored: {reason}. "
        "Inspect the preserved data with `vbot data-store status` before starting vBot"
    )


def _log_data_kept(operation: Operation, snapshot_id: str, reason: str) -> None:
    _LOGGER.warning(
        "Update data snapshot not restored; the data may hold candidate changes"
        " (operation=%s snapshot=%s reason=%s)",
        operation.id,
        snapshot_id,
        json.dumps(reason, ensure_ascii=False),
    )


def interrupted_restore(install: Installation, operation: Operation) -> str | None:
    """Describe a data restore this operation left incomplete, if any."""
    if not install.owns_server:
        return None
    data_dir = data_directory(install)
    try:
        guard = read_maintenance(data_dir)
    except DatabaseError as exc:
        return f"The data maintenance guard cannot be read: {exc}"
    if guard is None:
        return None
    message = (
        f"Data maintenance ({guard.operation}) is incomplete, so no version can open the data. "
        "Inspect it with `vbot data-store status`"
    )
    snapshot_id = find_update_snapshot(data_dir, operation.id)
    if guard.operation == "restore" and snapshot_id is not None:
        message += (
            "; if this update's automatic data rollback was interrupted, finish it with "
            f"`vbot data-store snapshot restore {snapshot_id} --all --yes`"
        )
    return message


def restore_selected(
    install: Installation, operation: Operation, update_snapshot: UpdateSnapshot
) -> str | None:
    """Return a recoverable preflight refusal. Raise on conflicts or incomplete restores."""
    assert operation.restore_snapshot is not None
    from core.database.recovery import restore_data_snapshot
    from core.database.snapshots import snapshot_root
    from core.sessions._space_reclaim import clear_update_compaction

    data_dir = data_directory(install)
    selected = snapshot_root(data_dir) / operation.restore_snapshot
    try:
        restore_data_snapshot(
            data_dir, selected, documents=True, retire_unlisted=True, check_only=True
        )
    except (DatabaseError, OSError, ValueError) as exc:
        return f"The selected data snapshot cannot be restored: {exc}"

    def admit_restore() -> None:
        # The restore owner already holds its maintenance guard: a new
        # server cannot open data between this check and replacement.
        fence = data_fence(install, update_snapshot)
        if fence is not None:
            raise ApplicationError(f"The data was not restored: {fence}")
        operation.data_restore_started = True
        operation.transition(
            install, "activating", "Restoring the approved pre-update data snapshot"
        )

    try:
        with _offline_restore(data_dir, operation.restore_snapshot, kind="selected"):
            restore_data_snapshot(
                data_dir,
                selected,
                documents=True,
                retire_unlisted=True,
                cause="user-approved application rollback",
                before_restore=admit_restore,
            )
            clear_update_compaction(data_dir)
    except _RestoreConflictError:
        raise
    except ApplicationError as exc:
        if operation.data_restore_started:
            raise
        return str(exc)
    except (DatabaseError, OSError, ValueError) as exc:
        if not operation.data_restore_started:
            return f"The selected data snapshot cannot be restored: {exc}"
        raise ApplicationError(
            f"The requested data restore did not complete: {exc}. Finish it with "
            f"vbot data-store snapshot restore {operation.restore_snapshot} --all --yes; "
            f"the safety snapshot is {operation.data_snapshot}"
        ) from exc
    running = _live_servers(data_dir)
    if running is not None:
        raise ApplicationError(f"The data was restored but the candidate cannot start: {running}")
    return None

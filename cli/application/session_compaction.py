"""Perform one-time Session storage maintenance during a fenced activation."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING

import psutil  # type: ignore[import-untyped]

from cli.application.state import (
    ApplicationError,
    child_environment,
    discover,
    load_operation,
    loaded_version_id,
    operations,
)
from core.database import DatabaseError, DatabaseUnavailableError
from core.database.space import CompactionUnregisteredError
from core.database.update_rollback import find_update_snapshot, update_checkpoint_member_identity
from core.sessions import compact_session_database
from core.sessions._space_reclaim import record_update_compaction, update_compaction_needed_on_disk
from core.utils.logging import get_logger
from core.utils.processes import subprocess_creation_flags
from core.utils.server_control import ServerAdmissionBusyError, process_started

if TYPE_CHECKING:
    from cli.application.state import Installation, Operation

TIMEOUT_ENV = "VBOT_ACTIVATION_MAINTENANCE_TIMEOUT"
NORMAL_VERIFICATION_SECONDS = 90
EXTENDED_VERIFICATION_SECONDS = 600
_STARTUP_RESERVE_SECONDS = 20
_LOGGER = get_logger("application.session_compaction")


class _ContainmentUnavailableError(OSError):
    """The optional helper could not obtain a dependable process lifetime."""


def _supports_compaction(install: Installation, version: str) -> bool:
    return (
        install.version(version) / "app" / "cli" / "application" / Path(__file__).name
    ).is_file()


def verification_timeout(install: Installation, candidate: str, operation: Operation) -> int:
    if (
        not operation.rollback
        and operation.data_snapshot
        and _supports_compaction(install, candidate)
    ):
        try:
            if update_compaction_needed_on_disk(Path(install.server_data_directory or "")):
                return EXTENDED_VERIFICATION_SECONDS
        except OSError, sqlite3.Error:
            # The candidate still has its ordinary verification path and startup deadline.
            pass
    return NORMAL_VERIFICATION_SECONDS


def _owned_operation(
    install: Installation, version: str, worker: psutil.Process, operation_id: str | None = None
) -> Operation | None:
    previous = install.version().name
    if previous == version:
        return None
    opened = process_started(worker)
    candidates = (
        operations(install) if operation_id is None else (load_operation(install, operation_id),)
    )
    return next(
        (
            item
            for item in candidates
            if item.phase == "activating"
            and item.candidate_version == version
            and item.previous_version == previous
            and item.restart
            and not item.rollback
            and item.worker_pid == worker.pid
            and item.worker_created is not None
            and abs(item.worker_created - opened) < 0.001
        ),
        None,
    )


def _current_activation(data_dir: Path, port: int) -> tuple[Installation, str, Operation] | None:
    version = loaded_version_id(Path(__file__))
    if version is None:
        return None
    install = discover()
    if (
        install is None
        or install.server_data_directory is None
        or install.server_port != port
        or Path(install.server_data_directory).resolve() != data_dir.resolve()
        or install.version().name == version
    ):
        return None
    try:
        worker = psutil.Process().parent()
        operation = None if worker is None else _owned_operation(install, version, worker)
    except psutil.NoSuchProcess:
        return None
    if operation is None:
        return None
    try:
        needed = update_compaction_needed_on_disk(data_dir)
    except (OSError, sqlite3.Error) as exc:
        # This hint must not replace the canonical open's recovery decision.
        _report(data_dir, operation.id, f"Session compaction was deferred. {exc}.")
        return None
    return (install, version, operation) if needed else None


def _process_is_alive(process: psutil.Process) -> bool:
    try:
        return bool(process.is_running() and process.status() != psutil.STATUS_ZOMBIE)
    except psutil.Error:
        return False


def _exit_on_sigterm(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


@contextmanager
def _settle_compactor_on_sigterm() -> Iterator[None]:
    if sys.platform == "win32":
        # A forced Windows termination closes the server's kill-on-close Job.
        yield
        return
    previous = signal.signal(signal.SIGTERM, _exit_on_sigterm)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _run_compactor(
    install: Installation, version: str, operation: Operation, budget: float
) -> subprocess.CompletedProcess[str]:
    assert operation.worker_pid is not None
    assert operation.worker_created is not None
    try:
        worker = psutil.Process(operation.worker_pid)
    except psutil.Error as exc:
        raise ApplicationError("Session maintenance lost its update worker") from exc
    argv = [
        str(install.interpreter(version, "Python")),
        "-m",
        "cli.application.session_compaction",
        operation.id,
        str(os.getpid()),
    ]
    deadline = time.monotonic() + budget
    with (
        _settle_compactor_on_sigterm(),
        subprocess.Popen(
            argv,
            cwd=install.version(version) / "app",
            env=child_environment(install),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            encoding="utf-8",
            creationflags=subprocess_creation_flags(),
        ) as process,
    ):
        try:
            while True:
                try:
                    alive = (
                        _process_is_alive(worker)
                        and abs(process_started(worker) - operation.worker_created) < 0.001
                    )
                except psutil.Error:
                    alive = False
                if not alive:
                    raise ApplicationError("Session maintenance lost its update worker")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, budget)
                try:
                    output, _ = process.communicate(timeout=min(0.25, remaining))
                except subprocess.TimeoutExpired:
                    continue
                assert process.returncode is not None
                return subprocess.CompletedProcess(argv, process.returncode, output)
        except BaseException:
            # A timeout or lost worker must settle the SQLite writer before
            # the candidate tries to claim the server or recovery can restore.
            with suppress(ProcessLookupError):
                process.kill()
            process.communicate()
            raise


def compact_during_verification(data_dir: Path, port: int) -> None:
    """Run before the candidate's server claim, keeping the predecessor's startup deadline."""
    activation = _current_activation(data_dir, port)
    if activation is None:
        return
    install, version, operation = activation
    seconds = NORMAL_VERIFICATION_SECONDS
    assert operation.previous_version is not None
    if os.environ.get(TIMEOUT_ENV) == str(EXTENDED_VERIFICATION_SECONDS) and _supports_compaction(
        install, operation.previous_version
    ):
        seconds = EXTENDED_VERIFICATION_SECONDS
    elapsed = max(0.0, time.time() - psutil.Process().create_time())
    budget = seconds - _STARTUP_RESERVE_SECONDS - elapsed
    message = (
        "Session database compaction was deferred to a later update because its time limit elapsed."
    )
    if budget > 0:
        try:
            outcome = _run_compactor(install, version, operation, budget)
        except subprocess.TimeoutExpired:
            pass
        else:
            if outcome.returncode:
                raise ApplicationError(
                    f"Session database compaction failed: {outcome.stdout.strip()}"
                )
            message = json.loads(outcome.stdout)["message"]
    _report(data_dir, operation.id, message)


def _report(data_dir: Path, operation_id: str, message: str) -> None:
    try:
        record_update_compaction(data_dir, operation_id, message)
    except OSError:
        _LOGGER.warning("Could not record Session database compaction status", exc_info=True)
    _LOGGER.info("%s (operation=%s)", message, operation_id)


def _bind_to_verification_process(expected_parent: int) -> None:
    if sys.platform == "linux":
        import ctypes

        # The Windows server owns a kill-on-close Job. On Linux bind this
        # one direct child to the same lifetime without an intermediate PID.
        prctl = ctypes.CDLL(None, use_errno=True).prctl
        if prctl(1, signal.SIGKILL, 0, 0, 0):  # PR_SET_PDEATHSIG
            raise _ContainmentUnavailableError(ctypes.get_errno(), "could not bind helper lifetime")
    if os.getppid() != expected_parent:
        raise ApplicationError("Session maintenance lost its verification server")


def _compact(operation_id: str) -> str:
    version = loaded_version_id(Path(__file__))
    install = discover()
    server = psutil.Process().parent()
    worker = None if server is None else server.parent()
    if (
        install is None
        or version is None
        or server is None
        or worker is None
        or install.server_data_directory is None
    ):
        raise ApplicationError("Session maintenance requires an active packaged update")
    operation = _owned_operation(install, version, worker, operation_id)
    if operation is None:
        raise ApplicationError("Session maintenance lost its activation authority")
    data_dir = Path(install.server_data_directory)
    # Published predecessor workers kept the checkpoint in memory rather than
    # publishing its id. Their captured or retained snapshot still names them.
    snapshot_id = operation.data_snapshot or find_update_snapshot(data_dir, operation.id)
    if snapshot_id is None:
        return "Session compaction was deferred because the update has no recovery checkpoint."

    def admit(database_id: str) -> None:
        checkpoint_database_id = update_checkpoint_member_identity(
            data_dir, operation.id, snapshot_id, "sessions", operation_locked=True
        )
        if (
            database_id != checkpoint_database_id
            or _owned_operation(install, version, worker, operation_id) is None
        ):
            raise ApplicationError("Session maintenance cannot use this update checkpoint")

    next_check = 0.0
    lost_authority = False

    def cancelled() -> bool:
        nonlocal next_check, lost_authority
        now = time.monotonic()
        if not lost_authority and now >= next_check:
            next_check = now + 0.25
            lost_authority = not (_process_is_alive(server) and _process_is_alive(worker))
        return lost_authority

    if cancelled():
        raise ApplicationError("Session maintenance lost its verification server or update worker")
    try:
        compacted = compact_session_database(data_dir, admit=admit, cancelled=cancelled)
    except (DatabaseUnavailableError, CompactionUnregisteredError, ServerAdmissionBusyError) as exc:
        if cancelled():
            raise ApplicationError(
                "Session maintenance lost its verification server or update worker"
            ) from exc
        return f"Session database compaction was deferred to a later update. {exc}."
    if not compacted.compacted:
        return "Session database compaction is already complete."
    return (
        f"Compacted sessions.db from {compacted.bytes_before:,} to {compacted.bytes_after:,} bytes."
    )


if __name__ == "__main__":
    try:
        _bind_to_verification_process(int(sys.argv[2]))
        print(json.dumps({"message": _compact(sys.argv[1])}))
    except _ContainmentUnavailableError:
        print(
            json.dumps(
                {
                    "message": "Session database compaction was deferred because the "
                    "helper could not be tied to the verification server."
                }
            )
        )
    except (ApplicationError, DatabaseError, OSError, psutil.Error, sqlite3.Error) as error:
        print(str(error))
        raise SystemExit(1) from error

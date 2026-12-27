"""Restartable update transaction. Never a child owned by the vBot Runtime.

Data safety: after the previous server stopped, the worker durably captures
the pre-update checkpoint under server-start exclusion. The worker runs the
previous version's code, which wrote the data, so its canonical database
declarations record and verify owner facts. If the
candidate then fails its verification start, the snapshot is restored
automatically only when the kernel proves nothing but the candidate wrote
since (``core.database.update_rollback``) and no other server runs on the
data directory. Otherwise nothing is restored and the outcome says so. A
snapshot is never restored after the candidate verified, nor while recovering
an interrupted operation. Compatible normal updates can complete with a raw
checkpoint, whose independent copies are verified after the server returns.
"""

from __future__ import annotations

import argparse
import logging
import os
import time
from contextlib import ExitStack
from pathlib import Path

import psutil  # type: ignore[import-untyped]

from cli.application import preparation, processes, update_checkpoints
from cli.application._update_data import (
    data_directory,
    data_fence,
    interrupted_restore,
    restore_selected,
    roll_back_data,
    take_update_snapshot,
)
from cli.application.packages import (
    ActivationVerification,
    OlderReleaseError,
    ReleaseOfferChangedError,
    download_release,
    require_access_compatible_release,
    require_version_switch_release,
    stage_package,
    validate_release,
    version_label,
)
from cli.application.retention import remove_retired, retire, retire_unneeded
from cli.application.state import (
    ApplicationError,
    Installation,
    Operation,
    exclusive,
    load_installation,
    load_operation,
    read_json,
)
from cli.recovery_report import attach_recovery_report, report_sentence
from cli.rpc_client import rpc_call
from cli.server_management import UNRESPONSIVE_SERVER_MESSAGE, CommandResult
from core.database import (
    DatabaseError,
    UpdateSnapshot,
    find_update_snapshot,
)
from core.utils.file_status import exists_strict
from core.utils.server_control import (
    process_started,
    read_server_control,
)

_LOGGER = logging.getLogger("vbot.application.update")


def control(install: Installation, method: str, operation: Operation, **extra):
    instance = processes.target(install)
    record = read_server_control(instance.data_dir, instance.port)
    if record is None:
        raise ApplicationError("The exact server control record is unavailable")
    result = rpc_call(
        instance,
        f"application.{method}",
        {"control_token": record.token, "operation_id": operation.id, **extra},
    )
    if not result.ok:
        raise ApplicationError(f"Server update control failed: {result.message}")
    return result.data


def wait_for_handoff(install: Installation, operation: Operation) -> str | None:
    if operation.handoff_ticket is None:
        return None
    if not install.owns_server:
        raise ApplicationError("An Agent handoff cannot target a client-only installation")
    assert install.server_data_directory is not None
    from core.tools.update_handoff import read_handoff_ticket, ticket_id_from_path

    # The server validates the same capability before it arms the continuation.
    ticket_path = Path(operation.handoff_ticket)
    ticket_id = ticket_id_from_path(Path(install.server_data_directory), ticket_path)
    deadline = time.monotonic() + 300
    while True:
        ticket = read_handoff_ticket(Path(install.server_data_directory), ticket_id)
        if ticket.get("acknowledged") is True:
            return ticket_id
        if time.monotonic() >= deadline:
            raise ApplicationError(
                "The originating Tool result was not durably acknowledged; update was not activated"
            )
        time.sleep(0.25)


def arm_continuation(install: Installation, operation: Operation) -> None:
    """Arm before preparation to cover early failures, no-ops and restarts with one job."""
    if operation.handoff_ticket is None:
        return
    operation.transition(
        install, "preparing", "Waiting for the originating Tool result to be saved"
    )
    ticket = wait_for_handoff(install, operation)
    control(install, "update_continuation", operation, handoff_ticket_id=ticket)


def require_ok(result) -> None:
    if not result.ok:
        raise ApplicationError(result.message)


def keep_previous(
    install: Installation, operation: Operation, reason: str, *, restart: bool = True
) -> None:
    """End an update whose candidate never started; the previous version stays active.

    A previous server that ran is started again, unless *restart* is false because
    this update never stopped it.
    """
    operation.error = reason
    if restart and install.owns_server and operation.server_was_running:
        require_ok(processes.start(install, version_id=operation.previous_version, breakaway=False))
    operation.transition(
        install,
        "failed",
        f"{reason[:1].upper()}{reason[1:]}. The update was not activated; "
        "the previous version is still active",
    )


def _restore_previous_server(install: Installation, operation: Operation) -> bool:
    """Return the server to how the interrupted update found it; ``False`` when unsafe.

    An answering verification server of either version is stopped. The previous server is
    started again only when none of it is alive, so a busy one is never duplicated; a
    living one keeps running. A verification server that does not answer is left
    alone and the operation needs attention instead.
    """
    candidate = processes.server_state(
        install, version_id=operation.candidate_version, verification=True
    )
    if candidate == "running":
        require_ok(processes.stop(install, initiator="update"))
    elif candidate == "unresponsive":
        operation.transition(
            install,
            "needs_attention",
            "The new version's verification server is running but does not answer its health "
            "check; versions and data have been preserved. Stop it with `vbot server stop` "
            "before trying again",
        )
        return False
    elif candidate == "foreign" and operation.phase == "activating":
        # A failed candidate is followed by a verification start of the
        # previous version. That child can also outlive the worker.
        fallback = processes.server_state(
            install, version_id=operation.previous_version, verification=True
        )
        if fallback == "running":
            require_ok(processes.stop(install, initiator="update"))
        elif fallback == "unresponsive":
            operation.transition(install, "needs_attention", UNRESPONSIVE_SERVER_MESSAGE)
            return False
    if not operation.server_was_running:
        return True
    previous = processes.server_state(install, version_id=operation.previous_version)
    if previous == "foreign":
        raise ApplicationError(
            "The server target is occupied by a different application version or startup mode"
        )
    if previous == "absent":
        require_ok(processes.start(install, version_id=operation.previous_version, breakaway=False))
    return True


def _start_previous_server(
    install: Installation, operation: Operation, data_note: str, *, verification: bool
) -> None:
    """Keep rollback evidence even if launching the previous server itself fails."""
    try:
        result = processes.start(
            install,
            version_id=operation.previous_version,
            verification=verification,
            breakaway=False,
        )
    except (ApplicationError, OSError) as exc:
        result = CommandResult(ok=False, message=str(exc), instance=processes.target(install))
        if not verification:
            result = attach_recovery_report(result, trigger="server_start")
    if result.ok:
        return
    if verification:
        # A verification start writes no report itself: here neither version verified.
        result = attach_recovery_report(result, trigger="update")
        raise ApplicationError(
            f"Neither the candidate nor the previous version could be verified. "
            f"Previous version: {result.message}. {data_note} "
            f"Recovery needs attention.{report_sentence(result)}"
        )
    raise ApplicationError(
        f"The current version could not restart: {result.message}. "
        f"{data_note}{report_sentence(result)}"
    )


def recover_interrupted(install: Installation, operation: Operation) -> bool:
    """Never blindly replay activation after losing the worker mid-transaction.

    Never restores a data snapshot: after a lost worker, nothing proves the
    data was written only by the candidate.
    """
    if operation.phase not in {"stopping", "activating", "verifying"}:
        return False
    if (
        install.owns_server
        and operation.data_snapshot is None
        and exists_strict(data_directory(install))
    ):
        # A crash can land after durable checkpoint publication but before the
        # application's pointer write. Recovery still reports the exact evidence.
        operation.data_snapshot = find_update_snapshot(data_directory(install), operation.id)
    if operation.data_restore_started and operation.phase != "verifying":
        operation.transition(
            install,
            "needs_attention",
            "The requested data restore was interrupted. No data restore was repeated. "
            f"Inspect vbot data-store status and vbot update status {operation.id}; "
            f"the safety snapshot is {operation.data_snapshot}",
        )
        return True
    if operation.phase in {"stopping", "activating"}:
        interrupted = interrupted_restore(install, operation)
        if interrupted is not None:
            operation.transition(install, "needs_attention", interrupted)
            return True
    active = install.version().name
    candidate = operation.candidate_version
    if operation.phase == "verifying":
        if candidate is None or active != candidate:
            operation.transition(
                install,
                "needs_attention",
                "The active version does not match the interrupted update; "
                "preserved state needs inspection",
            )
            return True
        if (
            operation.server_was_running
            and install.owns_server
            and processes.server_state(install, version_id=candidate) != "running"
        ):
            operation.transition(
                install,
                "needs_attention",
                "The candidate is active but its normal server startup is not proven",
            )
            return True
        validate_release(
            install.version(candidate),
            shape=install.install_shape,
            remove_bytecode_caches=True,
            access=install.access,
            verification=ActivationVerification(operation.candidate_manifest_sha256)
            if operation.candidate_manifest_sha256 is not None
            else None,
        )
        operation.transition(
            install, "completed", "Recovered the verified active application update"
        )
        return True
    if active == operation.previous_version:
        if install.owns_server and not _restore_previous_server(install, operation):
            return True
        operation.transition(
            install, "rolled_back", "Interrupted activation retained the previous version"
        )
        return True
    operation.transition(
        install,
        "needs_attention",
        "Interrupted activation requires inspection; versions and data have been preserved",
    )
    return True


def execute(install: Installation, operation: Operation) -> None:
    with ExitStack() as protected_files:
        hold_files = operation.restart and not operation.rollback
        verification = ActivationVerification(
            operation.candidate_manifest_sha256,
            protected_files=protected_files if hold_files else None,
        )
        _execute(install, operation, verification)


def _execute(
    install: Installation, operation: Operation, verification: ActivationVerification
) -> None:
    if operation.terminal:
        return
    from cli.application.operations import require_current_host

    # The predecessor tray can itself queue an ordinary update after activation.
    # Refuse before any data work: it cannot safely recover our richer records.
    require_current_host(install)
    if recover_interrupted(install, operation):
        return
    if operation.restart:
        arm_continuation(install, operation)
    if install.version().name != operation.previous_version:
        raise ApplicationError("The active installation changed after this update was requested")
    rollback_point: Operation | None = None
    if operation.rollback:
        from cli.application.rollback import require_rollback_target

        rollback_point = require_rollback_target(
            install, source=operation.rollback_source, restore_snapshot=operation.restore_snapshot
        )
    active_release = read_json(install.version() / "release.json", limit=32 * 1024**2)
    operation.previous_label = version_label(active_release)

    def progress(message: str, target: str | None = None) -> None:
        if target is not None:
            operation.target_label = target
        operation.transition(install, "preparing", message)

    progress("Checking for updates")
    if operation.package:
        package = Path(operation.package)
        installed = package.is_dir()
        # A prepared version (`update activate`) is already unpacked.
        progress(
            "Verifying the prepared version"
            if installed
            else "Unpacking and verifying the selected package"
        )
        candidate = stage_package(
            install,
            package,
            local=operation.local_package,
            release_version=operation.release_version,
            progress=progress,
            verification=verification if not operation.rollback else None,
        )
    else:
        prepared = (
            preparation.adopt(
                install,
                operation.reviewed_version_id,
                progress=progress,
                verification=verification,
            )
            if operation.release_version is None
            else None
        )
        if prepared is not None:
            candidate = prepared
        else:
            try:
                archive = download_release(
                    install,
                    operation.id,
                    progress=progress,
                    release_version=operation.release_version,
                    reviewed_version_id=operation.reviewed_version_id,
                )
            except ReleaseOfferChangedError as exc:
                from cli.application import availability

                availability.check(install)
                operation.error = str(exc)
                operation.transition(
                    install, "failed", "The offered release changed before installation"
                )
                return
            except OlderReleaseError as exc:
                # An expected refusal before anything changed, not a worker failure.
                operation.error = str(exc)
                operation.transition(
                    install, "failed", "The update channel offers no newer version; nothing changed"
                )
                return
            if archive is None:
                candidate = install.version().name
            else:
                progress("Unpacking and verifying the downloaded package")
                candidate = stage_package(
                    install,
                    archive,
                    local=False,
                    release_version=operation.release_version,
                    progress=progress,
                    verification=verification,
                )
    candidate_release = verification.release or read_json(
        install.version(candidate) / "release.json", limit=32 * 1024**2
    )
    if candidate != install.version().name:
        # Before dependencies, stopping, or a verification launch; prepared
        # updates re-enter here as well. Automatic recovery of a failed forward
        # update can still restart its original pre-feature baseline.
        require_access_compatible_release(candidate_release, install.access)
        if (
            operation.rollback
            or operation.release_version is not None
            or active_release.get("version_switch_protocol") is not None
        ):
            require_version_switch_release(candidate_release)
    from cli.application.dependencies import prepare_for_version

    progress("Checking Extension dependencies")
    prepare_for_version(install, candidate)
    operation.candidate_version = candidate
    operation.candidate_manifest_sha256 = verification.manifest_sha256
    operation.target_label = version_label(candidate_release)
    operation.save(install)
    if install.version().name == candidate:
        operation.transition(
            install, "completed", "vBot is already up to date; no restart was needed"
        )
        return
    if not operation.restart:
        operation.candidate_notes_expected = verification.notes_expected
        operation.transition(
            install, "prepared", "New version prepared; the active version has not changed"
        )
        return
    update_snapshot: UpdateSnapshot | None = None
    if install.owns_server:
        # A previously retained source may leave the installation after this
        # switch, and an older target may collect attachments at verification.
        # Settle earlier checkpoints while the current server is still running.
        if update_checkpoints.has_pending(install):
            progress("Verifying a saved recovery checkpoint")
        update_checkpoints.settle_before_switch(install)
        update_checkpoints.release_obsolete_claims(install, operation_locked=True)
        # One classification decides the server's part: only a running server is
        # stopped, and only a server that ran is started again.
        state = processes.server_state(install, version_id=operation.previous_version)
        if state == "foreign":
            raise ApplicationError(
                "The server target is occupied by a different application version or startup mode"
            )
        operation.server_was_running = state != "absent" or (
            rollback_point is not None
            and rollback_point.phase == "needs_attention"
            and rollback_point.server_was_running
        )
        operation.save(install)
        if state == "unresponsive" and not operation.rollback:
            # A server that does not answer may not honor a normal shutdown, and no
            # continuation can be armed through it: fail before anything changed,
            # leaving it running.
            keep_previous(
                install,
                operation,
                "the running server did not answer its health check, so the update left it "
                "running; try the update again once the server responds",
                restart=False,
            )
            return
        if state == "running" or (state == "unresponsive" and operation.rollback):
            # The update takes effect at once: a normal server shutdown, which
            # cancels active Runs and queued work instead of waiting for them.
            operation.transition(install, "stopping", "Stopping the current server")
            require_ok(processes.stop(install, initiator="update"))
        # Take the checkpoint offline, then check both claims and data changes
        # before using it to guard a candidate start or a selected data restore.
        operation.transition(install, "stopping", "Saving a recovery snapshot of the data")
        try:
            update_snapshot = take_update_snapshot(
                install,
                operation,
                deferred=(
                    state == "running"
                    and not operation.rollback
                    and operation.release_version is None
                    and update_checkpoints.supported(active_release)
                    and update_checkpoints.supported(candidate_release)
                ),
            )
        except ApplicationError as exc:
            keep_previous(install, operation, str(exc))
            return
    operation.transition(install, "activating", "Checking the prepared version before activation")
    if install.owns_server:
        fence = data_fence(install, update_snapshot)
        if fence is not None:
            keep_previous(install, operation, f"The new version was not started: {fence}")
            return
        if operation.restore_snapshot is not None:
            if update_snapshot is None:
                keep_previous(
                    install, operation, "The current data could not be saved for recovery"
                )
                return
            refusal = restore_selected(install, operation, update_snapshot)
            if refusal is not None:
                keep_previous(install, operation, refusal)
                return
        # No producer/user admission in verification mode. The candidate is the
        # only writer until it stops, so its failure may restore the snapshot.
        # Dispatch already detached this worker from vBot's lifetime Job. It
        # owns no Job itself, so server children outlive it without requesting
        # a second breakaway from an unrelated ambient Windows Job.
        try:
            from cli.application.session_compaction import (
                NORMAL_VERIFICATION_SECONDS,
                verification_timeout,
            )

            timeout = verification_timeout(install, candidate, operation)
            timing = {}
            if timeout > NORMAL_VERIFICATION_SECONDS:
                operation.transition(
                    install, "activating", "Compacting the Session database before verification"
                )
                timing["timeout"] = timeout
            require_ok(
                processes.start(
                    install, version_id=candidate, verification=True, breakaway=False, **timing
                )
            )
        except (ApplicationError, OSError) as exc:
            operation.error = str(exc)
            data_note = roll_back_data(install, operation, update_snapshot)
            if (
                rollback_point is not None
                and operation.restore_snapshot is None
                and rollback_point.data_snapshot is not None
            ):
                data_note += (
                    " Restoring the previous installation's saved data discards changes "
                    f"made after its snapshot. To approve this, run vbot rollback "
                    f"--restore-data {rollback_point.data_snapshot} --yes."
                )
            # Old code is not run against the data without a probe.
            _start_previous_server(install, operation, data_note, verification=True)
            require_ok(processes.stop(install, initiator="update"))
            if operation.server_was_running:
                _start_previous_server(install, operation, data_note, verification=False)
            operation.transition(
                install,
                "rolled_back",
                f"Candidate startup failed. {data_note} "
                "The previous version startup was verified and kept",
            )
            return
        else:
            # From here on the snapshot is stale: it is never restored automatically.
            require_ok(processes.stop(install, initiator="update"))
    install.activate(candidate)
    operation.transition(install, "verifying", "Verifying the active application version")
    if install.owns_server and operation.server_was_running:
        require_ok(processes.start(install, breakaway=False))
    validate_release(
        install.version(),
        shape=install.install_shape,
        remove_bytecode_caches=True,
        verification=verification if verification.release is not None else None,
    )
    message = (
        (
            f"Previous installation restored. Data restored from {operation.restore_snapshot}; "
            f"the prior current data is saved in {operation.data_snapshot}"
        )
        if operation.restore_snapshot is not None
        else "Previous installation restored; current data was kept"
        if operation.rollback
        else "Desktop client updated; an open Desktop restarts into the new version right away"
        if not install.owns_server
        else "Application update completed and startup verified"
        if operation.server_was_running
        else "Application update completed; server remains stopped"
    )
    if install.owns_server and not operation.rollback:
        from core.sessions._space_reclaim import last_update_compaction

        note = last_update_compaction(data_directory(install), operation.id)
        if note is not None:
            message = f"{message}. {note}"
    operation.transition(install, "completed", message)


def run(install: Installation, operation_id: str) -> None:
    with exclusive(install.root, "dispatch", timeout=5):
        operation = load_operation(install, operation_id)
        if operation.terminal:
            return
        current_pid = os.getpid()
        current_created = process_started(psutil.Process())
        if operation.worker_pid is not None and (
            operation.worker_pid != current_pid
            or operation.worker_created is None
            or abs(operation.worker_created - current_created) >= 0.001
        ):
            return
        operation.worker_pid = current_pid
        operation.worker_created = current_created
        operation.save(install)
    retired: list[Path] = []
    admitted = False
    try:
        # A channel preparation that is already running can finish before this
        # request adopts it. The operation lock also excludes lifecycle mutations.
        with (
            exclusive(install.root, "preparation", timeout=3600),
            exclusive(install.root, "operation", timeout=3600),
        ):
            # A prior worker can finish or publish a newer owner while this
            # process waits for the lifetime lock. Never replay the stale copy.
            operation = load_operation(install, operation_id)
            if operation.terminal or (
                operation.worker_pid != current_pid
                or operation.worker_created is None
                or abs(operation.worker_created - current_created) >= 0.001
            ):
                return
            admitted = True
            try:
                execute(install, operation)
            except preparation.PreparedCandidateError as exc:
                # A subsequent request can freshly download this candidate
                # once the unusable tree is out of the installation's inventory.
                retired, _ = retire(install, damaged_candidate=exc.version_id)
                raise
            if operation.phase == "completed":
                retired = retire_unneeded(install)
            if operation.terminal and operation.phase != "needs_attention":
                update_checkpoints.release_obsolete_claims(install, operation_locked=True)
    except Exception as exc:
        if not admitted:
            # No authoritative transaction was admitted; preserve its record.
            raise
        _LOGGER.exception("Application update failed (operation=%s)", operation.id)
        operation.error = str(exc)
        attention = operation.phase in {"stopping", "activating", "verifying"}
        operation.transition(
            install,
            "needs_attention" if attention else "failed",
            "Update did not complete; inspect the saved error and preserved versions",
        )
    if (
        admitted
        and install.owns_server
        and operation.phase in {"completed", "rolled_back", "failed", "needs_attention"}
        and operation.data_snapshot
    ):
        try:
            # Startup has settled and the terminal record is visible to callers.
            # This still uses the original version's database declarations.
            update_checkpoints.finish_after_worker(install, operation)
        except ApplicationError, DatabaseError, OSError, ValueError:
            _LOGGER.warning(
                "Deferred update checkpoint was kept for retry (operation=%s snapshot=%s)",
                operation.id,
                operation.data_snapshot,
                exc_info=True,
            )
    # Deleting takes a while and needs no lock: nothing can use a retired tree.
    remove_retired(install, retired)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Independent vBot update worker")
    parser.add_argument("--root", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--operation")
    action.add_argument("--prepare")
    action.add_argument("--finalize-checkpoint")
    args = parser.parse_args(argv)
    install = load_installation(args.root)
    from core.utils.logging import LogManager

    manager = LogManager(data_dir=install.root, enable_console=False)
    try:
        if args.operation is not None:
            run(install, args.operation)
        elif args.finalize_checkpoint is not None:
            update_checkpoints.run(install, args.finalize_checkpoint)
        else:
            preparation.run(install, args.prepare)
    finally:
        manager.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

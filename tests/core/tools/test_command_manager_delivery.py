"""Background command checkpoints, recovery and delivery."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psutil  # type: ignore[import-untyped]
import pytest

from core.database import write_bootstrap_marker
from core.permissions import PermissionBoundary
from core.runs import RunAdmissionBlockedError, RunExecutionOwner
from core.secrets.agent_secrets import AgentSecrets
from core.secrets.store import SecretStore
from core.sessions import ChatSessionManager, SessionAddress
from core.tools import _command_checkpoint as command_checkpoint_module
from core.tools import command_manager as command_manager_module
from core.tools._shell_results import not_run_problem
from core.tools.command_manager import (
    COMMAND_HEAD_CHARS,
    COMMAND_RECENT_LINES,
    COMMAND_RETENTION_SECONDS,
    COMMAND_TAIL_CHARS,
    SERVICE_POLL_SECONDS,
)
from core.utils.timestamps import parse_timestamp
from tests.core.permissions.command_check_support import restricted
from tests.core.tools.command_manager_helpers import (
    CHILD,
    GROUP,
    OTHER,
    OWNER,
    SERVER,
    Harness,
    command_harness,
    format_report,
    turns,
)
from tests.core.tools.command_manager_helpers import (
    command_manager_fixture as command_manager_fixture,
)
from tests.core.tools.terminal_manager_helpers import eventually


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        "running",
        "missing_log",
        "empty_checkpoint",
        "ended",
        "supervisor_error",
        "delivered",
        "withdrawn",
        "moved",
        "stop_after_restart",
        "ack_after_restart",
        "move_after_restart",
        "retry_after_restart",
        "closed_execution",
        "replaced_session",
        "expired",
        "moved_before_handoff",
        "owned_running",
        "owned_ended",
        "owned_delivered",
        "secret",
        "secret_delivered",
        "old_pid_hint",
        "old_pid_hint_delivered",
        "owned_secret",
        "not_run_once",
    ],
)
async def test_background_checkpoint_recovers_once_after_restart(
    tmp_path: Path,
    outcome: str,
) -> None:
    """A crash recovers an armed command and never repeats its persisted Note."""
    data = tmp_path / "sessions"
    write_bootstrap_marker(data)
    sessions = ChatSessionManager(data)
    sessions.create(OWNER.agent_id, OWNER.session_id, OWNER.project_id)
    generation_id = sessions.get(OWNER).generation_id
    assert generation_id is not None
    execution_owner = (
        RunExecutionOwner("ext", "closed-group", "participant", generation_id, "old-epoch")
        if outcome.startswith("owned_")
        else None
    )
    missing_logs = {"missing_log", "empty_checkpoint"}
    incomplete = outcome in missing_logs or outcome == "supervisor_error"
    running_outcomes = {"running", "moved", "owned_running", *missing_logs}
    expected_latest: dict[int, str] = {}
    restored_owner = OWNER
    powershell_error = {"ended": True, "delivered": False}.get(outcome)
    secret_output = outcome in {"secret", "secret_delivered", "owned_secret"}
    key = "ghp_" + "aB3dE5fG7hJ9kL2mN4pQ6rS8tU0vW1xY3zA5"
    try:
        async with command_harness(tmp_path, checkpoint_store=sessions) as harness:
            await harness.manager.wait_recovered()
            command_id, process = await harness.launch(
                execution_owner=execution_owner,
                not_run_codes={9101: "request_unreadable"},
                consumed_once_secrets=outcome == "not_run_once",
            )
            if outcome == "moved_before_handoff":
                restored_owner = SessionAddress(OWNER.project_id, "renamed-agent", OWNER.session_id)
                await sessions.move(OWNER, restored_owner)
            if outcome == "missing_log":
                process.write("saved line\n")
                await eventually(
                    lambda: harness.manager.latest_output(command_id, 1) == "saved line"
                )
            await harness.manager.to_background_durably(command_id, deliver=True)
            if secret_output:
                process.write(key + "\n")
            if outcome in running_outcomes:
                # Output after its last saved state reaches only the raw log.
                prefix = {
                    "running": "x" * (COMMAND_HEAD_CHARS + 1),
                    "missing_log": "uncheckpointed",
                    "empty_checkpoint": "uncheckpointed",
                    "moved": "\n".join(map(str, range(COMMAND_RECENT_LINES + 1))),
                    "owned_running": "first\n" + "x" * (COMMAND_TAIL_CHARS + 1),
                }[outcome]
                process.write(f"{prefix}\ncompiled 3 files\n")
                await turns()
                expected_latest = {
                    count: harness.manager.latest_output(command_id, count)
                    for count in (-1, 0, 1, COMMAND_RECENT_LINES + 10)
                }
            if outcome not in running_outcomes:
                process.powershell_error = powershell_error
                if outcome == "supervisor_error":
                    process._exit.set_exception(OSError("process wait failed"))
                else:
                    process.exit(9101 if outcome == "not_run_once" else 0)
                await harness.finish(command_id)
                await eventually(lambda: bool(harness.sink.submissions))
            if outcome in {"delivered", "owned_delivered", "secret_delivered"}:
                # The Session commit succeeded, but its acknowledgement did not
                # get back to the checkpoint before the server disappeared.
                body = harness.sink.bodies[0]
                if secret_output:
                    secrets = AgentSecrets(SecretStore(data), clock=lambda: datetime.now(UTC))
                    body = secrets.protect_output(OWNER, body + "\n" + key)
                await sessions.get(OWNER).add_note_async(body)
            elif outcome == "withdrawn":
                harness.manager.acknowledge(command_id)
            await harness.manager.flush()
            checkpoint = sessions.background_command_read()[0]["checkpoint"]
            if secret_output:
                # The harness formatter contains only status; retain an output
                # body like the shell's real formatter supplies to checkpoints.
                checkpoint["body"] = harness.sink.bodies[0] + "\n" + key
            if outcome.startswith("old_pid_hint"):
                checkpoint["body"] = (
                    f"The background command {command_id} (work) exited with code 0 "
                    "after 1 second.\n"
                    "Processes it started still run: server.exe (pid 42). Stop them with the shell "
                    "command Stop-Process -Id 42 when they are no longer needed.\n"
                    "Command output: (none)"
                )
                if outcome == "old_pid_hint_delivered":
                    await sessions.get(OWNER).add_note_async(checkpoint["body"])
            if outcome == "not_run_once":
                assert checkpoint.pop("one_time_secrets_spent") is True
                checkpoint["consumed_once_secrets"] = ["ONE_TIME"]  # Earlier checkpoint format.
                # Rebuild the delivery from durable metadata after restart.
                checkpoint["body"] = (
                    "One-time Secrets ONE_TIME were used up while preparing this launch."
                )
        # The harness closes fake processes; restore the exact durable crash
        # boundary rather than running an actual server/process crash.
        if outcome == "running":
            # The previous server's last write to the raw log, 2 minutes 5 seconds in.
            last_write = parse_timestamp(checkpoint["started_at"]).timestamp() + 125
            os.utime(checkpoint["log_path"], (last_write, last_write))
        if outcome in missing_logs:
            Path(checkpoint["log_path"]).unlink()
            saved = "saved line" if outcome == "missing_log" else ""
            expected_latest = {1: saved}
        if outcome == "expired":
            checkpoint.update(pending=False, retained_until=0)
        if outcome == "replaced_session":
            sessions.delete(OWNER)
            sessions.create(OWNER.agent_id, OWNER.session_id, OWNER.project_id)
        sessions.background_command_put(
            OWNER,
            command_id,
            "run-a",
            checkpoint,
            generation_id=generation_id,
        )
        if outcome == "moved":
            restored_owner = SessionAddress(OWNER.project_id, "renamed-agent", OWNER.session_id)
            await sessions.move(OWNER, restored_owner)
    finally:
        sessions.close()

    sessions = ChatSessionManager(data)
    secrets = AgentSecrets(SecretStore(data), clock=lambda: datetime.now(UTC))
    secrets.reload()
    try:
        async with command_harness(
            tmp_path, checkpoint_store=sessions, secrets=secrets
        ) as restored:
            if outcome in {"replaced_session", "expired"}:
                await restored.manager.wait_recovered()
                assert restored.manager.commands([OWNER]) == []
                assert sessions.background_command_read() == []
                return
            expected_delivery = (
                outcome
                not in {"delivered", "withdrawn", "secret_delivered", "old_pid_hint_delivered"}
                and execution_owner is None
            )
            submission_count = int(expected_delivery)
            if expected_delivery:
                await eventually(lambda: bool(restored.sink.submissions))
                assert restored.sink.submissions[0]["address"] == restored_owner
                if outcome == "running":
                    body = restored.sink.bodies[0]
                    assert "was stopped after at least 2 minutes 5 seconds: " in body
                    assert "compiled 3 files" in body
                if outcome in missing_logs:
                    body = restored.sink.bodies[0]
                    assert "may be missing" in body and "uncheckpointed" not in body
                    if outcome == "missing_log":
                        assert "saved line" in body
                if outcome == "old_pid_hint":
                    assert "Stop-Process" not in restored.sink.bodies[0]
                    assert command_id in restored.sink.bodies[0]
                if outcome == "not_run_once":
                    body = restored.sink.bodies[0]
                    assert "ONE_TIME" not in body and "provide them again before retrying" in body
                if outcome == "stop_after_restart":
                    assert await restored.manager.close_scope(restored_owner) == 0
                    assert restored.sink.futures[0].cancelled()
                elif outcome == "ack_after_restart":
                    restored.manager.acknowledge(command_id)
                    assert restored.sink.futures[0].cancelled()
                elif outcome == "closed_execution":
                    restored.sink.futures[0].set_exception(RunAdmissionBlockedError("closed"))
                else:
                    if outcome == "retry_after_restart":
                        restored.sink.futures[0].set_exception(OSError("delivery unavailable"))
                        await restored.advance(2)
                        await eventually(lambda: len(restored.sink.submissions) == 2)
                        assert restored.sink.submissions[0] == restored.sink.submissions[1]
                        submission_count = 2
                    if outcome == "move_after_restart":
                        target = SessionAddress(OWNER.project_id, "renamed-agent", OWNER.session_id)
                        await sessions.move(restored_owner, target)
                        assert await restored.manager.transfer_scope(restored_owner, target) == 1
                        restored_owner = target
                        await eventually(lambda: len(restored.sink.submissions) == 2)
                        assert restored.sink.futures[0].cancelled()
                        assert restored.sink.submissions[-1]["address"] == target
                        submission_count = 2
                    await sessions.get(restored_owner).add_note_async(restored.sink.bodies[-1])
                    restored.sink.futures[-1].set_result(None)
            await restored.manager.wait_recovered()
            assert len(restored.sink.submissions) == submission_count
            if execution_owner is not None:
                # The old group epoch must never enter TriggerService or start
                # another Run. Its one outcome stays in the original Session.
                notes = [
                    message
                    for message in sessions.get(restored_owner).load()
                    if message.role == "note"
                ]
                assert len(notes) == 1
                assert command_id in str(notes[0].content)
            report = restored.manager.report(command_id)
            assert report.output_incomplete == incomplete
            if outcome == "supervisor_error":
                assert report.stop_reason == "supervisor_error" and report.exit_code is None
            for count, expected in expected_latest.items():
                assert restored.manager.latest_output(command_id, count) == expected
            if secret_output:
                content = "\n".join(
                    str(message.content)
                    for message in sessions.get(restored_owner).load()
                    if message.role == "note"
                )
                assert "{{secret:GITHUB_TOKEN}}" in content and key not in content
                assert (
                    len(
                        [
                            message
                            for message in sessions.get(restored_owner).load()
                            if message.role == "note"
                        ]
                    )
                    == 1
                )
                assert report.log_path is not None and key.encode() in report.log_path.read_bytes()
                for path in data.glob("sessions.db*"):
                    assert key.encode() not in path.read_bytes()
            assert report.finished
            assert report.owner == restored_owner
            assert report.powershell_error is powershell_error
            assert report.status == (
                "stopped"
                if outcome in running_outcomes or outcome == "supervisor_error"
                else "failed"
                if outcome == "not_run_once"
                else "completed"
            )
            if outcome == "not_run_once":
                assert report.consumed_once_secrets
                problem = not_run_problem(report)
                assert problem is not None and problem[1] is False
                assert "ONE_TIME" not in problem[0] and "provide them again" in problem[0]
            assert restored.manager.busy_addresses() == set()
            assert restored.launcher.processes == []
            assert not sessions.background_command_read()[0]["checkpoint"]["pending"]
            retained_until = sessions.background_command_read()[0]["checkpoint"]["retained_until"]
        async with command_harness(tmp_path, checkpoint_store=sessions) as again:
            await again.manager.wait_recovered()
            assert again.sink.submissions == []
            assert again.manager.report(command_id).output_incomplete == incomplete
            if execution_owner is not None:
                assert (
                    len(
                        [
                            message
                            for message in sessions.get(restored_owner).load()
                            if message.role == "note"
                        ]
                    )
                    == 1
                )
            assert (
                sessions.background_command_read()[0]["checkpoint"]["retained_until"]
                == retained_until
            )
    finally:
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("rules", ["full_access", "restricted"])
async def test_a_delivery_formatted_after_restart_names_only_paths_its_session_may_read(
    tmp_path: Path, rules: str
) -> None:
    """The checkpoint keeps the boundary of the command's Session; recovery formats under it."""
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "helpers.py").touch()
    permissions = (
        restricted(tmp_path, deny=["Read(tools/**)"])
        if rules == "restricted"
        else PermissionBoundary.UNRESTRICTED
    )
    stored = permissions.to_ceiling_dict(source="agent")
    data = tmp_path / "sessions"
    write_bootstrap_marker(data)
    sessions = ChatSessionManager(data)
    sessions.create(OWNER.agent_id, OWNER.session_id, OWNER.project_id)
    generation_id = sessions.get(OWNER).generation_id
    assert generation_id is not None
    try:
        async with command_harness(tmp_path, checkpoint_store=sessions) as harness:
            await harness.manager.wait_recovered()
            command_id, process = await harness.launch(
                command="python -c 'import helpers'", permissions=permissions
            )
            await harness.manager.to_background_durably(command_id, deliver=True)
            process.write("ModuleNotFoundError: No module named 'helpers'\n")
            process.exit(1)
            await harness.finish(command_id)
            await harness.manager.flush()
            checkpoint = sessions.background_command_read()[0]["checkpoint"]
        assert checkpoint["permission_ceiling"] == stored
        # The previous server saved the end, but not the body of its delivery.
        checkpoint["body"] = None
        sessions.background_command_put(
            OWNER, command_id, "run-a", checkpoint, generation_id=generation_id
        )
    finally:
        sessions.close()

    sessions = ChatSessionManager(data)
    try:
        async with command_harness(tmp_path, checkpoint_store=sessions) as restored:
            await eventually(lambda: bool(restored.sink.submissions))
            body = restored.sink.bodies[0]
            assert "Hint: Python cannot import 'helpers'" in body
            # The rules refuse reading tools/, so the hint does not name the module there.
            assert ("tools/helpers.py" in body) is (rules == "full_access")
            restored.sink.futures[0].set_result(None)
            await restored.manager.wait_recovered()
            saved = sessions.background_command_read()[0]["checkpoint"]
            assert not saved["pending"]
            assert saved["permission_ceiling"] == stored
    finally:
        sessions.close()


@pytest.mark.asyncio
async def test_new_command_ids_skip_checkpoints_still_recovering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "sessions"
    write_bootstrap_marker(data)
    sessions = ChatSessionManager(data)
    sessions.create(OWNER.agent_id, OWNER.session_id, OWNER.project_id)
    try:
        async with command_harness(tmp_path, checkpoint_store=sessions) as previous:
            retained_id, process = await previous.launch(command="old command")
            await previous.manager.to_background_durably(retained_id, deliver=False)
            process.exit(0)
            await previous.finish(retained_id)

        reading, release = asyncio.Event(), asyncio.Event()
        read_unfinished_log = command_checkpoint_module._read_unfinished_log

        async def delayed_read(*args: Any) -> Any:
            reading.set()
            await release.wait()
            return await read_unfinished_log(*args)

        new_id = command_manager_module.new_id

        def colliding_id(prefix: str, *, claim: Callable[[str], bool]) -> str:
            return retained_id if claim(retained_id) else new_id(prefix, claim=claim)

        monkeypatch.setattr(command_checkpoint_module, "_read_unfinished_log", delayed_read)
        monkeypatch.setattr(command_manager_module, "new_id", colliding_id)
        async with command_harness(tmp_path, checkpoint_store=sessions) as restored:
            try:
                await reading.wait()
                new_command, _ = await restored.launch(command="new command")
                assert new_command != retained_id
            finally:
                release.set()
            await restored.manager.wait_recovered()
            assert restored.manager.report(retained_id).command == "old command"
            assert restored.manager.report(new_command).command == "new command"
    finally:
        sessions.close()


@pytest.mark.asyncio
async def test_recovered_commands_expire_together_while_a_listener_reads_reports(
    tmp_path: Path,
) -> None:
    data = tmp_path / "sessions"
    write_bootstrap_marker(data)
    sessions = ChatSessionManager(data)
    sessions.create(OWNER.agent_id, OWNER.session_id, OWNER.project_id)
    try:
        async with command_harness(tmp_path, checkpoint_store=sessions) as previous:
            for _ in range(2):
                command_id, process = await previous.launch()
                await previous.manager.to_background_durably(command_id, deliver=False)
                process.exit(0)
                await previous.finish(command_id)

        async with command_harness(tmp_path, checkpoint_store=sessions) as restored:
            manager = restored.manager
            await manager.wait_recovered()
            assert len(manager.commands([OWNER])) == 2
            listed: list[int] = []
            manager.add_changed_callback(lambda _id: listed.append(len(manager.commands([OWNER]))))
            restored.clock.now += COMMAND_RETENTION_SECONDS

            assert manager.commands([OWNER]) == []

            assert listed == [0, 0]
            await manager.flush()
            assert sessions.background_command_read() == []
    finally:
        sessions.close()


@pytest.mark.asyncio
async def test_a_failed_checkpoint_cannot_be_hidden_by_another_commands_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = tmp_path / "sessions"
    write_bootstrap_marker(data)
    sessions = ChatSessionManager(data)
    sessions.create(OWNER.agent_id, OWNER.session_id, OWNER.project_id)
    put = sessions.background_command_put
    fail: set[str] = set()

    def save(
        address: SessionAddress,
        command_id: str,
        origin_run_id: str,
        checkpoint: dict[str, object],
        *,
        generation_id: str,
    ) -> None:
        if command_id in fail:
            raise OSError("checkpoint disk unavailable")
        put(address, command_id, origin_run_id, checkpoint, generation_id=generation_id)

    monkeypatch.setattr(sessions, "background_command_put", save)
    try:
        async with command_harness(tmp_path, checkpoint_store=sessions) as harness:
            await harness.manager.wait_recovered()
            first, process = await harness.launch()
            second, other_process = await harness.launch()
            fail.add(first)
            harness.manager.to_background(first, deliver=True)
            await harness.manager.to_background_durably(second, deliver=True)
            other_process.exit(0)
            process.exit(0)
            owed = await harness.finish(first)
            report = await harness.finish(second)
            await eventually(lambda: bool(harness.sink.bodies))
            assert harness.sink.bodies == [format_report(report)]
            with pytest.raises(OSError, match="checkpoint disk unavailable"):
                await harness.manager.flush()
            assert [row["command_id"] for row in sessions.background_command_read()] == [second]
            assert await harness.manager.close_scope(OTHER) == 0
            await harness.manager.close_execution_group(
                GROUP.extension, GROUP.group_id, GROUP.epoch
            )
            fail.clear()
            await harness.advance(2)
            await eventually(lambda: len(harness.sink.submissions) == 2)
            assert harness.sink.bodies == [format_report(report), format_report(owed)]
            assert {row["command_id"] for row in sessions.background_command_read()} == {
                first,
                second,
            }
    finally:
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["submit", "delivery", "already_saved", "withdraw", "closed"])
async def test_background_delivery_retries_only_while_owed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    data = tmp_path / "sessions"
    write_bootstrap_marker(data)
    sessions = ChatSessionManager(data)
    sessions.create(OWNER.agent_id, OWNER.session_id, OWNER.project_id)
    try:
        async with command_harness(tmp_path, checkpoint_store=sessions) as harness:
            submit = harness.sink.submit_completion
            attempted = asyncio.Event()

            def fail_first_submit(address: SessionAddress, **kwargs: Any) -> Awaitable[None]:
                if not attempted.is_set():
                    attempted.set()
                    raise OSError("submission unavailable")
                return submit(address, **kwargs)

            if failure == "submit":
                monkeypatch.setattr(harness.sink, "submit_completion", fail_first_submit)
            command_id, process = await harness.launch()
            await harness.manager.to_background_durably(command_id, deliver=True)
            process.exit(0)
            report = await harness.finish(command_id)
            if failure == "submit":
                await attempted.wait()
            else:
                await eventually(lambda: bool(harness.sink.futures))
                if failure == "already_saved":
                    await sessions.get(OWNER).add_note_async(harness.sink.bodies[0])
                error = (
                    RunAdmissionBlockedError("closed")
                    if failure == "closed"
                    else OSError("ack unavailable")
                )
                harness.sink.futures[0].set_exception(error)
            if failure != "closed":
                await eventually(lambda: harness.manager.pending_wakes(OWNER) == 1)
            if failure == "withdraw":
                harness.manager.acknowledge(command_id)
            await harness.advance(2)
            if failure in {"submit", "delivery"}:
                count = 1 if failure == "submit" else 2
                await eventually(lambda: len(harness.sink.submissions) == count)
                assert harness.sink.submissions[0] == harness.sink.submissions[-1]
                assert harness.sink.submissions[-1]["notice_id"] == f"command:{command_id}"
                assert (
                    harness.sink.submissions[-1]["expected_session_generation_id"]
                    == sessions.get(OWNER).generation_id
                )
                assert harness.sink.bodies[-1] == format_report(report)
                harness.sink.futures[-1].set_result(None)
            else:
                assert len(harness.sink.submissions) == 1
            await eventually(
                lambda: not sessions.background_command_read()[0]["checkpoint"]["pending"]
            )
            assert len(harness.launcher.processes) == 1
    finally:
        sessions.close()


@pytest.mark.asyncio
async def test_a_background_result_is_delivered_once_when_the_command_ends(
    harness: Harness,
) -> None:
    command_id, process = await harness.launch(owner=CHILD)
    assert harness.manager.status(command_id) is None
    assert harness.manager.commands([OWNER, CHILD]) == []
    assert not harness.manager.has_unfinished_background()
    # What Session activity counts at each change: the result wakes CHILD until
    # the sink holds it, without a gap between the end and the handover.
    wakes: list[int] = []
    harness.manager.add_changed_callback(
        lambda _command_id: wakes.append(harness.manager.pending_wakes(CHILD))
    )

    moved = harness.manager.to_background(command_id, deliver=True)

    # Reported at once: the server publishes `running` before the shell call's
    # result that hands the command off.
    assert harness.changes == [command_id]
    assert (moved.ended, moved.background) == (False, True)
    assert harness.manager.status(command_id) == "running"
    assert [row.owner for row in harness.manager.commands([OWNER, CHILD])] == [CHILD]
    assert harness.manager.commands([OWNER]) == []
    assert harness.manager.has_unfinished_background(besides=OWNER)
    assert not harness.manager.has_unfinished_background(besides=CHILD)
    process.exit(0, leftovers=[SERVER])
    await harness.advance(3.25)
    # Ended, but a process it started still runs.
    assert harness.manager.has_unfinished_background()
    process.end_leftovers()
    report = await harness.finish(command_id)
    assert not harness.manager.has_unfinished_background()

    assert harness.sink.submissions == [
        {
            "address": CHILD,
            "notice_id": f"command:{command_id}",
            "origin_run_id": "run-a",
            "body": format_report(report),
            "execution_owner": None,
            "wake": True,
            "expected_session_generation_id": None,
            "filter_body": None,
        }
    ]
    # Moved to the background, ended, handed to the sink, finished.
    assert harness.changes == [command_id] * 4
    assert wakes == [1, 1, 0, 0]
    # A foreground command never delivers and raises no change events.
    foreground_id, foreground = await harness.launch()
    foreground.exit(0)
    await harness.finish(foreground_id)
    assert len(harness.sink.submissions) == 1 and foreground_id not in harness.changes


class _Sockets:
    """The processes listening on a TCP port, as the service detection reads them."""

    def __init__(self) -> None:
        self.listening: set[int] = set()
        self.denied = False
        self.reads = 0

    def __call__(self) -> frozenset[int]:
        self.reads += 1
        if self.denied:
            raise psutil.AccessDenied()
        return frozenset(self.listening)


@pytest.mark.asyncio
async def test_a_command_serving_on_a_tcp_port_stops_counting_as_a_pending_wake(
    tmp_path: Path,
) -> None:
    sockets = _Sockets()
    async with command_harness(tmp_path, read_listening=sockets) as harness:
        manager = harness.manager
        server_id, server = await harness.launch(command="serve")
        watcher_id, watcher = await harness.launch(command="watch")
        for command_id in (server_id, watcher_id):
            manager.to_background(command_id, deliver=True)
        # A process the server's shell started listens on a port.
        server.tree.running.append(SERVER)
        sockets.listening.add(SERVER.pid)
        # Sockets the platform keeps private detect nothing.
        sockets.denied = True
        await harness.advance(SERVICE_POLL_SECONDS)
        assert (sockets.reads, manager.pending_wakes(OWNER)) == (1, 2)

        sockets.denied = False
        harness.changes.clear()
        await harness.advance(SERVICE_POLL_SECONDS)
        # The server is a service; the watcher without a port still counts.
        assert manager.pending_wakes(OWNER) == 1
        assert harness.changes == [server_id]
        # Goals keep counting every command whose result is armed.
        assert manager.has_pending_delivery(OWNER)
        # The classification is sticky.
        sockets.listening.clear()
        await harness.advance(SERVICE_POLL_SECONDS)
        assert manager.pending_wakes(OWNER) == 1

        watcher.exit(0)
        await harness.finish(watcher_id)
        assert manager.pending_wakes(OWNER) == 0
        # Nothing is polled while no command it could find runs.
        reads = sockets.reads
        await harness.advance(3 * SERVICE_POLL_SECONDS, step=1.0)
        assert sockets.reads == reads


@pytest.mark.asyncio
async def test_a_command_that_ended_before_moving_to_the_background_delivers_nothing(
    harness: Harness,
) -> None:
    command_id, process = await harness.launch()
    process.exit(0)
    await harness.manager.wait(command_id, seconds=None)

    report = harness.manager.to_background(command_id, deliver=True)

    assert report.ended
    assert harness.sink.submissions == []


@pytest.mark.asyncio
async def test_scope_close_withdraws_results_not_yet_handed_over(harness: Harness) -> None:
    running_id, _running = await harness.launch()
    ended_id, ended = await harness.launch()
    for command_id in (running_id, ended_id):
        harness.manager.to_background(command_id, deliver=True)
    ended.exit(0)
    await harness.finish(ended_id)
    assert len(harness.sink.submissions) == 1

    assert await harness.manager.close_scope(OWNER) == 1

    assert harness.manager.report(running_id).stop_reason == "scope"
    assert len(harness.sink.submissions) == 1
    assert harness.sink.cancellations == [f"command:{ended_id}"]


@pytest.mark.asyncio
async def test_acknowledging_a_shown_end_withdraws_a_result_not_yet_handed_over(
    harness: Harness,
) -> None:
    pending_id, pending = await harness.launch()
    handed_id, handed = await harness.launch()
    claimed_id, claimed = await harness.launch()
    for command_id in (pending_id, handed_id, claimed_id):
        harness.manager.to_background(command_id, deliver=True)
    # Before the end there is nothing to acknowledge.
    harness.manager.acknowledge(pending_id)
    for process in (pending, handed, claimed):
        process.exit(0)
    for command_id in (pending_id, handed_id, claimed_id):
        await harness.finish(command_id)
    deliveries = {
        submission["notice_id"]: future
        for submission, future in zip(harness.sink.submissions, harness.sink.futures, strict=True)
    }
    deliveries[f"command:{handed_id}"].set_result(None)
    # A delivery is building the message that carries this result.
    harness.sink.claimed.add(f"command:{claimed_id}")
    await turns()

    for command_id in (pending_id, handed_id, claimed_id, "cmd_unknown"):
        harness.manager.acknowledge(command_id)

    assert len(harness.sink.submissions) == 3
    assert harness.sink.cancellations == [f"command:{pending_id}", f"command:{claimed_id}"]
    await turns()
    assert deliveries[f"command:{pending_id}"].cancelled()
    # The claimed result is delivered once, as submitted.
    assert not deliveries[f"command:{claimed_id}"].done()


@pytest.mark.asyncio
@pytest.mark.parametrize("before_submit", [False, True])
async def test_transferred_commands_deliver_to_their_new_session(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, before_submit: bool
) -> None:
    command_id, process = await harness.launch()
    flushing = asyncio.Event()
    flushed = asyncio.Event()
    if before_submit:
        flush = harness.manager._services.flush

        async def paused_flush(command_id: str) -> None:
            flushing.set()
            await flushed.wait()
            await flush(command_id)

        monkeypatch.setattr(
            harness.manager, "_services", replace(harness.manager._services, flush=paused_flush)
        )
    submitted_id, submitted = await harness.launch()
    for background_id in (command_id, submitted_id):
        harness.manager.to_background(background_id, deliver=True)
    # Its result went to the old Session and is not delivered yet.
    submitted.exit(0)
    await harness.finish(submitted_id)
    if before_submit:
        await flushing.wait()
        assert harness.sink.submissions == []

    assert await harness.manager.transfer_scope(OWNER, OTHER) == 2
    flushed.set()
    await eventually(lambda: len(harness.sink.submissions) == (1 if before_submit else 2))
    # A durable status result in the moved Session withdraws its exact pending
    # receipt, including when submission started only after the Session moved.
    harness.manager.acknowledge(submitted_id)
    await turns()
    assert all(future.cancelled() for future in harness.sink.futures)
    identity = SessionAddress(None, "agent-old", "session-i")
    identity_id, identity_process = await harness.launch(owner=identity)
    assert await harness.manager.transfer_agent_scope("agent-old", "agent-new") == 1
    process.exit(0)
    identity_process.exit(0)
    await harness.finish(command_id)
    await harness.finish(identity_id)

    assert [(s["notice_id"], s["address"]) for s in harness.sink.submissions] == [
        *([] if before_submit else [(f"command:{submitted_id}", OWNER)]),
        (f"command:{submitted_id}", OTHER),
        (f"command:{command_id}", OTHER),
    ]
    assert harness.sink.futures[0].cancelled()
    if not before_submit:
        assert harness.sink.submissions[0]["body"] == harness.sink.submissions[1]["body"]
    assert harness.manager.report(identity_id).owner == SessionAddress(
        None, "agent-new", "session-i"
    )

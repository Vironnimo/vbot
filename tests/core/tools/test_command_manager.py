"""Command completion, stopping, capacity and lifecycle using fake processes."""

from __future__ import annotations

import asyncio
import errno
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from core.permissions import PermissionBoundary
from core.runs import RunExecutionOwner
from core.sessions import SessionAddress
from core.tools import _command_output as command_output_module
from core.tools import command_manager as command_manager_module
from core.tools._command_record import CommandRecord
from core.tools._interpreter_host import InterpreterHost
from core.tools._shell_results import format_command_delivery
from core.tools.command_manager import (
    COMMAND_RETENTION_SECONDS,
    CommandCapacityError,
    CommandManager,
    CommandManagerError,
    CommandNotFoundError,
    CommandNotStartedError,
    CommandReport,
    CommandStopError,
)
from core.tools.process_tree import (
    KillNotConfirmedError,
    ProgramExit,
    RunningProcess,
)
from tests.core.tools.command_manager_helpers import (
    CHILD,
    GROUP,
    OTHER,
    OWNER,
    SERVER,
    FakeProcess,
    FakeTree,
    Harness,
    command_harness,
    format_report,
    run_inline,
    turns,
)
from tests.core.tools.command_manager_helpers import (
    command_manager_fixture as command_manager_fixture,
)

CONSOLE_HOST = RunningProcess(5002, "conhost.exe")
WORKER = RunningProcess(5003, "worker.exe")
TELEMETRY = RunningProcess(5004, "vctip.exe", helper=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("telemetry", [False, True], ids=["ordinary", "with-telemetry"])
async def test_quiet_leftovers_end_the_command_and_stay_tied_to_it(
    harness: Harness, telemetry: bool
) -> None:
    command_id, process = await harness.launch()
    assert harness.manager.busy_addresses() == {OWNER}
    process.write("server started\n")
    helpers = [TELEMETRY] if telemetry else []
    process.exit(0, leftovers=[SERVER, WORKER, CONSOLE_HOST, *helpers])

    # The output is drained for a second, then the leftovers must stay quiet for two.
    await harness.advance(2.5)
    assert not harness.manager.report(command_id).ended
    await harness.advance(1.0)
    report = harness.manager.report(command_id)

    assert (report.ended, report.finished, report.status) == (True, False, "completed")
    assert harness.manager.busy_addresses() == {OWNER}
    # The console host of a windowless console is no work of the command.
    assert report.still_running == (SERVER, WORKER, *helpers)
    assert process.tree.terminations == 0
    # Listed as the shell lists a command that ended with processes still running.
    harness.manager.to_background(command_id, deliver=False)
    harness.changes.clear()
    # What still runs stays current, and listeners hear when a process ended.
    process.tree.running.remove(WORKER)
    await harness.advance(1.0)
    assert harness.manager.report(command_id).still_running == (SERVER, *helpers)
    assert harness.changes == [command_id]
    # A remaining server may start another child after the call ended.
    helper = RunningProcess(30_003, "helper")
    process.tree.running.append(helper)
    harness.changes.clear()
    await harness.advance(1.0)
    assert harness.manager.report(command_id).still_running == (SERVER, *helpers, helper)
    assert harness.changes == [command_id]
    if telemetry:
        # Only the incidental telemetry remains: vBot cleans it up, leaving the
        # original successful outcome intact after the server and worker ended.
        process.tree.running.remove(SERVER)
        process.tree.running.remove(helper)
    else:
        process.end_leftovers()
    report = await harness.finish(command_id)
    assert (report.finished, report.still_running) == (True, ())
    assert harness.manager.busy_addresses() == set()
    assert process.tree.terminations == int(telemetry)


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [0, 101], ids=["success", "failure"])
async def test_incidental_helpers_are_cleaned_up_without_changing_the_outcome(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    command_id, process = await harness.launch()
    harness.manager.to_background(command_id, deliver=True)
    process.tree.running.append(TELEMETRY)
    await harness.advance(3.0)
    assert process.tree.terminations == 0  # The shell is still working.
    if exit_code:
        process.tree.exits.append(ProgramExit("cargo.exe", exit_code))
    terminate = process.tree.terminate

    def cleanup() -> None:
        # Job notifications can record the cleanup's own non-zero exits before
        # terminate returns; these are not failures of the original command.
        process.tree.exits.append(ProgramExit("vctip.exe", 1))
        terminate()

    monkeypatch.setattr(process.tree, "terminate", cleanup)
    process.exit(exit_code, leftovers=[TELEMETRY, CONSOLE_HOST])
    report = await harness.finish(command_id)
    assert (report.ended, report.finished, report.exit_code, report.stop_reason) == (
        True,
        True,
        exit_code,
        None,
    )
    assert report.status == ("failed" if exit_code else "completed")
    assert report.still_running == ()
    assert report.failed_programs == (("cargo.exe exited with code 101",) if exit_code else ())
    assert process.tree.terminations == 1
    assert process.tree.running == []
    assert harness.manager.busy_addresses() == set()
    assert len(harness.sink.bodies) == 1
    assert harness.sink.bodies[0] == format_report(report)


@pytest.mark.asyncio
@pytest.mark.parametrize("kill_sent", [False, True], ids=["refused", "unconfirmed"])
async def test_helpers_that_cannot_be_cleaned_up_stay_visible_and_stoppable(
    harness: Harness, kill_sent: bool
) -> None:
    command_id, process = await harness.launch()
    process.tree.terminate_error = (
        KillNotConfirmedError("survived") if kill_sent else OSError("refused")
    )
    process.exit(101, leftovers=[TELEMETRY])
    await harness.advance(2.0)
    report = harness.manager.to_background(command_id, deliver=False)
    assert (report.ended, report.finished, report.status, report.exit_code) == (
        True,
        False,
        "failed",
        101,
    )
    assert report.still_running == (TELEMETRY,)
    assert harness.manager.commands([OWNER])[0].still_running == (TELEMETRY,)
    await harness.advance(3.0)
    assert process.tree.terminations == 1  # No repeated automatic kills.
    process.tree.terminate_error = None
    report = await harness.manager.stop(command_id, "user")
    assert (report.finished, report.status, report.exit_code) == (True, "failed", 101)
    assert report.still_running == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("activity", ["output", "cpu", "new-process"])
async def test_working_leftovers_hold_the_end(harness: Harness, activity: str) -> None:
    command_id, process = await harness.launch()
    process.exit(0, leftovers=[SERVER])

    for _second in range(6):
        if activity == "output":
            process.write("working\n")
        elif activity == "cpu":
            process.tree.cpu_seconds += 0.5
        else:
            process.tree.started += 1
        await harness.advance(1.0)
        assert not harness.manager.report(command_id).ended

    await harness.advance(3.25)
    assert harness.manager.report(command_id).ended


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["tree-exited", "quiet-server", "supervisor-failure", "kill-refused"]
)
async def test_completion_includes_output_still_being_processed(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    feed = command_output_module.CommandOutput.feed

    async def slow_feed(output: command_output_module.CommandOutput, data: bytes) -> None:
        entered.set()
        await release.wait()
        await feed(output, data)

    monkeypatch.setattr(command_output_module.CommandOutput, "feed", slow_feed)
    supervision_failed = outcome in {"supervisor-failure", "kill-refused"}
    if supervision_failed:
        tree_facts = CommandRecord._tree_facts

        async def fail_after_exit(record: CommandRecord):
            if record.report().exit_code is not None:
                raise RuntimeError("supervision failed after the shell exited")
            return await tree_facts(record)

        monkeypatch.setattr(CommandRecord, "_tree_facts", fail_after_exit)
    command_id, process = await harness.launch(
        formatter=lambda report: format_command_delivery(
            report, permissions=PermissionBoundary.UNRESTRICTED
        )
    )
    harness.manager.to_background(command_id, deliver=True)
    if outcome == "kill-refused":
        process.tree.terminate_error = PermissionError("refused")
    process.write("first\n")
    await entered.wait()
    process.write("final diagnosis")
    process.exit(0, leftovers=[] if outcome == "tree-exited" else [SERVER])
    try:
        await harness.advance(5)
        assert not harness.manager.report(command_id).ended
        assert not harness.sink.bodies
    finally:
        release.set()
    if outcome == "kill-refused":
        assert not process.released and process.tree.terminations == 1
        process.tree.terminate_error = None
        await harness.manager.stop(command_id, "user")
    await harness.advance(4)
    (body,) = harness.sink.bodies
    assert "first\nfinal diagnosis" in body
    if outcome == "quiet-server":
        assert harness.manager.report(command_id).still_running == (SERVER,)
        process.end_leftovers()
    report = await harness.finish(command_id)
    assert report.output_incomplete == supervision_failed
    if supervision_failed:
        assert (report.status, report.stop_reason, report.exit_code) == (
            "stopped",
            "supervisor_error",
            None,
        )
        assert "may be incomplete" in body
    assert report.log_path is not None and report.log_path.read_bytes() == b"first\nfinal diagnosis"


@pytest.mark.asyncio
@pytest.mark.parametrize("disk_full", [False, True])
async def test_untracked_pipe_writer_cannot_delay_completion_or_stop(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, disk_full: bool
) -> None:
    if disk_full:
        monkeypatch.setattr(
            command_output_module, "_write_all", lambda *_: (0, OSError(errno.ENOSPC, "full"))
        )
    command_id, process = await harness.launch(
        formatter=lambda report: format_command_delivery(
            report, permissions=PermissionBoundary.UNRESTRICTED
        )
    )
    harness.manager.to_background(command_id, deliver=True)
    # The shell exited. Only a writer outside its tracked tree holds the pipe.
    process.exit(0, leftovers=[SERVER])
    process.tree.running.clear()
    for _ in range(6):
        process.write("late output\n")
        await harness.advance(0.25)
    stop = asyncio.create_task(harness.manager.stop(command_id, "user"))
    for _ in range(8):
        process.write("late output\n")
        await harness.advance(0.25)
    assert stop.done()
    report = await stop
    assert report.finished and report.output_incomplete and report.stop_reason is None
    assert process.tree.terminations == 0
    (body,) = harness.sink.bodies
    assert "late output" in body and "may be incomplete" in body
    assert ("disk is full" in body) is disk_full
    assert "complete raw output" not in body


@pytest.mark.asyncio
async def test_a_failed_output_reader_releases_the_pipe_while_the_command_runs(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken_read(process: FakeProcess) -> bytes:
        raise OSError("unreadable pipe")

    monkeypatch.setattr(FakeProcess, "read", broken_read)
    command_id, process = await harness.launch()
    await turns()
    assert not process.close_output()  # Already closed by the reader.
    assert not harness.manager.report(command_id).ended
    process.exit(7)
    report = await harness.finish(command_id)
    assert report.output_incomplete and report.exit_code == 7


@pytest.mark.asyncio
async def test_processes_that_cannot_be_inspected_at_the_exit_keep_the_command_running(
    harness: Harness,
) -> None:
    command_id, process = await harness.launch()
    process.tree.facts_error = OSError("access denied")
    process.exit(0, leftovers=[SERVER])

    # They may still run: the command neither ends nor drops them.
    await harness.advance(5.0)
    assert harness.manager.report(command_id).status == "running"
    process.tree.facts_error = None
    await harness.advance(3.25)
    report = harness.manager.report(command_id)
    assert (report.ended, report.still_running) == (True, (SERVER,))


async def _close_session(manager: CommandManager) -> object:
    return await manager.close_scope(OWNER)


async def _close_agent(manager: CommandManager) -> object:
    return await manager.close_agent_scope("agent-a", "project-a")


async def _close_project(manager: CommandManager) -> object:
    return await manager.close_project_scope("project-a")


async def _close_group(manager: CommandManager) -> object:
    await manager.close_execution_group("ext", "group-1", "epoch-1")
    return None


# Commands a scope close must leave running: (Session, execution owner).
_SESSION_BYSTANDERS = [(SessionAddress("project-a", "agent-a", "session-c"), None)]


_PROJECT_BYSTANDERS = [
    (SessionAddress("project-b", "agent-a", "session-a"), None),
    (SessionAddress(None, "agent-a", "session-a"), None),
]


_AGENT_BYSTANDERS = [*_PROJECT_BYSTANDERS, (OTHER, None)]


_GROUP_BYSTANDERS = [
    (OWNER, RunExecutionOwner("ext", "group-2", "participant", "generation", "epoch-1")),
    (OWNER, RunExecutionOwner("ext", "group-1", "participant", "generation", "epoch-2")),
    (OWNER, None),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop", "reason", "background", "delivered", "bystanders"),
    [
        (lambda m, c: m.stop(c, "agent"), "agent", True, False, []),
        (lambda m, c: m.stop(c, "parent"), "parent", True, True, []),
        (lambda m, c: m.stop(c, "user"), "user", True, True, []),
        (lambda m, c: m.cancel_run("run-a"), "run_cancelled", False, False, []),
        (lambda m, c: _close_session(m), "scope", True, False, _SESSION_BYSTANDERS),
        (lambda m, c: _close_agent(m), "scope", True, False, _AGENT_BYSTANDERS),
        (lambda m, c: _close_project(m), "scope", True, False, _PROJECT_BYSTANDERS),
        (lambda m, c: _close_group(m), "scope", True, False, _GROUP_BYSTANDERS),
    ],
    ids=[
        "agent",
        "parent",
        "user",
        "run-cancelled",
        "session-scope",
        "agent-scope",
        "project-scope",
        "execution-group",
    ],
)
async def test_each_stop_kills_the_whole_tree_and_records_its_reason(
    tmp_path: Path,
    stop: Callable[[CommandManager, str], Awaitable[object]],
    reason: str,
    background: bool,
    delivered: bool,
    bystanders: list[tuple[SessionAddress, RunExecutionOwner | None]],
) -> None:
    async with command_harness(tmp_path, max_live=8) as harness:
        command_id, process = await harness.launch(execution_owner=GROUP)
        if background:
            harness.manager.to_background(command_id, deliver=True)
        others = [
            await harness.launch(owner=owner, execution_owner=execution_owner)
            for owner, execution_owner in bystanders
        ]
        for other_id, _other in others:
            harness.manager.to_background(other_id, deliver=True)
        assert harness.manager.has_execution_work(GROUP)

        stopped = await stop(harness.manager, command_id)
        report = await harness.finish(command_id)

        assert (report.status, report.stop_reason) == ("stopped", reason)
        assert process.tree.terminations == 1 and process.tree.closed
        assert not harness.manager.has_execution_work(GROUP)
        assert harness.sink.bodies == ([format_report(report)] if delivered else [])
        # A scope close stops only its own commands, and counts only them.
        if reason == "scope" and stopped is not None:
            assert stopped == 1
        for other_id, other in others:
            assert harness.manager.report(other_id).status == "running"
            assert other.tree.terminations == 0


@pytest.mark.asyncio
async def test_the_first_stop_wins_and_fixes_the_outcome(harness: Harness) -> None:
    command_id, process = await harness.launch()
    process.tree.exits.append(ProgramExit("git.exe", 128))

    def kill_with_a_failing_child() -> None:
        # A child that fails because of the kill is no failure of the command.
        process.tree.exits.append(ProgramExit("node.exe", 1))
        FakeTree.terminate(process.tree)

    process.tree.terminate = kill_with_a_failing_child  # type: ignore[method-assign]

    first, second = await asyncio.gather(
        harness.manager.stop(command_id, "user"), harness.manager.stop(command_id, "shutdown")
    )

    assert first.stop_reason == second.stop_reason == "user"
    assert first.failed_programs == ("git.exe exited with code 128",)
    assert process.tree.terminations == 1
    # A stop after the end changes nothing.
    ended_id, ended = await harness.launch()
    ended.exit(0)
    await harness.finish(ended_id)
    report = await harness.manager.stop(ended_id, "user")
    assert (report.status, report.stop_reason, ended.tree.terminations) == ("completed", None, 0)


@pytest.mark.asyncio
async def test_a_stop_after_the_end_kills_the_leftovers_and_keeps_the_outcome(
    tmp_path: Path,
) -> None:
    async def run_blocking(function: Callable[..., object], /, *args: object) -> object:
        if getattr(function, "__func__", None) is FakeTree.terminate:
            # The server fails because of the kill, and a poll of the
            # leftovers sees that before the kill is confirmed.
            process.tree.exits.append(ProgramExit("server.exe", 1))
            await harness.advance(1.0)
        return function(*args)

    async with command_harness(tmp_path, run_blocking=run_blocking) as harness:
        command_id, process = await harness.launch()
        harness.manager.to_background(command_id, deliver=True)
        process.exit(3, leftovers=[SERVER])
        await harness.advance(3.25)
        assert harness.sink.bodies == [format_report(harness.manager.report(command_id))]
        process.tree.exits.append(ProgramExit("git.exe", 128))

        report = await harness.manager.stop(command_id, "agent")

        assert (report.status, report.exit_code, report.stop_reason) == ("failed", 3, None)
        assert (report.finished, report.still_running) == (True, ())
        assert process.tree.terminations == 1
        # A leftover that failed by itself is the command's; one the kill ended is not.
        assert report.failed_programs == ("git.exe exited with code 128",)
        assert len(harness.sink.submissions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("exits_on_interrupt", [True, False])
async def test_posix_stop_interrupts_first_and_kills_after_the_grace(
    harness: Harness, exits_on_interrupt: bool
) -> None:
    command_id, process = await harness.launch()
    process.interruptible = True
    process.exits_on_interrupt = exits_on_interrupt

    stopping = asyncio.ensure_future(harness.manager.stop(command_id, "user"))
    await harness.advance(2.75)
    assert process.interrupts == 1 and process.tree.terminations == 0
    await harness.advance(0.5)
    report = await asyncio.wait_for(stopping, 5)

    assert (report.status, report.stop_reason) == ("stopped", "user")
    assert process.tree.terminations == (0 if exits_on_interrupt else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [False, True])
async def test_agent_stop_cancelled_at_finish_still_delivers_the_result(
    harness: Harness, interrupt: bool
) -> None:
    command_id, process = await harness.launch()
    harness.manager.to_background(command_id, deliver=True)
    process.interruptible = process.exits_on_interrupt = interrupt

    def cancel_at_finish(changed_id: str) -> None:
        # The supervisor has finished, but the stop has not resumed yet.
        if harness.manager.report(changed_id).finished:
            stopping.cancel()

    stopping = asyncio.create_task(harness.manager.stop(command_id, "agent"))
    harness.manager.add_changed_callback(cancel_at_finish)
    report = await harness.finish(command_id)
    assert stopping.cancelled()
    assert (report.status, report.stop_reason) == ("stopped", "agent")
    assert harness.sink.bodies == [format_report(report)]


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("cancel_both", [False, True])
async def test_repeated_agent_stops_deliver_only_if_no_caller_saw_the_result(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, retry: bool, cancel_both: bool
) -> None:
    command_id, process = await harness.launch()
    harness.manager.to_background(command_id, deliver=True)
    # Confirm the kill before the supervisor receives the exit.
    monkeypatch.setattr(process.tree, "terminate", process.tree.running.clear)

    async def stop() -> asyncio.Task[CommandReport]:
        stopping = asyncio.create_task(harness.manager.stop(command_id, "agent"))
        await turns()
        return stopping

    first = await stop()
    if not retry:
        second = await stop()
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert first.cancelled()
    if retry:
        second = await stop()
    if cancel_both:
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
        assert second.cancelled()
    process.exit(1)
    report = await harness.finish(command_id)
    if not cancel_both:
        assert (await second).finished
    assert harness.sink.bodies == ([format_report(report)] if cancel_both else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "then"),
    [
        ("refused", "stop-again"),
        ("refused", "end"),
        ("cancelled-before-kill", "end"),
        ("not-confirmed", "end"),
        ("cancelled-during-kill", "end"),
    ],
)
async def test_a_failed_stop_keeps_its_reason_only_once_its_kill_was_sent(
    tmp_path: Path, failure: str, then: str
) -> None:
    kill_gate = asyncio.Event()
    kill_gate.set()

    async def run_blocking(function: Callable[..., object], /, *args: object) -> object:
        if getattr(function, "__func__", None) is FakeTree.terminate:
            await kill_gate.wait()
        return function(*args)

    kill_sent = failure in ("not-confirmed", "cancelled-during-kill")
    async with command_harness(tmp_path, run_blocking=run_blocking) as harness:
        command_id, process = await harness.launch()
        harness.manager.to_background(command_id, deliver=True)
        if failure == "refused":
            process.tree.terminate_error = OSError("access denied")
        elif failure == "not-confirmed":
            process.tree.terminate_error = KillNotConfirmedError("the processes survived")
        elif failure == "cancelled-before-kill":
            # POSIX: the program ignores the interrupt, the stop waits its grace.
            process.interruptible = True
        else:
            kill_gate.clear()
        stopping = asyncio.ensure_future(harness.manager.stop(command_id, "agent"))

        if failure.startswith("cancelled"):
            # The Run is cancelled while its stop call waits.
            await turns()
            stopping.cancel()
            await asyncio.gather(stopping, return_exceptions=True)
            assert stopping.cancelled() and process.tree.terminations == 0
        else:
            with pytest.raises(CommandStopError) as stop_failure:
                await stopping
            assert stop_failure.value.survivors == (RunningProcess(process.pid, "shell"),)
            assert stop_failure.value.kill_sent == kill_sent

        # Without a kill, the command runs on as if not stopped; with one, the
        # stop's reason stays for the end the kill causes. Either way the
        # Agent's call showed no end, so the end is delivered.
        running = harness.manager.report(command_id)
        assert (running.status, running.stop_reason) == (
            "running",
            "agent" if kill_sent else None,
        )
        if then == "stop-again":
            # A lifecycle close goes on: the failure is logged and the command stays live.
            assert await harness.manager.close_scope(OWNER) == 1
            assert harness.manager.report(command_id).status == "running"
            process.tree.terminate_error = None
            report = await harness.manager.stop(command_id, "user")
            assert (report.status, report.stop_reason) == ("stopped", "user")
            assert process.tree.terminations == 3
            # The scope close withdrew the delivery for good.
            assert harness.sink.submissions == []
            return
        process.tree.exits.append(ProgramExit("node.exe", 1))
        process.write("FAILED: 3 tests\n")
        if failure == "cancelled-during-kill":
            # The kill began before the cancel and goes on.
            kill_gate.set()
        else:
            # The command ends: by itself, or of the kill sent before.
            process.exit(1)
        report = await harness.finish(command_id)

    if kill_sent:
        assert (report.status, report.stop_reason) == ("stopped", "agent")
        # The kill ended the child.
        assert report.failed_programs == ()
    else:
        assert (report.status, report.exit_code, report.stop_reason) == ("failed", 1, None)
        assert report.failed_programs == ("node.exe exited with code 1",)
    assert harness.sink.bodies == [format_report(report)]


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_rename", [False, True])
async def test_transfer_includes_a_command_still_starting(
    harness: Harness,
    agent_rename: bool,
) -> None:
    source = SessionAddress(None, "agent-old", "session-a")
    target = SessionAddress(None, "agent-new", "session-a" if agent_rename else "session-b")
    harness.launcher.gate = asyncio.Event()
    starting = asyncio.create_task(harness.launch(owner=source))
    await turns()
    moving = asyncio.create_task(
        harness.manager.transfer_agent_scope("agent-old", "agent-new")
        if agent_rename
        else harness.manager.transfer_scope(source, target)
    )
    await turns()
    assert not moving.done()
    harness.launcher.gate.set()
    assert await moving == 1
    command_id, process = await starting
    assert harness.manager.report(command_id).owner == target
    assert await harness.manager.close_scope(target) == 1
    assert process.tree.terminations == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_stop", [False, True])
async def test_process_handles_stay_open_until_a_kill_is_confirmed(
    tmp_path: Path,
    cancel_stop: bool,
) -> None:
    confirming = asyncio.Event()
    confirm = asyncio.Event()

    async def run_blocking(function: Callable[..., object], /, *args: object) -> object:
        result = function(*args)
        if getattr(function, "__func__", None) is FakeTree.terminate:
            confirming.set()
            await confirm.wait()
            tree = getattr(function, "__self__", None)
            assert isinstance(tree, FakeTree)
            assert not tree.closed
        return result

    async with command_harness(tmp_path, run_blocking=run_blocking) as harness:
        command_id, process = await harness.launch()
        harness.manager.to_background(command_id, deliver=True)
        stopping = asyncio.create_task(harness.manager.stop(command_id, "agent"))
        try:
            await confirming.wait()
            report = await harness.finish(command_id)
            if cancel_stop:
                # The supervisor already saw the end. A cancelled Agent stop
                # must still deliver the result it would have shown itself.
                stopping.cancel()
                await asyncio.gather(stopping, return_exceptions=True)
            assert not process.tree.closed and not process.released
        finally:
            confirm.set()
        if not cancel_stop:
            assert (await stopping).status == "stopped"
        await turns()
        assert process.tree.closed and process.released
        assert harness.sink.bodies == ([format_report(report)] if cancel_stop else [])


@pytest.mark.asyncio
async def test_run_cancel_stops_only_its_foreground_commands(harness: Harness) -> None:
    foreground_id, _foreground = await harness.launch()
    background_id, _background = await harness.launch()
    harness.manager.to_background(background_id, deliver=True)
    other_id, _other = await harness.launch(run_id="run-b")

    await harness.manager.cancel_run("run-a")

    assert harness.manager.report(foreground_id).stop_reason == "run_cancelled"
    assert harness.manager.report(background_id).status == "running"
    assert harness.manager.report(other_id).status == "running"
    with pytest.raises(CommandNotStartedError):
        await harness.launch()
    harness.manager.release_run("run-a")
    await harness.manager.stop(background_id, "user")
    await harness.launch()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, OSError, KillNotConfirmedError])
async def test_a_cancelled_launch_stops_its_command_or_keeps_survivors_visible(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, failure: type[OSError] | None
) -> None:
    terminate = FakeTree.terminate
    if failure is not None:

        def fail_kill(tree: FakeTree) -> None:
            tree.terminations += 1
            raise failure("controlled stop failure")

        monkeypatch.setattr(FakeTree, "terminate", fail_kill)
    harness.launcher.gate = asyncio.Event()
    launching = asyncio.ensure_future(harness.launch())
    await turns()
    launching.cancel("original")
    await turns()
    launching.cancel("repeated")
    await turns()
    try:
        assert not launching.done()
        assert harness.manager.busy_addresses() == {OWNER}
    finally:
        harness.launcher.gate.set()

    with pytest.raises(asyncio.CancelledError) as cancelled:
        await launching
    assert cancelled.value.args == ("original",)

    [process] = harness.launcher.processes
    assert process.tree.terminations == 1
    if failure is None:
        assert process.released
    else:
        [survivor] = harness.manager.commands([OWNER])
        assert survivor.pid == process.pid and survivor.status == "running"
        assert harness.manager.status(survivor.command_id) == "running"
        assert harness.manager.pending_wakes(OWNER) == 0
        assert not process.released
        monkeypatch.setattr(FakeTree, "terminate", terminate)
        await harness.manager.stop(survivor.command_id, "user")
        assert process.tree.terminations == 2 and process.released
    assert not harness.manager.busy_addresses()


@pytest.mark.asyncio
async def test_capacity_counts_running_commands_and_launches_in_progress(
    harness: Harness,
) -> None:
    first_id, first = await harness.launch()
    await harness.launch()
    harness.launcher.gate = asyncio.Event()
    pending = asyncio.ensure_future(harness.launch(owner=CHILD))
    await turns()
    assert harness.manager.busy_addresses() == {OWNER, CHILD}

    with pytest.raises(CommandCapacityError) as refused:
        await harness.launch()

    assert refused.value.limit == 3
    harness.launcher.gate.set()
    await pending
    first.exit(0)
    await harness.finish(first_id)
    await harness.launch()


@pytest.mark.asyncio
async def test_shutdown_stops_every_command_and_delivers_background_results(
    harness: Harness,
) -> None:
    foreground_id, foreground = await harness.launch()
    background_id, background = await harness.launch()
    harness.manager.to_background(background_id, deliver=True)

    await harness.manager.shutdown()

    reports = [harness.manager.report(i) for i in (foreground_id, background_id)]
    assert [report.stop_reason for report in reports] == ["shutdown", "shutdown"]
    assert foreground.tree.terminations == background.tree.terminations == 1
    assert harness.sink.bodies == [format_report(reports[1])]
    with pytest.raises(CommandNotStartedError):
        await harness.launch()


@pytest.mark.asyncio
async def test_closing_the_manager_kills_every_command_and_ends_the_waits_for_it(
    harness: Harness,
) -> None:
    command_id, process = await harness.launch()
    waiting = asyncio.ensure_future(harness.manager.wait(command_id, seconds=None))
    finishing = asyncio.ensure_future(harness.manager.wait_finished(command_id))
    await turns()

    harness.manager.close()

    assert await asyncio.wait_for(waiting, 1) == "ended"
    await asyncio.wait_for(finishing, 1)
    assert process.tree.terminations == 1


@pytest.mark.asyncio
async def test_aclose_kills_the_remaining_commands_off_the_event_loop_together(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async with command_harness(tmp_path, run_blocking=asyncio.to_thread) as harness:
        processes = [(await harness.launch())[1] for _ in range(2)]
        # Each kill waits until the other one runs: one at a time, or on the
        # Event Loop, they would wait for each other until the barrier breaks.
        both = threading.Barrier(2, timeout=5)
        for process in processes:

            def kill_together(tree: FakeTree = process.tree) -> None:
                both.wait()
                FakeTree.terminate(tree)

            process.tree.terminate = kill_together  # type: ignore[method-assign]
        unkillable_id, unkillable = await harness.launch()
        unkillable.tree.terminate_error = OSError("access denied")

        # Runtime stop does not wait for processes whose kill was not confirmed.
        with pytest.raises(CommandManagerError, match=unkillable_id):
            async with asyncio.timeout(5):
                await harness.manager.aclose()

        assert [process.tree.terminations for process in processes] == [1, 1]
        assert all(process.released for process in [*processes, unkillable])
        assert f"pid {unkillable.pid}" in caplog.text


@pytest.mark.asyncio
async def test_aclose_releases_its_output_host_when_checkpoint_flush_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = InterpreterHost.in_process()
    monkeypatch.setattr(command_manager_module, "command_output_host", lambda: host)
    manager = CommandManager(run_blocking=run_inline)

    async def failed_flush() -> None:
        raise OSError("checkpoint unavailable")

    monkeypatch.setattr(manager, "flush", failed_flush)
    with pytest.raises(OSError, match="checkpoint unavailable"):
        await manager.aclose()
    with pytest.raises(RuntimeError, match="closed"):
        host.open(dict)


@pytest.mark.asyncio
async def test_commands_are_forgotten_after_their_retention(harness: Harness) -> None:
    command_id, process = await harness.launch()
    harness.manager.to_background(command_id, deliver=False)
    held_id, held = await harness.launch()
    harness.manager.to_background(held_id, deliver=False)
    process.exit(0)
    held.exit(0, leftovers=[SERVER])
    await harness.finish(command_id)
    harness.changes.clear()

    await harness.advance(COMMAND_RETENTION_SECONDS - 60, step=30)
    assert harness.manager.status(command_id) == "completed"
    # The sweep forgets it without a query and tells the listeners.
    await harness.advance(90, step=30)
    assert harness.changes.count(command_id) == 1
    assert harness.manager.status(command_id) is None
    with pytest.raises(CommandNotFoundError):
        harness.manager.report(command_id)
    # A command whose leftovers still run stays.
    assert [row.command_id for row in harness.manager.commands([OWNER])] == [held_id]
    # Its retention counts from when its last process ended, not from its end.
    held.end_leftovers()
    await harness.finish(held_id)
    await harness.advance(COMMAND_RETENTION_SECONDS - 60, step=30)
    assert harness.manager.status(held_id) == "completed"
    await harness.advance(90, step=30)
    assert harness.manager.status(held_id) is None

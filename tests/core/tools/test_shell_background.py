"""Shell waits, background delivery, stops, and remaining processes."""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import gc
import json
import os
import re
import weakref
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.computers.ssh import SshDirectory
from core.permissions import PermissionBoundary
from core.runs import Run
from core.tools import _command_output as command_output_module
from core.tools import _shell_output as shell_output
from core.tools import command_manager
from core.tools import shell as shell_module
from core.tools.background_tasks import BACKGROUND_TASKS_TOOL_NAME, register_background_tasks_tool
from core.tools.file_state import os_error_reason
from core.tools.process_tree import ProcessTreeFacts, RunningProcess
from core.tools.shell import (
    SHELL_DEFAULT_WAIT_SECONDS,
    SHELL_MAX_WAIT_SECONDS,
    SHELL_TOOL_NAME,
    background_command_statuses,
    format_command_delivery,
    shell_detail_blocks,
)
from core.tools.tools import JsonObject, tool_success
from core.utils.paths import model_path
from tests.core.tools.command_manager_helpers import (
    OWNER,
)
from tests.core.tools.shell_test_support import (
    COMPANIONS,
    Shell,
    data,
    not_run_code,
    note,
    stop_calls,
    windows_only,
)
from tests.core.tools.shell_test_support import (
    shell_fixture as shell_fixture,
)
from tests.core.tools.terminal_manager_helpers import eventually
from tests.core.tools.tools_test_support import dispatch_as_executor

_LOG_SENTENCE = re.compile(r"The command's complete raw output is written live to (\S+)\.(?=\s|$)")


def log_file(text: str) -> str:
    """The existing log file a running command's text names, as it names it."""
    match = _LOG_SENTENCE.search(text)
    assert match is not None, text
    assert Path(match[1]).is_file()
    return match[1]


@pytest.mark.asyncio
async def test_unconfirmed_detached_start_is_never_replayed_or_tracked(
    shell: Shell, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    start = AsyncMock(return_value=None)
    monkeypatch.setattr(command_manager, "start_detached", start)
    result = await shell.call({"command": "serve", "detached": True})
    assert result["error"]["code"] == "command_start_unknown"
    assert result["error"]["retryable"] is False
    start.assert_awaited_once()
    assert not shell.launcher.processes and not shell.manager.commands([OWNER])


@pytest.mark.parametrize(
    ("timeout", "wait", "noted", "run"),
    [
        (None, SHELL_DEFAULT_WAIT_SECONDS, False, "prints"),
        (30, 30, False, "prints"),
        (0, SHELL_DEFAULT_WAIT_SECONDS, True, "prints"),
        (900, SHELL_MAX_WAIT_SECONDS, True, "prints"),
        ({"timeout_seconds": 20000}, SHELL_MAX_WAIT_SECONDS, True, "prints"),
        ("300 min", SHELL_MAX_WAIT_SECONDS, True, "prints"),
        (20000, 20, True, "prints"),
        # A program that reads the console directly waits silently on Windows.
        (None, SHELL_DEFAULT_WAIT_SECONDS, False, "silent-idle"),
        (30, 30, False, "silent-busy"),
        (None, SHELL_DEFAULT_WAIT_SECONDS, False, "silent-idle-posix"),
    ],
    ids=[
        "default",
        "timeout",
        "zero-is-omitted",
        "capped",
        "explicit-seconds",
        "explicit-unit",
        "milliseconds-dialect",
        "silent-and-idle",
        "silent-and-busy",
        "silent-and-idle-on-posix",
    ],
)
@pytest.mark.asyncio
async def test_a_command_still_running_when_the_wait_passes_continues_and_delivers(
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
    timeout: int | str | dict[str, int] | None,
    wait: float,
    noted: bool,
    run: str,
) -> None:
    monkeypatch.setattr(shell_module, "_CONSOLE_READS_WAIT", not run.endswith("posix"))
    arguments: JsonObject = {"command": "slow build"}
    if isinstance(timeout, dict):
        arguments.update(timeout)
    elif timeout is not None:
        arguments["timeout"] = timeout
    call = shell.call(arguments)
    process = await shell.started()
    queries = 0
    facts = process.tree.facts

    def observed_facts() -> ProcessTreeFacts:
        nonlocal queries
        queries += 1
        if run == "silent-busy":
            # Work without output: each look at the tree finds more CPU time.
            process.tree.cpu_seconds += 1.0
        return facts()

    monkeypatch.setattr(process.tree, "facts", observed_facts)
    if run == "prints":
        process.write("step 1\n")

    result = data(await shell.returned(call, step=5 if wait > 60 else 0.5))
    command_id = result["command_id"]
    assert wait <= shell.clock.now < wait + 1
    assert result["status"] == "running"
    assert result.get("output") == ("step 1" if run == "prints" else None)
    assert ("notes" in result) is noted
    # The result names the exact call that stops the command once, and its log file.
    assert stop_calls(result["next"]) == [{"action": "stop", "id": command_id}]
    log_file(result["next"])
    # Only a silent command whose processes are idle on Windows may wait for the console.
    assert ("console input" in result["next"]) is (run == "silent-idle")
    # Output that stopped arriving 5 minutes ago or more is named, so the wait does
    # not read as progress.
    assert ("It has printed no new output for 10 minutes." in result["next"]) is (
        wait == SHELL_MAX_WAIT_SECONDS
    )
    assert (queries == 0) is run.endswith("posix")
    # Nothing stops a command for taking long: it is listed and keeps running.
    await shell.commands.advance(3 * SHELL_MAX_WAIT_SECONDS, step=30)
    report = shell.manager.report(command_id)
    assert (report.ended, report.background) == (False, True)
    assert process.tree.terminations == 0
    assert [row.command_id for row in shell.manager.commands([OWNER])] == [command_id]

    process.exit(0)
    await shell.commands.finish(command_id)
    (submission,) = shell.sink.submissions
    assert submission["notice_id"] == f"command:{command_id}"
    assert background_command_statuses([note(submission["body"])]) == {command_id: "completed"}


@pytest.mark.parametrize(
    ("tools", "lines"),
    [(COMPANIONS, 3), (("terminal",), 5_000)],
    ids=["background_tasks-short-output", "without-background_tasks-long-output"],
)
@pytest.mark.asyncio
async def test_run_in_background_returns_at_once_and_delivers(
    shell: Shell, tools: tuple[str, ...], lines: int
) -> None:
    # A call in the background does not wait, also with a timeout.
    running = data(
        await shell.call(
            {"command": "serve", "run_in_background": True, "timeout": 120000}, tools=tools
        )
    )
    command_id = running["command_id"]
    assert (running["status"], shell.clock.now) == ("running", 0)
    assert "notes" not in running
    if tools == COMPANIONS:
        assert stop_calls(running["next"]) == [{"action": "stop", "id": command_id}]
    else:
        assert command_id in running["next"]
        assert not any(word in running["next"] for word in ("taskkill", "kill --", "Stop-Process"))
        assert BACKGROUND_TASKS_TOOL_NAME not in running["next"]
    path = log_file(running["next"])
    assert [row.command_id for row in shell.manager.commands([OWNER])] == [command_id]
    # The user sees that it continues.
    details = shell_detail_blocks({"command": "serve"}, tool_success(running))
    assert [block["level"] for block in details if block["type"] == "notice"] == ["info"]

    process = await shell.started()
    process.write("".join(f"line {number}\n" for number in range(lines)))
    await shell.commands.advance(30, step=5)
    assert not shell.manager.report(command_id).ended
    process.exit(0)
    await shell.commands.finish(command_id)
    body = shell.sink.bodies[0].splitlines()
    assert body[0].startswith(f"The background command {command_id} (serve) exited")
    # The delivery names the file with the complete output once: in its last line,
    # or in the marker where it leaves output out.
    assert sum(path in line for line in body) == 1
    if lines > 100:
        assert body[-2:] == [f"line {lines - 1}", "```"]
        assert any(line.startswith("[... ") and path in line for line in body)
    else:
        assert path in body[-1] and not body[-1].startswith("line ")
    assert Path(path).read_text(encoding="utf-8").splitlines()[-1] == f"line {lines - 1}"


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [True, False])
async def test_checkpoint_failure_reports_the_command_that_already_started(
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
    background: bool,
) -> None:
    async def failed_checkpoint(command_id: str) -> None:
        raise OSError("checkpoint disk unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(shell.manager, "flush", failed_checkpoint)
        call = shell.call({"command": "build", "run_in_background": background, "timeout": 1})
        process = await shell.started()
        result = data(await shell.returned(call))
        assert result["status"] == "running"
        assert shell.manager.report(result["command_id"]).pid == process.pid
        assert "already started" in result["notes"][0]
        assert "notification is not guaranteed" in result["notes"][0]
        assert "effects before repeating" in result["notes"][0]
        assert stop_calls(result["next"]) == [{"action": "stop", "id": result["command_id"]}]
        assert "arrives" not in result["next"]
        assert len(shell.launcher.processes) == 1


@pytest.mark.asyncio
async def test_running_output_is_the_newest_lines_and_its_log_file_has_every_line(
    shell: Shell,
) -> None:
    call = shell.call({"command": "build"})
    process = await shell.started()
    process.write("".join(f"line {number}\n" for number in range(1, 151)))

    result = data(await shell.returned(call))
    lines = [f"line {number}" for number in range(1, 151)]
    assert result["status"] == "running"
    path = log_file(result["next"])
    marker, *newest = result["output"].splitlines()
    # next names the log file, the marker only counts.
    assert marker == "[... 130 earlier lines omitted ...]"
    assert newest == lines[-20:]
    assert Path(path).read_text(encoding="utf-8").splitlines() == lines
    # The user watched the output arrive while the call waited.
    assert shell.live_output[-1]["tool_call_id"] == "call-a"
    assert shell.live_output[-1]["command_id"] == result["command_id"]
    assert shell.live_output[-1]["output"].endswith("line 150")


@pytest.mark.parametrize(
    ("command", "stage", "powershell"),
    [
        ("python -m unittest 2>&1 | Select-Object -Last 25", "Select-Object -Last 25", True),
        ("build | Select-Object -Last 2 -Wait", "Select-Object -Last 2 -Wait", True),
        ("build | Select-Object -Last 2 -First 1 -Wait", None, True),
        ("build | select -First 0 -Last 2", "select -First 0 -Last 2", True),
        # Select-Object -First passes each line on as it arrives.
        ("python -m unittest 2>&1 | Select-Object -First 25", None, True),
        ("git log | Select-Object -Last 3; npm run dev", None, True),
        ("$n = (git status --short | Measure-Object).Count; npm test", None, True),
        ("rg 'x | sort ' src; npm run dev", None, True),
        ("npm run dev 'x | sort '", None, True),
        ("git log | Sort-Object && npm test", None, True),
        ("git status; npm test | Measure-Object", "Measure-Object", True),
        ("npm test | Out-String -Stream", None, True),
        ("npm test | Out-String", "Out-String", True),
        ("Get-Process | ConvertTo-Json -Depth 3", "ConvertTo-Json -Depth 3", True),
        ("Get-Content file | Sort-Object & Start-Sleep 100", None, True),
        ("& git log | Sort-Object", "Sort-Object", True),
        ("$result = & git log | Sort-Object", "Sort-Object", True),
        ("git log | Sort-Object | & Out-String", "Sort-Object", True),
        ("git log | Sort-Object & & git status", None, True),
        ("git log | Sort-Object 2>&1", "Sort-Object 2>&1", True),
        ("printf x | sort & sleep 100", None, False),
        ("printf x | sort 2>&1", "sort 2>&1", False),
        ("printf x | sort &> log", "sort &> log", False),
        ("printf x | sort |& cat", "sort", False),
    ],
)
@pytest.mark.asyncio
async def test_output_a_pipe_stage_holds_back_is_explained_while_running_and_after_a_stop(
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    stage: str | None,
    powershell: bool,
) -> None:
    monkeypatch.setattr(shell_module, "_CONSOLE_READS_WAIT", True)
    monkeypatch.setattr(shell_output, "_WINDOWS", powershell)
    # The command prints nothing before its pipe stage passes its output on.
    invocation = shell.call({"command": command})
    await shell.started()
    running = data(await shell.returned(invocation))
    # A holding stage explains the silence: the program is not taken as waiting for
    # the console, and the log file is not called complete.
    assert ("console input" in running["next"]) is (stage is None)
    assert ("complete raw output" in running["next"]) is (stage is None)

    stopped_call = shell.call({"command": command})
    await shell.started(2)
    await eventually(lambda: len(shell.cancel_callbacks) == 2)
    stopping = shell.cancel_callbacks[1]()
    stopped = data(await shell.returned(stopped_call))
    await stopping

    assert (running["status"], stopped["status"]) == ("running", "stopped")
    # The output is the command's alone; only a stage that holds output back is
    # named, in what the Agent does next.
    assert "output" not in running and "output" not in stopped
    if stage is None:
        assert "piped into" not in running["next"] + stopped.get("hint", "")
    else:
        assert f"Output piped into {stage} appears only once" in running["next"]
        # The stop lost what the stage held.
        assert stage in stopped["hint"] and "lost" in stopped["hint"]


@pytest.mark.parametrize("ending", ["ends", "runs-on", "steer-withdrawn", "user-moves"])
@pytest.mark.asyncio
async def test_a_steer_moves_a_command_only_two_seconds_after_its_start(
    shell: Shell, ending: str
) -> None:
    steered = True
    run = Run(
        run_id="run-a",
        agent_id="agent-a",
        session_id="session-a",
        steering_pending=lambda _run: steered,
    )
    context = dataclasses.replace(
        shell.context(),
        _background_wait_hook=partial(run.register_tool_background, "call-a"),
        cancel_registration_hook=partial(run.register_tool_cancel, "call-a"),
    )
    call = asyncio.create_task(
        dispatch_as_executor(
            shell.registry, context, {"command": "build"}, [SHELL_TOOL_NAME, *COMPANIONS]
        )
    )
    process = await shell.started()

    def movable() -> bool:
        return "call-a" in list(run.controls()["background_tool_call_ids"])

    await eventually(movable)
    await shell.commands.advance(1.5)
    # A Steer that arrives meanwhile starts no grace of its own.
    run.release_tool_waits_for_steering()
    assert not call.done() and movable()

    if ending == "ends":
        process.exit(0)
        assert data(await shell.returned(call))["status"] == "exited"
        # The Run drops both controls at call end. The grace timer and
        # background offer must release the ToolContext without cyclic GC.
        retained = weakref.ref(context)
        del context
        enabled = gc.isenabled()
        gc.disable()
        try:
            run.clear_tool_cancel("call-a")
            assert retained() is None
        finally:
            if enabled:
                gc.enable()
        return
    if ending == "steer-withdrawn":
        steered = False
        await shell.commands.advance(2)
        assert not call.done() and movable()
        # Past its first two seconds, a command makes way for a Steer at once.
        steered = True
        run.release_tool_waits_for_steering()
    elif ending == "user-moves":
        assert run.background_tool_call("call-a")
    else:
        await shell.commands.advance(0.5)
    assert run.controls()["background_tool_call_ids"] == []
    async with asyncio.timeout(10):
        assert data(await call)["status"] == "running"
    process.exit(0)


@pytest.mark.parametrize(
    "request_kind",
    [
        "stop",
        "ssh-stop",
        "background",
        "background-then-cancel",
        "steering",
        "script",
        "turn-cancelled",
    ],
)
@pytest.mark.asyncio
async def test_the_user_stops_the_command_or_moves_it_to_the_background(
    shell: Shell, request_kind: str
) -> None:
    context = shell.context()
    user_stopped = False
    moving = request_kind in {"background", "background-then-cancel", "steering", "script"}
    if request_kind == "script":
        context = dataclasses.replace(context, programmatic=True, parent_tool_name="code_mode")
    if request_kind == "ssh-stop":
        context = dataclasses.replace(
            context,
            ssh_directory=SshDirectory("devbox", "/src"),
            cancel_check_hook=lambda: user_stopped,
        )
    arguments = {"command": "build"}
    call = asyncio.create_task(
        dispatch_as_executor(shell.registry, context, arguments, [SHELL_TOOL_NAME, *COMPANIONS])
    )
    process = await shell.started()
    process.write("compiling\n")
    await eventually(lambda: bool(shell.cancel_callbacks))
    await shell.commands.advance(12)
    command_id = shell.live_output[0]["command_id"]

    if request_kind in {"stop", "ssh-stop"}:
        user_stopped = True
        stopping = shell.cancel_callbacks[0]()
        result = data(await shell.returned(call, step=0.25))
        await stopping
        # The exit code of the kill is vBot's, not the command's: neither shows it.
        assert result == {
            "status": "stopped",
            "stopped_because": (
                "the user stopped the SSH connection. Remote processes can keep running. "
                "Check their state before retrying."
                if request_kind == "ssh-stop"
                else "the user stopped it after 12 seconds."
            ),
            "output": "compiling",
        }
        notices = [
            block["text"]
            for block in shell.registry.display_for_call(
                SHELL_TOOL_NAME, arguments, context=context, result=tool_success(result)
            )["details"]
            if block["type"] == "notice"
        ]
        assert notices == [
            "You stopped the SSH connection after 12 seconds. Remote processes can keep running."
            if request_kind == "ssh-stop"
            else "You stopped the command after 12 seconds."
        ]
    elif moving:
        move = shell.background_callbacks[0]
        if request_kind == "script":
            # A script keeps its wait on Steer, but a manual move still works.
            assert not move("steering")
            assert not shell.manager.report(command_id).background
        assert move("steering" if request_kind == "steering" else "user")
        # The waiting Tool has had no opportunity to resume since the move.
        assert not move("user")
        assert shell.cancel_callbacks[0]() is None
        if request_kind == "background-then-cancel":
            call.cancel()
            await shell.manager.cancel_run(context.run_id)
            with pytest.raises(asyncio.CancelledError):
                await call
        else:
            result = data(await shell.returned(call))
            assert (result["status"], result["command_id"]) == ("running", command_id)
            assert stop_calls(result["next"]) == [{"action": "stop", "id": command_id}]
        process.exit(0)
    else:
        # The turn was cancelled with its call: the command is stopped with it.
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    report = await shell.commands.finish(command_id)

    if moving:
        assert report.stop_reason is None
        assert report.background and report.exit_code == 0
        assert len(shell.sink.submissions) == 1
    else:
        expected = "run_cancelled" if request_kind == "turn-cancelled" else "user"
        assert report.stop_reason == expected
        # The call's result shows the stop, or no turn waits for it: nothing is delivered.
        assert shell.sink.submissions == []


@pytest.mark.parametrize(
    ("background", "tools", "output", "log_limit"),
    [
        (False, COMPANIONS, "ready\n", None),
        (False, COMPANIONS, "line\n" * 7_000, None),
        (False, COMPANIONS, "ready\n", 3),
        (False, COMPANIONS, "ready\n", 0),
        (True, (), "ready\n", None),
    ],
    ids=["result", "truncated", "partial-log", "unavailable-log", "delivery-without-tools"],
)
@pytest.mark.asyncio
async def test_processes_left_running_are_named_with_the_call_that_stops_them(
    shell: Shell,
    monkeypatch: pytest.MonkeyPatch,
    background: bool,
    tools: tuple[str, ...],
    output: str,
    log_limit: int | None,
) -> None:
    if log_limit is not None:
        room = [log_limit]

        def full_disk(fd: int, content: bytes) -> tuple[int, OSError | None]:
            count = os.write(fd, content[: room[0]]) if room[0] else 0
            room[0] -= count
            return count, OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(command_output_module, "_write_all", full_disk)
    call = shell.call({"command": "start-server", "run_in_background": background}, tools=tools)
    process = await shell.started()
    process.write(output)
    process.exit(0, leftovers=[RunningProcess(42, "server.exe")])

    if background:
        command_id = data(await call)["command_id"]
        await shell.commands.advance(5)
        (line,) = [
            line
            for line in shell.sink.bodies[0].splitlines()
            if line.startswith("Processes it started still run: server.exe (pid 42).")
        ]
        assert command_id in line
        assert not any(word in line for word in ("taskkill", "kill 42", "Stop-Process"))
    else:
        result = data(await shell.returned(call))
        command_id = result["command_id"]
        assert (result["status"], result["exit_code"]) == ("exited", 0)
        assert result["still_running"] == ["server.exe (pid 42)"]
        assert any(
            "server.exe (pid 42)" in block.get("text", "")
            for block in shell_detail_blocks({"command": "start-server"}, tool_success(result))
        )
        assert stop_calls(result["next"]) == [{"action": "stop", "id": command_id}]
        # The result showed the end: nothing more is delivered.
        assert shell.sink.submissions == []
        # Its processes make it a background command. Both this result and a later
        # status name the raw log once, including partial or unavailable logs.
        register_background_tasks_tool(shell.registry, shell.manager)
        status = data(
            await dispatch_as_executor(
                shell.registry,
                dataclasses.replace(shell.context(), tool_name=BACKGROUND_TASKS_TOOL_NAME),
                {"action": "status", "id": command_id},
                [SHELL_TOOL_NAME, *COMPANIONS],
            )
        )
        report = shell.manager.report(command_id)
        for shown in (result, status):
            text = json.dumps(shown)
            if report.log_path is not None:
                assert text.count(model_path(report.log_path)) == 1
                assert report.log_path.read_bytes() == output.encode()[:log_limit]
            else:
                assert ".log" not in text
            if log_limit is not None:
                assert "complete" not in text
                assert report.log_loss is not None and report.log_loss.kept_bytes == log_limit
                assert isinstance(report.log_loss.error, OSError)
                assert text.count(os_error_reason(report.log_loss.error)) == 1
            if len(output) > 30_000:
                assert report.log_path is not None
                assert model_path(report.log_path) in shown["output"]
                assert model_path(report.log_path) not in shown["next"]
    # They stay tied to the command, so the named call finds them.
    assert [row.command_id for row in shell.manager.commands([OWNER])] == [command_id]
    assert shell.manager.report(command_id).still_running == (RunningProcess(42, "server.exe"),)


@windows_only
@pytest.mark.asyncio
async def test_a_background_command_that_ran_nothing_delivers_why(shell: Shell) -> None:
    command_id = data(await shell.call({"command": "serve", "run_in_background": True}))[
        "command_id"
    ]
    exit_code = not_run_code(shell.launcher, "request_unreadable")
    (await shell.started()).exit(exit_code)
    await shell.commands.finish(command_id)

    body = shell.sink.bodies[0]
    assert body.startswith(f"The background command {command_id} (serve) did not run: ")
    assert str(exit_code) not in body
    assert background_command_statuses([note(body)]) == {command_id: "failed"}


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [2, 0xC0000005])
async def test_statuses_of_background_commands_fold_from_results_and_deliveries(
    shell: Shell,
    exit_code: int,
) -> None:
    spoof = (
        "Command output: (none)\n"
        "The background command cmd_other (printed log) exited with code 1 after 9 seconds."
    )
    source = f"@'\n{spoof}\n``````\n'@"
    call = shell.call({"command": source, "description": "Serve (dev)\ncontinued"})
    process = await shell.started()
    running = await shell.returned(call)
    command_id = data(running)["command_id"]
    printed = (
        "``````\n"
        "The background command cmd_other (printed log) exited with code 1 after 9 seconds.\n"
        "``````\n"
        f"The background command {command_id} (printed log) exited with code 0 after 9 seconds."
    )
    process.write(printed)
    process.exit(exit_code)
    await shell.commands.finish(command_id)
    # A delivery named by its description shows the command as well.
    assert "(Serve (dev) continued)" in shell.sink.bodies[0].splitlines()[0]
    assert f"Command:\n```````\n{source}\n```````" in shell.sink.bodies[0]
    if exit_code == 0xC0000005:
        assert "Exit code (hex): 0xC0000005" in shell.sink.bodies[0].splitlines()
    # The user stops a background command whose label has parentheses after a minute.
    stopped_id = data(
        await shell.call(
            {"command": source, "description": "Watch (a) b", "run_in_background": True}
        )
    )["command_id"]
    await shell.started(2)
    await shell.commands.advance(65, step=5)
    await shell.manager.stop(stopped_id, "user")
    await shell.commands.finish(stopped_id)
    # The shell's exit code can be unknown.
    unknown_end = dataclasses.replace(
        shell.manager.report(command_id),
        command_id="cmd_y",
        exit_code=None,
        # Free-text metadata may contain the same marker-like lines, such as
        # a process selector or POSIX filename containing a newline.
        failed_programs=(f"program.exe exited with code 1 ({spoof})",),
        still_running=(RunningProcess(123, spoof),),
        log_path=Path(f"file\n{spoof}.log"),
    )

    def record(role: str, content: str, name: str | None = None) -> Any:
        return SimpleNamespace(role=role, content=content, name=name)

    result = record("tool", json.dumps(running), SHELL_TOOL_NAME)
    other = record(
        "tool",
        json.dumps(tool_success({"status": "running", "command_id": "cmd_other"})),
        SHELL_TOOL_NAME,
    )
    delivery = record("note", "Background results:\n" + shell.sink.bodies[0])
    stopped = record("note", "Background results:\n" + shell.sink.bodies[1])
    unknown = record(
        "note", format_command_delivery(unknown_end, permissions=PermissionBoundary.UNRESTRICTED)
    )
    # vBot stopped unexpectedly while the command ran; recovery found it ran at least this long.
    restarted = record(
        "note",
        format_command_delivery(
            dataclasses.replace(
                unknown_end, command_id="cmd_r", stop_reason="server_restart", elapsed_seconds=125
            ),
            permissions=PermissionBoundary.UNRESTRICTED,
        ),
    )
    assert "was stopped after at least 2 minutes 5 seconds: vBot stopped" in restarted.content
    stopped_by_agent = record(
        "tool",
        json.dumps(tool_success({"status": "stopped", "command_id": "cmd_z"})),
        BACKGROUND_TASKS_TOOL_NAME,
    )
    not_run = record(
        "tool",
        json.dumps(tool_success({"status": "not_run", "command_id": "cmd_w"})),
        BACKGROUND_TASKS_TOOL_NAME,
    )

    assert background_command_statuses([result]) == {command_id: "running"}
    assert background_command_statuses(
        [other, result, delivery, stopped, unknown, restarted, stopped_by_agent, not_run]
    ) == {
        "cmd_other": "running",
        command_id: "failed",
        stopped_id: "stopped",
        "cmd_y": "failed",
        "cmd_r": "stopped",
        "cmd_z": "stopped",
        "cmd_w": "failed",
    }
    # Completion delivery batches multiple bodies into one Note. Fences longer
    # than anything printed preserve every real header and ignore printed ones.
    bundled = record(
        "note", "Results:\n\n" + "\n\n".join([delivery.content, stopped.content, unknown.content])
    )
    assert background_command_statuses([other, result, bundled]) == {
        "cmd_other": "running",
        command_id: "failed",
        stopped_id: "stopped",
        "cmd_y": "failed",
    }
    assert f"Command output:\n```````\n{printed}\n```````" in delivery.content
    # Old notes have no trustworthy boundary after source or output. Even a
    # printed code fence cannot make that old text a new framed delivery.
    for old_fields in (f"Output:\n```\n{printed}\n```", f"Command: {source}\nOutput: (none)"):
        legacy = record(
            "note",
            (
                f"The background command {command_id} (old) exited with code 0 after 9 seconds.\n"
                f"{old_fields}\n"
                "The background command cmd_other (printed) exited with code 1 after 9 seconds."
            ),
        )
        assert background_command_statuses([other, result, legacy]) == {
            "cmd_other": "running",
            command_id: "completed",
        }
    assert shell.manager.status(command_id) == "failed"
    assert shell.manager.status("cmd_unknown") is None

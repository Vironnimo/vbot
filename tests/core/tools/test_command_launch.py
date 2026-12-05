"""PipeLauncher's warm shells: shells started ahead of time that serve one command each.

The lifecycle cases drive fake shells on a fake clock. One real case on Windows
shows what only PowerShell can: a claimed warm shell runs its command in the
command's workdir and environment, and nothing the command starts gets input.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import os
import shutil
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import psutil  # type: ignore[import-untyped]
import pytest

from core.permissions import PermissionBoundary
from core.storage.temp_files import TemporaryFileManager
from core.tools import _command_launch as launch_module
from core.tools._command_launch import (
    WARM_SHELL_IDLE_SECONDS,
    WARM_SHELLS,
    WARM_SPARE_IDLE_SECONDS,
    PipeCommandProcess,
    PipeLauncher,
    launch_pipe_process,
)
from core.tools._interpreter_host import InterpreterHost
from core.tools._powershell import PowerShellRequest, powershell_bootstrap, powershell_request
from core.tools.command_manager import CommandManager
from core.tools.process_tree import ProcessTree, ProcessTreeTracker, track_process_tree
from core.tools.scratch_areas import ScratchFolder
from core.tools.shell_environment import RunIdentity, command_environment
from core.utils import processes as process_utils
from tests.core.tools.command_manager_helpers import (
    OWNER,
    FakeClock,
    FakeProcess,
    FakeSink,
    format_report,
    run_inline,
    turns,
)

ARGV = ("shell", "--bootstrap")
BASE = {"PATH": "/bin"}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows suspended process creation")
@pytest.mark.asyncio
async def test_the_command_is_contained_before_its_primary_thread_resumes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    process = FakeProcess(123)
    order: list[str] = []

    async def create(*argv: str, **options: Any) -> Any:
        # CREATE_SUSPENDED is the launch guarantee; a sampled process status
        # need not have reached STOPPED yet when the tracker is called.
        assert options["creationflags"] & 0x00000004
        order.append("created suspended")
        options["on_created"](process.pid)
        return process

    def track(pid: int) -> ProcessTree:
        assert pid == process.pid
        order.append("contained")
        return process.tree

    def opened(pid: int) -> SimpleNamespace:
        assert pid == process.pid
        return SimpleNamespace(resume=lambda: order.append("resumed"))

    monkeypatch.setattr(launch_module, "create_subprocess_exec", create)
    monkeypatch.setattr(launch_module.psutil, "Process", opened)
    shell = await launch_pipe_process(["shell"], tmp_path, {}, track)

    assert shell.tree is process.tree
    assert order == ["created suspended", "contained", "resumed"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux subreaper ownership")
@pytest.mark.asyncio
async def test_shell_exit_and_detached_descendant_lifetime_are_independent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A daemon changes Session and double-forks before the shell exits. Its
    # output pipe stays open, but the shell's exit must reach the owner now.
    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(process_utils, "_POSIX_LIFETIME_READ_FD", read_fd)
    command = (
        "import os,time\n"
        "if os.fork(): os._exit(7)\n"
        "os.setsid()\n"
        "if os.fork(): os._exit(0)\n"
        "print(os.getpid(), flush=True)\n"
        "time.sleep(60)\n"
    )
    shell = await launch_pipe_process(
        [sys.executable, "-c", command], tmp_path, os.environ, track_process_tree
    )
    try:
        descendant = int(await asyncio.wait_for(shell.read(), 5))
        assert await asyncio.wait_for(shell.wait(), 5) == 7
        facts = await asyncio.to_thread(shell.tree.facts)
        # Orphan adoption can race enumeration: the live guardian then keeps
        # the tree active until the descendant becomes visible to the tracker.
        assert facts.running
        assert psutil.Process(descendant).status() != psutil.STATUS_ZOMBIE
        await asyncio.to_thread(shell.tree.terminate)
        assert not (await asyncio.to_thread(shell.tree.facts)).running
        assert not Path(f"/proc/{descendant}").exists()
    finally:
        await asyncio.to_thread(shell.tree.terminate)
        shell.close()
        os.close(read_fd)
        os.close(write_fd)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "output", "reason"),
    [
        (b"R\r\nuser bytes", b"user bytes", None),
        (b"1\r\n", b"", "workdir_unavailable"),
        (b"3\r\n", b"", "guards_unavailable"),
        (b"disconnected", b"disconnected", None),
    ],
)
async def test_an_ssh_request_uses_closed_stdin_and_keeps_program_exit_and_output(
    tmp_path: Path, reply: bytes, output: bytes, reason: str | None
) -> None:
    # A real process checks larger-than-pipe input and EOF on the server OS.
    # Use identical client exit codes for a refusal, a disconnect, and a program exit.
    base = powershell_request("x", "C:/repo", {})
    prefix = b"VBOT-SSH-token-"
    request = PowerShellRequest(b"x" * 100_000, base.not_run_codes, ssh_prefix=prefix)
    banner_line = b"SSH banner\xff\n"
    repetitions = 20_000
    response = reply if reply == b"disconnected" else prefix + reply
    program = (
        "import sys; assert len(sys.stdin.buffer.read()) == 100000; "
        f"sys.stdout.buffer.write({banner_line!r} * {repetitions}); "
        f"sys.stdout.buffer.write({response!r}); sys.exit(7)"
    )
    launcher = PipeLauncher(warm=False)
    process = await launcher.launch(
        [getattr(sys, "_base_executable", None) or sys.executable, "-c", program],
        tmp_path,
        os.environ,
        track_process_tree,
        request,
        warm=False,
    )
    try:
        waiting = asyncio.create_task(process.wait())
        received = bytearray()
        while chunk := await process.read():
            received.extend(chunk)
        code = await waiting
        assert bytes(received) == banner_line * repetitions + output
        assert base.not_run_codes.get(code) == reason
        assert code == 7 or reason is not None
        assert process.request_received is (reason is None)
        assert process.powershell_error is None
    finally:
        process.tree.close()
        process.close()
        await launcher.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "error"), [(b"E", True), (b"C", False), (b"", None)])
async def test_ssh_host_outcome_is_separate_from_streamed_command_bytes(
    status: bytes, error: bool | None
) -> None:
    reader = asyncio.StreamReader()
    child = cast(asyncio.subprocess.Process, SimpleNamespace(stdout=reader, _transport=None))
    read_fd, writer = os.pipe()
    process = PipeCommandProcess(child, FakeProcess(1).tree, writer=writer)
    prefix = b"VBOT-SSH-test-"
    marker = b"\x1e" + prefix
    try:
        process.send(PowerShellRequest(b".\n", {}, ssh_prefix=prefix))
        banner = b"x" * 70_000 + prefix + b"?\r\n"
        reader.feed_data(banner + prefix[:3])
        first = await process.read()
        assert first and banner.startswith(first)
        reader.feed_data(prefix[3:] + b"R\r\n\xff\rprogressV")
        received = bytearray(first)
        expected = banner + b"\xff\rprogressV"
        while len(received) < len(expected):
            chunk = await process.read()
            assert chunk
            received.extend(chunk)
        assert received == expected
        assert process.powershell_error is None
        # A final, incomplete candidate is ordinary output on disconnect. An
        # invalid candidate, including its record separator, is also output.
        # Original UTF-8 bytes can straddle the control frame as well.
        reader.feed_data(marker + b"X\r\n\xe2" + marker[:2])
        assert await process.read() == marker + b"X\r\n\xe2"
        if status:
            reader.feed_data(marker[2:] + status + b"\r")
            reading = asyncio.create_task(process.read())
            await turns()
            assert not reading.done()
            reader.feed_data(b"\n")
            await turns()
            assert process.powershell_error is error
            assert not reading.done()
            reader.feed_data(b"\x82\xac\x00tail\r")
            assert await reading == b"\x82\xac\x00tail\r"
        reader.feed_eof()
        if not status:
            assert await process.read() == marker[:2]
        assert await process.read() == b""
        assert process.powershell_error is error
    finally:
        assert os.read(read_fd, 2) == b".\n"
        os.close(read_fd)
        process.close()


def _tracker(pid: int) -> ProcessTree:
    raise AssertionError("the fake start tracks nothing")


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", ["-error", "-clean"])
async def test_missing_observation_event_still_sends_the_acknowledged_request(
    monkeypatch: pytest.MonkeyPatch, unavailable: str
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows request events")
    import _winapi

    create_event = _winapi.CreateEventW
    created: dict[str, int] = {}

    def create(security: int, manual: bool, initial: bool, name: str) -> int:
        if name.endswith(unavailable):
            raise OSError("observation unavailable")
        handle = create_event(security, manual, initial, name)
        created[name] = handle
        return handle

    monkeypatch.setattr(_winapi, "CreateEventW", create)
    read_fd, writer = os.pipe()
    child = cast(asyncio.subprocess.Process, SimpleNamespace(_transport=None))
    process = PipeCommandProcess(child, FakeProcess(1).tree, writer=writer)
    try:
        with os.fdopen(read_fd, "rb") as request:
            process.send(powershell_request("1", ".", {}))
            receipt = request.read().splitlines()[-1][1:].decode("ascii")
        assert receipt in created
        _winapi.SetEvent(created[receipt])
        assert process.request_received is True
        assert process.powershell_error is None
        available = "-clean" if unavailable == "-error" else "-error"
        _winapi.SetEvent(created[receipt + available])
        assert process.powershell_error is (available == "-error")
    finally:
        process.close()


class FakeShell(FakeProcess):
    """A started shell waiting for its request; a kill ends it unclaimed."""

    def __init__(self, pid: int) -> None:
        super().__init__(pid)
        self.requests: list[bytes] = []
        self.killed = False

    def running(self) -> bool:
        return not self.killed and not self._exit.done()

    def send(self, request: bytes | PowerShellRequest) -> None:
        self.requests.append(request.data if isinstance(request, PowerShellRequest) else request)

    def kill(self) -> None:
        self.killed = True


class Starts:
    """The launcher's start: records each start's directory and makes a fake shell.

    Start number N makes the shell with pid 20_000 + N.
    """

    def __init__(self) -> None:
        self.shells: list[FakeShell] = []
        self.cwds: list[Path] = []
        # Start number -> the error that start raises instead of creating a shell.
        self.errors: dict[int, OSError] = {}
        # While set and not open, starts wait for it.
        self.gate: asyncio.Event | None = None

    async def __call__(
        self,
        argv: Sequence[str],
        cwd: Path,
        env: Mapping[str, str],
        tracker: ProcessTreeTracker,
        *,
        request_pipe: bool = False,
    ) -> FakeShell:
        assert request_pipe
        number = len(self.cwds)
        self.cwds.append(cwd)
        if self.gate is not None:
            await self.gate.wait()
        if number in self.errors:
            raise self.errors[number]
        shell = FakeShell(20_000 + number)
        self.shells.append(shell)
        return shell

    def cwd_of(self, shell: FakeShell) -> Path:
        return self.cwds[shell.pid - 20_000]


def _launcher(starts: Starts, clock: FakeClock) -> PipeLauncher:
    return PipeLauncher(warm=True, start=starts, sleep=clock.sleep)


async def _launch(
    launcher: PipeLauncher,
    cwd: Path,
    request: bytes,
    *,
    argv: Sequence[str] = ARGV,
    env: Mapping[str, str] = BASE,
    warm: bool = True,
) -> FakeShell:
    """Launch with *request*, then let the warm shells' starts run."""
    shell = await launcher.launch(argv, cwd, env, _tracker, request, warm=warm)
    assert isinstance(shell, FakeShell)
    await turns()
    return shell


@pytest.mark.asyncio
async def test_a_launch_claims_the_oldest_warm_shell_of_its_start_and_the_pool_refills(
    tmp_path: Path,
) -> None:
    starts = Starts()
    launcher = _launcher(starts, FakeClock())

    # The first launch starts its own shell; the warm shells start after it, elsewhere.
    first = await _launch(launcher, tmp_path, b"first")
    assert (first.requests, starts.cwd_of(first)) == ([b"first"], tmp_path)
    assert WARM_SHELLS == 2 and len(starts.shells) == 3
    assert tmp_path not in starts.cwds[1:]

    # A launch whose environment holds values of its own call starts its own shell
    # and leaves the warm shells waiting; no other warm shell starts for it.
    own = await _launch(launcher, tmp_path, b"own", env={**BASE, "EMPTY": ""}, warm=False)
    assert own is starts.shells[3] and starts.cwd_of(own) == tmp_path
    assert len(starts.shells) == 4 and not any(shell.killed for shell in starts.shells[1:3])

    # The next launch with the same program and environment gets the oldest warm
    # shell, whatever its workdir; it serves only this request, and one more starts.
    second = await _launch(launcher, tmp_path / "other", b"second")
    assert second is starts.shells[1]
    assert second.requests == [b"second"] and not second.killed
    assert len(starts.shells) == 5 and starts.shells[4].requests == []
    assert await _launch(launcher, tmp_path, b"third") is starts.shells[2]
    await launcher.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("difference", ["environment", "arguments"])
async def test_a_launch_with_another_start_ends_the_warm_shell_and_starts_its_own(
    tmp_path: Path, difference: str
) -> None:
    starts = Starts()
    launcher = _launcher(starts, FakeClock())
    await _launch(launcher, tmp_path, b"first")
    warm = starts.shells[1:3]
    argv = (*ARGV, "-x") if difference == "arguments" else ARGV
    env = {**BASE, "LOGIN": "changed"} if difference == "environment" else BASE

    shell = await _launch(launcher, tmp_path, b"second", argv=argv, env=env)

    assert shell is starts.shells[3] and starts.cwd_of(shell) == tmp_path
    assert all(shell.killed and shell.requests == [] for shell in warm)
    # The next warm shells are started for the new start.
    assert len(starts.shells) == 6
    await launcher.aclose()


@pytest.mark.asyncio
async def test_a_burst_claims_only_created_warm_shells_and_starts_one_warm_shell_at_a_time(
    tmp_path: Path,
) -> None:
    starts = Starts()
    launcher = _launcher(starts, FakeClock())
    await _launch(launcher, tmp_path, b"first")
    starts.gate = asyncio.Event()

    requests = (b"a", b"b", b"c", b"d")
    burst = [asyncio.ensure_future(_launch(launcher, tmp_path, request)) for request in requests]
    await turns()
    # While the burst runs, one warm shell is being created beside its own shells.
    assert len(starts.cwds) == 6
    starts.gate.set()
    shells = await asyncio.gather(*burst)

    # The first two calls claim the warm shells. The others start their own
    # instead of claiming the next warm shell while it is being created.
    assert shells[:2] == starts.shells[1:3]
    assert [shell.requests for shell in shells] == [[b"a"], [b"b"], [b"c"], [b"d"]]
    assert [starts.cwd_of(shell) for shell in shells[2:]] == [tmp_path, tmp_path]
    # The pool refills once that start is done, one start at a time.
    waiting = [shell for shell in starts.shells if not shell.requests]
    assert len(starts.shells) == 7 and len(waiting) == WARM_SHELLS
    # The oldest warm shell serves the next launch.
    assert await _launch(launcher, tmp_path, b"e") is waiting[0]
    await launcher.aclose()


@pytest.mark.asyncio
async def test_a_warm_shell_that_exited_or_failed_to_start_is_passed_over_with_one_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    starts = Starts()
    launcher = _launcher(starts, FakeClock())
    caplog.set_level(logging.WARNING)
    await _launch(launcher, tmp_path, b"1")

    def exit_waiting() -> list[FakeShell]:
        waiting = [shell for shell in starts.shells if not shell.requests and shell.running()]
        for shell in waiting:
            shell.exit(1)
        return waiting

    exited = exit_waiting()
    # Start 4 is the warm shell after the second launch, which starts its own (3).
    starts.errors[4] = OSError("access denied")
    second = await launcher.launch(ARGV, tmp_path, BASE, _tracker, b"2")
    assert isinstance(second, FakeShell)
    # Let the warm start fail, then claim before its done callback is scheduled to run.
    await asyncio.sleep(0)
    third = await _launch(launcher, tmp_path, b"3")
    exited += exit_waiting()
    fourth = await _launch(launcher, tmp_path, b"4")

    # Each launch ran its request in a shell of its own, in its workdir.
    for shell, request in ((second, b"2"), (third, b"3"), (fourth, b"4")):
        assert shell.requests == [request] and starts.cwd_of(shell) == tmp_path
    assert len(exited) == 4 and all(shell.killed for shell in exited)
    assert [record.args for record in caplog.records if record.levelno == logging.WARNING] == [
        (exited[0].pid,),
        (starts.errors[4],),
    ]
    await launcher.aclose()


@pytest.mark.asyncio
async def test_quiet_launches_keep_one_warm_shell_for_a_while_and_then_none(
    tmp_path: Path,
) -> None:
    starts = Starts()
    clock = FakeClock()
    launcher = _launcher(starts, clock)

    async def advance(seconds: float) -> list[bool]:
        await clock.advance(seconds)
        await turns()
        return [shell.killed for shell in starts.shells if not shell.requests]

    await _launch(launcher, tmp_path, b"first")
    assert await advance(WARM_SPARE_IDLE_SECONDS - 1) == [False, False]
    # Each launch restarts the quiet time.
    await _launch(launcher, tmp_path, b"second")
    assert await advance(WARM_SPARE_IDLE_SECONDS - 1) == [False, False]
    # The newest warm shell ends first; the oldest waits until the idle time ends.
    assert await advance(1) == [False, True]
    assert await advance(WARM_SHELL_IDLE_SECONDS - WARM_SPARE_IDLE_SECONDS - 1) == [False, True]
    assert await advance(1) == [True, True]

    # The next launch starts its own shell again.
    shell = await _launch(launcher, tmp_path, b"third")
    assert shell is starts.shells[4] and starts.cwd_of(shell) == tmp_path
    await launcher.aclose()


@pytest.mark.parametrize("closing", ["aclose", "close", "close-after-the-event-loop"])
@pytest.mark.parametrize("state", ["ready", "starting"])
def test_closing_ends_the_warm_shells_at_once_and_starts_no_other(
    tmp_path: Path, closing: str, state: str
) -> None:
    starts = Starts()
    launcher = _launcher(starts, FakeClock())

    async def open_warm_shell() -> None:
        # The fake start of the first shell returns without yielding to the Event Loop.
        await launcher.launch(ARGV, tmp_path, BASE, _tracker, b"first")
        if state == "starting":
            # The warm shell's start waits until after the close.
            starts.gate = asyncio.Event()
        await turns()

    async def close() -> None:
        if closing == "aclose":
            await launcher.aclose()
        else:
            launcher.close()
        await turns()
        if starts.gate is not None:
            starts.gate.set()
            await turns()

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(open_warm_shell())
        if closing == "close-after-the-event-loop":
            # The tasks of a closed Event Loop never run again; a start in progress
            # creates no shell.
            loop.close()
            launcher.close()
            starts.gate = None
        else:
            loop.run_until_complete(close())
    finally:
        loop.close()

    # Ready shells are killed; a start in progress is cancelled before it creates one.
    ready = state == "ready"
    assert [shell.killed for shell in starts.shells[1:]] == ([True] * WARM_SHELLS if ready else [])
    shell = asyncio.run(_launch(launcher, tmp_path, b"after"))
    assert shell.requests == [b"after"] and len(starts.cwds) == (4 if ready else 3)
    if closing == "close-after-the-event-loop":
        # The closed Event Loop's pending tasks, which the launcher's clock still
        # holds, are destroyed within the test; asyncio logs that they were pending.
        del launcher
        gc.collect()


@pytest.mark.asyncio
async def test_a_warm_shell_is_no_command(tmp_path: Path) -> None:
    starts = Starts()
    clock = FakeClock()
    manager = CommandManager(
        FakeSink(),
        temporary_files=TemporaryFileManager(tmp_path / "data"),
        launcher=_launcher(starts, clock),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        run_blocking=run_inline,
        max_live=1,
        output_host=InterpreterHost.in_process(),
    )
    manager.start()

    async def launch(command: str) -> str:
        handle = await manager.launch(
            OWNER,
            list(ARGV),
            command=command,
            description=None,
            cwd=tmp_path,
            env=BASE,
            origin_run_id="run-a",
            formatter=format_report,
            permissions=PermissionBoundary.UNRESTRICTED,
            request=command.encode(),
        )
        await turns()
        manager.to_background(handle.command_id, deliver=False)
        return handle.command_id

    try:
        first = await launch("first")
        warm = starts.shells[1]
        # The warm shells run beside the one command and are not listed.
        assert [report.command_id for report in manager.commands([OWNER])] == [first]
        starts.shells[0].exit(0)
        for _step in range(100):
            if manager.report(first).finished:
                break
            await clock.advance(0.25)
            await turns()
        assert manager.report(first).finished

        # It takes no room under the running command limit: the next command claims it.
        second = await launch("second")
        assert manager.report(second).pid == warm.pid and warm.requests == [b"second"]
        assert len(manager.commands([OWNER])) == 2
    finally:
        await manager.aclose()
    # The manager's close ends the waiting warm shells with it.
    assert starts.shells[2].killed and starts.shells[3].killed


# --- Real PowerShell -------------------------------------------------------------


@pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("pwsh") is None, reason="Windows PowerShell 7"
)
@pytest.mark.asyncio
async def test_a_claimed_warm_shell_runs_the_command_in_its_workdir_and_environment(
    tmp_path: Path,
) -> None:
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    started: list[PipeCommandProcess] = []

    async def start(*arguments: Any, **options: Any) -> PipeCommandProcess:
        shell = await launch_pipe_process(*arguments, **options)
        started.append(shell)
        return shell

    first_own, own = tmp_path / "first", tmp_path / "second"
    for folder in (first_own, own):
        (folder / "tmp").mkdir(parents=True)
    scratch = ScratchFolder(
        own=own, area=tmp_path, tmp=own / "tmp", recreated=True, incarnation="second"
    )
    layers = command_environment(RunIdentity("agent-a", "session-a", None), scratch=scratch)
    base = {**layers.base, "VBOT_PROBE_REMOVED": "base"}
    changes = {**layers.changes, "VBOT_PROBE": "ä b", "VBOT_PROBE_REMOVED": None}
    argv = [
        pwsh,
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        powershell_bootstrap(tmp_path / "host-cache"),
    ]
    workdir = tmp_path / "wörk dir"
    workdir.mkdir()
    (workdir / "relative.txt").write_bytes(b"relative-sentinel")
    # A native program and PowerShell see the workdir, the call's variables, and
    # an input that ends at once.
    probe = (
        "import os, sys, tempfile; print(os.getcwd()); print(os.environ.get('VBOT_PROBE')); "
        "print('VBOT_PROBE_REMOVED' in os.environ); print(repr(sys.stdin.read())); "
        "print(os.environ['VBOT_SCRATCH_DIR']); print(tempfile.gettempdir())"
    )
    command = "\n".join(
        [
            "cmd /c cd",
            f"& '{sys.executable}' -c \"{probe}\"",
            "[Environment]::CurrentDirectory",
            "(Get-Location).Path",
            "Get-Content relative.txt",
        ]
    )
    manager = CommandManager(
        FakeSink(),
        temporary_files=TemporaryFileManager(tmp_path / "data"),
        launcher=PipeLauncher(warm=True, start=start),
    )

    async def run(
        text: str, cwd: Path, request_changes: dict[str, str | None]
    ) -> tuple[int, int | None, str]:
        handle = await manager.launch(
            OWNER,
            argv,
            command=text,
            description=None,
            cwd=cwd,
            env=base,
            origin_run_id="run-a",
            formatter=format_report,
            permissions=PermissionBoundary.UNRESTRICTED,
            request=powershell_request(text, str(cwd), request_changes),
        )
        assert await manager.wait(handle.command_id, seconds=60) == "ended"
        report = manager.report(handle.command_id)
        assert report.powershell_error is False
        transcript = report.transcript
        output = "".join(f"{line}\n" for line in (*transcript.head, *transcript.tail))
        return handle.pid, report.exit_code, output

    try:
        await run(
            "'first'",
            tmp_path,
            {
                **changes,
                "VBOT_SCRATCH_DIR": str(first_own),
                "TEMP": str(first_own / "tmp"),
                "TMP": str(first_own / "tmp"),
                "TMPDIR": str(first_own / "tmp"),
            },
        )
        for _attempt in range(1000):
            if len(started) == 3:
                break
            await asyncio.sleep(0.01)
        assert len(started) == 3, "the warm shells did not start"

        pid, exit_code, output = await run(command, workdir, changes)
    finally:
        await manager.aclose()

    assert pid == started[1].pid, "the command did not claim the warm shell"
    assert exit_code == 0, output
    assert output.splitlines() == [
        str(workdir),
        str(workdir),
        "ä b",
        "False",
        "''",
        str(own),
        str(own / "tmp"),
        str(workdir),
        str(workdir),
        "relative-sentinel",
    ], output

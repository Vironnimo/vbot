"""Real process trees, pipes, Job containment and external termination."""

from __future__ import annotations

import asyncio
import gc
import os
import subprocess
import sys
import time
import weakref
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import psutil  # type: ignore[import-untyped]
import pytest
import pytest_asyncio

from core.permissions import PermissionBoundary
from core.storage.temp_files import TemporaryFileManager
from core.tools.command_manager import (
    CommandManager,
)
from core.tools.process_tree import (
    track_process_tree,
)
from tests.core.tools.command_manager_helpers import (
    OWNER,
    FakeSink,
    format_report,
)

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects")


@pytest_asyncio.fixture
async def real_manager(tmp_path: Path) -> AsyncIterator[tuple[CommandManager, FakeSink]]:
    sink = FakeSink()
    manager = CommandManager(
        sink,
        temporary_files=TemporaryFileManager(tmp_path / "data"),
        process_tracker=track_process_tree,
        monotonic=lambda: time.monotonic() * 10,
        sleep=lambda seconds: asyncio.sleep(seconds / 10),
    )
    try:
        yield manager, sink
    finally:
        await manager.aclose()


# A virtual environment's python.exe on Windows is a launcher that starts the base
# interpreter as its child; the base interpreter keeps the process tree exact.
_PYTHON = getattr(sys, "_base_executable", None) or sys.executable


async def _launch_real(manager: CommandManager, tmp_path: Path, *argv: str) -> tuple[str, int]:
    handle = await manager.launch(
        OWNER,
        argv,
        command=" ".join(argv),
        description=None,
        cwd=tmp_path,
        env=_environment(),
        origin_run_id="run-a",
        formatter=format_report,
        permissions=PermissionBoundary.UNRESTRICTED,
    )
    return handle.command_id, handle.pid


def _environment() -> dict[str, str]:
    return {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}


async def _printed(manager: CommandManager, command_id: str, count: int) -> list[str]:
    """The first *count* words the command printed, once it printed them."""
    for _attempt in range(1000):
        words = manager.latest_output(command_id, 10).split()
        if len(words) >= count:
            return words[:count]
        await asyncio.sleep(0.01)
    raise AssertionError(f"the command printed fewer than {count} words")


async def _assert_processes_exited(processes: list[psutil.Process]) -> None:
    # Job accounting and pipe EOF can precede Windows' final process-handle signal.
    # Keep the observed identities and wait off the Event Loop for that signal.
    _gone, alive = await asyncio.to_thread(psutil.wait_procs, processes, timeout=5)
    assert not alive


# The root starts a child at once, which starts a grandchild at once; each prints
# the id of the process it started.
_SLEEP = "import time; time.sleep(60)"


_GRANDCHILD = (
    f"import subprocess, sys, time; g = subprocess.Popen([sys.executable, '-c', {_SLEEP!r}]); "
    "print(g.pid, flush=True); time.sleep(60)"
)


_CHAIN = (
    f"import subprocess, sys; c = subprocess.Popen([sys.executable, '-c', {_GRANDCHILD!r}]); "
    "print(c.pid, flush=True); c.wait()"
)


# The root starts a child that starts a grandchild and exits: the grandchild is
# an orphan outside the root's descendants, still in the command's Job.
_ORPHAN_PARENT = (
    f"import subprocess, sys; g = subprocess.Popen([sys.executable, '-c', {_SLEEP!r}]); "
    "print(g.pid, flush=True)"
)


_ORPHANING = (
    f"import subprocess, sys, time; subprocess.run([sys.executable, '-c', {_ORPHAN_PARENT!r}]); "
    "print('orphaned', flush=True); time.sleep(60)"
)


@pytest.mark.asyncio
async def test_a_command_gets_no_input_and_no_terminal(
    real_manager: tuple[CommandManager, FakeSink], tmp_path: Path
) -> None:
    manager, _sink = real_manager
    program = (
        "import sys; data = sys.stdin.read(); "
        "print(repr(data), sys.stdin.isatty(), sys.stdout.isatty(), sys.stderr.isatty()); "
        "sys.stderr.write('on stderr\\n')"
    )
    command_id, _pid = await _launch_real(manager, tmp_path, _PYTHON, "-c", program)

    assert await manager.wait(command_id, seconds=30) == "ended"
    report = manager.report(command_id)

    assert report.transcript.head == ("'' False False False", "on stderr")
    assert (report.status, report.exit_code) == ("completed", 0)


@windows_only
@pytest.mark.asyncio
async def test_a_stop_kills_every_process_the_job_contains(
    real_manager: tuple[CommandManager, FakeSink], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _sink = real_manager
    loop = asyncio.get_running_loop()
    connect = loop.connect_read_pipe
    pipes: list[weakref.ReferenceType[asyncio.ReadTransport]] = []

    async def watch_pipe(*args: Any, **kwargs: Any) -> Any:
        transport, protocol = await connect(*args, **kwargs)
        pipes.append(weakref.ref(transport))
        return transport, protocol

    monkeypatch.setattr(loop, "connect_read_pipe", watch_pipe)
    command_id, root = await _launch_real(manager, tmp_path, _PYTHON, "-c", _CHAIN)
    pids = [root, *map(int, await _printed(manager, command_id, 2))]
    processes = [psutil.Process(pid) for pid in pids]

    # The retained report must not keep Windows pipe buffers, even until GC.
    enabled = gc.isenabled()
    gc.disable()
    try:
        report = await manager.stop(command_id, "user")
        await _assert_processes_exited(processes)
        assert pipes and all(pipe() is None for pipe in pipes)
    finally:
        if enabled:
            gc.enable()

    assert (report.status, report.finished) == ("stopped", True)
    assert manager.report(command_id).transcript == report.transcript


@windows_only
@pytest.mark.asyncio
async def test_a_tree_kill_from_outside_ends_the_command_like_any_end(
    real_manager: tuple[CommandManager, FakeSink], tmp_path: Path
) -> None:
    manager, sink = real_manager
    command_id, root = await _launch_real(manager, tmp_path, _PYTHON, "-c", _CHAIN)
    manager.to_background(command_id, deliver=True)
    pids = [root, *map(int, await _printed(manager, command_id, 2))]
    processes = [psutil.Process(pid) for pid in pids]

    killed = await asyncio.to_thread(
        subprocess.run, ["taskkill", "/PID", str(root), "/T", "/F"], capture_output=True
    )

    assert killed.returncode == 0
    assert await manager.wait(command_id, seconds=30) == "ended"
    report = manager.report(command_id)
    assert (report.status, report.exit_code, report.stop_reason) == ("failed", 1, None)
    await _assert_processes_exited(processes)
    assert sink.bodies == [format_report(report)]


@windows_only
@pytest.mark.asyncio
async def test_an_orphan_the_tree_kill_misses_is_reported_and_stopped(
    real_manager: tuple[CommandManager, FakeSink], tmp_path: Path
) -> None:
    manager, _sink = real_manager
    command_id, root = await _launch_real(manager, tmp_path, _PYTHON, "-c", _ORPHANING)
    printed, _orphaned = await _printed(manager, command_id, 2)
    orphan = int(printed)
    orphan_process = psutil.Process(orphan)

    await asyncio.to_thread(
        subprocess.run, ["taskkill", "/PID", str(root), "/T", "/F"], capture_output=True
    )

    assert await manager.wait(command_id, seconds=30) == "ended"
    report = manager.report(command_id)
    assert (report.exit_code, report.finished) == (1, False)
    assert [process.pid for process in report.still_running] == [orphan]
    report = await manager.stop(command_id, "agent")
    assert report.finished
    await _assert_processes_exited([orphan_process])

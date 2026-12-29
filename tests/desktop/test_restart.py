"""Desktop update restart: relaunch contract, successor request and the handoff."""

from __future__ import annotations

import json
import math
import os
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, override
from unittest.mock import Mock

import psutil  # type: ignore[import-untyped]
import pytest

from desktop import restart
from desktop.restart import (
    DesktopRestart,
    RelaunchContract,
    RestartError,
    RestartRequest,
    WindowPlacement,
)

# A native absolute installation root: a drive path on Windows, a POSIX path elsewhere.
ROOT = Path(Path.cwd().anchor, "vBot")
VERSION_FILE = str(ROOT / "active-version")
COMMAND = (str(ROOT / "vBot.GUI.exe"), "desktop")


def _contract(tmp_path: Path, active: str = "v1") -> RelaunchContract:
    version_file = tmp_path / "active-version"
    version_file.write_text(f"{active}\n", encoding="ascii")
    return RelaunchContract(version_file, "v1", COMMAND)


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ({"version_file": VERSION_FILE, "version": "v1", "command": COMMAND}, True),
        ({"version_file": "active-version", "version": "v1", "command": COMMAND}, False),
        ({"version_file": VERSION_FILE, "version": "../v1", "command": COMMAND}, False),
        ({"version_file": VERSION_FILE, "version": "v1", "command": []}, False),
        ({"version_file": VERSION_FILE, "version": "v1", "command": ["x"]}, False),
        ("not json", False),
    ],
    ids=["valid", "relative-file", "unsafe-version", "no-command", "relative-command", "garbage"],
)
def test_only_a_complete_relaunch_contract_enables_restarts(value: Any, valid: bool) -> None:
    raw = value if isinstance(value, str) else json.dumps(value)

    contract = restart.relaunch_contract({restart.RELAUNCH_ENV: raw})

    assert (contract is not None) is valid
    if contract is not None:
        assert contract.version == "v1"
        assert contract.command == COMMAND
    assert restart.relaunch_contract({}) is None


@pytest.mark.parametrize(
    "bad_server", [{"host": "pi.lan", "port": 0}, {"host": "https://pi.lan/app", "port": 443}]
)
def test_the_successor_takes_the_request_once_and_drops_invalid_parts(
    tmp_path: Path, bad_server: dict[str, Any]
) -> None:
    request = RestartRequest(
        nonce="a" * 32,
        server=("pi.lan", 9000),
        location="#settings/desktop",
        placement=WindowPlacement("normal", 1200, 800, 40, 60),
    )
    restart.write_restart_request(tmp_path, request, created_at=1000.0)

    assert (
        restart.take_restart_request(tmp_path, now=1100.0, expected_nonce=request.nonce) == request
    )
    assert restart.take_restart_request(tmp_path, now=1100.0) is None

    path = tmp_path / restart.RESTART_REQUEST_FILE_NAME
    path.write_text(
        json.dumps(
            {
                "created_at": 1000.0,
                "nonce": "b" * 32,
                "server": bad_server,
                "location": "#has space",
                "window": {"state": "minimized", "width": 900, "height": 700, "x": -32000},
            }
        ),
        encoding="utf-8",
    )
    assert restart.take_restart_request(tmp_path, now=1000.0) == RestartRequest(
        nonce="b" * 32, placement=WindowPlacement("minimized", 900, 700)
    )

    path.write_text(
        json.dumps(
            {
                "created_at": 1000.0,
                "nonce": "c" * 32,
                "server": {"host": "pi.lan", "port": 9000},
                "window": {"state": [], "width": 900, "height": 700},
            }
        ),
        encoding="utf-8",
    )
    assert restart.take_restart_request(tmp_path, now=1000.0) == RestartRequest(
        nonce="c" * 32, server=("pi.lan", 9000)
    )


@pytest.mark.parametrize(
    "document",
    [
        {"created_at": 1000.0},
        {"created_at": 1000.0, "nonce": "short"},
        {"created_at": 700.0, "nonce": "c" * 32},
        {"created_at": True, "nonce": "c" * 32},
        {"created_at": 10**400, "nonce": "c" * 32},
    ],
    ids=["no-nonce", "bad-nonce", "stale", "bad-timestamp", "huge-timestamp"],
)
def test_a_stale_or_malformed_request_starts_no_handoff(
    tmp_path: Path, document: dict[str, Any]
) -> None:
    path = tmp_path / restart.RESTART_REQUEST_FILE_NAME
    path.write_text(json.dumps(document), encoding="utf-8")

    assert restart.take_restart_request(tmp_path, now=1000.0) is None
    assert not path.exists()


class FakePage:
    """A page that takes restart requests (like the WebUI) unless told otherwise.

    ``then`` runs after a taken request, as the page's own ``restartDesktop``.
    """

    def __init__(self, *, handles_restart: bool = True, deferred: bool = False) -> None:
        self.updates: list[dict[str, Any]] = []
        self.restart_requests = 0
        self.handles_restart = handles_restart
        self.deferred = deferred
        self.then: Callable[[], None] | None = None
        self.reply: Callable[[bool], None] | None = None

    def publish_update(self, status: Mapping[str, Any]) -> None:
        self.updates.append(dict(status))

    def request_restart(self, on_result: Callable[[bool], None]) -> None:
        self.restart_requests += 1
        self.reply = on_result
        if self.deferred:
            return
        on_result(self.handles_restart)
        if self.handles_restart and self.then is not None:
            self.then()


class FakeProcess:
    def __init__(self, code: int | None = None) -> None:
        self.code = code
        self.releases: list[bool] = []

    def poll(self) -> int | None:
        return self.code

    def finish(self, *, release: bool) -> None:
        self.releases.append(release)


class Harness:
    """A restart wired to fakes: a controllable clock, window and relaunch."""

    def __init__(
        self, tmp_path: Path, *, page: FakePage | None = None, close_error: bool = False
    ) -> None:
        self.tmp_path = tmp_path
        self.config = tmp_path / "config"
        self.contract = _contract(tmp_path)
        self.page = page or FakePage()
        self.now = 1000.0
        # Voice records or calibrates until then.
        self.busy_until = 0.0
        self.local_work = False
        self.close_error = close_error
        self.closed = threading.Event()
        self.launch_ready = threading.Event()
        self.released_fence = threading.Event()
        self.spawned: list[tuple[str, ...]] = []
        self.process = FakeProcess()
        self.request_on_spawn: dict[str, Any] | None = None
        self.restart = DesktopRestart(
            self.contract,
            config_directory=self.config,
            page=self.page,
            active_server=lambda: ("pi.lan", 9000),
            location=lambda: "#chat",
            placement=lambda: WindowPlacement("normal", 1200, 800, 10, 20),
            shell_busy=lambda: self.now < self.busy_until,
            close_window=self._close_window,
            automatic_hold=lambda: self.local_work,
            prepare_restart=lambda: not self.local_work,
            restart_failed=self.released_fence.set,
            spawn=self._spawn,
            clock=lambda: self.now,
            wall_clock=lambda: 5000.0,
        )

    def _spawn(self, command: tuple[str, ...], nonce: str) -> FakeProcess:
        path = self.config / restart.RESTART_REQUEST_FILE_NAME
        self.request_on_spawn = json.loads(path.read_text(encoding="utf-8"))
        assert self.request_on_spawn is not None and self.request_on_spawn["nonce"] == nonce
        self.spawned.append(command)
        self.launch_ready.set()
        return self.process

    def _close_window(self) -> None:
        if self.close_error:
            raise RuntimeError("window could not close")
        assert self.restart.window_closing()
        self.closed.set()

    def activate(self, version: str) -> None:
        path = self.contract.version_file
        previous = path.stat().st_mtime_ns
        path.write_text(f"{version}\n", encoding="ascii")
        # The watcher compares modification time and size; a same-size rewrite
        # within one file-time tick would otherwise look unchanged.
        changed = previous + 1_000_000_000
        os.utime(path, ns=(changed, changed))

    def wait_for_status(self, **expected: bool) -> None:
        for _ in range(400):
            if self.page.updates and all(
                self.page.updates[-1][key] is value for key, value in expected.items()
            ):
                return
            threading.Event().wait(0.01)
        raise AssertionError(f"status never became {expected}: {self.page.updates}")


@pytest.fixture
def harnesses(tmp_path: Path) -> Iterator[Callable[..., Harness]]:
    """Create harnesses whose handoffs still waiting end with the test."""

    created: list[Harness] = []

    def create(**kwargs: Any) -> Harness:
        harness = Harness(tmp_path, **kwargs)
        created.append(harness)
        return harness

    yield create
    for harness in created:
        harness.restart.close()


def test_a_newer_active_version_makes_the_desktop_pending(
    harnesses: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = harnesses()

    harness.restart.check()
    assert harness.restart.status() == {"pending": False, "restarting": False, "failed": False}
    with pytest.raises(RestartError) as raised:
        harness.restart.restart()
    assert raised.value.error_code == "no_update_pending"

    harness.activate("v2")
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError()))
        harness.restart.start()
    requested = threading.Event()
    harness.page.then = requested.set
    harness.restart.start()
    assert requested.wait(2)

    assert harness.restart.status()["pending"] is True
    assert harness.page.updates == [{"pending": True, "restarting": False, "failed": False}]


def test_a_requested_restart_closes_the_window_only_after_the_successor_reports(
    harnesses: Callable[..., Harness],
) -> None:
    harness = harnesses()
    harness.activate("v2")
    harness.restart.check()

    harness.restart.restart()
    harness.wait_for_status(restarting=True)
    assert harness.launch_ready.wait(2)

    assert harness.spawned == [COMMAND]
    request = harness.request_on_spawn
    assert request is not None
    assert request["server"] == {"host": "pi.lan", "port": 9000}
    assert request["location"] == "#chat"
    assert request["window"] == {"state": "normal", "width": 1200, "height": 800, "x": 10, "y": 20}
    assert not harness.closed.is_set()
    assert harness.restart.accept_handoff("not-the-nonce") is False
    assert harness.restart.accept_handoff(request["nonce"]) is True
    assert harness.closed.wait(2)
    assert harness.process.releases == [True]


@pytest.mark.parametrize("stage", ["before-pickup", "waiting-for-guard", "close-queued"])
def test_a_manual_close_cancels_the_spawned_successor(
    harnesses: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    harness = harnesses()
    queued = threading.Event()
    window_actions: list[Callable[[], None]] = []

    def on_window_thread(action: Callable[[], None]) -> None:
        window_actions.append(action)
        queued.set()
        assert harness.closed.wait(2)

    if stage == "close-queued":
        monkeypatch.setattr(harness.restart, "_on_window_thread", on_window_thread)
    harness.activate("v2")
    harness.restart.check()
    harness.restart.restart()
    assert harness.launch_ready.wait(2)
    assert harness.request_on_spawn is not None
    nonce = harness.request_on_spawn["nonce"]
    if stage != "before-pickup":
        taken = restart.take_restart_request(harness.config, now=5000, expected_nonce=nonce)
        assert taken is not None and taken.nonce == nonce
    if stage == "close-queued":
        assert harness.restart.accept_handoff(nonce)
        assert queued.wait(2)

    try:
        assert harness.restart.window_closing()  # The user closed the window on its GUI thread.
        for action in window_actions:
            action()
        assert not harness.closed.is_set()
        harness.restart.close()
        assert harness.process.releases == [False]
        assert not (harness.config / restart.RESTART_REQUEST_FILE_NAME).exists()
    finally:
        harness.closed.set()


class ExpiringProcess(FakeProcess):
    """A relaunch that keeps running while the handoff deadline passes."""

    def __init__(self, harness: Harness) -> None:
        super().__init__()
        self.harness = harness

    @override
    def poll(self) -> int | None:
        self.harness.now += restart.HANDOFF_TIMEOUT_SECONDS
        return None


@pytest.mark.parametrize("failure", ["thread-start", "exit-code", "timeout", "close-window"])
def test_a_failed_handoff_keeps_the_window_and_retries_after_a_growing_delay(
    harnesses: Callable[..., Harness], failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = harnesses(close_error=failure == "close-window", page=FakePage(deferred=True))
    harness.activate("v2")
    harness.restart.check()
    if failure == "thread-start":
        original_start = threading.Thread.start

        def start(thread: threading.Thread) -> None:
            if thread.name == "vbot-desktop-handoff":
                raise RuntimeError("worker unavailable")
            original_start(thread)

        monkeypatch.setattr(threading.Thread, "start", start)
    elif failure == "exit-code":
        harness.process = FakeProcess(1)
    elif failure == "timeout":
        harness.process = ExpiringProcess(harness)

    for delay in (restart.FAILED_RETRY_SECONDS, 2 * restart.FAILED_RETRY_SECONDS):
        harness.launch_ready.clear()
        harness.released_fence.clear()
        harness.restart.restart()
        if failure == "close-window":
            assert harness.launch_ready.wait(2)
            request = harness.request_on_spawn
            assert request is not None and harness.restart.accept_handoff(request["nonce"])
        harness.wait_for_status(restarting=False, failed=True)

        if failure == "thread-start":
            assert not harness.spawned
        else:
            assert harness.process.releases[-1] is False
        assert harness.released_fence.is_set()
        assert not harness.closed.is_set()
        assert not (harness.config / restart.RESTART_REQUEST_FILE_NAME).exists()
        assert harness.restart.status() == {"pending": True, "restarting": False, "failed": True}
        asked = harness.page.restart_requests
        assert harness.page.reply is not None
        harness.page.reply(False)
        assert harness.restart.status()["restarting"] is False
        harness.now += delay - 1
        harness.restart.check()
        assert harness.page.restart_requests == asked
        harness.now += 1
        harness.restart.check()
        assert harness.page.restart_requests == asked + 1


@pytest.mark.parametrize(
    ("handles", "restarts_itself", "restarts_after"),
    [
        (False, False, 0.0),
        (True, True, 0.0),
        (True, False, restart.RESTART_GRACE_SECONDS),
    ],
    ids=["unhandled-request", "page-restarts", "page-does-not-restart"],
)
def test_a_pending_desktop_asks_the_page_once_and_restarts_right_away(
    harnesses: Callable[..., Harness],
    handles: bool,
    restarts_itself: bool,
    restarts_after: float,
) -> None:
    harness = harnesses(page=FakePage(handles_restart=handles))
    if restarts_itself:
        harness.page.then = harness.restart.restart
    harness.activate("v2")

    harness.restart.check()
    assert harness.page.restart_requests == 1
    if restarts_after:
        harness.now += restarts_after - 1
        harness.restart.check()
        assert harness.restart.status()["restarting"] is False
        harness.now += 1
        harness.restart.check()

    assert harness.restart.status()["restarting"] is True
    assert harness.page.restart_requests == 1


@pytest.mark.parametrize(
    ("busy_for", "asked_after"),
    [(5.0, 5.0), (math.inf, restart.RESTART_GRACE_SECONDS)],
    ids=["voice-finishes", "voice-outlasts-the-grace"],
)
def test_voice_in_use_delays_the_restart_only_until_it_ends_or_the_grace_runs_out(
    harnesses: Callable[..., Harness], busy_for: float, asked_after: float
) -> None:
    harness = harnesses()
    harness.busy_until = harness.now + busy_for
    harness.activate("v2")

    harness.restart.check()
    assert harness.restart.status()["pending"] is True
    harness.now += asked_after - 1
    harness.restart.check()
    assert harness.page.restart_requests == 0

    harness.now += 1
    harness.restart.check()

    assert harness.page.restart_requests == 1


def test_local_terminal_work_holds_updates_until_the_programs_finish(
    harnesses: Callable[..., Harness],
) -> None:
    harness = harnesses()
    harness.local_work = True
    harness.activate("v2")
    harness.restart.check()
    harness.now += 3600
    harness.restart.check()
    assert harness.restart.status()["pending"] is True
    assert harness.page.restart_requests == 0
    assert harness.spawned == []
    with pytest.raises(RestartError) as raised:
        harness.restart.restart()
    assert raised.value.error_code == "computer_terminals_running"
    harness.local_work = False
    harness.restart.check()
    assert harness.page.restart_requests == 1


@pytest.mark.parametrize("stage", ["waiting_for_page", "reading_window_state"])
def test_closing_discards_a_pending_page_restart(
    harnesses: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    harness = harnesses(page=FakePage(deferred=True))
    harness.activate("v2")
    harness.restart.check()
    if stage == "waiting_for_page":
        harness.restart.close()
        assert harness.page.reply is not None
        harness.page.reply(False)
        assert harness.restart.status()["restarting"] is False
    else:
        entered, release = threading.Event(), threading.Event()
        workers = []

        def read_placement() -> WindowPlacement | None:
            workers.append(threading.current_thread())
            entered.set()
            assert release.wait(2)
            return None

        monkeypatch.setattr(harness.restart, "_placement", read_placement)
        harness.restart.restart()
        try:
            assert entered.wait(2)
            harness.restart.close()
        finally:
            release.set()
            for worker in workers:
                worker.join(2)
                assert not worker.is_alive()

    with pytest.raises(RestartError) as raised:
        harness.restart.restart()
    assert raised.value.error_code == "restart_unavailable"
    assert harness.spawned == []
    assert not (harness.config / restart.RESTART_REQUEST_FILE_NAME).exists()


def test_a_successor_failure_only_delays_its_own_version(harnesses: Callable[..., Harness]) -> None:
    harness = harnesses()
    harness.activate("v2")
    harness.restart.check()
    harness.restart.restart()
    assert harness.launch_ready.wait(2)

    harness.activate("v3")
    harness.restart.check()
    harness.process.code = 1
    assert harness.released_fence.wait(2)
    assert harness.restart.status() == {"pending": True, "restarting": False, "failed": False}
    harness.restart.check()
    assert harness.page.restart_requests == 2


@pytest.mark.skipif(sys.platform != "win32", reason="Installed Windows Desktop process handoff")
@pytest.mark.parametrize("release", [False, True], ids=["quit", "hand-over"])
def test_the_desktop_owns_the_successor_after_its_bootstrap_exits(release: bool) -> None:
    # The stable bootstrap launches the actual Desktop and exits. A pipe to
    # the bootstrap or its exit status alone cannot cancel the waiting child.
    successor_code = r"""
import os, socket, subprocess, sys
from core.utils.processes import _windows_immediate_job

with socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=5) as connection:
    with connection.makefile("rwb", buffering=0) as stream:
        stream.write(f"{os.getpid()} {os.environ['VBOT_DESKTOP_HANDOFF']}\n".encode())
        if stream.readline() == b"go\n":
            later = subprocess.Popen(
                [sys.executable, "-c", "import sys;sys.stdin.buffer.read(1)"], stdin=subprocess.PIPE
            )
            try:
                members, _ = _windows_immediate_job()
                stream.write(f"{later.pid in members}\n".encode())
            finally:
                later.communicate(b"x")
"""
    bootstrap_code = """
import subprocess, sys
from core.utils.processes import subprocess_creation_flags

subprocess.Popen(
    [sys.executable, "-c", sys.argv[1], sys.argv[2]],
    creationflags=subprocess_creation_flags(new_process_group=True, breakaway=True),
)
"""
    nonce = "a" * 32
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(5)
        command = (
            # Like the installed runtime, run the interpreter directly. The
            # Windows venv redirector wraps its interpreter in a Job of its own.
            getattr(sys, "_base_executable", sys.executable),
            "-c",
            bootstrap_code,
            successor_code,
            str(listener.getsockname()[1]),
        )
        process = restart._spawn(command, nonce)
        finished = False
        try:
            connection, _ = listener.accept()
            with connection, connection.makefile("rwb", buffering=0) as stream:
                connection.settimeout(5)
                pid, inherited_nonce = stream.readline().decode().split()
                assert inherited_nonce == nonce
                successor = psutil.Process(int(pid))
                deadline = time.monotonic() + 5
                while process.poll() is None:
                    assert time.monotonic() < deadline, "the bootstrap failed to exit"
                    threading.Event().wait(0.01)
                assert process.poll() == 0
                process.finish(release=release)
                finished = True
                if release:
                    stream.write(b"go\n")
                    # The released Desktop is alive and its next child left the Job.
                    assert stream.readline() == b"False\n"
                successor.wait(timeout=5)
        finally:
            if not finished:
                process.finish(release=False)

"""Smoke test of the live-testing environment script (``scripts/test-env.py``).

Besides the smoke test, the fake Provider stop guard keeps its own test: the script terminates
processes by PID and must never kill an unrelated process that reused that PID.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _load_test_env_module() -> ModuleType:
    module_path = PROJECT_ROOT / "scripts" / "test-env.py"
    spec = importlib.util.spec_from_file_location("test_env", module_path)
    if spec is None or spec.loader is None:
        raise AssertionError(f"Unable to load module from {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TEST_ENV = _load_test_env_module()


@pytest.mark.parametrize(
    ("reuse", "server_exit"),
    [(False, 0), (False, 1), (True, 1)],
)
def test_start_rolls_back_only_the_provider_it_launched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reuse: bool, server_exit: int
) -> None:
    settings = json.loads(
        (PROJECT_ROOT / "scripts" / "fake-provider-settings.json").read_text(encoding="utf-8")
    )
    settings["providers"]["custom"]["fake"]["base_url"] = "http://127.0.0.1:18422/v1"
    (tmp_path / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["test-env.py", "start", "--port", "8422", "--data-dir", str(tmp_path)]
    )
    pid_path = tmp_path.resolve() / "processes" / "fake-provider.pid"
    if reuse:
        pid_path.parent.mkdir()
        pid_path.write_text(json.dumps({"pid": 4321, "create_time": 1234.5}), encoding="utf-8")

    calls: list[str] = []
    command = ["node", str(TEST_ENV.FAKE_PROVIDER_ENTRY), str(pid_path)]
    child = SimpleNamespace(
        pid=4321,
        create_time=lambda: 1234.5,
        cmdline=lambda: command,
        terminate=lambda: calls.append("terminate"),
        wait=lambda *, timeout: None,
        poll=lambda: None,
    )

    def spawn(args: list[str], *, env: dict[str, str], **_kwargs: Any) -> object:
        assert args == command
        assert env["VBOT_FAKE_PROVIDER_PORT"] == "18422"
        calls.append("provider")
        return child

    def start_server(instance: Any) -> int:
        assert instance.port == 8422
        assert instance.data_dir == tmp_path.resolve()
        assert json.loads(pid_path.read_text(encoding="utf-8"))["pid"] == child.pid
        calls.append("server")
        return server_exit

    monkeypatch.setattr(TEST_ENV, "build_frontend", lambda: 0)
    monkeypatch.setattr(TEST_ENV.shutil, "which", lambda _name: "node")
    monkeypatch.setattr(TEST_ENV, "is_port_bound", lambda _port: False)
    monkeypatch.setattr(TEST_ENV, "_fake_provider_is_ready", lambda _instance, *, pid: pid == 4321)
    monkeypatch.setattr(TEST_ENV.psutil, "Process", lambda _pid: child)
    monkeypatch.setattr(TEST_ENV.subprocess, "Popen", spawn)
    monkeypatch.setattr(TEST_ENV, "start_server", start_server)

    assert TEST_ENV.main() == server_exit
    expected = ["server"] if reuse else ["provider", "server"]
    rollback = bool(server_exit and not reuse)
    if rollback:
        expected.append("terminate")
    assert calls == expected
    assert pid_path.exists() is not rollback


@pytest.mark.parametrize(
    ("create_time", "command", "configured", "stopped"),
    [
        pytest.param(1234.5, ["node", "{entry}"], True, True, id="legacy-owned-process"),
        pytest.param(1234.5, ["node", "{entry}", "{pid}"], False, True, id="removed-settings"),
        pytest.param(9999.0, ["node", "{entry}"], True, False, id="reused-pid"),
        pytest.param(1234.5, None, True, False, id="protected-process"),
        pytest.param(1234.5, None, False, True, id="stale-protected-pid"),
        pytest.param(float("nan"), ["node", "{entry}"], True, False, id="invalid-time"),
        pytest.param(
            1234.5, ["node", "{entry}", "other.pid"], True, False, id="another-data-directory"
        ),
        pytest.param(1234.5, ["node", "other.js", "{entry}"], True, False, id="another-script"),
    ],
)
def test_stop_terminates_only_the_fake_provider_process_it_started(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    create_time: float,
    command: list[str] | None,
    configured: bool,
    stopped: bool,
) -> None:
    provider = TEST_ENV.FakeProviderInstance(
        host="127.0.0.1",
        port=18422,
        pid_path=tmp_path / "processes" / "fake-provider.pid",
        log_path=tmp_path / "processes" / "fake-provider.log",
    )
    provider.pid_path.parent.mkdir(parents=True)
    provider.pid_path.write_text(
        json.dumps({"pid": 4321, "create_time": create_time}), encoding="utf-8"
    )
    terminated: list[int] = []

    def arguments() -> list[str]:
        if command is None:
            raise TEST_ENV.psutil.AccessDenied(4321)
        return [
            arg.format(entry=TEST_ENV.FAKE_PROVIDER_ENTRY, pid=provider.pid_path) for arg in command
        ]

    def wait(*, timeout: float) -> None:
        return None

    process: Any = SimpleNamespace(
        create_time=lambda: 1234.5,
        cmdline=arguments,
        terminate=lambda: terminated.append(4321),
        wait=wait,
    )
    monkeypatch.setattr(TEST_ENV.psutil, "Process", lambda _pid: process)
    monkeypatch.setattr(
        TEST_ENV, "_resolve_fake_provider", lambda _server: provider if configured else None
    )
    monkeypatch.setattr(TEST_ENV, "_fake_provider_is_ready", lambda _instance: not terminated)
    monkeypatch.setattr(TEST_ENV, "is_port_bound", lambda _port: True)

    assert TEST_ENV.stop_fake_provider(SimpleNamespace(data_dir=tmp_path)) is stopped
    assert terminated == ([4321] if stopped and command is not None else [])
    assert provider.pid_path.exists() is not stopped


@pytest.mark.parametrize(
    ("ok", "message", "exit_code"),
    [
        pytest.param(True, "not running", 0, id="not-running"),
        # Worktree cleanup must not be blocked by an unrelated program on the recorded port.
        pytest.param(False, "port occupied by non-vBot process", 0, id="foreign-occupant"),
        pytest.param(False, "vBot process not found", 1, id="failure"),
    ],
)
def test_stop_reports_only_a_server_it_could_not_stop_as_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ok: bool, message: str, exit_code: int
) -> None:
    def stop_server(instance: object) -> Any:
        return SimpleNamespace(
            ok=ok, message=message, instance=instance, health=None, webui=None, log_path=None
        )

    monkeypatch.setattr(TEST_ENV, "stop_server_command", stop_server)

    monkeypatch.setattr(
        sys, "argv", ["test-env.py", "stop", "--port", "8422", "--data-dir", str(tmp_path)]
    )
    assert TEST_ENV.main() == exit_code

"""Tests for the ``vbot`` entry point: local commands, server lifecycle and update output."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from cli import _commands
from cli import main as cli_main
from cli.server_management import (
    UNRECORDED_SERVER_MESSAGE,
    UNRESPONSIVE_LISTENER_MESSAGE,
    UNRESPONSIVE_SERVER_MESSAGE,
    CommandResult,
    HealthProbeResult,
    ServerInstance,
    WebUIProbeResult,
)
from core.utils.config import VBOT_ROOT, Config
from core.utils.errors import ConfigError
from tests.cli.cli_test_support import make_instance

TARGET_FLAGS = ("--host", "localhost", "--port", "8765", "--data-dir", "data")
FLAGGED_TARGET = {"host": "localhost", "port": 8765, "data_dir": "data"}
DEFAULT_TARGET = {"host": "127.0.0.1", "port": None, "data_dir": None}
CONFLICT = "port occupied by non-vBot process"
VBOT_HEALTH = HealthProbeResult(reachable=True, is_vbot=True, status_code=200)
FOREIGN_HEALTH = HealthProbeResult(reachable=True, is_vbot=False, status_code=200)


@pytest.mark.parametrize("interactive", [True, False])
def test_tui_opens_only_in_an_interactive_terminal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    interactive: bool,
) -> None:
    calls: list[dict[str, Any]] = []
    instance = make_instance(tmp_path)

    async def open_tui(**kwargs: Any) -> int:
        calls.append(kwargs)
        return 0

    monkeypatch.setattr("cli.tui.run_tui", open_tui)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: interactive)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: interactive)
    result = cli_main.run(
        ["tui", "--agent", "coder@vbot", "--session", "session-one"],
        resolve=lambda **_kwargs: instance,
    )
    output = capsys.readouterr()
    if interactive:
        assert result == 0
        assert calls == [
            {
                "target": instance,
                "agent_id": "coder@vbot",
                "session_id": "session-one",
                "project_id": None,
                "ssh_directory": None,
            }
        ]
        assert not output.out and not output.err
    else:
        assert result == 2 and not calls
        assert "interactive terminal" in output.out and "vbot chat" in output.out


def test_tui_help_keeps_interaction_separate_from_one_shot_chat(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli_main.run(["tui", "--help"])
    assert exit_info.value.code == 0
    output = capsys.readouterr().out
    assert "full-screen" in output and "vbot chat" in output
    assert "--agent" in output and "--session" in output and "--project" in output


@pytest.mark.parametrize("prefix", [False, True])
def test_home_prints_app_and_data_directories_without_a_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prefix: bool,
) -> None:
    monkeypatch.chdir(tmp_path)

    def fail_resolve(**kwargs: object) -> ServerInstance:
        raise AssertionError(f"home must not resolve a server: {kwargs}")

    argv = (
        ["--data-dir", "runtime-data", "home"] if prefix else ["home", "--data-dir", "runtime-data"]
    )
    exit_code = cli_main.run(argv, resolve=fail_resolve)

    assert exit_code == 0
    assert capsys.readouterr().out.splitlines() == [
        f"vbot_root: {VBOT_ROOT}",
        f"data_dir: {tmp_path / 'runtime-data'}",
    ]
    assert cli_main.run([*argv, "--json"], resolve=fail_resolve) == 0
    assert json.loads(capsys.readouterr().out) == {
        "ok": True,
        "result": {"vbot_root": str(VBOT_ROOT), "data_dir": str(tmp_path / "runtime-data")},
    }


@pytest.mark.parametrize(
    "argv",
    [["update"], ["uninstall", "--all", "--yes"], ["autostart", "enable"]],
    ids=lambda argv: argv[0],
)
def test_a_development_checkout_refuses_installation_lifecycle_commands(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_resolve(**kwargs: object) -> ServerInstance:
        raise AssertionError(f"a development checkout has no installation: {kwargs}")

    exit_code = cli_main.run(argv, resolve=fail_resolve)

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "development checkout" in captured.out + captured.err


@pytest.mark.parametrize(
    "flags",
    [
        pytest.param(("--host", "192.168.1.50", "--port", "8500"), id="explicit-target"),
        pytest.param((), id="recorded-target"),
    ],
)
@pytest.mark.parametrize("prefix", [False, True])
def test_desktop_forwards_only_the_supplied_target_flags(
    capsys: pytest.CaptureFixture[str], flags: tuple[str, ...], prefix: bool
) -> None:
    launches: list[list[str]] = []

    def launch(launch_argv: Sequence[str]) -> None:
        launches.append(list(launch_argv))

    argv = [*flags, "desktop"] if prefix else ["desktop", *flags]
    exit_code = cli_main.run(argv, launch_desktop_fn=launch)

    assert exit_code == 0
    # The Desktop signs in to this computer's own server like the CLI does.
    data_dir = str(Config().data_dir.expanduser().resolve())
    assert launches == [[*flags, "--server-data-dir", data_dir]]
    assert capsys.readouterr().out.strip()


@pytest.mark.parametrize(
    ("name", "flags", "target", "label"),
    [
        pytest.param("dev", (), ["--host", "127.0.0.1", "--port", "22399"], "dev", id="primary"),
        pytest.param(
            "my-task",
            ("--port", "8500"),
            ["--port", "8500"],
            "dev · my-task",
            id="worktree-explicit-target",
        ),
        pytest.param(
            "task-" + "x" * 60,
            (),
            ["--host", "127.0.0.1", "--port", "22399"],
            "dev · task-" + "x" * 53,
            id="long-worktree-name",
        ),
    ],
)
def test_desktop_in_a_development_checkout_opens_its_own_server_beside_the_installed_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    flags: tuple[str, ...],
    target: list[str],
    label: str,
) -> None:
    from desktop.main import parse_args as parse_desktop_args

    data_dir = tmp_path / name
    data_dir.mkdir()
    (data_dir / "settings.json").write_text(
        '{"format_version": 1, "server_port": 22399}', encoding="utf-8"
    )
    monkeypatch.setenv("VBOT_DATA_DIR", str(data_dir))
    monkeypatch.setattr("cli._dispatch_lifecycle.checkout_data_dir", lambda: data_dir)
    launches: list[list[str]] = []

    def launch(launch_argv: Sequence[str]) -> None:
        launches.append(list(launch_argv))

    exit_code = cli_main.run(["desktop", *flags], launch_desktop_fn=launch)

    assert exit_code == 0
    assert parse_desktop_args(launches[0]).label == label
    resolved = data_dir.resolve()
    assert launches == [
        [
            *target,
            "--server-data-dir",
            str(resolved),
            "--config-dir",
            str(resolved / "desktop"),
            "--label",
            label,
        ]
    ]


def test_desktop_reports_a_launcher_failure(capsys: pytest.CaptureFixture[str]) -> None:
    def launch(launch_argv: Sequence[str]) -> None:
        raise RuntimeError("pywebview is required to run vBot Desktop")

    exit_code = cli_main.run(["desktop"], launch_desktop_fn=launch)

    assert exit_code == 1
    output = capsys.readouterr().out
    assert output.startswith("error:")
    assert "pywebview is required to run vBot Desktop" in output


URL = "http://127.0.0.1:8420"


@pytest.mark.parametrize(
    ("command", "flags", "target", "result", "code", "shown", "completion"),
    [
        pytest.param(
            "start",
            TARGET_FLAGS,
            FLAGGED_TARGET,
            {
                "message": "started",
                "health": VBOT_HEALTH,
                "webui": WebUIProbeResult(available=False, status_code=404),
            },
            0,
            ("result: started", "running: yes", "webui: unavailable"),
            f"[WARN] The vBot server started successfully and is healthy at {URL}. "
            "The WebUI is unavailable.",
            id="started-without-webui",
        ),
        pytest.param(
            "start",
            (),
            DEFAULT_TARGET,
            {
                "ok": False,
                "message": "server readiness timed out",
                "health": HealthProbeResult(reachable=False, is_vbot=False, error="ConnectError"),
            },
            1,
            ("result: server readiness timed out", "running: no"),
            f"[ERROR] Could not start the vBot server at {URL}: server readiness timed out.",
            id="start-timed-out",
        ),
        pytest.param(
            "start",
            (),
            DEFAULT_TARGET,
            {
                "ok": False,
                "message": UNRESPONSIVE_SERVER_MESSAGE,
                "health": HealthProbeResult(reachable=False, is_vbot=False, error="ConnectError"),
            },
            1,
            ("running: unknown",),
            f"[ERROR] Could not start the vBot server at {URL}: {UNRESPONSIVE_SERVER_MESSAGE}.",
            id="start-live-process-without-listener",
        ),
        pytest.param(
            "start",
            (),
            DEFAULT_TARGET,
            {"ok": False, "message": CONFLICT, "health": FOREIGN_HEALTH},
            1,
            (f"conflict: {CONFLICT}",),
            f"[ERROR] Could not start the vBot server at {URL}: {CONFLICT}.",
            id="start-conflict",
        ),
        pytest.param(
            "stop",
            TARGET_FLAGS,
            FLAGGED_TARGET,
            {"message": "stopped"},
            0,
            ("result: stopped",),
            f"[OK] The vBot server stopped successfully at {URL}.",
            id="stopped",
        ),
        pytest.param(
            "stop",
            (),
            DEFAULT_TARGET,
            {
                "ok": False,
                "message": CONFLICT,
                "health": FOREIGN_HEALTH,
                "process_id": 123,
                "forced": True,
            },
            1,
            ("process_id: 123", "forced: true", f"conflict: {CONFLICT}"),
            f"[ERROR] Could not stop the vBot server at {URL}: {CONFLICT}.",
            id="stop-conflict",
        ),
        pytest.param(
            "status",
            TARGET_FLAGS,
            FLAGGED_TARGET,
            {
                "message": "running",
                "health": VBOT_HEALTH,
                "webui": WebUIProbeResult(available=True, status_code=200),
            },
            0,
            ("running: yes", "webui: available"),
            f"[OK] The vBot server is running and healthy at {URL}.",
            id="status-running",
        ),
        pytest.param(
            "status",
            (),
            DEFAULT_TARGET,
            {"message": "not running"},
            0,
            ("result: not running", "running: no", "webui: unknown"),
            f"[WARN] The vBot server is not running at {URL}.",
            id="status-not-running",
        ),
        pytest.param(
            "status",
            (),
            DEFAULT_TARGET,
            {
                "ok": False,
                "message": CONFLICT,
                "health": FOREIGN_HEALTH,
                "webui": WebUIProbeResult(available=False),
            },
            0,
            ("running: no", "webui: unavailable", f"conflict: {CONFLICT}"),
            f"[ERROR] The vBot server is not running at {URL}; "
            "the port is occupied by a non-vBot process.",
            id="status-conflict-is-an-answer",
        ),
        pytest.param(
            "status",
            TARGET_FLAGS,
            FLAGGED_TARGET,
            {
                "ok": False,
                "message": UNRECORDED_SERVER_MESSAGE,
                "health": VBOT_HEALTH,
                "webui": WebUIProbeResult(available=False),
            },
            0,
            ("running: no", "webui: unavailable", f"conflict: {UNRECORDED_SERVER_MESSAGE}"),
            f"[ERROR] The target vBot server is not running at {URL}; {UNRECORDED_SERVER_MESSAGE}.",
            id="status-another-data-directory",
        ),
        pytest.param(
            "status",
            (),
            DEFAULT_TARGET,
            {
                "ok": False,
                "message": UNRESPONSIVE_LISTENER_MESSAGE,
                "health": HealthProbeResult(
                    reachable=False, is_vbot=False, timed_out=True, unresponsive=True
                ),
            },
            1,
            (f"result: {UNRESPONSIVE_LISTENER_MESSAGE}", "running: unknown", "webui: unknown"),
            f"[ERROR] Could not determine the status of the vBot server at {URL}: "
            f"{UNRESPONSIVE_LISTENER_MESSAGE}.",
            id="status-unresponsive-listener-fails",
        ),
        pytest.param(
            "status",
            (),
            DEFAULT_TARGET,
            {
                "ok": False,
                "message": UNRESPONSIVE_SERVER_MESSAGE,
                "health": HealthProbeResult(reachable=False, is_vbot=False, error="ConnectError"),
            },
            1,
            ("running: unknown", "webui: unknown"),
            f"[ERROR] Could not determine the status of the vBot server at {URL}: "
            f"{UNRESPONSIVE_SERVER_MESSAGE}.",
            id="status-live-process-without-listener-fails",
        ),
    ],
)
def test_server_commands_resolve_the_target_and_print_the_status_frame(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    flags: tuple[str, ...],
    target: dict[str, Any],
    result: dict[str, Any],
    code: int,
    shown: tuple[str, ...],
    completion: str,
) -> None:
    instance = make_instance(tmp_path)
    outcome = CommandResult(
        **({"ok": True} | result), instance=instance, log_path=instance.log_path
    )
    calls: list[tuple[str, Any]] = []

    def resolve(**requested: Any) -> ServerInstance:
        calls.append(("resolve", requested))
        return instance

    def service(name: str) -> Any:
        def run(resolved: ServerInstance) -> CommandResult:
            calls.append((name, resolved))
            return outcome

        return run

    exit_code = cli_main.run(
        ["server", command, *flags],
        resolve=resolve,
        start=service("start"),
        stop=service("stop"),
        status=service("status"),
    )

    assert exit_code == code
    assert calls == [("resolve", target), (command, instance)]
    lines = capsys.readouterr().out.splitlines()
    for line in (f"command: server {command}", f"url: {URL}", f"data_dir: {tmp_path / 'data'}"):
        assert line in lines
    for line in shown:
        assert line in lines
    # Stop reports neither log nor WebUI; start omits an unknown WebUI state, status never.
    assert (f"log_path: {instance.log_path}" in lines) is (
        command != "stop" and result["message"] != UNRECORDED_SERVER_MESSAGE
    )
    webui_shown = any(line.startswith("webui:") for line in lines)
    assert webui_shown is (command == "status" or "webui" in result)
    assert lines[-1] == completion

    assert (
        cli_main.run(
            ["server", command, *flags, "--json"],
            resolve=resolve,
            start=service("start"),
            stop=service("stop"),
            status=service("status"),
        )
        == code
    )
    document = json.loads(capsys.readouterr().out)
    assert document["ok"] is (code == 0)
    assert document["result"]["url"] == URL
    if code == 0:
        assert document["result"]["running"] is (command != "stop" and "running: yes" in shown)
    elif result["message"] in {UNRESPONSIVE_LISTENER_MESSAGE, UNRESPONSIVE_SERVER_MESSAGE}:
        assert document["result"]["running"] is None


def test_server_command_announces_the_action_before_dispatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    instance = make_instance(tmp_path)

    def start(resolved: ServerInstance) -> CommandResult:
        assert URL in capsys.readouterr().out
        return CommandResult(ok=True, message="started", instance=resolved)

    exit_code = cli_main.run(["server", "start"], resolve=lambda **_target: instance, start=start)

    assert exit_code == 0
    assert URL in capsys.readouterr().out


@pytest.mark.parametrize(
    ("stopped", "json_output", "failure"),
    [
        ("stopped", False, None),
        ("stopped", True, None),
        ("not running", True, None),
        ("stopped", True, "resolve"),
        ("stopped", True, "start"),
    ],
)
def test_restart_stops_then_resolves_again_and_starts(
    tmp_path: Path,
    stopped: str,
    json_output: bool,
    failure: str | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[str] = []
    instances = iter([make_instance(tmp_path, port=8001), make_instance(tmp_path, port=8002)])

    def resolve(*, host: str, port: int | None, data_dir: str | None) -> ServerInstance:
        calls.append(f"resolve:{host}:{port}:{data_dir}")
        if failure == "resolve" and "stop:8001" in calls:
            raise ConfigError("settings unreadable")
        return next(instances)

    def stop(instance: ServerInstance) -> CommandResult:
        calls.append(f"stop:{instance.port}")
        return CommandResult(
            ok=True, message=stopped, instance=instance, forced=stopped == "stopped"
        )

    def start(instance: ServerInstance) -> CommandResult:
        calls.append(f"start:{instance.port}")
        if failure == "start":
            raise OSError("unavailable executable")
        return CommandResult(ok=True, message="started", instance=instance)

    exit_code = cli_main.run(
        [
            "server",
            "restart",
            "--port",
            "8765",
            "--data-dir",
            "data",
            *(["--json"] if json_output else []),
        ],
        resolve=resolve,
        start=start,
        stop=stop,
    )

    assert exit_code == (1 if failure else 0)
    output, errors = capsys.readouterr()
    if failure == "resolve":
        assert "vbot doctor settings --data-dir data" in errors
    if json_output:
        result = json.loads(output)["result"]
        assert result["forced"] is (stopped == "stopped")
        assert result["running"] is (None if failure else True)
        assert result["url"].endswith(":8001" if failure == "resolve" else ":8002")
    else:
        assert "forced: true" in output.splitlines()
    assert calls == [
        "resolve:127.0.0.1:8765:data",
        "stop:8001",
        "resolve:127.0.0.1:8765:data",
        *([] if failure == "resolve" else ["start:8002"]),
    ]


def test_restart_does_not_start_when_stop_fails(tmp_path: Path) -> None:
    instance = make_instance(tmp_path)

    def start(unused: ServerInstance) -> CommandResult:
        raise AssertionError("restart must not start after a failed stop")

    def stop(resolved: ServerInstance) -> CommandResult:
        return CommandResult(ok=False, message=CONFLICT, instance=resolved, health=FOREIGN_HEALTH)

    exit_code = cli_main.run(
        ["server", "restart"], resolve=lambda **_target: instance, start=start, stop=stop
    )

    assert exit_code == 1


@pytest.mark.parametrize(("ok", "prefix"), [(True, "success:"), (False, "error:")])
def test_management_output_is_never_silent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], ok: bool, prefix: str
) -> None:
    cli_main.print_management_command_result(
        CommandResult(ok=ok, message="", instance=make_instance(tmp_path))
    )

    assert capsys.readouterr().out.startswith(prefix)


def test_main_exits_with_the_run_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_commands, "run", lambda argv: 7)

    with pytest.raises(SystemExit) as exc_info:
        cli_main.main(["server", "status"])

    assert exc_info.value.code == 7


def test_console_output_replaces_a_legacy_windows_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class LegacyStream:
        def __init__(self) -> None:
            self.encoding = "cp1252"
            self.errors = "strict"

        def reconfigure(self, *, encoding: str, errors: str) -> None:
            self.encoding = encoding
            self.errors = errors

    stdout = LegacyStream()
    stderr = LegacyStream()
    monkeypatch.setattr(cli_main.sys, "stdout", stdout)
    monkeypatch.setattr(cli_main.sys, "stderr", stderr)

    cli_main._configure_console_output()

    assert (stdout.encoding, stdout.errors) == ("utf-8", "backslashreplace")
    assert (stderr.encoding, stderr.errors) == ("utf-8", "backslashreplace")

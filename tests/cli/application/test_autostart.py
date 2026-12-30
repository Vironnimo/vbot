from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from cli.application.autostart import (
    UNIT_NAME,
    CommandRun,
    autostart,
    owned_unit,
    refresh_unit,
)
from cli.application.state import ApplicationError, Installation


def _install(root: Path) -> Installation:
    root.mkdir(parents=True)
    install = Installation(root, "server", "127.0.0.1", 8420, str((root.parent / "data").resolve()))
    install.bootstrap.write_bytes(b"bootstrap")
    (root / "vBot.exe").write_bytes(b"bootstrap")
    return install


def _operation(command: list[str]) -> dict[str, object]:
    script = base64.b64decode(command[-1]).decode("utf-16-le")
    token = re.search(r'\$payloadToken = "([A-Za-z0-9+/=]+)"', script)
    assert token
    return cast(dict[str, object], json.loads(base64.b64decode(token.group(1))))


def test_windows_autostart_registers_and_verifies_exact_no_argument_launcher(
    tmp_path: Path,
) -> None:
    install = _install(tmp_path / "app")
    registration: dict[str, str] = {}

    def runner(command: list[str]) -> CommandRun:
        payload = _operation(command)
        operation = payload["operation"]
        if operation == "inspect":
            if not registration:
                return CommandRun(3, "", "")
            return CommandRun(0, json.dumps(registration), "")
        assert operation == "enable"
        registration.update(launcher=str(payload["launcher"]), arguments=str(payload["arguments"]))
        return CommandRun(0, "", "")

    result = autostart(install, "enable", platform="win32", runner=runner)

    assert result["enabled"] is True
    assert registration == {"launcher": str(install.root / "vBot.exe"), "arguments": ""}
    assert autostart(install, "status", platform="win32", runner=runner)["enabled"] is True


def test_windows_autostart_refuses_foreign_registration_before_disable(tmp_path: Path) -> None:
    install = _install(tmp_path / "app")

    def runner(command: list[str]) -> CommandRun:
        assert _operation(command)["operation"] == "inspect"
        return CommandRun(0, json.dumps({"launcher": "C:/foreign.exe", "arguments": ""}), "")

    with pytest.raises(ApplicationError, match="belongs to another"):
        autostart(install, "disable", platform="win32", runner=runner)


def test_windows_autostart_can_remove_its_task_after_losing_the_launcher(tmp_path: Path) -> None:
    install = _install(tmp_path / "app")
    launcher = install.root / "vBot.exe"
    launcher.unlink()
    operations: list[object] = []

    def runner(command: list[str]) -> CommandRun:
        operation = _operation(command)["operation"]
        operations.append(operation)
        if operation == "inspect":
            return CommandRun(0, json.dumps({"launcher": str(launcher), "arguments": ""}), "")
        assert operation == "delete"
        return CommandRun(0, "", "")

    with pytest.raises(ApplicationError, match="bootstrap is missing"):
        autostart(install, "enable", platform="win32", runner=runner)
    assert autostart(install, "status", platform="win32", runner=runner)["enabled"] is True
    assert autostart(install, "disable", platform="win32", runner=runner)["changed"] is True
    assert operations == ["inspect", "inspect", "delete"]


@pytest.mark.parametrize("timeouts", [1, 2], ids=["one-timeout", "repeated-timeouts"])
def test_windows_autostart_asks_a_timed_out_query_once_more_before_refusing(
    tmp_path: Path, timeouts: int
) -> None:
    install = _install(tmp_path / "app")
    operations: list[object] = []

    def runner(command: list[str]) -> CommandRun:
        operation = _operation(command)["operation"]
        operations.append(operation)
        if operation == "delete":
            return CommandRun(0, "", "")
        if operations.count("inspect") <= timeouts:
            return CommandRun(124, "", "command timed out after 30s: powershell.exe")
        registration = {"launcher": str(install.root / "vBot.exe"), "arguments": ""}
        return CommandRun(0, json.dumps(registration), "")

    if timeouts == 1:
        assert autostart(install, "disable", platform="win32", runner=runner)["changed"] is True
        assert operations == ["inspect", "inspect", "delete"]
    else:
        with pytest.raises(
            ApplicationError, match="Task Scheduler query failed: command timed out"
        ):
            autostart(install, "disable", platform="win32", runner=runner)
        assert operations == ["inspect", "inspect"]


@pytest.mark.parametrize("lingering", [True, False], ids=["lingering", "no-lingering"])
def test_linux_autostart_owns_one_systemd_user_unit_that_runs_the_bootstrap_server(
    tmp_path: Path, lingering: bool
) -> None:
    # The application and data paths hold characters systemd expands in ExecStart.
    install = _install(tmp_path / "v$USER %h" / "app")
    units = tmp_path / "units"
    commands: list[list[str]] = []

    def runner(command: list[str]) -> CommandRun:
        commands.append(command)
        if command[-2:] == ["is-enabled", UNIT_NAME]:
            return CommandRun(0, "enabled", "")
        if command[0] == "loginctl" and not lingering:
            return CommandRun(1, "", "Access denied")
        return CommandRun(0, "", "")

    enabled = autostart(install, "enable", platform="linux", runner=runner, unit_dir=units)

    unit = (units / UNIT_NAME).read_text(encoding="utf-8")
    # Ownership means the unit's program is this installation's bootstrap.
    assert owned_unit(install, unit_dir=units) == units / UNIT_NAME
    assert '"--server" "--host" "127.0.0.1" "--port" "8420" "--data-dir"' in unit
    [exec_start] = [line for line in unit.splitlines() if line.startswith("ExecStart=")]
    assert exec_start.count("v$$USER %%h") == 2
    assert "$" not in exec_start.replace("$$", "") and "%" not in exec_start.replace("%%", "")
    assert "Restart=on-failure" in unit and "KillMode=mixed" in unit
    assert commands == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", UNIT_NAME],
        ["loginctl", "enable-linger"],
    ]
    assert enabled["enabled"] is True and enabled["linger"] is lingering
    assert ("attention" in enabled) is not lingering
    assert autostart(install, "status", platform="linux", runner=runner, unit_dir=units)["enabled"]

    # A changed bind address (vbot application access set) rewrites the unit once.
    commands.clear()
    moved = replace(install, server_host="0.0.0.0")
    with pytest.raises(ApplicationError):
        refresh_unit(moved, lambda _command: CommandRun(1, "", "reload failed"), unit_dir=units)
    assert (units / UNIT_NAME).read_text(encoding="utf-8") == unit
    assert refresh_unit(moved, runner, unit_dir=units) is True
    assert refresh_unit(moved, runner, unit_dir=units) is False
    assert '"--host" "0.0.0.0"' in (units / UNIT_NAME).read_text(encoding="utf-8")
    assert commands == [["systemctl", "--user", "daemon-reload"]]

    commands.clear()
    disabled = autostart(install, "disable", platform="linux", runner=runner, unit_dir=units)

    assert disabled == {"ok": True, "enabled": False, "unit": UNIT_NAME, "changed": True}
    assert not (units / UNIT_NAME).exists()
    assert commands[0] == ["systemctl", "--user", "disable", UNIT_NAME]


def test_linux_autostart_never_changes_another_installations_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path / "app")
    units = tmp_path / "units"
    units.mkdir()
    foreign = '[Service]\nExecStart="/opt/other/vbot" "--server"\n'
    (units / UNIT_NAME).write_text(foreign, encoding="utf-8")

    def runner(command: list[str]) -> CommandRun:
        raise AssertionError(f"unexpected command {command}")

    for action in ("status", "enable", "disable"):
        with pytest.raises(ApplicationError, match="belongs to another"):
            autostart(install, action, platform="linux", runner=runner, unit_dir=units)

    assert owned_unit(install, unit_dir=units) is None
    original = os.stat

    def unavailable(path, *args, **kwargs) -> os.stat_result:
        if path == units / UNIT_NAME:
            raise PermissionError("unit metadata unavailable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", unavailable)
    with pytest.raises(PermissionError):
        autostart(install, "enable", platform="linux", runner=runner, unit_dir=units)
    assert (units / UNIT_NAME).read_text(encoding="utf-8") == foreign


def test_linux_autostart_removal_can_retry_a_failed_unit_reload(tmp_path: Path) -> None:
    install = _install(tmp_path / "app")
    units = tmp_path / "units"

    def success(_command: list[str]) -> CommandRun:
        return CommandRun(0, "", "")

    autostart(install, "enable", platform="linux", runner=success, unit_dir=units)
    unit_path = units / UNIT_NAME
    original = unit_path.read_text(encoding="utf-8")

    def fail_reload(command: list[str]) -> CommandRun:
        if command[-1] == "daemon-reload":
            assert not unit_path.exists()
            return CommandRun(1, "", "user manager unavailable")
        if command[-2:] == ["is-enabled", UNIT_NAME]:
            return CommandRun(1, "disabled", "")
        assert command == ["systemctl", "--user", "disable", UNIT_NAME]
        return success(command)

    with pytest.raises(ApplicationError, match="user manager unavailable"):
        autostart(install, "disable", platform="linux", runner=fail_reload, unit_dir=units)
    assert unit_path.read_text(encoding="utf-8") == original
    assert owned_unit(install, unit_dir=units) == unit_path
    assert (
        autostart(install, "status", platform="linux", runner=fail_reload, unit_dir=units)[
            "enabled"
        ]
        is False
    )

    def offline(command: list[str]) -> CommandRun:
        assert command == ["systemctl", "--user", "is-enabled", UNIT_NAME]
        return CommandRun(1, "", "user manager unavailable")

    with pytest.raises(ApplicationError, match="Could not verify .*user manager unavailable"):
        autostart(install, "status", platform="linux", runner=offline, unit_dir=units)
    assert (
        autostart(install, "disable", platform="linux", runner=success, unit_dir=units)["changed"]
        is True
    )
    assert not unit_path.exists()
    assert (
        autostart(install, "status", platform="linux", runner=offline, unit_dir=units)["enabled"]
        is False
    )

from __future__ import annotations

import ctypes
import json
import sys
import uuid
from contextlib import nullcontext, suppress
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.application import _data_removal, integration, services, update_checkpoints
from cli.application._data_removal import DataRemoval
from cli.application.autostart import UNIT_NAME, CommandRun, autostart, owned_unit, user_unit_dir
from cli.application.integration import RemovalMode, request_host_exit, uninstall
from cli.application.state import (
    ApplicationError,
    ApplicationLockBusyError,
    Installation,
    Operation,
    exclusive,
    write_json,
)
from cli.server_management import ServerState
from core.utils import server_control, tree_move
from core.utils.server_control import server_control_claim


def _install(root: Path, shape: str = "server") -> Installation:
    root.mkdir(parents=True)
    (root / "vBot.exe").write_bytes(b"bootstrap")
    return Installation(
        root,
        shape,
        None if shape == "desktop-client" else "127.0.0.1",
        None if shape == "desktop-client" else 8420,
        None if shape == "desktop-client" else str((root.parent / "data").resolve()),
    )


def _short_path_alias(path: Path) -> str | None:
    """Return the Windows 8.3 alias of *path*, or None where none exists."""

    if sys.platform != "win32":
        return None
    buffer = ctypes.create_unicode_buffer(32768)
    short_path = ctypes.windll.kernel32.GetShortPathNameW
    short_path.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    short_path.restype = wintypes.DWORD
    length = short_path(str(path), buffer, len(buffer))
    if not length or length >= len(buffer) or Path(buffer.value) == path:
        return None
    return buffer.value


@pytest.mark.parametrize("mode", [RemovalMode.DATA, RemovalMode.APPLICATION])
def test_removal_preserves_application_and_data_while_checkpoint_worker_owns_them(
    tmp_path: Path, mode: RemovalMode, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path / "app")
    assert install.server_data_directory is not None
    data = Path(install.server_data_directory)
    data.mkdir()
    sentinel = data / "note"
    sentinel.write_bytes(b"keep")

    def unexpected(*_args, **_kwargs):
        pytest.fail("uninstall must refuse before stopping or removing anything")

    now = 0.0

    def advance(_delay: float) -> None:
        nonlocal now
        now += 3600.0

    clock = SimpleNamespace(monotonic=lambda: now, sleep=advance)
    monkeypatch.setattr("cli.application.state.time", clock)
    monkeypatch.setattr(update_checkpoints, "time", clock)
    with (
        exclusive(install.root, update_checkpoints.FINALIZATION_LOCK),
        pytest.raises(ApplicationLockBusyError),
    ):
        uninstall(
            install,
            mode=mode,
            platform="linux",
            stop=unexpected,
            exit_host=unexpected,
            remove_tree=unexpected,
        )
    assert (install.root / "vBot.exe").is_file()
    assert sentinel.read_bytes() == b"keep"


@pytest.mark.parametrize("detached", [False, True])
def test_app_only_removal_waits_for_source_worker_after_checkpoint_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, detached: bool
) -> None:
    install = _install(tmp_path / "app")
    uninstaller = install.root / "unins000.exe"
    uninstaller.write_bytes(b"exe")
    uninstaller.with_suffix(".dat").write_bytes(b"data")
    operation = Operation(
        id="upd_finished", phase="completed", data_snapshot="20261206T150000Z-00000000"
    )
    worker_pid, worker_started = 516, 1.0
    if detached:
        write_json(
            install.root / "checkpoint-finalization.json",
            {"operation": operation.id, "pid": worker_pid, "started": worker_started},
        )
    else:
        operation.worker_pid = worker_pid
        operation.worker_created = worker_started
    operation.save(install)
    events: list[str] = []

    def wait_for_exit(_delay):
        events.append("exit-source-worker")

    monkeypatch.setattr(services, "remove_for_uninstall", lambda _: None)
    monkeypatch.setattr(update_checkpoints, "_sleep", wait_for_exit)
    monkeypatch.setattr(
        update_checkpoints,
        "worker_identity_alive",
        lambda pid, started, **_kwargs: (
            (pid, started) == (worker_pid, worker_started) and not events
        ),
    )
    result = uninstall(
        install,
        platform="win32",
        runner=lambda _command: CommandRun(3, "", ""),
        exit_host=lambda _: events.append("exit-host"),
        stop=lambda _: SimpleNamespace(ok=True, message="stopped"),
        launcher=lambda _: events.append("launch-uninstaller"),
    )
    assert result["launched"]
    assert events == ["exit-source-worker", "exit-host", "launch-uninstaller"]


@pytest.mark.parametrize(
    ("executable", "exit_seen"),
    [
        ("owned", "stopped"),
        ("owned", "vanished"),
        ("short-path-alias", "stopped"),
        ("foreign", "stopped"),
    ],
)
def test_host_exit_requests_only_the_exact_owned_host_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, executable: str, exit_seen: str
) -> None:
    install = _install(tmp_path / "application with spaces")
    launcher = install.root / "vBot.exe"
    foreign = tmp_path / "foreign.exe"
    foreign.write_bytes(b"foreign")
    alias = _short_path_alias(launcher) if executable == "short-path-alias" else None
    if executable == "short-path-alias" and alias is None:
        pytest.skip("8.3 aliases are unavailable for this test directory")
    process_executable = {"owned": str(launcher), "foreign": str(foreign)}.get(executable, alias)
    (install.root / "host.json").write_text(
        json.dumps({"schema_version": 1, "pid": 42, "process_created": 12.5}),
        encoding="utf-8",
    )

    class NoSuchProcessError(Exception):
        pass

    class Process:
        def __init__(self, pid: int) -> None:
            assert pid == 42

        def create_time(self) -> float:
            return 12.5

        def exe(self) -> str | None:
            return process_executable

        def is_running(self) -> bool:
            return exit_seen == "vanished"

        def status(self) -> str:
            # The host can exit between the running check and the status query.
            if exit_seen == "vanished":
                raise NoSuchProcessError
            return "stopped"

    monkeypatch.setitem(
        sys.modules,
        "psutil",
        SimpleNamespace(Process=Process, NoSuchProcess=NoSuchProcessError, STATUS_ZOMBIE="zombie"),
    )
    request_path = install.root / "host-exit-request.json"

    if executable == "foreign":
        with pytest.raises(ApplicationError, match="targets another executable"):
            request_host_exit(install)
        assert not request_path.exists()
        return
    result = request_host_exit(install)

    request = json.loads(request_path.read_text(encoding="utf-8"))
    assert request["schema_version"] == 1
    assert len(request["nonce"]) == 32
    assert result == {"ok": True, "running": False, "changed": True}


@pytest.mark.parametrize("stopped", [True, False], ids=["stopped", "stop-fails"])
def test_uninstall_launches_only_after_the_exact_server_stopped(
    tmp_path: Path, stopped: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path / "app")
    uninstaller = install.root / "unins000.exe"
    uninstaller.write_bytes(b"exe")
    uninstaller.with_suffix(".dat").write_bytes(b"data")
    events: list[str] = []
    monkeypatch.setattr(
        services, "remove_for_uninstall", lambda _: events.append("remove-services")
    )

    def stop(candidate: Installation) -> SimpleNamespace:
        events.append(f"stop:{candidate.server_port}")
        return SimpleNamespace(ok=stopped, message="stopped" if stopped else "busy")

    with nullcontext() if stopped else pytest.raises(ApplicationError, match="could not stop"):
        result = uninstall(
            install,
            platform="win32",
            runner=lambda command: CommandRun(3, "", ""),
            exit_host=lambda candidate: events.append("exit-host"),
            stop=stop,
            launcher=lambda path: events.append(f"launch:{path.name}"),
        )

    assert events == [
        "exit-host",
        "stop:8420",
        *(["remove-services", "launch:unins000.exe"] if stopped else []),
    ]
    if stopped:
        assert result["data_preserved"] is True


def test_linux_uninstall_removes_the_unit_command_link_and_application_but_keeps_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    install = _install(tmp_path / "app")
    install.bootstrap.write_bytes(b"bootstrap")
    commands: list[list[str]] = []

    def runner(command: list[str]) -> CommandRun:
        commands.append(command)
        return CommandRun(0, "", "")

    autostart(install, "enable", platform="linux", runner=runner)
    assert owned_unit(install, unit_dir=user_unit_dir()) is not None
    link = tmp_path / "bin" / "vbot"
    link.parent.mkdir()
    foreign_link = tmp_path / "bin" / "other"
    try:
        link.symlink_to(install.bootstrap)
        foreign_link.symlink_to(tmp_path / "elsewhere")
    except OSError:
        pytest.skip("symbolic links are unavailable here")
    events: list[str] = []
    commands.clear()

    result = uninstall(
        install,
        platform="linux",
        runner=runner,
        exit_host=lambda candidate: events.append("exit-host"),
        stop=lambda candidate: SimpleNamespace(ok=True, message="stopped"),
        launcher=lambda path: events.append("launch"),
        remove_tree=lambda path: events.append(f"remove:{path}"),
        command_link=link,
    )

    assert result["removed"] is True and result["data_preserved"] is True
    assert ["systemctl", "--user", "disable", UNIT_NAME] in commands
    assert not (user_unit_dir() / UNIT_NAME).exists()
    assert events == ["exit-host", f"remove:{install.root}"] and not link.is_symlink()
    # A command link that names something else is not vBot's to remove.
    assert uninstall(
        _install(tmp_path / "second"),
        platform="linux",
        runner=runner,
        exit_host=lambda candidate: None,
        stop=lambda candidate: SimpleNamespace(ok=True, message="stopped"),
        remove_tree=lambda path: None,
        command_link=foreign_link,
    )["removed"]
    assert foreign_link.is_symlink()


def test_notification_identity_is_removed_only_by_the_installation_it_points_into(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows notification identity")
    import winreg

    key = rf"Software\vBot-tests\{uuid.uuid4().hex}"
    monkeypatch.setattr(integration, "_NOTIFICATION_IDENTITY_KEY", key)
    owner, other = _install(tmp_path / "owner"), _install(tmp_path / "other")
    try:
        integration.register_notification_identity(owner.root / "versions" / "v1" / "icon.ico")
        integration.remove_notification_identity(other)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as registered:
            assert winreg.QueryValueEx(registered, "DisplayName")[0] == "vBot"

        integration.remove_notification_identity(owner)

        with pytest.raises(FileNotFoundError):
            winreg.OpenKey(winreg.HKEY_CURRENT_USER, key)
    finally:
        for leftover in (key, r"Software\vBot-tests"):
            with suppress(OSError):
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, leftover)


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        pytest.param("running", ["stop", "start", "remove:retired"], id="running"),
        pytest.param("absent", ["remove:retired"], id="stopped"),
        # A server that lives without answering is neither stopped nor reset under.
        pytest.param("unresponsive", None, id="busy-server"),
        pytest.param("foreign", None, id="foreign-server"),
    ],
)
def test_data_only_reset_preserves_application_autostart_and_running_state(
    tmp_path: Path, state: ServerState, expected: list[str] | None
) -> None:
    install = _install(tmp_path / "app")
    assert install.server_data_directory is not None
    data = Path(install.server_data_directory)
    data.mkdir()
    (data / "state.db").write_bytes(b"state")
    events: list[str] = []

    def stop(candidate: Installation) -> SimpleNamespace:
        events.append("stop")
        return SimpleNamespace(ok=True, message="stopped")

    def start(candidate: Installation) -> SimpleNamespace:
        events.append("start")
        return SimpleNamespace(ok=True, message="started")

    def remove(path: Path) -> None:
        assert path.parent == data.parent and path != data
        assert (path / "state.db").read_bytes() == b"state"
        events.append("remove:retired")
        integration._remove_tree(path)

    with (
        nullcontext()
        if expected is not None
        else pytest.raises(ApplicationError, match="vBot data was not reset")
    ):
        result = uninstall(
            install,
            mode=RemovalMode.DATA,
            platform="win32",
            server_state=lambda _install: state,
            stop=stop,
            start=start,
            remove_tree=remove,
        )

    assert events == (expected or [])
    if expected is not None:
        assert result == {
            "ok": True,
            "completed": True,
            "application_preserved": True,
            "autostart_preserved": True,
            "data_removed": True,
            "server_restarted": state == "running",
        }


@pytest.mark.parametrize(
    "interruption", ["before-marker", "during-cleanup", "without-birthtime", "after-owner-mark"]
)
def test_interrupted_reset_finishes_only_the_retired_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    if interruption in {"without-birthtime", "after-owner-mark"}:
        monkeypatch.setattr(
            _data_removal,
            "directory_identity",
            lambda path, status: (status.st_dev, status.st_ino, None),
        )

    install = _install(tmp_path / "app")
    data = Path(str(install.server_data_directory))
    data.mkdir()
    (data / "old").write_bytes(b"old")
    starts: list[Installation] = []
    stops: list[Installation] = []

    def start(candidate: Installation) -> SimpleNamespace:
        starts.append(candidate)
        data.mkdir(exist_ok=True)
        return SimpleNamespace(ok=True)

    def stop(candidate: Installation) -> SimpleNamespace:
        stops.append(candidate)
        return SimpleNamespace(ok=True)

    def fail_cleanup(path: Path) -> None:
        (path / "old").unlink()
        raise PermissionError("busy")

    save = DataRemoval._save

    def fail_after_rename(removal: DataRemoval) -> None:
        if removal.detached:
            raise InterruptedError
        save(removal)

    with monkeypatch.context() as patch:
        if interruption == "before-marker":
            patch.setattr(DataRemoval, "_save", fail_after_rename)
        if interruption == "without-birthtime":
            remove_entry = tree_move.remove_tree

            def fail_after_entry(path: Path, *, within: Path) -> None:
                remove_entry(path, within=within)
                raise PermissionError("cleanup interrupted")

            patch.setattr(tree_move, "remove_tree", fail_after_entry)
        if interruption == "after-owner-mark":
            rmdir = Path.rmdir

            def fail_after_mark(path: Path) -> None:
                if path.name.startswith(".vbot-removed-"):
                    assert list(path.iterdir()) == []
                    raise PermissionError("directory temporarily busy")
                rmdir(path)

            patch.setattr(Path, "rmdir", fail_after_mark)
        with pytest.raises(
            InterruptedError if interruption == "before-marker" else ApplicationError
        ):
            uninstall(
                install,
                mode=RemovalMode.DATA,
                server_state=lambda _: "running",
                start=start,
                stop=stop,
                remove_tree=fail_cleanup,
            )
    # A server can use the address again before the operator retries cleanup.
    with server_control_claim(data, 8439):
        (data / "fresh").write_bytes(b"keep")
        if interruption == "after-owner-mark":
            (retired,) = tmp_path.glob(".vbot-removed-*")
            late = retired / "unexpected"
            late.write_bytes(b"keep")
            with pytest.raises(ApplicationError):
                uninstall(install, mode=RemovalMode.DATA, start=start, stop=stop)
            assert late.read_bytes() == b"keep"
            late.unlink()
        uninstall(
            install,
            mode=RemovalMode.DATA,
            server_state=lambda _: pytest.fail("checking the new data for removal"),
            start=start,
            stop=stop,
        )
        assert (data / "fresh").read_bytes() == b"keep"
    assert starts == stops == [install]
    assert not (install.root / "data-removal.json").exists()
    assert not list(tmp_path.glob(".vbot-removed-*"))


@pytest.mark.parametrize("mode", [RemovalMode.DATA, RemovalMode.ALL])
@pytest.mark.parametrize("recycled_inode", [False, True])
def test_pending_removal_leaves_a_replacement_server_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: RemovalMode, recycled_inode: bool
) -> None:
    if recycled_inode:
        monkeypatch.setattr(_data_removal, "directory_identity", lambda path, status: (1, 2, None))
    install = _install(tmp_path / "app")
    data = Path(str(install.server_data_directory))
    data.mkdir()

    def interrupted(_: Installation) -> SimpleNamespace:
        raise InterruptedError

    with pytest.raises(InterruptedError):
        uninstall(
            install,
            mode=mode,
            platform="linux",
            server_state=lambda _: "running",
            stop=interrupted,
            exit_host=lambda _: None,
        )

    data.rename(tmp_path / "original")
    with server_control_claim(data, 8420):

        def unexpected(_: Installation) -> SimpleNamespace:
            pytest.fail("stopping the replacement or removing its services")

        monkeypatch.setattr(services, "remove_for_uninstall", unexpected)
        with pytest.raises(ApplicationError):
            uninstall(
                install,
                mode=mode,
                platform="linux",
                server_state=lambda _: "running",
                stop=unexpected,
                exit_host=unexpected,
            )
        assert server_control.live_server_ports(data) == (8420,)
        assert (tmp_path / "original").is_dir()


@pytest.mark.parametrize(
    ("platform", "had_data"),
    [("win32", True), ("linux", True), ("linux", False)],
)
def test_retrying_full_uninstall_preserves_data_created_after_retirement(
    tmp_path: Path,
    platform: str,
    had_data: bool,
) -> None:
    install = _install(tmp_path / "app")
    (install.root / "versions").mkdir()
    data = Path(str(install.server_data_directory))
    if had_data:
        data.mkdir()
        (data / "old").write_bytes(b"retire")
    (install.root / "unins000.exe").touch()
    (install.root / "unins000.dat").touch()
    targets: list[Path] = []

    def remove_application(path: Path) -> None:
        targets.append(path)
        if len(targets) == 1:
            # A recursive remover has already deleted the in-tree transaction record.
            (install.root / "data-removal.json").unlink(missing_ok=True)
            raise OSError("application removal interrupted")

    def remove_tree(path: Path) -> None:
        if path == install.root:
            remove_application(path)
        else:
            integration._remove_tree(path)

    def remove() -> None:
        uninstall(
            install,
            mode=RemovalMode.ALL,
            platform=platform,
            runner=lambda command: CommandRun(3, "", ""),
            stop=lambda _: SimpleNamespace(ok=True),
            exit_host=lambda _: None,
            launcher=remove_application,
            remove_tree=remove_tree,
        )

    with pytest.raises(OSError):
        remove()
    data.mkdir()
    (data / "fresh").write_bytes(b"keep")
    remove()
    target = install.root if platform == "linux" else install.root / "unins000.exe"
    assert targets == [target, target]
    assert (data / "fresh").read_bytes() == b"keep"

    # A previous-generation installer can reuse even the same empty application
    # directory without knowing about receipts. Its versions tree is a new one.
    (install.root / "versions").rename(tmp_path / "retired-versions")
    (install.root / "versions").mkdir()
    remove()
    assert not data.exists()


@pytest.mark.parametrize("mode", ["application", "data", "all"])
def test_uninstall_refuses_data_inside_the_application_before_changes(
    tmp_path: Path, mode: str
) -> None:
    install = _install(tmp_path / "app")
    data = install.root / "data"
    data.mkdir()
    sentinel = data / "state.db"
    sentinel.write_bytes(b"keep")
    install = Installation(
        install.root,
        "server",
        "127.0.0.1",
        8420,
        str(tmp_path / "elsewhere" / ".." / "app" / "data"),
    )

    def unexpected_change(*args: object, **kwargs: object) -> None:
        pytest.fail("Unsafe paths reached uninstall changes")

    with pytest.raises(ApplicationError):
        uninstall(
            install,
            platform="linux",
            mode={
                "application": RemovalMode.APPLICATION,
                "data": RemovalMode.DATA,
                "all": RemovalMode.ALL,
            }[mode],
            stop=unexpected_change,
            exit_host=unexpected_change,
            remove_tree=unexpected_change,
        )

    assert sentinel.read_bytes() == b"keep"


@pytest.mark.parametrize("mode", [RemovalMode.ALL, RemovalMode.DATA])
@pytest.mark.parametrize("claim", ["another-port", "unreadable"])
def test_data_removal_requires_every_server_claim_to_be_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: RemovalMode, claim: str
) -> None:
    install = _install(tmp_path / "app")
    data = Path(str(install.server_data_directory))
    data.mkdir()
    sentinel = data / "state.db"
    sentinel.write_bytes(b"keep")

    def unavailable(_data: Path) -> tuple[int, ...]:
        raise PermissionError("cannot enumerate claims")

    if claim == "unreadable":
        monkeypatch.setattr(server_control, "live_server_ports", unavailable)
    with server_control_claim(data, 8439), pytest.raises(ApplicationError):
        uninstall(
            install,
            platform="linux",
            mode=mode,
            server_state=lambda _install: "absent",
            stop=lambda _install: SimpleNamespace(ok=True, message="stopped"),
            exit_host=lambda _install: None,
        )

    assert sentinel.read_bytes() == b"keep"
    assert install.root.is_dir()
    # A refused deletion must not force a later app-only uninstall to remove data.
    (install.root / "unins000.exe").touch()
    (install.root / "unins000.dat").touch()
    kept = uninstall(
        install,
        mode=RemovalMode.APPLICATION,
        platform="win32",
        runner=lambda _: CommandRun(3, "", ""),
        stop=lambda _: SimpleNamespace(ok=True),
        exit_host=lambda _: None,
        launcher=lambda _: None,
    )
    assert kept["data_preserved"] and sentinel.read_bytes() == b"keep"

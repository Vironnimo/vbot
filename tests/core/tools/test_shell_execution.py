"""Host shell selection, explicit argv, exit codes and noninteractive execution."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from functools import partial
from pathlib import Path

import psutil  # type: ignore[import-untyped]
import pytest

from core.computers.ssh import SshDirectory
from core.permissions import PermissionBoundary
from core.sessions import SessionAddress
from core.storage.temp_files import TemporaryFileManager
from core.tools import _shell_definition as shell_definition
from core.tools import _shell_launch
from core.tools import shell as shell_module
from core.tools._command_launch import PipeLauncher
from core.tools._interpreter_host import InterpreterHost
from core.tools._powershell import (
    PowerShellCulture,
    PowerShellRequest,
    powershell_bootstrap,
    powershell_culture,
)
from core.tools.command_manager import CommandManager
from core.tools.process_tree import track_process_tree
from core.tools.scratch_areas import ScratchAreas
from core.tools.shell import (
    SHELL_TOOL_DESCRIPTION,
    SHELL_TOOL_NAME,
    SHELL_TOOL_PARAMETERS,
    register_shell_tool,
    ssh_shell_start,
)
from core.tools.shell_environment import CommandEnvironment, terminal_environment
from core.tools.tools import JsonObject, ToolContext, ToolRegistry
from core.tools.update_handoff import UpdateHandoffs
from core.utils.process_flags import subprocess_creation_flags
from tests.core.tools.command_manager_helpers import (
    OWNER,
    FakeSink,
)
from tests.core.tools.shell_test_support import (
    Shell,
    data,
    launched,
    started_shell,
)
from tests.core.tools.shell_test_support import (
    shell_fixture as shell_fixture,
)
from tests.core.tools.terminal_manager_helpers import eventually
from tests.core.tools.tools_test_support import dispatch_as_executor


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [[], ["-Command", "Get-Date"]])
async def test_explicit_argv_executable_survives_dispatch(
    shell: Shell, arguments: list[str]
) -> None:
    program = "C:/My Tools/pwsh.exe" if sys.platform == "win32" else "/opt/my tools/bash"
    command = [program, *arguments]
    invocation = shell.call({"command": command})
    process = await shell.started()
    process.exit(0)
    assert data(await shell.returned(invocation))["exit_code"] == 0
    expected = ("& " if sys.platform == "win32" else "") + f"'{program}'"
    if arguments:
        expected += " -Command Get-Date"
    assert launched(shell.launcher)[0] == expected


def test_powershell_lookup_uses_only_absolute_path_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deny_access: Callable[[Path], None]
) -> None:
    monkeypatch.chdir(tmp_path)
    name = "pwsh.exe" if sys.platform == "win32" else "pwsh"
    (tmp_path / name).touch(mode=0o755)
    install = tmp_path / "install"
    install.mkdir()
    (install / "pwsh.cmd").touch()
    assert shell_module.powershell_executable(str(install)) is None
    binary = install / name
    binary.touch(mode=0o755)
    relative_entries = os.pathsep.join(("", ".", "install"))
    assert shell_module.powershell_executable(relative_entries) is None
    assert (
        shell_module.powershell_executable(os.pathsep.join((relative_entries, str(install))))
        == binary
    )
    fallback = tmp_path / name
    path = os.pathsep.join((str(install), str(tmp_path)))
    assert shell_module.powershell_executable(path) == binary
    binary.unlink()
    assert shell_module.powershell_executable(path) == fallback
    binary.touch(mode=0o755)
    assert shell_module.powershell_executable(path) == binary
    with monkeypatch.context() as patch:
        patch.setattr(os, "access", lambda candidate, mode: candidate == fallback)
        assert shell_module.powershell_executable(path) == fallback
        with pytest.raises(shell_module.PowerShellAccessError):
            shell_module.powershell_executable(str(install))
    deny_access(binary)
    assert shell_module.powershell_executable(path) == fallback
    with pytest.raises(shell_module.PowerShellAccessError):
        shell_module.powershell_executable(str(install))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX host shell lookup")
def test_bash_lookup_resolves_path_in_the_commands_workdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = tmp_path / "server"
    cwd = tmp_path / "command:workdir"
    fallback = tmp_path / "fallback"
    for directory in (server / "bin", cwd / "bin", fallback):
        directory.mkdir(parents=True)
        (directory / "bash").touch(mode=0o755)
    monkeypatch.chdir(server)
    for path, expected in (
        (f"bin:{fallback}", cwd / "bin" / "bash"),
        (f":{fallback}", fallback / "bash"),
    ):
        start = shell_module.host_shell_start("true", cwd, CommandEnvironment({"PATH": path}, {}))
        assert start.argv[0] == str(expected)
    (cwd / "bash").touch(mode=0o755)
    start = shell_module.host_shell_start("true", cwd, CommandEnvironment({"PATH": ""}, {}))
    assert start.argv[0] == str(cwd / "bash")


_HOST_SHELL = shutil.which("pwsh" if sys.platform == "win32" else "bash")


real_shell_only = pytest.mark.skipif(_HOST_SHELL is None, reason="the host shell is not installed")


@pytest.fixture
def share_compiled_host_cache(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each shell can load the same assembly from this worker's temporary directory.
    if sys.platform == "win32":
        cache_dir = tmp_path_factory.getbasetemp() / "powershell-host-cache"
        monkeypatch.setattr(
            _shell_launch,
            "powershell_bootstrap",
            partial(powershell_bootstrap, cache_dir=cache_dir),
        )


@contextlib.asynccontextmanager
async def real_shell(tmp_path: Path) -> AsyncIterator[ToolRegistry]:
    # Each command starts its own shell; the warm shell has a test of its own.
    manager = CommandManager(
        FakeSink(),
        temporary_files=TemporaryFileManager(tmp_path / "data"),
        launcher=PipeLauncher(warm=False),
        output_host=InterpreterHost.in_process(),
    )
    manager.start()
    registry = ToolRegistry()
    register_shell_tool(registry, manager)
    try:
        yield registry
    finally:
        await manager.aclose()


async def run_real(tmp_path: Path, command: str, *, tools: tuple[str, ...] = ()) -> JsonObject:
    """Run *command* in the host shell; a command that waited for input fails the test."""
    context = ToolContext(
        agent_id="agent-a",
        session_id="session-a",
        run_id="run-a",
        tool_call_id="call-a",
        tool_name=SHELL_TOOL_NAME,
        tool_call_index=0,
        workspace=tmp_path,
        vbot_root=tmp_path,
        data_root=tmp_path,
        cwd=tmp_path,
        permissions=PermissionBoundary.UNRESTRICTED,
    )
    async with real_shell(tmp_path) as registry:
        result = await asyncio.wait_for(
            # A program that waited for input would still run when the call returns.
            dispatch_as_executor(
                registry, context, {"command": command, "timeout": 10}, [SHELL_TOOL_NAME, *tools]
            ),
            timeout=60,
        )
    return data(result)


def _program(arguments: str) -> str:
    """The host shell's call of this Python with *arguments*."""
    if sys.platform == "win32":
        return f"& '{sys.executable}' {arguments}"
    return f"'{sys.executable}' {arguments}"


@real_shell_only
@pytest.mark.usefixtures("share_compiled_host_cache")
@pytest.mark.asyncio
async def test_detached_program_outlives_the_manager_without_a_completion(tmp_path: Path) -> None:
    # Only a real shell catches inherited pipes, killing an observer Job on
    # close, and reporting the launcher's PID in place of the program's.
    directory = tmp_path / "app"
    directory.mkdir()
    (directory / "app.py").write_text(
        "import os, time\n"
        "assert 'VBOT_UPDATE_HANDOFF' not in os.environ\n"
        "with open('starting', 'w', encoding='ascii') as marker: marker.write(str(os.getpid()))\n"
        "os.replace('starting', os.environ['MARKER'])\n"
        "time.sleep(15)\n",  # Bounded even when the test fails before cleanup.
        encoding="utf-8",
    )
    program = getattr(sys, "_base_executable", None) or sys.executable
    async with started_shell(tmp_path, update_handoffs=UpdateHandoffs(tmp_path)) as shell:
        result = data(
            await shell.call(
                {
                    "command": [program, "-I", "-S", "app.py"],
                    "workdir": "app",
                    "env": {"MARKER": "started"},
                    "detached": "true",
                }
            )
        )
        # The shell confirms the launch before the program necessarily runs.
        # Wait for the child to publish the complete PID, even under load.
        marker = directory / "started"
        await eventually(marker.exists, attempts=1000)
        pid = int(marker.read_text(encoding="ascii"))
        process = psutil.Process(pid)
        parent = process.parent() if sys.platform == "win32" else None
        try:
            assert (result["status"], result["pid"]) == ("detached", pid)
            assert not {"command_id", "log", "output"} & result.keys()
            assert not shell.manager.commands([OWNER])
            assert not shell.live_output and not shell.background_callbacks
            await shell.manager.shutdown()
            assert process.is_running()
        finally:
            with contextlib.suppress(psutil.NoSuchProcess):
                process.kill()
            await asyncio.to_thread(process.wait, timeout=5)
            if parent is not None:
                await asyncio.to_thread(parent.wait, timeout=5)
        assert not shell.sink.submissions


@real_shell_only
@pytest.mark.usefixtures("share_compiled_host_cache")
@pytest.mark.asyncio
async def test_detached_launch_reports_an_immediate_failure(shell: Shell) -> None:
    result = data(await shell.call({"command": "exit 23", "detached": True}))
    assert (result["status"], result["exit_code"]) == ("exited", 23)
    assert "pid" not in result and result["shell_pid"] > 0
    assert "command_id" not in result and not shell.sink.submissions


@real_shell_only
@pytest.mark.usefixtures("share_compiled_host_cache")
@pytest.mark.asyncio
async def test_real_shell_reports_exit_code_and_unicode_output(tmp_path: Path) -> None:
    # The exit code of the last program, which pwsh -Command alone reduces to 1.
    print_text = "Write-Output 'Grüße'" if sys.platform == "win32" else "printf 'Grüße\\n'"
    exit_three = _program('-c "import sys; sys.exit(3)"')
    command = f"{print_text}; {exit_three}"

    result = await run_real(tmp_path, command)

    assert (result["status"], result["exit_code"], result["output"]) == ("exited", 3, "Grüße")


@real_shell_only
@pytest.mark.usefixtures("share_compiled_host_cache")
@pytest.mark.asyncio
async def test_a_shell_without_system_ripgrep_searches_ignored_and_hidden_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.tools import shell_environment

    # Run the real shell with an isolated PATH, even on hosts where rg and
    # pwsh share an installation directory. Starting PowerShell by its known
    # path avoids a symlink, which requires a privilege on some Windows hosts.
    assert _HOST_SHELL is not None
    shell_path = tmp_path / "bin"
    shell_path.mkdir()
    if sys.platform == "win32":
        pwsh = Path(_HOST_SHELL)
        monkeypatch.setattr(_shell_launch, "powershell_executable", lambda _path: pwsh)
    else:
        (shell_path / "bash").symlink_to(_HOST_SHELL)
    assert shutil.which("rg", path=str(shell_path)) is None
    login = shell_environment._login_environment()
    monkeypatch.setattr(
        shell_environment, "_login_environment", lambda: {**login, "PATH": str(shell_path)}
    )
    source = tmp_path / "source"
    (source / ".git").mkdir(parents=True)
    (source / ".gitignore").write_text("generated/\n.env\n")
    (source / "generated").mkdir()
    for name in ("main.py", ".env", "generated/result.txt", ".git/metadata"):
        (source / name).write_text("sample")

    result = await run_real(
        tmp_path,
        "rg --files -g '*.py' source && rg -l sample source && "
        "rg -l -uu -g '!.git' sample source && rg -n absent source",
    )
    assert result["status"] == "exited" and result["exit_code"] == 1
    assert sorted(result["output"].replace("\\", "/").splitlines()) == [
        "source/.env",
        "source/generated/result.txt",
        *["source/main.py"] * 3,
    ]


@pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("powershell.exe") is None,
    reason="Windows PowerShell 5.1",
)
def test_ssh_stock_windows_powershell_runs_pipelines_with_guarded_cmdlets(
    tmp_path: Path,
) -> None:
    native = shutil.which("powershell.exe")
    assert native is not None
    remote = tmp_path / "remote"
    remote.mkdir()
    canary = remote / "canary"
    canary.write_text("preserved", encoding="utf-8")
    # Exercise the remote side of an actual OpenSSH command without an SSH service.
    # Select the inbox shell and its modules even when pytest runs from PowerShell 7.
    target = SshDirectory("devbox", remote.as_posix(), "windows")
    start = ssh_shell_start(
        target,
        "Write-Output ('command-shell-' + $PSVersionTable.PSVersion.Major); "
        "Get-ChildItem | ForEach-Object { $_.Name }; "
        "try { Move-Item -LiteralPath (Get-Location).Path -Destination ../moved } "
        "catch { $_.FullyQualifiedErrorId }; "
        "try { Copy-Item -LiteralPath missing -Destination canary } catch { 'caught-copy' }; "
        "[int]'invalid-number'; "
        "function Invoke-Native { cmd.exe /d /c 'echo command-finished& exit 13' }; Invoke-Native",
    )
    assert isinstance(start.request, PowerShellRequest)
    # The Windows SSH server's default command interpreter can be cmd.exe.
    assert len(start.argv[-1]) < 8191
    env = {
        **os.environ,
        "PATH": os.pathsep.join(
            (str(Path(native).parent), str(Path(os.environ["SYSTEMROOT"]) / "System32"))
        ),
        "PSModulePath": str(Path(native).parent / "Modules"),
        # Keep the native shell's caches and compiler files private to this launch.
        "APPDATA": str(tmp_path),
        "LOCALAPPDATA": str(tmp_path),
        "TEMP": str(tmp_path),
        "TMP": str(tmp_path),
    }
    assert start.request.ssh_prefix
    ready = start.request.ssh_prefix + b"R\r\n"
    # The selector's child needs the complete request and EOF before it can
    # acknowledge startup. Give it both from the outset and read the raw frames
    # after selector exit. test_command_launch covers the SSH client's pipes.
    request = tmp_path / "request"
    transcript = tmp_path / "transcript"
    request.write_bytes(start.request.data)
    with (
        request.open("rb") as stdin,
        transcript.open("wb") as stdout,
        subprocess.Popen(
            [native, *start.argv[-1].split()[1:]],
            stdin=stdin,
            stdout=stdout,
            stderr=subprocess.STDOUT,
            cwd=tmp_path,
            env=env,
            # CREATE_SUSPENDED keeps the selector and compiler in the same Job.
            creationflags=subprocess_creation_flags(new_process_group=True) | 0x00000004,
        ) as process,
    ):
        try:
            with contextlib.closing(track_process_tree(process.pid)):
                psutil.Process(process.pid).resume()
                exit_code = process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            pytest.fail(
                f"SSH PowerShell did not finish, output so far: {transcript.read_bytes()!r}"
            )
        finally:
            if process.poll() is None:
                process.kill()
    output = transcript.read_bytes()
    assert output.startswith(ready), output
    assert b"command-finished\r\n" in output and b"invalid-number" in output
    assert output.count(b"\x1e" + start.request.ssh_prefix + b"E\r\n") == 1
    assert exit_code == 13, output
    assert b"command-shell-5" in output
    assert b"canary" in output and b"VBotProtectedFolder" in output
    assert b"caught-copy" in output
    assert canary.read_text(encoding="utf-8") == "preserved"


@pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("pwsh") is None, reason="Windows PowerShell 7"
)
@pytest.mark.usefixtures("share_compiled_host_cache")
@pytest.mark.asyncio
async def test_powershell_prompts_fail_at_once(tmp_path: Path) -> None:
    """User requirement: a command gets no input, so a PowerShell prompt fails at once."""
    for command, code in (
        ("Read-Host 'Name'", 1),
        ("Get-Credential", 1),
        ("$answer = Read-Host 'Name'; 'continued'", 0),
    ):
        result = await run_real(tmp_path, command)

        assert result["status"] == "exited", (command, result)
        assert result["exit_code"] == code, command
        # The hint names the parameter form instead of the prompt.
        assert "pass the value as a parameter" in result["hint"]


@real_shell_only
@pytest.mark.usefixtures("share_compiled_host_cache")
@pytest.mark.asyncio
async def test_a_command_that_asks_for_input_fails_with_the_non_interactive_hint(
    tmp_path: Path,
) -> None:
    """User requirement: a program that asks for input fails at once, with the way out."""
    result = await run_real(tmp_path, _program("-c \"input('Name: ')\""), tools=("terminal",))

    assert result["status"] == "exited" and result["exit_code"] != 0
    assert "EOFError" in result["output"]
    assert result["hint"].startswith("The program asked for input, and commands get none.")
    # test_shell_hints covers both variants of Tool availability.
    assert "terminal" in result["hint"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scratch_available", [True, False])
async def test_each_command_launch_ensures_its_sessions_scratch_tmp(
    tmp_path: Path, scratch_available: bool, caplog: pytest.LogCaptureFixture
) -> None:
    def identity(address: SessionAddress) -> str:
        if not scratch_available:
            raise RuntimeError("private Scratch lookup details")
        return "generation_" + address.session_id

    scratch_areas = ScratchAreas(
        tmp_path,
        identity=identity,
        ancestors=lambda _address: (),
        busy_sessions=lambda: (),
    )
    ordinary_environment = terminal_environment()
    temp_name = "Temp" if sys.platform == "win32" else "TEMP"
    variable = {temp_name: "requested-tmp"}
    async with started_shell(tmp_path, scratch_areas=scratch_areas) as shell:
        for count in (1, 2):
            result = data(
                await shell.call({"command": "build", "env": variable, "run_in_background": True})
            )
            assert result["status"] == "running"
            _command, environment = launched(shell.launcher, count - 1)
            if scratch_available:
                assert any(temp_name in note for note in result["notes"])
                own = Path(environment["VBOT_SCRATCH_DIR"])
                for name in ("TEMP", "TMP", "TMPDIR"):
                    assert Path(environment[name]) == own / "tmp"
                    assert Path(environment[name]).is_dir()
                # Removing it between calls must not make tempfile use the host temp.
                (own / "tmp").rmdir()
            else:
                assert "VBOT_SCRATCH_DIR" not in environment
                assert environment["TEMP"] == "requested-tmp"
                assert not result.get("notes")
                for name in ("TMP", "TMPDIR"):
                    assert environment.get(name) == ordinary_environment.get(name)
            if sys.platform == "win32":
                assert "VBOT_SCRATCH_DIR" not in shell.launcher.envs[-1]
            (await shell.started(count)).exit(0)
    if not scratch_available:
        assert sum(record.levelname == "WARNING" for record in caplog.records) == 1
        assert "private Scratch lookup details" not in caplog.text


def test_definition_states_the_host_shell_and_its_launch_options() -> None:
    windows = sys.platform == "win32"
    background = SHELL_TOOL_PARAMETERS["properties"]["run_in_background"]["description"]

    assert ("Write PowerShell, not bash or cmd:" in SHELL_TOOL_DESCRIPTION) is windows
    assert ("Use bash syntax." in SHELL_TOOL_DESCRIPTION) is not windows
    assert f"instead of {'Start-Process' if windows else 'nohup'} or a trailing &." in background
    assert SHELL_TOOL_PARAMETERS["properties"]["detached"]["type"] == "boolean"
    # The handler caps the wait; the schema names no maximum.
    assert "maximum" not in SHELL_TOOL_PARAMETERS["properties"]["timeout"]


@pytest.mark.parametrize(
    ("culture", "named"),
    [
        (PowerShellCulture("de-DE", "3,14", "13.10.2026"), True),
        (PowerShellCulture("en-GB", "3.14", "13/10/2026"), True),
        # The formats Models assume, and a culture vBot could not read, go unnamed.
        (PowerShellCulture("en-US", "3.14", "10/13/2026"), False),
        (PowerShellCulture("", "3.14", "10/13/2026"), False),
        (None, False),
    ],
)
def test_the_definition_names_the_users_number_and_date_format(
    culture: PowerShellCulture | None, named: bool
) -> None:
    # The definition is fixed when the module loads; the sentence comes from this culture.
    sentence = shell_definition._culture_sentence(culture)

    assert bool(sentence) is named
    if culture is not None and named:
        for text in (culture.name, culture.number, culture.date):
            assert text in sentence
        # Only a decimal comma needs the invariant way to write data.
        assert ("InvariantCulture" in sentence) is (culture.number != "3.14")
    assert shell_definition._culture_sentence(powershell_culture()) in SHELL_TOOL_DESCRIPTION

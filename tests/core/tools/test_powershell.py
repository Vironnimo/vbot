"""Windows commands: the PowerShell bootstrap runs the command as written.

Use CommandManager with a fresh pwsh for the process boundary, shell environment
and parser diagnostics. Related status cases share the outer pwsh startup while
the production bootstrap still creates a fresh command runspace for each one.
"""

from __future__ import annotations

import asyncio
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
import pytest_asyncio

from core.permissions import PermissionBoundary
from core.sessions import SessionAddress
from core.tools import _powershell, _powershell_host
from core.tools._command_launch import PipeLauncher
from core.tools._interpreter_host import InterpreterHost
from core.tools._powershell import (
    OUTPUT_COLUMNS,
    REQUEST_UNREADABLE_EXIT_CODE,
    PowerShellCulture,
    powershell_bootstrap,
    powershell_culture,
    powershell_literal,
    powershell_request,
)
from core.tools.command_manager import CommandManager, CommandReport, NotRunReason
from core.tools.shell_environment import RunIdentity, command_environment
from tests.directory_links import link_directory

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("pwsh") is None, reason="Real PowerShell 7"
)


async def _run(
    cwd: Path, command: str, *, prefix: str = "", cache_dir: Path | None = None
) -> tuple[int | None, str]:
    """Run *command* as the shell Tool does; return its exit code and output.

    *prefix* runs before the bootstrap.
    """
    report = await _report(cwd, command, prefix=prefix, cache_dir=cache_dir)
    transcript = report.transcript
    assert transcript.omitted_lines == 0
    return report.exit_code, "".join(f"{line}\n" for line in (*transcript.head, *transcript.tail))


async def _report(
    cwd: Path,
    command: str,
    *,
    prefix: str = "",
    cache_dir: Path | None = None,
    workdir: Path | None = None,
    sent: Callable[[bytes], bytes] | None = None,
    protected: Sequence[str] = (),
) -> CommandReport:
    """Run *command* as the shell Tool does; return the report of its end.

    *workdir* is the request's workdir instead of *cwd*, the shell's start
    directory; *sent* turns the request into what reaches the shell;
    *protected* are the request's protected folders.
    """
    layers = command_environment(RunIdentity("agent-a", "session-a", None))
    # Share compiled code across this run's cases without touching the user's cache.
    if cache_dir is None:
        cache_dir = cwd.parent / "powershell-host-cache"
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    request = powershell_request(command, str(workdir or cwd), layers.changes, protected)
    manager = CommandManager(
        launcher=PipeLauncher(warm=False), output_host=InterpreterHost.in_process()
    )
    try:
        handle = await manager.launch(
            SessionAddress(None, "agent-a", "session-a"),
            [
                pwsh,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                prefix + powershell_bootstrap(cache_dir),
            ],
            command=command,
            description=None,
            cwd=cwd,
            env=layers.base,
            origin_run_id="run-a",
            formatter=str,
            permissions=PermissionBoundary.UNRESTRICTED,
            request=request if sent is None else sent(request.data),
            not_run_codes=request.not_run_codes,
        )
        assert await manager.wait(handle.command_id, seconds=60) == "ended"
        return manager.report(handle.command_id)
    finally:
        await manager.aclose()


def _watch_host_compilation(markers: Path, *, gate: Path | None = None) -> str:
    """Observe real compiler calls without changing the command runspace."""
    directory = powershell_literal(str(markers))
    pause = ""
    if gate is not None:
        pause = (
            "$deadline = [DateTime]::UtcNow.AddSeconds(10); "
            f"while (-not [IO.File]::Exists({powershell_literal(str(gate))})) {{ "
            "if ([DateTime]::UtcNow -gt $deadline) { throw 'compiler gate timed out' }; "
            "[Threading.Thread]::Sleep(10) }; "
        )
    return (
        f"[IO.File]::WriteAllText([IO.Path]::Combine({directory}, \"$PID.ready\"), 'ready'); "
        "function Add-Type { [CmdletBinding()] param([string]$TypeDefinition, "
        "[string]$OutputAssembly, [string[]]$ReferencedAssemblies) "
        f'[IO.File]::AppendAllText([IO.Path]::Combine({directory}, "$PID.compile"), '
        '$(if ($OutputAssembly) { "disk`n" } else { "memory`n" })); '
        + pause
        + "Microsoft.PowerShell.Utility\\Add-Type @PSBoundParameters }; "
    )


def _compilation_attempts(markers: Path) -> list[str]:
    return [line for path in markers.glob("*.compile") for line in path.read_text().splitlines()]


async def _check_host_cache(tmp_path: Path, cache: Path, compilation: str | None) -> None:
    markers = tmp_path / f"{cache.name}-compiler"
    markers.mkdir()
    result = await _run(
        tmp_path,
        "'cache-output'; cmd /c exit 5",
        prefix=_watch_host_compilation(markers),
        cache_dir=cache,
    )
    assert result == (5, "cache-output\n")
    assert _compilation_attempts(markers) == ([] if compilation is None else [compilation])
    assert all(path.suffix in {".bin", ".lock"} for path in cache.iterdir())


@pytest_asyncio.fixture
async def host_cache_entry(tmp_path: Path) -> Path:
    # Compile once per worker inside the first case's isolated environment.
    # Each case mutates only its own copy and launches a fresh PowerShell.
    seed = tmp_path.parent / "host-cache-seed"
    if not seed.exists():
        await _check_host_cache(tmp_path, seed, "disk")
    (original,) = seed.glob("*.bin")
    cache = tmp_path / "host-cache"
    cache.mkdir()
    return shutil.copyfile(original, cache / original.name)


@pytest.mark.asyncio
async def test_host_cache_hit_needs_neither_source_nor_compiler(
    tmp_path: Path, host_cache_entry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = host_cache_entry.read_bytes()
    source_hash = _powershell_host._source_hash(_powershell_host.HOST_SOURCE_PATH)
    monkeypatch.setattr(_powershell_host, "HOST_SOURCE_PATH", tmp_path / "missing.cs")
    monkeypatch.setattr(_powershell_host, "_source_hash", lambda path: source_hash)
    await _check_host_cache(tmp_path, host_cache_entry.parent, None)
    assert host_cache_entry.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["checksum", "oversized"])
async def test_host_cache_rebuilds_invalid_entries(
    tmp_path: Path, host_cache_entry: Path, damage: str
) -> None:
    if damage == "checksum":
        corrupt = bytearray(host_cache_entry.read_bytes())
        corrupt[-1] ^= 1
    else:
        corrupt = bytearray(1024 * 1024 + 1)
    host_cache_entry.write_bytes(corrupt)
    await _check_host_cache(tmp_path, host_cache_entry.parent, "disk")
    assert 32 < host_cache_entry.stat().st_size < 1024 * 1024
    assert host_cache_entry.read_bytes() != corrupt


@pytest.mark.asyncio
async def test_host_cache_preserves_previous_entry_when_source_changes(
    tmp_path: Path, host_cache_entry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = host_cache_entry.read_bytes()
    changed = tmp_path / "host.cs"
    changed.write_text(
        _powershell_host.HOST_SOURCE_PATH.read_text(encoding="utf-8") + "\n// new\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(_powershell_host, "HOST_SOURCE_PATH", changed)
    await _check_host_cache(tmp_path, host_cache_entry.parent, "disk")
    assert len(list(host_cache_entry.parent.glob("*.bin"))) == 2
    assert host_cache_entry.read_bytes() == original


@pytest.mark.asyncio
async def test_host_cache_never_publishes_under_a_stale_source_hash(
    tmp_path: Path, host_cache_entry: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A source replaced after the server hashed it compiles in memory and is not
    # published under the hash the server knows.
    original = host_cache_entry.read_bytes()
    monkeypatch.setattr(_powershell_host, "_source_hash", lambda path: "c3RhbGU=")
    await _check_host_cache(tmp_path, host_cache_entry.parent, "memory")
    assert list(host_cache_entry.parent.glob("*.bin")) == [host_cache_entry]
    assert host_cache_entry.read_bytes() == original


@pytest.mark.asyncio
async def test_guards_keep_protected_folders_and_end_a_command_that_lost_its_target(
    tmp_path: Path,
) -> None:
    """The guarded cmdlets of ``_powershell.py`` (Guards), user decisions 2026-11-16."""
    box = tmp_path / "box"
    for folder in ("project/src", "plain/sub"):
        (box / folder).mkdir(parents=True)
    (box / "project" / "file.txt").write_text("x")
    link_directory(tmp_path / "alias", box)
    link_directory(tmp_path / "project-link", box / "project")
    other = tmp_path / "other"
    other.mkdir()
    declared_link = tmp_path / "declared-link"
    link_directory(declared_link, other)
    refused = (
        "Remove-Item -Recurse -Force project",
        "rm -r -fo .\\project\\* -ErrorAction SilentlyContinue",
        # The folder that holds a protected one, and the user's own folders.
        "Remove-Item -Recurse -Force .",
        'Test-Guard "$env:USERPROFILE\\*"',
        "Test-Guard C:\\*",
        "Test-Guard project -WhatIf:$false",
        "Test-Guard '..\\alias\\project'",
        "Test-Guard '..\\project-link\\*'",
        "Test-Guard '..\\declared-link' -Literal",
        "Test-Guard $extended -Literal",
        "Test-Guard $short -Literal",
        "Move-Item project moved",
        # An empty path means the profile or the current directory to PowerShell.
        "Set-Location $null",
        "Get-ChildItem ''",
        "Set-Location missing",
        "Set-Location project/file.txt",
        "Push-Location -LiteralPath project/file.txt",
        "Set-Location *",  # More than one matching directory.
    )
    # Test known system roots and alternate spellings through the real guard, with
    # no operation after it. A failed assertion must never risk non-test data.
    probe = (
        "function Test-Guard { [CmdletBinding(SupportsShouldProcess)] "
        "param([string]$Path, [switch]$Literal) "
        "[VBotGuard]::Keep($PSCmdlet, @($Path), $Literal, 'remove') }\n"
        "$extended = '\\\\?\\' + (Get-Item project).FullName\n"
        "$short = cmd /d /c 'for %I in (project) do @echo %~fsI'\n"
    )
    command = "\n".join(
        f"try {{ {statement}; 'ran-{index}' }} catch {{ \"refused-{index}: $_\" }}"
        for index, statement in enumerate(refused)
    ) + (
        # What is named singly goes, and so does a folder nobody protects.
        "\nRemove-Item project\\file.txt; Remove-Item -Recurse project\\src\n"
        # Operating on the unprotected junction itself leaves its target in place.
        "try { Test-Guard '..\\project-link' -Literal; 'link-ok' } catch { 'link-refused' }\n"
        # A separately registered link name protects only that name. The host
        # does not open configured roots to discover other target spellings.
        "try { Test-Guard '..\\other' -Literal; 'other-ok' } catch { 'other-refused' }\n"
        "Remove-Item -Recurse plain; Remove-Item -Recurse project -WhatIf | Out-Null\n"
        "try { [VBotGuard]::StopOnError([VBotSetLocation]::new()); 'no-runtime-ok' } catch {}\n"
        "try { cd -lp '' } catch [System.Management.Automation.ParameterBindingException] "
        "{ 'caught-' + $_.Exception.ParameterName }\n"
        # Binding errors from other cmdlets retain their ordinary statement scope.
        "Get-Item -LiteralPath ''\n"
        "[pscustomobject]@{ LiteralPath = 'project' } | Push-Location -PassThru | "
        "ForEach-Object { 'entered-' + (Split-Path -Leaf $_.Path) }; Pop-Location\n"
        "Set-Location missing -ErrorAction SilentlyContinue; Set-Location project; Set-Location -\n"
        "\"left: $((Get-ChildItem -Name) -join ',') in $(Split-Path -Leaf $PWD)\""
    )

    code, output = await _run_protected(
        box, probe + command, [str(box / "project"), str(declared_link)]
    )

    assert code == 0, output
    for index, statement in enumerate(refused):
        assert f"refused-{index}: " in output and f"ran-{index}" not in output, output
        if statement.startswith("Test-Guard "):
            message = output.split(f"refused-{index}: ", 1)[1].splitlines()[0]
            assert "vBot protects this folder." in message
    assert "caught-LiteralPath" in output and "entered-project" in output
    assert "link-ok" in output and "no-runtime-ok" in output and "other-ok" in output
    assert "vBot protects this folder." in output
    assert "left: project in box" in output
    assert list((box / "project").iterdir()) == []

    # Unhandled, each ends the whole command: nothing goes on in the old directory.
    code, output = await _run_protected(box, "cd missing\n'not-run'", [])
    assert code == 1 and "Cannot find path" in output and "not-run" not in output


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "Set-Location -LiteralPath ''",
        "$dest = @{ LiteralPath = @('one', 'two') }; function enter { pushd @dest }; enter",
        "[pscustomobject]@{ LiteralPath = '' } | Set-Location",
        "Push-Location -LiteralPath ''",
    ],
    ids=["empty", "array-via-splat-and-alias", "pipeline-property", "empty-push"],
)
async def test_invalid_location_argument_ends_before_relative_work(
    tmp_path: Path, change: str
) -> None:
    code, output = await _run(tmp_path, change + "\nSet-Content wrong-folder.txt ran")
    assert code == 1 and "LiteralPath" in output, output
    assert not (tmp_path / "wrong-folder.txt").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "write",
    [
        "'fresh' | Set-Content -LiteralPath task.ps1",
        "Get-Item task.ps1 | ForEach-Object { Set-Content $_.FullName fresh }",
        "$result = $(Set-Content task.ps1 fresh; 'next'); if (!$?) { 'checked-too-late' }",
        "Set-Content -LiteralPath '' -Value fresh",
        "'fresh' | Out-File task.ps1",
        "'fresh' > task.ps1",
        "& { 'x' > inner.txt; if (!$?) { 'handled' } } > missing/task.ps1",
        "'fresh' > missing/task.ps1 2>$null",
        "cmd /d /c echo fresh > missing/task.ps1",
        "Copy-Item -LiteralPath missing.ps1 -Destination task.ps1",
    ],
    ids=[
        "set-content",
        "provider-pipeline",
        "outer-status-check",
        "binding",
        "out-file",
        "redirect",
        "outer-redirect",
        "two-redirects",
        "native-redirect",
        "copy-item",
    ],
)
async def test_failed_write_stops_before_running_a_stale_script(tmp_path: Path, write: str) -> None:
    script = tmp_path / "task.ps1"
    script.write_text("'stale-script'")
    script.chmod(stat.S_IREAD)
    try:
        code, output = await _run(tmp_path, f"'before-write'\n{write}\n& .\\task.ps1")
    finally:
        script.chmod(stat.S_IREAD | stat.S_IWRITE)

    assert code == 1 and "before-write" in output, output
    assert "task.ps1" in output or "LiteralPath" in output or "missing.ps1" in output, output
    assert "stale-script" not in output
    assert script.read_text() == "'stale-script'"


@pytest.mark.asyncio
async def test_handled_write_failures_allow_recovery(tmp_path: Path) -> None:
    result = await _run(
        tmp_path,
        "try { Set-Content missing/file.txt fresh } catch { 'caught-write' }\n"
        "Copy-Item missing.txt destination.txt -ErrorAction SilentlyContinue\n"
        "Set-Content source.txt fresh\n"
        "Copy-Item source.txt destination.txt\n"
        "Get-Content destination.txt | Out-File copy.txt\n"
        "Get-Content copy.txt > final.txt\n"
        "Get-Content final.txt",
    )
    assert result == (0, "caught-write\nfresh\n")


@pytest.mark.asyncio
async def test_explicit_write_status_checks_keep_control(tmp_path: Path) -> None:
    code, output = await _run(
        tmp_path,
        "$null = Copy-Item missing.txt x.txt || Write-Host 'fallback'\n"
        "'ready' && Set-Content missing/x.txt data || Write-Output 'second-fallback'\n"
        "'data' > missing/out.txt\nif (-not $?) { 'redirect-failed' }\n"
        "Set-Content missing/file.txt data\n$ok = [bool]$?\nif (!$ok) { 'write-failed' }\n"
        "$status = $(Copy-Item missing.txt x.txt; if ($false -eq $?) { 'copy-failed' }); $status\n"
        "$result = @(Copy-Item missing.txt x.txt); if (!$?) { 'nested-copy-failed' }\n"
        "'value' | Out-File missing/file.txt -ErrorAction Continue\n"
        "Set-Content -Value x -ErrorAction SilentlyContinue\n"
        "Copy-Item -ea Continue\n"
        "'end-of-script'",
    )
    assert code == 0, output
    for marker in (
        "fallback",
        "second-fallback",
        "redirect-failed",
        "write-failed",
        "copy-failed",
        "nested-copy-failed",
        "end-of-script",
    ):
        assert marker in output.splitlines(), output


async def _run_protected(cwd: Path, command: str, protected: list[str]) -> tuple[int | None, str]:
    transcript = (report := await _report(cwd, command, protected=protected)).transcript
    return report.exit_code, "\n".join((*transcript.head, *transcript.tail))


@pytest.mark.asyncio
async def test_host_cache_failure_preserves_command_output_and_exit(tmp_path: Path) -> None:
    # A file where a cache directory is required is never a usable cache. Its
    # contents must survive while the command uses in-memory compilation.
    cache = tmp_path / "not-a-directory"
    cache.write_text("keep this file")
    markers = tmp_path / "compiler"
    markers.mkdir()

    result = await _run(
        tmp_path,
        "[Console]::Error.WriteLine('cache-output'); $Host.SetShouldExit(7)",
        prefix=_watch_host_compilation(markers),
        cache_dir=cache,
    )

    assert result == (7, "cache-output\n")
    assert _compilation_attempts(markers) == ["memory"]
    assert cache.read_text() == "keep this file"


@pytest.mark.asyncio
async def test_concurrent_host_cache_misses_publish_one_complete_entry(tmp_path: Path) -> None:
    cache = tmp_path / "host-cache"
    markers = tmp_path / "compiler"
    markers.mkdir()
    gate = tmp_path / "compile-now"
    prefix = _watch_host_compilation(markers, gate=gate)
    async with asyncio.TaskGroup() as group:
        calls = [
            group.create_task(_run(tmp_path, "'cache-output'", prefix=prefix, cache_dir=cache))
            for _ in range(3)
        ]
        try:
            async with asyncio.timeout(10):
                while len(list(markers.glob("*.ready"))) != 3:
                    await asyncio.sleep(0.01)
        finally:
            gate.touch()

    assert [call.result() for call in calls] == [(0, "cache-output\n")] * 3
    assert _compilation_attempts(markers) == ["disk"]
    assert len(list(cache.glob("*.bin"))) == 1
    assert all(path.suffix in {".bin", ".lock"} for path in cache.iterdir())
    forbidden = "function Add-Type { throw 'compiler must not run on a hit' }; "
    assert await _run(tmp_path, "'cache-output'", prefix=forbidden, cache_dir=cache) == (
        0,
        "cache-output\n",
    )


# --- Exit status, errors and text --------------------------------------------


# The user's format, which the shell Tool's description names; read without a shell.
_CULTURE = powershell_culture() or PowerShellCulture("unread", "unread", "unread")


_PRINTED_ERROR_TEXT = "; ".join(
    [
        "Write-Output 'MethodInvocationException: printed test failure'",
        "[Console]::Error.WriteLine('Write-Error: printed diagnostic')",
        f"& '{sys.executable}' -c 'import sys; sys.stderr.write(\"native stderr sentinel\\n\")'",
        "Write-Warning 'test warning'",
    ]
)


def _check_commands(tmp_path: Path, *cases: tuple[str, int, tuple[str, ...]]) -> None:
    """Run related commands in distinct workdirs with stdin already at EOF.

    Invoking the unmodified bootstrap as a script makes its exit code available
    as $LASTEXITCODE. Only use this for cases that leave the process environment
    alone and need no launcher, receipt or parser-error handling.
    """
    layers = command_environment(RunIdentity("agent-a", "session-a", None))
    runner = tmp_path / "bootstrap.ps1"
    runner.write_text(
        powershell_bootstrap(tmp_path.parent / "powershell-host-cache"), encoding="utf-8"
    )
    requests = []
    for index, (command, _, _) in enumerate(cases):
        workdir = tmp_path / str(index)
        workdir.mkdir()
        request = powershell_request(command, str(workdir), layers.changes)
        # Request fields are ASCII and never contain a pipe.
        requests.append(request.data.rstrip(b"\n").replace(b"\n", b"|") + b"\n")
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    run = """
    $runner = Join-Path $PWD bootstrap.ps1
    foreach ($request in @($input)) {
        $LASTEXITCODE = $null
        $request.Split('|') | & $runner
        [Console]::WriteLine("<<exit>>$LASTEXITCODE")
    }
    exit 0
    """
    result = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-Command", run],
        cwd=tmp_path,
        env=layers.base,
        input=b"".join(requests),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=20,
    )
    output = result.stdout.decode().replace("\r\n", "\n")
    for command, expected, shows in cases:
        body, marker, tail = output.partition("<<exit>>")
        code, newline, output = tail.partition("\n")
        assert marker and newline and code.isdecimal(), (command, body, code)
        _check_status(tmp_path, command, expected, shows, (int(code), body))
    assert result.returncode == 0 and not output, output


def _check_status(
    tmp_path: Path,
    command: str,
    exit_code: int,
    shows: tuple[str, ...],
    result: tuple[int | None, str],
) -> None:
    code, output = result
    assert code == exit_code, (command, output)
    for text in shows:
        assert text in output, command
    assert "silenced-sentinel" not in output, command
    # The command's own paths may name vBot: tests run under <repo>-data/.tmp.
    own_output = output.replace(str(tmp_path), "")
    assert "vBot" not in own_output and "__vbot" not in own_output, command


def test_the_last_statement_decides_the_exit_code(tmp_path: Path) -> None:
    _check_commands(
        tmp_path,
        # A param block keeps its meaning, and the last program's exit status becomes
        # the command's exit code.
        (
            f"param($code = 3) & '{sys.executable}' -c \"raise SystemExit($code)\"",
            3,
            (),
        ),
        # A later statement's success decides.
        (f"& '{sys.executable}' -c 'raise SystemExit(5)'\n'after'", 0, ("after",)),
        # A call reports its last statement's native exit code, as bash reports a
        # function's status, through functions, script blocks and scripts; a later
        # statement inside the call decides instead.
        (
            "Set-Content fail.ps1 'cmd /c exit 6'\nfunction f { & { & .\\fail.ps1 } }\nf",
            6,
            (),
        ),
        (
            "Set-Content fail.ps1 'exit 5'; Set-Alias s .\\fail.ps1; function f { s }; f",
            5,
            (),
        ),
        ("function f { cmd /c exit 5; 'after-call' }\nf", 0, ("after-call",)),
    )


def test_pipeline_chain_exit_codes(tmp_path: Path) -> None:
    _check_commands(
        tmp_path,
        ("function f { cmd /c exit 6 && 'skipped' }; f", 6, ()),
        ("function f { cmd /c exit 6 || 'handled' }; f", 0, ("handled",)),
        ("function inner { cmd /c exit 5 }; function f { inner && 'ran' }; f", 0, ("ran",)),
    )


def test_return_and_finally_decide_the_function_exit_code(tmp_path: Path) -> None:
    _check_commands(
        tmp_path,
        (
            "function f { try { cmd /c exit 7; return } finally { 'finished' } }; f",
            0,
            ("finished",),
        ),
        ("function f { cmd /c exit 7; return; 'skipped' }; f", 7, ()),
        (
            "function f { foreach ($i in 1..3) { if ($i -eq 1) { cmd /c exit 7; return } }; "
            "'skipped' }; f",
            7,
            (),
        ),
        (
            "function f { begin { cmd /c exit 7; return } end { 'later-block' } }; f",
            0,
            ("later-block",),
        ),
        # What ran decides, not the text: through conditions and try blocks, never
        # a program that did not run, and an error after a program leaves $?.
        ("function f { if ($true) { try { cmd /c exit 5 } finally {} } }\nf", 5, ()),
        (
            "cmd /c exit 7\nfunction f { return 'returned-sentinel'; cmd /c exit 0 }\nf",
            0,
            ("returned-sentinel",),
        ),
    )


def test_only_an_invoked_native_program_can_supply_its_exit_code(tmp_path: Path) -> None:
    _check_commands(
        tmp_path,
        ("cmd /c exit 5; Get-Item missing-sentinel", 1, ("missing-sentinel",)),
        # Actual native starts include resolved CommandInfo, aliases and commands
        # hidden from the script debugger. A manually written variable is no exit.
        ("$command = Get-Command cmd; & $command /c exit 7", 7, ()),
        ("Set-Alias c cmd; c /c exit 5", 5, ()),
        ("function f { [System.Diagnostics.DebuggerHidden()] param(); cmd /c exit 7 }; f", 7, ()),
        (
            "function f { Set-Variable LASTEXITCODE 7 -Scope Global }; f; "
            "function g { Set-Item Variable:global:LASTEXITCODE 9 }; g",
            0,
            (),
        ),
    )


def test_native_exits_and_subsequent_errors(tmp_path: Path) -> None:
    _check_commands(
        tmp_path,
        ("cmd /c exit 7; Get-Item silenced-sentinel -ErrorAction Ignore", 1, ()),
        (
            "$PSNativeCommandUseErrorActionPreference = $true; function f { cmd /c exit 5 }; f",
            5,
            ("NativeCommandExitException",),
        ),
        (
            "$PSNativeCommandUseErrorActionPreference = $true; "
            "cmd /c exit 5; Get-Item silenced-sentinel -ErrorAction Ignore",
            1,
            ("NativeCommandExitException",),
        ),
        (
            "$PSNativeCommandUseErrorActionPreference = $true; $ErrorActionPreference = 'Stop'; "
            "cmd /c exit 7; 'after-native-exit'",
            7,
            ("NativeCommandExitException",),
        ),
        (
            "$PSNativeCommandUseErrorActionPreference = $true; $ErrorActionPreference = 'Stop'; "
            "try { cmd /c exit 7 } catch {}; Get-Item missing-sentinel",
            1,
            ("missing-sentinel",),
        ),
    )


def test_errors_keep_their_visibility_and_output_order(tmp_path: Path) -> None:
    _check_commands(
        tmp_path,
        # An unknown pipeline command exits instead of waiting for input.
        (
            "Get-ChildItem . | vbot_missing_pipeline_command",
            1,
            ("vbot_missing_pipeline_command", "is not recognized"),
        ),
        # An error behind a successful end shows as PowerShell printed it, and a
        # silenced one stays silent, also when it fails the last statement.
        ("Get-Item shown-sentinel\n'finished'", 0, ("shown-sentinel", "finished")),
        # An error shows between the rows printed before and after it.
        (
            "1..3 | ForEach-Object { if ($_ -eq 2) { Write-Error 'between-sentinel' } "
            'else { [pscustomobject]@{ N = "row-$_" } } }',
            0,
            ("row-1\nWrite-Error: between-sentinel\nrow-3",),
        ),
        (
            "Get-ChildItem silenced-sentinel -ErrorAction SilentlyContinue | Select-Object Name",
            1,
            (),
        ),
        (
            f"Remove-Item silenced-sentinel -ea 0\n& '{sys.executable}' -c 'raise SystemExit(1)'",
            1,
            (),
        ),
    )


def test_explicit_exit_codes_and_control_flow(tmp_path: Path) -> None:
    _check_commands(
        tmp_path,
        # Explicit control flow keeps its meaning; break and continue outside a loop
        # end the command with the status plain pwsh reports.
        ("Write-Error 'recorded-sentinel'; exit 0", 0, ()),
        ("Write-Error 'break-sentinel'; break\n'not-run'", 1, ("break-sentinel",)),
        ("$Host.SetShouldExit(7); cmd /c exit 3", 7, ()),
        ("$Host.SetShouldExit(7); exit 3", 3, ()),
        ("$Host.SetShouldExit(7); throw 'host-sentinel'", 7, ("host-sentinel",)),
    )


def test_language_mode_changes_keep_the_exit_code(tmp_path: Path) -> None:
    _check_commands(
        tmp_path,
        # The command can change its language mode without disabling the runner
        # which reports its actual status, or causing bootstrap errors to leak.
        (
            "$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'; cmd /c exit 5",
            5,
            (),
        ),
        (
            "$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'; "
            "Get-Item silenced-sentinel -ErrorAction Ignore",
            1,
            (),
        ),
        ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'; exit 3", 3, ()),
    )


def test_named_blocks_and_clean_keep_the_last_status(tmp_path: Path) -> None:
    _check_commands(
        tmp_path,
        # Named blocks keep their execution semantics, and the last one its exit status.
        (
            "begin { 'begin-sentinel' } end { 'end-sentinel' }",
            0,
            ("begin-sentinel\nend-sentinel",),
        ),
        ("begin { 'begin-sentinel' } process { cmd /c exit 3 }", 3, ("begin-sentinel",)),
        # A clean block runs last and decides, wherever it stands in the text; its
        # errors are dropped as in plain pwsh.
        (
            "end { 'end-sentinel' } clean { Write-Error 'silenced-sentinel' }",
            1,
            ("end-sentinel",),
        ),
        ("clean { cmd /c exit 7 } end { 'end-sentinel' }", 7, ("end-sentinel",)),
        ("end { Write-Error 'end-sentinel' } clean { exit 7 }", 1, ("end-sentinel",)),
        (
            "end { function global:Write-Error { 'silenced-sentinel' }; "
            "$PSDefaultParameterValues = @{'Write-Error:OutVariable' = 'global:helperSideEffect'}; "
            "$PSModuleAutoLoadingPreference = 'None'; cmd /c exit 5 } "
            "clean { [Console]::WriteLine('clean: ' + $?); "
            "[Console]::WriteLine('exists: ' + "
            "[bool]$ExecutionContext.SessionState.PSVariable.Get('helperSideEffect')); "
            "[Console]::WriteLine('defaults: ' + $PSDefaultParameterValues.Count) }",
            0,
            ("clean: False\nexists: False\ndefaults: 1",),
        ),
    )


def test_top_level_return_keeps_the_returned_expressions_status(tmp_path: Path) -> None:
    _check_commands(
        tmp_path,
        # A top-level return before the end keeps the last statement's status.
        ("return (Write-Error 'return-sentinel')\n'not-run'", 1, ("Write-Error: return-sentinel",)),
        ("return (cmd /c exit 7)", 7, ()),
        ("return @(cmd /c exit 7)", 7, ()),
        ("return @(cmd /c exit 7; 'after-call')", 0, ("after-call",)),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "exit_code", "shows"),
    [
        # #requires keeps its meaning at the start of the command.
        ("#requires -Version 7\n'requires-sentinel'", 0, ("requires-sentinel",)),
        # PowerShell's messages are English whatever the display language; numbers
        # and dates keep the user's own regional format, the one vBot read. -f
        # writes it too, string expansion the invariant 3.14 (the definition says so).
        (
            "(Get-UICulture).Name\n(Get-Culture).Name\n3.14\n"
            "[datetime]::new(2026, 10, 13).ToString('d')\n'{0}' -f 3.14\n\"$(3.14)\"\n"
            "Get-Item does-not-exist",
            1,
            (
                f"en-US\n{_CULTURE.name}\n{_CULTURE.number}\n{_CULTURE.date}\n"
                f"{_CULTURE.number}\n3.14\n",
                "Cannot find path",
                "does-not-exist",
            ),
        ),
        # A syntax error names the command's own line, in UTF-8, and runs nothing.
        (
            "'not-run'\nWrite-Output ('ä' + )",
            1,
            (
                "ParserError",
                "2 |  Write-Output ('ä' + )",
                "You must provide a value expression following the '+' operator.",
            ),
        ),
        # An assignment to a read-only or constant variable, which PowerShell reports
        # only where it runs, fails the same way, also as a loop variable in code
        # that never runs; $Error has no AllScope, so a function assigns a local one.
        (
            "'silenced-sentinel'\n$home = 'elsewhere'",
            1,
            (
                "ParserError",
                "2 |  $home = 'elsewhere'",
                "Cannot overwrite variable HOME because it is read-only or constant.",
            ),
        ),
        (
            "'silenced-sentinel'\nfunction f { foreach ($global:PID in 1) {} }",
            1,
            ("ParserError", "Cannot overwrite variable PID because it is read-only or constant."),
        ),
        (
            "'silenced-sentinel'\nSet-Variable -Value 'elsewhere' -Name 'global:home' "
            "-Force:$false -WhatIf:$false\n'finished'",
            1,
            ("ParserError", "HOME"),
        ),
        (
            "'silenced-sentinel'\nNew-Variable HOME 'elsewhere' -Force:($false)\n'finished'",
            1,
            ("ParserError", "HOME"),
        ),
        (
            "'silenced-sentinel'\n$also = 'other'; sv -n:$also,PID 42 -Force\n'finished'",
            1,
            ("ParserError", "PID"),
        ),
        (
            "'silenced-sentinel'\nSet-Variable -Name H?ME -Value harmless -Include home\n"
            "'finished'",
            1,
            ("ParserError", "HOME"),
        ),
        (
            "function f { $Error = 'local'; $Error }\n$env:HOME = 'env'; $null = 1; $args = 2\n"
            "$sb = { param($x = $home) $x }\n\"$(f)-$env:HOME-$(& $sb 'arg')\"",
            0,
            ("local-env-arg",),
        ),
        # A variable the command reads but never assigns would be empty, so
        # "$NAME/*" would be the drive's root: refused the same way. Bash's
        # NAME=value assigns nothing.
        (
            "'silenced-sentinel'\nNAME=value\nRemove-Item \"$NAME/*\" -WhatIf",
            1,
            (
                "ParserError",
                "The variable '$NAME' cannot be retrieved because it has not been set.",
            ),
        ),
        # Every way a command gives a variable a value counts, and so does what
        # PowerShell sets itself; a command that can create variables unseen is
        # not checked.
        (
            "$a = 1; $b, $c = 2, 3; $n++; $total += 1; [int]$typed = 4\n"
            "foreach ($item in 5) {}; function f($p) { $p }\n"
            "$parsed = 0; $null = [int]::TryParse('6', [ref]$parsed)\n"
            "Get-Date -OutVariable now | Out-Null; 7 | ForEach-Object { $piped = $_ }\n"
            "try { throw 'x' } catch { $caught = \"$_\" }\n"
            "'x' -match 'x' | Out-Null; $where = \"$PWD $env:NOT_SET $PSVersionTable\"\n"
            '"$a$b$c$n$total$typed$item$parsed$($now.Count)$piped$caught$($Matches[0])"',
            0,
            ("123114561" + "7xx",),
        ),
        (
            "Set-Variable later 8; $name = 'label'; New-Variable $name HOME\n"
            "function f { Set-Variable Error 'local'; $Error }\n"
            "Set-Variable HOME ignored -WhatIf; sv H?ME ignored -Exclude HOME\n"
            "New-Variable 'H?ME' literal\n"
            "Set-Variable HOME changed -Force\n"
            '"dynamic-$later-$never-$label-$(f)-$HOME-${H?ME}"',
            0,
            ("dynamic-8--HOME-local-changed-literal",),
        ),
        # Printed error text, warnings, and native stderr pass unchanged. Quotes
        # reach PowerShell unchanged, including typographic ones.
        (
            _PRINTED_ERROR_TEXT + "\n$text = @'\nit's ‘typographic’\n'@\n$text",
            0,
            (
                "MethodInvocationException: printed test failure",
                "Write-Error: printed diagnostic",
                "native stderr sentinel",
                "test warning",
                "it's ‘typographic’",
            ),
        ),
        # Objects the table formatter holds still print before the exit; a native
        # program has no terminal, for input or output.
        (
            "Get-Location\n[pscustomobject]@{ Name = 'table-sentinel' } | Select-Object Name\n"
            f"& '{sys.executable}' -c "
            "\"import sys; print('tty', sys.stdin.isatty(), sys.stdout.isatty())\"",
            0,
            ("table-sentinel", "tty False False"),
        ),
        # A formatted row keeps the commands' width instead of a pipe's 120 columns.
        (
            "[pscustomobject]@{ Name = 'wide-sentinel'; Value = 'v' * 300 } | Format-Table",
            0,
            ("wide-sentinel " + "v" * (OUTPUT_COLUMNS - len("wide-sentinel ") - 2) + "…",),
        ),
    ],
    ids=[
        "requires",
        "english-messages-own-culture",
        "parse-error",
        "read-only-assignment",
        "read-only-loop-variable-in-uncalled-code",
        "read-only-set-variable",
        "read-only-new-variable",
        "read-only-constant-despite-force",
        "read-only-wildcard-target",
        "writable-assignments",
        "unassigned-variable",
        "assigned-variables",
        "variables-created-unseen",
        "printed-text-and-quotes",
        "formatted-objects-and-native-program-without-tty",
        "wide-table",
    ],
)
async def test_shell_parsing_and_output(
    tmp_path: Path, command: str, exit_code: int, shows: tuple[str, ...]
) -> None:
    _check_status(tmp_path, command, exit_code, shows, await _run(tmp_path, command))


@pytest.mark.asyncio
async def test_external_scripts_can_assign_globals_before_a_read(tmp_path: Path) -> None:
    (tmp_path / "sets.ps1").write_text("$global:zzprobe = 42", encoding="utf-8")

    assert await _run(tmp_path, "& ./sets.ps1; $zzprobe") == (0, "42\n")
    for command, unknown in (
        ("& ./sets.ps1 $unknownArgument; $zzprobe", "$unknownArgument"),
        ("function Unused { & ./sets.ps1 }; $zzprobe", "$zzprobe"),
        ("if ($false) { & ./sets.ps1 }; $zzprobe", "$zzprobe"),
    ):
        code, output = await _run(tmp_path, command)
        assert code == 1 and "ParserError" in output and unknown in output


@pytest.mark.asyncio
async def test_a_failed_guard_import_refuses_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = _powershell._RUNNER_PATH.read_text(encoding="utf-8")
    import_argument = "'Assembly', [VBotGuard].Assembly"
    assert import_argument in original
    runner = tmp_path / "runner.ps1"
    runner.write_text(
        original.replace(import_argument, "'Name', 'VBotTestMissingGuardModule'"),
        encoding="utf-8",
    )
    monkeypatch.setattr(_powershell, "_RUNNER_PATH", runner)
    marker = tmp_path / "ran.txt"

    report = await _report(
        tmp_path, f"Set-Content -LiteralPath {powershell_literal(str(marker))} -Value ran"
    )

    assert report.not_run == "guards_unavailable"
    assert report.transcript.total_lines == 0 and not marker.exists()


@pytest.mark.asyncio
async def test_error_observation_distinguishes_the_same_visible_diagnostic(tmp_path: Path) -> None:
    # Only the first invocation sends a marked ErrorRecord to the final formatter.
    # The second prints the same diagnostic after handling its own errors.
    failed = await _report(tmp_path, "[int]'not-a-number'; 'finished'")
    assert failed.exit_code == 0 and failed.powershell_error is True
    lines = (*failed.transcript.head, *failed.transcript.tail)
    assert any("not-a-number" in line for line in lines)
    (tmp_path / "previous.log").write_text("\n".join(lines), encoding="utf-8")
    clean = await _report(
        tmp_path,
        "try { [int]'caught' } catch {}; & { [int]'redirected' } 2>$null; "
        "Write-Error 'silent' -ErrorAction SilentlyContinue; "
        "$captured = & { Write-Error 'captured' } 2>&1; "
        "Get-Content -LiteralPath previous.log | Format-List | Out-Host; exit 0",
    )
    assert clean.exit_code == 0 and clean.powershell_error is False
    assert (*clean.transcript.head, *clean.transcript.tail) == lines


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sink,observed", [("Out-Host", True), ("Out-Default", True), ("Format-List", None)]
)
async def test_observed_source_of_a_formatted_error(
    tmp_path: Path, sink: str, observed: bool | None
) -> None:
    report = await _report(tmp_path, f"& {{ Write-Error 'inner-error' }} 2>&1 | {sink}; 'done'")
    assert report.exit_code == 0 and report.powershell_error is observed
    assert any("inner-error" in line for line in (*report.transcript.head, *report.transcript.tail))


@pytest.mark.asyncio
async def test_the_command_starts_like_a_new_shell(tmp_path: Path) -> None:
    # Errors recorded before the command, as the bootstrap's own can be, are gone.
    prefix = "Write-Error 'before-sentinel' -ErrorAction SilentlyContinue; "
    names = (
        "(Get-Variable).Name -join ','\n(Get-ChildItem function:).Name -join ','; "
        "$ExecutionContext.InvokeCommand.GetCommand('Out-Host', 'Cmdlet').ImplementingType.FullName"
    )
    command = (
        f"{names}\n'errors: ' + $Error.Count + ', last exit code: ' + ($null -eq $LASTEXITCODE)\n"
        # Traces and error positions show the command's own lines and none of vBot's.
        "Set-PSDebug -Trace 1\nfunction f { cmd /c exit 4 }\nf\n"
        "$ErrorView = 'NormalView'; Write-Error 'stopped' -ErrorAction Stop"
    )
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    plain = await asyncio.create_subprocess_exec(
        pwsh,
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        names,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        cwd=tmp_path,
    )
    new_shell, _ = await plain.communicate()

    code, output = await _run(tmp_path, command, prefix=prefix)

    assert code == 1
    lines = output.splitlines()
    # Variable and function names and public cmdlet metadata match a new pwsh.
    assert lines[:3] == new_shell.decode().splitlines()
    assert lines[3] == "errors: 0, last exit code: True"
    assert [line for line in lines if line.startswith("DEBUG:")] == [
        "DEBUG:    6+  >>>> f",
        "DEBUG:    5+ function f  >>>> { cmd /c exit 4 }",
        "DEBUG:    5+ function f {  >>>> cmd /c exit 4 }",
        "DEBUG:    5+ function f { cmd /c exit 4  >>>> }",
        "DEBUG:    7+  >>>> $ErrorView = 'NormalView'; Write-Error 'stopped' -ErrorAction Stop",
        "DEBUG:    7+ $ErrorView = 'NormalView';  >>>> Write-Error 'stopped' -ErrorAction Stop",
    ]
    assert "At line:7 char:28\n" in output


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("begin", "runs"),
    [
        ("", True),
        ("$null = @($input)", False),
        ("if ($false) { $global:input }", False),
        ("function unused { $input }", True),
        ("$null = $env:input; $null = ${local:other:input}", True),
    ],
    ids=["standalone", "empty-input", "lexical-input", "nested-input", "distinct-variables"],
)
async def test_empty_console_input_preserves_process_block_effects(
    tmp_path: Path, begin: str, runs: bool
) -> None:
    # ConsoleHost treats a root reference to $input as an input stream. With
    # closed stdin that stream has no objects, so process must never run.
    marker = tmp_path / "process.txt"
    command = (
        f"begin {{ {begin} }} process {{ Add-Content -LiteralPath '{marker}' -Value 'executed' }} "
        "end { 'end-sentinel' }"
    )

    code, output = await _run(tmp_path, command)

    assert (code, output) == (0, "end-sentinel\n")
    assert marker.exists() is runs
    if runs:
        assert marker.read_text() == "executed\n"


@pytest.mark.asyncio
async def test_an_initial_language_policy_runs_nothing_and_reports_why(tmp_path: Path) -> None:
    marker = tmp_path / "ran.txt"

    report = await _report(
        tmp_path,
        f"New-Item -ItemType File -Path '{marker}'",
        prefix="$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'; ",
    )

    assert report.not_run == "language_mode_unavailable"
    assert report.transcript.total_lines == 0
    assert not marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["default", "custom", "failed", "exit-nested", "host-exit"])
async def test_nested_prompt_uses_the_commands_scope_and_returns_at_eof(
    tmp_path: Path, kind: str
) -> None:
    marker = tmp_path / "prompt.txt"
    command = ""
    if kind in {"custom", "host-exit"}:
        command = (
            f"function prompt {{ Add-Content -LiteralPath '{marker}' -Value $NestedPromptLevel; "
            "'custom:' + $NestedPromptLevel + '>' }; "
        )
    elif kind == "failed":
        command = "function prompt { throw 'suppressed' }; "
    elif kind == "exit-nested":
        command = "function prompt { $Host.ExitNestedPrompt(); 'not-printed' }; "
    if kind == "host-exit":
        command += "$Host.SetShouldExit(7); "
    command += "$Host.EnterNestedPrompt(); $Host.EnterNestedPrompt(); 'after'"
    if kind == "failed":
        command += "; $Error.Count; $?"
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    plain = await asyncio.create_subprocess_exec(
        pwsh,
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=tmp_path,
    )
    direct, _ = await plain.communicate()

    code, output = await _run(tmp_path, command)

    assert code == plain.returncode
    assert output == direct.decode().replace("\r\n", "\n")
    if kind == "custom":
        # One invocation per shell: the second nested prompt sees the same EOF.
        assert marker.read_text() == "1\n1\n"
    else:
        assert not marker.exists()


def _without_terminator(request: bytes) -> bytes:
    return request[: request.rindex(b".\n")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix", ["exit 0\n", "$null = @($input)\nexit 0\n"], ids=["before-read", "after-read"]
)
async def test_a_clean_shell_exit_without_receiving_the_command_is_not_success(
    tmp_path: Path, prefix: str
) -> None:
    marker = tmp_path / "ran.txt"
    command = f"Set-Content -LiteralPath {powershell_literal(str(marker))} -Value ran"
    if prefix.startswith("exit"):
        command += "\n#" + "x" * 131072  # Also exceeds the request pipe's capacity.
    report = await _report(tmp_path, command, prefix=prefix)
    assert report.not_run == "request_unreadable" and report.status == "failed"
    assert report.transcript.total_lines == 0 and not marker.exists()


def _cut_in_command(characters: int) -> Callable[[bytes], bytes]:
    def cut(request: bytes) -> bytes:
        command = request.splitlines()[2]
        return request[: request.index(command) + characters]

    return cut


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sent", "workdir", "not_run"),
    [
        (_without_terminator, None, "request_unreadable"),
        (_cut_in_command(6), None, "request_unreadable"),
        # Base64 that decodes, cut where a quantum ends.
        (_cut_in_command(8), None, "request_unreadable"),
        # Complete base64 with an invalid UTF-8 environment value.
        (
            lambda request: request.replace(b"\n.\n", b"\nREFUQQ== 7aCA\n.\n"),
            None,
            "request_unreadable",
        ),
        # A shell that waited elsewhere enters a workdir removed since the call was checked.
        (None, "gone", "workdir_unavailable"),
    ],
    ids=[
        "no-terminator",
        "cut-in-command",
        "cut-at-base64-boundary",
        "invalid-utf8",
        "workdir-gone",
    ],
)
async def test_a_request_the_shell_cannot_read_or_enter_runs_nothing_and_says_so(
    tmp_path: Path,
    sent: Callable[[bytes], bytes] | None,
    workdir: str | None,
    not_run: NotRunReason,
) -> None:
    marker = tmp_path / "ran.txt"
    command = f"New-Item -ItemType File -Path '{marker}'"

    report = await _report(
        tmp_path, command, workdir=tmp_path / workdir if workdir else None, sent=sent
    )

    assert report.not_run == not_run
    assert report.transcript.total_lines == 0
    assert not marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sent", [None, lambda _request: b""], ids=["command-exits-with-it", "request-without-code"]
)
async def test_an_exit_code_alone_never_says_that_nothing_ran(
    tmp_path: Path, sent: Callable[[bytes], bytes] | None
) -> None:
    # Only the code drawn for the request says so: a command that ran can exit with
    # any other, also with the code a request too short to carry its own ends with.
    marker = tmp_path / "ran.txt"
    command = (
        f"$null = New-Item -ItemType File -Path '{marker}'; exit {REQUEST_UNREADABLE_EXIT_CODE}"
    )

    report = await _report(tmp_path, command, sent=sent)

    assert (report.exit_code, report.not_run) == (REQUEST_UNREADABLE_EXIT_CODE, None)
    assert report.transcript.total_lines == 0
    assert marker.exists() is (sent is None)


@pytest.mark.asyncio
async def test_output_keeps_non_ascii_text(tmp_path: Path) -> None:
    (tmp_path / "Übersicht €.txt").write_text("x", encoding="utf-8")
    command = "using namespace System.Text\n" + "; ".join(
        [
            "[StringBuilder]::new('ß').ToString()",
            "Write-Output 'Jürgen €'",
            "Get-ChildItem -Name -File",
            # A native program's console output, shown and captured.
            "cmd /c echo ä€",
            "$line = cmd /c echo ö; Write-Output $line",
            # A native program receives the text PowerShell pipes to it as UTF-8.
            f"'piped ü' | & '{sys.executable}' -c "
            "\"import sys; print(sys.stdin.buffer.read().decode('utf-8').strip())\"",
            "[Console]::Error.WriteLine('fäil')",
        ]
    )

    code, output = await _run(tmp_path, command)

    assert code == 0
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    # stderr can interleave with stdout, so only the set of lines is stable.
    assert sorted(lines) == sorted(
        ["ß", "Jürgen €", "Übersicht €.txt", "ä€", "ö", "piped ü", "fäil"]
    )


@pytest.mark.asyncio
async def test_native_output_keeps_its_bytes_and_timing(tmp_path: Path) -> None:
    """No decoding or newline buffering, also through an alias or a function.

    stderr passes as bytes too: merging the command's errors into its output
    does not capture a native program's stderr.
    """
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    gate = tmp_path / "continue"
    source = (
        "import pathlib,sys,time; "
        "sys.stderr.buffer.write(bytes([67,13,68,254])); sys.stderr.buffer.flush(); "
        "sys.stdout.buffer.write(bytes([65,13,66,255])); sys.stdout.buffer.flush(); "
        f"gate=pathlib.Path({str(gate)!r}); "
        "deadline=time.monotonic()+8; "
        'exec("while not gate.exists() and time.monotonic()<deadline: time.sleep(.01)")'
    )
    # Single-quoted PowerShell source preserves the Python quotes and backslashes.
    literal = "'" + source.replace("'", "''") + "'"
    python = "'" + sys.executable.replace("'", "''") + "'"
    command = (
        f"& {python} -c {literal}; "
        f"Set-Alias echo {python} -Option AllScope; echo -c {literal}; "
        f"function Emit-Bytes {{ & {python} -c {literal} }}; Emit-Bytes"
    )
    process = await asyncio.create_subprocess_exec(
        pwsh,
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        powershell_bootstrap(tmp_path.parent / "powershell-host-cache"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=tmp_path,
    )
    assert process.stdin is not None and process.stdout is not None
    try:
        process.stdin.write(powershell_request(command, str(tmp_path), {}).data)
        await process.stdin.drain()
        process.stdin.close()
        # The producer waits for the test: bytes must arrive before it exits or
        # emits a newline. An output stage that captures native output fails here.
        prefix = await asyncio.wait_for(process.stdout.readexactly(4), timeout=5)
        assert prefix == b"A\rB\xff"
        gate.touch()
        output, errors = await asyncio.wait_for(process.communicate(), timeout=5)
        assert process.returncode == 0, errors
        assert errors == b"C\rD\xfe" * 3
        assert prefix + output == b"A\rB\xff" * 3
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()

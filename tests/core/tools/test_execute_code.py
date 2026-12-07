"""The Python Tool retains shell authority and returns only selected execution output."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from collections.abc import Callable, Container
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import core.tools._code_process as code_process
import core.tools.execute_code as execute_code
import core.tools.shell_environment as shell_environment
from core.permissions import CommandChecker
from core.permissions.commands.commands import CommandAnalyzer
from core.tools import ToolContext, ToolPromptBlockRegistry, ToolRegistry, tool_success
from core.tools._code_process import CodeExecutionResult
from core.tools.model_names import SHELL_MODEL_NAME
from core.tools.scratch_areas import ScratchAreas, ScratchFolder
from core.utils import python_process
from tests.core.permissions.command_check_support import restricted
from tests.core.tools.tools_test_support import dispatch_as_executor, make_context


def registry(
    scratch_areas: ScratchAreas | None = None,
    *,
    credential_names: Callable[[], Container[str]] = lambda: {"TEST_SERVICE_TOKEN"},
    prompt_blocks: ToolPromptBlockRegistry | None = None,
) -> ToolRegistry:
    result = ToolRegistry()
    execute_code.register_execute_code_tool(
        result,
        command_checker=CommandChecker(lambda: CommandAnalyzer(powershell_executable=None)),
        credential_names=credential_names,
        scratch_areas=scratch_areas,
        prompt_blocks=prompt_blocks,
    )
    return result


def test_code_mode_is_independent_of_bash_and_gates_shell_prompt_guidance() -> None:
    blocks = ToolPromptBlockRegistry()
    tools = registry(prompt_blocks=blocks)
    tool = tools.get("code_mode")
    assert tool.activation == "configurable"
    assert tool.activation_source is None
    definition = next(item for item in blocks.block_definitions() if item.id == "tool:code_mode")
    assert definition.owner == "tool:code_mode"
    assert definition.render is not None

    with_shell = definition.render(SimpleNamespace(tool_available=lambda name: name == "bash"))
    without_shell = definition.render(SimpleNamespace(tool_available=lambda _name: False))
    assert isinstance(with_shell, str) and isinstance(without_shell, str)
    assert f"`{SHELL_MODEL_NAME}`" in with_shell
    assert "`bash`" not in without_shell and "`powershell`" not in without_shell


async def invoke(
    context: ToolContext, name: str, arguments: dict[str, Any], _positional: Any = ()
) -> dict[str, Any]:
    return tool_success({"name": name, **arguments})


def completed(output: str = "selected\n") -> CodeExecutionResult:
    return CodeExecutionResult("completed", 0, output, "", 0, 0, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("unlisted", [0, 2])
async def test_tool_failure_count_only_reports_unlisted_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unlisted: int
) -> None:
    failures = [{"tool": "read", "code": "denied", "message": "test-owned", "count": 4}]

    async def worker(*args: Any, **kwargs: Any) -> CodeExecutionResult:
        return CodeExecutionResult(
            "completed", 0, "handled", "", 4 + unlisted, 4 + unlisted, failures
        )

    monkeypatch.setattr(execute_code, "run_python", worker)
    result = await dispatch_as_executor(
        registry(),
        make_context("code_mode", workspace=tmp_path, tool_call_hook=invoke),
        {"code": "pass"},
        ["code_mode"],
    )
    assert result["data"]["tool_failures"] == failures
    if unlisted:
        assert result["data"]["tool_failure_count"] == 4 + unlisted
    else:
        assert "tool_failure_count" not in result["data"]


@pytest.mark.asyncio
async def test_empty_success_has_an_informational_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def worker(*args: Any, **kwargs: Any) -> CodeExecutionResult:
        return completed("")

    monkeypatch.setattr(execute_code, "run_python", worker)
    tools = registry()
    result = await dispatch_as_executor(
        tools,
        make_context("code_mode", workspace=tmp_path, tool_call_hook=invoke),
        {"code": "1 + 1"},
        ["code_mode"],
    )
    assert result["data"]["status"] == "completed" and result["data"]["note"]
    display = tools.get("code_mode").display
    assert display is not None
    details = display.to_payload({"code": "1 + 1"}, result=result)["details"]
    assert any(block.get("type") == "notice" and block["level"] == "info" for block in details)


@pytest.mark.parametrize(
    "arguments",
    [
        {"code": 'print("Grüße")\n'},
        {"script": 'print("Grüße")\n'},
        json.dumps({"code": 'print("Grüße")\n'}),
        'print("Grüße")\n',
    ],
)
@pytest.mark.parametrize("delete_fails", [False, True])
@pytest.mark.asyncio
async def test_python_source_reaches_worker_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: Any, delete_fails: bool
) -> None:
    calls: list[str] = []

    async def worker(code: str, **kwargs: Any) -> CodeExecutionResult:
        calls.append(code)
        kwargs["allocate_output"]()
        assert kwargs["cwd"] == tmp_path
        nested = await kwargs["invoke"]("read", {"path": "private.txt"})
        assert nested == tool_success({"name": "read", "path": "private.txt"})
        return completed()

    log = tmp_path / "code.log"
    log.touch()
    if delete_fails:
        original_worker = execute_code.run_tool_worker

        async def fail_delete(function: Any, *args: Any, **kwargs: Any) -> Any:
            if getattr(function, "__name__", "") == "unlink":
                raise OSError("Test-owned deletion failure")
            return await original_worker(function, *args, **kwargs)

        monkeypatch.setattr(execute_code, "run_tool_worker", fail_delete)
    monkeypatch.setattr(execute_code, "run_python", worker)
    folder = ScratchFolder(tmp_path, tmp_path, tmp_path, False, "test")
    monkeypatch.setattr(execute_code._ExecuteCode, "_scratch", AsyncMock(return_value=folder))
    monkeypatch.setattr(execute_code, "_output_path", lambda _scratch: log)
    result = await dispatch_as_executor(
        registry(),
        make_context("code_mode", workspace=tmp_path, tool_call_hook=invoke),
        arguments,
        ["code_mode"],
    )
    assert result == tool_success({"status": "completed", "output": "selected\n"})
    assert calls == ['print("Grüße")\n']
    assert log.exists() is delete_fails


@pytest.mark.parametrize(
    ("arguments", "fields", "allowed", "error"),
    [
        ({"code": "print(1)", "python": "print(2)"}, {}, ["code_mode"], "invalid_arguments"),
        ({"code": "print('\ud800')"}, {}, ["code_mode"], "invalid_arguments"),
        ({"code": "print(1)"}, {"programmatic": True}, ["code_mode"], "code_recursion"),
        ({"code": "print(1)"}, {}, ["bash"], "tool_not_allowed"),
        ({"code": "print(1)"}, {"tool_call_hook": None}, ["code_mode"], "code_unavailable"),
    ],
)
@pytest.mark.asyncio
async def test_refused_code_never_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: Any,
    fields: dict[str, Any],
    allowed: list[str],
    error: str,
) -> None:
    async def worker(*args: Any, **kwargs: Any) -> CodeExecutionResult:
        pytest.fail("a refused execution started")

    monkeypatch.setattr(execute_code, "run_python", worker)
    context = make_context(
        "code_mode", **{"workspace": tmp_path, "tool_call_hook": invoke, **fields}
    )
    tools = registry()
    result = await dispatch_as_executor(tools, context, arguments, allowed)
    assert result["error"]["code"] == error, result
    display = tools.get("code_mode").display
    assert display is not None
    details = display.to_payload({"code": "print(1)"}, result=result)["details"]
    assert {"type": "notice", "level": "error", "text": result["error"]["message"]} in details


@pytest.mark.parametrize(
    "case",
    [
        "allowed",
        "command",
        "unlisted",
        "workdir",
        "script",
        "packaged",
        "revoke_after_log",
        "revoke_before_spawn",
        "revoke_tool_before_spawn",
        "reclassify_before_spawn",
    ],
)
@pytest.mark.asyncio
async def test_python_launch_uses_existing_command_rules_and_confined_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    interpreter = Path(sys.executable)
    if case == "packaged":
        runtime = tmp_path / "runtime"
        monkeypatch.setattr(
            python_process,
            "sys",
            SimpleNamespace(platform="win32", executable=str(runtime / "vBot.Server.exe")),
        )
        interpreter = runtime / "python.exe"
    scratch = ScratchAreas(
        tmp_path / "scratch-data",
        identity=lambda _address: "generation",
        ancestors=lambda _address: (),
        busy_sessions=lambda: (),
    )
    workdir = tmp_path / "working directory"
    workdir.mkdir()
    (workdir / "module.py").write_text("class Example: pass", encoding="utf-8")
    command = f"Shell({interpreter.name.removesuffix('.exe')} *)"
    rules: dict[str, Any] = {"read": "anywhere", "commands": "listed", "allow": [command]}
    if case in {"command", "packaged"}:
        rules["deny"] = [command]
    elif case == "unlisted":
        rules["allow"] = []
    elif case == "workdir":
        rules["deny"] = [f"Read({workdir.as_posix()})"]
    elif case == "script":
        rules["deny"] = [f"Read({scratch.root.as_posix()})"]
    monkeypatch.setattr(
        shell_environment,
        "_login_environment",
        lambda: {
            **os.environ,
            "TEST_SERVICE_TOKEN": "withheld",
            "USER_VARIABLE": "available",
            "LATE_SETTING": "sentinel",
        },
    )
    source = """import ast, os
from pathlib import Path
Path("started").touch()
assert "TEST_SERVICE_TOKEN" not in os.environ
assert not any(key.startswith("VBOT_RUN_") for key in os.environ)
assert os.environ["USER_VARIABLE"] == "available"
print(ast.parse(Path("module.py").read_text()).body[0].name)
print(__file__)
"""
    classified = {"TEST_SERVICE_TOKEN"}
    if case == "reclassify_before_spawn":
        source += 'assert "LATE_SETTING" not in os.environ'
    boundary = restricted(workdir, **rules)
    live_boundary = boundary
    code_mode_allowed = True
    worked: list[Any] = []
    capture_path: Path | None = None
    if case == "revoke_after_log":
        allocate = execute_code._output_path

        def revoke(folder: ScratchFolder) -> Path:
            nonlocal live_boundary, capture_path
            capture_path = allocate(folder)
            live_boundary = restricted(workdir, deny=[command])
            return capture_path

        monkeypatch.setattr(execute_code, "_output_path", revoke)

    if case in {"revoke_before_spawn", "revoke_tool_before_spawn", "reclassify_before_spawn"}:
        copy_program_client = code_process.shutil.copyfile

        def after_preparation(src: Path, dst: Path) -> None:
            nonlocal live_boundary, code_mode_allowed
            copy_program_client(src, dst)
            if case == "revoke_before_spawn":
                live_boundary = restricted(workdir, deny=[command])
            elif case == "revoke_tool_before_spawn":
                code_mode_allowed = False
            else:
                classified.add("LATE_SETTING")

        monkeypatch.setattr(code_process.shutil, "copyfile", after_preparation)

    async def refresh(_force: bool) -> Any:
        return live_boundary, {"computer_id": "server"}

    try:
        context = make_context(
            "code_mode",
            workspace=workdir,
            permissions=boundary,
            approval_refresh_hook=refresh,
            tool_denial_resolver=lambda name: (
                "revoked" if name == "code_mode" and not code_mode_allowed else None
            ),
            worked_paths_hook=lambda _call, paths: worked.extend(paths),
            tool_call_hook=invoke,
        )
        result = await dispatch_as_executor(
            registry(scratch, credential_names=lambda: frozenset(classified)),
            context,
            {"code": source},
            ["code_mode"],
        )
    finally:
        await scratch.aclose()
    if case == "revoke_after_log":
        assert capture_path is not None and not capture_path.exists()
    allowed = case in {"allowed", "reclassify_before_spawn"}
    context._commit_worked_paths()
    assert worked == ([workdir] if allowed else [])
    assert (workdir / "started").exists() is allowed
    if allowed:
        assert result["data"]["status"] == "completed", result
        name, path = result["data"]["output"].splitlines()
        assert name == "Example"
        script = Path(path)
        assert script.is_relative_to(scratch.root)
        assert not script.parent.exists()
    elif case == "revoke_tool_before_spawn":
        assert result["error"]["code"] == "tool_not_allowed", result
    else:
        assert result["error"]["code"] == "permission_denied", result


@pytest.mark.asyncio
async def test_cancelled_capture_allocation_removes_the_scratch_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allocated = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    folder = ScratchFolder(tmp_path, tmp_path, tmp_path, False, "test")
    monkeypatch.setattr(execute_code._ExecuteCode, "_scratch", AsyncMock(return_value=folder))
    allocate = execute_code._output_path

    def held_allocation(scratch: ScratchFolder) -> Path:
        path = allocate(scratch)
        loop.call_soon_threadsafe(allocated.set)
        assert release.wait(5)
        return path

    monkeypatch.setattr(execute_code, "_output_path", held_allocation)
    task = asyncio.create_task(
        dispatch_as_executor(
            registry(),
            make_context("code_mode", workspace=tmp_path, tool_call_hook=invoke),
            {"code": "pass"},
            ["code_mode"],
        )
    )
    try:
        async with asyncio.timeout(5):
            await allocated.wait()
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(tmp_path.glob("code-*.log"))


@pytest.mark.parametrize(
    "outcome",
    ["timed_out", "compile", "cleanup", "startup", "startup_without_shell"],
)
@pytest.mark.asyncio
async def test_partial_execution_and_shortened_output_are_actionable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    log = tmp_path / "output.log"
    log.touch()

    async def worker(*args: Any, **kwargs: Any) -> CodeExecutionResult:
        kwargs["allocate_output"]()
        if outcome in {"startup", "startup_without_shell"}:
            return CodeExecutionResult(
                "failed", 2, "", "startup diagnostic", 0, 0, [], ran=False, started=False
            )
        if outcome == "compile":
            return CodeExecutionResult(
                "failed", 1, "", "SyntaxError: '(' was never closed", 0, 0, [], ran=False
            )
        if outcome == "cleanup":
            return CodeExecutionResult(
                "failed",
                0,
                "selected",
                "retained stderr",
                4,
                0,
                [],
                output_path=log,
                failure="Test-owned cleanup failure",
            )
        return CodeExecutionResult(
            "timed_out",
            None,
            "selected",
            "unfinished",
            4,
            2,
            [{"tool": "write", "code": "permission_denied", "message": "refused"}],
            output_truncated=True,
            output_path=log,
            log_truncated=True,
        )

    monkeypatch.setattr(execute_code, "run_python", worker)
    folder = ScratchFolder(tmp_path, tmp_path, tmp_path, False, "test")
    monkeypatch.setattr(execute_code._ExecuteCode, "_scratch", AsyncMock(return_value=folder))
    monkeypatch.setattr(execute_code, "_output_path", lambda _scratch: log)
    tools = registry()
    allowed_tools = ["code_mode"] if outcome == "startup_without_shell" else ["code_mode", "bash"]
    result = await dispatch_as_executor(
        tools,
        make_context("code_mode", workspace=tmp_path, tool_call_hook=invoke),
        {"code": "print(1)"},
        allowed_tools,
    )
    assert result["ok"] is True, result
    data = result["data"]
    assert data["note"]
    assert not {"output_truncated", "stderr_truncated", "log_truncated"} & data.keys()
    if outcome == "timed_out":
        assert data["status"] == "timed_out"
        assert data["tool_calls"] == 4
        assert data["tool_failure_count"] == 2
        assert data["output_file"] == log.as_posix()
        assert log.exists()
    elif outcome == "cleanup":
        assert data["status"] == "failed"
        assert data["exit_code"] == 0
        assert data["output"] == "selected"
        assert data["stderr"] == "retained stderr"
        assert data["tool_calls"] == 4
        assert data["execution_error"] == "Test-owned cleanup failure"
        assert data["output_file"] == log.as_posix()
        assert log.exists()
    elif outcome in {"startup", "startup_without_shell"}:
        assert data["status"] == "failed" and data["exit_code"] == 2
        assert data["tool_calls"] == 0
        assert data["stderr"] == "startup diagnostic"
        assert (SHELL_MODEL_NAME in data["note"]) is (outcome == "startup")
        assert not log.exists()
    else:
        # Nothing ran, so nothing needs inspecting.
        assert "remain applied" not in data["note"]
        assert not log.exists()
    display = tools.get("code_mode").display
    assert display is not None
    details = display.to_payload({"code": "print(1)"}, result=result)["details"]
    assert {"type": "notice", "level": "error", "text": data["note"]} in details


@pytest.mark.parametrize("whole_run", [False, True])
@pytest.mark.asyncio
async def test_stopping_one_execution_returns_a_result_but_run_cancellation_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, whole_run: bool
) -> None:
    entered = asyncio.Event()
    cancelled = False
    callbacks: list[Any] = []

    async def worker(*args: Any, **kwargs: Any) -> CodeExecutionResult:
        entered.set()
        await kwargs["stop"].wait()
        # A user stop keeps what the program printed until then.
        return CodeExecutionResult("stopped", None, "partial", "", 1, 0, [])

    monkeypatch.setattr(execute_code, "run_python", worker)
    task = asyncio.create_task(
        dispatch_as_executor(
            registry(),
            make_context(
                "code_mode",
                workspace=tmp_path,
                tool_call_hook=invoke,
                cancellation_hook=lambda: whole_run and cancelled,
                cancel_check_hook=lambda: cancelled,
                cancel_registration_hook=callbacks.append,
            ),
            {"code": "pass"},
            ["code_mode"],
        )
    )
    await entered.wait()
    cancelled = True
    callbacks[0]()
    if whole_run:
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await task
        assert result["ok"] is True, result
        assert result["data"]["status"] == "stopped"
        assert result["data"]["output"] == "partial"
        assert "remain applied" in result["data"]["note"]

"""The real Python/Tool bridge: data, independent callers and owned process lifetime.

These short subprocess checks protect the actual IPC protocol and process-tree
cleanup, which an in-process fake cannot establish.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psutil  # type: ignore[import-untyped]
import pytest

from core.tools import _code_process
from core.tools._code_process import MAX_OUTPUT_BYTES, MAX_STDERR_BYTES, run_python
from core.tools._tool_results import tool_failure, tool_success
from core.tools.contracts import JsonObject
from core.tools.process_tree import ProcessTree
from core.utils import python_process


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["launch", "exit", "zero_exit"])
async def test_startup_failure_never_reports_program_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    launch = _code_process.create_subprocess_exec

    async def wrong_interpreter(
        _program: str, *args: Any, **kwargs: Any
    ) -> asyncio.subprocess.Process:
        if failure == "launch":
            raise OSError("Test-owned launch failure")
        code = 0 if failure == "zero_exit" else 2
        return await launch(
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import sys; sys.stdin.read(); print('test-owned startup error', file=sys.stderr); "
            f"sys.exit({code})",
            **kwargs,
        )

    async def invoke(_name: str, _arguments: JsonObject, _positional: list[Any]) -> JsonObject:
        raise AssertionError("An unstarted program cannot call Tools")

    monkeypatch.setattr(_code_process, "create_subprocess_exec", wrong_interpreter)
    result = await run_python(
        "print('program ran')", cwd=tmp_path, environment=os.environ, invoke=invoke
    )
    assert result.status == "failed"
    assert not result.started and not result.ran
    assert result.tool_calls == 0 and result.output == ""
    assert result.exit_code == (None if failure == "launch" else 0 if failure == "zero_exit" else 2)
    assert any(
        record.levelname == "ERROR" and record.name == "vbot.tools.execute_code"
        for record in caplog.records
    )
    if failure != "launch":
        assert "test-owned startup error" in result.stderr


@pytest.mark.asyncio
async def test_caught_tool_failures_are_grouped_and_bounded(tmp_path: Path) -> None:
    async def invoke(name: str, arguments: JsonObject, _positional: list[Any]) -> JsonObject:
        return tool_failure(str(arguments["code"]), "x" * 2000)

    result = await run_python(
        """from vbot_tools import tools, ToolError
calls = [('read', 'denied')] * 25 + [('write', 'denied')]
calls += [('read', str(n)) for n in range(25)] + [('read', 'denied')]
for name, code in calls:
    try:
        tools.call(name, code=code)
    except ToolError:
        pass
""",
        cwd=tmp_path,
        environment=os.environ,
        invoke=invoke,
    )
    assert result.status == "completed"
    assert result.tool_calls == result.tool_failure_count == 52
    assert len(result.tool_failures) == _code_process.MAX_FAILURES
    assert result.tool_failures[0]["count"] == 26
    assert result.tool_failures[1]["tool"] == "write"
    assert all(len(item["message"]) <= 300 for item in result.tool_failures)
    assert sum(item.get("count", 1) for item in result.tool_failures) == 45


@pytest.mark.asyncio
async def test_python_calls_keep_data_and_parallel_call_results(tmp_path: Path) -> None:
    entered: list[int] = []
    all_entered = asyncio.Event()

    async def invoke(name: str, arguments: JsonObject, positional: list[Any]) -> JsonObject:
        if name == "refused":
            return tool_failure("permission_denied", "Test-owned refusal.")
        value = arguments["value"]
        entered.append(value)
        if len(entered) == 4:
            all_entered.set()
        await all_entered.wait()
        return tool_success({"value": value, "nested": {"items": [value, "\u00fc"]}})

    result = await run_python(
        """import json
from concurrent.futures import ThreadPoolExecutor
from vbot_tools import tools, ToolError
with ThreadPoolExecutor(max_workers=4) as pool:
    results = list(pool.map(lambda n: tools.echo(value=n), range(4)))
try:
    tools.call("refused", {})
except ToolError as error:
    print(error.code)
print(json.dumps(results))
try:
    results[0]["values"]
except KeyError as error:
    print(error.args[0])
""",
        cwd=tmp_path,
        environment=os.environ,
        invoke=invoke,
    )
    assert result.status == "completed"
    assert result.exit_code == 0
    assert sorted(entered) == list(range(4))
    lines = result.output.splitlines()
    assert lines[0] == "permission_denied"
    assert json.loads(lines[1]) == [
        {"value": value, "nested": {"items": [value, "\u00fc"]}} for value in range(4)
    ]
    assert lines[2] == "'values' is not in this Tool result. Its keys: value, nested"
    assert result.tool_calls == 5
    assert result.tool_failure_count == 1
    assert result.tool_failures[0]["code"] == "permission_denied"
    assert result.stderr == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "packaged",
    [
        False,
        pytest.param(
            True, marks=pytest.mark.skipif(sys.platform != "win32", reason="Windows host")
        ),
    ],
)
async def test_python_runs_like_a_main_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, packaged: bool
) -> None:
    async def invoke(name: str, arguments: JsonObject, _positional: list[Any]) -> JsonObject:
        if name == "refused":
            return tool_failure("permission_denied", "Test-owned refusal")
        return tool_success(arguments)

    if packaged:
        # Model a native Server host while retaining the real bridge and child.
        # The disposable runtime maps its CPython binary to the test interpreter.
        runtime = tmp_path / "runtime"
        monkeypatch.setattr(
            python_process,
            "sys",
            SimpleNamespace(platform=sys.platform, executable=str(runtime / "vBot.Server.exe")),
        )
        launch = _code_process.create_subprocess_exec

        async def packaged_launch(
            program: str, *args: Any, **kwargs: Any
        ) -> asyncio.subprocess.Process:
            assert Path(program) == runtime / "python.exe"
            return await launch(sys.executable, *args, **kwargs)

        monkeypatch.setattr(_code_process, "create_subprocess_exec", packaged_launch)

    tmp_path.joinpath("helper.py").write_text("", encoding="utf-8")
    result = await run_python(
        """import importlib.util, os, multiprocessing, threading, time
from concurrent.futures import ProcessPoolExecutor
from vbot_tools import tools, echo, ToolError
import helper  # the working directory's own modules import
assert importlib.util.find_spec("psutil") is None
def square(value):
    return echo(value=value * value)
def refused():
    tools.refused()
if __name__ == "__main__":
    print(__name__, os.path.isfile(__file__))
    print(__file__)
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=2, mp_context=context) as pool:
        try:
            pool.submit(refused).result()
        except ToolError as error:
            assert error.tool == 'refused' and error.code == 'permission_denied'
        else:
            raise AssertionError('The failed Tool must raise ToolError in the parent')
        results = list(pool.map(square, [1, 2, 3]))
    with context.Pool(2) as pool:
        try:
            pool.apply(refused)
        except ToolError as error:
            assert error.result['error']['code'] == 'permission_denied'
        else:
            raise AssertionError('The failed Tool must raise ToolError in the parent')
        assert pool.map(square, [1, 2, 3]) == results
    print([item["value"] for item in results])
    def late():
        time.sleep(0.2)
        print("thread finished")
    threading.Thread(target=late).start()
""",
        cwd=tmp_path,
        environment=os.environ,
        invoke=invoke,
    )
    assert result.status == "completed", result.stderr
    first, path, squares, last = result.output.splitlines()
    assert (first, squares, last) == ("__main__ True", "[1, 4, 9]", "thread finished")
    assert result.tool_calls == 8 and result.tool_failure_count == 2
    assert result.started and result.ran
    assert "\r" not in result.output
    assert not Path(path).exists()


@pytest.mark.asyncio
async def test_python_tool_keywords_do_not_collide_with_the_client(tmp_path: Path) -> None:
    calls: list[JsonObject] = []

    async def invoke(name: str, arguments: JsonObject, positional: list[Any]) -> JsonObject:
        calls.append({"tool": name, "arguments": arguments, "positional": positional})
        return tool_success(arguments)

    result = await run_python(
        """import datetime, pathlib
from vbot_tools import tools
tools.skill(name='demo')
tools.mcp(action='call', target='demo/echo', arguments={'text': 'hello'})
tools.call('dynamic', {'name': 'kept', 'arguments': {'nested': [1, True]}},
           arguments={'nested': [1.0, True]})
# Values in parameter order reach the host, which knows the parameters.
tools.read(pathlib.Path('notes.txt'), limit=5)
tools.call('read', 'notes.txt', 1)
tools.echo(when=datetime.date(2026, 10, 27), tags={'a'})
""",
        cwd=tmp_path,
        environment=os.environ,
        invoke=invoke,
    )
    assert result.status == "completed" and result.tool_calls == 6
    assert calls == [
        {"tool": "skill", "arguments": {"name": "demo"}, "positional": []},
        {
            "tool": "mcp",
            "arguments": {"action": "call", "target": "demo/echo", "arguments": {"text": "hello"}},
            "positional": [],
        },
        {
            "tool": "dynamic",
            "arguments": {"name": "kept", "arguments": {"nested": [1, True]}},
            "positional": [],
        },
        {"tool": "read", "arguments": {"limit": 5}, "positional": ["notes.txt"]},
        {"tool": "read", "arguments": {}, "positional": ["notes.txt", 1]},
        {"tool": "echo", "arguments": {"when": "2026-10-27", "tags": ["a"]}, "positional": []},
    ]


@pytest.mark.asyncio
async def test_python_rejects_non_json_arguments_before_sending(tmp_path: Path) -> None:
    async def invoke(_name: str, _arguments: JsonObject, _positional: list[Any]) -> JsonObject:
        raise AssertionError("Invalid arguments must never be dispatched")

    result = await run_python(
        """from vbot_tools import tools, ToolError
for value in [float('nan'), b'raw', 'x' * (2 * 1024 * 1024)]:
    try:
        tools.echo(value=value)
    except ToolError as error:
        print(error.code, error.message.split(':')[0])
for first, second in [('a.txt', 'b.txt'), ([True], [1])]:
    try:
        tools.call('echo', {'value': first}, value=second)
    except ToolError as error:
        print(error.code, error.message.split(':')[0])
""",
        cwd=tmp_path,
        environment=os.environ,
        invoke=invoke,
    )
    assert result.status == "completed" and result.tool_calls == 0
    assert result.output.splitlines() == ["invalid_arguments Nothing was sent"] * 5


@pytest.mark.asyncio
@pytest.mark.parametrize("log_limit", [512, 300_000])
async def test_python_output_is_bounded_and_log_keeps_the_printed_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, log_limit: int
) -> None:
    async def invoke(_name: str, _arguments: JsonObject, _positional: list[Any]) -> JsonObject:
        raise AssertionError("This program calls no Tools")

    log = tmp_path / "output.txt"
    log.touch()  # The Tool reserves its private log before launching the worker.
    monkeypatch.setattr(_code_process, "MAX_LOG_BYTES", log_limit)
    result = await run_python(
        f"import sys\nprint('begin' + 'x' * {MAX_OUTPUT_BYTES * 2} + 'end')\n"
        f"print('stderr-begin' + 'y' * {MAX_STDERR_BYTES * 2} + 'stderr-end', file=sys.stderr)",
        cwd=tmp_path,
        environment=os.environ,
        invoke=invoke,
        output_path=log,
    )
    assert result.status == "completed"
    assert result.output.startswith("begin") and result.output.rstrip().endswith("end")
    assert result.stderr.startswith("stderr-begin") and result.stderr.rstrip().endswith(
        "stderr-end"
    )
    assert result.output_truncated and result.stderr_truncated
    assert result.output_path == log
    logged = log.read_text(encoding="utf-8")
    if log_limit == 512:
        assert result.log_truncated and log.stat().st_size == log_limit
    else:
        assert not result.log_truncated
        assert logged.count("x") == MAX_OUTPUT_BYTES * 2
        assert logged.count("y") == MAX_STDERR_BYTES * 2
        assert "begin" in logged and "stderr-begin" in logged and "stderr-end" in logged


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "value", "calls", "error_code", "failed"),
    [
        ("MAX_RESPONSE_BYTES", 512, 1, "code_result_too_large", False),
        ("MAX_RESPONSE_BYTES", 512, 1, "code_result_too_large", True),
        ("MAX_TOOL_CALLS", 0, 0, "code_tool_limit", False),
    ],
)
async def test_python_bridge_limits_report_failures_without_replaying(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    value: int,
    calls: int,
    error_code: str,
    failed: bool,
) -> None:
    invoked: list[str] = []
    monkeypatch.setattr(_code_process, limit, value)

    async def invoke(name: str, _arguments: JsonObject, _positional: list[Any]) -> JsonObject:
        invoked.append(name)
        # A failed Tool whose error is itself too large still counts only once.
        return tool_failure("failed", "\n" * 350) if failed else tool_success({"large": "x" * 1000})

    result = await run_python(
        """from vbot_tools import tools, ToolError
try:
    tools.change(payload="x" * 65536)
except ToolError as error:
    print(error.code)
""",
        cwd=tmp_path,
        environment=os.environ,
        invoke=invoke,
    )
    assert result.status == "completed"
    assert result.output.strip() == error_code
    assert len(invoked) == calls == result.tool_calls
    assert result.tool_failure_count == 1
    assert result.tool_failures[0]["code"] == error_code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "exit_code", "has_traceback", "ran"),
    [
        ("raise ValueError('test-owned script failure')", 1, True, True),
        ("raise SystemExit(4)", 4, False, True),
        ("def malformed(\n", 1, True, False),
        ("import sys; print('finished'); sys.stdout.close(); sys.stderr.close()", 0, False, True),
    ],
)
async def test_python_reports_program_outcomes(
    tmp_path: Path, source: str, exit_code: int, has_traceback: bool, ran: bool
) -> None:
    async def invoke(_name: str, _arguments: JsonObject, _positional: list[Any]) -> JsonObject:
        raise AssertionError("This program calls no Tools")

    result = await run_python(source, cwd=tmp_path, environment=os.environ, invoke=invoke)
    assert result.status == ("completed" if exit_code == 0 else "failed")
    assert result.exit_code == exit_code
    assert bool(result.stderr) is has_traceback
    assert result.tool_calls == 0
    assert result.ran is ran
    assert "_code_worker" not in result.stderr
    assert "vbot-code-" not in result.stderr
    assert "\r" not in result.stderr
    assert result.started
    if has_traceback:
        assert 'File "program.py"' in result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [False, True])
@pytest.mark.parametrize("cleanup_failure", [False, True])
async def test_cancelling_python_stops_descendants_and_drains_tool_calls(
    tmp_path: Path, stopped: bool, cleanup_failure: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    admitted = asyncio.Event()
    cancelled = asyncio.Event()
    processes: list[psutil.Process] = []
    stop = asyncio.Event()
    if cleanup_failure:
        original_worker = _code_process.run_tool_worker

        async def fail_log_close(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            result = await original_worker(function, *args, **kwargs)
            if getattr(function, "__name__", "") == "close" and getattr(
                getattr(function, "__self__", None), "name", None
            ):
                raise OSError("Test-owned close failure during cancellation")
            return result

        monkeypatch.setattr(_code_process, "run_tool_worker", fail_log_close)

    async def invoke(_name: str, arguments: JsonObject, _positional: list[Any]) -> JsonObject:
        processes.extend(psutil.Process(pid) for pid in arguments["pids"])
        admitted.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        raise AssertionError("A cancelled call cannot return")

    task = asyncio.create_task(
        run_python(
            """import os, subprocess, sys
from vbot_tools import tools
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
print("holding")
tools.hold(pids=[os.getpid(), child.pid])
""",
            cwd=tmp_path,
            environment=os.environ,
            invoke=invoke,
            stop=stop,
            output_path=tmp_path / "cancelled.log",
        )
    )
    try:
        await asyncio.wait_for(admitted.wait(), 5)
        if stopped:
            stop.set()
            result = await task
            assert (result.status, result.output.splitlines()) == ("stopped", ["holding"])
            assert result.tool_calls == 1
            assert bool(result.failure) is cleanup_failure
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert cancelled.is_set()
        for process in processes:
            await asyncio.to_thread(process.wait, timeout=1)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_python_deadline_stops_uncooperative_code(tmp_path: Path) -> None:
    async def invoke(_name: str, _arguments: JsonObject, _positional: list[Any]) -> JsonObject:
        raise AssertionError("This program calls no Tools")

    result = await run_python(
        "while True: pass",
        cwd=tmp_path,
        environment=os.environ,
        invoke=invoke,
        timeout_seconds=0.2,
    )
    assert result.status == "timed_out"
    assert result.exit_code is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["write", "close"])
async def test_output_failure_stops_python_and_closes_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    processes: list[psutil.Process] = []
    original_worker = _code_process.run_tool_worker
    log_closed = False

    async def fail_log_write(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        nonlocal log_closed
        name = getattr(function, "__name__", "")
        if name == "write" and phase == "write":
            raise OSError("Test-owned disk failure")
        result = await original_worker(function, *args, **kwargs)
        if name == "close" and getattr(getattr(function, "__self__", None), "name", None):
            log_closed = True
            if phase == "close":
                raise OSError("Test-owned disk failure")
        return result

    async def invoke(_name: str, arguments: JsonObject, _positional: list[Any]) -> JsonObject:
        processes.append(psutil.Process(arguments["pid"]))
        return tool_success({})

    monkeypatch.setattr(_code_process, "run_tool_worker", fail_log_write)
    source = """import os
from vbot_tools import tools
tools.remember(pid=os.getpid())
print('This output cannot be saved')
"""
    if phase == "write":
        source += "while True: pass\n"
    result = await run_python(
        source,
        cwd=tmp_path,
        environment=os.environ,
        invoke=invoke,
        output_path=tmp_path / "output.txt",
    )
    assert result.status == "failed"
    assert result.exit_code is not None
    if phase == "close":
        assert result.exit_code == 0
    assert result.failure is not None and "Test-owned disk failure" in result.failure
    assert "This output cannot be saved" in result.output
    assert result.output_path is not None and result.output_path.exists()
    assert log_closed
    assert len(processes) == 1
    await asyncio.to_thread(processes[0].wait, timeout=1)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Windows Jobs provide kill-on-close")
@pytest.mark.parametrize("failure", [OSError, RuntimeError])
async def test_refused_termination_closes_the_job_before_waiting_for_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: type[Exception]
) -> None:
    track_process_tree = _code_process.track_process_tree
    processes: list[psutil.Process] = []

    def refuse_termination() -> None:
        raise failure("Test-owned termination refusal")

    def track_tree(pid: int) -> ProcessTree:
        tree = track_process_tree(pid)
        monkeypatch.setattr(tree, "terminate", refuse_termination)
        return tree

    async def invoke(_name: str, arguments: JsonObject, _positional: list[Any]) -> JsonObject:
        processes.append(psutil.Process(arguments["pid"]))
        return tool_success({})

    monkeypatch.setattr(_code_process, "track_process_tree", track_tree)
    result = await run_python(
        "import os\nfrom vbot_tools import tools\nprint('Captured before cleanup')\n"
        "tools.remember(pid=os.getpid())",
        cwd=tmp_path,
        environment=os.environ,
        invoke=invoke,
        output_path=tmp_path / "output.txt",
    )
    assert result.status == "failed"
    assert result.failure is not None and "Test-owned termination refusal" in result.failure
    assert result.output.splitlines() == ["Captured before cleanup"]
    assert result.output_path is not None and result.output_path.exists()
    assert len(processes) == 1
    await asyncio.to_thread(processes[0].wait, timeout=1)

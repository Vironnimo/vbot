"""Run an Agent's Python program with its existing process and Tool authority."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
from collections.abc import Awaitable, Callable, Container
from functools import cache
from pathlib import Path
from typing import Any

from core.permissions import CommandChecker
from core.sessions import SessionAddress
from core.tools._argument_repair import load_json_value
from core.tools._code_process import CodeExecutionResult, new_program_path, run_python
from core.tools._permission_preflight import authorize_command
from core.tools._tool_display import display_notice, display_text
from core.tools.arguments import required_string
from core.tools.call_syntax import SpellingAliases, normalize_call_arguments
from core.tools.contracts import JsonObject, ToolContract, ToolContractError, compile_tool_contract
from core.tools.model_names import BASH_TOOL_NAME, CODE_MODE_TOOL_NAME, model_tool_name
from core.tools.scratch_areas import ScratchAreas, ScratchFolder, ScratchUnavailableError
from core.tools.shell_environment import (
    NO_CLI_LAUNCHERS,
    CliLaunchers,
    RunIdentity,
    command_environment,
    scratch_environment,
)
from core.tools.tools import (
    ToolContext,
    ToolDisplay,
    ToolNotAllowedError,
    ToolPromptBlockRegistry,
    ToolRegistry,
    run_tool_worker,
    tool_failure,
    tool_success,
)
from core.utils.python_process import python_executable

CODE_MODE_SUMMARY = (
    "Run, chain, and process multiple Tool calls in Python, "
    "printing only a summary to save context."
)
CODE_MODE_DESCRIPTION = (
    "Call multiple Tools from Python, process their results, and feed them into further Tool "
    "calls in one step. Intermediate Tool results stay out of context; only what you print "
    "enters the conversation."
)
CODE_MODE_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "code": {
            "type": "string",
            "description": (
                "Python source. Import `from vbot_tools import tools` and call any allowed Tool "
                "as `tools.<name>(<param>=<value>)`; `tools` is thread-safe, so "
                "`concurrent.futures.ThreadPoolExecutor` runs calls in parallel. Each call "
                "returns a dictionary (text under `content` or `output`); failures raise "
                "`vbot_tools.ToolError`. Only the standard library and local modules are "
                "available. Inside a script that also reads text files or runs commands, use "
                "`open()` and `subprocess` instead of `tools.read` or shell calls, and use "
                "`tools.read` for documents such as PDFs. For shell results with `truncated=True`, "
                "read `log_file` if present for the full raw output. "
                "MCP results keep `content` blocks and "
                "`structuredContent`. Each call starts fresh in the working directory and stops "
                "after 300 seconds."
            ),
        },
    },
    "required": ["code"],
}
CODE_MODE_PROMPT_GUIDANCE = (
    "Use `code_mode` to save context and round trips when a task calls multiple Tools, "
    "filters large Tool outputs, or uses one Tool's result to drive further Tool calls: "
    "intermediate results stay in Python and only what you print enters the conversation. "
    "For a few calls whose full results you need, call those Tools directly."
)

_ALIASES = SpellingAliases({"code": ("python", "script", "source", "command")})


def _render_code_mode_prompt_block(context: Any) -> str:
    text = f"## Code Mode\n\n{CODE_MODE_PROMPT_GUIDANCE}"
    if context.tool_available(BASH_TOOL_NAME):
        shell = model_tool_name(
            BASH_TOOL_NAME,
            shell_name="bash" if getattr(context, "ssh_directory", None) is not None else None,
        )
        text += f" For shell commands or plain Python without Tool calls, use `{shell}` instead."
    return text


@cache
def _contract() -> ToolContract:
    return compile_tool_contract(
        name=CODE_MODE_TOOL_NAME, input_schema=CODE_MODE_PARAMETERS, require_closed_input=False
    )


def _arguments(arguments: Any) -> Any:
    if isinstance(arguments, str):
        try:
            decoded = load_json_value(arguments)
        except json.JSONDecodeError:
            decoded = None
        # Accept freeform Python as well as the usual JSON argument object.
        arguments = decoded if isinstance(decoded, dict) else {"code": arguments}
    return normalize_call_arguments(_contract(), arguments, field_aliases=_ALIASES)


def _details(arguments: JsonObject, result: JsonObject | None) -> list[JsonObject]:
    blocks = [display_text("input", source="arguments", path=["code"])]
    if result is not None and result.get("ok"):
        data = result.get("data", {})
        if note := data.get("note"):
            level = "warning" if data.get("status") in {"completed", "stopped"} else "error"
            if (
                data.get("status") == "completed"
                and not data.get("output")
                and not data.get("stderr")
            ):
                level = "info"
            blocks.append(display_notice(level, str(note)))
        blocks.append(display_text("output", source="result", path=["data", "output"]))
        if data.get("stderr"):
            blocks.append(display_text("response", source="result", path=["data", "stderr"]))
    elif result is not None and (error := result.get("error")):
        blocks.append(display_notice("error", str(error["message"])))
    return blocks


class _ExecuteCode:
    def __init__(
        self,
        checker: CommandChecker,
        *,
        cli_launchers: CliLaunchers,
        credential_names: Callable[[], Container[str]],
        scratch_areas: ScratchAreas | None,
    ) -> None:
        self._cli_launchers = cli_launchers
        self._checker = checker
        self._credential_names = credential_names
        self._scratch_areas = scratch_areas

    async def __call__(self, context: ToolContext, arguments: JsonObject) -> JsonObject:
        code = required_string(arguments.get("code"), field_name="code", strip=False)
        try:
            code.encode("utf-8")
        except UnicodeEncodeError:
            raise ToolContractError(
                "Nothing was run: code contains an unpaired Unicode surrogate. "
                "Replace it with a valid character or write it as a Python escape sequence."
            ) from None
        if context.programmatic:
            return tool_failure(
                "code_recursion",
                f"Nothing was run: {CODE_MODE_TOOL_NAME} cannot call itself. "
                "Continue in this Python program.",
            )

        def require_code_mode_access() -> None:
            if not context.can_call(CODE_MODE_TOOL_NAME):
                raise ToolNotAllowedError(
                    f"Nothing was run: {CODE_MODE_TOOL_NAME} is not allowed in this Run."
                )

        require_code_mode_access()
        if not context.tool_calls_available:
            return tool_failure(
                "code_unavailable",
                f"Nothing was run: {CODE_MODE_TOOL_NAME} needs an active conversation Run.",
            )
        cwd = context.path_target(context.effective_cwd, access="start_dir")
        confined = context.permissions.restricted
        scratch = await self._scratch(context)
        environment = await run_tool_worker(self._environment, context, scratch)
        program_path = await run_tool_worker(new_program_path, scratch.tmp if scratch else None)
        await authorize_command(
            context,
            self._checker,
            arguments=arguments,
            argv=[python_executable(), str(program_path)],
            cwd=cwd,
            env=environment,
        )

        generated_names = {"PIP_REQUIRE_VIRTUALENV"}
        if scratch is not None:
            generated_names.update(scratch_environment(scratch))

        def withhold_new_credentials() -> bool:
            if not confined:
                return False
            names = self._credential_names()
            removed = [
                name for name in environment if name not in generated_names and name in names
            ]
            for name in removed:
                del environment[name]
            return bool(removed)

        async def authorize_start() -> None:
            # The preflight recheck reads this same dictionary. If classification
            # changes while checking authority, check again with the narrower input.
            withhold_new_credentials()
            while True:
                await context.revalidate_permissions(force_refresh=not confined)
                require_code_mode_access()
                if context.permissions.restricted != confined:
                    raise ToolContractError(
                        "Permission Rules changed while Python was prepared. Call it again."
                    )
                if not withhold_new_credentials():
                    return

        output_path: Path | None = None

        def allocate_output() -> Path | None:
            nonlocal output_path
            # Publish ownership in the admitted worker. Cancellation can drain
            # that worker and discard its return value, but cleanup still owns the file.
            if scratch is not None:
                output_path = _output_path(scratch)
            return output_path

        result: CodeExecutionResult | None = None
        try:
            result = await self._run(
                context, code, cwd, environment, allocate_output, program_path, authorize_start
            )
            if result is not None and result.started:
                context.record_worked_paths(cwd)
        finally:
            if output_path is not None and not (
                result is not None
                and (result.output_truncated or result.stderr_truncated or result.failure)
            ):
                # A redundant capture is housekeeping: failure to delete it
                # must not replace the result, an admission error or cancellation.
                with contextlib.suppress(OSError):
                    await run_tool_worker(output_path.unlink, missing_ok=True)
        if result is None:
            return tool_failure(
                "cancelled_by_user",
                "Nothing was run: the user stopped this Python execution before it started.",
            )
        data: JsonObject = {"status": result.status, "output": result.output}
        if result.status != "completed":
            # What already ran matters only when the program did not finish.
            data["tool_calls"] = result.tool_calls
            if result.exit_code is not None:
                data["exit_code"] = result.exit_code
        if result.stderr:
            data["stderr"] = result.stderr
        if result.tool_failures:
            data["tool_failures"] = result.tool_failures
        if result.tool_failure_count > sum(item.get("count", 1) for item in result.tool_failures):
            data["tool_failure_count"] = result.tool_failure_count
        notes: list[str] = []
        if not result.started:
            if result.status == "stopped":
                notes.append(
                    "Nothing was run: the user stopped this Python execution before it started."
                )
            elif result.status == "timed_out":
                notes.append("Nothing was run: Python startup reached its 300-second time limit.")
            else:
                notes.append("Nothing was run: Python could not be started.")
            if result.status != "stopped":
                if context.can_call(BASH_TOOL_NAME):
                    recovery = (
                        f"Use {context.model_tool_name(BASH_TOOL_NAME)} for Python-only work, "
                        "or call the Tools directly."
                    )
                else:
                    recovery = "Call the Tools directly."
                notes.append(f"Repeating this call will not fix the startup failure. {recovery}")
        elif not result.ran:
            notes.append(
                "Nothing was run: Python could not compile the program. Fix the error in stderr."
            )
        elif result.status != "completed":
            if result.failure or result.status in {"timed_out", "stopped"}:
                notes.append(
                    {
                        "timed_out": "Python reached its 300-second time limit.",
                        "stopped": "The user stopped this Python execution.",
                    }.get(result.status, "Python execution did not finish cleanly.")
                )
                notes.append(
                    "Earlier Tool calls and Python changes remain applied. "
                    "Inspect their outcomes before repeating any changes."
                )
            else:
                notes.append(
                    "The Python program failed. See stderr for the error."
                    if result.stderr
                    else "The Python program exited with a non-zero exit code."
                )
                if result.tool_calls:
                    notes.append("Earlier Tool calls remain applied.")
        elif not result.output and not result.stderr:
            notes.append("The program printed nothing.")
        if result.failure:
            data["execution_error"] = result.failure
            if result.output_path is not None:
                data["output_file"] = str(result.output_path).replace(os.sep, "/")
                notes.append("Read output_file for the output captured before the failure.")
        if result.output_truncated or result.stderr_truncated:
            notes.append("Output was shortened.")
            if result.ran:
                notes.append("The program already ran; do not repeat its effects.")
            if result.output_path is not None and "output_file" not in data:
                data["output_file"] = str(result.output_path).replace(os.sep, "/")
                notes.append("Read output_file for the captured output.")
        if result.log_truncated:
            notes.append("The captured output file reached its size limit and is incomplete.")
        if notes:
            data["note"] = " ".join(notes)
        return tool_success(data)

    async def _run(
        self,
        context: ToolContext,
        code: str,
        cwd: Path,
        environment: dict[str, str],
        allocate_output: Callable[[], Path | None],
        program_path: Path,
        authorize_start: Callable[[], Awaitable[None]],
    ) -> CodeExecutionResult | None:
        """Run the program; ``None`` when the user stopped it before it started."""
        current = asyncio.current_task()
        stop = asyncio.Event()

        def cancel() -> None:
            # A user stop ends only the program and still reports its output;
            # cancelling the Run cancels this call like any other.
            if context.is_cancelled():
                if current is not None and not current.done():
                    current.cancel()
            else:
                stop.set()

        context.on_cancel(cancel)
        if context.is_cancelled():
            raise asyncio.CancelledError
        if context.was_cancelled_by_user():
            return None
        return await run_python(
            code,
            cwd=cwd,
            environment=environment,
            invoke=context.call_tool,
            authorize_start=authorize_start,
            program_path=program_path,
            allocate_output=allocate_output,
            stop=stop,
        )

    def _environment(self, context: ToolContext, scratch: ScratchFolder | None) -> dict[str, str]:
        restricted = context.permissions.restricted
        run = (
            None
            if restricted
            else RunIdentity(context.agent_id, context.session_id, context.project_id)
        )
        environment = command_environment(
            run,
            cli_launchers=self._cli_launchers,
            scratch=scratch,
            confined=restricted,
            credential_names=self._credential_names() if restricted else (),
        ).complete()
        # The program runs vBot's own interpreter: pip may install only into a
        # virtual environment, never into vBot's verified runtime.
        environment["PIP_REQUIRE_VIRTUALENV"] = "1"
        return environment

    async def _scratch(self, context: ToolContext) -> ScratchFolder | None:
        if self._scratch_areas is not None:
            with contextlib.suppress(ScratchUnavailableError):
                return await self._scratch_areas.folder_for(
                    SessionAddress(context.project_id, context.agent_id, context.session_id)
                )
        return None


def _output_path(scratch: ScratchFolder) -> Path:
    descriptor, name = tempfile.mkstemp(prefix="code-", suffix=".log", dir=scratch.tmp)
    os.close(descriptor)
    return Path(name)


def register_execute_code_tool(
    registry: ToolRegistry,
    *,
    command_checker: CommandChecker,
    cli_launchers: CliLaunchers = NO_CLI_LAUNCHERS,
    credential_names: Callable[[], Container[str]],
    scratch_areas: ScratchAreas | None = None,
    prompt_blocks: ToolPromptBlockRegistry | None = None,
) -> None:
    if prompt_blocks is not None:
        prompt_blocks.register(CODE_MODE_TOOL_NAME, render=_render_code_mode_prompt_block)
    registry.register(
        CODE_MODE_TOOL_NAME,
        CODE_MODE_DESCRIPTION,
        CODE_MODE_PARAMETERS,
        _ExecuteCode(
            command_checker,
            cli_launchers=cli_launchers,
            credential_names=credential_names,
            scratch_areas=scratch_areas,
        ),
        summary=CODE_MODE_SUMMARY,
        constraints=("local_working_directory",),
        family="execution",
        parallel_safe=False,
        open_input_schema=True,
        argument_normalizer=_arguments,
        result_schema={"type": "object"},
        display=ToolDisplay(detail_builder=_details),
    )

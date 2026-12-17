"""Deterministic CLI outcome rendering and exit-code policy."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING

from cli._progress import ProgressPrinter, Status, current_progress, status_line
from cli._recovery import format_command, recovery_guidance
from cli._server_target import NON_VBOT_LISTENER_MESSAGE, UNRECORDED_SERVER_MESSAGE
from cli.formatting import inline_text, output_mode
from cli.parser import parse_args
from core.utils.errors import ConfigError

if TYPE_CHECKING:
    from cli._server_target import CommandResult, ServerInstance
    from cli.application.state import Installation, Operation

SUCCESS_EXIT_CODE = 0


FAILURE_EXIT_CODE = 1

USAGE_EXIT_CODE = 2

_arguments: ContextVar[argparse.Namespace] = ContextVar("cli_arguments")
_last_result: ContextVar[CommandResult | None] = ContextVar("cli_last_result", default=None)


def command_arguments() -> argparse.Namespace:
    return _arguments.get()


def json_requested(args: argparse.Namespace | None = None) -> bool:
    """Whether this invocation selected a machine-readable result."""
    if args is None:
        args = _arguments.get(None)
    return any(getattr(args, key, False) for key in ("_structured_output", "json", "json_output"))


def local_error_output(
    args: argparse.Namespace, message: str, code: str = "operation_failed"
) -> str:
    """Render a failure before the command can produce its own result."""
    if json_requested(args):
        return json.dumps({"ok": False, "error": {"message": message, "code": code}})
    return message


def with_command_output[**P](function: Callable[P, int]) -> Callable[P, int]:
    """Own presentation for every command, including injected operations in tests."""

    @wraps(function)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> int:
        argv = args[0] if args else kwargs.get("argv")
        parsed = parse_args(argv)  # type: ignore[arg-type]
        with (
            _arguments.set(parsed),
            output_mode.set(
                "plain" if json_requested(parsed) else getattr(parsed, "output", "auto")
            ),
            _last_result.set(None),
        ):
            path = parsed._command_path
            waiting_for_run = path == "session wait"
            with (
                ProgressPrinter(stream=sys.stderr) as progress,
                current_progress.set(
                    progress
                    if parsed.area not in {"update", "rollback", "tui", "setup", "service"}
                    else None
                ),
            ):
                # chat reports its own progress between streamed answer text.
                if (
                    not waiting_for_run
                    and output_mode.get() != "plain"
                    and parsed.area
                    not in {
                        "update",
                        "rollback",
                        "chat",
                        "tui",
                        "setup",
                        "service",
                    }
                ):
                    progress.track(f"Waiting for {path}")
                try:
                    code = function(*args, **kwargs)
                except (OSError, ValueError, ConfigError) as error:
                    message = inline_text(error)
                    if json_requested(parsed):
                        print(local_error_output(parsed, message))
                    sys.stdout.flush()
                    print(
                        status_line("error", f"{path}: {message}", stream=sys.stderr),
                        file=sys.stderr,
                    )
                    if isinstance(error, ConfigError):
                        command: tuple[str, ...] = ("vbot", "doctor", "settings")
                        if getattr(parsed, "data_dir", None):
                            command += ("--data-dir", parsed.data_dir)
                        print(f"Next: {format_command(command)}", file=sys.stderr)
                    code = FAILURE_EXIT_CODE
                except KeyboardInterrupt:
                    interrupted = (
                        "Stopped waiting locally. The Run can still be read with session wait."
                        if waiting_for_run
                        else "Interrupted. Check the same target before repeating a mutation; "
                        "it may already have taken effect."
                    )
                    if json_requested(parsed):
                        print(
                            local_error_output(
                                parsed,
                                interrupted,
                                "interrupted",
                            )
                        )
                    sys.stdout.flush()
                    print(
                        status_line(
                            "warning",
                            f"{path}: {interrupted}",
                            stream=sys.stderr,
                        ),
                        file=sys.stderr,
                        flush=True,
                    )
                    return 130
            refused = _last_result.get()
            if code == FAILURE_EXIT_CODE and refused is not None and refused.refused:
                code = USAGE_EXIT_CODE
            if (
                not waiting_for_run
                and output_mode.get() != "plain"
                and parsed.area
                not in {
                    "server",
                    "update",
                    "rollback",
                    "doctor",
                    "chat",
                    "tui",
                    "setup",
                    "service",
                }
            ):
                result = _last_result.get()
                attention = result.attention if result else ()
                state: Status = "error" if code else "warning" if attention else "success"
                summary = (
                    "; ".join(attention)
                    if attention
                    else ("command completed" if not code else "command failed; see details")
                )
                sys.stdout.flush()
                print(
                    status_line(state, f"{path}: {summary}", stream=sys.stderr),
                    file=sys.stderr,
                    flush=True,
                )
            if code:
                result = _last_result.get()
                guidance = recovery_guidance(parsed, result)
                sys.stdout.flush()
                if result and result.failure and result.failure.request_state == "responded":
                    print(
                        f"rpc_method: {result.failure.method}\nserver: {result.instance.url}\n"
                        f"request_state: {result.failure.request_state}",
                        file=sys.stderr,
                    )
                if guidance.explanation:
                    print(guidance.explanation, file=sys.stderr)
                for command in guidance.commands:
                    print(f"Next: {format_command(command)}", file=sys.stderr)
            return code

    return wrapped


def print_server_command_start(command: str, instance: ServerInstance) -> None:
    """Announce a server lifecycle operation before it can block."""

    if output_mode.get() == "plain":
        return

    actions = {
        "start": "Starting",
        "stop": "Stopping",
        "restart": "Restarting",
        "status": "Checking the status of",
    }
    try:
        action = actions[command]
    except KeyError as exc:
        raise ValueError(f"Unsupported server command: {command}") from exc
    print(status_line("busy", f"{action} the vBot server at {instance.url}..."), flush=True)


def print_command_result(command: str, result: CommandResult) -> None:
    """Present the lifecycle owner's outcome for this target."""

    if json_requested():
        from dataclasses import replace

        conflict = None
        if result.message == UNRECORDED_SERVER_MESSAGE:
            conflict = "other_data_directory"
        elif _is_non_vbot_conflict(result):
            conflict = "non_vbot_listener"
        running = None
        if conflict:
            running = False
        elif result.ok and command == "status":
            if result.health is not None:
                running = result.health.is_vbot
            elif result.message in {"running", "not running"}:
                running = result.message == "running"
        elif result.ok and command != "status":
            running = command != "stop"
        data = {
            "command": command,
            "url": result.instance.url,
            "data_dir": str(result.instance.data_dir),
            "message": _result_message(result),
            "running": running,
            "webui_available": result.webui.available if result.webui is not None else None,
            "conflict": conflict,
            "log_path": str(result.log_path) if result.log_path else None,
            "process_id": result.process_id,
            "forced": result.forced,
            "recovery_report": str(result.recovery_report) if result.recovery_report else None,
        }
        print_management_command_result(
            replace(result, ok=exit_code_for(command, result) == 0, data=data)
        )
        return
    _last_result.set(result)
    lines = [f"command: server {command}", f"result: {_result_message(result)}"]
    if command in {"start", "restart"}:
        lines.extend(_start_like_output_lines(result))
    elif command == "stop":
        lines.extend(_stop_output_lines(result))
    elif command == "status":
        lines.extend(_status_output_lines(result))
    else:
        raise ValueError(f"Unsupported server command: {command}")

    state: Status = "success" if result.ok else "error"
    if result.ok and (
        result.forced
        or (command in {"start", "restart"} and result.attention)
        or (command == "status" and _running_text(result) != "yes")
        or (command != "stop" and result.webui is not None and not result.webui.available)
    ):
        state = "warning"
    if output_mode.get() != "plain":
        summary = _server_completion_message(command, result)
        if (
            result.ok
            and command != "stop"
            and _running_text(result) == "yes"
            and result.webui is not None
            and not result.webui.available
        ):
            summary += " The WebUI is unavailable."
        lines.append(status_line(state, summary))
    print("\n".join(lines))


def print_home_result(
    vbot_root: Path, data_dir: str | None, *, application_root: Path | None = None
) -> None:
    """Report paths without resolving or contacting a server."""
    paths = {"vbot_root": str(vbot_root), "data_dir": data_dir}
    if application_root is not None:
        paths["application_root"] = str(application_root)
    if json_requested():
        print_local_json_result(paths)
        return
    for name, value in paths.items():
        print(f"{name}: {value if value is not None else 'not applicable (Desktop Client)'}")


def print_local_json_result(data: object, *, error: str | None = None) -> None:
    """Emit a structured result from a local command without a server target."""
    document: dict[str, object] = {"ok": error is None, "result": data}
    if error is not None:
        document["error"] = {"code": "operation_failed", "message": error}
    print(json.dumps(document, ensure_ascii=True))


def print_channel_command_result(command: str, result: CommandResult) -> None:
    """Print deterministic plain-text channel command output."""

    if json_requested():
        print_management_command_result(result)
        return
    _last_result.set(result)
    lines = [
        f"command: channel {command}",
        f"result: {_result_message(result)}",
        f"url: {result.instance.url}",
        f"local_data_dir: {result.instance.data_dir}",
    ]
    print("\n".join(lines))


def print_management_command_result(result: CommandResult) -> None:
    """Print plain-text output for non-channel RPC management command areas."""

    _last_result.set(result)
    if not json_requested():
        print(_result_message(result))
        return
    if not getattr(command_arguments(), "_structured_output", False):
        # Existing machine-readable results have their own public shapes, including
        # diagnostic reports whose nonzero exit reflects a finding in a valid report.
        try:
            json.loads(result.message)
        except ValueError:
            pass
        else:
            print(result.message)
            return
    print(json.dumps(command_result_document(result), ensure_ascii=True))


def command_result_document(result: CommandResult) -> dict[str, object]:
    """Expose only the result and failure evidence published by the command owner."""
    document: dict[str, object] = {"ok": result.ok}
    if result.ok or result.data is not None:
        document["result"] = result.data
    if result.attention:
        document["warnings"] = list(result.attention)
    if not result.ok:
        failure = result.failure
        error: dict[str, object] = {
            "code": "refused" if result.refused else "operation_failed",
            "message": _result_message(result),
        }
        if failure is not None:
            error.update(method=failure.method, request_state=failure.request_state)
            if failure.code is not None:
                error["code"] = failure.code
            if failure.http_status is not None:
                error["http_status"] = failure.http_status
        document["error"] = error
    return document


def print_chat_command_result(result: CommandResult) -> None:
    """Report a chat outcome on stderr; the answer or JSON report is already on stdout.

    A failure is always reported; the success trailer (Session, Agent, Model and how
    to continue) replaces the generic completion line and is omitted in plain output.
    """

    _last_result.set(result)
    if result.ok and output_mode.get() == "plain":
        return
    sys.stdout.flush()
    state: Status = "success" if result.ok else "error"
    path = getattr(_arguments.get(None), "_command_path", "chat")
    print(
        status_line(state, f"{path}: {_result_message(result)}", stream=sys.stderr),
        file=sys.stderr,
        flush=True,
    )


def _operation_duration(operation: Operation) -> str | None:
    """Time from the update request to its saved outcome, e.g. ``2m 05s``."""
    try:
        elapsed = datetime.fromisoformat(operation.updated_at) - datetime.fromisoformat(
            operation.created_at
        )
    except TypeError, ValueError:
        return None
    seconds = round(elapsed.total_seconds())
    if seconds < 0:
        return None
    return f"{seconds}s" if seconds < 60 else f"{seconds // 60}m {seconds % 60:02d}s"


def print_application_update_result(
    install: Installation, operation: Operation, *, handoff: bool = False
) -> None:
    from cli.application.operations import result_summary
    from cli.application.packages import version_label
    from cli.application.state import read_json

    def installed_label(version_id: str | None) -> str:
        if version_id is None:
            return "unknown"
        manifest = install.version(version_id) / "release.json"
        if not manifest.is_file():
            return "unknown"
        return version_label(read_json(manifest, limit=32 * 1024**2))

    unchanged = (
        operation.phase == "completed"
        and operation.candidate_version
        and operation.candidate_version == operation.previous_version
    )
    failed = operation.phase in {"failed", "rolled_back", "needs_attention"}
    state: Status = "error" if failed else "success" if operation.phase == "completed" else "info"
    print()
    print(status_line(state, result_summary(install, operation)))
    if operation.phase in {"completed", "prepared"}:
        candidate = operation.candidate_version
        if candidate:
            label = "Prepared version" if operation.phase == "prepared" else "Version"
            version_after = operation.target_label or installed_label(candidate)
            version_before = operation.previous_label or installed_label(operation.previous_version)
            print(
                f"  {label}: {version_after}"
                if operation.phase == "prepared" or unchanged
                else f"  Version: {version_before} -> {version_after}"
            )
        if install.owns_server and operation.phase == "completed":
            from cli.application.processes import target

            print(f"  Server: {target(install).url}")
        if (
            operation.phase == "completed"
            and not unchanged
            and install.install_shape
            in {
                "server-desktop",
                "desktop-client",
            }
        ):
            print("  Desktop: reopen any existing window to use the updated client.")
    if failed:
        if operation.message:
            print(f"  {operation.message}")
        if operation.error:
            print(f"  Reason: {operation.error}")
    duration = _operation_duration(operation) if operation.terminal else None
    if duration is not None:
        print(f"  Duration: {duration}")
    if operation.phase != "completed":
        print(f"  Status: vbot update status {operation.id}")
    if operation.phase == "prepared":
        print(f"  Activate: vbot update activate {operation.id}")
    if (
        operation.phase == "completed"
        and not operation.rollback
        and not unchanged
        and install.channel == "release"
    ):
        print("What's new: vbot application changelog")
    if handoff and not operation.terminal:
        print(
            "End your turn now. The updater will arrange a continuation "
            "in this Session before restarting the server. Do not repeat the update or create "
            "another startup Automation."
        )


def print_config_command_result(result: CommandResult) -> None:
    """Print deterministic plain-text config command output."""

    print_management_command_result(result)


def _result_message(result: CommandResult) -> str:
    message = result.message.strip()
    if message:
        return result.message
    if result.ok:
        return "success: command completed without details"
    return "error: command failed without details"


def _server_completion_message(command: str, result: CommandResult) -> str:
    reason = _result_message(result).rstrip(".")
    url = result.instance.url
    if command == "status" and result.message == UNRECORDED_SERVER_MESSAGE:
        return f"The target vBot server is not running at {url}; {reason}."
    if command == "status" and _is_non_vbot_conflict(result):
        return (
            f"The vBot server is not running at {url}; the port is occupied by a non-vBot process."
        )
    if not result.ok:
        actions = {
            "start": "start",
            "stop": "stop",
            "restart": "restart",
            "status": "determine the status of",
        }
        failure = f"Could not {actions[command]} the vBot server at {url}: {reason}."
        if result.recovery_report is not None:
            failure += (
                " The recovery report names the cause and the repair steps; "
                "the user can give it to any AI assistant."
            )
        return failure

    if command == "start":
        if result.message == "already running":
            return f"The vBot server is already running and healthy at {url}."
        return f"The vBot server started successfully and is healthy at {url}."
    if command == "stop":
        if result.message == "not running":
            return f"The vBot server is already stopped at {url}."
        if result.forced:
            return (
                f"The vBot server stopped at {url}, but required forced termination after "
                "the graceful shutdown timed out."
            )
        return f"The vBot server stopped successfully at {url}."
    if command == "restart":
        return f"The vBot server restarted successfully and is healthy at {url}."
    if command == "status":
        if _running_text(result) == "yes":
            return f"The vBot server is running and healthy at {url}."
        return f"The vBot server is not running at {url}."
    raise ValueError(f"Unsupported server command: {command}")


def exit_code_for(command: str, result: CommandResult) -> int:
    """Map service outcomes to stable CLI exit codes."""

    if result.ok:
        return SUCCESS_EXIT_CODE
    if command == "status" and result.message in {
        NON_VBOT_LISTENER_MESSAGE,
        UNRECORDED_SERVER_MESSAGE,
    }:
        return SUCCESS_EXIT_CODE
    return FAILURE_EXIT_CODE


def _running_text(result: CommandResult) -> str:
    if result.message == UNRECORDED_SERVER_MESSAGE:
        return "no"
    if result.health and result.health.is_vbot:
        return "yes"
    if result.message in {"already running", "running", "started"}:
        return "yes"
    return "no"


def _webui_text(result: CommandResult) -> str:
    if result.webui is None:
        return "unknown"
    if result.webui.available:
        return "available"
    return "unavailable"


def _start_like_output_lines(result: CommandResult) -> list[str]:
    lines = [
        f"running: {_running_text(result)}",
        f"url: {result.instance.url}",
    ]
    if result.webui is not None:
        lines.append(f"webui: {_webui_text(result)}")
    lines.append(f"data_dir: {result.instance.data_dir}")
    lines.append(f"log_path: {_log_path_text(result)}")
    if result.process_id is not None:
        lines.append(f"process_id: {result.process_id}")
    if _is_non_vbot_conflict(result):
        lines.append("conflict: port occupied by non-vBot process")
    lines.extend(f"warning: {note}" for note in result.attention)
    if result.recovery_report is not None:
        lines.append(f"recovery_report: {result.recovery_report}")
    return lines


def _stop_output_lines(result: CommandResult) -> list[str]:
    lines = [
        f"url: {result.instance.url}",
        f"data_dir: {result.instance.data_dir}",
    ]
    if result.process_id is not None:
        lines.append(f"process_id: {result.process_id}")
    if result.forced:
        lines.append("forced: true")
    if _is_non_vbot_conflict(result):
        lines.append("conflict: port occupied by non-vBot process")
    return lines


def _status_output_lines(result: CommandResult) -> list[str]:
    running = _running_text(result)
    if not result.ok and result.health is not None and not result.health.reachable:
        running = "unknown"
    lines = [
        f"running: {running}",
        f"url: {result.instance.url}",
        f"webui: {_webui_text(result)}",
        f"data_dir: {result.instance.data_dir}",
    ]
    if result.message == UNRECORDED_SERVER_MESSAGE:
        lines.append(f"conflict: {result.message}")
    else:
        lines.append(f"log_path: {_log_path_text(result)}")
    if _is_non_vbot_conflict(result):
        lines.append("conflict: port occupied by non-vBot process")
    return lines


def _log_path_text(result: CommandResult) -> Path:
    return result.log_path or result.instance.log_path


def _is_non_vbot_conflict(result: CommandResult) -> bool:
    return result.message == NON_VBOT_LISTENER_MESSAGE

"""``vbot chat``: send one message to an Agent Session and follow its Run to the end.

The command talks to the server only through RPC (``session.*``, ``chat.stream``,
``chat.cancel``), the attachment upload the WebUI uses, and the Run's SSE stream.
A message for a new Session is sent with ``new_session``, so the server creates
the Session only for a message it accepts. It writes the answer to stdout itself,
because streamed text cannot wait for the end of the Run; the outcome line and
recovery guidance stay with the shared CLI output owner.
"""

from __future__ import annotations

import json
import queue
import re
import sys
import threading
from collections.abc import Generator, Iterator, Mapping, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import monotonic
from typing import Any, Literal, TextIO

from cli._input import _read_stdin_utf8, _read_text_file, stdin_is_terminal
from cli._parser_agents import DEFAULT_CHAT_AGENT
from cli._progress import Status, status_line
from cli._recovery import format_command, target_options
from cli.formatting import inline_text, output_mode
from cli.rpc_client import RpcPayload, RunEventStreamError, stream_run_events, upload_attachment
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance
from core.runs import (
    ASSISTANT_OUTPUT_DELTA_EVENT,
    ASSISTANT_OUTPUT_EVENT,
    COMPACTION_STARTED_EVENT,
    ERROR_MESSAGE_PERSISTED_EVENT,
    MODEL_FALLBACK_ACTIVATED_EVENT,
    MODEL_STEP_USAGE_EVENT,
    PROVIDER_REQUEST_STATUS_EVENT,
    SILENT_ANSWER,
    STREAM_ATTEMPT_RESTARTED_EVENT,
    TERMINAL_EVENT_TYPES,
    TOOL_CALL_RESULT_EVENT,
    TOOL_CALL_STARTED_EVENT,
    is_silent_answer,
)
from core.sessions import EPHEMERAL_SESSION_LIFETIME
from core.utils.ids import new_id

JsonObject = dict[str, Any]

# Token fields a Model step reports; the Run's Usage is their sum over its steps.
_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)
_PREVIEW_CHARACTERS = 500
_PROGRESS_CHARACTERS = 200
# The caller waits for streamed events in short polls so Ctrl-C lands promptly.
_POLL_SECONDS = 0.2
_EVENT_HANDOFF_LIMIT = 128
# Reconnects in a row that deliver no new event before the stream counts as lost.
_RECONNECT_LIMIT = 3
# Attachments of these types are media blocks (the Model sees or hears them);
# every other file is a file block, as in the WebUI composer.
_MEDIA_TYPE = re.compile(r"^(image|audio|video)/", re.IGNORECASE)
_EPHEMERAL_HOURS = int(EPHEMERAL_SESSION_LIFETIME.total_seconds() // 3600)


@dataclass(frozen=True)
class ChatRequest:
    """One ``vbot chat`` invocation after argument parsing.

    A new Session works in ``working_project_id``, or with ``workspace`` in the
    Agent's Workspace; with neither, in the Agent's default Project. With
    ``ephemeral`` it is an Ephemeral Session. ``attachments`` are local file
    paths sent with ``prompt``, which may then be empty.
    """

    agent: str
    prompt: str | None
    prompt_file: str | None = None
    session_id: str | None = None
    continue_latest: bool = False
    overrides: JsonObject = field(default_factory=dict)
    working_project_id: str | None = None
    ssh_directory: dict[str, str] | None = None
    workspace: bool = False
    ephemeral: bool = False
    attachments: tuple[str, ...] = ()
    json_output: bool = False
    wait_seconds: float | None = None
    content_mode: Literal["command", "message"] | None = None


def chat(instance: ServerInstance, request: ChatRequest) -> CommandResult:
    """Select the Session (or a new one), send the message and report the Run's outcome.

    The answer (or JSON report) is written to stdout here; the returned result
    carries the outcome sentence for stderr and any RPC failure evidence.
    Attachments are uploaded first, so a file that cannot be sent changes nothing.
    """
    report = _Report(request.agent, request.session_id, None, ephemeral=None)
    preserve_newlines = request.content_mode == "message"
    try:
        if request.prompt_file is not None:
            prompt = _read_text_file(request.prompt_file, preserve_newlines=preserve_newlines)
        elif request.prompt not in (None, "-"):
            prompt = request.prompt
        elif sys.stdin is None or getattr(sys.stdin, "closed", False) or stdin_is_terminal():
            if request.prompt == "-":
                return report.failure_result(
                    request,
                    CommandResult(
                        ok=False,
                        instance=instance,
                        refused=True,
                        message=(
                            "The - argument reads piped input. "
                            "Pipe UTF-8 text, pass the message directly or use --file."
                        ),
                    ),
                )
            prompt = ""  # Attachments alone can be sent from a terminal.
        else:
            prompt = _read_stdin_utf8(preserve_newlines=preserve_newlines)
    except (OSError, ValueError) as error:
        source = (
            f"file {inline_text(request.prompt_file)}"
            if request.prompt_file is not None
            else "stdin"
        )
        reason = (error.strerror if isinstance(error, OSError) else None) or str(error)
        return report.failure_result(
            request,
            CommandResult(
                ok=False,
                instance=instance,
                refused=True,
                message=(
                    f"Could not read message from {source}: {inline_text(reason).rstrip('.')}. "
                    "No message was sent."
                ),
            ),
        )
    if not prompt.strip() and not request.attachments:
        return report.failure_result(
            request,
            CommandResult(
                ok=False,
                message="The message is empty. Pass text, use --file or pipe UTF-8 text on stdin.",
                instance=instance,
                refused=True,
            ),
        )
    upload_error = _upload_attachments(instance, request.attachments, report.attachments)
    if upload_error:
        return report.failure_result(request, upload_error)
    selection_error = _select_session(instance, request, report)
    if selection_error:
        return report.failure_result(
            request,
            replace(selection_error, message=selection_error.message + "\nNo message was sent."),
        )
    session_id = report.session_id

    params: JsonObject = {
        "agent_id": request.agent,
        "content": _message_content(prompt, report.attachments),
        "reply_surface": "cli",
    }
    new = session_id is None
    if new:
        # The new Session starts with the overrides, its working Project and its
        # kind, and exists only once accepted.
        new_session: JsonObject = (
            {"agent_overrides": dict(request.overrides)} if request.overrides else {}
        )
        if request.ssh_directory is not None:
            new_session["ssh_directory"] = request.ssh_directory
        elif request.workspace:
            new_session["working_project_id"] = None
        elif request.working_project_id is not None:
            new_session["working_project_id"] = request.working_project_id
        if request.ephemeral:
            new_session["ephemeral"] = True
        params["new_session"] = new_session
    else:
        params["session_id"] = session_id
    if request.content_mode is not None:
        params["content_mode"] = request.content_mode
    if request.content_mode == "message" or (
        request.content_mode is None and not prompt.lstrip().startswith("/")
    ):
        report.input_id = new_id("inp")
        params["input_id"] = report.input_id
    payload = _rpc_call(instance, "chat.stream", params)
    if (
        not payload.ok
        and params.get("input_id")
        and payload.failure is not None
        and payload.failure.request_state == "unknown"
    ):
        # Only this prepared ordinary message has a durable deduplication key.
        # Commands and other RPC mutations retain their existing recovery.
        retry = _rpc_call(instance, "chat.stream", params)
        if not retry.ok:
            result = payload.to_command_result()
            reason = retry.message.partition("\n")[0]
            return report.failure_result(
                request,
                replace(
                    result,
                    message=f"{result.message}\nThe retry could not confirm acceptance: {reason}",
                ),
                unknown=True,
            )
        payload = retry
    if not payload.ok:
        return report.failure_result(
            request,
            payload.to_command_result(),
            unknown=payload.failure is not None and payload.failure.request_state == "unknown",
        )
    data = payload.data
    if new:
        # A command can run without creating the Session; then none is named.
        report.session_id = _text(data.get("session_id"))
        if report.session_id is not None and request.overrides:
            report.agent_overrides = dict(request.overrides)
    ephemeral = data.get("ephemeral")
    if not isinstance(ephemeral, bool):
        # Only a Run response says; a new Session is what was asked for.
        ephemeral = request.ephemeral if new and report.session_id is not None else None
    report.ephemeral = ephemeral
    report.ignored_ephemeral = request.ephemeral and not new and ephemeral is False
    report.input_id = _text(data.get("input_id")) or report.input_id
    if data.get("queued") is True:
        return _queued(instance, request, report, data.get("item"))
    if data.get("command_handled") is True:
        return _command_handled(instance, request, report, data)
    if data.get("accepted") is True:
        return _accepted_receipt(instance, request, report, data)

    run_id = data.get("run_id")
    sse_path = data.get("sse_url")
    if not isinstance(run_id, str) or not isinstance(sse_path, str) or report.session_id is None:
        return report.failure_result(
            request,
            CommandResult(
                ok=False,
                message="The server response identifies no Run, Queue item or command reply.",
                instance=instance,
            ),
            unknown=True,
        )
    return _wait_for_events(
        instance, request, report, run_id, sse_path, data, cancel_on_interrupt=True
    )


def _read_run(instance: ServerInstance, agent: str, session_id: str, run_id: str) -> RpcPayload:
    return _rpc_call(
        instance,
        "chat.run_result",
        {
            "agent_id": agent,
            "session_id": session_id,
            "run_id": run_id,
            "include_live": True,
        },
    )


def wait_for_run(
    instance: ServerInstance,
    agent: str,
    session_id: str,
    run_id: str,
    seconds: float | None,
    json_output: bool,
) -> CommandResult:
    """Read the exact admitted Run, including after server restart or later Session activity."""
    request = ChatRequest(
        agent, None, session_id=session_id, wait_seconds=seconds, json_output=json_output
    )
    report = _Report(agent, session_id, None)
    payload = _read_run(instance, agent, session_id, run_id)
    data = payload.data
    next_command = None
    if (
        not payload.ok
        and payload.failure
        and payload.failure.code == "invalid_request"
        and payload.message == "invalid_request: unsupported chat.run_result fields: include_live"
    ):
        message = (
            "Update the target server to enable session wait. Use the transcript command below."
        )
        next_command = _transcript_command(instance, request, session_id, run_id)
    elif payload.failure and payload.failure.request_state in {"not_sent", "unknown"}:
        detail = payload.message.partition("\n")[0]
        message = f"Could not read Run {inline_text(run_id)} on {instance.url}: {detail}."
        next_command = _wait_command(instance, request, session_id, run_id)
    elif not payload.ok or data.get("run_id") != run_id:
        message = (
            payload.message if not payload.ok else "The server did not identify the requested Run."
        )
    elif isinstance(data.get("sse_url"), str):
        return _wait_for_events(
            instance, request, report, run_id, data["sse_url"], data, cancel_on_interrupt=False
        )
    elif data.get("found") is True and data.get("status") in {
        "completed",
        "failed",
        "cancelled",
        "interrupted",
    }:
        return _saved_run_result(instance, request, report, run_id, data)
    elif data.get("found") is False:
        message = (
            f"No live or saved result for Run {inline_text(run_id)} "
            f"in Session {inline_text(session_id)} (Agent {inline_text(agent)})."
        )
    else:
        message = "The server returned no live events or final status for this Run."
    if json_output:
        _print_json(
            report.json_object(
                run_id=run_id,
                status="unknown",
                error=message,
                **({"next_command": next_command} if next_command else {}),
            )
        )
    if next_command:
        message += f"\nNext: {next_command}"
    return CommandResult(ok=False, message=message, instance=instance, failure=payload.failure)


def _saved_run_result(
    instance: ServerInstance,
    request: ChatRequest,
    report: _Report,
    run_id: str,
    data: Mapping[str, Any],
    *,
    timeline: _RunTimeline | None = None,
) -> CommandResult:
    assert report.session_id is not None
    status = data["status"]
    answer = _text(data.get("content")) or ""
    if is_silent_answer(answer):
        answer = ""
    error = _text(data.get("completion_reason")) if status != "completed" else None
    lines = [
        f"Run {inline_text(run_id)} {status} in Session {inline_text(report.session_id)} "
        f"(Agent {inline_text(report.agent)})."
    ]
    if status in {"failed", "interrupted"} and not error:
        error = "The saved Run has no failure details. Inspect its transcript."
    if error:
        lines.append(inline_text(error))
    truncated = data.get("truncated") is True
    next_command = None
    if truncated or error:
        next_command = _transcript_command(instance, request, report.session_id, run_id)
        if truncated:
            lines.append("Note: the saved answer shows its last 6000 characters.")
        lines.append(f"Next: {next_command}")
    if request.json_output:
        _print_json(
            report.json_object(
                run_id=run_id,
                status=status,
                message=answer,
                model=data.get("model"),
                duration_ms=_duration_ms(dict(data)),
                source="history",
                tool_calls=None,
                **({"events_truncated": True} if timeline else {}),
                truncated=truncated,
                **({"next_command": next_command} if next_command else {}),
                error=error,
            )
        )
    else:
        if timeline and timeline.stream_text:
            timeline.apply_answer({"content": answer}, final=True)
        elif answer:
            print(answer, flush=True)
        if truncated and status == "completed" and output_mode.get() == "plain":
            print("\n".join(lines[-2:]), file=sys.stderr, flush=True)
    return CommandResult(ok=status == "completed", message="\n".join(lines), instance=instance)


def _retained_answer(data: Mapping[str, Any]) -> JsonObject | None:
    message = data.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), (str, list)):
        return message
    return None


def _wait_for_events(
    instance: ServerInstance,
    request: ChatRequest,
    report: _Report,
    run_id: str,
    sse_path: str,
    data: Mapping[str, Any],
    *,
    cancel_on_interrupt: bool,
) -> CommandResult:
    assert report.session_id is not None
    deadline = None if request.wait_seconds is None else monotonic() + request.wait_seconds
    mode = output_mode.get()
    final_message = _retained_answer(data)
    timeline = _RunTimeline(
        stream_text=not request.json_output
        and final_message is None
        and mode != "plain"
        and _is_terminal(sys.stdout),
        show_progress=mode == "human" or (mode == "auto" and _is_terminal(sys.stderr)),
    )
    try:
        for event in data.get("events") or ():
            if isinstance(event, dict) and timeline.apply(event):
                break
        if timeline.finished and final_message is not None:
            timeline.apply_answer(final_message, final=True)
        lost = (
            None if timeline.finished else _follow(instance, run_id, sse_path, timeline, deadline)
        )
    except _WaitExpiredError:
        timeline.finish_text()
        next_command = _wait_command(instance, request, report.session_id, run_id)
        message = (
            f"Not finished: Run {inline_text(run_id)} in Session {inline_text(report.session_id)} "
            f"(Agent {inline_text(report.agent)}). "
            "The wait ended before the final result arrived.\n"
            f"Next: {next_command}"
        )
        if request.json_output:
            _print_json(
                report.json_object(status="pending", run_id=run_id, next_command=next_command)
            )
        elif mode == "plain":
            print(message, flush=True)
        return CommandResult(ok=True, message=message, instance=instance)
    except KeyboardInterrupt:
        if cancel_on_interrupt:
            _cancel_after_interrupt(instance, run_id, timeline)
        else:
            timeline.finish_text()
        raise
    if timeline.events_truncated and not request.json_output:
        print(
            "Note: Some Run events are missing. Tool details and Usage can be incomplete.",
            file=sys.stderr,
            flush=True,
        )
    if timeline.status == "completed" and timeline.answer_missing:
        result = _recover_answer(instance, request, report, run_id, timeline)
        if result is not None:
            return result
    return _run_outcome(instance, request, report, report.session_id, run_id, timeline, lost)


def _recover_answer(
    instance: ServerInstance,
    request: ChatRequest,
    report: _Report,
    run_id: str,
    timeline: _RunTimeline,
) -> CommandResult | None:
    """Confirm the missing ending once, without following another stream or resubmitting."""
    assert report.session_id is not None
    payload = _read_run(instance, report.agent, report.session_id, run_id)
    data = payload.data
    if (
        payload.ok
        and data.get("run_id") == run_id
        and data.get("session_id", report.session_id) == report.session_id
        and data.get("status") == "completed"
    ):
        if message := _retained_answer(data):
            timeline.apply_answer(message, final=True)
            return None
        if data.get("found") is True and isinstance(data.get("content"), str):
            return _saved_run_result(instance, request, report, run_id, data, timeline=timeline)

    error = f"Run {inline_text(run_id)} completed, but its final answer could not be verified."
    if not payload.ok:
        error += " " + payload.message.partition("\n")[0]
    next_command = (
        _transcript_command(instance, request, report.session_id, run_id)
        if payload.failure and payload.failure.code == "invalid_request"
        else _wait_command(instance, request, report.session_id, run_id)
    )
    if request.json_output:
        _print_json(
            report.json_object(
                run_id=run_id,
                status="unknown",
                events_truncated=True,
                tool_calls=list(timeline.tool_calls.values()),
                usage=timeline.usage or None,
                error=error,
                next_command=next_command,
            )
        )
    return CommandResult(
        ok=False,
        message=f"{error}\nNext: {next_command}",
        instance=instance,
        failure=payload.failure,
    )


def _upload_attachments(
    instance: ServerInstance, paths: Sequence[str], records: list[JsonObject]
) -> CommandResult | None:
    """Collect confirmed uploads in order; stop before submitting a message on failure."""
    for path in paths:
        try:
            data = Path(path).read_bytes()
        except FileNotFoundError:
            reason = "does not exist"
        except IsADirectoryError:
            reason = "is a folder, not a file"
        except PermissionError:
            reason = "cannot be read: permission denied"
        except OSError as error:
            reason = f"cannot be read: {error.strerror or type(error).__name__}"
        else:
            payload = upload_attachment(instance, Path(path).name, data)
            if not payload.ok:
                return CommandResult(
                    ok=False, message=f"{payload.message}. No message was sent.", instance=instance
                )
            records.append(dict(payload.data))
            continue
        return CommandResult(
            ok=False,
            message=f"the attachment {inline_text(path)} {reason}. No message was sent.",
            instance=instance,
        )
    return None


def _message_content(prompt: str, attachments: Sequence[JsonObject]) -> str | list[JsonObject]:
    """The ``chat.stream`` content: the text alone, or content blocks with the files."""
    if not attachments:
        return prompt
    blocks: list[JsonObject] = [{"type": "text", "text": prompt}] if prompt.strip() else []
    for record in attachments:
        media_type = str(record["media_type"])
        blocks.append(
            {
                "type": "media" if _MEDIA_TYPE.match(media_type) else "file",
                "attachment_id": record["attachment_id"],
                "filename": record["filename"],
                "media_type": media_type,
            }
        )
    return blocks


def _select_session(
    instance: ServerInstance, request: ChatRequest, report: _Report
) -> CommandResult | None:
    """Record the selected Session and any confirmed override changes before submitting."""
    if request.continue_latest:
        latest = latest_conversation(instance, request.agent)
        if isinstance(latest, CommandResult):
            return latest
        report.session_id = latest
    if report.session_id is None or not request.overrides:
        return None
    payload = _rpc_call(
        instance,
        "session.set_agent_overrides",
        {
            "agent_id": request.agent,
            "session_id": report.session_id,
            "agent_overrides": dict(request.overrides),
        },
    )
    if not payload.ok:
        return payload.to_command_result()
    report.agent_overrides = _object_or_none(payload.data.get("agent_overrides"))
    return None


def latest_conversation(instance: ServerInstance, agent: str) -> str | None | CommandResult:
    """The Agent's most recently active personal chat, selected by Sessions before paging.

    ``None`` when it has none; a failed lookup as its result.
    """
    payload = _rpc_call(
        instance,
        "session.list",
        {
            "agent_id": agent,
            "limit": 1,
            "include_subagents": False,
            "include_memory_reflections": False,
            "include_skill_reflections": False,
            "include_cron": False,
            "include_channels": False,
        },
    )
    if not payload.ok:
        return payload.to_command_result()
    sessions = payload.data.get("sessions")
    if not isinstance(sessions, list):
        return CommandResult(
            ok=False, message="RPC result missing sessions list", instance=instance
        )
    if not sessions:
        return None
    first = sessions[0]
    session_id = first.get("id") if isinstance(first, dict) else None
    if not isinstance(session_id, str) or not session_id:
        return CommandResult(
            ok=False, message="session.list returned a Session without id", instance=instance
        )
    return session_id


@dataclass
class _Report:
    """Facts every outcome shares; rendered as the ``--json`` object."""

    agent: str
    # ``None`` when a command ran without creating the new Session.
    session_id: str | None
    agent_overrides: JsonObject | None
    # ``None`` when the server did not say (a queued message or a command).
    ephemeral: bool | None = None
    attachments: list[JsonObject] = field(default_factory=list)
    ignored_ephemeral: bool = False
    input_id: str | None = None

    def failure_result(
        self, request: ChatRequest, result: CommandResult, *, unknown: bool = False
    ) -> CommandResult:
        """Keep confirmed side effects and submission uncertainty in both output modes."""
        lines = [result.message]
        if self.agent_overrides:
            saved = ", ".join(
                f"{key}={inline_text(value)}" for key, value in self.agent_overrides.items()
            )
            lines.append(
                f"Session {inline_text(self.session_id)} keeps the saved overrides: {saved}."
            )
        if unknown:
            lines.append(
                "Message acceptance is unknown. Running vbot chat again submits a new input."
            )
            if self.input_id:
                lines.append(f"Input id: {inline_text(self.input_id)}")
        if request.json_output:
            _print_json(
                self.json_object(status="unknown" if unknown else "failed", error="\n".join(lines))
            )
        return replace(result, message="\n".join(lines))

    def json_object(self, **fields: Any) -> JsonObject:
        report: JsonObject = {
            "agent_id": self.agent,
            "session_id": self.session_id,
            "ephemeral": self.ephemeral,
            "attachments": self.attachments,
            "run_id": None,
            "status": None,
            "model": None,
            "message": "",
            "tool_calls": [],
            "usage": None,
            "duration_ms": None,
            "error": None,
            "agent_overrides": self.agent_overrides,
            "queue_item": None,
            "command": None,
            "input_id": self.input_id,
        }
        report.update(fields)
        return report


def _print_json(report: JsonObject) -> None:
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True), flush=True)


def _accepted_receipt(
    instance: ServerInstance, request: ChatRequest, report: _Report, data: Mapping[str, Any]
) -> CommandResult:
    """Reconcile a durable acceptance whose live Run response is no longer retained."""
    report.session_id = _text(data.get("session_id"))
    if report.session_id is None:
        error = (
            "The accepted message receipt names no Session; "
            "inspect this server before sending again."
        )
        if request.json_output:
            _print_json(report.json_object(status="accepted", error=error))
        return CommandResult(ok=False, message=error, instance=instance)
    report.agent = _text(data.get("agent_id")) or request.agent
    params = {"agent_id": report.agent, "session_id": report.session_id}
    available = data.get("session_available") is not False
    reads = (
        {
            "history": _rpc_call(
                instance, "chat.timeline", {**params, "limit": 20, "child_limit": 60}
            ),
            "queue": _rpc_call(instance, "chat.queue_list", params),
        }
        if available
        else {}
    )
    run_id = _text(data.get("run_id"))
    if run_id and available:
        reads["result"] = _rpc_call(instance, "chat.run_result", {**params, "run_id": run_id})
    result = reads.get("result")
    if result and result.ok and is_silent_answer(result.data.get("content")):
        result.data = {**result.data, "content": ""}
    message = _text(result.data.get("content")) if result and result.ok else None
    truncated = bool(result and result.ok and result.data.get("truncated"))
    errors = [f"{name}: {payload.message}" for name, payload in reads.items() if not payload.ok]
    next_command = None
    transcript = None
    if available and run_id:
        canonical = replace(request, agent=report.agent)
        if truncated:
            transcript = _transcript_command(instance, canonical, report.session_id, run_id)
        next_command = (
            _wait_command(instance, canonical, report.session_id, run_id)
            if request.wait_seconds is not None
            else transcript
        )
    if request.json_output:
        _print_json(
            report.json_object(
                status="accepted",
                run_id=run_id,
                input_state=data.get("input_state"),
                **({"next_command": next_command} if next_command else {}),
                session_available=available,
                message=message or "",
                error="\n".join(errors) or None,
                truncated=truncated,
                reconciliation={
                    name: dict(payload.data) for name, payload in reads.items() if payload.ok
                },
            )
        )
    elif message:
        print(message, flush=True)
    lines = [
        f"Message {report.input_id} was already accepted in Session {report.session_id}; "
        "the earlier submission was not repeated."
    ]
    if state := _text(data.get("input_state")):
        lines.append(f"Recorded input state: {inline_text(state)}.")
    if not available:
        lines.append("Its Session is no longer available.")
    failed = next((payload for payload in reads.values() if not payload.ok), None)
    if failed is not None:
        lines.append("Message acceptance is confirmed. Some inspection requests failed:")
        lines.extend(errors)
    if transcript:
        notice = f"Note: the recovered answer shows its last 6000 characters.\nNext: {transcript}"
        lines.append(notice)
        if failed is None and not request.json_output and output_mode.get() == "plain":
            print(notice, file=sys.stderr, flush=True)
    elif next_command:
        lines.append(f"Next: {next_command}")
    elif available:
        status_command = _chat_command(
            instance, report.agent, report.session_id, "--command", "/status"
        )
        lines.append(f"Next: {status_command}")
    return CommandResult(
        ok=failed is None,
        message="\n".join(lines),
        instance=instance,
        failure=failed.failure if failed else None,
    )


def _queued(
    instance: ServerInstance, request: ChatRequest, report: _Report, item: Any
) -> CommandResult:
    item = item if isinstance(item, dict) else {}
    item_id = item.get("id") if isinstance(item.get("id"), str) else "?"
    if request.json_output:
        _print_json(report.json_object(status="queued", queue_item=item))
    return CommandResult(
        ok=False,
        message=(
            f"Session {report.session_id} is busy with another Run. The message is queued "
            f"as {item_id} and starts when that Run ends; vbot chat does not wait for it. "
            "Sending it again queues a second copy."
        ),
        instance=instance,
    )


def _command_handled(
    instance: ServerInstance, request: ChatRequest, report: _Report, data: Mapping[str, Any]
) -> CommandResult:
    reply = _text(data.get("reply")) or ""
    facts = _object_or_none(data.get("data")) or {}
    if request.json_output:
        _print_json(report.json_object(status="command", message=reply, command=facts))
    elif reply:
        print(reply, flush=True)
    command = _text(facts.get("command")) or "command"
    # A command can move the conversation, for example to another Session.
    agent = _text(facts.get("agent_id")) or request.agent
    session_id = _text(facts.get("session_id")) or report.session_id
    navigation = _object_or_none(facts.get("navigation")) or {}
    if report.session_id is None:
        lines = [f"{command} handled without a Session (Agent {request.agent})"]
    else:
        lines = [f"{command} handled in Session {report.session_id} (Agent {request.agent})"]
    if navigation.get("kind") == "new_session":
        lines.append(_continue_line(instance, _text(navigation.get("agent_id")) or agent, None))
    elif session_id is not None:
        lines.append(_continue_line(instance, agent, session_id))
    return CommandResult(ok=True, message="\n".join(lines), instance=instance)


def _run_outcome(
    instance: ServerInstance,
    request: ChatRequest,
    report: _Report,
    session_id: str,
    run_id: str,
    timeline: _RunTimeline,
    lost: str | None,
) -> CommandResult:
    if lost is not None:
        timeline.finish_text()
    terminal = timeline.terminal or {}
    status = timeline.status if lost is None else "unknown"
    error = _run_error(timeline) if status in {"failed", "interrupted"} else lost
    request_model = timeline.request_model
    distinct_request = request_model and request_model != timeline.model and status != "completed"
    next_command = (
        _wait_command(instance, request, session_id, run_id) if lost is not None else None
    )
    if request.json_output:
        _print_json(
            report.json_object(
                **({"next_command": next_command} if next_command else {}),
                run_id=run_id,
                status=status,
                model=timeline.model,
                **({"request_model": request_model} if distinct_request else {}),
                message=timeline.message,
                tool_calls=list(timeline.tool_calls.values()),
                **({"events_truncated": True} if timeline.events_truncated else {}),
                usage=timeline.usage or None,
                duration_ms=_duration_ms(terminal),
                error=error,
            )
        )
    elif not timeline.stream_text and timeline.message:
        print(timeline.message, flush=True)

    model = inline_text(timeline.model or "unknown")
    attribution = (
        f"request Model {inline_text(request_model)}, output Model {model}"
        if distinct_request
        else f"Model {model}"
    )
    kind = "Ephemeral Session" if report.ephemeral else "Session"
    where = f"in {kind} {session_id} (Agent {request.agent}, {attribution})"
    if lost is not None:
        return CommandResult(
            ok=False,
            message=(
                f"lost the event stream of Run {run_id} {where}: {lost}.\nNext: {next_command}"
            ),
            instance=instance,
        )
    if status == "completed":
        lines = [f"completed {where}"]
        if report.ignored_ephemeral:
            lines.append(
                f"Note: Session {session_id} is not ephemeral; --ephemeral applies only "
                "to a new Session"
            )
        if report.ephemeral:
            lines.append(
                "It is not listed and never becomes the current Session; it is deleted "
                f"permanently {_EPHEMERAL_HOURS} hours after its last message"
            )
        if report.agent_overrides:
            saved = ", ".join(f"{key}={value}" for key, value in report.agent_overrides.items())
            lines.append(f"Session overrides: {saved} (kept for later messages in this Session)")
        lines.append(_continue_line(instance, request.agent, session_id))
        return CommandResult(ok=True, message="\n".join(lines), instance=instance)
    if status == "cancelled":
        detail = f"Run {run_id} was cancelled {where}"
    elif status == "interrupted":
        cause = terminal.get("cause")
        detail = f"Run {run_id} was interrupted ({cause}) {where}: {error}"
    else:
        detail = f"Run {run_id} ended {status} {where}: {error}"
    return CommandResult(ok=False, message=detail, instance=instance)


def _run_error(timeline: _RunTimeline) -> str:
    terminal = timeline.terminal or {}
    error = terminal.get("error")
    if isinstance(error, str) and error:
        return error
    return timeline.error_text or "no error details were reported"


def _duration_ms(terminal: JsonObject) -> int | None:
    timing = terminal.get("timing")
    duration = timing.get("duration_ms") if isinstance(timing, dict) else None
    return duration if isinstance(duration, int) and not isinstance(duration, bool) else None


def _transcript_command(
    instance: ServerInstance, request: ChatRequest, session_id: str, run_id: str
) -> str:
    return format_command(
        (
            "vbot",
            "session",
            "show",
            session_id,
            "--agent",
            request.agent,
            "--run",
            run_id,
            *target_options(instance),
            *(("--json",) if request.json_output else ()),
        )
    )


def _wait_command(
    instance: ServerInstance, request: ChatRequest, session_id: str, run_id: str
) -> str:
    seconds = request.wait_seconds
    return format_command(
        (
            "vbot",
            "session",
            "wait",
            session_id,
            "--agent",
            request.agent,
            "--run",
            run_id,
            *(("--wait", str(seconds)) if seconds is not None else ()),
            *target_options(instance),
            *(("--json",) if request.json_output else ()),
        )
    )


def _continue_line(instance: ServerInstance, agent: str, session_id: str | None) -> str:
    return f"Continue: {_chat_command(instance, agent, session_id)} <message>"


def _chat_command(instance: ServerInstance, agent: str, session_id: str | None, *tail: str) -> str:
    agent_option = () if agent == DEFAULT_CHAT_AGENT else ("--agent", agent)
    session_option = ("--session", session_id) if session_id is not None else ()
    return format_command(
        ("vbot", "chat", *session_option, *agent_option, *target_options(instance), *tail)
    )


def _cancel_after_interrupt(instance: ServerInstance, run_id: str, timeline: _RunTimeline) -> None:
    """Ctrl-C stops the Run too, not only the local reporting."""
    timeline.finish_text()
    payload = _rpc_call(instance, "chat.cancel", {"run_id": run_id, "reason": "user"})
    if payload.ok:
        note = f"chat: requested cancellation of Run {run_id}"
    else:
        reason = payload.message.splitlines()[0] if payload.message else "no details"
        note = f"chat: could not cancel Run {run_id}: {reason}"
    print(status_line("warning", note, stream=sys.stderr), file=sys.stderr, flush=True)


class _WaitExpiredError(Exception):
    """The caller's local wait expired after the server identified the Run."""


def _follow(
    instance: ServerInstance,
    run_id: str,
    sse_path: str,
    timeline: _RunTimeline,
    deadline: float | None = None,
) -> str | None:
    """Apply streamed events until the terminal one; return why the stream was lost."""
    stalled = 0
    while True:
        before = timeline.last_sequence
        try:
            # Validate the returned path even when the caller only requests a snapshot.
            events = stream_run_events(
                instance, sse_path, run_id=run_id, after_sequence=before, deadline=deadline
            )
            if deadline is not None and monotonic() >= deadline:
                raise _WaitExpiredError
            with closing(_in_background(events, deadline)) as received:
                for event in received:
                    if timeline.apply(event):
                        return None
            problem = "the stream closed before the Run finished"
        except RunEventStreamError as error:
            if error.status_code == 404:
                return "the server no longer holds this Run"
            problem = str(error)
        stalled = 0 if timeline.last_sequence > before else stalled + 1
        if stalled >= _RECONNECT_LIMIT:
            return problem


def _in_background(
    events: Iterator[JsonObject], deadline: float | None = None
) -> Generator[JsonObject]:
    """Iterate ``events`` on a worker thread while this thread waits in short polls.

    A blocking socket read does not see Ctrl-C on Windows until data arrives;
    the polling thread does. What the worker raises is raised here.
    """
    handoff: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=_EVENT_HANDOFF_LIMIT)

    def pump() -> None:
        try:
            for item in events:
                handoff.put(("item", item))
            handoff.put(("end", None))
        except queue.ShutDown:
            return
        except BaseException as error:  # noqa: BLE001 - re-raised by the consumer
            with suppress(queue.ShutDown):
                handoff.put(("error", error))
        finally:
            close = getattr(events, "close", None)
            if callable(close):
                close()

    threading.Thread(target=pump, name="vbot-chat-events", daemon=True).start()
    try:
        while True:
            try:
                timeout = _POLL_SECONDS
                if deadline is not None:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise _WaitExpiredError
                    timeout = min(timeout, remaining)
                kind, value = handoff.get(timeout=timeout)
            except queue.Empty:
                continue
            if kind == "item":
                yield value
            elif kind == "end":
                return
            else:
                raise value
    finally:
        handoff.shutdown(immediate=True)


class _RunTimeline:
    """Fold one Run's events into its outcome, printing text and progress as they arrive."""

    def __init__(self, *, stream_text: bool, show_progress: bool) -> None:
        self.stream_text = stream_text
        self.show_progress = show_progress
        self.last_sequence = 0
        self.events_truncated = False
        self.answer_missing = False
        self.terminal: JsonObject | None = None
        self.status: str | None = None
        self.message = ""
        self.tool_calls: dict[tuple[str | None, str | int], JsonObject] = {}
        self.usage: dict[str, int] = {}
        self.error_text: str | None = None
        self._answer_model: str | None = None
        self.request_model: str | None = None
        # Compare only the current attempt's visible deltas with its confirmed text.
        self._step_deltas: list[str] = []
        self._step_gap = False
        self._pending_text = ""
        self._line_open = False

    @property
    def finished(self) -> bool:
        return self.terminal is not None

    @property
    def model(self) -> str | None:
        return self._answer_model or self.request_model

    def apply(self, event: JsonObject) -> bool:
        """Apply one event once; return whether the Run has ended."""
        sequence = event.get("sequence")
        if isinstance(sequence, int) and not isinstance(sequence, bool):
            if sequence <= self.last_sequence:
                return self.finished
            if sequence > self.last_sequence + 1:
                self.events_truncated = True
                self.answer_missing = True
                self._step_gap = True
            self.last_sequence = sequence
        kind = event.get("type")
        payload = event.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        if kind == ASSISTANT_OUTPUT_DELTA_EVENT:
            text = payload.get("content_delta")
            if isinstance(text, str) and text and self.stream_text:
                if not self._step_deltas:
                    self._pending_text += text
                    if SILENT_ANSWER.startswith(self._pending_text.strip()):
                        return self.finished
                    text, self._pending_text = self._pending_text, ""
                self._step_deltas.append(text)
                self._write(text)
        elif kind == ASSISTANT_OUTPUT_EVENT:
            self.apply_answer(payload.get("message"))
        elif kind == STREAM_ATTEMPT_RESTARTED_EVENT:
            if self._step_deltas:
                self._progress(
                    "warning", "The Model restarted its response; the partial text above is void"
                )
            self._reset_step()
        elif kind == TOOL_CALL_STARTED_EVENT:
            self._tool_call_started(payload)
        elif kind == TOOL_CALL_RESULT_EVENT:
            self._tool_call_result(payload)
        elif kind == PROVIDER_REQUEST_STATUS_EVENT:
            self._request_status(payload)
        elif kind == MODEL_FALLBACK_ACTIVATED_EVENT:
            to_model = payload.get("to_model")
            if isinstance(to_model, str) and to_model:
                self.request_model = to_model
            self._progress(
                "warning",
                f"Model {payload.get('from_model')} unavailable; continuing with {to_model}",
            )
        elif kind == MODEL_STEP_USAGE_EVENT:
            usage = payload.get("usage")
            if isinstance(usage, dict):
                for name in _USAGE_FIELDS:
                    value = usage.get(name)
                    if isinstance(value, int) and not isinstance(value, bool):
                        self.usage[name] = self.usage.get(name, 0) + value
        elif kind == ERROR_MESSAGE_PERSISTED_EVENT:
            message = payload.get("message")
            text = _message_text(message.get("content")) if isinstance(message, dict) else ""
            self.error_text = text or self.error_text
        elif kind == COMPACTION_STARTED_EVENT:
            self._progress("info", "Compacting the Session context")
        elif kind in TERMINAL_EVENT_TYPES:
            totals = payload.get("run_usage")
            if isinstance(totals, dict):
                self.usage.update(
                    {
                        name: value
                        for name in _USAGE_FIELDS
                        if isinstance(value := totals.get(name), int)
                        and not isinstance(value, bool)
                    }
                )
            self.terminal = payload
            status = payload.get("status")
            self.status = status if isinstance(status, str) else str(kind).removeprefix("run_")
            self.finish_text()
        return self.finished

    def finish_text(self) -> None:
        """Preserve an unfinished ordinary prefix when following this Run ends."""
        if self._pending_text and not is_silent_answer(self._pending_text):
            self._write(self._pending_text)
        self._pending_text = ""
        self.end_text_line()

    def end_text_line(self) -> None:
        """Finish a partly written line of streamed text."""
        if self._line_open:
            self._write("\n")

    def apply_answer(self, message: Any, *, final: bool = False) -> None:
        if isinstance(message, dict):
            model = message.get("model")
            if isinstance(model, str) and model:
                self._answer_model = model
            text = _message_text(message.get("content"))
            if is_silent_answer(text) or (final and not text):
                self.answer_missing = False
                self.message = ""
            elif text:
                self.answer_missing = False
                repeated = final and text == self.message
                self.message = text
                if self.stream_text and not self._step_deltas and not repeated:
                    self._write(text)
                elif self._step_gap and self._step_deltas and "".join(self._step_deltas) != text:
                    self.end_text_line()
                    self._write("Confirmed answer after missing Run events:\n")
                    self._write(text)
        self._reset_step()
        self.end_text_line()

    def _reset_step(self) -> None:
        self._step_deltas.clear()
        self._step_gap = False
        self._pending_text = ""

    def _tool_call_started(self, payload: JsonObject) -> None:
        entry = self._tool_entry(payload)
        summary = _argument_summary(entry["arguments"], payload.get("display"))
        name = entry["name"]
        self._progress("info", f"Tool {name}: {summary}" if summary else f"Tool {name}")

    def _tool_call_result(self, payload: JsonObject) -> None:
        entry = self._tool_entry(payload)
        result = payload.get("result")
        result = result if isinstance(result, dict) else {}
        if result.get("ok") is True:
            entry["is_error"] = False
            entry["error"] = None
            entry["result_preview"] = _preview(result.get("data"))
            return
        error = result.get("error")
        if not isinstance(error, dict):
            error = {"code": payload.get("error_code"), "message": "no error details"}
        entry["is_error"] = True
        entry["error"] = error
        self._progress(
            "warning", f"Tool {entry['name']} failed: {error.get('code')}: {error.get('message')}"
        )

    def _tool_entry(self, payload: JsonObject) -> JsonObject:
        call = payload.get("tool_call")
        call = call if isinstance(call, dict) else {}
        call_id = call.get("id")
        # A Provider may reuse an id in a later Model step of the same Run.
        key = (_text(payload.get("assistant_message_id")), _text(call_id) or len(self.tool_calls))
        name = call.get("name")
        return self.tool_calls.setdefault(
            key,
            {
                "id": call_id if isinstance(call_id, str) else None,
                "name": name if isinstance(name, str) else "?",
                "arguments": _object_or_none(call.get("arguments")) or {},
                "is_error": False,
                "error": None,
                "result_preview": None,
            },
        )

    def _request_status(self, payload: JsonObject) -> None:
        model = payload.get("model")
        if isinstance(model, str) and model:
            self.request_model = model
        if payload.get("state") != "retrying":
            return
        details = []
        error_kind = payload.get("error_kind")
        if isinstance(error_kind, str) and error_kind:
            details.append(error_kind)
        attempt, limit = payload.get("attempt"), payload.get("max_attempts")
        if isinstance(attempt, int) and isinstance(limit, int):
            details.append(f"attempt {attempt}/{limit}")
        delay = payload.get("delay_seconds")
        if isinstance(delay, (int, float)) and not isinstance(delay, bool):
            details.append(f"in {delay:g}s")
        suffix = f" ({', '.join(details)})" if details else ""
        current = self.request_model or self._answer_model or "the Model"
        self._progress("warning", f"Model request of {current} retrying{suffix}")

    def _write(self, text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()
        self._line_open = not text.endswith("\n")

    def _progress(self, status: Status, message: str) -> None:
        if not self.show_progress:
            return
        self.end_text_line()
        print(
            status_line(status, _one_line(message, _PROGRESS_CHARACTERS), stream=sys.stderr),
            file=sys.stderr,
            flush=True,
        )


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )
    return ""


def _argument_summary(arguments: JsonObject, display: Any) -> str:
    """The Tool's own display summary, else its visible arguments as compact JSON."""
    display = display if isinstance(display, dict) else {}
    summary = display.get("summary")
    if isinstance(summary, str) and summary.strip():
        return summary.strip()
    hidden = display.get("hidden_argument_keys")
    hidden_keys = set(hidden) if isinstance(hidden, list) else set()
    visible = {key: value for key, value in arguments.items() if key not in hidden_keys}
    return (_preview(visible) or "") if visible else ""


def _preview(value: Any) -> str | None:
    if value is None:
        return None
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return _one_line(text, _PREVIEW_CHARACTERS)


def _one_line(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _object_or_none(value: Any) -> JsonObject | None:
    return dict(value) if isinstance(value, dict) and value else None


def _is_terminal(stream: TextIO | None) -> bool:
    isatty = getattr(stream, "isatty", None)
    return bool(callable(isatty) and isatty())

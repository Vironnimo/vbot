"""``vbot chat``: send one message to an Agent Session and follow its Run to the end.

The command talks to the server only through RPC (``session.*``, ``chat.stream``,
``chat.cancel``), the attachment upload the WebUI uses, and the Run's SSE stream.
A message for a new Session is sent with ``new_session``, so the server creates
the Session only for a message it accepts. It writes the answer to stdout itself,
because streamed text cannot wait for the end of the Run; the outcome line and
recovery guidance stay with the shared CLI output owner.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from contextlib import closing
from dataclasses import replace
from time import monotonic
from typing import Any

from cli._chat_events import _in_background, _is_terminal, _RunTimeline, _WaitExpiredError
from cli._chat_submission import ChatRequest as ChatRequest
from cli._chat_submission import JsonObject as JsonObject
from cli._chat_submission import _object_or_none, _print_json, _Report, _submit, _text
from cli._chat_submission import latest_conversation as latest_conversation
from cli._parser_agents import DEFAULT_CHAT_AGENT
from cli._progress import status_line
from cli._recovery import format_command, target_options
from cli.formatting import inline_text, output_mode
from cli.rpc_client import RpcPayload, RunEventStreamError, stream_run_events
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance
from core.runs import (
    is_silent_answer,
)
from core.sessions import EPHEMERAL_SESSION_LIFETIME

# Reconnects in a row that deliver no new event before the stream counts as lost.
_RECONNECT_LIMIT = 3


_EPHEMERAL_HOURS = int(EPHEMERAL_SESSION_LIFETIME.total_seconds() // 3600)


def chat(instance: ServerInstance, request: ChatRequest) -> CommandResult:
    """Select the Session (or a new one), send the message and report the Run's outcome.

    The answer (or JSON report) is written to stdout here; the returned result
    carries the outcome sentence for stderr and any RPC failure evidence.
    Attachments are uploaded first, so a file that cannot be sent changes nothing.
    """
    report = _Report(request.agent, request.session_id, None, ephemeral=None)
    data = _submit(instance, request, report)
    if isinstance(data, CommandResult):
        return data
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
                report.json_object(
                    status="pending",
                    run_id=run_id,
                    next_command=next_command,
                    **timeline.observed(),
                )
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
    finally:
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
                **timeline.observed(),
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
                **timeline.observed(),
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
    where = (
        f"in {kind} {inline_text(session_id)} (Agent {inline_text(request.agent)}, {attribution})"
    )
    shown_run = inline_text(run_id)
    if lost is not None:
        return CommandResult(
            ok=False,
            message=(
                f"lost the event stream of Run {shown_run} {where}: {inline_text(lost)}.\n"
                f"Next: {next_command}"
            ),
            instance=instance,
        )
    if status == "completed":
        lines = [f"completed {where}"]
        if report.ignored_ephemeral:
            lines.append(
                f"Note: Session {inline_text(session_id)} is not ephemeral; "
                "--ephemeral applies only to a new Session"
            )
        if report.ephemeral:
            lines.append(
                "It is not listed and never becomes the current Session; it is deleted "
                f"permanently {_EPHEMERAL_HOURS} hours after its last message"
            )
        if report.agent_overrides:
            saved = ", ".join(
                f"{key}={inline_text(value)}" for key, value in report.agent_overrides.items()
            )
            lines.append(f"Session overrides: {saved} (kept for later messages in this Session)")
        lines.append(_continue_line(instance, request.agent, session_id))
        return CommandResult(ok=True, message="\n".join(lines), instance=instance)
    if status == "cancelled":
        detail = f"Run {shown_run} was cancelled {where}"
    elif status == "interrupted":
        cause = inline_text(terminal.get("cause"))
        detail = f"Run {shown_run} was interrupted ({cause}) {where}: {inline_text(error)}"
    else:
        detail = f"Run {shown_run} ended {inline_text(status)} {where}: {inline_text(error)}"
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

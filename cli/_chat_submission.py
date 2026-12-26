"""Prepare one chat input and preserve confirmed side effects across submission and retry."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from cli._input import _read_stdin_utf8, _read_text_file, stdin_is_terminal
from cli.formatting import inline_text
from cli.rpc_client import rpc_call as _rpc_call
from cli.rpc_client import upload_attachment
from cli.server_management import CommandResult, ServerInstance
from core.utils.ids import new_id

JsonObject = dict[str, Any]


# Attachments of these types are media blocks (the Model sees or hears them);
# every other file is a file block, as in the WebUI composer.
_MEDIA_TYPE = re.compile(r"^(image|audio|video)/", re.IGNORECASE)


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


def _submit(
    instance: ServerInstance, request: ChatRequest, report: _Report
) -> Mapping[str, Any] | CommandResult:
    """Return the accepted response or a failure with all known submission facts."""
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
    return data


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


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _object_or_none(value: Any) -> JsonObject | None:
    return dict(value) if isinstance(value, dict) and value else None

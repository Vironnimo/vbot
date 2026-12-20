"""Coordination with other Sessions through the canonical Chat owners."""

from __future__ import annotations

import hashlib
import json
from functools import cache
from typing import TYPE_CHECKING, Any

from core.chat.errors import ChatError
from core.chat.session_peers import SessionPeerError, SessionPeers
from core.runs import RunError
from core.sessions.errors import SessionPageTooLargeError
from core.tools._programmatic_results import MAX_RESPONSE_BYTES, result_too_large
from core.tools.arguments import optional_int, optional_string, required_string
from core.tools.call_syntax import SpellingAliases, is_placeholder, normalize_call_arguments
from core.tools.contracts import ToolContract, ToolContractError, compile_tool_contract
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolDisplayPart,
    ToolRegistry,
    display_results,
    display_text,
    tool_failure,
    tool_success,
)

if TYPE_CHECKING:
    from core.chat import ChatLoop

PEER_SESSION_TOOL_NAME = "peer_session"
PEER_SESSION_TOOL_DESCRIPTION = (
    "Find, read and message other independent Sessions, yours or other Agents', "
    "such as one working on a related task; Sub-Agents and scheduled jobs are not among them. "
    "A message is visible to the user and wakes an idle recipient, "
    "and the recipient's final answer comes back to you."
)
PEER_SESSION_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": ["list", "read", "send", "wait"],
            "description": (
                "read shows the task and recent conversation. send reaches a busy recipient "
                "at its next step. wait returns on new conversation, completion, "
                "or input waiting for your Session."
            ),
        },
        "id": {
            "type": "string",
            "description": (
                "Session reference from list or a received message. "
                "Required for read, send and wait."
            ),
        },
        "content": {"type": "string", "description": "Required for send."},
        "cursor": {
            "type": "string",
            "description": (
                "For list or read, omit for the first page or pass next_cursor for another. "
                "For wait, pass cursor from this Session's list entry, read, send or wait result. "
                "Omit for changes from now."
            ),
        },
        "project": {
            "type": "string",
            "description": (
                "For list, a project from list results to show only Sessions working in it. "
                "Omit for all Sessions."
            ),
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "description": "For list or read, up to 20. Omit for 15 Sessions or 8 messages.",
        },
        "timeout": {
            "type": "integer",
            "minimum": 0,
            "default": 60,
            "description": (
                "For wait, in seconds (up to 60). Use 0 to check immediately. Omit for 60 seconds."
            ),
        },
    },
    "required": ["action"],
}
_FIELDS = SpellingAliases(
    {
        "action": ("operation",),
        "id": ("session_id", "thread_id", "target", "recipient"),
        "content": ("message", "text", "prompt"),
        "cursor": ("after_cursor", "next_cursor", "older_cursor"),
        "timeout": ("timeout_seconds",),
        "limit": ("max_results",),
        "project": ("project_id", "working_project"),
    }
)


@cache
def _contract() -> ToolContract:
    return compile_tool_contract(
        name=PEER_SESSION_TOOL_NAME,
        input_schema=PEER_SESSION_TOOL_PARAMETERS,
        require_closed_input=False,
    )


def _normalize(arguments: Any) -> Any:
    normalized = normalize_call_arguments(
        _contract(),
        arguments,
        enum_fields=("action",),
        field_aliases=_FIELDS,
        placeholder_as_omitted=("id", "cursor", "limit", "timeout"),
        empty_as_omitted=("project",),
        wrapping_fields=("arguments", "parameters"),
    )
    if isinstance(normalized, dict):
        action = normalized.get("action")
        if isinstance(action, str):
            unused = {
                "list": ("id", "content", "timeout"),
                "read": ("content", "timeout", "project"),
                "send": ("cursor", "limit", "timeout", "project"),
                "wait": ("content", "limit", "project"),
            }
            for field in unused.get(action, ()):
                normalized.pop(field, None)
        for field in ("cursor", "limit", "timeout"):
            if is_placeholder(normalized.get(field)):
                normalized.pop(field, None)
        for key in ("agent", "agent_id"):
            if key not in normalized:
                continue
            raw = normalized[key]
            if is_placeholder(raw) or (isinstance(raw, str) and raw.strip().lower() == "all"):
                normalized.pop(key)
                continue
            if action == "list":
                raise ToolContractError(
                    f"list does not filter by Agent. Call list without {key} "
                    "(or with project) and pick the Agent from the returned agent_id values."
                )
            if action in {"read", "send", "wait"} and not normalized.get("id"):
                state = "Nothing was sent. " if action == "send" else ""
                raise ToolContractError(
                    f"{state}{key} is not a Session reference. "
                    "Use list to find the Agent's Session and pass its id."
                )
    return normalized


def register_peer_session_tool(registry: ToolRegistry, peers: SessionPeers, chat: ChatLoop) -> None:
    async def handle(context: ToolContext, arguments: JsonObject) -> JsonObject:
        action = required_string(arguments.get("action"), field_name="action")
        full_text_bytes = MAX_RESPONSE_BYTES if context.programmatic else None
        try:
            if action == "list":
                limit, note = _limit(arguments, 15)
                data = await peers.list(
                    context,
                    cursor=optional_string(arguments.get("cursor"), field_name="cursor"),
                    limit=limit,
                    full_text_bytes=full_text_bytes,
                    project=optional_string(arguments.get("project"), field_name="project") or None,
                )
                _append_note(data, note)
            else:
                target = optional_string(arguments.get("id"), field_name="id")
                if not target:
                    state = "Nothing was sent. " if action == "send" else ""
                    raise ToolContractError(
                        f"{state}For {action}, pass the Session id from list or a received message."
                    )
                if action == "send":
                    content = arguments.get("content")
                    if not isinstance(content, str) or not content.strip():
                        raise ToolContractError(
                            "Nothing was sent. For send, put the message text in content."
                        )
                    data = await _send(context, peers, chat, target, content)
                elif action == "read":
                    limit, note = _limit(arguments, 8)
                    data = await peers.read(
                        context,
                        target,
                        cursor=optional_string(arguments.get("cursor"), field_name="cursor"),
                        limit=limit,
                        full_text_bytes=full_text_bytes,
                    )
                    _append_note(data, note)
                    if data.get("task", {}).get("truncated") or any(
                        message.get("truncated") for message in data["messages"]
                    ):
                        _append_note(
                            data,
                            "Messages marked truncated show only their beginning. "
                            "If you need the missing passage, ask for it with send.",
                        )
                elif action == "wait":
                    timeout, note = _timeout(arguments)
                    data = await peers.wait(
                        context,
                        target,
                        cursor=optional_string(arguments.get("cursor"), field_name="cursor"),
                        timeout=timeout,
                        full_text_bytes=full_text_bytes,
                    )
                    _append_note(data, note)
                else:
                    raise ToolContractError(
                        f'Unknown action "{action}". Use list, read, send or wait.'
                    )
            return tool_success(data)
        except SessionPageTooLargeError:
            return result_too_large()
        except SessionPeerError as error:
            return tool_failure(error.code, str(error))

    registry.register(
        PEER_SESSION_TOOL_NAME,
        PEER_SESSION_TOOL_DESCRIPTION,
        PEER_SESSION_TOOL_PARAMETERS,
        handle,
        summary="Coordinate with other independent Sessions: list, read or message them.",
        open_input_schema=True,
        argument_normalizer=_normalize,
        result_schema={"type": "object"},
        display=ToolDisplay(
            parts_builder=_parts,
            detail_builder=_details,
            hidden_argument_keys=("id", "cursor", "content"),
        ),
        family="sessions",
    )


def _limit(arguments: JsonObject, default: int) -> tuple[int, str | None]:
    value = optional_int(arguments.get("limit"), field_name="limit", default=default, minimum=1)
    if value > 20:
        return 20, f"limit {value} was capped at 20; pass next_cursor for more."
    return value, None


def _timeout(arguments: JsonObject) -> tuple[int, str | None]:
    value = optional_int(arguments.get("timeout"), field_name="timeout", default=60, minimum=0)
    if value >= 1000 and value % 1000 == 0:
        seconds = value // 1000
        if seconds > 60:
            return (
                60,
                f"timeout {value} was read as milliseconds and capped at 60 seconds.",
            )
        return (
            seconds,
            f"timeout {value} was read as milliseconds ({seconds} seconds); timeout takes seconds.",
        )
    if value > 60:
        return 60, f"timeout {value} was capped at 60 seconds."
    return value, None


def _append_note(data: JsonObject, note: str | None) -> None:
    if not note:
        return
    existing = data.get("note")
    data["note"] = f"{existing} {note}" if isinstance(existing, str) and existing else note


async def _send(
    context: ToolContext, peers: SessionPeers, chat: ChatLoop, target: str, content: str
) -> JsonObject:
    try:
        source = await peers.own(context)
        recipient = await peers.resolve(context, target)
        # Capture before admission: a fast recipient can answer before submit returns.
        baseline = await peers.read(context, target, limit=1)
    except SessionPeerError as error:
        raise SessionPeerError(error.code, f"Nothing was sent. {error}") from error
    if context.is_cancelled():
        raise SessionPeerError("run_cancelled", "Nothing was sent. Your Run was cancelled.")
    # Providers can reuse call ids in later Assistant steps of the same Run.
    identity = json.dumps(
        [
            source.id,
            context.run_id,
            context.iteration_number,
            context.tool_call_index,
            context.tool_call_id,
        ],
        separators=(",", ":"),
    )
    payload = json.dumps([source.id, recipient.id, content], separators=(",", ":"))
    # This is an accepted-input idempotency key, not a new public Message id.
    input_id = "session:" + hashlib.sha256(identity.encode()).hexdigest()
    try:
        submission = await chat.submit_session_message(
            source=source.address,
            source_ref=source.id,
            expected_source_generation_id=source.generation_id,
            target=recipient.address,
            content=content,
            input_id=input_id,
            request_hash=hashlib.sha256(payload.encode()).hexdigest(),
            expected_generation_id=recipient.generation_id,
        )
    except (ChatError, RunError) as error:
        raise SessionPeerError(
            "session_send_failed",
            f"Delivery was not confirmed. {error} Read the recipient Session before sending again.",
        ) from error
    disposition = "queued"
    if submission.run is not None:
        disposition = "started"
    elif submission.queued_item is not None and submission.queued_item.steering:
        disposition = "steered"
    return {
        "id": recipient.id,
        "agent_id": recipient.address.agent_id,
        "title": recipient.title,
        "status": "accepted",
        "delivery": disposition,
        "cursor": baseline["cursor"],
        "content": (
            "Message accepted for delivery. The recipient's final answer arrives as a "
            "message; continue other work, or use wait with this id and cursor."
        ),
    }


def _list_meta(item: JsonObject) -> str | None:
    activity = item.get("activity")
    last_run = item.get("last_run_status")
    if isinstance(activity, str) and activity:
        if (
            activity == "idle"
            and isinstance(last_run, str)
            and last_run
            and last_run != "completed"
        ):
            return f"{activity} · {last_run}"
        return activity
    return last_run if isinstance(last_run, str) and last_run else None


def _parts(arguments: JsonObject) -> list[ToolDisplayPart]:
    action = arguments.get("action")
    return [ToolDisplayPart(action)] if isinstance(action, str) and action else []


def _details(arguments: JsonObject, result: JsonObject | None) -> list[JsonObject]:
    blocks: list[JsonObject] = []
    content = arguments.get("content")
    if arguments.get("action") == "send" and isinstance(content, str) and content.strip():
        blocks.append(display_text("content", text=content))
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, dict):
        return blocks
    if isinstance(data.get("title"), str) and data["title"]:
        blocks.insert(0, display_results([{"title": data["title"], "meta": data.get("agent_id")}]))
    text = data.get("content")
    if isinstance(text, str) and text.strip():
        blocks.append(display_text("results", text=text))
    items = data.get("items")
    if isinstance(items, list):
        blocks.append(
            display_results(
                [
                    {
                        "title": item.get("title") or item.get("agent_id") or "Session",
                        "meta": _list_meta(item),
                        "text": item.get("progress"),
                        "time": item.get("last_active_at"),
                    }
                    for item in items
                    if isinstance(item, dict)
                ]
            )
        )
    messages = data.get("messages")
    if isinstance(messages, list):
        task = data.get("task")
        if isinstance(task, dict) and isinstance(task.get("text"), str) and task["text"].strip():
            blocks.append(display_text("task", text=task["text"]))
        blocks.append(
            display_results(
                [
                    {
                        "title": (
                            "Session"
                            if message.get("sender_kind") == "session"
                            else str(message.get("role") or "Message")
                        ),
                        "text": message.get("text"),
                        "time": message.get("timestamp"),
                    }
                    for message in messages
                    if isinstance(message, dict)
                ]
            )
        )
    return blocks

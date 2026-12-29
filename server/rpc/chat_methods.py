"""Chat submission, Run control and RPC registration."""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from dataclasses import replace
from time import monotonic
from typing import Any

from core.chat import AccessorChatSubmission, ChatLoop, ChatMessage, CommandDispatcher, ReplySurface
from core.chat.content_blocks import ContentBlock
from core.chat.file_mentions import MentionRead
from core.chat.messages import WidgetState
from core.chat.widget_states import widget_state_note
from core.model_tasks.live import live_tool_withdrawn
from core.projects import format_agent_address
from core.runs import Run, RunKind
from core.sessions import (
    SESSION_ID_PATTERN,
    AccessorInputRecord,
    SessionAddress,
    new_session_id,
)
from core.sessions.errors import SessionNotFoundError
from core.subagents import SubAgentStop
from core.tools import builtin_payload_owner
from core.tools.command_manager import (
    COMMAND_RECENT_LINES,
    CommandManager,
    CommandNotFoundError,
    CommandReport,
    CommandStopError,
)
from core.tools.show_widget import SHOW_WIDGET_TOOL_NAME, WIDGET_PAYLOAD_TITLE
from core.utils.ids import new_id
from server.extension_services import is_extension_service_call
from server.rpc._chat_input import (
    _chat_target,
    _execute_chat_command,
    _execute_new_session_chat_command,
    _expand_content_file_mentions,
    _mark_current_session,
    _NewSessionTarget,
    session_is_ephemeral,
)
from server.rpc._chat_queue import (
    _chat_queue_list,
    _chat_queue_remove,
    _chat_queue_steer,
    _chat_queue_update,
    _publish_queue_changed,
)
from server.rpc._chat_reads import (
    _chat_history,
    _chat_reflections,
    _chat_run_result,
    _chat_timeline,
    _chat_timeline_children,
    _chat_tool_call,
    _chat_work,
    _subagent_inspect,
    _subagent_tree,
)
from server.rpc._chat_search import chat_search
from server.rpc._session_execution import (
    check_existing_ssh_selection,
    check_new_ssh_selection,
    checked_ssh_directory,
    is_ssh_operator,
    require_user_managed_session,
)
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_COMMAND_NOT_FOUND,
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_RUN_NOT_FOUND,
    RpcError,
)
from server.rpc.event_bridge import (
    _bridge_queued_item_to_event_bus,
    _bridge_run_to_event_bus,
    publish_session_changed,
)
from server.rpc.payloads import (
    _queued_response,
    _run_response,
)
from server.rpc.validation import (
    CHAT_INPUT_ORIGIN_LIVE_VOICE,
    ChatInputOrigin,
    _chat_reply_surface,
    _optional_chat_input_origin,
    _optional_file_mentions,
    _optional_string,
    _optional_ui_context,
    _optional_widget_states,
    _parse_chat_content,
    _reject_unsupported,
    _required_agent_address,
    _required_session_address,
    _required_string,
    rpc_request_fields,
    service_request_fields,
)

JsonObject = dict[str, Any]


def _check_live_submission() -> None:
    """A call withdrawn while awaiting the Queue lock must not become work."""
    if live_tool_withdrawn():
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "Live voice withdrew this message before admission.",
            data={"reason": "tool_stopped"},
        )


async def _submit_chat(
    state: Any,
    params: JsonObject,
    *,
    method: str,
) -> AccessorChatSubmission | Run | JsonObject:
    """Submit one accessor chat request and return its immediate disposition.

    Commands and queued work already have complete RPC payloads, while a Run
    still needs the caller-specific response treatment: ``chat.send`` waits for
    its final message and ``chat.stream`` returns the SSE location immediately.
    Everything before that presentation split is one submission path so command
    dispatch, file snapshots, queue fallback, and busy-to-idle handling cannot
    drift between the two RPC methods. The target is an existing Session
    (``session_id``) or a new one (``new_session``, see :func:`_chat_target`).
    """

    extension_input = is_extension_service_call()
    fields = service_request_fields(method) if extension_input else rpc_request_fields(method)
    _reject_unsupported(params, fields, method)
    agent_id, project_id = _required_agent_address(params, "agent_id")
    target = _chat_target(params, agent_id, project_id, state=state)
    content = _parse_chat_content(params, "content", allow_quick_chat=is_ssh_operator())
    input_origin = _optional_chat_input_origin(params)
    reply_surface = _chat_reply_surface(params)
    file_mentions, expected_file_root = _optional_file_mentions(params)
    widget_states = _optional_widget_states(params)
    ui_context = _optional_ui_context(params)
    expected_generation = (
        _required_string(params, "expected_generation_id")
        if "expected_generation_id" in params
        else None
    )
    if (
        expected_generation is not None
        and SESSION_ID_PATTERN.fullmatch(expected_generation) is None
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "params.expected_generation_id must be a generation id"
        )
    if expected_generation is not None and isinstance(target, _NewSessionTarget):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "params.expected_generation_id requires an existing Session"
        )
    bound_voice = input_origin == CHAT_INPUT_ORIGIN_LIVE_VOICE and expected_generation is not None
    if "steer" in params and not (
        bound_voice
        and isinstance(params["steer"], bool)
        and isinstance(content, str)
        and not widget_states
        and ui_context is None
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.steer requires a boolean and Live voice text for an exact Session generation.",
        )

    chat_loop: ChatLoop = state.chat_loop
    content_mode = params.get("content_mode")
    if "content_mode" in params and content_mode not in ("message", "command"):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.content_mode must be message or command")
    if input_origin == CHAT_INPUT_ORIGIN_LIVE_VOICE:
        if content_mode == "command":
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "Live voice relays messages as text.")
        content_mode = "message"
    dispatcher: CommandDispatcher = state.command_dispatcher
    prepared_command = dispatcher.prepare(content)
    if content_mode == "message":
        if prepared_command and prepared_command.secret_argument and prepared_command.argument:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "Nothing was sent. This command can contain a Secret value. "
                "Refer to the Secret by name in your message.",
            )
        prepared_command = None
    elif content_mode == "command" and prepared_command is None:
        raise RpcError(
            RPC_ERROR_COMMAND_NOT_FOUND, "No recognized Slash Command. Nothing was sent."
        )
    if extension_input:
        # Integration calls use the same canonical target and content parsing,
        # but cannot become human input or execute a user's Slash Commands.
        if not isinstance(target, SessionAddress) or prepared_command is not None:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "Extension Chat input requires an existing Session and cannot invoke commands",
            )
        try:
            generation = await check_existing_ssh_selection(state, target)
            return await chat_loop.start_run(
                agent_id,
                content,
                expected_session_generation_id=generation,
                session_id=target.session_id,
                project_id=project_id,
                run_kind=RunKind.SYSTEM,
            )
        except Exception as exc:
            raise _map_expected_error(exc) from exc
    # A new Session shows no widget yet. A command takes no widget values; the
    # client keeps them for the next message.
    if widget_states and isinstance(target, _NewSessionTarget):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.widget_states can accompany only a message to an existing Session",
        )
    if ui_context is not None and isinstance(target, _NewSessionTarget):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.ui_context requires an existing app chat")
    input_id = _accessor_input_id(params)
    request_hash = _accessor_request_hash(params)
    # Caller identity comes only from the authenticated RPC task. A generation
    # inferred by an SSH check is not an explicit operator target.
    owned_operator = (
        is_ssh_operator()
        and "input_id" in params
        and expected_generation is not None
        and input_origin != CHAT_INPUT_ORIGIN_LIVE_VOICE
        and ui_context is None
    )
    # An Extension may register a command after this text was accepted as chat.
    # A durable plain-input receipt wins even if the current catalog matches it.
    if "input_id" in params and (
        prepared_command is None or prepared_command.registration_id is not None
    ):
        try:
            previous = await chat_loop.lookup_accessor_input(
                input_id, request_hash=request_hash, owned_operator=owned_operator
            )
            if (
                previous is not None
                and expected_generation is not None
                and (
                    not previous.record.live or previous.record.generation_id != expected_generation
                )
            ):
                raise SessionNotFoundError("The original Session is no longer at this address.")
        except Exception as exc:
            raise _map_expected_error(exc) from exc
        if previous is not None:
            moved = _moved_accessor_receipt(
                previous.record, agent_id, project_id, target.session_id
            )
            if moved is not None:
                return moved
            return previous
    if isinstance(target, _NewSessionTarget):
        try:
            checked_project = await check_new_ssh_selection(
                state, agent_id, project_id, target.working_project_id, target.execution
            )
            target = replace(target, working_project_id=checked_project)
        except Exception as exc:
            raise _map_expected_error(exc) from exc
        if target.ssh_directory is not None:
            target = replace(
                target, ssh_directory=await checked_ssh_directory(target.ssh_directory)
            )
        if prepared_command is not None:
            return await _execute_new_session_chat_command(
                state,
                agent_id,
                prepared_command,
                target,
                project_id=project_id,
                reply_surface=reply_surface,
            )
        return await _start_chat_in_new_session(
            state,
            agent_id,
            project_id,
            content,
            target,
            fresh_input_id="input_id" not in params,
            input_origin=input_origin,
            file_mentions=file_mentions,
            expected_file_root=expected_file_root,
            reply_surface=reply_surface,
            input_id=input_id,
            request_hash=request_hash,
        )
    address = target
    accepting = False

    def before_live_accept() -> None:
        nonlocal accepting
        _check_live_submission()
        accepting = True

    def submission_error(exc: Exception) -> RpcError:
        error = _map_expected_error(exc)
        # A fresh input cannot have a receipt until Chat reaches before_accept.
        # A reused input id or an error during the write can follow acceptance.
        if bound_voice and "input_id" not in params and not accepting:
            error.data = {**(error.data or {}), "accepted": False}
        return error

    try:
        generation = await check_existing_ssh_selection(state, address)
        if expected_generation is None:
            expected_generation = generation
    except Exception as exc:
        raise submission_error(exc) from exc
    if prepared_command is not None:
        await require_user_managed_session(state, address)
        return await _execute_chat_command(
            state,
            address,
            prepared_command,
            reply_surface=reply_surface,
            input_id=input_id,
            request_hash=request_hash,
            expected_generation_id=expected_generation,
        )

    try:
        # Keep the pre-admission reads and the current mark on the expected generation.
        preparation = (
            state.chat_runs.prepare_admission(
                agent_id, project_id=project_id, session_id=address.session_id
            )
            if expected_generation is not None
            else nullcontext()
        )
        async with preparation:
            run_options: JsonObject = {}
            if expected_generation is not None:
                if file_mentions or widget_states:
                    session = await state.runtime.chat_sessions.get_async(address)
                    if session.generation_id != expected_generation:
                        raise SessionNotFoundError(
                            "The original Session is no longer at this address."
                        )
                run_options["expected_generation_id"] = expected_generation
            if ui_context is not None:
                run_options["ui_context"] = ui_context
            if input_origin is not None:
                run_options["input_origin"] = input_origin
            if bound_voice:
                run_options["steering"] = params.get("steer", False)
                run_options["before_accept"] = before_live_accept
            if widget_states and (note := await _widget_state_note(state, address, widget_states)):
                run_options["context_note"] = note
            file_reads: list[MentionRead] = []
            content = await _expand_content_file_mentions(
                state,
                address,
                content,
                file_mentions,
                file_reads=file_reads,
                expected_file_root=expected_file_root,
            )
            submission = await chat_loop.submit_accessor_input(
                agent_id,
                content,
                input_id=input_id,
                request_hash=request_hash,
                file_reads=file_reads,
                fresh_input_id="input_id" not in params,
                owned_operator=owned_operator,
                session_id=address.session_id,
                reply_surface=reply_surface,
                project_id=project_id,
                **run_options,
            )
            moved = _moved_accessor_receipt(
                submission.record, agent_id, project_id, address.session_id
            )
            if moved is not None:
                return moved
            if (
                not bound_voice
                and project_id is None
                and ui_context is None
                and submission.record.owned_chat is None
            ):
                await _mark_current_session(state, address)
    except Exception as exc:
        raise submission_error(exc) from exc
    return submission


def _accessor_input_id(params: JsonObject) -> str:
    if "input_id" not in params:
        return new_id("inp")
    value = _required_string(params, "input_id")
    if len(value) > 128 or any(character.isspace() or ord(character) < 33 for character in value):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.input_id must be a bounded opaque id")
    return value


def _accessor_request_hash(params: JsonObject) -> str:
    original = {key: value for key, value in params.items() if key != "input_id"}
    serialized = json.dumps(original, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("ascii")).hexdigest()


async def _widget_state_note(
    state: Any, address: SessionAddress, entries: list[tuple[str, JsonObject]]
) -> ChatMessage | None:
    """Return the note that hands *entries* to the Agent with the user's message.

    Only widgets the Session's current view shows count: a widget whose Run an
    edit removed is no longer part of the conversation, so its values are
    dropped instead of refusing the message. ``None`` when none is left.
    """
    owner_name = builtin_payload_owner(SHOW_WIDGET_TOOL_NAME)
    widgets: list[WidgetState] = []
    for widget_id, values in entries:
        payload = await state.runtime.chat_sessions.tool_result_payload_async(
            address, widget_id, owner_name=owner_name
        )
        title = payload.get(WIDGET_PAYLOAD_TITLE) if isinstance(payload, dict) else None
        if isinstance(title, str):
            widgets.append(WidgetState(widget_id, title, values))
    return widget_state_note(widgets) if widgets else None


async def _start_chat_in_new_session(
    state: Any,
    agent_id: str,
    project_id: str | None,
    content: str | list[ContentBlock],
    target: _NewSessionTarget,
    *,
    fresh_input_id: bool,
    input_origin: ChatInputOrigin | None,
    file_mentions: list[str],
    expected_file_root: str | None,
    reply_surface: ReplySurface,
    input_id: str,
    request_hash: str,
) -> AccessorChatSubmission | JsonObject:
    """Create the Session of a new conversation with its first Run, or nothing.

    Chat core validates the target before it creates the Session, so a
    rejected message leaves no Session. The new Session becomes an Identity
    Agent's current one, like a message to an existing Session does, unless it
    is an Ephemeral Session.
    """
    # The admission binds these send-time snapshots to the new Session generation.
    file_reads: list[MentionRead] = []
    session_id = target.session_id or (new_session_id() if file_mentions else None)
    if file_mentions:
        assert session_id is not None
        content = await _expand_content_file_mentions(
            state,
            SessionAddress(project_id, agent_id, session_id),
            content,
            file_mentions,
            expected_file_root=expected_file_root,
            new_session_project=target.working_project_id,
            new_session_ssh_directory=target.ssh_directory,
            file_reads=file_reads,
        )
    chat_loop: ChatLoop = state.chat_loop
    try:
        submission = await chat_loop.submit_accessor_input(
            agent_id,
            content,
            input_id=input_id,
            request_hash=request_hash,
            new_session=True,
            fresh_input_id=fresh_input_id,
            file_reads=file_reads,
            session_id=session_id,
            agent_overrides=target.agent_overrides,
            working_project_id=target.working_project_id,
            ephemeral=target.ephemeral,
            fast_mode=target.fast_mode,
            execution=target.execution,
            ssh_directory=target.ssh_directory,
            input_origin=input_origin,
            reply_surface=reply_surface,
            project_id=project_id,
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    moved = _moved_accessor_receipt(submission.record, agent_id, project_id, target.session_id)
    if moved is not None:
        return moved
    address = submission.record.address
    publish_session_changed(state, address)
    if project_id is None:
        await _mark_current_session(state, address)
    return submission


async def _send_chat(state: Any, params: JsonObject) -> JsonObject:
    submission = await _submit_chat(state, params, method="chat.send")
    if isinstance(submission, dict):
        return submission
    if not isinstance(submission, Run):
        disposition = _accessor_disposition(state, submission)
        if disposition is not None:
            return disposition
    run = submission if isinstance(submission, Run) else submission.run
    assert run is not None

    try:
        _bridge_run_to_event_bus(state, run)
        assistant_message = await run.wait()
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    response = await _run_response(
        run,
        final_message=assistant_message,
        file_delivery=state.file_delivery,
    )
    if not isinstance(submission, Run):
        response["input_id"] = submission.record.input_id
        response["ephemeral"] = submission.record.ephemeral
        return response
    return await _with_session_kind(state, run, response)


async def _stream_chat(state: Any, params: JsonObject) -> JsonObject:
    submission = await _submit_chat(state, params, method="chat.stream")
    if isinstance(submission, dict):
        return submission
    if not isinstance(submission, Run):
        disposition = _accessor_disposition(state, submission)
        if disposition is not None:
            return disposition
    run = submission if isinstance(submission, Run) else submission.run
    assert run is not None

    try:
        _bridge_run_to_event_bus(state, run)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    response = await _run_response(
        run,
        sse_url=f"/api/runs/{run.id}/events",
        file_delivery=state.file_delivery,
    )
    if not isinstance(submission, Run):
        response["input_id"] = submission.record.input_id
        response["ephemeral"] = submission.record.ephemeral
        return response
    return await _with_session_kind(state, run, response)


def _accessor_disposition(state: Any, submission: AccessorChatSubmission) -> JsonObject | None:
    record = submission.record
    if submission.run is not None:
        return None
    if submission.queued_item is not None:
        item = submission.queued_item
        _bridge_queued_item_to_event_bus(state, item)
        _publish_queue_changed(state, record.address)
        return {**_queued_response(item, record.address.session_id), "input_id": record.input_id}
    return _stored_accessor_receipt(record)


def _moved_accessor_receipt(
    record: AccessorInputRecord, agent_id: str, project_id: str | None, session_id: str | None
) -> JsonObject | None:
    address = record.address
    if not record.live or (
        (address.agent_id, address.project_id) == (agent_id, project_id)
        and (session_id is None or address.session_id == session_id)
    ):
        return None
    # A retained Run can still name the old address. Only the durable receipt
    # describes where the accepted input belongs now.
    return {
        **_stored_accessor_receipt(record),
        "session_moved": True,
        "generation_id": record.generation_id,
    }


def _stored_accessor_receipt(record: AccessorInputRecord) -> JsonObject:
    response: JsonObject = {
        "accepted": True,
        "input_id": record.input_id,
        "session_id": record.address.session_id,
        "input_state": record.state,
        "agent_id": format_agent_address(record.address.agent_id, record.address.project_id),
        "session_available": record.live,
    }
    if record.run_id is not None:
        response["run_id"] = record.run_id
    return response


async def _with_session_kind(state: Any, run: Run, response: JsonObject) -> JsonObject:
    """Add ``ephemeral``: whether the Run's Session is an Ephemeral Session."""
    address = SessionAddress(run.project_id, run.agent_id, run.session_id)
    response["ephemeral"] = await session_is_ephemeral(state, address)
    return response


async def _retry_chat(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, {"agent_id", "session_id", "run_id", "expected_generation_id"}, "chat.retry"
    )
    if not is_ssh_operator():
        raise RpcError("access_denied", "Only the user can retry a Run.")
    address = _required_session_address(params)
    run_id = _required_string(params, "run_id")
    generation_id = _required_string(params, "expected_generation_id")
    try:
        run = await state.runtime.trigger_service.retry_run(
            address, run_id=run_id, generation_id=generation_id
        )
        _bridge_run_to_event_bus(state, run)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return await _run_response(
        run, sse_url=f"/api/runs/{run.id}/events", file_delivery=state.file_delivery
    )


async def _edit_chat(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params,
        {"agent_id", "session_id", "message_id", "content", "reply_surface"},
        "chat.edit",
    )
    address = _required_session_address(params)
    message_id = _required_string(params, "message_id")
    content = _required_string(params, "content")
    reply_surface = _chat_reply_surface(params)

    try:
        run = await state.chat_loop.edit_run(
            address.agent_id,
            content,
            session_id=address.session_id,
            message_id=message_id,
            reply_surface=reply_surface,
            project_id=address.project_id,
        )
        if address.project_id is None:
            await _mark_current_session(state, address)
        _bridge_run_to_event_bus(state, run)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return await _run_response(
        run,
        sse_url=f"/api/runs/{run.id}/events",
        file_delivery=state.file_delivery,
    )


def _require_run_operator(run: Run | None) -> None:
    if (
        run is not None
        and run.execution_owner is not None
        and run.accessor_input_id is not None
        and not is_ssh_operator()
    ):
        raise RpcError("access_denied", "Only the user can control this Chat input.")


async def _cancel_chat(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("chat.cancel"), "chat.cancel")

    run_id = _required_string(params, "run_id")
    reason = _optional_string(params, "reason")
    extension_call = is_extension_service_call()
    if extension_call and reason in {"user", "parent_agent"}:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "Extension cancellation cannot claim another actor"
        )
    try:
        _require_run_operator(state.chat_runs.get(run_id))
        run = await state.chat_runs.cancel(
            run_id, reason=reason, initiator="extension" if extension_call else "rpc"
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return await _run_response(run, file_delivery=state.file_delivery)


async def _stop_all_chat(state: Any, params: JsonObject) -> JsonObject:
    """Stop a Session's Run, its background commands and terminals, and its Sub-Agents."""
    _reject_unsupported(params, rpc_request_fields("chat.stop_all"), "chat.stop_all")
    address = _required_session_address(params)
    expected_generation = (
        _required_string(params, "expected_generation_id")
        if "expected_generation_id" in params
        else None
    )
    try:
        # Prevent an archive or move between checking the generation and stopping the tree.
        preparation = (
            state.chat_runs.prepare_admission(
                address.agent_id, project_id=address.project_id, session_id=address.session_id
            )
            if expected_generation is not None
            else nullcontext()
        )
        # Keep a queued human successor out of the gap between this check and
        # stop_tree taking its own pause, including when a Goal is paused first.
        async with preparation, state.chat_runs.pause_queue(address):
            _require_run_operator(
                state.chat_runs.active_run(
                    agent_id=address.agent_id,
                    session_id=address.session_id,
                    project_id=address.project_id,
                )
            )
            if expected_generation is not None:
                session = await state.runtime.chat_sessions.get_async(address)
                if session.generation_id != expected_generation:
                    raise SessionNotFoundError("The original Session is no longer at this address.")
            if is_extension_service_call():
                stopped = await state.runtime.subagents.stop_tree(
                    address, reason="extension_cancelled", initiator="extension_stop_all"
                )
            else:
                dispatcher: CommandDispatcher = state.command_dispatcher
                stopped, goal_paused = await dispatcher.stop_all(address)
                stopped += int(goal_paused)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"ok": True, "stopped": stopped}


async def _subagent_stop(state: Any, params: JsonObject) -> JsonObject:
    """Apply the operator's selection, including Stop all only when explicit."""
    _reject_unsupported(
        params,
        {"agent_id", "session_id", "id", "expected_generation_id", "scope", "run_id", "item_id"},
        "subagent.stop",
    )
    if not is_ssh_operator():
        raise RpcError("access_denied", "Only the user can stop Sub-Agent work.")
    scope = _required_string(params, "scope")
    target = SubAgentStop(
        session=_required_session_address(params),
        id=_required_string(params, "id"),
        generation_id=_required_string(params, "expected_generation_id"),
        run_id=_optional_string(params, "run_id"),
        item_id=_optional_string(params, "item_id"),
    )
    if scope not in {"turn", "tree"} or (target.run_id and target.item_id):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Invalid Sub-Agent stop selection.")
    if scope == "turn" and not (target.run_id or target.item_id):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Select a Run or a Queue item.")
    try:
        stopped = await state.runtime.subagents.stop_work(
            target,
            stop_all=state.command_dispatcher.stop_all if scope == "tree" else None,
            on_withdraw=lambda address: _publish_queue_changed(state, address),
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"stopped": stopped}


def _session_command(state: Any, params: JsonObject, method: str) -> CommandReport:
    """The background command ``command_id`` of the Session ``session_id``.

    Raises ``command_not_found`` for an unknown or forgotten id, a command of
    another Session and a command still inside its shell call.
    """
    _reject_unsupported(params, rpc_request_fields("chat.command_output"), method)
    session_id = _required_string(params, "session_id")
    command_id = _required_string(params, "command_id")
    commands: CommandManager = state.runtime.command_manager
    try:
        report = commands.report(command_id)
    except CommandNotFoundError:
        report = None
    if report is None or not report.background or report.owner.session_id != session_id:
        raise RpcError(
            RPC_ERROR_COMMAND_NOT_FOUND,
            f"No background command {command_id} runs or ran recently in this Session.",
            routine=True,
        )
    return report


async def _stop_command_chat(state: Any, params: JsonObject) -> JsonObject:
    """Stop a background command and every process it started, for the user.

    A running command's Agent receives the stopped result. A command whose
    shell had exited while processes it started still ran loses those
    processes and keeps the status it ended with; its result was delivered
    at its end. ``stopped`` is true when this call stopped the command or such
    processes, false when nothing of it ran any longer or another stop came
    first. ``status`` is the command's status afterwards, when none of its
    processes runs any longer.
    """
    report = _session_command(state, params, "chat.stop_command")
    if report.finished:
        return {"stopped": False, "status": report.status}
    try:
        final = await state.runtime.command_manager.stop(report.command_id, "user")
    except CommandStopError as exc:
        raise _map_expected_error(exc) from exc
    stopped = final.stop_reason == "user" or (report.ended and bool(report.still_running))
    return {"stopped": stopped, "status": final.status}


def _command_output_chat(state: Any, params: JsonObject) -> JsonObject:
    """A background command's status and its newest clean output lines.

    ``still_running`` is true while processes it started still run after its
    shell exited.
    """
    report = _session_command(state, params, "chat.command_output")
    output = state.runtime.command_manager.latest_output(report.command_id, COMMAND_RECENT_LINES)
    return {
        "status": report.status,
        "still_running": bool(report.still_running),
        "processes": [f"{process.name} (pid {process.pid})" for process in report.still_running],
        "processes_observed_at": monotonic(),
        "output": output,
    }


async def _cancel_tool_call_chat(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, {"agent_id", "run_id", "tool_call_id"}, "chat.cancel_tool_call")

    owner = _required_agent_address(params, "agent_id") if "agent_id" in params else None
    run_id = _required_string(params, "run_id")
    tool_call_id = _required_string(params, "tool_call_id")
    try:
        run = state.chat_runs.get(run_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if owner is not None and (run.agent_id, run.project_id) != owner:
        raise RpcError(RPC_ERROR_RUN_NOT_FOUND, "Run not found.")
    _require_run_operator(run)
    cancelled = run.cancel_tool_call(tool_call_id)
    if not cancelled:
        raise RpcError(
            RPC_ERROR_RUN_NOT_FOUND,
            f"tool call not found: {tool_call_id}",
        )
    return {"ok": True}


async def _control_run_chat(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("chat.control_run"), "chat.control_run")
    address = _required_session_address(params)
    run_id = _required_string(params, "run_id")
    action = _required_string(params, "action")
    try:
        run = state.chat_runs.get(run_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if (run.agent_id, run.project_id, run.session_id) != (
        address.agent_id,
        address.project_id,
        address.session_id,
    ):
        raise RpcError(RPC_ERROR_RUN_NOT_FOUND, "Run not found.")
    _require_run_operator(run)
    if action == "compact" and "tool_call_id" not in params:
        accepted = run.request_compaction()
    elif action == "background_tool":
        accepted = run.background_tool_call(_required_string(params, "tool_call_id"))
    else:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Invalid Run control action.")
    if not accepted:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "This action is no longer available.")
    return await _run_response(run)


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return chat RPC handlers."""

    return {
        "chat.history": _chat_history,
        "chat.search": chat_search,
        "chat.timeline": _chat_timeline,
        "chat.timeline_children": _chat_timeline_children,
        "chat.tool_call": _chat_tool_call,
        "chat.run_result": _chat_run_result,
        "chat.reflections": _chat_reflections,
        "chat.send": _send_chat,
        "chat.stream": _stream_chat,
        "chat.edit": _edit_chat,
        "chat.retry": _retry_chat,
        "chat.cancel": _cancel_chat,
        "chat.stop_all": _stop_all_chat,
        "chat.work": _chat_work,
        "chat.cancel_tool_call": _cancel_tool_call_chat,
        "chat.stop_command": _stop_command_chat,
        "chat.command_output": _command_output_chat,
        "chat.control_run": _control_run_chat,
        "chat.queue_steer": _chat_queue_steer,
        "chat.queue_list": _chat_queue_list,
        "chat.queue_remove": _chat_queue_remove,
        "chat.queue_update": _chat_queue_update,
        "subagent.inspect": _subagent_inspect,
        "subagent.stop": _subagent_stop,
        "subagent.tree": _subagent_tree,
    }

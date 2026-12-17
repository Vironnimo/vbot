"""Chat input preparation and generic command outcome projection."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from core.agents import AgentNotFoundError, app_chat_profile
from core.chat import (
    ChatLoop,
    CommandAccessorInput,
    CommandDispatcher,
    CommandExecutionContext,
    CommandOutcome,
    CommandResourceChange,
    NewSessionCommandContext,
    PreparedCommand,
    ReplySurface,
)
from core.chat.content_blocks import ContentBlock, FileMentionBlock
from core.chat.file_mentions import MentionRead, expand_file_mentions
from core.computers.ssh import SshDirectory
from core.permissions import (
    PermissionRulesError,
    normalize_permission_profile_name,
    normalize_permission_rules,
    permission_rules_to_dict,
)
from core.projects import AgentOverrides, format_agent_address
from core.runs import Run
from core.sessions import (
    AGENT_DEFAULT_PROJECT,
    SESSION_EPHEMERAL_META_KEY,
    SESSION_ID_PATTERN,
    SESSION_SIDE_CHAT_META_KEY,
    SessionAddress,
    WorkingProjectChoice,
)
from core.sessions.errors import SessionNotFoundError
from core.utils.logging import get_logger
from server.access import current_principal
from server.events import RESOURCE_KIND_AGENTS
from server.extension_services import is_extension_service_call
from server.rpc._chat_reads import _display_mention_root, _mention_root
from server.rpc._session_execution import (
    FILE_ACCESS_WORKERS,
    optional_execution,
    optional_ssh_directory,
)
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_INVALID_REQUEST,
    RpcError,
)
from server.rpc.event_bridge import (
    publish_resource_changed,
)
from server.rpc.validation import (
    _optional_agent_overrides,
    _optional_string,
    _optional_working_project,
    _reject_unsupported,
)

JsonObject = dict[str, Any]

_LOGGER = get_logger("server.rpc.chat")


def _command_output(outcome: CommandOutcome) -> str:
    if outcome.navigation is not None:
        return "action"
    if outcome.feedback is not None and outcome.feedback.kind == "detail":
        return "transient"
    return "toast"


def _command_change_key(change: CommandResourceChange) -> tuple[str, tuple[tuple[str, str], ...]]:
    return change.kind, tuple(sorted(change.scope.items()))


def _publish_command_change(state: Any, change: CommandResourceChange) -> None:
    publish_resource_changed(state, change.kind, scope=dict(change.scope) or None)


def _command_outcome_response(outcome: CommandOutcome, session_id: str | None) -> JsonObject:
    """Project a command outcome; ``session_id`` is the Session the command ran in.

    A command sent for a new Session runs in none unless it created one, and
    its response then carries no ``session_id``.
    """
    response: JsonObject = {
        "command_handled": True,
        "reply": outcome.feedback.text if outcome.feedback is not None else "",
        "output": _command_output(outcome),
    }
    if session_id is not None:
        response["session_id"] = session_id
    data: JsonObject = {"command": outcome.command, **dict(outcome.facts)}
    if outcome.navigation is not None:
        navigation = outcome.navigation
        if navigation.kind == "open_extension_page":
            data["navigation"] = {
                "kind": navigation.kind,
                "extension": navigation.extension,
                "page": navigation.page,
                "route": navigation.route,
            }
        elif navigation.kind == "new_session":
            data["navigation"] = {
                "kind": navigation.kind,
                "agent_id": format_agent_address(navigation.agent_id, navigation.project_id),
            }
        elif navigation.kind in ("open_side_chat", "open_side_chat_draft"):
            data["navigation"] = {
                "kind": navigation.kind,
                "agent_id": navigation.agent_id,
                "project_id": navigation.project_id,
                "session_id": navigation.session_id,
            }
            generation_field = (
                "source_generation_id"
                if navigation.kind == "open_side_chat_draft"
                else "generation_id"
            )
            data["navigation"][generation_field] = navigation.generation_id
        else:
            data.setdefault("session_id", navigation.session_id)
            data.setdefault(
                "agent_id",
                format_agent_address(navigation.agent_id, navigation.project_id),
            )
    if len(data) > 1:
        response["data"] = data
    return response


def _primary_command_run(outcome: CommandOutcome) -> Run | None:
    primary_runs = [
        command_run.run for command_run in outcome.runs if command_run.role == "primary"
    ]
    if len(primary_runs) > 1:
        raise ValueError("A command outcome may expose at most one primary Run")
    return primary_runs[0] if primary_runs else None


def _command_change_publisher(state: Any) -> Callable[[CommandResourceChange], None]:
    """Publish each distinct resource change of one command once."""
    emitted_changes: set[tuple[str, tuple[tuple[str, str], ...]]] = set()

    def on_change(change: CommandResourceChange) -> None:
        key = _command_change_key(change)
        if key in emitted_changes:
            return
        emitted_changes.add(key)
        _publish_command_change(state, change)

    return on_change


async def _execute_chat_command(
    state: Any,
    address: SessionAddress,
    prepared: PreparedCommand,
    *,
    reply_surface: ReplySurface,
    input_id: str,
    request_hash: str,
    expected_generation_id: str | None = None,
) -> Run | JsonObject:
    dispatcher: CommandDispatcher = state.command_dispatcher
    on_change = _command_change_publisher(state)
    chat_loop: ChatLoop = state.chat_loop

    async def submit_follow_up(
        child: SessionAddress, text: str, generation: str | None
    ) -> Run | None:
        submission = await chat_loop.submit_accessor_input(
            child.agent_id,
            text,
            session_id=child.session_id,
            project_id=child.project_id,
            input_id=input_id,
            request_hash=request_hash,
            reply_surface=reply_surface,
            expected_generation_id=generation,
        )
        if (
            not submission.record.live
            or submission.record.address != child
            or (generation is not None and generation != submission.record.generation_id)
        ):
            raise SessionNotFoundError(
                "The original side conversation is no longer at this address."
            )
        return submission.run

    try:
        outcome = await dispatcher.execute(
            prepared,
            CommandExecutionContext(
                agent_id=address.agent_id,
                session_id=address.session_id,
                project_id=address.project_id,
                reply_surface=reply_surface,
                on_change=on_change,
                accessor_input=CommandAccessorInput(input_id, request_hash, submit_follow_up),
                expected_generation_id=expected_generation_id,
            ),
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    for change in outcome.resource_changes:
        on_change(change)
    primary_run = _primary_command_run(outcome)
    if primary_run is not None:
        return primary_run
    return _command_outcome_response(outcome, address.session_id)


@dataclass(frozen=True)
class _NewSessionTarget:
    """A chat submission's new Session: its Agent overrides, working Project and kind."""

    agent_overrides: AgentOverrides
    working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT
    session_id: str | None = None
    ephemeral: bool = False
    fast_mode: bool = False
    execution: JsonObject | None = None
    ssh_directory: SshDirectory | None = None


async def _execute_new_session_chat_command(
    state: Any,
    agent_id: str,
    prepared: PreparedCommand,
    target: _NewSessionTarget,
    *,
    project_id: str | None,
    reply_surface: ReplySurface,
) -> Run | JsonObject:
    """Run a command sent for a new Session; the command decides whether it creates one."""
    if target.ephemeral:
        # A command creates its Session through its own path, which keeps it.
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "A Built-in Command cannot start an Ephemeral Session; send it without "
            "params.new_session.ephemeral",
        )
    on_change = _command_change_publisher(state)
    dispatcher: CommandDispatcher = state.command_dispatcher
    try:
        result = await dispatcher.execute_for_new_session(
            prepared,
            NewSessionCommandContext(
                agent_id=agent_id,
                project_id=project_id,
                reply_surface=reply_surface,
                agent_overrides=target.agent_overrides,
                fast_mode=target.fast_mode,
                execution=target.execution,
                ssh_directory=target.ssh_directory,
                working_project_id=target.working_project_id,
                on_change=on_change,
                session_id=target.session_id,
            ),
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    for change in result.outcome.resource_changes:
        on_change(change)
    if result.session_id is not None and project_id is None:
        await _mark_current_session(state, SessionAddress(project_id, agent_id, result.session_id))
    primary_run = _primary_command_run(result.outcome)
    if primary_run is not None:
        return primary_run
    return _command_outcome_response(result.outcome, result.session_id)


async def _expand_content_file_mentions(
    state: Any,
    address: SessionAddress,
    content: str | list[ContentBlock],
    file_mentions: list[str],
    *,
    file_reads: list[MentionRead],
    expected_file_root: str | None = None,
    new_session_project: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
    new_session_ssh_directory: SshDirectory | None = None,
) -> str | list[ContentBlock]:
    """Snapshot ``@``-mentioned files into the outgoing content, if any.

    Runs before Run start *and* before busy-session enqueue, so a queued message
    carries the files as they were when the user hit send. The files resolve in
    the Session's working Project; for a Session the submission creates, in
    *new_session_project*. Team reads verify the same Project before
    releasing the content. File I/O uses the selected directory's or SSH host's workers.
    """
    if not file_mentions:
        return content
    runtime = state.runtime
    try:
        async with _mention_root(
            state,
            address.agent_id,
            address.project_id,
            session_id=address.session_id,
            working_project_id=new_session_project,
            ssh_directory=new_session_ssh_directory,
        ) as root:
            # Compare inside the same read as the snapshot. A Project can
            # move after the last listing, including during a client retry.
            if expected_file_root is not None and (
                root is None or _display_mention_root(root) != expected_file_root
            ):
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST,
                    "The working directory changed. Select the files again.",
                    data={"reason": "file_root_changed"},
                )
            if root is None:
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST,
                    "This Session has no Workspace for file mentions. "
                    "Attach the file to the message.",
                )
            owner = (
                ("ssh", root.host) if isinstance(root, SshDirectory) else ("directory", str(root))
            )
            expanded = await FILE_ACCESS_WORKERS.for_owner(owner).run(
                expand_file_mentions,
                content,
                file_mentions,
                root=root,
                generation_id=None,
                file_state=runtime.file_read_state,
                on_read=file_reads.append,
            )
            if expected_file_root is not None and isinstance(expanded, list):
                for block in expanded:
                    if isinstance(block, FileMentionBlock) and block.status in {
                        "missing",
                        "unreadable",
                    }:
                        raise RpcError(
                            RPC_ERROR_INVALID_REQUEST,
                            f"Cannot attach {block.path}. Select the file again or remove it.",
                            data={"reason": "file_unavailable", "path": block.path},
                        )
            return expanded
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _mark_current_session(state: Any, address: SessionAddress) -> None:
    """Re-aim an identity agent's current-session pointer to the session the
    user just wrote to.

    Best-effort: the pointer is a convenience for re-opening the last active
    session after a restart, so a failure must never block the user's message.
    The agent store is the single writer; other windows learn about the new
    current marking through the agents channel.

    Skipped when the session is already current: re-marking the same session on
    every message would emit a redundant ``resource_changed(kind="agents")``
    signal that tears down the chat view in every connected window. An
    Ephemeral Session, Channel or side conversation keeps the main Session current.
    """
    runtime = state.runtime
    agents = runtime.agents
    chat_sessions = runtime.chat_sessions

    def mark() -> bool:
        # Only the stored pointer and built-in identity matter. The update
        # validates the destination, so the old pointer needs no Session lookup.
        agent = agents.get_raw(address.agent_id)
        if app_chat_profile(agent) is not None or agent.current_session_id == address.session_id:
            return False
        metadata = chat_sessions.get_metadata(address)
        if (
            metadata.get(SESSION_EPHEMERAL_META_KEY) is True
            or metadata.get(SESSION_SIDE_CHAT_META_KEY) is True
            or (metadata.get("platform") and metadata.get("platform_conv_id"))
        ):
            return False
        agents.update(address.agent_id, current_session_id=address.session_id)
        return True

    try:
        changed = await chat_sessions.run_async(mark)
    except AgentNotFoundError, SessionNotFoundError:
        # Extension-owned Sessions may use a temporary Agent without a roster pointer.
        return
    except Exception as exc:
        _LOGGER.warning(
            "Failed to mark current session (agent=%s session=%s): %s",
            address.agent_id,
            address.session_id,
            exc,
        )
        return
    if changed:
        publish_resource_changed(state, RESOURCE_KIND_AGENTS)
        _LOGGER.debug(
            "Current session marked (agent=%s session=%s)",
            address.agent_id,
            address.session_id,
        )


async def session_is_ephemeral(state: Any, address: SessionAddress) -> bool:
    """Whether the live Session at *address* is an Ephemeral Session.

    Best effort, for presentation and the current-Session pointer: a Session
    that is gone or cannot be read counts as not ephemeral.
    """
    chat_sessions = state.runtime.chat_sessions
    try:
        value = await chat_sessions.metadata_value_async(address, SESSION_EPHEMERAL_META_KEY)
    except SessionNotFoundError:
        return False
    except Exception as exc:
        _LOGGER.warning(
            "Could not read whether a Session is ephemeral (agent=%s session=%s): %s",
            address.agent_id,
            address.session_id,
            exc,
        )
        return False
    return value is True


def _chat_target(
    params: JsonObject, agent_id: str, project_id: str | None, *, state: Any = None
) -> SessionAddress | _NewSessionTarget:
    """Read where a chat submission goes: exactly one of two fields.

    ``session_id`` names an existing Session, returned as its full address. ``new_session``
    is an object asking for a new Session that the submission creates; its
    optional ``session_id`` supplies a new, unused address. Its
    ``agent_overrides`` and ``working_project_id`` (validated like
    ``session.create``'s) are what the new Session starts with, and
    ``ephemeral: true`` makes it an Ephemeral Session.
    """
    session_id = _optional_string(params, "session_id")
    new_session = params.get("new_session")
    if (session_id is None) == (new_session is None):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params must name exactly one of session_id (an existing Session) "
            "and new_session (a new Session)",
        )
    if session_id is not None:
        return SessionAddress(project_id, agent_id, session_id)
    if not isinstance(new_session, dict):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.new_session must be an object")
    _reject_unsupported(
        new_session,
        {
            "session_id",
            "agent_overrides",
            "permission_profile",
            "permission_rules",
            "refuse_approvals",
            "working_project_id",
            "ssh_directory",
            "ephemeral",
            "fast_mode",
            "execution",
        },
        "params.new_session",
    )
    requested_id = new_session.get("session_id")
    if "session_id" in new_session and (
        not isinstance(requested_id, str) or SESSION_ID_PATTERN.fullmatch(requested_id) is None
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.new_session.session_id must be 1-128 ASCII letters, digits, hyphen, "
            "or underscore, starting with a letter or digit",
        )
    overrides = _optional_agent_overrides(
        new_session, allow_clear=False, label="params.new_session"
    )
    if "permission_profile" in new_session or "permission_rules" in new_session:
        principal = current_principal()
        if principal is None or principal.agent_cli or is_extension_service_call():
            raise RpcError(
                "access_denied", "Only the user can choose a Session's permission profile."
            )
        try:
            choice: dict[str, Any]
            if "permission_profile" in new_session and "permission_rules" in new_session:
                raise PermissionRulesError("Select a permission profile or inline rules, not both.")
            if "permission_profile" in new_session:
                choice = {
                    "permission_profile": normalize_permission_profile_name(
                        new_session["permission_profile"]
                    )
                }
            else:
                choice = {
                    "permission_rules": permission_rules_to_dict(
                        normalize_permission_rules(new_session["permission_rules"])
                    )
                }
        except PermissionRulesError as error:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
        overrides = {**(overrides or {}), **choice}
    if "refuse_approvals" in new_session:
        principal = current_principal()
        if principal is None or principal.agent_cli or is_extension_service_call():
            raise RpcError(
                "access_denied", "Only the user can choose whether a Session asks for approval."
            )
        refuse = new_session["refuse_approvals"]
        if not isinstance(refuse, bool):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.new_session.refuse_approvals must be true or false",
            )
        overrides = {**(overrides or {}), "refuse_approvals": refuse}
    ephemeral = new_session.get("ephemeral", False)
    if not isinstance(ephemeral, bool):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "params.new_session.ephemeral must be true or false"
        )
    fast_mode = new_session.get("fast_mode", False)
    if not isinstance(fast_mode, bool):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "params.new_session.fast_mode must be true or false"
        )
    directory = optional_ssh_directory(new_session, project_id, label="params.new_session")
    return _NewSessionTarget(
        AgentOverrides(**overrides) if overrides else AgentOverrides(),
        None
        if directory is not None
        else _optional_working_project(new_session, project_id, label="params.new_session"),
        requested_id,
        ephemeral,
        fast_mode,
        optional_execution(state, new_session, label="params.new_session"),
        directory,
    )

"""Fork or move a Session, carrying history and bindings across Agent and Project scopes."""
# ruff: noqa: E501

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from core.chat.errors import ChatSessionError
from core.sessions import (
    _store_accessor_inputs,
    _store_copies,
    _store_lineage,
    _store_metadata,
    _store_mutations,
    _store_prompts,
    _store_values,
    _takeovers,
)
from core.sessions._metadata import _RUN_KIND_VALUES
from core.sessions._types import (
    SESSION_AUTO_TITLE_INITIALIZED_KEY,
    SESSION_AUTO_TITLE_KEY,
    SESSION_FORK_ALWAYS_STRIP_META_KEYS,
    SESSION_SIDE_CHAT_META_KEY,
    SESSION_TITLE_FOLLOWUP_KEY,
    SESSION_TITLE_KEY,
    SIDE_CHAT_LAUNCH_PREFIX,
    SUBAGENT_PARENT_META_KEY,
    JsonObject,
)
from core.sessions.errors import (
    AccessorInputConflictError,
    HistoryEditForkBlockedError,
    SessionNotFoundError,
    SessionStoreCorruptError,
)
from core.utils.timestamps import utc_now_timestamp

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.sessions._types import SessionAddress


def _same_scope(source: SessionAddress, target: SessionAddress) -> bool:
    return (source.project_id or None, source.agent_id) == (
        target.project_id or None,
        target.agent_id,
    )


def _carried_working_project(state: sqlite3.Row, target: SessionAddress) -> str | None:
    """Return the working Project column a Session at *target* takes over from *state*.

    A Project target works in its address Project; an Identity target keeps
    working where the source Session worked, in its address Project or its own.
    """
    if target.project_id is not None:
        return None
    return _store_metadata._working_project_from_state(state)


def _changes_working_project(
    connection: sqlite3.Connection, state: sqlite3.Row, target: SessionAddress
) -> bool:
    """Entering a replacement Project changes the working scope even under the same id."""
    if target.project_id is None:
        return False
    if target.project_id != _store_metadata._working_project_from_state(state):
        return True
    return (
        connection.execute(
            "SELECT 1 FROM session_working_project_archives WHERE session_key = ?",
            (state["session_key"],),
        ).fetchone()
        is not None
    )


def _ssh_execution(metadata: JsonObject) -> bool:
    """Only delegated SSH policies carry a directory or a synthetic SSH Computer id."""
    execution = metadata.get("execution")
    if not isinstance(execution, dict):
        return False
    computer = execution.get("computer_id")
    return "ssh_directory" in execution or (
        isinstance(computer, str) and computer.startswith("ssh_")
    )


def move(
    connection: sqlite3.Connection,
    source: SessionAddress,
    target: SessionAddress,
    *,
    takeover: _takeovers.SessionTakeover | None = None,
    sealed_task: str | None = None,
    messages: Sequence[ChatMessage] = (),
    finalize_metadata: Callable[[JsonObject], ChatMessage | None] | None = None,
    expected_generation_id: str | None = None,
) -> str:
    """Give one live Session a new address, history and relations unchanged.

    A move into another scope leaves the Agent-bound prompt state behind and
    starts a new prompt-cache lineage. The Session keeps working where it
    worked: moved into an Identity scope it keeps its working Project (a
    Project Session's address Project becomes its own), and moved into a
    Project scope it works in that Project.
    """
    state = _store_values._require_live(connection, source)
    if expected_generation_id is not None and state["generation_id"] != expected_generation_id:
        raise SessionNotFoundError("The original Session is no longer at this address.")
    _store_values._reject_owner_managed_mutation(connection, state)
    if _store_values._find_live(connection, target) is not None:
        raise ChatSessionError(f"destination session already exists: {target.session_id}")
    _store_mutations._require_secret_cleanup(connection, target)
    session_key = int(state["session_key"])
    project_changed = _changes_working_project(connection, state, target)
    if connection.execute(
        "SELECT 1 FROM session_takeovers WHERE session_key = ?", (session_key,)
    ).fetchone():
        raise ChatSessionError(
            "Wait for the previous Agent Takeover to finish before moving again."
        )
    connection.execute(
        "UPDATE sessions SET project_id = ?, agent_id = ?, session_id = ?, "
        "working_project_id = ?, ssh_directory_json = ?, full_access_attachment_scope = ?, "
        "state_revision = state_revision + 1 WHERE session_key = ?",
        (
            *_store_values._scope(target),
            _carried_working_project(state, target),
            state["ssh_directory_json"] if target.project_id is None else None,
            state["full_access_attachment_scope"]
            if _same_scope(source, target)
            else uuid.uuid4().hex,
            session_key,
        ),
    )
    if target.project_id is not None:
        # Entering a live Project selects that incarnation, even when an old
        # Working Project association happened to use the same public id.
        connection.execute(
            "DELETE FROM session_working_project_archives WHERE session_key = ?", (session_key,)
        )
    _store_prompts.carry_prompt_state(
        connection,
        source=state,
        target_key=session_key,
        same_scope=_same_scope(source, target),
        project_changed=project_changed,
    )
    # Parent links store the public address, unlike history and fork relations.
    # Archived children follow too, so restoring them cannot resurrect the old
    # address. A replacement at that address never claims another generation's
    # children; legacy links without provenance keep their address-based behavior.
    connection.execute(
        "UPDATE sessions SET subagent_parent_project_id = ?, subagent_parent_agent_id = ?, "
        "subagent_parent_session_id = ?, state_revision = state_revision + 1 "
        "WHERE subagent_parent_project_id IS ? "
        "AND subagent_parent_agent_id = ? AND subagent_parent_session_id = ? "
        "AND COALESCE(subagent_parent_generation_id, '') IN ('', ?)",
        (
            target.project_id,
            target.agent_id,
            target.session_id,
            source.project_id,
            source.agent_id,
            source.session_id,
            state["generation_id"],
        ),
    )
    if not _same_scope(source, target):

        def clear_scope_bindings(metadata: JsonObject) -> None:
            metadata.pop("live_assistant_owner", None)
            if project_changed and _ssh_execution(metadata):
                if metadata.get(SUBAGENT_PARENT_META_KEY) is not None:
                    raise ChatSessionError(
                        "A linked Sub-Agent cannot move its SSH grant into another Project."
                    )
                del metadata["execution"]

        _store_mutations.mutate_metadata(connection, target, clear_scope_bindings)
    if takeover is not None:
        _takeovers.record(connection, session_key, takeover, sealed_task)
    if finalize_metadata is not None:
        _store_mutations.mutate_metadata_with_note(
            connection,
            target,
            finalize_metadata,
            expected_generation_id=str(state["generation_id"]),
            preceding_messages=messages,
        )
    else:
        _store_mutations.append_messages(connection, target, messages)
    return str(state["generation_id"])


def _fork_point(connection: sqlite3.Connection, state: sqlite3.Row, *, side_chat: bool) -> int:
    """Return where a fork of *state* ends: before its running Run, else at its end."""
    row = connection.execute(
        "SELECT MIN(start_seq), MAX(history_edit) FROM runs "
        "WHERE session_key = ? AND status = 'running' AND inherited = 0",
        (state["session_key"],),
    ).fetchone()
    if not side_chat and row[1]:
        raise HistoryEditForkBlockedError(
            "Wait for the History Edit Run to finish, then try the fork again."
        )
    return int(state["next_seq"]) if row[0] is None else int(row[0])


def fork(
    connection: sqlite3.Connection,
    source: SessionAddress,
    target_scope: SessionAddress,
    *,
    title: str | None = None,
    run_kind: str | None = None,
    side_chat_note: str | None = None,
    side_chat_request: tuple[str, str] | None = None,
    expected_source_generation_id: str | None = None,
    allow_owner_managed_source: bool = False,
) -> tuple[SessionAddress, bool, str]:
    """Fork *source*, recovering the original fork on a retried side-chat request.

    The fork inherits the source's current view up to the fork point through
    lineage. A side chat also freezes the committed entries of an active Run
    and records its initial Note in this transaction. Channel, Sub-Agent and reflection bindings and
    the Run kinds stay behind; *run_kind* classifies the fork instead. A given
    *title* replaces the source's title, and an empty one clears it. Prompt
    state and the working Project carry over by the scope rules of a move.
    """
    side_chat = side_chat_note is not None
    if side_chat and (not isinstance(side_chat_note, str) or not side_chat_note.strip()):
        raise ChatSessionError("a side chat requires an initial note")
    if side_chat and not _same_scope(source, target_scope):
        raise ChatSessionError("A side chat belongs to its source Agent and Project.")
    if run_kind is not None and run_kind not in _RUN_KIND_VALUES:
        raise ChatSessionError(f"unknown run kind: {run_kind}")
    state = _store_values._live_metadata_row(connection, source)
    if (
        expected_source_generation_id is not None
        and state["generation_id"] != expected_source_generation_id
    ):
        raise SessionNotFoundError("The original source Session is no longer at this address.")
    if not allow_owner_managed_source:
        _store_values._reject_owner_managed_mutation(connection, state)
    source_key = int(state["session_key"])
    if side_chat_request is not None:
        if not side_chat:
            raise ChatSessionError("An Accessor question must fork in its source scope.")
        input_id, request_hash = side_chat_request
        prior = connection.execute(
            "SELECT q.request_hash, q.source_key, q.target_session_id, "
            "s.project_id, s.agent_id, s.session_id, s.state, s.generation_id "
            "FROM session_side_chat_requests AS q LEFT JOIN sessions AS s ON s.session_key = q.target_key "
            "WHERE q.input_id = ?",
            (input_id,),
        ).fetchone()
        if prior is not None:
            # A popup launch only forks a particular source generation. An inline
            # /btw question additionally binds the content of its Accessor input.
            same_launch = (
                input_id.startswith(SIDE_CHAT_LAUNCH_PREFIX) and prior["source_key"] == source_key
            )
            if prior["request_hash"] != request_hash and not same_launch:
                raise AccessorInputConflictError(
                    "Accessor input id conflicts with its original request"
                )
            if (
                prior["source_key"] != source_key
                or prior["state"] != "live"
                or (prior["project_id"], prior["agent_id"], prior["session_id"])
                != (source.project_id or "", source.agent_id, prior["target_session_id"])
            ):
                raise SessionNotFoundError(
                    "The original side conversation is no longer at this address."
                )
            return _store_values._address(prior), False, str(prior["generation_id"])
        if (
            _store_accessor_inputs.lookup(connection, input_id, request_hash=request_hash)
            is not None
        ):
            raise SessionNotFoundError(
                "The source of the original side conversation is no longer available."
            )
    settled = _fork_point(connection, state, side_chat=side_chat)
    target = _store_values._allocate_address(connection, target_scope)
    point = int(state["next_seq"]) if side_chat else settled
    now = utc_now_timestamp()
    metadata = _store_metadata._session_metadata_from_state(state)
    if _ssh_execution(metadata):
        # The fork is independent of its source's Parent and uses its own selected directory.
        del metadata["execution"]
    for key in (
        *SESSION_FORK_ALWAYS_STRIP_META_KEYS,
        _store_metadata._FORK_SOURCE_KEY,
        _store_metadata._WORKING_PROJECT_KEY,
        _store_metadata._SSH_DIRECTORY_KEY,
    ):
        metadata.pop(key, None)
    if side_chat:
        metadata[SESSION_SIDE_CHAT_META_KEY] = True
        metadata.pop(SESSION_AUTO_TITLE_KEY, None)
        metadata.pop(SESSION_AUTO_TITLE_INITIALIZED_KEY, None)
        metadata.pop(SESSION_TITLE_FOLLOWUP_KEY, None)
    else:
        metadata.pop("fast_mode", None)
    overrides = metadata.get("agent_overrides")
    if isinstance(overrides, dict):
        overrides.pop("read_folders", None)
    if title is not None:
        if title:
            metadata[SESSION_TITLE_KEY] = title
        else:
            metadata.pop(SESSION_TITLE_KEY, None)
    storage = _store_metadata._session_metadata_storage(metadata, {})
    ranges = _store_lineage.view_ranges(connection, source_key)
    last_entry_id = (
        None if point == 0 else _store_lineage.entry_id_at(connection, ranges, point - 1)
    )
    generation_id = uuid.uuid4().hex
    cursor = connection.execute(
        "INSERT INTO sessions (generation_id, project_id, agent_id, session_id, state, "
        "created_at, next_seq, last_activity_at, last_entry_id, fork_parent_key, forked_at, "
        "fork_point_seq, working_project_id, ssh_directory_json, full_access_attachment_scope, "
        + ", ".join(_store_metadata._METADATA_WRITE_COLUMNS)
        + ") VALUES (?, ?, ?, ?, 'live', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
        + ", ".join("?" for _ in _store_metadata._METADATA_WRITE_COLUMNS)
        + ")",
        (
            generation_id,
            *_store_values._scope(target),
            now if side_chat else state["created_at"],
            point,
            now if side_chat else state["last_activity_at"],
            last_entry_id,
            source_key,
            now,
            point,
            _carried_working_project(state, target),
            state["ssh_directory_json"] if target.project_id is None else None,
            (state["full_access_attachment_scope"] or state["generation_id"])
            if _same_scope(source, target)
            else None,
            *storage.columns,
        ),
    )
    if cursor.lastrowid is None:
        raise SessionStoreCorruptError("SQLite did not return a forked Session key")
    fork_key = int(cursor.lastrowid)
    if target.project_id is None:
        connection.execute(
            "INSERT INTO session_working_project_archives (session_key, archive_id) "
            "SELECT ?, archive_id FROM session_working_project_archives WHERE session_key = ?",
            (fork_key, source_key),
        )
    _store_lineage.create_fork_lineage(
        connection,
        source_key=source_key,
        fork_key=fork_key,
        fork_point=settled,
        source_next_seq=int(state["next_seq"]),
    )
    # Live Tool calls and Run status can still change in place. Freeze their
    # committed entries locally, exactly as when detaching inherited history.
    if settled < point:
        _store_copies.copy_entries(
            connection, target_key=fork_key, ranges=_store_lineage.clip(ranges, settled, point)
        )
    _store_prompts.carry_prompt_state(
        connection,
        source=state,
        target_key=fork_key,
        same_scope=_same_scope(source, target),
        project_changed=_changes_working_project(connection, state, target),
    )
    if run_kind is not None:
        _store_mutations.record_run_kind_by_key(connection, fork_key, run_kind)
    if side_chat_note is not None:
        from core.chat.messages import ChatMessage

        _store_mutations.append_messages(connection, target, [ChatMessage.note(side_chat_note)])
    if side_chat_request is not None:
        connection.execute(
            "INSERT INTO session_side_chat_requests "
            "(input_id, request_hash, source_key, target_key, source_session_id, target_session_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (*side_chat_request, source_key, fork_key, source.session_id, target.session_id),
        )
    return target, True, generation_id

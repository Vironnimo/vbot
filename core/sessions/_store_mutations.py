"""Session creation, metadata, ordinary appends and deletion in a supplied transaction."""
# ruff: noqa: E501

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import replace
from typing import TYPE_CHECKING

from core.chat.errors import ChatSessionError
from core.sessions import (
    _store_codec,
    _store_copies,
    _store_history,
    _store_lineage,
    _store_metadata,
    _store_prompts,
    _store_values,
    _store_visibility,
)
from core.sessions._metadata import _RUN_KIND_VALUES
from core.sessions._types import (
    SESSION_SIDE_CHAT_META_KEY,
    SUBAGENT_PARENT_META_KEY,
    SUBAGENT_REPLY_TARGET_META_KEY,
    JsonObject,
    ToolResultFacts,
)
from core.sessions.errors import (
    SessionAlreadyExistsError,
    SessionNotFoundError,
    SessionStoreCorruptError,
)
from core.utils.timestamps import utc_now_timestamp

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.computers.ssh import SshDirectory
    from core.sessions._types import SessionAddress


def _new_working_project(address: SessionAddress, working_project_id: str | None) -> str | None:
    """Return the working Project column of a new Session at *address*.

    A Project Session works in its address Project, so only a Session of an
    Identity Agent stores one.
    """
    if working_project_id is not None and address.project_id is not None:
        raise ChatSessionError("A Project Session works in its own Project")
    return working_project_id


def _pending_session_secrets(alias: str, *, exclude_entry: bool = False) -> str:
    """SQL predicate for an archived generation holding its address for Secret cleanup."""
    return (
        f"{alias}.state = 'archived' AND EXISTS ("
        "SELECT 1 FROM archive_entry_sessions AS m JOIN archive_entries AS e "
        f"ON e.entry_key = m.entry_key WHERE m.session_key = {alias}.session_key "
        "AND e.state IN ('archived', 'restoring', 'purging') "
        "AND json_type(e.facts_json, '$.session_secrets_pending') = 'true'"
        + (" AND e.entry_key IS NOT ?" if exclude_entry else "")
        + ")"
    )


def session_secrets_reserved(
    connection: sqlite3.Connection,
    address: SessionAddress,
    *,
    excluding_entry_key: int | None = None,
) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sessions AS s WHERE s.project_id = ? AND s.agent_id = ? "
            f"AND s.session_id = ? AND {_pending_session_secrets('s', exclude_entry=True)} LIMIT 1",
            (*_store_values._scope(address), excluding_entry_key),
        ).fetchone()
        is not None
    )


def rename_session_secrets_reserved(
    connection: sqlite3.Connection, old_agent_id: str, new_agent_id: str
) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sessions AS s WHERE s.project_id = '' AND s.agent_id IN (?, ?) "
            f"AND {_pending_session_secrets('s')} LIMIT 1",
            (old_agent_id, new_agent_id),
        ).fetchone()
        is not None
    )


def _require_secret_cleanup(connection: sqlite3.Connection, address: SessionAddress) -> None:
    if session_secrets_reserved(connection, address):
        raise ChatSessionError(
            "This Session address is reserved while an archived Session's Secret cleanup is pending."
        )


def _insert_session(
    connection: sqlite3.Connection,
    address: SessionAddress,
    created_at: str,
    working_project_id: str | None = None,
    ssh_directory: SshDirectory | None = None,
) -> int:
    _require_secret_cleanup(connection, address)
    cursor = connection.execute(
        "INSERT INTO sessions (generation_id, project_id, agent_id, session_id, state, "
        "created_at, last_activity_at, working_project_id, ssh_directory_json) "
        "VALUES (?, ?, ?, ?, 'live', ?, ?, ?, ?)",
        (
            uuid.uuid4().hex,
            *_store_values._scope(address),
            created_at,
            created_at,
            _new_working_project(address, working_project_id),
            None if ssh_directory is None else json.dumps(ssh_directory.to_dict()),
        ),
    )
    if cursor.lastrowid is None:
        raise SessionStoreCorruptError("SQLite did not return a Session key")
    return int(cursor.lastrowid)


def create(
    connection: sqlite3.Connection,
    address: SessionAddress,
    created_at: str | None = None,
    *,
    generate_id: bool = False,
    run_kind: str | None = None,
    metadata: JsonObject | None = None,
    working_project_id: str | None = None,
    ssh_directory: SshDirectory | None = None,
) -> SessionAddress:
    """Create a live Session; with *generate_id*, allocate a fresh id in its scope.

    A *run_kind* labels the Session and *metadata* sets facade values from its
    first write, so no reader sees the Session without them. A Session of an
    Identity Agent works in *working_project_id* (``None``: its Workspace) for
    its whole life.
    """
    timestamp = (
        utc_now_timestamp()
        if created_at is None
        else _store_values._timestamp(created_at, "Session creation")
    )
    if generate_id:
        address = _store_values._allocate_address(connection, address)
    try:
        session_key = _insert_session(
            connection, address, timestamp, working_project_id, ssh_directory
        )
    except sqlite3.IntegrityError as exc:
        existing = _store_values._find_live(connection, address)
        if existing is None:
            raise
        raise SessionAlreadyExistsError(address.session_id, str(existing["generation_id"])) from exc
    if run_kind is not None:
        record_run_kind_by_key(connection, session_key, run_kind)
    if metadata:
        initial = dict(metadata)
        mutate_metadata(connection, address, lambda current: current.update(initial))
    return address


def ensure_live(
    connection: sqlite3.Connection,
    address: SessionAddress,
    working_project_id: str | None = None,
) -> None:
    """Keep an existing live Session or create a new generation at *address*.

    A created Session of an Identity Agent works in *working_project_id*; a
    Project Session ignores it and works in its address Project.
    """
    if _store_values._find_live(connection, address) is None:
        _insert_session(
            connection,
            address,
            utc_now_timestamp(),
            None if address.project_id is not None else working_project_id,
        )


# -- Metadata facade ---------------------------------------------------------


def _storage_change(
    state: sqlite3.Row, metadata: JsonObject
) -> _store_metadata._MetadataStorage | None:
    """Return the storage *metadata* needs, or ``None`` when the row already holds it."""
    side_chat = _store_metadata.is_side_chat(state)
    if SESSION_SIDE_CHAT_META_KEY in metadata and (
        not side_chat or metadata[SESSION_SIDE_CHAT_META_KEY] is not True
    ):
        raise ChatSessionError("Session metadata side_chat is managed by Sessions")
    if side_chat:
        metadata = {**metadata, SESSION_SIDE_CHAT_META_KEY: True}
    storage = _store_metadata._session_metadata_storage(
        metadata, _store_metadata._derived_metadata_from_state(state)
    )
    if storage == _store_metadata._metadata_storage_of(state):
        return None
    return storage


def replace_metadata(
    connection: sqlite3.Connection, address: SessionAddress, metadata: JsonObject
) -> None:
    state = _store_values._live_metadata_row(connection, address)
    storage = _storage_change(state, metadata)
    if storage is not None:
        _store_metadata._write_metadata_storage(connection, int(state["session_key"]), storage)


def metadata_change(
    state: sqlite3.Row, mutation: Callable[[JsonObject], None]
) -> tuple[JsonObject, JsonObject, _store_metadata._MetadataStorage | None]:
    """Apply *mutation* to one metadata row's facade without writing it.

    Returns the previous and updated metadata plus the storage to persist, or
    ``None`` when the persisted form is unchanged and no write is needed.
    """
    previous = _store_metadata._session_metadata_from_state(state)
    updated = deepcopy(previous)
    mutation(updated)
    if SESSION_SIDE_CHAT_META_KEY in previous:
        updated.setdefault(SESSION_SIDE_CHAT_META_KEY, previous[SESSION_SIDE_CHAT_META_KEY])
    return previous, updated, _storage_change(state, updated)


def mutate_metadata(
    connection: sqlite3.Connection,
    address: SessionAddress,
    mutation: Callable[[JsonObject], None],
    *,
    expected_generation_id: str | None = None,
    expected_user_sequences: tuple[int, ...] = (),
) -> tuple[JsonObject, JsonObject]:
    """Apply one metadata read-modify-write under the writer transaction.

    With *expected_generation_id*, another live generation counts as missing.
    """
    state = _store_values._live_metadata_row(connection, address)
    if expected_generation_id is not None and str(state["generation_id"]) != expected_generation_id:
        raise SessionNotFoundError(f"session generation changed: {address.session_id}")
    if expected_user_sequences:
        source = _store_history.title_user_rows(
            connection,
            _store_lineage.view_ranges(connection, int(state["session_key"])),
            state,
            columns="e.seq",
            limit=len(expected_user_sequences),
        )
        if tuple(int(row[0]) for row in source) != expected_user_sequences:
            raise SessionNotFoundError(f"session title source changed: {address.session_id}")
    previous, updated, storage = metadata_change(state, mutation)
    if storage is not None:
        _store_metadata._write_metadata_storage(connection, int(state["session_key"]), storage)
    return previous, updated


def mutate_metadata_with_note(
    connection: sqlite3.Connection,
    address: SessionAddress,
    mutation: Callable[[JsonObject], ChatMessage | None],
    *,
    expected_generation_id: str,
    active_run_id: str | None = None,
    preceding_messages: Sequence[ChatMessage] = (),
) -> tuple[ChatMessage, str | None] | None:
    """Stage the Note from the exact metadata transition in this transaction."""
    note: ChatMessage | None = None

    def mutate(metadata: JsonObject) -> None:
        nonlocal note
        note = mutation(metadata)

    mutate_metadata(connection, address, mutate, expected_generation_id=expected_generation_id)
    # The manager can still show a Run during admission or settlement.
    # Decide inside this transaction whether the note belongs to that Run.
    if note is not None and active_run_id is not None:
        state = _store_values._require_live(connection, address)
        if (
            connection.execute(
                "SELECT 1 FROM runs WHERE session_key = ? AND run_id = ? "
                "AND status = 'running' AND inherited = 0",
                (state["session_key"], active_run_id),
            ).fetchone()
            is None
        ):
            active_run_id = None
    append_messages(
        connection,
        address,
        (*preceding_messages, note) if note is not None else preceding_messages,
        run_id=active_run_id,
    )
    return (note, active_run_id) if note is not None else None


def set_pinned(connection: sqlite3.Connection, address: SessionAddress, pinned: bool) -> str | None:
    """Pin or unpin one live Session and return its pin time.

    Pinning a pinned Session keeps its place: the time stays the first pin's.
    """
    row = connection.execute(
        "UPDATE sessions SET "
        "pinned_at = CASE WHEN ? THEN COALESCE(pinned_at, ?) END, "
        "state_revision = state_revision + 1 "
        "WHERE project_id = ? AND agent_id = ? AND session_id = ? AND state = 'live' "
        "RETURNING pinned_at",
        (int(pinned), utc_now_timestamp(), *_store_values._scope(address)),
    ).fetchone()
    if row is None:
        raise SessionNotFoundError(f"session does not exist: {address.session_id}")
    return None if row[0] is None else str(row[0])


def record_subagent_reply_target(
    connection: sqlite3.Connection, address: SessionAddress, target: str
) -> None:
    """Change only a linked Session's answer destination, in the caller's transaction."""
    if target not in {"parent", "user"}:
        raise ChatSessionError("Sub-Agent reply target must be parent or user")

    def update(metadata: JsonObject) -> None:
        if isinstance(metadata.get(SUBAGENT_PARENT_META_KEY), dict):
            metadata[SUBAGENT_REPLY_TARGET_META_KEY] = target

    mutate_metadata(connection, address, update)


def record_run_kind_by_key(connection: sqlite3.Connection, session_key: int, run_kind: str) -> None:
    """Add *run_kind* to one Session's Run kinds; a known kind is a no-op."""
    if run_kind not in _RUN_KIND_VALUES:
        raise ChatSessionError(f"unknown run kind: {run_kind}")
    inserted = connection.execute(
        "INSERT OR IGNORE INTO session_run_kinds (session_key, run_kind) VALUES (?, ?)",
        (session_key, run_kind),
    ).rowcount
    if inserted:
        connection.execute(
            "INSERT OR IGNORE INTO session_review_forks (session_key, source_key) "
            "SELECT s.session_key, p.session_key FROM sessions s "
            "JOIN sessions p ON p.session_key = s.fork_parent_key "
            "AND p.project_id = s.project_id AND p.agent_id = s.agent_id "
            f"WHERE s.session_key = ? AND ? IN {_store_visibility._REFLECTION_RUN_KINDS_SQL}",
            (session_key, run_kind),
        )
        _store_metadata._refresh_visibility(connection, session_key)
        _store_values._touch_state(connection, session_key)


# -- History appends -----------------------------------------------------------


def append_messages(
    connection: sqlite3.Connection,
    address: SessionAddress,
    messages: Sequence[ChatMessage],
    *,
    run_id: str | None = None,
    assistant_message_id: str | None = None,
    tool_results: Mapping[str, ToolResultFacts] | None = None,
) -> list[int]:
    """Append Messages to one live Session's history; return their entry keys.

    Messages of a Run require that Run to be admitted and running here. A Tool
    result links to the one stored call it answers; its *tool_results* facts
    record how the call ended, and a result without facts completed. An
    Assistant entry of a Run holds the output streamed so far, so it deletes
    that Run's stream draft. An Agent takeover moves the cursor floor past
    itself, so no earlier read cursor continues across it.
    """
    for message in messages:
        _store_codec.validate_appendable(message)
    facts = dict(tool_results or {})
    _store_codec.validate_tool_results(messages, facts)
    if not messages:
        return []
    state = _store_values._require_live(connection, address)
    session_key = int(state["session_key"])
    run_key = None
    if run_id is not None:
        run = connection.execute(
            "SELECT run_key, status, inherited FROM runs WHERE session_key = ? AND run_id = ?",
            (session_key, run_id),
        ).fetchone()
        if run is None or run["status"] != "running" or run["inherited"]:
            raise ChatSessionError("Messages require an admitted, running Run in this Session")
        run_key = int(run["run_key"])
    seq = int(state["next_seq"])
    floor = int(state["cursor_floor_seq"])
    keys: list[int] = []
    reply_target = _store_values.subagent_reply_target(state)
    for original in messages:
        message, serialized = _store_codec.storable(
            replace(original, subagent_reply_target=reply_target)
        )
        for receipt in message.completion_receipts:
            if receipt.startswith("subagent:"):
                connection.execute(
                    "DELETE FROM subagent_answer_handoffs WHERE parent_key = ? AND child_run_id = ?",
                    (session_key, receipt.removeprefix("subagent:")),
                )
            elif receipt.startswith("video:"):
                connection.execute(
                    "UPDATE session_video_jobs SET delivered = 1 WHERE id = ? AND run_key IN "
                    "(SELECT run_key FROM runs WHERE session_key = ?) AND delivered = 0",
                    (receipt.removeprefix("video:"), session_key),
                )
            elif receipt.startswith("terminal:"):
                connection.execute(
                    "DELETE FROM session_open_terminals WHERE session_key = ? AND terminal_id = ?",
                    (session_key, receipt.removeprefix("terminal:")),
                )
        entry_key, _ = _store_codec.insert_entry(
            connection, session_key, seq, message, serialized, run_key=run_key
        )
        if message.role == "tool":
            _store_codec.link_tool_result(
                connection,
                session_key,
                entry_key,
                message,
                run_key=run_key,
                assistant_message_id=assistant_message_id,
                facts=facts.get(str(original.tool_call_id)),
            )
        elif message.role == "agent_takeover":
            floor = seq + 1
        keys.append(entry_key)
        seq += 1
    if run_key is not None and any(
        message.role == "assistant" and not message.programmatic for message in messages
    ):
        connection.execute("DELETE FROM run_stream_drafts WHERE run_key = ?", (run_key,))
    # The cursor must anchor the stored id, including any Unicode repairs.
    last = message
    connection.execute(
        "UPDATE sessions SET next_seq = ?, last_activity_at = ?, last_entry_id = ?, "
        "cursor_floor_seq = ?, history_revision = history_revision + 1, "
        "state_revision = state_revision + 1 WHERE session_key = ?",
        (
            seq,
            _store_values._timestamp(last.timestamp, "Message timestamp"),
            last.id,
            floor,
            session_key,
        ),
    )
    return keys


def _detach_session(connection: sqlite3.Connection, session_key: int) -> None:
    """Prepare deleting one Session: descendants stop depending on it.

    Every descendant receives its own copy of what it inherits from the
    Session. The canonical deletion and lineage triggers record search changes.
    Deleting the ``sessions`` row afterwards cascades the rest.
    """
    descendants: dict[int, list[_store_lineage.ViewRange]] = {}
    for descendant_key, from_seq, upto_seq, as_of_seq in connection.execute(
        "SELECT session_key, from_seq, upto_seq, as_of_seq FROM session_lineage "
        "WHERE ancestor_key = ? ORDER BY session_key, from_seq",
        (session_key,),
    ):
        descendants.setdefault(descendant_key, []).append(
            _store_lineage.ViewRange(session_key, from_seq, upto_seq, as_of_seq)
        )
    for descendant_key, ranges in descendants.items():
        _store_copies.copy_entries(connection, target_key=descendant_key, ranges=ranges)
        connection.execute(
            "DELETE FROM session_lineage WHERE session_key = ? AND ancestor_key = ?",
            (descendant_key, session_key),
        )
        connection.execute(
            "UPDATE sessions SET history_revision = history_revision + 1, "
            "cursor_floor_revision = history_revision + 1, "
            "state_revision = state_revision + 1 WHERE session_key = ?",
            (descendant_key,),
        )
    connection.execute("DELETE FROM session_lineage WHERE session_key = ?", (session_key,))


def delete_session(connection: sqlite3.Connection, session_key: int) -> None:
    """Delete one Session generation with everything it owns.

    Forks that inherit from it first receive their own copies, then deleting
    the row cascades, and prompt blobs no other Session pins go with it.
    """
    blob_keys = _store_prompts.session_blob_keys(connection, session_key)
    _detach_session(connection, session_key)
    connection.execute(
        "INSERT INTO store_meta (key, value) "
        f"VALUES ('run_key_floor', {_store_values.RUN_KEY_HIGH_WATER}) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
    )
    connection.execute("DELETE FROM sessions WHERE session_key = ?", (session_key,))
    _store_prompts.delete_unreferenced_blobs(connection, blob_keys)


def review_forks(
    connection: sqlite3.Connection, session_key: int, *, idle: bool = False, recursive: bool = True
) -> list[sqlite3.Row]:
    """The live review forks that follow one Session, oldest first.

    A review fork of a review fork follows too. Rows carry ``session_key`` and
    the address columns. With ``idle``, a fork with a running Run is left out
    with what follows it: archive and delete leave a review in flight live and
    whole, and only an admission guard that missed it lets one through.
    """
    running = (
        " AND NOT EXISTS (SELECT 1 FROM runs AS r "
        "WHERE r.session_key = f.session_key AND r.status = 'running')"
        if idle
        else ""
    )
    direct = "" if recursive else " AND p.session_key = ?"
    return list(
        connection.execute(
            "WITH RECURSIVE followers (session_key) AS (SELECT ? UNION "
            "SELECT f.session_key FROM followers AS t "
            "JOIN sessions AS p ON p.session_key = t.session_key "
            f"JOIN sessions AS f ON {_store_values._review_fork_of('f', 'p')} "
            f"WHERE f.state = 'live'{running}{direct}) "
            "SELECT s.session_key, s.project_id, s.agent_id, s.session_id "
            "FROM followers AS t JOIN sessions AS s ON s.session_key = t.session_key "
            "WHERE s.session_key <> ? ORDER BY s.session_key",
            (session_key, session_key) if recursive else (session_key, session_key, session_key),
        )
    )


def review_fork_addresses(
    connection: sqlite3.Connection, address: SessionAddress, *, recursive: bool = True
) -> tuple[SessionAddress, ...]:
    """The addresses of one live Session's live review forks, oldest first."""
    state = _store_values._require_live(connection, address)
    return tuple(
        _store_values._address(row)
        for row in review_forks(connection, int(state["session_key"]), recursive=recursive)
    )


def discard_unused(
    connection: sqlite3.Connection, address: SessionAddress, generation_id: str
) -> bool:
    """Atomically compensate a creation, never a replacement or a used Session."""
    state = _store_values._find_live(connection, address)
    if state is None or state["generation_id"] != generation_id or state["next_seq"] != 0:
        return False
    session_key = int(state["session_key"])
    if (
        connection.execute(
            "SELECT 1 FROM runs WHERE session_key = ? LIMIT 1", (session_key,)
        ).fetchone()
        is not None
    ):
        return False
    _store_values._reject_owner_managed_mutation(connection, state)
    delete_session(connection, session_key)
    return True


def delete(
    connection: sqlite3.Connection,
    address: SessionAddress,
    *,
    expected_generation_id: str | None = None,
) -> None:
    """Delete one live Session after its idle live review forks, newest first."""
    state = _store_values._require_live(
        connection, address, expected_generation_id=expected_generation_id
    )
    _store_values._reject_owner_managed_mutation(connection, state)
    session_key = int(state["session_key"])
    for row in reversed(review_forks(connection, session_key, idle=True)):
        delete_session(connection, int(row["session_key"]))
    delete_session(connection, session_key)

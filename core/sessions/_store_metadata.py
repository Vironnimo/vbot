"""Read and persist the Session metadata facade, including its managed fields."""
# ruff: noqa: E501

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from core.chat.errors import ChatSessionError
from core.sessions._store_values import (
    _SUBAGENT_PARENT_FIELDS,
    JsonObject,
    _json_from_payload,
    _json_object,
    _json_value_from_payload,
    _metadata_row,
    _state_by_key,
    _subagent_parent_columns,
    _subagent_parent_from_state,
)
from core.sessions._store_visibility import (
    _EPHEMERAL_KEY,
    _RUN_KINDS_KEY,
    _SUBAGENT_FLAG_KEY,
    _SUBAGENT_PARENT_KEY,
    _session_list_visibility_mask,
    capture_temporary_origins,
)

# Metadata facade keys stored in dedicated columns.
_TITLE_KEYS = ("title", "auto_title")
_CHANNEL_KEYS = ("source_channel_id", "platform", "platform_conv_id")
_AUTO_TITLE_INITIALIZED_KEY = "auto_title_initialized"
_COMPACTION_POLICY_KEY = "compaction_policy"
_AGENT_OVERRIDES_KEY = "agent_overrides"
# Facade keys derived from relations or fixed at creation; a write may repeat
# but never change them.
_FORK_SOURCE_KEY = "fork_source"
_WORKING_PROJECT_KEY = "working_project_id"
_SSH_DIRECTORY_KEY = "ssh_directory"
_MANAGED_KEYS = (_FORK_SOURCE_KEY, _RUN_KINDS_KEY, _WORKING_PROJECT_KEY, _SSH_DIRECTORY_KEY)


# Prompt state has dedicated Session APIs and never enters open metadata.
_PROMPT_STATE_KEYS = frozenset({"seen_skills", "prompt_cache_affinity_id"})
_PROMPT_PIN_KEY_PREFIX = "pinned_"
# Column names a metadata write assigns, in ``_MetadataStorage.columns`` order.
_METADATA_WRITE_COLUMNS = (
    "title",
    "auto_title",
    "auto_title_initialized",
    "source_channel_id",
    "platform",
    "platform_conv_id",
    "is_subagent",
    *(column for _key, column in _SUBAGENT_PARENT_FIELDS),
    "compaction_policy_json",
    "agent_overrides_json",
    "metadata_json",
    "list_visibility_mask",
)


@dataclass(frozen=True)
class _MetadataStorage:
    """The persisted form of one metadata facade value."""

    columns: tuple[Any, ...]


def _is_reserved_prompt_key(key: str) -> bool:
    return key in _PROMPT_STATE_KEYS or key.startswith(_PROMPT_PIN_KEY_PREFIX)


def _optional_text_value(metadata: JsonObject, key: str) -> str | None:
    value = metadata.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ChatSessionError(f"Session metadata {key} must be a string")
    return value


def _session_metadata_storage(metadata: JsonObject, derived: JsonObject) -> _MetadataStorage:
    """Split the metadata facade into its columns and the open metadata object.

    *derived* holds the current managed values (``fork_source``, ``run_kinds``
    and ``working_project_id``); a write may repeat them but not change them.
    Prompt state keys are rejected: they have dedicated Session APIs.
    """
    if not isinstance(metadata, dict):
        raise ChatSessionError("session metadata must be an object")
    residual = dict(metadata)
    for key in _MANAGED_KEYS:
        if key in residual and residual.pop(key) != derived.get(key):
            raise ChatSessionError(f"Session metadata {key} is managed by Sessions")
    reserved = sorted(key for key in residual if _is_reserved_prompt_key(key))
    if reserved:
        raise ChatSessionError(
            "Session prompt state has dedicated APIs, not metadata: " + ", ".join(reserved)
        )
    titles = tuple(_optional_text_value(residual, key) for key in _TITLE_KEYS)
    channels = tuple(_optional_text_value(residual, key) for key in _CHANNEL_KEYS)
    initialized = residual.get(_AUTO_TITLE_INITIALIZED_KEY)
    if initialized is not None and not isinstance(initialized, bool):
        raise ChatSessionError("Session metadata auto_title_initialized must be a boolean")
    subagent = residual.get(_SUBAGENT_FLAG_KEY)
    if subagent is not None and not isinstance(subagent, bool):
        raise ChatSessionError("Session metadata is_subagent_session must be a boolean")
    ephemeral = residual.get(_EPHEMERAL_KEY)
    if ephemeral is not None and not isinstance(ephemeral, bool):
        raise ChatSessionError("Session metadata ephemeral must be a boolean")
    parent = _subagent_parent_columns(residual.get(_SUBAGENT_PARENT_KEY))
    policy = residual.get(_COMPACTION_POLICY_KEY)
    if policy is not None and not isinstance(policy, dict):
        raise ChatSessionError("Session metadata compaction_policy must be an object")
    overrides = residual.get(_AGENT_OVERRIDES_KEY)
    if overrides is not None and not isinstance(overrides, dict):
        raise ChatSessionError("Session metadata agent_overrides must be an object")
    for key in (
        *_TITLE_KEYS,
        *_CHANNEL_KEYS,
        _AUTO_TITLE_INITIALIZED_KEY,
        _SUBAGENT_FLAG_KEY,
        _SUBAGENT_PARENT_KEY,
        _COMPACTION_POLICY_KEY,
        _AGENT_OVERRIDES_KEY,
    ):
        residual.pop(key, None)
    visibility = dict(metadata)
    visibility[_RUN_KINDS_KEY] = derived.get(_RUN_KINDS_KEY)
    return _MetadataStorage(
        (
            *titles,
            int(initialized is True),
            *channels,
            int(subagent is True),
            *parent,
            None if policy is None else _json_object(policy, "compaction policy"),
            None if not overrides else _json_object(overrides, "agent overrides"),
            _json_object(residual, "session metadata"),
            _session_list_visibility_mask(visibility),
        )
    )


def is_side_chat(state: sqlite3.Row) -> bool:
    """The fork retains its marker even if the source generation is deleted."""
    return (
        state["fork_point_seq"] is not None
        and json.loads(state["metadata_json"]).get("side_chat") is True
    )


def title_source_floor(state: sqlite3.Row) -> int:
    """Side chats take their title from their own conversation."""
    return int(state["fork_point_seq"]) if is_side_chat(state) else 0


def _working_project_from_state(state: sqlite3.Row | Mapping[str, Any]) -> str | None:
    """Return the Project one Session row works in: its address Project, else its own."""
    if state["project_id"]:
        return str(state["project_id"])
    value = state["working_project_id"]
    return None if value is None else str(value)


def _derived_metadata_from_state(state: sqlite3.Row) -> JsonObject:
    """Return the managed facade values of one metadata row."""
    derived: JsonObject = {}
    working_project_id = _working_project_from_state(state)
    if working_project_id is not None:
        derived[_WORKING_PROJECT_KEY] = working_project_id
    if state["ssh_directory_json"] is not None:
        derived[_SSH_DIRECTORY_KEY] = _json_from_payload(
            state["ssh_directory_json"], "Session SSH directory"
        )
    if state["fork_parent_session_id"] is not None:
        derived[_FORK_SOURCE_KEY] = {
            "agent_id": str(state["fork_parent_agent_id"]),
            "session_id": str(state["fork_parent_session_id"]),
            "project_id": str(state["fork_parent_project_id"]) or None,
            "forked_at": str(state["forked_at"]),
        }
    run_kinds = _json_value_from_payload(
        str(state["run_kinds_json"] or "[]"), "Session run kinds", list
    )
    if run_kinds:
        derived[_RUN_KINDS_KEY] = sorted(run_kinds)
    return derived


def _session_metadata_from_state(state: sqlite3.Row) -> JsonObject:
    """Build the metadata facade from a state row with derived metadata columns."""
    metadata = _json_from_payload(str(state["metadata_json"]), "session metadata")
    for key in _TITLE_KEYS + _CHANNEL_KEYS:
        if state[key] is not None:
            metadata[key] = str(state[key])
    if state["auto_title_initialized"]:
        metadata[_AUTO_TITLE_INITIALIZED_KEY] = True
    if state["is_subagent"]:
        metadata[_SUBAGENT_FLAG_KEY] = True
    parent = _subagent_parent_from_state(state)
    if parent is not None:
        metadata[_SUBAGENT_PARENT_KEY] = parent
    if state["compaction_policy_json"] is not None:
        metadata[_COMPACTION_POLICY_KEY] = _json_from_payload(
            str(state["compaction_policy_json"]), "Session compaction policy"
        )
    if state["agent_overrides_json"] is not None:
        metadata[_AGENT_OVERRIDES_KEY] = _json_from_payload(
            str(state["agent_overrides_json"]), "Session agent overrides"
        )
    metadata.pop(_SSH_DIRECTORY_KEY, None)
    metadata.update(_derived_metadata_from_state(state))
    return metadata


def _metadata_storage_of(state: sqlite3.Row) -> _MetadataStorage:
    """Return the metadata storage one Session row currently holds."""
    return _MetadataStorage(tuple(state[column] for column in _METADATA_WRITE_COLUMNS))


# Set when this thread's write transaction rewrote a Session's metadata
# storage; ``SessionStore`` advances its metadata revision once it ends.
_metadata_storage_written = threading.local()


def take_metadata_storage_written() -> bool:
    """Whether this thread wrote metadata storage since the last call; resets it."""
    written = bool(getattr(_metadata_storage_written, "value", False))
    _metadata_storage_written.value = False
    return written


def _write_metadata_storage(
    connection: sqlite3.Connection, session_key: int, storage: _MetadataStorage
) -> None:
    _metadata_storage_written.value = True
    previous = _state_by_key(connection, session_key)
    parent_columns = tuple(column for _key, column in _SUBAGENT_PARENT_FIELDS)
    parent = tuple(
        storage.columns[_METADATA_WRITE_COLUMNS.index(column)] for column in parent_columns
    )
    old_parent = tuple(previous[column] for column in parent_columns)
    generation = previous["subagent_parent_generation_id"]
    if parent != old_parent:
        values = dict(zip(parent_columns, parent, strict=True))
        row = connection.execute(
            "SELECT generation_id FROM sessions WHERE project_id = ? AND agent_id = ? "
            "AND session_id = ? AND state = 'live'",
            (
                values["subagent_parent_project_id"] or "",
                values["subagent_parent_agent_id"],
                values["subagent_parent_session_id"],
            ),
        ).fetchone()
        # Empty means an explicitly written link with no provable Parent, not a
        # legacy link that a migration may still identify.
        generation = (
            None if all(value is None for value in parent) else ("" if row is None else row[0])
        )
    connection.execute(
        "UPDATE sessions SET "
        + ", ".join(f"{column} = ?" for column in _METADATA_WRITE_COLUMNS)
        + ", subagent_parent_generation_id = ?, state_revision = state_revision + 1 WHERE session_key = ?",
        (*storage.columns, generation, session_key),
    )
    if generation and parent != old_parent:
        capture_temporary_origins(connection, child_key=session_key)


def _refresh_visibility(connection: sqlite3.Connection, session_key: int) -> None:
    """Recompute the list visibility mask after a relation it reads changed."""
    row = _metadata_row(connection, session_key)
    mask = _session_list_visibility_mask(_session_metadata_from_state(row))
    if mask != int(row["list_visibility_mask"]):
        connection.execute(
            "UPDATE sessions SET list_visibility_mask = ? WHERE session_key = ?",
            (mask, session_key),
        )

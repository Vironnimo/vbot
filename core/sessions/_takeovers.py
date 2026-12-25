"""Durable follow-up for a committed Agent Takeover in the Session database."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from core.computers.ssh import SshDirectory
from core.sessions import _store_attachments, _store_values
from core.sessions._types import SessionAddress
from core.utils.surrogates import replace_lone_surrogates

if TYPE_CHECKING:
    from core.secrets.store import SecretStore

type CurrentSelection = tuple[str | None, str | None, str]
TAKEOVER_TASK_INPUT_PREFIX = "takeover "
_TASK_PURPOSE = "session-takeover-task/1"


@dataclass(frozen=True)
class SessionTakeover:
    """A move's immutable origin, expected destination and remaining request."""

    operation_id: str
    source: SessionAddress
    target: SessionAddress
    source_incarnation: str | None
    target_selection: CurrentSelection | None
    task: str | None = field(repr=False)
    reply_surface: str
    ssh_authority: bool | SshDirectory = False


@dataclass(frozen=True)
class PendingSessionTakeover:
    takeover: SessionTakeover
    generation_id: str
    at_destination: bool
    sealed_task: str | None = field(default=None, repr=False)


def seal_task(secrets: SecretStore, operation_id: str, task: str) -> str:
    return secrets.seal_data(
        replace_lone_surrogates(task).encode("utf-8"), purpose=_TASK_PURPOSE, identity=operation_id
    )


def open_task(secrets: SecretStore, pending: PendingSessionTakeover) -> str | None:
    if pending.sealed_task is None:
        return None
    return secrets.open_data(
        pending.sealed_task, purpose=_TASK_PURPOSE, identity=pending.takeover.operation_id
    ).decode("utf-8")


def record(
    connection: sqlite3.Connection,
    session_key: int,
    takeover: SessionTakeover,
    sealed_task: str | None,
) -> None:
    target_selection = takeover.target_selection or (None, None, None)
    connection.execute(
        "INSERT INTO session_takeovers (operation_id, session_key, source_project_id, "
        "source_agent_id, source_session_id, target_project_id, target_agent_id, target_session_id,"
        " source_incarnation, target_created_at, target_updated_at, target_current_session_id, "
        "sealed_task, reply_surface, ssh_authority_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            takeover.operation_id,
            session_key,
            *_store_values._scope(takeover.source),
            *_store_values._scope(takeover.target),
            takeover.source_incarnation,
            *target_selection,
            sealed_task,
            takeover.reply_surface,
            json.dumps(
                takeover.ssh_authority.to_dict()
                if isinstance(takeover.ssh_authority, SshDirectory)
                else takeover.ssh_authority
            ),
        ),
    )
    if takeover.task is not None:
        connection.executemany(
            "INSERT INTO session_takeover_attachments (session_key, attachment_id) VALUES (?, ?)",
            ((session_key, item) for item in _store_attachments.attachment_ids(takeover.task)),
        )


def pending(connection: sqlite3.Connection) -> tuple[PendingSessionTakeover, ...]:
    result = []
    for row in connection.execute(
        "SELECT t.operation_id, t.source_project_id, t.source_agent_id, t.source_session_id, "
        "t.source_incarnation, t.target_project_id, t.target_agent_id, t.target_session_id, "
        "t.target_created_at, t.target_updated_at, t.target_current_session_id, "
        "t.sealed_task, t.reply_surface, t.ssh_authority_json, s.generation_id, s.state, "
        "s.project_id, s.agent_id, s.session_id "
        "FROM session_takeovers AS t JOIN sessions AS s USING (session_key) "
        "ORDER BY t.session_key"
    ):
        source = SessionAddress(
            row["source_project_id"] or None, row["source_agent_id"], row["source_session_id"]
        )
        target = SessionAddress(
            row["target_project_id"] or None, row["target_agent_id"], row["target_session_id"]
        )
        selection = (
            (row["target_created_at"], row["target_updated_at"], row["target_current_session_id"])
            if row["target_current_session_id"] is not None
            else None
        )
        raw_authority = json.loads(row["ssh_authority_json"] or "false")
        authority = (
            SshDirectory.from_dict(raw_authority)
            if isinstance(raw_authority, dict)
            else raw_authority is True
        )
        result.append(
            PendingSessionTakeover(
                SessionTakeover(
                    row["operation_id"],
                    source,
                    target,
                    row["source_incarnation"],
                    selection,
                    None,
                    row["reply_surface"],
                    authority,
                ),
                row["generation_id"],
                row["state"] == "live" and _store_values._address(row) == target,
                row["sealed_task"],
            )
        )
    return tuple(result)


def pending_current_repair(
    connection: sqlite3.Connection, agent_id: str, session_id: str, incarnation: str | None
) -> bool:
    """Match the original source only while its moved generation is live at the destination."""
    return (
        connection.execute(
            "SELECT 1 FROM session_takeovers AS t JOIN sessions AS s USING (session_key) "
            "WHERE t.source_project_id = '' AND t.source_agent_id = ? AND t.source_session_id = ? "
            "AND t.source_incarnation IS ? AND s.state = 'live' "
            "AND s.project_id = t.target_project_id AND s.agent_id = t.target_agent_id "
            "AND s.session_id = t.target_session_id "
            "AND NOT EXISTS (SELECT 1 FROM sessions AS live WHERE live.state = 'live' "
            "AND live.project_id = '' AND live.agent_id = t.source_agent_id "
            "AND live.session_id = t.source_session_id) LIMIT 1",
            (agent_id, session_id, incarnation),
        ).fetchone()
        is not None
    )


def complete(connection: sqlite3.Connection, operation_id: str) -> None:
    connection.execute("DELETE FROM session_takeovers WHERE operation_id = ?", (operation_id,))


def owns_task(connection: sqlite3.Connection, session_key: int, input_id: str) -> bool:
    if not input_id.startswith(TAKEOVER_TASK_INPUT_PREFIX):
        return False
    return (
        connection.execute(
            "SELECT 1 FROM session_takeovers WHERE session_key = ? AND operation_id = ?",
            (session_key, input_id.removeprefix(TAKEOVER_TASK_INPUT_PREFIX)),
        ).fetchone()
        is not None
    )

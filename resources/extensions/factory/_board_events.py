"""Board obligations share the assignment's transaction and delivery scheduler."""

from __future__ import annotations

import sqlite3

from core.extensions.databases import Database
from core.utils.timestamps import utc_now_timestamp

from ._board_read import Json, discussion, membership, published_entry
from ._returns import enqueue
from .store import FactoryError

_EVENTS = {
    "commission": (
        "An independent proposal was requested. "
        "Read the brief with factory_board, then submit your proposal or decline."
    ),
    "ready": (
        "The proposal round finished. Read the revisions and gaps with factory_board before reveal."
    ),
    "cutoff": (
        "The proposal cutoff passed. "
        "Read the available revisions and missing responses with factory_board."
    ),
    "invite": "You were invited to a discussion. Read its purpose with factory_board.",
    "reveal": (
        "The selected proposals were published together. "
        "Use factory_board to compare them and discuss the trade-offs."
    ),
    "post": "A participant posted feedback for you. Read the entry with factory_board.",
}
_PENDING_ROUNDS = """
 FROM factory_discussions d JOIN factory_assignments a ON d.assignment_id=a.id
 JOIN native_factories f ON a.factory_id=f.id
 WHERE d.state='independent' AND d.ready=0 AND a.state='active' AND f.state='active'
"""


def notify(
    conn: sqlite3.Connection, item: Json, participant_id: str, event: str, entry_id: str = ""
) -> bool:
    """No post text is ever copied to a queued notification."""
    # A worker can be stopped during an assignment pause. Keep the Leader wake
    # pending until resume, when delivery will recheck live authorization.
    if event in {"cutoff", "ready"}:
        member = dict(
            conn.execute(
                "SELECT grant_id FROM factory_discussion_members WHERE discussion_id=? "
                "AND participant_id=? AND status='leader'",
                (item["id"], participant_id),
            ).fetchone()
        )
    else:
        member = membership(conn, item, participant_id)
    if event == "post":
        # Independent of the transport's batching. Even an active pair of participants
        # cannot keep starting one another forever with acknowledgements.
        if member["notices"] >= 4:
            return False
        conn.execute(
            "UPDATE factory_discussion_members SET notices=notices+1 "
            "WHERE discussion_id=? AND participant_id=?",
            (item["id"], participant_id),
        )
    payload = {"discussion_id": item["id"], "event": _EVENTS[event]}
    if entry_id:
        payload["entry_id"] = entry_id
    source = f"board:{item['id']}:{member['grant_id']}:{event}:{entry_id}"
    return enqueue(
        conn,
        factory_id=item["factory_id"],
        assignment_id=item["assignment_id"],
        participant_id=participant_id,
        source=source,
        payload=payload,
    )


def board_delivery_allowed(conn: sqlite3.Connection, participant_id: str, source_id: str) -> bool:
    """Membership is checked again for the exact invitation when a return is delivered."""
    parts = source_id.split(":")
    if len(parts) != 4:
        return False
    identifier, grant_id, event, entry_id = parts
    row = conn.execute(
        "SELECT assignment_id FROM factory_discussions WHERE id=?", (identifier,)
    ).fetchone()
    if not row or event not in _EVENTS:
        return False
    item = discussion(conn, row[0], identifier)
    try:
        member = membership(conn, item, participant_id)
        if str(member["grant_id"]) != grant_id:
            return False
        if event == "commission":
            return bool(
                item["state"] == "independent"
                and member["status"] == "invited"
                and item["cutoff"] > utc_now_timestamp()
            )
        if event in {"cutoff", "ready"}:
            return bool(
                item["state"] == "independent" and participant_id == item["leader_participant_id"]
            )
        if event == "post":
            published_entry(conn, item, entry_id, member["history_after"])
        return bool(item["state"] == "discussion")
    except FactoryError:
        return False


def waiting_on_round(conn: sqlite3.Connection, assignment_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM factory_discussions WHERE assignment_id=? AND state='independent' "
            "AND ready=0 LIMIT 1",
            (assignment_id,),
        ).fetchone()
        is not None
    )


def ready(conn: sqlite3.Connection, item: Json, *, expired: bool = False) -> None:
    updated = conn.execute(
        "UPDATE factory_discussions SET ready=1 WHERE id=? AND state='independent' "
        "AND ready=0 AND NOT EXISTS (SELECT 1 FROM factory_discussion_members "
        "WHERE discussion_id=? AND status='invited')",
        (item["id"], item["id"]),
    )
    if updated.rowcount:
        notify(conn, item, item["leader_participant_id"], "cutoff" if expired else "ready")


def missing_proposal(conn: sqlite3.Connection, participant_id: str, reason: str) -> None:
    """A normal final answer is not a private submission. Never forward its contents."""
    row = conn.execute(
        "SELECT d.assignment_id,d.id FROM factory_discussion_members m "
        "JOIN factory_discussions d ON d.id=m.discussion_id WHERE m.participant_id=? "
        "AND d.state='independent' AND m.status='invited'",
        (participant_id,),
    ).fetchone()
    if row:
        status = {"success": "missing", "cancelled": "cancelled", "error": "failed"}.get(
            reason, "unavailable"
        )
        conn.execute(
            "UPDATE factory_discussion_members SET status=? "
            "WHERE participant_id=? AND discussion_id=?",
            (status, participant_id, row[1]),
        )
        ready(conn, discussion(conn, row[0], row[1]))


async def next_cutoff(database: Database) -> str | None:
    def read(conn: sqlite3.Connection) -> str | None:
        row = conn.execute("SELECT MIN(d.cutoff)" + _PENDING_ROUNDS).fetchone()
        return row[0] if row else None

    return await database.read_async(read)


async def expire_rounds(database: Database) -> list[str]:
    def expire(conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute(
            "SELECT d.assignment_id,d.id" + _PENDING_ROUNDS + " AND d.cutoff<=?",
            (utc_now_timestamp(),),
        ).fetchall()
        changed: set[str] = set()
        for assignment_id, identifier in rows:
            # Awaiting admission at cutoff is a scheduling gap, never evidence of a failed Model.
            conn.execute(
                "UPDATE factory_discussion_members SET status=CASE WHEN EXISTS ("
                "SELECT 1 FROM native_executions e WHERE e.kind='participant' "
                "AND e.scope_id=factory_discussion_members.participant_id "
                "AND coalesce(json_extract(e.body_json,'$.runtime.run_id'),'')!='') "
                "THEN 'overdue' ELSE 'not_started' END "
                "WHERE discussion_id=? AND status='invited'",
                (identifier,),
            )
            ready(conn, discussion(conn, assignment_id, identifier), expired=True)
            changed.add(assignment_id)
        return sorted(changed)

    return await database.write_async(expire)

"""Durable Factory handoffs. Producers enqueue inside the write that creates the obligation.

The logical recipient survives Session replacement. A frozen batch belongs to one
native execution until its exact carrier is acknowledged or positively abandoned.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from core.utils.ids import new_id
from core.utils.timestamps import utc_now_timestamp

from ._native_records import _dump, _error, _get, _insert, _new_id, _save

type Json = dict[str, Any]

SCHEMA_SQL = """
CREATE TABLE factory_returns (
 id INTEGER PRIMARY KEY,
 factory_id TEXT NOT NULL REFERENCES native_factories(id),
 assignment_id TEXT NOT NULL DEFAULT '',
 participant_id TEXT NOT NULL DEFAULT '',
 source TEXT NOT NULL,
 payload_json TEXT NOT NULL,
 job_run_id TEXT NOT NULL DEFAULT '',
 review INTEGER NOT NULL DEFAULT 0,
 state TEXT NOT NULL,
 topic_id TEXT NOT NULL DEFAULT '',
 execution_id TEXT NOT NULL DEFAULT '',
 receipt TEXT NOT NULL DEFAULT '',
 run_id TEXT NOT NULL DEFAULT '',
 retries INTEGER NOT NULL DEFAULT 0,
 reason TEXT NOT NULL DEFAULT '',
 disposition TEXT NOT NULL DEFAULT '',
 transferred_to TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL,
 UNIQUE(factory_id, source, participant_id)
) STRICT;
CREATE INDEX factory_returns_progress ON factory_returns(assignment_id,state,participant_id);
CREATE INDEX factory_returns_delivery ON factory_returns(receipt,state);
CREATE INDEX factory_returns_attempt ON factory_returns(execution_id,run_id);
CREATE INDEX factory_returns_ready ON factory_returns(state,id)
 WHERE state IN ('pending','bound','reviewing');
CREATE UNIQUE INDEX factory_returns_review ON factory_returns(job_run_id) WHERE review=1;
CREATE INDEX factory_returns_inbox ON factory_returns(factory_id,review,state);
CREATE TABLE factory_settlements (
 execution_id TEXT NOT NULL REFERENCES native_executions(id),
 turn TEXT NOT NULL, outcome TEXT NOT NULL, PRIMARY KEY(execution_id,turn)
) STRICT;
"""


def enqueue(
    connection: sqlite3.Connection,
    *,
    factory_id: str,
    assignment_id: str = "",
    participant_id: str = "",
    source: str,
    payload: Json,
    review: bool = False,
) -> bool:
    job_run_id = payload.get("job_run_id") or ""
    if assignment_id:
        assignment = connection.execute(
            "SELECT leader_participant_id, state FROM factory_assignments WHERE id=? AND "
            "factory_id=?",
            (assignment_id, factory_id),
        ).fetchone()
        if not assignment or assignment[1] == "stopped":
            return False
        participant_id = participant_id or assignment[0]
        if not connection.execute(
            "SELECT 1 FROM factory_participants WHERE id=? AND assignment_id=? AND "
            "factory_id=? AND state='active'",
            (participant_id, assignment_id, factory_id),
        ).fetchone():
            return False
        review = False
    elif not (review and job_run_id and not participant_id):
        raise _error("invalid_recipient", "Select an assignment or a completed Job Run.")
    return bool(
        connection.execute(
            "INSERT INTO "
            "factory_returns(factory_id,assignment_id,participant_id,source,payload_json,"
            "job_run_id,review,state,created_at) VALUES(?,?,?,?,?,?,?,'pending',?) "
            "ON CONFLICT DO NOTHING",
            (
                factory_id,
                assignment_id,
                participant_id,
                source,
                _dump(payload),
                job_run_id,
                int(review),
                utc_now_timestamp(),
            ),
        ).rowcount
    )


def retire(connection: sqlite3.Connection, assignment_id: str, participant_id: str = "") -> None:
    if assignment_id:
        connection.execute(
            "UPDATE factory_returns SET state='retired' WHERE assignment_id=? "
            "AND (?='' OR participant_id=?) AND state IN ('pending','bound')",
            (assignment_id, participant_id, participant_id),
        )


def resolve_review(
    connection: sqlite3.Connection,
    factory_id: str,
    job_run_id: str,
    disposition: str,
    assignment_id: str = "",
    *,
    topic_id: str = "",
) -> bool:
    row = connection.execute(
        "SELECT id,state,disposition,transferred_to FROM factory_returns "
        "WHERE factory_id=? AND job_run_id=? AND review=1 AND topic_id=?",
        (factory_id, job_run_id, topic_id),
    ).fetchone()
    if not row:
        return False
    if row[1] == "resolved":
        return bool(row[2] == disposition and row[3] == assignment_id)
    if row[1] != "reviewing":
        return False
    connection.execute(
        "UPDATE factory_returns SET state='resolved',disposition=?,transferred_to=? WHERE id=?",
        (disposition, assignment_id, row[0]),
    )
    return True


def resume_review(connection: sqlite3.Connection, job_run_id: str) -> str:
    row = connection.execute(
        "UPDATE factory_returns SET state='pending',retries=0,reason='',topic_id='',"
        "execution_id='',receipt='',run_id='' WHERE review=1 AND job_run_id=? AND state='blocked' "
        "RETURNING factory_id",
        (job_run_id,),
    ).fetchone()
    if not row:
        raise _error("review_unavailable", "This review is no longer blocked. Refresh the Factory.")
    return str(row[0])


def reviews(connection: sqlite3.Connection, factory_id: str) -> list[Json]:
    return [
        dict(row)
        for row in connection.execute(
            "SELECT job_run_id,state,reason,json_extract(payload_json,'$.summary') AS summary "
            "FROM factory_returns WHERE factory_id=? AND review=1 AND state NOT IN "
            "('retired','resolved') "
            "ORDER BY id",
            (factory_id,),
        )
    ]


def review_sources(connection: sqlite3.Connection, execution: Json) -> list[str]:
    rows = connection.execute(
        "SELECT job_run_id,payload_json FROM factory_returns WHERE job_run_id!='' AND "
        "((execution_id=? AND run_id=?) OR (transferred_to!='' AND transferred_to="
        "(SELECT assignment_id FROM factory_participants WHERE id=?)))",
        (execution["id"], execution["runtime"].get("run_id"), execution["scope_id"]),
    )
    ids: set[str] = set()
    for run_id, raw in rows:
        ids.add(run_id)
        ids.update(json.loads(raw).get("review_sources", []))
    return sorted(ids)


def pin_reviews(connection: sqlite3.Connection, factory_id: str, topic_id: str) -> None:
    """Choose intake once, even when WIP delays the Leader's next turn."""
    connection.execute(
        "UPDATE factory_returns SET topic_id=? WHERE factory_id=? AND review=1 "
        "AND state='pending' AND topic_id=''",
        (topic_id, factory_id),
    )


def ready(connection: sqlite3.Connection) -> list[Json]:
    """Oldest work for each recipient, across all active Factories."""
    return [
        dict(r)
        for r in connection.execute(
            "SELECT "
            "r.id,r.factory_id,r.participant_id,r.assignment_id,r.review,r.topic_id,r.receipt,"
            "r.execution_id,r.state,r.job_run_id FROM factory_returns r JOIN "
            "native_factories f ON f.id=r.factory_id "
            "LEFT JOIN factory_assignments a ON a.id=r.assignment_id "
            "WHERE f.state='active' AND r.state IN ('pending','bound') AND "
            "(r.review=1 OR a.state='active') AND r.id=(SELECT min(x.id) FROM factory_returns x "
            "WHERE x.factory_id=r.factory_id AND x.participant_id=r.participant_id "
            "AND x.state IN ('pending','bound')) ORDER BY r.id"
        )
    ]


def _allowed(connection: sqlite3.Connection, row: sqlite3.Row) -> bool:
    if row["source"].startswith("board:"):
        from ._board import board_delivery_allowed

        return board_delivery_allowed(connection, row["participant_id"], row["source"][6:])
    return True


def retire_revoked(connection: sqlite3.Connection) -> None:
    obsolete = [
        row["id"]
        for row in connection.execute(
            "SELECT r.id,r.source,r.participant_id FROM factory_returns r "
            "JOIN factory_assignments a ON a.id=r.assignment_id AND a.state='active' "
            "JOIN native_factories f ON f.id=a.factory_id AND f.state='active' "
            "WHERE r.state='pending' AND r.source LIKE 'board:%'"
        )
        if not _allowed(connection, row)
    ]
    if obsolete:
        connection.executemany(
            "UPDATE factory_returns SET state='retired' WHERE id=?",
            [(identifier,) for identifier in obsolete],
        )


def can_deliver(connection: sqlite3.Connection, execution_id: str, receipt: str) -> bool:
    rows = connection.execute(
        "SELECT state,participant_id,source FROM factory_returns WHERE execution_id=? "
        "AND receipt=?",
        (execution_id, receipt),
    ).fetchall()
    return bool(rows) and all(row["state"] == "bound" and _allowed(connection, row) for row in rows)


def _delivery(connection: sqlite3.Connection, receipt: str) -> Json:
    row = connection.execute(
        "SELECT id FROM native_deliveries WHERE receipt=?", (receipt,)
    ).fetchone()
    return _get(connection, "delivery", row[0])


def abandon(connection: sqlite3.Connection, receipt: str) -> None:
    """Only before submission, or after the owner proved nothing was accepted."""
    delivery = _delivery(connection, receipt)
    if delivery["state"] != "pending":
        return
    _save(connection, "delivery", delivery, {"state": "retired"}, "factory", "retired")
    connection.execute(
        "UPDATE factory_returns SET state='pending',execution_id='',receipt='' WHERE "
        "receipt=? AND state='bound'",
        (receipt,),
    )


def bind(connection: sqlite3.Connection, first: Json, execution: Json) -> Json | None:
    from ._native_agent_text import handoff_input

    if first["state"] == "bound":
        receipt = first["receipt"]
        if can_deliver(connection, execution["id"], receipt):
            return dict(_delivery(connection, receipt)["payload"])
        abandon(connection, receipt)
    # A review belongs to one topic even if another intake was opened meanwhile.
    topic = execution["scope_id"] if first["review"] else ""
    rows = connection.execute(
        "SELECT id,source,participant_id,payload_json,review,retries,job_run_id FROM "
        "factory_returns WHERE factory_id=? AND participant_id=? "
        "AND state='pending' AND topic_id=? ORDER BY id LIMIT 12",
        (first["factory_id"], first["participant_id"], topic),
    ).fetchall()
    selected: list[int] = []
    items: list[Json] = []
    content = ""
    for row in rows:
        if not _allowed(connection, row):
            connection.execute(
                "UPDATE factory_returns SET state='retired' WHERE id=?", (row["id"],)
            )
            continue
        item = json.loads(row["payload_json"])
        if row["retries"] and item.get("kind") == "response":
            item["prior_delivery_uncertain"] = True
        if row["review"]:
            item = {
                "job_run_id": row["job_run_id"],
                "summary": item.get("summary", ""),
                "worker": item.get("member_id", ""),
                "already_delivered": bool(row["retries"]),
            }
        candidate = handoff_input([*items, item], review=bool(row["review"]))
        if selected and len(candidate) > 24000:
            break
        if len(candidate) > 24000:
            from ._native_agent_text import _bounded

            excerpt = _bounded(item, [16500])
            candidate = handoff_input([excerpt], review=bool(row["review"]))
            if item.get("kind") == "commission":
                candidate += "\nThe brief is excerpted. Report missing context to the Leader."
            elif row["review"]:
                candidate += "\nRead the complete Job Run with factory_jobs."
            else:
                candidate += "\nRead the full assignment with factory_assignments."
            selected.append(row["id"])
            content = candidate
            break
        selected.append(row["id"])
        items.append(item)
        content = candidate
    if not selected:
        return None
    receipt = new_id("fin")
    pending = {
        "id": receipt,
        "kind": "continuation"
        if execution["runtime"].get("run_id") or execution.get("input_id")
        else "initial",
        "content": content,
        "factory_return": True,
    }
    _insert(
        connection,
        "delivery",
        {
            "id": _new_id(connection, "fdl"),
            "receipt": receipt,
            "factory_id": first["factory_id"],
            "execution_id": execution["id"],
            "state": "pending",
            "payload": pending,
        },
        "factory",
    )
    connection.executemany(
        "UPDATE factory_returns SET state='bound',execution_id=?,receipt=?,topic_id=? WHERE id=?",
        [(execution["id"], receipt, topic, i) for i in selected],
    )
    return pending


def acknowledge(connection: sqlite3.Connection, execution: Json, pending: Json) -> None:
    receipt = pending["id"]
    delivery = _delivery(connection, receipt)
    if delivery["execution_id"] != execution["id"]:
        raise _error("stale_execution", "This handoff belongs to another Session.")
    if delivery["state"] != "pending":
        return
    _save(connection, "delivery", delivery, {"state": "acknowledged"}, "factory", "acknowledged")
    connection.execute(
        "UPDATE factory_returns SET state=CASE WHEN review=1 THEN 'reviewing' ELSE 'delivered' END,"
        "run_id=? WHERE receipt=? AND state='bound'",
        (execution["runtime"]["run_id"], receipt),
    )


def move_reviews(
    connection: sqlite3.Connection, old_run_id: str, new_run_id: str, execution_id: str
) -> None:
    """Keep delivered receipts with the continuation of the same root turn."""
    if old_run_id and new_run_id:
        connection.execute(
            "UPDATE factory_returns SET run_id=? WHERE run_id=? AND job_run_id!='' "
            "AND execution_id=? AND state IN ('reviewing','delivered')",
            (new_run_id, old_run_id, execution_id),
        )


_UNRESOLVED = (
    "UPDATE factory_returns SET state=CASE WHEN retries=0 THEN 'pending' ELSE 'blocked' END,"
    "retries=retries+1,reason='The Leader ended without resolving this review.',"
    "receipt='',execution_id='',run_id='' WHERE review=1 AND state='reviewing' "
)


def recover_closed_reviews(connection: sqlite3.Connection) -> None:
    # A boundary change closes the old Session without a terminal callback.
    # Preserve the topic and the retry budget of each affected obligation.
    connection.execute(
        _UNRESOLVED + "AND EXISTS (SELECT 1 FROM native_executions e "
        "WHERE e.id=factory_returns.execution_id AND e.state IN ('closed','failed','cancelled'))"
    )


def finish_reviews(connection: sqlite3.Connection, execution: Json, outcome: str) -> None:
    run = execution["runtime"].get("run_id") or ""
    if outcome == "cancelled":
        connection.execute(
            "UPDATE factory_returns SET state='retired' WHERE execution_id=? AND review=1 "
            "AND ((state='reviewing' AND run_id=?) OR state='bound')",
            (execution["id"], run),
        )
        return
    connection.execute(
        _UNRESOLVED + "AND execution_id=? AND run_id=?",
        (execution["id"], run),
    )

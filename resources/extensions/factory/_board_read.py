"""One visibility boundary for Board discovery, exact references and chronological pages."""

from __future__ import annotations

import sqlite3
from collections import Counter
from typing import Any

from core.chat import parse_bare_model

from .store import FactoryError

type Json = dict[str, Any]

# Session actors additionally need the live execution proof from native.actor.
_LIVE = """
 FROM factory_participants p
 JOIN native_members m ON m.id=p.member_id AND m.factory_id=p.factory_id
 JOIN factory_assignments a ON a.id=p.assignment_id AND a.factory_id=p.factory_id
 JOIN native_factories f ON f.id=a.factory_id
 WHERE a.state='active' AND f.state='active' AND p.state='active' AND m.state='active'
 AND json_extract(m.body_json,'$.agent_proof')=p.agent_proof
"""

_DISCUSSION = """
 SELECT d.id,d.assignment_id,d.purpose,d.state,d.cutoff,d.ready,d.brief_revision,d.revealed_at,
 d.invitations,a.factory_id,a.leader_participant_id
 FROM factory_discussions d JOIN factory_assignments a ON a.id=d.assignment_id
"""

_DENIED = "Use list for accessible discussions and read for visible entries."


def unavailable() -> FactoryError:
    return FactoryError("board_unavailable", _DENIED)


def live(conn: sqlite3.Connection, assignment_id: str, participant_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1" + _LIVE + " AND a.id=? AND p.id=?", (assignment_id, participant_id)
        ).fetchone()
        is not None
    )


def discussion(conn: sqlite3.Connection, assignment_id: str, discussion_id: str) -> Json:
    row = conn.execute(
        _DISCUSSION + " WHERE d.assignment_id=? AND d.id=?", (assignment_id, discussion_id)
    ).fetchone()
    if not row:
        raise unavailable()
    return dict(row)


def membership(conn: sqlite3.Connection, item: Json, participant_id: str) -> Json:
    row = conn.execute(
        "SELECT grant_id, history_after, status, notices FROM factory_discussion_members "
        "WHERE discussion_id=? AND participant_id=? AND active=1",
        (item["id"], participant_id),
    ).fetchone()
    if not row or not live(conn, item["assignment_id"], participant_id):
        raise unavailable()
    return dict(row)


def discussions(
    conn: sqlite3.Connection, assignment_id: str, participant_id: str, after: str
) -> Json:
    predicate = "d.assignment_id=?"
    params = [assignment_id]
    if participant_id:
        if not live(conn, assignment_id, participant_id):
            raise unavailable()
        predicate += (
            " AND EXISTS (SELECT 1 FROM factory_discussion_members m "
            "WHERE m.discussion_id=d.id AND m.participant_id=? AND m.active=1)"
        )
        params.append(participant_id)
    before = 0
    if after:
        row = conn.execute(
            f"SELECT sequence FROM factory_discussions d WHERE {predicate} AND d.id=?",
            (*params, after),
        ).fetchone()
        if not row:
            raise unavailable()
        before = row[0]
    rows = conn.execute(
        f"SELECT id,purpose,state,cutoff FROM factory_discussions d WHERE {predicate} "
        "AND (?=0 OR sequence<?) ORDER BY sequence DESC LIMIT 11",
        (*params, before, before),
    ).fetchall()
    return {
        "discussions": [dict(row) for row in rows[:10]],
        "next_after": rows[9]["id"] if len(rows) > 10 else "",
    }


def roster(conn: sqlite3.Connection, item: Json, *, include_inactive: bool = False) -> list[Json]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT m.participant_id,m.status,p.model,m.active FROM factory_discussion_members m "
            "JOIN factory_participants p ON m.participant_id=p.id WHERE discussion_id=? "
            "AND (m.active=1 OR ?) ORDER BY grant_id",
            (item["id"], include_inactive),
        )
    ]


def submissions(conn: sqlite3.Connection, item: Json) -> list[Json]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT id,author_id,model,kind FROM factory_contributions "
            "WHERE discussion_id=? AND kind IN ('proposal','decline') ORDER BY sequence",
            (item["id"],),
        )
    ]


def duplicate_models(entries: list[Json]) -> list[str]:
    by_author = {
        entry["author_id"]: parse_bare_model(entry["model"])
        for entry in entries
        if entry["kind"] == "proposal"
    }
    counts = Counter(by_author.values())
    return [model for model, count in counts.items() if model and count > 1]


def published_entry(
    conn: sqlite3.Connection, item: Json, entry_id: str, history_after: int
) -> Json:
    row = conn.execute(
        "SELECT id,published,author_id FROM factory_contributions "
        "WHERE discussion_id=? AND id=? AND published>?",
        (item["id"], entry_id, history_after),
    ).fetchone()
    if row is None:
        raise unavailable()
    return dict(row)


def _entries(
    conn: sqlite3.Connection,
    item: Json,
    *,
    private_author: str,
    history_after: int,
    after: str,
    entry_id: str,
    full: bool,
) -> Json:
    # Each cursor is the exact ID of a visible contribution. A raw sequence would
    # reveal hidden activity, and a private cursor cannot cross the reveal.
    where = "c.discussion_id=? AND "
    params: list[Any] = [item["id"]]
    if private_author:
        where += "c.author_id=? AND c.published IS NULL"
        params.append(private_author)
        position = "c.sequence"
    else:
        where += "c.published>?"
        params.append(history_after)
        position = "c.published"
    if after:
        row = conn.execute(
            f"SELECT {position} FROM factory_contributions c WHERE {where} AND c.id=?",
            (*params, after),
        ).fetchone()
        if row is None:
            raise unavailable()
        where += f" AND {position}>?"
        params.append(row[0])
    if entry_id:
        where += " AND c.id=?"
        params.append(entry_id)
    rows = conn.execute(
        "SELECT c.id,c.author_id,c.kind,c.created_at,c.run_id,c.model_request_id,c.model,"
        "c.generation_id,t.text,t.evidence,coalesce(r.id,'') AS reply_to, "
        "CASE WHEN ? OR length(q.text)<=280 THEN q.text "
        "ELSE substr(q.text,1,280)||'...' END AS quote, "
        "r.author_id AS quoted_author_id "
        "FROM factory_contributions c JOIN factory_contribution_text t ON c.id=t.entry_id "
        "LEFT JOIN factory_contributions r ON r.discussion_id=c.discussion_id "
        "AND r.id=c.reply_to AND r.published>? "
        "LEFT JOIN factory_contribution_text q ON r.id=q.entry_id "
        f"WHERE {where} ORDER BY {position} LIMIT 21",
        (full, history_after, *params),
    ).fetchall()
    if entry_id and not rows:
        raise unavailable()
    entries: list[Json] = []
    remaining = 24000
    for row in rows[:20]:
        remaining -= len(row["text"]) + len(row["evidence"])
        if not full and remaining < 0 and entries:
            break
        mentions = [
            r[0]
            for r in conn.execute(
                "SELECT participant_id FROM factory_mentions WHERE entry_id=?", (row["id"],)
            )
        ]
        entry = dict(row, mentions=mentions)
        if not entry["reply_to"]:
            entry.pop("quote")
            entry.pop("quoted_author_id")
        entries.append(entry)
    return {"entries": entries, "next_after": entries[-1]["id"] if len(rows) > len(entries) else ""}


def read(
    conn: sqlite3.Connection,
    item: Json,
    *,
    participant_id: str,
    after: str = "",
    entry_id: str = "",
    full: bool = False,
) -> Json:
    """An empty reader is reserved for the operator management projection."""
    history_after = -1
    if participant_id:
        history_after = membership(conn, item, participant_id)["history_after"]
    leader = not participant_id or participant_id == item["leader_participant_id"]
    private = bool(item["cutoff"] and not item["revealed_at"])
    result = {key: item[key] for key in ("id", "purpose", "state", "cutoff", "brief_revision")}
    if history_after == -1:
        brief = conn.execute(
            "SELECT brief,original,source_gap,criteria,evidence,gaps "
            "FROM factory_discussion_briefs WHERE discussion_id=?",
            (item["id"],),
        ).fetchone()
        result.update(dict(brief))
        result["revealed_at"] = item["revealed_at"]
    if leader or not private:
        members = roster(conn, item, include_inactive=leader)
        if history_after >= 0:
            members = [{"participant_id": p["participant_id"]} for p in members]
        result["participants"] = members
    if private and leader:
        if after or entry_id:
            raise unavailable()
        proposals = submissions(conn, item)
        result.update(
            ready=bool(item["ready"]),
            revisions=proposals,
            duplicate_models=duplicate_models(proposals),
            entries=[],
            next_after="",
        )
    else:
        result.update(
            _entries(
                conn,
                item,
                private_author=participant_id if private else "",
                history_after=history_after,
                after=after,
                entry_id=entry_id,
                full=full,
            )
        )
        if leader and item["revealed_at"]:
            result["duplicate_models"] = duplicate_models(
                [
                    dict(r)
                    for r in conn.execute(
                        "SELECT author_id,kind,model FROM factory_contributions "
                        "WHERE discussion_id=? AND published IS NOT NULL AND kind='proposal'",
                        (item["id"],),
                    )
                ]
            )
    return result

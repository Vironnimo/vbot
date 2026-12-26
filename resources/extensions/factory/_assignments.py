"""Assignment identity, its permanent participants and their execution history."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from core.extensions.databases import Database
from core.utils.ids import new_id
from core.utils.timestamps import utc_now_timestamp

from ._native_records import Json, _dump, _error, _get, _member, _revision, _text

SCHEMA_SQL = """
CREATE TABLE factory_assignments (
 id TEXT PRIMARY KEY, factory_id TEXT NOT NULL REFERENCES native_factories(id),
 leader_participant_id TEXT NOT NULL, title TEXT NOT NULL,
 origin TEXT NOT NULL, source_json TEXT NOT NULL,
 receipt_scope TEXT NOT NULL, request_id TEXT NOT NULL, digest TEXT NOT NULL,
 brief TEXT NOT NULL, brief_revision INTEGER NOT NULL DEFAULT 1,
 revision INTEGER NOT NULL DEFAULT 1, progress_revision INTEGER NOT NULL DEFAULT 1,
 recovery_count INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL,
 waiting_reason TEXT NOT NULL DEFAULT '', result_revision INTEGER NOT NULL DEFAULT 0,
 outcome TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 UNIQUE(factory_id, receipt_scope, request_id)
) STRICT;
CREATE INDEX factory_assignments_recent ON factory_assignments(factory_id, updated_at DESC, id);
CREATE INDEX factory_assignments_ready ON factory_assignments(state, updated_at, id);
CREATE TABLE factory_briefs (
 assignment_id TEXT NOT NULL REFERENCES factory_assignments(id),
 revision INTEGER NOT NULL, brief TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(assignment_id, revision)
) STRICT;
CREATE TABLE factory_participants (
 id TEXT PRIMARY KEY, assignment_id TEXT NOT NULL REFERENCES factory_assignments(id),
 factory_id TEXT NOT NULL REFERENCES native_factories(id),
 member_id TEXT NOT NULL REFERENCES native_members(id), agent_proof TEXT NOT NULL,
 purpose TEXT NOT NULL, model TEXT NOT NULL DEFAULT '', thinking_effort TEXT NOT NULL DEFAULT '',
 instructions TEXT NOT NULL DEFAULT '', independent INTEGER NOT NULL DEFAULT 0,
 epoch INTEGER NOT NULL DEFAULT 1, state TEXT NOT NULL DEFAULT 'active',
 outcome TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
) STRICT;
CREATE INDEX factory_participants_assignment ON factory_participants(assignment_id, created_at, id);
CREATE TABLE factory_results (
 assignment_id TEXT NOT NULL REFERENCES factory_assignments(id),
 revision INTEGER NOT NULL, brief_revision INTEGER NOT NULL,
 body_json TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(assignment_id, revision)
) STRICT;
CREATE TABLE factory_decisions (
 id TEXT PRIMARY KEY, factory_id TEXT NOT NULL REFERENCES native_factories(id),
 assignment_id TEXT NOT NULL REFERENCES factory_assignments(id),
 brief_revision INTEGER NOT NULL, result_revision INTEGER NOT NULL,
 state TEXT NOT NULL DEFAULT 'open', required INTEGER NOT NULL, question TEXT NOT NULL,
 body_json TEXT NOT NULL, response_json TEXT, created_at TEXT NOT NULL
) STRICT;
CREATE INDEX factory_decisions_open ON factory_decisions(factory_id, state, required, id);
CREATE INDEX factory_decisions_assignment ON factory_decisions(assignment_id, created_at, id);
CREATE TABLE factory_responses (
 id TEXT PRIMARY KEY, assignment_id TEXT NOT NULL REFERENCES factory_assignments(id),
 request_id TEXT NOT NULL, digest TEXT NOT NULL, body_json TEXT NOT NULL,
 receipt_json TEXT NOT NULL, addressed_by INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL, UNIQUE(assignment_id, request_id)
) STRICT;
"""

_ASSIGNMENT = (
    "id, factory_id, leader_participant_id, title, origin, source_json, brief, brief_revision, "
    "revision, progress_revision, recovery_count, state, waiting_reason, result_revision, "
    "outcome, created_at, updated_at"
)
_PARTICIPANT = (
    "id, assignment_id, factory_id, member_id, agent_proof, purpose, model, thinking_effort, "
    "instructions, independent, epoch, state, outcome, created_at, updated_at"
)


def allocate(db: sqlite3.Connection, prefix: str) -> str:
    table = {
        "fas": "factory_assignments",
        "fpa": "factory_participants",
        "fdc": "factory_decisions",
        "frp": "factory_responses",
    }[prefix]
    return new_id(
        prefix,
        claim=lambda candidate: (
            not db.execute(f"SELECT 1 FROM {table} WHERE id=?", (candidate,)).fetchone()
        ),
    )


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def source_reference(execution: Json) -> Json:
    return {
        "group_id": execution["group_id"],
        "participant_id": execution["participant_id"],
        "generation_id": execution["runtime"]["generation_id"],
        "run_id": execution["runtime"]["run_id"],
    }


def assignment(db: sqlite3.Connection, assignment_id: str) -> Json:
    row = db.execute(
        f"SELECT {_ASSIGNMENT} FROM factory_assignments WHERE id=?", (assignment_id,)
    ).fetchone()
    if not row:
        raise _error("assignment_not_found", "Choose an assignment from list.")
    result = dict(row)
    result["source"] = json.loads(result.pop("source_json"))
    return result


def active(db: sqlite3.Connection, assignment_id: str) -> Json:
    current = assignment(db, assignment_id)
    if (
        current["state"] != "active"
        or _get(db, "factory", current["factory_id"])["state"] != "active"
    ):
        raise _error("inactive_assignment", "Use an active assignment in an active Factory.")
    return current


def participant(db: sqlite3.Connection, participant_id: str) -> Json:
    row = db.execute(
        f"SELECT {_PARTICIPANT} FROM factory_participants WHERE id=?", (participant_id,)
    ).fetchone()
    if not row:
        raise _error("participant_not_found", "Choose a participant from this assignment.")
    return dict(row)


def create_participant(
    db: sqlite3.Connection,
    assignment_id: str,
    member_id: str,
    *,
    purpose: str,
    model: str = "",
    thinking_effort: str = "",
    instructions: str = "",
    independent: bool = False,
) -> Json:
    current = active(db, assignment_id)
    member = _member(db, current["factory_id"], member_id)
    factory = _get(db, "factory", current["factory_id"])
    if member_id == factory["leader_member_id"]:
        raise _error("specialist_required", "Choose an active Specialist for this work.")
    identifier = allocate(db, "fpa")
    now = utc_now_timestamp()
    db.execute(
        "INSERT INTO factory_participants (id,assignment_id,factory_id,member_id,agent_proof,"
        "purpose,model,thinking_effort,instructions,independent,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            identifier,
            assignment_id,
            current["factory_id"],
            member_id,
            member["agent_proof"],
            _text(purpose, "purpose", 2000, required=True),
            _text(model, "model", 500),
            _text(thinking_effort, "thinking_effort", 100),
            _text(instructions, "instructions"),
            int(independent),
            now,
            now,
        ),
    )
    return participant(db, identifier)


def progress(db: sqlite3.Connection, assignment_id: str) -> None:
    db.execute(
        "UPDATE factory_assignments SET revision=revision+1, "
        "progress_revision=progress_revision+1, "
        "recovery_count=0, updated_at=? WHERE id=?",
        (utc_now_timestamp(), assignment_id),
    )


def stop_assignment(db: sqlite3.Connection, assignment_id: str, now: str) -> None:
    from ._returns import retire

    db.execute(
        "UPDATE factory_assignments SET state='stopped',waiting_reason='',updated_at=?,"
        "revision=revision+1,recovery_count=0 WHERE id=?",
        (now, assignment_id),
    )
    db.execute(
        "UPDATE factory_participants SET state='stopped',updated_at=? WHERE assignment_id=?",
        (now, assignment_id),
    )
    db.execute(
        "UPDATE factory_decisions SET state='retired' WHERE assignment_id=? AND state='open'",
        (assignment_id,),
    )
    retire(db, assignment_id)


def _decision(row: sqlite3.Row) -> Json:
    item = dict(row)
    item.update(json.loads(item.pop("body_json")))
    item["response"] = json.loads(item.pop("response_json") or "null")
    item["required"] = bool(item["required"])
    return item


def decisions(db: sqlite3.Connection, assignment_id: str, *, opened: bool = False) -> list[Json]:
    return [
        _decision(row)
        for row in db.execute(
            "SELECT id, factory_id, assignment_id, brief_revision, result_revision, state, "
            "required, question, body_json, response_json, created_at FROM factory_decisions "
            "WHERE assignment_id=? "
            + ("AND state='open' " if opened else "")
            + "ORDER BY created_at DESC, id",
            (assignment_id,),
        )
    ]


def _summary(db: sqlite3.Connection, item: Json) -> Json:
    next_worker = db.execute(
        "SELECT p.id, p.member_id FROM factory_participants p "
        "LEFT JOIN native_executions e ON e.kind='participant' AND e.scope_id=p.id "
        "AND e.epoch=p.epoch AND e.state IN ('running','admitting') "
        "LEFT JOIN factory_returns r ON r.assignment_id=p.assignment_id "
        "AND r.participant_id=p.id AND r.state IN ('pending','bound') "
        "WHERE p.assignment_id=? AND p.state='active' "
        "AND (e.id IS NOT NULL OR r.id IS NOT NULL OR p.id=?) "
        "ORDER BY e.id IS NULL, r.id IS NULL, r.id, e.updated_at, p.id LIMIT 1",
        (item["id"], item["leader_participant_id"]),
    ).fetchone()
    return {
        **item,
        "decisions": decisions(db, item["id"], opened=True),
        "next_participant_id": next_worker[0] if next_worker else "",
        "next_member_id": next_worker[1] if next_worker else "",
    }


def _detail(db: sqlite3.Connection, assignment_id: str) -> Json:
    item = _summary(db, assignment(db, assignment_id))
    members = []
    for row in db.execute(
        f"SELECT {_PARTICIPANT} FROM factory_participants WHERE assignment_id=? ORDER BY "
        "created_at,id",
        (assignment_id,),
    ):
        member = dict(row)
        member.pop("agent_proof")
        sessions: list[Json] = []
        for record in db.execute(
            "SELECT id FROM native_executions WHERE kind='participant' AND scope_id=? "
            "ORDER BY epoch DESC, created_at DESC, id",
            (member["id"],),
        ):
            execution = _get(db, "execution", record[0])
            runtime = execution["runtime"]
            if not runtime.get("address"):
                continue
            sessions.append(
                {
                    "group_id": execution["group_id"],
                    "participant_id": execution["participant_id"],
                    "address": runtime["address"],
                    "generation_id": runtime.get("generation_id"),
                    "model": runtime.get("model"),
                    "model_request_id": runtime.get("model_request_id"),
                    "run_id": runtime.get("run_id"),
                    "state": execution["state"],
                    "writable": not sessions
                    and execution["epoch"] == member["epoch"]
                    and member["state"] == "active"
                    and member["id"] == item["leader_participant_id"]
                    and item["state"] in {"active", "done", "blocked", "draft"}
                    and execution["state"] not in {"closed", "failed", "draining", "cancelled"},
                }
            )
        members.append(
            {**member, "session": sessions[0] if sessions else None, "sessions": sessions}
        )
    return {
        "assignment": item,
        "participants": members,
        "decisions": decisions(db, assignment_id),
        "results": [
            {
                "assignment_id": assignment_id,
                "revision": row[0],
                "brief_revision": row[1],
                "created_at": row[2],
                **json.loads(row[3]),
            }
            for row in db.execute(
                "SELECT revision, brief_revision, created_at, body_json FROM factory_results "
                "WHERE assignment_id=? ORDER BY revision DESC",
                (assignment_id,),
            )
        ],
        "briefs": [
            dict(row)
            for row in db.execute(
                "SELECT revision, brief, created_at FROM factory_briefs "
                "WHERE assignment_id=? ORDER BY revision DESC",
                (assignment_id,),
            )
        ],
        "responses": [
            {
                **json.loads(row[0]),
                "addressed_by": row[1],
                "state": row[2],
            }
            for row in db.execute(
                "SELECT r.body_json,r.addressed_by,CASE "
                "WHEN r.addressed_by>0 THEN 'addressed' "
                "WHEN e.state IN ('retired','delivered') THEN e.state ELSE 'queued' END "
                "FROM factory_responses r JOIN factory_returns e ON "
                "e.assignment_id=r.assignment_id "
                "AND e.source='response:'||r.id WHERE r.assignment_id=? ORDER BY "
                "r.created_at, r.id",
                (assignment_id,),
            )
        ],
    }


class AssignmentStore:
    """Durable changes and their owed Leader input share each write transaction."""

    def __init__(self, database: Database) -> None:
        self.database = database

    async def assignment(self, assignment_id: str) -> Json:
        return await self.database.read_async(lambda db: assignment(db, assignment_id))

    async def participant(self, participant_id: str) -> Json:
        return await self.database.read_async(lambda db: participant(db, participant_id))

    async def detail(self, assignment_id: str) -> Json:
        return await self.database.read_async(lambda db: _detail(db, assignment_id))

    async def list_assignments(
        self, factory_id: str, *, after: str = "", limit: int | None = None
    ) -> list[Json]:
        def read(db: sqlite3.Connection) -> list[Json]:
            cursor = ""
            if after:
                previous = assignment(db, after)
                if previous["factory_id"] != factory_id or previous["state"] == "draft":
                    raise _error("assignment_not_found", "Use next_after from this Factory.")
                cursor = previous["updated_at"]
            return [
                _summary(db, dict(row))
                for row in db.execute(
                    "SELECT id, factory_id, leader_participant_id, title, origin, brief_revision, "
                    "revision, progress_revision, state, waiting_reason, result_revision, outcome, "
                    "created_at, updated_at FROM factory_assignments WHERE factory_id=? "
                    "AND state!='draft' AND (?='' OR updated_at<? OR (updated_at=? AND id>?)) "
                    "ORDER BY updated_at DESC, id LIMIT ?",
                    (factory_id, cursor, cursor, cursor, after, limit if limit is not None else -1),
                )
            ]

        return await self.database.read_async(read)

    async def create(
        self,
        factory_id: str,
        *,
        origin: str,
        scope: str,
        request_id: str,
        brief: str,
        title: str = "",
        source: Json | None = None,
        draft_key: str = "",
        topic_id: str = "",
        predecessor: str = "",
    ) -> Json:
        from ._returns import enqueue, resolve_review

        _text(request_id, "request_id", 500, required=True)
        draft = bool(draft_key)
        _text(brief, "brief", 20000, required=not draft)
        title = _text(title, "title", 200)
        reference = source if source is not None else {"text": brief}
        digest = fingerprint([origin, title, brief, reference, draft_key, predecessor])

        def write(db: sqlite3.Connection) -> Json:
            previous = db.execute(
                "SELECT id, digest FROM factory_assignments WHERE factory_id=? "
                "AND receipt_scope=? AND request_id=?",
                (factory_id, scope, request_id),
            ).fetchone()
            if previous:
                if previous[1] != digest:
                    raise _error("receipt_conflict", "This request already created different work.")
                return assignment(db, previous[0])
            factory = _get(db, "factory", factory_id)
            if factory["state"] != "active":
                raise _error("inactive_factory", "Resume the Factory before starting work.")
            if predecessor:
                prior = assignment(db, predecessor)
                if prior["factory_id"] != factory_id or prior["state"] != "stopped":
                    raise _error(
                        "invalid_predecessor", "Choose a stopped assignment in this Factory."
                    )
            leader = _member(db, factory_id, factory["leader_member_id"])
            identifier, worker = allocate(db, "fas"), allocate(db, "fpa")
            now = utc_now_timestamp()
            db.execute(
                "INSERT INTO factory_assignments (id,factory_id,leader_participant_id,title,origin,"
                "source_json,receipt_scope,request_id,digest,brief,brief_revision,state,created_at,"
                "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    identifier,
                    factory_id,
                    worker,
                    title or " ".join(brief.split())[:120] or "New assignment",
                    origin,
                    _dump({**reference, **({"predecessor": predecessor} if predecessor else {})}),
                    scope,
                    request_id,
                    digest,
                    brief,
                    0 if draft else 1,
                    "draft" if draft else "active",
                    now,
                    now,
                ),
            )
            db.execute(
                "INSERT INTO factory_participants (id,assignment_id,factory_id,member_id,"
                "agent_proof,purpose,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    worker,
                    identifier,
                    factory_id,
                    leader["id"],
                    leader["agent_proof"],
                    "Leader",
                    now,
                    now,
                ),
            )
            if not draft:
                db.execute(
                    "INSERT INTO factory_briefs (assignment_id,revision,brief,created_at) "
                    "VALUES (?,1,?,?)",
                    (identifier, brief, now),
                )
                if origin == "job" and not resolve_review(
                    db,
                    factory_id,
                    reference["job_run_id"],
                    "Transferred to an assignment.",
                    assignment_id=identifier,
                    topic_id=topic_id,
                ):
                    raise _error("review_closed", "Choose an open Job review on this Leader topic.")
                enqueue(
                    db,
                    factory_id=factory_id,
                    assignment_id=identifier,
                    source=f"start:{identifier}",
                    payload={
                        "kind": "assignment",
                        "origin": origin,
                        "brief": brief,
                        "original": reference,
                        "assignment_id": identifier,
                    },
                )
            return assignment(db, identifier)

        return await self.database.write_async(write)

    async def activate_draft(self, execution: Json) -> None:
        """Pin the first human Run atomically, before its History is necessarily readable."""

        def write(db: sqlite3.Connection) -> None:
            db.execute(
                "UPDATE factory_assignments SET state='active',waiting_reason='',"
                "source_json=CASE WHEN state='draft' THEN json_patch(source_json,?) "
                "ELSE source_json END,"
                "revision=revision+1,progress_revision=progress_revision+1,recovery_count=0,"
                "updated_at=? WHERE leader_participant_id=? AND state IN "
                "('draft','blocked','done')",
                (_dump(source_reference(execution)), utc_now_timestamp(), execution["scope_id"]),
            )

        await self.database.write_async(write)

    async def record_source(self, assignment_id: str, source: Json) -> None:
        def write(db: sqlite3.Connection) -> None:
            current = assignment(db, assignment_id)
            if (
                current["origin"] != "human"
                or current["brief_revision"]
                or current["state"] == "draft"
            ):
                return
            if any(
                source[key] != current["source"].get(key)
                for key in ("group_id", "participant_id", "generation_id", "run_id")
            ):
                raise _error("stale_execution", "The original assignment input changed.")
            now = utc_now_timestamp()
            text = source["text"]
            title = " ".join(text.split())[:120] or (
                "Assignment with attachments" if source.get("attachments") else current["title"]
            )
            db.execute(
                "UPDATE factory_assignments SET title=?,source_json=?,brief=?,brief_revision=1,"
                "updated_at=?,revision=revision+1 WHERE id=?",
                (title, _dump(source), text, now, assignment_id),
            )
            db.execute(
                "INSERT INTO factory_briefs (assignment_id,revision,brief,created_at) "
                "VALUES (?,1,?,?)",
                (assignment_id, text, now),
            )

        await self.database.write_async(write)

    async def revise(self, assignment_id: str, brief: str) -> Json:
        normalized = _text(brief, "brief", required=True)

        def write(db: sqlite3.Connection) -> Json:
            current = active(db, assignment_id)
            if current["brief"].strip() == normalized:
                return current
            if not current["brief_revision"]:
                raise _error("missing_brief", "Read the original assignment before revising it.")
            db.execute(
                "INSERT INTO factory_briefs (assignment_id,revision,brief,created_at) "
                "VALUES (?,?,?,?)",
                (assignment_id, current["brief_revision"] + 1, brief, utc_now_timestamp()),
            )
            db.execute(
                "UPDATE factory_assignments SET brief=?,brief_revision=brief_revision+1 WHERE id=?",
                (brief, assignment_id),
            )
            db.execute(
                "UPDATE factory_decisions SET state='superseded' WHERE assignment_id=? AND "
                "state='open'",
                (assignment_id,),
            )
            progress(db, assignment_id)
            return assignment(db, assignment_id)

        return await self.database.write_async(write)

    async def commission(self, assignment_id: str, member_id: str, **fields: Any) -> Json:
        from ._returns import enqueue

        def write(db: sqlite3.Connection) -> Json:
            worker = create_participant(db, assignment_id, member_id, **fields)
            current = assignment(db, assignment_id)
            enqueue(
                db,
                factory_id=worker["factory_id"],
                assignment_id=assignment_id,
                participant_id=worker["id"],
                source=f"commission:{worker['id']}",
                payload={
                    "kind": "commission",
                    "assignment_id": assignment_id,
                    "purpose": worker["purpose"],
                    "instructions": worker["instructions"],
                    "brief": current["brief"],
                    "brief_revision": current["brief_revision"],
                    "original": current["source"],
                },
            )
            db.execute(
                "UPDATE factory_assignments SET revision=revision+1,updated_at=? WHERE id=?",
                (utc_now_timestamp(), assignment_id),
            )
            return worker

        return await self.database.write_async(write)

    async def stop_participant(self, assignment_id: str, participant_id: str) -> Json:
        from ._board import missing_proposal
        from ._returns import enqueue, retire

        def write(db: sqlite3.Connection) -> Json:
            current = assignment(db, assignment_id)
            worker = participant(db, participant_id)
            if (
                worker["assignment_id"] != assignment_id
                or current["leader_participant_id"] == participant_id
            ):
                raise _error("participant_mismatch", "Choose a Specialist in this assignment.")
            if worker["state"] == "stopped":
                return worker
            if current["state"] not in {"active", "paused", "blocked"}:
                raise _error("inactive_assignment", "Choose an open assignment.")
            db.execute(
                "UPDATE factory_participants SET state='stopped',updated_at=? WHERE id=?",
                (utc_now_timestamp(), participant_id),
            )
            retire(db, assignment_id, participant_id)
            missing_proposal(db, participant_id, "cancelled")
            enqueue(
                db,
                factory_id=current["factory_id"],
                assignment_id=assignment_id,
                source=f"stopped:{participant_id}",
                payload={"kind": "stopped", "participant_id": participant_id},
            )
            db.execute(
                "UPDATE factory_assignments SET revision=revision+1,updated_at=? WHERE id=?",
                (utc_now_timestamp(), assignment_id),
            )
            return participant(db, participant_id)

        return await self.database.write_async(write)

    async def change_state(self, assignment_id: str, action: str, revision: int) -> Json:
        from ._returns import enqueue

        def write(db: sqlite3.Connection) -> Json:
            current = assignment(db, assignment_id)
            _revision(current, revision)
            target = {"pause": "paused", "resume": "active", "stop": "stopped"}[action]
            if current["state"] == target:
                return current
            if (
                current["state"]
                not in {
                    "pause": {"active", "blocked"},
                    "resume": {"paused", "blocked", "done"},
                    "stop": {"active", "paused", "blocked", "done"},
                }[action]
            ):
                raise _error(
                    "inactive_assignment", f"Cannot {action} this {current['state']} assignment."
                )
            factory = _get(db, "factory", current["factory_id"])
            if action == "resume" and factory["state"] != "active":
                raise _error("inactive_factory", "Resume this Factory first.")
            now = utc_now_timestamp()
            if action == "stop":
                stop_assignment(db, assignment_id, now)
                return assignment(db, assignment_id)
            db.execute(
                "UPDATE factory_assignments SET state=?,waiting_reason='',updated_at=?,"
                "revision=revision+1,recovery_count=0 WHERE id=?",
                (target, now, assignment_id),
            )
            if action == "resume":
                enqueue(
                    db,
                    factory_id=current["factory_id"],
                    assignment_id=assignment_id,
                    source=f"resume:{assignment_id}:{revision}",
                    payload={
                        "kind": "resume",
                        "previous_state": current["state"],
                        "reason": current["waiting_reason"],
                    },
                )
            return assignment(db, assignment_id)

        return await self.database.write_async(write)

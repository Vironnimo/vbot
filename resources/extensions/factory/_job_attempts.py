"""Atomic Job Run attempts, replies and terminal returns in the Factory store."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import timedelta
from typing import Any

from core.extensions.databases import Database
from core.utils.timestamps import canonical_timestamp, parse_timestamp, utc_now_timestamp

from ._job_agent_text import build_job_run_message
from ._jobs_store import _change_run, _get_run
from ._native_agent_text import _data
from ._native_records import _dump, _error

type Json = dict[str, Any]

_COLUMNS = (
    "job_run_id, attempt, group_id, participant_id, origin, reply_receipt, input_kind, "
    "request_id, content, fingerprint, generation_id, group_epoch, prior_epochs, run_id, "
    "current_run_id, phase, report_json, result_json, next_check, created_at, settled_at"
)


def _deadline(seconds: int = 30) -> str:
    return canonical_timestamp(parse_timestamp(utc_now_timestamp()) + timedelta(seconds=seconds))


def fingerprint(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def _get(connection: sqlite3.Connection, run: Json) -> Json | None:
    row = connection.execute(
        f"SELECT {_COLUMNS} FROM factory_job_attempts WHERE job_run_id=? AND attempt=?",
        (run["id"], run["attempt"]),
    ).fetchone()
    return dict(row) if row else None


def _insert(
    connection: sqlite3.Connection,
    run: Json,
    content: str,
    *,
    origin: str,
    kind: str = "initial",
    receipt: str | None = None,
) -> None:
    request_id = run["id"] if not receipt else f"reply:{run['id']}:{run['attempt']}"
    connection.execute(
        "INSERT INTO factory_job_attempts "
        "(job_run_id, attempt, group_id, participant_id, origin, reply_receipt, "
        "input_kind, request_id, content, fingerprint, phase, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,'queued',?)",
        (
            run["id"],
            run["attempt"],
            run["group_id"],
            run["participant_id"],
            origin,
            receipt,
            kind,
            request_id,
            content,
            fingerprint(content),
            utc_now_timestamp(),
        ),
    )


def _return(connection: sqlite3.Connection, run: Json) -> None:
    assignment_id = run["assignment_id"]
    review = not assignment_id and run["activate_leader"] and run["state"] == "done"
    if not (assignment_id or review):
        return
    from ._returns import enqueue

    payload = {
        key: run.get(key)
        for key in (
            "job_id",
            "job_name",
            "member_id",
            "state",
            "attempt",
            "session_address",
            "generation_id",
            "group_id",
            "participant_id",
        )
    }
    for key in ("summary", "question", "reason"):
        payload[key] = run[key][:4000]
    payload["job_run_id"] = run["id"]
    payload["review_sources"] = [*run["review_sources"], run["id"]]
    source = f"job:{run['id']}:{run['attempt']}"
    enqueue(
        connection,
        factory_id=run["factory_id"],
        assignment_id=assignment_id,
        source=source + (":cancelled" if run["state"] == "cancelled" else ""),
        payload=payload,
        review=review,
    )


class JobAttempts:
    """One durable input and one settlement per turn of a Job Run."""

    def __init__(self, database: Database) -> None:
        self.database = database

    async def get(self, run: Json) -> Json | None:
        return await self.database.read_async(lambda conn: _get(conn, run))

    async def due(self, *, startup: bool = False) -> list[str]:
        def read(conn: sqlite3.Connection) -> list[str]:
            if startup:
                return [
                    row[0]
                    for row in conn.execute(
                        "SELECT id FROM factory_job_runs WHERE state='running' "
                        "UNION SELECT job_run_id FROM factory_job_attempts WHERE phase='closing'"
                    )
                ]
            return [
                row[0]
                for row in conn.execute(
                    "SELECT job_run_id FROM factory_job_attempts "
                    "WHERE next_check<=? ORDER BY next_check",
                    (utc_now_timestamp(),),
                )
            ]

        return await self.database.read_async(read)

    async def reserve(self, run: Json) -> tuple[Json, Json]:
        def write(conn: sqlite3.Connection) -> tuple[Json, Json]:
            if not _get(conn, run):
                if run["attempt"] != 1:
                    raise _error("missing_reply", "This Job Run has no saved reply.")
                _insert(conn, run, build_job_run_message(run), origin=run["origin"])
            updated = _change_run(conn, run, state="running", finishing=False)
            conn.execute(
                "UPDATE factory_job_attempts SET phase='admitting', next_check=? "
                "WHERE job_run_id=? AND attempt=? AND phase='queued'",
                (_deadline(), run["id"], run["attempt"]),
            )
            attempt = _get(conn, updated)
            assert attempt and attempt["phase"] == "admitting"
            return updated, attempt

        return await self.database.write_async(write)

    async def park(self, run: Json) -> Json:
        """Release a paused reservation without changing any input or request id."""

        def write(conn: sqlite3.Connection) -> Json:
            saved = conn.execute(
                "UPDATE factory_job_attempts SET phase='queued', next_check=NULL "
                "WHERE job_run_id=? AND attempt=? AND phase='admitting' AND run_id=''",
                (run["id"], run["attempt"]),
            )
            if not saved.rowcount:
                raise _error("stale_run", "This Job Run has already started.")
            return _change_run(conn, run, state="queued")

        return await self.database.write_async(write)

    async def fenced(self) -> list[str]:
        """Repair a stop, archive or retirement interrupted before group closure."""
        return await self.database.read_async(
            lambda conn: [
                row[0]
                for row in conn.execute(
                    "SELECT j.id FROM factory_job_runs j "
                    "JOIN native_factories f ON f.id=j.factory_id "
                    "JOIN native_members m ON m.id=j.member_id "
                    "LEFT JOIN factory_assignments a ON a.id=j.assignment_id "
                    "WHERE j.state IN ('queued','running','needs_attention') "
                    "AND (f.state='archived' OR m.state='retired' OR a.state='stopped')"
                )
            ]
        )

    async def reply(
        self, run: Json, text: str, *, attempt: int, request_id: str, origin: str
    ) -> tuple[Json, bool]:
        if not text.strip() or not request_id.strip() or len(request_id) > 256 or attempt < 1:
            raise _error(
                "invalid_job", "Supply the reply, its request_id and the attempt from the Job Run."
            )
        reply = _data(
            "Factory Leader reply" if origin == "leader" else "Factory operator reply", text
        )

        def write(conn: sqlite3.Connection) -> tuple[Json, bool]:
            previous = conn.execute(
                "SELECT attempt, input_kind, fingerprint FROM factory_job_attempts "
                "WHERE job_run_id=? AND origin=? AND reply_receipt=?",
                (run["id"], origin, request_id),
            ).fetchone()
            if previous:
                content = (
                    reply
                    if previous["input_kind"] == "continuation"
                    else (build_job_run_message(run) + "\n\n" + reply)
                )
                if previous["attempt"] != attempt + 1 or previous["fingerprint"] != fingerprint(
                    content
                ):
                    raise _error(
                        "receipt_conflict",
                        "Nothing was queued. This request_id already identifies a different reply.",
                    )
                return _get_run(conn, run["id"]), False
            if run["attempt"] != attempt or run["state"] not in {"needs_attention", "failed"}:
                raise _error(
                    "wrong_state",
                    "Nothing was queued. This question or failure is no longer "
                    "current. Read the Job Run before answering.",
                )
            updated = _change_run(
                conn,
                run,
                state="queued",
                attempt=attempt + 1,
                finishing=False,
                summary="",
                question="",
                reason="",
                acknowledged=False,
                reply_origin=origin,
            )
            continuation = bool(run.get("session_address"))
            _insert(
                conn,
                updated,
                reply if continuation else build_job_run_message(run) + "\n\n" + reply,
                origin=origin,
                kind="continuation" if continuation else "initial",
                receipt=request_id,
            )
            return updated, True

        return await self.database.write_async(write)

    async def bind(self, run: Json, address: Json, generation_id: str, epoch: str) -> Json:
        def write(conn: sqlite3.Connection) -> Json:
            conn.execute(
                "UPDATE factory_job_attempts SET prior_epochs=CASE "
                "WHEN group_epoch='' OR group_epoch=? THEN prior_epochs "
                "ELSE json_insert(prior_epochs, '$[#]', group_epoch) END, "
                "generation_id=?, group_epoch=?, next_check=? "
                "WHERE job_run_id=? AND attempt=? AND phase='admitting'",
                (epoch, generation_id, epoch, _deadline(), run["id"], run["attempt"]),
            )
            return _change_run(conn, run, session_address=address, generation_id=generation_id)

        return await self.database.write_async(write)

    async def admitted(self, run: Json, run_id: str, *, continuation: bool = False) -> None:
        def write(conn: sqlite3.Connection) -> None:
            updated = conn.execute(
                "UPDATE factory_job_attempts SET phase='running', next_check=?, "
                "current_run_id=?, run_id=CASE WHEN run_id='' THEN ? ELSE run_id END "
                "WHERE job_run_id=? AND attempt=? AND phase=?",
                (
                    _deadline(),
                    run_id,
                    run_id,
                    run["id"],
                    run["attempt"],
                    "waiting" if continuation else "admitting",
                ),
            )
            if updated.rowcount != 1:
                raise _error("stale_run", "This Job Run is no longer current.")

        await self.database.write_async(write)

    async def cancelled_admission(
        self, run: Json, run_id: str, generation_id: str, epoch: str
    ) -> None:
        """Cancellation won the race. Keep the actual Run id as evidence while it drains."""
        await self.database.write_async(
            lambda conn: conn.execute(
                "UPDATE factory_job_attempts SET run_id=?, current_run_id=? "
                "WHERE job_run_id=? AND attempt=? AND phase='closing' AND run_id='' "
                "AND generation_id=? AND group_epoch=?",
                (run_id, run_id, run["id"], run["attempt"], generation_id, epoch),
            )
        )

    async def defer(self, run: Json, *, descendants: bool = False, live: bool = False) -> None:
        await self.database.write_async(
            lambda conn: conn.execute(
                "UPDATE factory_job_attempts SET next_check=?, "
                "phase=CASE WHEN ? THEN 'waiting' ELSE phase END "
                "WHERE job_run_id=? AND attempt=? AND next_check IS NOT NULL",
                (_deadline(60 if live else 30), descendants, run["id"], run["attempt"]),
            )
        )

    async def report(self, run: Json, run_id: str, report: Json) -> Json:
        def write(conn: sqlite3.Connection) -> Json:
            applied = conn.execute(
                "UPDATE factory_job_attempts SET report_json=?, next_check=? "
                "WHERE job_run_id=? AND attempt=? AND current_run_id=? "
                "AND phase='running' AND report_json IS NULL",
                (_dump(report), _deadline(), run["id"], run["attempt"], run_id),
            )
            if not applied.rowcount:
                raise _error("job_run_inactive", "Only the running Job worker can report status.")
            return _change_run(conn, run, finishing=True)

        return await self.database.write_async(write)

    async def settle(
        self,
        run: Json,
        state: str,
        *,
        summary: str = "",
        question: str = "",
        reason: str = "",
        closing: bool = False,
    ) -> Json:
        def write(conn: sqlite3.Connection) -> Json:
            result = {"state": state, "summary": summary, "question": question, "reason": reason}
            updated = _change_run(conn, run, finishing=False, acknowledged=False, **result)
            if closing and not _get(conn, run):
                # Older Jobs can have a bound Session without an input receipt.
                _insert(conn, run, "", origin=run["origin"])
            conn.execute(
                "UPDATE factory_job_attempts SET phase=?, next_check=?, "
                "result_json=COALESCE(result_json, ?), settled_at=COALESCE(settled_at, ?) "
                "WHERE job_run_id=? AND attempt=? AND (settled_at IS NULL OR ?)",
                (
                    "closing" if closing else "settled",
                    _deadline() if closing else None,
                    _dump(result),
                    utc_now_timestamp(),
                    run["id"],
                    run["attempt"],
                    closing,
                ),
            )
            _return(conn, updated)
            return updated

        return await self.database.write_async(write)

    async def closed(self, run: Json) -> None:
        await self.database.write_async(
            lambda conn: conn.execute(
                "UPDATE factory_job_attempts SET phase='settled', next_check=NULL "
                "WHERE job_run_id=? AND attempt=? AND phase='closing'",
                (run["id"], run["attempt"]),
            )
        )

"""Exact native execution and delivery intentions."""

from __future__ import annotations

import sqlite3
from typing import Any

from core.utils.timestamps import utc_now_timestamp

from ._native_records import (
    Json,
    NativeRecordStore,
    _error,
    _get,
    _insert,
    _member,
    _new_id,
    _revision,
    _save,
    _text,
)


class NativeDispatchStore(NativeRecordStore):
    def _create_execution(
        self,
        connection: sqlite3.Connection,
        factory_id: str,
        kind: str,
        scope_id: str,
        member_id: str,
        epoch: int,
        *,
        group_id: str,
        participant_id: str,
        input_id: str = "",
        runtime: Json | None = None,
        actor: str = "factory",
        **fields: Any,
    ) -> Json:
        member = _member(connection, factory_id, member_id)
        if kind == "participant":
            current = connection.execute(
                """SELECT 1 FROM factory_participants p
                   JOIN factory_assignments a ON a.id=p.assignment_id AND a.factory_id=p.factory_id
                   WHERE p.id=? AND p.factory_id=? AND p.member_id=? AND p.epoch=?
                   AND p.agent_proof=? AND p.state='active' AND (a.state IN ('active','draft')
                     OR (p.id=a.leader_participant_id AND a.state IN ('done','blocked')))""",
                (scope_id, factory_id, member_id, epoch, member.get("agent_proof")),
            ).fetchone()
            if not current or participant_id != scope_id:
                raise _error("stale_execution", "Choose a current assignment participant.")
        elif kind == "topic":
            scope = _get(connection, "topic", scope_id)
            if scope["factory_id"] != factory_id:
                raise _error("factory_mismatch", "Execution scope must belong to the same Factory.")
            if member_id not in scope["participants"] or participant_id != member_id:
                raise _error(
                    "participant_required", "Invite this member before starting a topic execution."
                )
        else:
            raise _error("invalid_execution", "Choose a conversation or assignment participant.")
        row = connection.execute(
            "SELECT id FROM native_executions WHERE kind = ? AND scope_id = ? AND "
            "member_id = ? AND epoch = ?",
            (kind, scope_id, member_id, epoch),
        ).fetchone()
        if row:
            existing = _get(connection, "execution", row[0])
            if (existing["group_id"], existing["participant_id"], existing["input_id"]) != (
                group_id or existing["group_id"],
                participant_id,
                input_id,
            ):
                raise _error(
                    "receipt_conflict",
                    "This execution epoch already has a different canonical input.",
                )
            return existing
        execution_id = _new_id(connection, "fex")
        return _insert(
            connection,
            "execution",
            {
                "runtime": runtime or {},
                "run_id": "",
                "session": {},
                **fields,
                "id": execution_id,
                "factory_id": factory_id,
                "kind": kind,
                "scope_id": scope_id,
                "member_id": member_id,
                "epoch": epoch,
                "state": fields.get("state", "pending"),
                "group_id": group_id or f"native.{execution_id}",
                "participant_id": participant_id,
                "input_id": input_id,
            },
            actor,
        )

    async def create_execution(
        self,
        factory_id: str,
        kind: str,
        scope_id: str,
        member_id: str,
        epoch: int,
        *,
        group_id: str,
        participant_id: str,
        input_id: str = "",
        runtime: Json | None = None,
        actor: str = "factory",
        **fields: Any,
    ) -> Json:
        return await self.database.write_async(
            lambda connection: self._create_execution(
                connection,
                factory_id,
                kind,
                scope_id,
                member_id,
                epoch,
                group_id=group_id,
                participant_id=participant_id,
                input_id=input_id,
                runtime=runtime,
                actor=actor,
                **fields,
            )
        )

    async def get_execution(self, execution_id: str) -> Json:
        return await self._get("execution", execution_id)

    async def latest_execution(self, kind: str, scope_id: str, member_id: str) -> Json | None:
        def read(connection: sqlite3.Connection) -> Json | None:
            row = connection.execute(
                "SELECT id FROM native_executions WHERE kind = ? AND scope_id = ? "
                "AND member_id = ? ORDER BY epoch DESC LIMIT 1",
                (kind, scope_id, member_id),
            ).fetchone()
            return _get(connection, "execution", row[0]) if row else None

        return await self.database.read_async(read)

    async def list_executions(
        self,
        factory_id: str | None = None,
        *,
        kind: str | None = None,
        scope_id: str | None = None,
        member_id: str | None = None,
        state: str | None = None,
        after: str = "",
        limit: int = 100,
    ) -> list[Json]:
        return await self._list(
            "execution",
            {
                "factory_id": factory_id,
                "kind": kind,
                "scope_id": scope_id,
                "member_id": member_id,
                "state": state,
            },
            after,
            limit,
        )

    async def change_execution(
        self,
        execution_id: str,
        patch: Json,
        *,
        actor: str = "factory",
        expected_revision: int | None = None,
        event: str = "updated",
    ) -> Json:
        def write(connection: sqlite3.Connection) -> Json:
            execution = _get(connection, "execution", execution_id)
            _revision(execution, expected_revision)
            if any(
                key in patch and patch[key] != execution[key]
                for key in ("kind", "scope_id", "member_id", "epoch", "participant_id")
            ):
                raise _error("immutable_field", "Execution ownership cannot change after creation.")
            if (
                "group_id" in patch
                and execution["group_id"]
                and patch["group_id"] != execution["group_id"]
            ):
                raise _error("immutable_field", "An execution cannot change its canonical group.")
            if event == "continued":
                from ._returns import move_reviews

                move_reviews(
                    connection,
                    execution["runtime"]["run_id"],
                    patch["runtime"]["run_id"],
                    execution_id,
                )
            elif (
                event == "admitted"
                and execution["kind"] == "topic"
                and patch["runtime"]["admission"]["kind"] == "human"
            ):
                # Choosing a history item does not change intake. A committed
                # human turn does, without duplicating its message in posts.
                _save(
                    connection,
                    "topic",
                    _get(connection, "topic", execution["scope_id"]),
                    {"last_user_message_at": utc_now_timestamp()},
                    "user",
                    "message_admitted",
                )
            return _save(connection, "execution", execution, patch, actor, event)

        return await self.database.write_async(write)

    async def add_delivery(
        self,
        execution_id: str,
        receipt: str,
        *,
        payload: Json | None = None,
        actor: str = "factory",
        **fields: Any,
    ) -> Json:
        receipt = _text(receipt, "receipt", 500, required=True)

        def write(connection: sqlite3.Connection) -> Json:
            execution = _get(connection, "execution", execution_id)
            row = connection.execute(
                "SELECT id FROM native_deliveries WHERE receipt = ?", (receipt,)
            ).fetchone()
            if row:
                prior = _get(connection, "delivery", row[0])
                if prior["execution_id"] != execution_id or prior.get("payload") != (payload or {}):
                    raise _error(
                        "receipt_conflict",
                        "This delivery receipt already identifies different content.",
                    )
                return prior
            return _insert(
                connection,
                "delivery",
                {
                    **fields,
                    "id": _new_id(connection, "fdl"),
                    "factory_id": execution["factory_id"],
                    "execution_id": execution_id,
                    "receipt": receipt,
                    "state": fields.get("state", "pending"),
                    "payload": payload or {},
                },
                actor,
            )

        return await self.database.write_async(write)

    async def get_delivery(self, delivery_id: str) -> Json:
        return await self._get("delivery", delivery_id)

    async def delivery_by_receipt(self, receipt: str) -> Json | None:
        def read(connection: sqlite3.Connection) -> Json | None:
            row = connection.execute(
                "SELECT id FROM native_deliveries WHERE receipt=?", (receipt,)
            ).fetchone()
            return _get(connection, "delivery", row[0]) if row else None

        return await self.database.read_async(read)

    async def next_execution_check(self) -> str | None:
        def read(connection: sqlite3.Connection) -> str | None:
            row = connection.execute(
                """SELECT MIN(json_extract(body_json,'$.runtime.next_check'))
                   FROM native_executions
                   WHERE state IN ('running','admitting','draining','idle')"""
            ).fetchone()
            return str(row[0]) if row[0] else None

        return await self.database.read_async(read)

    async def due_executions(self, now: str) -> list[Json]:
        """Only read full records when due or a participant's authority changed."""

        def read(db: sqlite3.Connection) -> list[Json]:
            rows = db.execute(
                """SELECT id FROM native_executions
                   WHERE state IN ('running','admitting','draining','idle')
                     AND json_extract(body_json,'$.runtime.next_check')<=?
                   UNION
                   SELECT e.id FROM native_executions e
                   JOIN native_factories f ON f.id=e.factory_id
                   WHERE e.state='suspended' AND f.state='active'
                   UNION
                   SELECT e.id FROM native_executions e
                   JOIN factory_participants p ON p.id=e.scope_id
                   JOIN factory_assignments a ON a.id=p.assignment_id
                   WHERE e.kind='participant'
                     AND e.state IN ('admitting','running','idle','suspended')
                     AND (p.epoch!=e.epoch OR p.state!='active' OR a.state IN ('stopped','paused')
                       OR (a.state IN ('done','blocked') AND p.id!=a.leader_participant_id))""",
                (now,),
            )
            return [_get(db, "execution", row[0]) for row in rows]

        return await self.database.read_async(read)

    async def list_deliveries(
        self,
        factory_id: str | None = None,
        *,
        execution_id: str | None = None,
        state: str | None = None,
        after: str = "",
        limit: int = 100,
    ) -> list[Json]:
        return await self._list(
            "delivery",
            {"factory_id": factory_id, "execution_id": execution_id, "state": state},
            after,
            limit,
        )

    async def change_delivery(
        self,
        delivery_id: str,
        patch: Json,
        *,
        actor: str = "factory",
        expected_revision: int | None = None,
    ) -> Json:
        def write(connection: sqlite3.Connection) -> Json:
            delivery = _get(connection, "delivery", delivery_id)
            _revision(delivery, expected_revision)
            if any(
                key in patch and patch[key] != delivery[key]
                for key in ("execution_id", "receipt", "payload")
            ):
                raise _error("receipt_conflict", "Delivery identity and content cannot change.")
            return _save(connection, "delivery", delivery, patch, actor, "updated")

        return await self.database.write_async(write)

    async def acknowledge_delivery(
        self, delivery_id: str, *, actor: str = "factory", **acknowledgment: Any
    ) -> Json:
        return await self.change_delivery(
            delivery_id, {"state": "acknowledged", "acknowledgment": acknowledgment}, actor=actor
        )

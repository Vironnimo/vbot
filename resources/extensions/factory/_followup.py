"""Following assignments across native turns, including work with no browser attached."""

from __future__ import annotations

import sqlite3
from functools import partial
from typing import TYPE_CHECKING, Any

from core.utils.timestamps import utc_now_timestamp

from . import _returns
from ._assignments import assignment, participant, progress
from .store import FactoryError, FactoryStore

if TYPE_CHECKING:
    from .extension import FactoryExtension

type Json = dict[str, Any]


def _block(connection: sqlite3.Connection, assignment_id: str, reason: str) -> None:
    connection.execute(
        "UPDATE factory_assignments SET state='blocked',waiting_reason=?,updated_at=?,"
        "revision=revision+1 WHERE id=? AND state='active'",
        (reason, utc_now_timestamp(), assignment_id),
    )


def _interrupted(connection: sqlite3.Connection, receipt: str, reason: str) -> None:
    # Operator responses remain obligations. After explicit resume, re-present
    # them as evidence with the same response id and a warning about the gap.
    connection.execute(
        "UPDATE factory_returns SET state=CASE WHEN review=1 THEN 'blocked' "
        "WHEN source LIKE 'response:%' THEN 'pending' ELSE 'retired' END,"
        "retries=retries+1,reason=? WHERE receipt=? AND state='bound'",
        (reason, receipt),
    )


def _undeliverable(connection: sqlite3.Connection, first: Json, reason: str) -> None:
    if first["state"] == "bound":
        # A closed group can race a committed admission. Retain the frozen
        # evidence, but never replay the entire batch on the next Session.
        _interrupted(connection, first["receipt"], reason)
    if first["review"]:
        connection.execute(
            "UPDATE factory_returns SET state='blocked',reason=? WHERE id=? AND state IN "
            "('bound','pending')",
            (reason, first["id"]),
        )
        return
    worker = participant(connection, first["participant_id"])
    item = assignment(connection, worker["assignment_id"])
    if item["leader_participant_id"] == worker["id"]:
        _block(connection, item["id"], reason)
    else:
        _returns.retire(connection, item["id"], worker["id"])
        _report(connection, worker, item, "error", reason, f"missing:{first['id']}")


def _report(
    connection: sqlite3.Connection,
    worker: Json,
    item: Json,
    outcome: str,
    summary: str,
    source: str,
    *,
    run_id: str = "",
    model: str = "",
) -> None:
    from ._board import missing_proposal

    if worker["independent"]:
        # Even a natural final answer can contain a draft.
        missing_proposal(connection, worker["id"], outcome)
        return
    if summary and outcome == "success" and worker["outcome"] != summary:
        progress(connection, item["id"])
    connection.execute(
        "UPDATE factory_participants SET outcome=?,updated_at=? WHERE id=?",
        (summary or outcome, utc_now_timestamp(), worker["id"]),
    )
    _returns.enqueue(
        connection,
        factory_id=item["factory_id"],
        assignment_id=item["id"],
        source=source,
        payload={
            "kind": "specialist",
            "participant_id": worker["id"],
            "run_id": run_id,
            "model": model,
            "outcome": outcome,
            "summary": summary,
        },
    )


def settle(connection: sqlite3.Connection, execution: Json, outcome: str, summary: str) -> str:
    runtime = execution["runtime"]
    run_id = runtime.get("run_id") or ""
    pending = runtime.get("pending") or {}
    turn = pending.get("id") if runtime.get("failure") and pending else run_id
    if not connection.execute(
        "INSERT INTO factory_settlements(execution_id,turn,outcome) VALUES(?,?,?) ON "
        "CONFLICT DO NOTHING",
        (execution["id"], turn or "", outcome),
    ).rowcount:
        return ""
    if execution["kind"] == "topic":
        _returns.finish_reviews(connection, execution, outcome)
        if runtime.get("failure") and pending:
            connection.execute(
                "UPDATE factory_returns SET state='blocked',reason=? WHERE review=1 AND "
                "receipt=? AND state='bound'",
                (str(runtime["failure"]), pending["id"]),
            )
        return ""
    worker = participant(connection, execution["scope_id"])
    item = assignment(connection, worker["assignment_id"])
    if (
        item["state"] != "active"
        or worker["state"] != "active"
        or worker["epoch"] != execution["epoch"]
    ):
        return ""
    if runtime.get("failure") and pending:
        _interrupted(connection, pending["id"], str(runtime["failure"]))
    if worker["id"] == item["leader_participant_id"]:
        if outcome == "cancelled":
            _block(
                connection,
                item["id"],
                "Leader turn cancelled. Resume or send a message to continue.",
            )
        elif outcome != "success" and runtime.get("failure"):
            _block(connection, item["id"], str(runtime["failure"]))
    else:
        _report(
            connection,
            worker,
            item,
            outcome,
            summary or str(runtime.get("failure") or ""),
            f"participant:{execution['id']}:{turn}",
            run_id=run_id,
            model=runtime.get("model") or "",
        )
    return str(item["id"])


def supervise(connection: sqlite3.Connection) -> list[str]:
    """Recover idle work once per progress revision and bound fruitless retries."""
    from ._board import waiting_on_round

    _returns.retire_revoked(connection)

    archived = "SELECT id FROM native_factories WHERE state='archived'"
    connection.execute(
        f"UPDATE factory_assignments SET state='stopped',revision=revision+1,updated_at=? "
        f"WHERE state IN ('active','paused','blocked','draft') AND factory_id IN ({archived})",
        (utc_now_timestamp(),),
    )
    connection.execute(
        "UPDATE factory_returns SET state='retired' WHERE state IN "
        "('pending','bound','reviewing','blocked') "
        f"AND factory_id IN ({archived})"
    )
    connection.execute(
        "UPDATE factory_returns SET state='blocked',reason='The original Leader "
        "conversation closed.' "
        "WHERE state IN ('bound','reviewing','pending') AND review=1 AND topic_id IN "
        "(SELECT id FROM native_topics WHERE state='closed')"
    )
    _returns.recover_closed_reviews(connection)
    candidates = connection.execute(
        "SELECT a.id,a.factory_id,a.recovery_count,a.progress_revision,a.revision "
        "FROM factory_assignments a JOIN native_factories f ON f.id=a.factory_id "
        "WHERE a.state='active' AND f.state='active' AND NOT EXISTS "
        "(SELECT 1 FROM factory_returns r WHERE r.assignment_id=a.id AND r.state IN "
        "('pending','bound')) "
        "AND NOT EXISTS (SELECT 1 FROM factory_participants p JOIN native_executions e "
        "ON e.kind='participant' AND e.scope_id=p.id WHERE p.assignment_id=a.id "
        "AND e.state IN ('running','draining','admitting')) "
        "AND NOT EXISTS (SELECT 1 FROM factory_decisions d WHERE d.assignment_id=a.id "
        "AND d.state='open' AND d.required=1) AND NOT EXISTS "
        "(SELECT 1 FROM factory_job_runs j WHERE j.assignment_id=a.id AND j.state IN "
        "('running','queued','needs_attention'))"
    ).fetchall()
    changed = []
    for aid, fid, count, revision, version in candidates:
        if waiting_on_round(connection, aid):
            continue
        if count >= 2:
            _block(
                connection,
                aid,
                "The Leader ended two follow-up turns without a result or further work. "
                "Inspect the Session or resume.",
            )
        else:
            _returns.enqueue(
                connection,
                factory_id=fid,
                assignment_id=aid,
                source=f"recovery:{aid}:{revision}:{version}:{count}",
                payload={
                    "kind": "recovery",
                    "assignment_id": aid,
                    "reason": "No work or required decision remains pending.",
                },
            )
            connection.execute(
                "UPDATE factory_assignments SET recovery_count=recovery_count+1 WHERE id=?", (aid,)
            )
        changed.append(aid)
    return changed


def _bump_epoch(connection: sqlite3.Connection, worker: Json) -> Json:
    connection.execute(
        "UPDATE factory_participants SET epoch=epoch+1,updated_at=? WHERE id=? AND "
        "epoch=? AND state='active'",
        (utc_now_timestamp(), worker["id"], worker["epoch"]),
    )
    return participant(connection, worker["id"])


async def _target(service: FactoryExtension, store: FactoryStore, first: Json) -> Json | None:
    if first["review"]:
        factory = await store.native.get_factory(first["factory_id"])
        target = await service.native.prepare_intake(factory, topic_id=first["topic_id"])
        if target and not first["topic_id"]:
            await store.database.write_async(
                partial(_returns.pin_reviews, factory_id=factory["id"], topic_id=target["scope_id"])
            )
        return target
    worker = await store.assignments.participant(first["participant_id"])
    previous = await store.native.latest_execution("participant", worker["id"], worker["member_id"])
    if previous and previous["epoch"] >= worker["epoch"]:
        if previous["state"] in {"draining", "admitting", "suspended"}:
            return None
        if previous["state"] in {"closed", "failed", "cancelled"}:
            worker = await store.database.write_async(lambda db: _bump_epoch(db, worker))
    member = await store.native.get_member(worker["member_id"])
    if member["state"] != "active" or member.get("agent_proof") != worker["agent_proof"]:
        raise FactoryError("member_retired", "The participant's original Agent is unavailable.")
    return await service.native.prepare_participant(worker)


async def dispatch(service: FactoryExtension) -> None:
    """Reserve handoffs under the Factory lock. NativeSessions launches outside it."""
    from ._board import expire_rounds

    store: FactoryStore = service.records()
    db = store.database
    changed = set(await expire_rounds(db))
    changed.update(await db.write_async(supervise))
    for first in await db.read_async(_returns.ready):
        try:
            if first["state"] == "bound":
                old = await store.native.get_execution(first["execution_id"])
                runtime = old["runtime"]
                pending = runtime.get("pending") or {}
                if old.get("input_id") == first["receipt"] and runtime.get("run_id"):

                    def recover(
                        connection: sqlite3.Connection,
                        target: Json = old,
                        receipt: str = first["receipt"],
                    ) -> None:
                        _returns.acknowledge(connection, target, {"id": receipt})
                        if target["state"] in {"failed", "closed", "cancelled", "idle"}:
                            _returns.finish_reviews(connection, target, "error")

                    await db.write_async(recover)
                    service.request_schedule()
                    continue
                if pending.get("id") == first["receipt"]:
                    if old["state"] in {"failed", "closed", "cancelled"}:
                        raise FactoryError(
                            "interrupted_delivery",
                            "This Session closed during delivery. Inspect its History "
                            "before resuming.",
                        )
                    continue
            execution = await _target(service, store, first)
            if not execution or execution["runtime"].get("pending"):
                continue
            if execution["state"] != "running" and not await service.native.has_run_slot(
                service.wip_limit()
            ):
                continue
            frozen = await db.write_async(partial(_returns.bind, first=first, execution=execution))
            if frozen:
                await service.native.sessions.submit(execution, frozen)
        except FactoryError as exc:
            reason = str(exc)
            await db.write_async(partial(_undeliverable, first=first, reason=reason))
            if first["assignment_id"]:
                changed.add(first["assignment_id"])
    for identifier in changed:
        await service.assignment_changed(identifier)


async def final_answer(service: Any, execution: Json) -> str:
    runtime = execution["runtime"]
    run_id = runtime.get("run_id")
    if (
        not run_id
        or runtime.get("failure")
        or execution["kind"] != "participant"
        or not runtime.get("writer")
    ):
        return ""
    item = await service.records().assignments.assignment(runtime["assignment_id"])
    if execution["scope_id"] == item["leader_participant_id"]:
        return ""
    snapshot = await service.native.groups.inspect(
        execution["group_id"], execution["participant_id"], {"limit": 12}
    )
    if snapshot.generation_id != runtime["generation_id"]:
        return ""
    for message in reversed(snapshot.page.messages):
        if (
            message.run_id == run_id
            and message.role == "assistant"
            and not message.tool_calls
            and isinstance(message.content, str)
        ):
            return message.content[:4000]
    return ""

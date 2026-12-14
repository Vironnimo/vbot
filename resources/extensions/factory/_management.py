"""Operator actions and read models shared by the Factory page and CLI."""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from core.database import DatabaseUnavailableError
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger

from . import _returns
from ._assignments import assignment, decisions, fingerprint
from ._native_identities import personal_agents
from ._native_records import _get
from .store import FactoryError

if TYPE_CHECKING:
    import asyncio
    import sqlite3

    from .extension import FactoryExtension

type Json = dict[str, Any]
type AssignmentKey = tuple[str, str]
_LOGGER = get_logger("extensions.factory")
_RECENT_NOTIFICATIONS = 256


class FactoryManagement:
    def __init__(self, service: FactoryExtension) -> None:
        self.service = service
        self._approval_failures = LoggedConditions()
        self._notifying: dict[AssignmentKey, tuple[str, asyncio.Task[Any]]] = {}
        self._notified: OrderedDict[AssignmentKey, str] = OrderedDict()

    @staticmethod
    def _service_key(args: Json) -> str:
        # Retain only the digest of the caller's opaque submission receipt.
        return hashlib.sha256(args["request_id"].encode()).hexdigest()

    async def submit(self, args: Json, caller_name: str) -> Json:
        async with self.service.lock:
            row = await self.service.records().assignments.create(
                args["factory_id"],
                origin="service",
                scope=f"service:{caller_name}",
                request_id=self._service_key(args),
                brief=args["brief"],
            )
            await self.service.assignment_changed(row["id"])
        return {"assignment_id": row["id"], "state": row["state"]}

    async def outcome(self, args: Json, caller_name: str) -> Json:
        key = self._service_key(args)
        row = await self.service.records().database.read_async(
            lambda db: db.execute(
                "SELECT id AS assignment_id,state,result_revision,outcome "
                "FROM factory_assignments WHERE factory_id=? AND receipt_scope=? "
                "AND request_id=?",
                (args["factory_id"], f"service:{caller_name}", key),
            ).fetchone()
        )
        if not row:
            raise FactoryError("assignment_not_found", "Use the original Factory and request id.")
        return dict(row)

    async def operation(self, name: str, arguments: Json) -> Json:
        if name == "catalog":
            return await self._catalog()
        if name.startswith(("assignment.", "decision.", "participant.")):
            return await self.service.assignments.operation(name, arguments)
        if name == "board.get":
            from ._board import board_operation

            return await board_operation(self.service, arguments)
        if name == "review.resume":
            async with self.service.lock:
                factory_id = await self.service.records().database.write_async(
                    lambda c: _returns.resume_review(c, arguments["job_run_id"])
                )
                self.service.request_schedule()
                await self.service.native._publish(
                    "factories", await self.service.records().native.get_factory(factory_id)
                )
            return {"job_run_id": arguments["job_run_id"], "state": "pending"}
        if name.startswith("job.") or name.startswith("job_run.") or name == "dashboard.get":
            result = await self.service.job_management.operation(name, arguments)
            if result is not None:
                if name == "dashboard.get":
                    await self._enrich_dashboard(result)
                return result
        if name.partition(".")[0] in {"agent", "factory", "member", "conversation"}:
            return await self.service.native_management.operation(name, arguments)
        raise FactoryError(
            "unknown_operation", "Unknown Factory action. Refresh the operation catalog."
        )

    async def run_approvals(self, group_id: str, run_id: str) -> list[Json]:
        host = self.service.host
        if not host or not host.pending_approvals:
            return []
        try:
            pending = await host.pending_approvals(group_id, [run_id])
        except (DatabaseUnavailableError, OSError, RuntimeError, ValueError) as error:
            cause = type(error).__name__
            if self._approval_failures.started(run_id, cause):
                _LOGGER.warning("Factory approval check failed (run=%s cause=%s)", run_id, cause)
            return []
        if self._approval_failures.ended(run_id):
            _LOGGER.info("Factory approval check recovered (run=%s)", run_id)
        return list(pending.get("requests", ()))

    async def _approvals(
        self, factory_id: str | None = None, *, include_jobs: bool = False
    ) -> list[Json]:
        host = self.service.host
        if not host or not host.pending_approvals:
            return []
        targets: list[tuple[str, str, Json]] = []
        for execution in await self.service.native.all_executions(factory_id, state="running"):
            runtime = execution["runtime"]
            if execution["state"] == "running" and runtime.get("run_id"):
                targets.append(
                    (
                        execution["group_id"],
                        runtime["run_id"],
                        {"assignment_id": runtime.get("assignment_id")},
                    )
                )
        if include_jobs:
            targets.extend(
                await self.service.records().database.read_async(
                    lambda db: [
                        (group, run, {"job_run_id": job})
                        for group, run, job in db.execute(
                            "SELECT a.group_id,a.current_run_id,j.id FROM factory_job_attempts a "
                            "JOIN factory_job_runs j ON j.id=a.job_run_id WHERE "
                            "j.factory_id=? AND j.state='running' "
                            "AND a.current_run_id!='' AND a.next_check IS NOT NULL",
                            (factory_id,),
                        )
                    ]
                )
            )
        requests: list[Json] = []
        for group_id, run_id, extra in targets:
            pending = await self.run_approvals(group_id, run_id)
            requests.extend({**request, **extra} for request in pending)
        return requests

    async def attention_count(self) -> int:
        db = self.service.records().database
        count = await db.read_async(
            lambda c: int(
                c.execute(
                    "SELECT count(*) FROM ("
                    " SELECT d.id FROM factory_decisions d JOIN factory_assignments a ON "
                    "a.id=d.assignment_id "
                    " JOIN native_factories f ON f.id=a.factory_id WHERE d.required=1 "
                    "AND d.state='open' "
                    " AND a.state='active' AND f.state='active' UNION ALL "
                    " SELECT a.id FROM factory_assignments a JOIN native_factories f ON "
                    "f.id=a.factory_id "
                    " WHERE a.state='blocked' AND f.state='active' UNION ALL "
                    " SELECT r.job_run_id FROM factory_returns r JOIN native_factories f "
                    "ON f.id=r.factory_id "
                    " WHERE r.review=1 AND r.state='blocked' AND f.state='active')"
                ).fetchone()[0]
            )
        )
        return count + len(await self._approvals())

    async def _enrich_dashboard(self, result: Json) -> None:
        store = self.service.records()
        factory_id = result["factory"]["id"]
        rows = await store.assignments.list_assignments(factory_id, limit=51)
        result["assignments"] = rows[:50]
        result["next_after"] = rows[49]["id"] if len(rows) > 50 else ""
        result["decisions"] = await store.database.read_async(
            lambda c: [
                decision
                for (aid,) in c.execute(
                    "SELECT DISTINCT d.assignment_id FROM factory_decisions d JOIN "
                    "factory_assignments a "
                    "ON a.id=d.assignment_id WHERE d.factory_id=? AND d.state='open' "
                    "AND a.state IN ('active','done')",
                    (factory_id,),
                )
                for decision in decisions(c, aid, opened=True)
            ]
        )
        result["blocked_assignments"] = await store.database.read_async(
            lambda c: [
                dict(row)
                for row in c.execute(
                    "SELECT id,title,state,waiting_reason,revision,updated_at "
                    "FROM factory_assignments "
                    "WHERE factory_id=? AND state='blocked' ORDER BY updated_at DESC,id",
                    (factory_id,),
                )
            ]
        )
        result["approvals"] = await self._approvals(factory_id, include_jobs=True)
        result["reviews"] = await store.database.read_async(
            lambda c: _returns.reviews(c, factory_id)
        )

    def _forget_notification(self, scope: AssignmentKey) -> None:
        self._notified.pop(scope, None)
        pending = self._notifying.pop(scope, None)
        if pending:
            pending[1].cancel()

    def factory_archived(self, factory_id: str) -> None:
        for scope in self._notified.keys() | self._notifying.keys():
            if scope[0] == factory_id:
                self._forget_notification(scope)

    async def assignment_changed(self, assignment_id: str) -> None:
        def snapshot(db: sqlite3.Connection) -> tuple[Json, bool, Json | None]:
            item = assignment(db, assignment_id)
            archived = _get(db, "factory", item["factory_id"])["state"] == "archived"
            questions = decisions(db, assignment_id, opened=True)
            return item, archived, next((q for q in questions if q["required"]), None)

        item, archived, required = await self.service.records().database.read_async(snapshot)
        await self.service.native._publish("assignments", item)
        host = self.service.host
        if item["origin"] == "service" and host and host.services:
            host.services.publish("assignments")
        scope = (item["factory_id"], assignment_id)
        if (
            not host
            or not host.notify
            or archived
            or item["state"] in {"draft", "paused", "stopped"}
        ):
            self._forget_notification(scope)
            return
        route = f"/assignment/{assignment_id}"
        if item["state"] == "blocked":
            message = item["waiting_reason"]
            key = "blocked:" + fingerprint(message)
        elif required:
            key = required["id"]
            route += f"/decision/{key}"
            message = required["question"]
        elif item["result_revision"]:
            key = f"result:{item['result_revision']}"
            message = item["outcome"] or "A result is ready to inspect."
        else:
            self._forget_notification(scope)
            return
        if self._notified.get(scope) == key:
            self._notified.move_to_end(scope)
            return
        pending = self._notifying.get(scope)
        if pending and pending[0] == key:
            return
        self._forget_notification(scope)
        notify = host.notify
        title = item["title"][:200] or "Software Factory"

        async def deliver() -> bool:
            try:
                await notify(
                    title,
                    message[:2000],
                    page_id="board",
                    route=route,
                    key=f"assignment:{assignment_id}",
                )
            except (RuntimeError, ValueError) as error:
                _LOGGER.warning(
                    "Factory notification failed (assignment=%s cause=%s)",
                    assignment_id,
                    type(error).__name__,
                )
                return False
            return True

        task = self.service.spawn(deliver())
        self._notifying[scope] = key, task

        def delivered(completed: asyncio.Task[Any]) -> None:
            # A pause or a different notice may already have superseded this attempt.
            if self._notifying.get(scope) != (key, completed):
                return
            del self._notifying[scope]
            if not completed.cancelled() and completed.exception() is None and completed.result():
                self._notified[scope] = key
                if len(self._notified) > _RECENT_NOTIFICATIONS:
                    self._notified.popitem(last=False)

        task.add_done_callback(delivered)

    async def _catalog(self) -> Json:
        service = self.service
        store = service.records()
        assert service.host is not None and service.host.catalog is not None
        catalog = await service.host.catalog()
        pending = await service.native_management.identities.pending_profiles()
        by_project = await self._project_profiles(catalog)
        factories: list[Json] = []
        after = ""
        while True:
            page = await store.native.list_factories(after=after, limit=100)
            factories.extend(page)
            if len(page) < 100:
                break
            after = page[-1]["id"]
        return {
            "catalog": {
                **catalog,
                "agents": personal_agents(catalog),
                "projects": [
                    {
                        **item,
                        "factory_agents": by_project.get(item["id"], []),
                        "pending_factory_agents": pending.get(item["id"], []),
                    }
                    for item in catalog["projects"]
                ],
                "factories": factories,
            },
            "triggers_available": service.host.triggers is not None,
        }

    async def _project_profiles(self, catalog: Json) -> dict[str, list[Json]]:
        by_project: dict[str, list[Json]] = {}
        owned = [agent for agent in catalog["agents"] if agent.get("extension_owner") == "factory"]
        if owned:
            projects = await self.service.records().native.workflow_profile_projects()
            for agent in owned:
                project = projects.get((agent["id"], agent["incarnation"]))
                if project:
                    by_project.setdefault(project, []).append(agent)
        return by_project

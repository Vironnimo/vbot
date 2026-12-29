"""Factory orchestration, admission and owner-bound change publication."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Coroutine
from datetime import UTC, datetime
from typing import Any, cast

from core.database import DatabaseUnavailableError
from core.extensions import ExtensionAPI
from core.extensions.operations import ExtensionHost
from core.tools import ToolContext, tool_failure
from core.utils.logging import get_logger
from core.utils.timestamps import parse_canonical_timestamp

from . import _followup, _returns
from ._job_agent_text import JOB_PRIVATE_TOOLS
from .store import (
    DATABASE_NAME,
    MIGRATIONS,
    SCHEMA_SQL,
    FactoryError,
    FactoryStore,
)

type Json = dict[str, Any]
_LOGGER = get_logger("extensions.factory")


async def _wait_for_scheduler(recovered: asyncio.Event, delay: float) -> None:
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(delay):
            await recovered.wait()


class FactoryExtension:
    """One serialized scheduler; execution and persistence stay behind this owner."""

    def __init__(self, api: ExtensionAPI) -> None:
        from ._assignment_management import AssignmentManagement
        from ._assignment_tools import AssignmentTools
        from ._job_execution import FactoryJobExecution
        from ._job_management import FactoryJobManagement
        from ._job_tools import FactoryJobTools
        from ._job_triggers import FactoryJobTriggers
        from ._management import FactoryManagement
        from ._native_execution import NativeFactoryExecution
        from ._native_management import NativeFactoryManagement
        from ._public_tool import FactoryPublicTool

        self.api = api
        self.host: ExtensionHost | None = None
        self.store: FactoryStore | None = None
        self.lock = asyncio.Lock()
        self.native = NativeFactoryExecution(self)
        self.native_management = NativeFactoryManagement(self)
        self.management = FactoryManagement(self)
        self.assignments = AssignmentManagement(self)
        self.assignment_tools = AssignmentTools(self)
        self.job_triggers = FactoryJobTriggers(self)
        self.job_execution = FactoryJobExecution(self)
        self.job_tools = FactoryJobTools(self)
        self.job_management = FactoryJobManagement(self)
        self.public_tool_handler = FactoryPublicTool(self)
        self._tasks: set[asyncio.Task[Any]] = set()
        self._scheduler_task: asyncio.Task[Any] | None = None
        self._schedule_requested = False
        self._schedule_recovered: asyncio.Event | None = None
        self._wake: asyncio.TimerHandle | None = None
        self._turn = 0
        self._scheduling = asyncio.Lock()
        self._starting = False
        self._closing = False

    def records(self) -> FactoryStore:
        if self.store is None or self.host is None or self._closing:
            raise FactoryError(
                "factory_unavailable",
                "The Factory is unavailable. Wait for its Extension to load, then retry.",
            )
        return self.store

    async def start(self, host: ExtensionHost) -> None:
        if host.open_database is None or host.temporary_agents is None:
            raise RuntimeError("Factory requires the owner-bound Extension host")
        self._closing = False
        self.host = host
        self._starting = True
        self.store = FactoryStore(await host.open_database(DATABASE_NAME, SCHEMA_SQL, MIGRATIONS))
        await self.native_management.identities.acknowledge_memberships()
        await self.native.reconcile()
        await self.job_execution.reconcile()
        await self._archive_orphaned_groups()
        if host.triggers is not None:
            await self.job_triggers.sync()
            host.triggers.set_handler(self.job_triggers.fire)
        self._starting = False
        await self.schedule()

    async def _archive_orphaned_groups(self) -> None:
        host = self.host
        if host is None or host.temporary_agents is None:
            return
        groups = host.temporary_agents
        if not hasattr(groups, "groups"):
            return
        active_native = await self.native.group_ids()
        after = ""
        while True:
            page = await groups.groups(after=after, limit=100)
            if not page:
                break
            for group_id in page:
                if self.job_execution.owns(group_id) or group_id in active_native:
                    continue
                with contextlib.suppress(Exception):
                    await groups.close_group(group_id)
                with contextlib.suppress(Exception):
                    await groups.archive_group(group_id)
            if len(page) < 100:
                break
            after = page[-1]

    def spawn(self, coroutine: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coroutine, name="factory-work")
        self._tasks.add(task)

        def settled(completed: asyncio.Task[Any]) -> None:
            self._tasks.discard(completed)
            if not completed.cancelled() and completed.exception() is not None:
                _LOGGER.error("Factory background work failed", exc_info=completed.exception())

        task.add_done_callback(settled)
        return task

    def request_schedule(self) -> None:
        if self._closing or self._starting or self.native.quiescing:
            return
        self._schedule_requested = True
        if self._scheduler_task is None or self._scheduler_task.done():
            self._scheduler_task = self.spawn(self._run_schedule())

    async def _run_schedule(self) -> None:
        while self._schedule_requested and not self._closing:
            if self._schedule_recovered is not None:
                await _wait_for_scheduler(self._schedule_recovered, 30)
            self._schedule_requested = False
            await self.schedule()

    def wip_limit(self) -> int | None:
        config = self.api.get_config()
        value = config.get("wip_limit", 0)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value == value
            and abs(value) < float("inf")
        ):
            parsed = int(value)
            return min(parsed, 10000) if parsed > 0 else None
        return None

    async def schedule(self) -> None:
        """Retain work from startup and config changes as well as background requests."""
        try:
            await self._schedule_once()
        except (DatabaseUnavailableError, OSError) as error:
            if self._schedule_recovered is None:
                _LOGGER.warning("Factory scheduling deferred (cause=%s)", type(error).__name__)
                self._schedule_recovered = asyncio.Event()
            self.request_schedule()
        else:
            # A direct config-change pass can recover before the retry. New
            # requests must not wait behind the old failure's timer.
            if self._schedule_recovered is not None:
                self._schedule_recovered.set()
                self._schedule_recovered = None

    async def _schedule_once(self) -> None:
        """Rotate the first admission opportunity, even when WIP is one."""
        async with self._scheduling:
            if self._closing or self._starting or self.native.quiescing or self.store is None:
                return
            await self.job_execution.recheck()
            turn = self._turn
            self._turn = (turn + 1) % 4
            for index in range(4):
                if self._closing or self.native.quiescing:
                    return
                match (index + turn) % 4:
                    case 0:
                        async with self.lock:
                            await self.native.schedule(self.wip_limit())
                    case 1:
                        async with self.lock:
                            await _followup.dispatch(self)
                    case 2:
                        await self.job_execution.schedule()
                    case 3:
                        if hasattr(
                            self.native.groups, "wake_inputs"
                        ) and await self.native.has_run_slot(self.wip_limit()):
                            await self.native.groups.wake_inputs()
            await self._arm_check()
            await self._badge()

    async def _arm_check(self) -> None:
        from ._board import next_cutoff

        db = self.records().database
        native = await self.native.next_deadline()
        deadlines = [native] if native is not None else []
        job = await db.read_async(
            lambda c: c.execute(
                "SELECT min(next_check) FROM factory_job_attempts WHERE next_check IS NOT NULL"
            ).fetchone()[0]
        )
        for value in (job, await next_cutoff(db)):
            if value:
                deadlines.append(
                    (parse_canonical_timestamp(value) - datetime.now(UTC)).total_seconds()
                )
        if self._wake:
            self._wake.cancel()
            self._wake = None
        if deadlines and not self._closing and not self.native.quiescing:
            self._wake = asyncio.get_running_loop().call_later(
                max(0.5, min(deadlines)), self.request_schedule
            )

    async def writers_busy(self, factory_id: str, *, exclude: str = "") -> bool:
        return await self.records().database.read_async(
            lambda c: bool(
                c.execute(
                    "SELECT 1 FROM native_executions WHERE factory_id=? AND id!=? AND "
                    "state IN ('admitting','running','draining') AND "
                    "COALESCE(json_extract(body_json,'$.runtime.writer'),1)=1 LIMIT 1",
                    (factory_id, exclude),
                ).fetchone()
                or (
                    c.execute(
                        # Search the running and closing indexes independently instead of
                        # checking every historical Job Run for a closing attempt.
                        "SELECT 1 FROM factory_job_runs WHERE factory_id=? AND state='running' "
                        "UNION ALL "
                        "SELECT 1 FROM factory_job_attempts a "
                        "JOIN factory_job_runs j ON j.id=a.job_run_id "
                        "WHERE a.phase='closing' AND j.factory_id=? LIMIT 1",
                        (factory_id, factory_id),
                    ).fetchone()
                )
            )
        )

    async def can_deliver(self, execution: Json, pending: Json) -> bool:
        return await self.records().database.read_async(
            lambda c: _returns.can_deliver(c, execution["id"], pending["id"])
        )

    async def review_sources(self, execution: Json) -> list[str]:
        return await self.records().database.read_async(
            lambda c: _returns.review_sources(c, execution)
        )

    async def native_admitted(self, execution: Json, pending: Json) -> None:
        if pending["kind"] == "human" and execution["kind"] == "participant":
            await self.records().assignments.activate_draft(execution)
        await self.native_acknowledged(execution, pending)

    async def native_acknowledged(self, execution: Json, pending: Json) -> None:
        if pending.get("factory_return"):
            await self.records().database.write_async(
                lambda c: _returns.acknowledge(c, execution, pending)
            )
            self.request_schedule()

    async def native_observed(self, execution: Json, context: Any) -> None:
        if execution["kind"] == "participant":
            await self.assignments.capture_source(execution)

    async def native_settled(self, execution: Json, outcome: str) -> None:
        summary = ""
        if outcome == "success":
            try:
                summary = await _followup.final_answer(self, execution)
            except Exception:
                _LOGGER.warning("Factory answer unavailable at settlement", exc_info=True)
        aid = await self.records().database.write_async(
            lambda c: _followup.settle(c, execution, outcome, summary)
        )
        if aid:
            await self.assignment_changed(aid)
        elif execution["kind"] == "topic" and self.host and self.host.publish_change:
            self.host.publish_change("job_runs", [], execution["revision"])
        self.request_schedule()

    async def assignment_changed(self, assignment_id: str) -> None:
        self.request_schedule()
        await self.management.assignment_changed(assignment_id)

    def _runtime_owner(self, context: Any) -> Any:
        group_id = context.binding.group_id
        if self.job_execution.owns(group_id):
            return self.job_execution
        return self.native.sessions

    async def before_request(self, context: Any) -> Any:
        return await self._runtime_owner(context).before_request(context)

    async def before_model_request(self, context: Any) -> None:
        await self._runtime_owner(context).before_model_request(context)

    async def before_tool_call(
        self, context: Any, *, tool_name: str, tool_call_id: str
    ) -> str | None:
        return cast(
            str | None,
            await self._runtime_owner(context).before_tool_call(
                context, tool_name=tool_name, tool_call_id=tool_call_id
            ),
        )

    async def acknowledge_delivery(self, context: Any, delivery: Any) -> None:
        await self._runtime_owner(context).acknowledge_delivery(context, delivery)

    async def run_finished(self, context: Any, *, outcome: str) -> None:
        await self._runtime_owner(context).run_finished(context, outcome=outcome)

    async def quiesce(self, reason: str = "extension") -> None:
        self.native.quiescing = True
        if self._wake:
            self._wake.cancel()
        await self.job_execution.quiesce(reason)

    async def config_changed(self, _previous: Json, _current: Json) -> None:
        await self.schedule()

    async def _badge(self) -> None:
        host = self.host
        if host is not None and host.set_page_badge is not None and self.store is not None:
            host.set_page_badge(
                "board",
                await self.job_execution.attention_count()
                + await self.management.attention_count(),
            )

    async def _projects(self) -> list[Json]:
        host = self.host
        assert host is not None and host.catalog is not None
        projects: list[Json] = (await host.catalog())["projects"]
        return projects

    async def project(self, project_id: str) -> Json:
        found = next((item for item in await self._projects() if item["id"] == project_id), None)
        if found is None:
            raise FactoryError(
                "project_not_found",
                f"Project {project_id!r} does not exist. Choose an existing Project.",
            )
        return found

    async def public_tool(self, context: ToolContext, arguments: Json) -> Json:
        return await self.public_tool_handler.handle(context, arguments)

    async def private_tool(self, name: str, context: ToolContext, arguments: Json) -> Json:
        if name == "factory_assignments":
            return await self.assignment_tools.call(context, arguments)
        if name == "factory_board":
            from ._board import board_tool

            return await board_tool(self, context, arguments)
        if name in JOB_PRIVATE_TOOLS:
            return await self.job_tools.handle(name, context, arguments)
        if name in {"factory_settings", "factory_members"}:
            return await self.native_management.private_tool(name, context, arguments)
        return tool_failure("unknown_tool", f"Unknown Factory tool: {name}.")

    async def close(self) -> None:
        self._closing = True
        if self._wake:
            self._wake.cancel()
        host = self.host
        if host is not None and host.triggers is not None:
            # A retired registration's triggers are released by the host.
            with contextlib.suppress(Exception):
                host.triggers.set_handler(None)
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.store = None
        self.host = None

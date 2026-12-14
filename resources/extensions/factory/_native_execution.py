"""Native Factory admission over canonical identity-backed owned Sessions.

All domain transitions share FactoryExtension.lock. Durable execution records
hold exact input intentions; the host alone owns Runs, receipts and draining.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

from core.chat import parse_bare_model
from core.tools import ToolContext
from core.utils.logging import get_logger
from core.utils.timestamps import parse_canonical_timestamp, utc_now_timestamp

from ._native_sessions import NativeSessions
from .store import FactoryError

type Json = dict[str, Any]


_LOGGER = get_logger("extensions.factory")
_TERMINAL = frozenset({"closed", "failed", "cancelled"})


class NativeFactoryExecution:
    """Native scope coordination, scheduling and durable work intentions."""

    def __init__(self, service: Any) -> None:
        self.service = service
        self.quiescing = False
        self.sessions = NativeSessions(self)

    @property
    def store(self) -> Any:
        return self.service.records().native

    @property
    def groups(self) -> Any:
        return self.service.host.temporary_agents

    @staticmethod
    def owns(group_id: str) -> bool:
        return group_id.startswith("native.")

    @staticmethod
    def topic_epoch(factory: Json, member: Json) -> int:
        return int((factory["revision"] << 32) + member["revision"])

    @property
    def discussions(self) -> Any:
        if not hasattr(self, "_discussions"):
            from ._native_discussions import NativeDiscussions

            self._discussions = NativeDiscussions(self)
        return self._discussions

    async def _all(self, method: str, *args: Any, **kwargs: Any) -> list[Json]:
        result: list[Json] = []
        after = ""
        while True:
            page = await getattr(self.store, method)(*args, after=after, limit=100, **kwargs)
            result.extend(page)
            if len(page) < 100:
                return result
            after = page[-1]["id"]

    async def all_executions(
        self, factory_id: str | None = None, *, state: str | None = None
    ) -> list[Json]:
        return await self._all("list_executions", factory_id, state=state)

    async def group_ids(self) -> set[str]:
        return {item["group_id"] for item in await self.all_executions()}

    async def _find(self, group_id: str) -> Json:
        # The opaque execution id is the sole native group suffix, never a
        # caller-selected member or task id.
        if not self.owns(group_id):
            raise FactoryError("stale_run", "This Factory execution is no longer current.")
        execution: Json = await self.store.get_execution(group_id.removeprefix("native."))
        if execution["group_id"] != group_id:
            raise FactoryError("stale_run", "This Factory execution is no longer current.")
        return execution

    async def _scope(self, execution: Json) -> tuple[Json, Json, Json]:
        factory = await self.store.get_factory(execution["factory_id"])
        member = await self.store.get_member(execution["member_id"])
        if execution["kind"] == "participant":
            scope = await self.assignments.participant(execution["scope_id"])
        else:
            scope = await self.store.get_topic(execution["scope_id"])
        return factory, member, scope

    async def _valid(self, execution: Json) -> bool:
        return await self._current_scope(execution) is not None

    @property
    def assignments(self) -> Any:
        return self.service.records().assignments

    @staticmethod
    def _boundary(factory: Json) -> Json:
        # A pause, resume or rename does not change the Session's immutable grants.
        return {key: factory.get(key) for key in ("leader_member_id", "config", "remit")}

    async def _current_scope(
        self, execution: Json, *, include_paused: bool = False
    ) -> tuple[Json, Json, Json] | None:
        if self.quiescing or execution["state"] in _TERMINAL | {"draining"}:
            return None
        if execution["kind"] not in {"topic", "participant"}:
            return None
        factory, member, scope = await self._scope(execution)
        runtime = execution["runtime"]
        if (
            factory["state"] not in ({"active", "paused"} if include_paused else {"active"})
            or member["state"] != "active"
            or member["factory_id"] != factory["id"]
            or scope["factory_id"] != factory["id"]
            or runtime.get("member_revision") != member["revision"]
            or ("agent_proof" in runtime and runtime["agent_proof"] != member.get("agent_proof"))
        ):
            return None
        if "boundary" in runtime:
            if runtime["boundary"] != self._boundary(factory):
                return None
        elif runtime.get("factory_revision") != factory["revision"]:
            return None
        if execution["kind"] == "participant":
            assignment = await self.assignments.assignment(scope["assignment_id"])
            allowed = {"active", "draft"}
            if assignment["leader_participant_id"] == scope["id"]:
                allowed.update(("done", "blocked"))
            if include_paused:
                allowed.add("paused")
            if (
                scope["state"] != "active"
                or scope["epoch"] != execution["epoch"]
                or execution["participant_id"] != scope["id"]
                or scope["member_id"] != member["id"]
                or scope["agent_proof"] != member["agent_proof"]
                or assignment["factory_id"] != factory["id"]
                or assignment["state"] not in allowed
                or (assignment["leader_participant_id"] == scope["id"])
                != (factory["leader_member_id"] == member["id"])
            ):
                return None
        elif (
            scope["state"] != "open"
            or member["id"] not in scope["participants"]
            or execution["participant_id"] != member["id"]
            or (scope.get("native_chat") and not runtime.get("native_chat"))
        ):
            return None
        return factory, member, scope

    async def writable(self, execution: Json, *, include_paused: bool = False) -> bool:
        current = await self._current_scope(execution, include_paused=include_paused)
        if current is None:
            return False
        factory, member, scope = current
        if member["id"] != factory["leader_member_id"]:
            return False
        if execution["kind"] == "topic":
            return bool(scope.get("native_chat") and scope.get("direct_member_id") == member["id"])
        return True

    async def actor(self, context: ToolContext) -> Json:
        owner = context.execution_owner
        if owner is None or owner.extension != "factory":
            raise FactoryError(
                "participant_required", "Use this Tool in an active Factory Leader Chat Session."
            )
        execution = await self._find(owner.group_id)
        runtime = execution["runtime"]
        address = runtime.get("address", {})
        current = await self._current_scope(execution)
        if (
            current is None
            or execution["state"] != "running"
            or owner.epoch != runtime.get("group_epoch")
            or owner.participant_id != execution["participant_id"]
            or owner.generation_id != runtime.get("generation_id")
            or context.agent_id != address.get("agent_id")
            or context.session_id != address.get("session_id")
            or context.run_id != runtime.get("run_id")
        ):
            raise FactoryError("stale_run", "This Factory execution is no longer current.")
        factory, member, scope = current
        participant = scope if execution["kind"] == "participant" else {}
        if not await self.check_member_profile(execution, member):
            raise FactoryError("member_profile_unavailable", "This Agent profile is unavailable.")
        assignment = (
            await self.assignments.assignment(participant["assignment_id"]) if participant else {}
        )
        return {
            "factory": factory,
            "member": member,
            "participant": participant,
            "assignment": assignment,
            "assignment_id": assignment.get("id", ""),
            "task": {},
            "topic": scope if execution["kind"] == "topic" else {},
            "epoch": execution["epoch"],
            "execution": execution,
        }

    async def _publish(self, resource: str, record: Json) -> None:
        host = self.service.host
        if host is not None and host.publish_change is not None:
            host.publish_change(resource, [record["id"]], record["revision"])

    async def changed(self, resource: str, record: Json, previous: Json | None = None) -> None:
        """Reconcile domain mutations while their caller holds the service lock."""
        await self._publish(resource, record)
        if resource not in {"members", "factories", "topics"}:
            self.service.request_schedule()
            return
        factory_id = record["id"] if resource == "factories" else record["factory_id"]
        if resource == "factories" and record["state"] == "archived":
            self.service.management.factory_archived(factory_id)
        if resource == "members" and record["state"] == "retired":
            self.sessions.invalidate_jobs(factory_id)
        executions = await self._all(
            "list_executions",
            factory_id,
            scope_id=record["id"] if resource == "topics" else None,
            member_id=record["id"] if resource == "members" else None,
        )
        for execution in executions:
            archive = (resource == "factories" and record["state"] == "archived") or (
                resource == "members"
                and record["state"] == "retired"
                and execution["member_id"] == record["id"]
            )
            if archive:
                await self.sessions.drain(execution, archive=True)
            elif execution["state"] not in _TERMINAL | {"draining"}:
                await self._fence(execution)
        if resource in {"factories", "members"}:
            await self.service.job_triggers.sync()
            job_execution = self.service.job_execution
            if (resource == "factories" and record["state"] == "archived") or (
                resource == "members" and record["state"] == "retired"
            ):
                for run in await self.service.records().jobs.list_active_runs():
                    if run["factory_id"] == factory_id and (
                        resource == "factories" or run["member_id"] == record["id"]
                    ):
                        await job_execution.cancel_run(run["id"])
            await self.service._badge()
        self.service.request_schedule()

    async def _fence(self, execution: Json) -> bool:
        if await self._valid(execution):
            return False
        if await self._current_scope(execution, include_paused=True):
            if execution["state"] != "suspended":
                await self.sessions.drain(execution, final_state="suspended")
        else:
            await self.sessions.drain(execution)
        return True

    async def block(self, execution: Json, reason: str, detail: Json | None = None) -> None:
        runtime = {**execution["runtime"], "failure": reason, "limit_hit": detail}
        if execution["kind"] == "topic":
            posts = await self.store.recent_posts(execution["scope_id"], limit=1)
            runtime["failed_sequence"] = posts[-1]["sequence"] if posts else 0
        saved = await self.store.change_execution(execution["id"], {"runtime": runtime})
        _LOGGER.warning("Factory Session blocked (execution=%s reason=%s)", saved["id"], reason)
        await self.service.native_settled(saved, "error")
        await self.sessions.drain(saved, final_state="failed")
        await self.publish_scope(saved)

    async def publish_scope(self, execution: Json) -> None:
        if execution["kind"] == "topic":
            await self._publish("topics", await self.store.get_topic(execution["scope_id"]))
        else:
            participant = await self.assignments.participant(execution["scope_id"])
            await self._publish(
                "assignments", await self.assignments.assignment(participant["assignment_id"])
            )

    async def check_member_profile(self, execution: Json, member: Json) -> bool:
        (profile,) = await self.service.native_management.identities.member_profiles([member])
        if profile["profile_available"]:
            return True
        await self.block(execution, "member_profile_unavailable")
        return False

    async def prepare_participant(self, participant: Json) -> Json:
        from ._followup import _bump_epoch

        member = await self.store.get_member(participant["member_id"])
        previous = await self.store.latest_execution("participant", participant["id"], member["id"])
        if (
            previous
            and previous["epoch"] == participant["epoch"]
            and previous["state"] in _TERMINAL
        ):
            if (
                member["state"] != "active"
                or member.get("agent_proof") != participant["agent_proof"]
            ):
                raise FactoryError(
                    "member_retired", "The participant's original Agent is unavailable."
                )
            participant = await self.store.database.write_async(
                lambda db: _bump_epoch(db, participant)
            )
        return await self._prepare("participant", participant, member)

    async def prepare_intake(self, factory: Json, *, topic_id: str = "", receipt: str = "") -> Json:
        from ._conversations import prepare_topic

        topic = await prepare_topic(self, factory, topic_id=topic_id, receipt=receipt)
        member = await self.store.get_member(factory["leader_member_id"])
        return await self._prepare("topic", topic, member)

    async def _prepare(self, kind: str, scope: Json, member: Json) -> Json:
        factory = await self.store.get_factory(scope["factory_id"])
        participant = kind == "participant"
        epoch = scope["epoch"] if participant else self.topic_epoch(factory, member)
        previous = await self.store.latest_execution(kind, scope["id"], member["id"])
        if previous:
            if (not participant or previous["epoch"] == epoch) and await self._valid(previous):
                return cast(Json, previous)
            if participant and previous["epoch"] >= epoch:
                raise FactoryError("stale_execution", "This participant needs a fresh Session.")
            if not participant:
                epoch = max(epoch, previous["epoch"] + 1)
        return cast(
            Json,
            await self.store.create_execution(
                scope["factory_id"],
                kind,
                scope["id"],
                member["id"],
                epoch,
                group_id="",
                participant_id=scope["id"] if participant else member["id"],
                runtime={
                    "member_revision": member["revision"],
                    "agent_proof": member.get("agent_proof"),
                    "factory_revision": factory["revision"],
                    "boundary": self._boundary(factory),
                    "native_chat": bool(scope.get("native_chat")) and not participant,
                    "assignment_id": scope.get("assignment_id"),
                    "writer": not (participant and scope.get("independent")),
                    "predecessor": previous["id"] if previous else None,
                },
                state="idle",
            ),
        )

    async def next_deadline(self) -> float | None:
        value = await self.store.next_execution_check()
        return (
            max(0.0, (parse_canonical_timestamp(value) - datetime.now(UTC)).total_seconds())
            if value
            else None
        )

    async def schedule(self, limit: int | None) -> None:
        """Reconcile due work and guard paused or retired scopes before new starts."""
        if self.quiescing:
            return
        await self._reconcile_executions(startup=False)
        await self.discussions.schedule(limit)

    async def has_run_slot(self, limit: int | None) -> bool:
        if limit is None or limit <= 0:
            return True
        return bool(await self.service.records().jobs.working_count() < limit)

    @staticmethod
    def _model_allowed(model: str, allowed: list[str]) -> bool:
        return model in allowed or parse_bare_model(model) in allowed

    async def reconcile(self) -> None:
        self.quiescing = False
        async with self.service.lock:
            from ._native_recovery import recover_archives

            await recover_archives(self)
            await self._reconcile_executions(startup=True)

    async def _reconcile_executions(self, *, startup: bool) -> None:
        now = utc_now_timestamp()
        executions = (
            await self.all_executions() if startup else await self.store.due_executions(now)
        )
        for execution in executions:
            state, runtime = execution["state"], execution["runtime"]
            if state in _TERMINAL or state == "pending":
                continue
            if state == "draining":
                if startup or (runtime.get("next_check") or "") <= now:
                    await self.sessions.drain(
                        execution,
                        final_state=runtime.get("final_state")
                        or ("failed" if runtime.get("failure") else "closed"),
                        archive=bool(runtime.get("archive")),
                    )
                continue
            if await self._fence(execution):
                continue
            if state == "suspended":
                execution = await self.store.change_execution(execution["id"], {"state": "idle"})
                self.service.request_schedule()
                startup_check = True
            else:
                startup_check = startup
            if startup_check or (runtime.get("next_check") and runtime["next_check"] <= now):
                await self.sessions.reconcile(execution, reopen=startup_check)

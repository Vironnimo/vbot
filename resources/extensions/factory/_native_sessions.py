"""Native Sessions: bind an identity, reserve capacity, and settle exact owned Runs."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, cast

from core.agents.temporary_execution import TemporaryRunInput
from core.extensions import PreparedSessionDelivery, SessionRequestContext
from core.runs import ActiveRunError, RunAdmissionBlockedError, RunExecutionOwner
from core.sessions import OwnedRunRecord, SessionAddress, TemporarySessionBinding
from core.utils.ids import new_id
from core.utils.timestamps import format_canonical_timestamp

from ._job_agent_text import format_leader_jobs_context
from ._native_agent_text import _data, tool_refusal
from ._native_binding import (
    ASSIGNMENTS,
    BOARD,
    PRIVATE,
    PUBLIC_TOOL_NAME,
    grants_for,
    session_config,
)
from ._native_policy import tool_permitted
from .store import FactoryError

if TYPE_CHECKING:
    from ._native_execution import NativeFactoryExecution

type Json = dict[str, Any]
type InputDecision = Literal["allow", "defer", "suspend", "revoke"]


def _check_in(seconds: int = 30) -> str:
    return format_canonical_timestamp(datetime.now(UTC) + timedelta(seconds=seconds))


def _address(binding: TemporarySessionBinding) -> Json:
    address = binding.address
    return {
        "project_id": address.project_id,
        "agent_id": address.agent_id,
        "session_id": address.session_id,
    }


def _outcome(status: str | None) -> str:
    if status in {"completed", "success"}:
        return "success"
    return "cancelled" if status in {"cancelled", "canceled"} else "error"


class NativeSessions:
    """All state transitions hold the shared lock. Starts and drains run outside it."""

    def __init__(self, native: NativeFactoryExecution) -> None:
        self.native = native
        self.service = native.service
        self._scheduled: set[str] = set()
        self._launching: dict[str, asyncio.Event] = {}
        self._catalogs: dict[str, tuple[str, str]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._draining: set[str] = set()

    @property
    def store(self) -> Any:
        return self.native.store

    @property
    def groups(self) -> Any:
        return self.native.groups

    async def _change(self, execution: Json, *, state: str | None = None, **runtime: Any) -> Json:
        return cast(
            Json,
            await self.store.change_execution(
                execution["id"],
                {"state": state or execution["state"], "runtime": runtime},
                expected_revision=execution["revision"],
            ),
        )

    async def drain(
        self,
        execution: Json,
        *,
        final_state: str = "closed",
        archive: bool = False,
    ) -> None:
        execution = await self._change(
            execution,
            state="draining",
            final_state=final_state,
            archive=archive,
            settle_on_pause=final_state == "suspended"
            and (
                execution["state"] == "running" or bool(execution["runtime"].get("settle_on_pause"))
            ),
            next_check=_check_in(),
        )
        if execution["id"] not in self._draining:
            self._draining.add(execution["id"])
            self.service.spawn(self._close(execution))
        self.service.request_schedule()

    async def _close(self, execution: Json) -> None:
        execution_id = execution["id"]
        try:
            async with self._locks.setdefault(execution_id, asyncio.Lock()):
                async with self.service.lock:
                    current = await self.store.get_execution(execution_id)
                    if current["state"] != "draining":
                        return
                    runtime = current["runtime"]
                    suspend = runtime["final_state"] == "suspended"
                await self.groups.close_group(execution["group_id"], withdraw_inputs=not suspend)
                if runtime["archive"]:
                    await self.groups.archive_group(execution["group_id"])
                async with self.service.lock:
                    if self.service._closing:
                        return
                    current = await self.store.get_execution(execution_id)
                    if current["state"] == "draining":
                        if (
                            current["runtime"]["archive"] != runtime["archive"]
                            or current["runtime"]["final_state"] != runtime["final_state"]
                        ):
                            await self._change(current, next_check=_check_in(0))
                        else:
                            if runtime.get("settle_on_pause") and runtime.get("run_id"):
                                # Drain interrupted this turn, not the Job review
                                # obligation. Resume may dispatch it once again.
                                if runtime.get("admission"):
                                    current = await self._commit_admission(current)
                                current = await self._repair_receipts(current)
                                await self.service.native_settled(current, "error")
                            await self._change(
                                current,
                                state=runtime["final_state"],
                                next_check=None,
                                human_reservation=None,
                                settle_on_pause=False,
                                group_epoch=None,
                            )
                        self.service.request_schedule()
        finally:
            self._draining.discard(execution_id)

    def invalidate_jobs(self, factory_id: str) -> None:
        self._catalogs.pop(factory_id, None)

    async def _catalog(self, factory_id: str) -> tuple[str, str]:
        if factory_id not in self._catalogs:
            jobs = await self.service.records().jobs.list_jobs(factory_id)
            content = format_leader_jobs_context(jobs)
            self._catalogs[factory_id] = hashlib.sha256(content.encode()).hexdigest(), content
        return self._catalogs[factory_id]

    async def prepare(self, execution: Json) -> tuple[Json, Any]:
        """Prepare a Session without sending or claiming an input."""
        if not await self.native._valid(execution):
            raise FactoryError("stale_execution", "This Session is no longer available.")
        factory, member, scope = await self.native._scope(execution)
        if not await self.native.check_member_profile(execution, member):
            raise FactoryError("member_profile_unavailable", "This Agent profile is unavailable.")
        runtime = execution["runtime"]
        if not runtime.get("address"):
            project = await self.service.project(factory["project_id"])
            participant = scope if execution["kind"] == "participant" else None
            catalog_hash, catalog = (
                await self._catalog(factory["id"])
                if factory["leader_member_id"] == member["id"]
                else ("", "")
            )
            config = session_config(
                project,
                factory,
                member,
                participant=participant,
                topic=None if participant else scope,
                jobs_context=catalog,
            )
            allowed_models = factory.get("config", {}).get("allowed_models")
            if allowed_models is not None:
                preview = await self.service.host.inspect_prompt(config, factory["project_id"])
                if not self.native._model_allowed(preview["model"], allowed_models):
                    raise FactoryError(
                        "model_unavailable",
                        "This Model is outside the Factory configuration boundary.",
                    )
            # Creation and the Factory write use different databases. After a lost
            # response the exact persisted execution group still owns its binding.
            existing = await self.groups.list(execution["group_id"])
            if existing:
                (binding,) = existing
                if (
                    binding.participant_id != execution["participant_id"]
                    or binding.config.get("identity_incarnation") != member["agent_proof"]
                    or binding.config.get("identity_agent") != member["agent_id"]
                ):
                    raise FactoryError("stale_execution", "The Session binding has changed.")
                catalog_hash = ""
            else:
                binding = await self.groups.create(
                    execution["group_id"],
                    execution["participant_id"],
                    config,
                    project_id=factory["project_id"],
                )
            # A pre-upgrade creation can have committed before the Factory
            # recorded its address. Never infer new grants from today's request.
            grants = binding.config.get("private_tools") or []
            if (participant or runtime.get("native_chat")) and not set(
                config.private_tools or []
            ).issubset(grants):
                raise FactoryError(
                    "private_tool_unavailable", "This Session lacks a required Factory Tool."
                )
            execution = await self._change(
                execution,
                address=_address(binding),
                generation_id=binding.generation_id,
                catalog_hash=catalog_hash,
                private_tools=grants,
            )
        handle = await self.groups.open_group(execution["group_id"])
        if handle.epoch != execution["runtime"].get("group_epoch"):
            execution = await self._change(execution, group_epoch=handle.epoch)
        return execution, handle

    async def resolve_draft(
        self, page_id: str, target: str, draft_key: str, request_id: str
    ) -> Json:
        from ._conversations import resolve_draft

        async with self.service.lock:
            return await resolve_draft(self.native, page_id, target, draft_key, request_id)

    @staticmethod
    def _matches(
        execution: Json, binding: TemporarySessionBinding, owner: RunExecutionOwner
    ) -> bool:
        runtime = execution["runtime"]
        return (
            owner.extension == binding.owner_name == "factory"
            and owner.group_id == binding.group_id == execution["group_id"]
            and owner.participant_id == binding.participant_id == execution["participant_id"]
            and owner.generation_id == binding.generation_id == runtime.get("generation_id")
            and owner.epoch == runtime.get("group_epoch")
            and runtime.get("address") == _address(binding)
        )

    async def input_policy(
        self,
        binding: TemporarySessionBinding,
        owner: RunExecutionOwner,
        action: str,
        input_id: str,
        run_id: str | None,
    ) -> InputDecision:
        if not self.native.owns(binding.group_id):
            return "revoke"
        async with self.service.lock:
            if self.native.quiescing or self.service._closing:
                return "suspend"
            execution = await self.native._find(binding.group_id)
            runtime = execution["runtime"]
            if not self._matches(execution, binding, owner):
                return "revoke"
            if action == "release":
                if (
                    execution["state"] == "admitting"
                    and runtime.get("human_reservation") == input_id
                ):
                    await self._change(
                        execution,
                        state="idle",
                        human_reservation=None,
                        next_check=_check_in(0) if runtime.get("pending") else None,
                    )
                    self.service.request_schedule()
                return "allow"
            if execution["state"] == "draining" and runtime.get("final_state") == "suspended":
                return "suspend"
            if not await self.native.writable(execution):
                return (
                    "suspend"
                    if await self.native.writable(execution, include_paused=True)
                    else "revoke"
                )
            if action == "check":
                return "allow"
            if not input_id:
                return "revoke"
            if action == "admitted":
                if not run_id:
                    return "revoke"
                if runtime.get("run_id") == run_id and execution["input_id"] == input_id:
                    if runtime.get("admission"):
                        await self._commit_admission(execution)
                    return "allow"
                if runtime.get("human_reservation") != input_id:
                    return "revoke"
                await self._admit(execution, {"id": input_id, "kind": "human"}, run_id)
                return "allow"
            if action != "reserve":
                return "revoke"
            if runtime.get("human_reservation") == input_id:
                return "allow"
            if execution["state"] != "idle" or not await self._capacity(execution):
                return "defer"
            await self._change(
                execution,
                state="admitting",
                human_reservation=input_id,
                run_epoch=owner.epoch,
                next_check=_check_in(),
            )
            self.service.request_schedule()
            return "allow"

    async def submit(self, execution: Json, pending: Json) -> Json | None:
        """Reserve one start, or offer the batch at the running root's next request."""
        execution = await self.store.get_execution(execution["id"])
        runtime = execution["runtime"]
        if (
            runtime.get("pending")
            or execution["state"] not in {"running", "idle"}
            or not await self.native._valid(execution)
        ):
            return None
        if execution["kind"] == "participant":
            assignment = await self.native.assignments.assignment(runtime["assignment_id"])
            if assignment["state"] != "active":
                return None
        active = execution["state"] == "running"
        if not active and not await self._capacity(execution):
            return None
        if not await self._deliverable(execution, pending):
            return None
        pending = {
            "kind": "continuation" if runtime.get("run_id") or active else "initial",
            **pending,
        }
        execution = await self._change(
            execution,
            state="running" if active else "admitting",
            pending=pending,
            next_check=_check_in(),
            launch_attempts=0,
        )
        if not active:
            self._launch_later(execution)
        self.service.request_schedule()
        return execution

    async def _capacity(self, execution: Json) -> bool:
        if not await self.native.has_run_slot(self.service.wip_limit()):
            return False
        return not execution["runtime"].get("writer", True) or not await self.service.writers_busy(
            execution["factory_id"], exclude=execution["id"]
        )

    async def _deliverable(self, execution: Json, pending: Json) -> bool:
        if pending.get("factory_return") and execution["kind"] == "participant":
            assignment = await self.native.assignments.assignment(
                execution["runtime"]["assignment_id"]
            )
            if assignment["state"] != "active":
                # The logical return stays bound for an explicit resume. No new
                # turn may be started by a cancelled Leader's pending handoff.
                return False
        return not pending.get("factory_return") or bool(
            await self.service.can_deliver(execution, pending)
        )

    def _launch_later(self, execution: Json) -> None:
        token = (execution["runtime"].get("pending") or {}).get("id")
        if token and token not in self._scheduled:
            self._scheduled.add(token)
            self.service.spawn(self._launch(execution["id"], token))

    async def _launch(self, execution_id: str, token: str) -> None:
        launch_done: asyncio.Event | None = None
        try:
            async with self._locks.setdefault(execution_id, asyncio.Lock()):
                async with self.service.lock:
                    execution = await self.store.get_execution(execution_id)
                    pending = execution["runtime"].get("pending")
                    if (
                        execution["state"] != "admitting"
                        or not pending
                        or pending["id"] != token
                        or execution["runtime"].get("human_reservation")
                        or not await self.native._valid(execution)
                    ):
                        return
                    if not await self._deliverable(execution, pending):
                        await self._change(execution, state="idle", pending=None, next_check=None)
                        self.service.request_schedule()
                        return
                    execution, handle = await self.prepare(execution)
                    launch_done = asyncio.Event()
                    self._launching[execution["group_id"]] = launch_done
                admission = await self.groups.start(
                    handle,
                    execution["participant_id"],
                    TemporaryRunInput(pending["kind"], pending["content"], token),
                )
                async with self.service.lock:
                    execution = await self.store.get_execution(execution_id)
                    if (
                        execution["state"] != "admitting"
                        or execution["runtime"].get("group_epoch") != handle.epoch
                        or (execution["runtime"].get("pending") or {}).get("id") != token
                        or not await self.native._valid(execution)
                    ):
                        # A concurrent stop has fenced this group. Its drain
                        # follows this launch under the same execution lock.
                        return
                    execution = await self._admit(execution, pending, admission.run_id)
                    if admission.existing and admission.status != "running":
                        await self._finished(execution, _outcome(admission.status))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            async with self.service.lock:
                execution = await self.store.get_execution(execution_id)
                runtime = execution["runtime"]
                if (
                    execution["state"] == "admitting"
                    and (runtime.get("pending") or {}).get("id") == token
                ):
                    if isinstance(error, ActiveRunError) and not isinstance(
                        error, RunAdmissionBlockedError
                    ):
                        # A human successor may be ahead of this exact input.
                        await self._change(execution, state="idle", next_check=_check_in(2))
                    elif launch_done is not None and runtime.get("launch_attempts", 0) < 2:
                        await self._change(
                            execution,
                            launch_attempts=runtime.get("launch_attempts", 0) + 1,
                            next_check=_check_in(5),
                        )
                    else:
                        await self.native.block(execution, getattr(error, "code", "run_failed"))
                self.service.request_schedule()
            if not isinstance(error, (FactoryError, ActiveRunError)):
                raise
        finally:
            if launch_done is not None:
                self._launching.pop(execution["group_id"], None)
                launch_done.set()
            self._scheduled.discard(token)

    async def _admit(self, execution: Json, pending: Json, run_id: str) -> Json:
        execution = await self.store.change_execution(
            execution["id"],
            {
                "state": "running",
                "input_id": pending["id"],
                "runtime": {
                    "run_id": run_id,
                    "run_epoch": execution["runtime"]["group_epoch"],
                    "admission": pending,
                    "human_reservation": None,
                    "failure": "",
                    "next_check": _check_in(),
                    "model": None,
                    "model_request_id": None,
                    "awaiting_descendants": False,
                },
            },
            event="admitted",
        )
        return await self._commit_admission(execution)

    async def _commit_admission(self, execution: Json) -> Json:
        pending = execution["runtime"]["admission"]
        await self.service.native_admitted(execution, pending)
        await self.native.discussions.acknowledged(execution, pending)
        patch: Json = {
            "admission": None,
            "conversation_input": bool(pending.get("conversation_id")),
            "human_input": pending["kind"] == "human",
        }
        if pending["kind"] != "human":
            patch["pending"] = None
        execution = await self._change(execution, **patch)
        self.service.request_schedule()
        await self.native.publish_scope(execution)
        return execution

    @staticmethod
    def _root(context: SessionRequestContext) -> bool:
        address = context.binding.address
        return (context.agent_id, context.session_id) == (address.agent_id, address.session_id)

    async def _guard(self, context: SessionRequestContext) -> Json:
        execution = await self.native._find(context.binding.group_id)
        owner = context.execution_owner
        if (
            owner is None
            or not self._matches(execution, context.binding, owner)
            or execution["state"] != "running"
            or not await self.native._valid(execution)
        ):
            raise FactoryError("stale_run", "This Factory execution is no longer current.")
        runtime = execution["runtime"]
        if self._root(context) and runtime.get("run_id") != context.run_id:
            # Owned Sub-Agent/resource completion can start a successor in the
            # same bound root. Never accept a child's Run as the new root.
            if not runtime.get("awaiting_descendants"):
                raise FactoryError("stale_run", "This Factory Run is no longer current.")
            inspection = await self.groups.owned_run(execution["group_id"], context.run_id)
            if (
                inspection.record.owner != owner
                or inspection.record.address != context.binding.address
                or inspection.record.terminal_status is not None
            ):
                raise FactoryError("stale_run", "This Factory Run is no longer current.")
            execution = await self.store.change_execution(
                execution["id"],
                {
                    "runtime": {
                        "run_id": context.run_id,
                        "run_epoch": owner.epoch,
                        "awaiting_descendants": False,
                        "next_check": _check_in(),
                    }
                },
                expected_revision=execution["revision"],
                event="continued",
            )
        if runtime.get("admission"):
            execution = await self._commit_admission(execution)
        return execution

    async def before_request(
        self, context: SessionRequestContext
    ) -> PreparedSessionDelivery | None:
        if launch := self._launching.get(context.binding.group_id):
            await launch.wait()
        async with self.service.lock:
            execution = await self._guard(context)
            if not self._root(context):
                return None
            runtime = execution["runtime"]
            pending = runtime.get("pending")
            if pending and not await self._deliverable(execution, pending):
                execution = await self._change(execution, pending=None)
                pending = None
                self.service.request_schedule()
            key = "pending"
            delivery = pending
            factory = await self.store.get_factory(execution["factory_id"])
            if factory["leader_member_id"] == execution["member_id"]:
                digest, catalog = await self._catalog(factory["id"])
                if not pending or not pending.get("delivery"):
                    if runtime.get("catalog_notice"):
                        key, delivery = "catalog_notice", runtime["catalog_notice"]
                    elif digest != runtime.get("catalog_hash") and pending is None:
                        key = "catalog_notice"
                        delivery = {
                            "id": new_id("fin"),
                            "content": _data("Current Factory jobs", catalog or "No jobs."),
                            "catalog_hash": digest,
                        }
            if not delivery:
                return None
            if not delivery.get("delivery"):
                delivery["delivery"] = {
                    "generation_id": context.binding.generation_id,
                    "address": runtime["address"],
                    "revision": str(execution["revision"]),
                }
                await self._change(execution, **{key: delivery, "next_check": _check_in()})
            return self._delivery(delivery)

    @staticmethod
    def _delivery(pending: Json) -> PreparedSessionDelivery:
        content = pending["content"]
        return PreparedSessionDelivery(
            pending["id"],
            hashlib.sha256(content.encode()).hexdigest(),
            (content,),
            pending["delivery"]["revision"],
            "factory_native",
        )

    async def acknowledge_delivery(
        self, context: SessionRequestContext, delivery: PreparedSessionDelivery
    ) -> None:
        async with self.service.lock:
            execution = await self._guard(context)
            if not self._root(context):
                raise FactoryError(
                    "stale_run", "Only the participating Session receives this input."
                )
            runtime = execution["runtime"]
            notice = runtime.get("catalog_notice")
            key = "catalog_notice" if notice and notice["id"] == delivery.delivery_id else "pending"
            pending = runtime.get(key) or {}
            if pending.get("id") != delivery.delivery_id:
                return
            if (
                self._delivery(pending) != delivery
                or pending["delivery"]["generation_id"] != context.binding.generation_id
            ):
                raise FactoryError("receipt_conflict", "Factory discussion delivery conflicts.")
            if not await self._acknowledge(execution, key):
                raise FactoryError(
                    "delivery_unacknowledged", "Factory discussion has no canonical receipt."
                )

    async def _acknowledge(self, execution: Json, key: str = "pending") -> bool:
        runtime = execution["runtime"]
        pending = runtime.get(key) or {}
        target = pending.get("delivery")
        if not target:
            return False
        if (
            target["address"] != runtime["address"]
            or target["generation_id"] != runtime["generation_id"]
        ):
            raise FactoryError("receipt_conflict", "The Session generation changed.")
        receipt = await self.groups.delivery_receipt(
            SessionAddress(**target["address"]), target["generation_id"], pending["id"]
        )
        if receipt is None:
            return False
        delivery = self._delivery(pending)
        if (
            receipt.content_hash != delivery.content_hash
            or receipt.effect_kind != delivery.effect_kind
            or receipt.carrier_location.get("kind") != "note"
        ):
            raise FactoryError("receipt_conflict", "Factory discussion delivery conflicts.")
        await self.native.discussions.acknowledged(execution, pending)
        if pending.get("factory_return"):
            await self.service.native_acknowledged(execution, pending)
        patch: Json = {key: None}
        if pending.get("conversation_id"):
            patch["conversation_input"] = True
        if "catalog_hash" in pending:
            patch["catalog_hash"] = pending["catalog_hash"]
        await self._change(execution, **patch)
        self.service.request_schedule()
        return True

    async def _repair_receipts(self, execution: Json) -> Json:
        for key in ("pending", "catalog_notice"):
            if await self._acknowledge(execution, key):
                execution = await self.store.get_execution(execution["id"])
        return execution

    async def before_model_request(self, context: SessionRequestContext) -> None:
        if launch := self._launching.get(context.binding.group_id):
            await launch.wait()
        async with self.service.lock:
            execution = await self._guard(context)
            factory, _, scope = await self.native._scope(execution)
            models = factory.get("config", {}).get("allowed_models")
            if models is not None and (
                context.model is None or not self.native._model_allowed(context.model, models)
            ):
                await self.native.block(execution, "model_unavailable")
                raise FactoryError(
                    "model_unavailable", "This Model is outside the Factory configuration boundary."
                )
            if execution["kind"] == "participant":
                if self._root(context):
                    execution = await self.store.change_execution(
                        execution["id"],
                        {
                            "runtime": {
                                "model": context.model,
                                "model_request_id": getattr(context, "request_id", None),
                            }
                        },
                        expected_revision=execution["revision"],
                        event="model_request",
                    )
                elif scope["independent"]:
                    raise FactoryError("participant_required", "This Session cannot delegate.")
            elif (
                self._root(context)
                and execution["runtime"].get("human_input")
                and not scope.get("named")
            ):
                source = await self.service.assignments.chat_source(execution, first=True)
                title = " ".join(source["text"].split())[:120]
                if title:
                    topic = await self.store.update_topic(
                        scope["id"],
                        {"title": title, "named": True},
                        actor="factory",
                        expected_revision=scope["revision"],
                    )
                    await self.native._publish("topics", topic)
            if self._root(context):
                await self.service.native_observed(execution, context)

    async def before_tool_call(
        self, context: SessionRequestContext, *, tool_name: str, tool_call_id: str
    ) -> str | None:
        if launch := self._launching.get(context.binding.group_id):
            await launch.wait()
        async with self.service.lock:
            execution = await self._guard(context)
            factory, member, scope = await self.native._scope(execution)
            participant = scope if execution["kind"] == "participant" else None
            grants = grants_for(factory, member, participant)
            if (
                tool_name == PUBLIC_TOOL_NAME
                or tool_name in {BOARD, ASSIGNMENTS}
                and tool_name not in (execution["runtime"].get("private_tools") or [])
                or tool_name in PRIVATE
                and (not self._root(context) or tool_name not in grants)
                or participant
                and participant["independent"]
                and tool_name != BOARD
                or not await tool_permitted(
                    self.service,
                    [factory.get("config", {}), member.get("config", {})],
                    tool_name,
                    grants,
                )
            ):
                return tool_refusal(tool_name)
            return None

    async def run_finished(self, context: SessionRequestContext, *, outcome: str) -> None:
        if launch := self._launching.get(context.binding.group_id):
            await launch.wait()
        async with self.service.lock:
            if self.native.quiescing:
                return
            execution = await self.native._find(context.binding.group_id)
            if (
                execution["state"] != "running"
                or context.execution_owner is None
                or not self._matches(execution, context.binding, context.execution_owner)
                or not await self.native._valid(execution)
            ):
                return
            if not self._root(context):
                if execution["runtime"].get("awaiting_descendants"):
                    await self._change(execution, next_check=_check_in(1))
                    self.service.request_schedule()
                return
            if execution["runtime"].get("run_id") != context.run_id:
                return
            if execution["runtime"].get("admission"):
                execution = await self._commit_admission(execution)
            await self._finished(execution, _outcome(outcome))

    async def _finished(self, execution: Json, outcome: str) -> None:
        execution = await self._repair_receipts(execution)
        runtime = execution["runtime"]
        if self.groups.has_descendants(
            execution["group_id"],
            execution["participant_id"],
            runtime["run_id"],
            runtime["group_epoch"],
        ):
            await self._change(execution, awaiting_descendants=True, next_check=_check_in(5))
            self.service.request_schedule()
            return
        if outcome == "success":
            await self.native.discussions.publish_answer(execution)
        await self.service.native_settled(execution, outcome)
        pending = runtime.get("pending")
        execution = await self._change(
            execution,
            state="idle",
            awaiting_descendants=False,
            outcome=outcome,
            failure=""
            if outcome == "success"
            else "cancelled"
            if outcome == "cancelled"
            else "run_failed",
            next_check=_check_in(0) if pending else None,
        )
        await self.native.publish_scope(execution)
        self.service.request_schedule()

    @staticmethod
    def _record_matches(execution: Json, record: OwnedRunRecord) -> bool:
        runtime = execution["runtime"]
        owner = record.owner
        return (
            owner.extension == "factory"
            and owner.group_id == execution["group_id"]
            and owner.participant_id == execution["participant_id"]
            and owner.generation_id == record.generation_id == runtime["generation_id"]
            and record.address == SessionAddress(**runtime["address"])
            and owner.epoch == (runtime.get("run_epoch") or runtime.get("group_epoch"))
        )

    async def reconcile(self, execution: Json, *, reopen: bool) -> None:
        """A missing callback never implies that the corresponding input should be replayed."""
        runtime = execution["runtime"]
        if execution["group_id"] in self._launching:
            await self._change(execution, next_check=_check_in())
            return
        if runtime.get("admission"):
            execution = await self._commit_admission(execution)
        if input_id := runtime.get("human_reservation"):
            inspection = await self.groups.owned_run_by_accessor_input(
                execution["group_id"], input_id
            )
            if inspection is not None and self._record_matches(execution, inspection.record):
                execution = await self._admit(
                    execution, {"id": input_id, "kind": "human"}, inspection.record.run_id
                )
            elif reopen:
                execution = await self._change(
                    execution, state="idle", human_reservation=None, next_check=None
                )
            else:
                await self._change(execution, next_check=_check_in())
                return
        execution = await self._repair_receipts(execution)
        runtime = execution["runtime"]
        if execution["state"] == "running":
            run_id = runtime.get("run_id")
            inspection = (
                (await self.groups.owned_runs(execution["group_id"], [run_id])).get(run_id)
                if run_id
                else None
            )
            if (
                inspection is None
                or inspection.record.run_id != run_id
                or not self._record_matches(execution, inspection.record)
            ):
                await self.native.block(execution, "run_interrupted")
                return
            if inspection.run is not None and inspection.run.status.value == "running":
                await self._change(execution, next_check=_check_in())
                return
            await self._finished(execution, _outcome(inspection.record.terminal_status))
            execution = await self.store.get_execution(execution["id"])
            if execution["state"] != "idle" or not await self.native._valid(execution):
                return
        if reopen and execution["runtime"].get("address") and await self.native.writable(execution):
            try:
                execution, _ = await self.prepare(execution)
            except ValueError, RuntimeError, FactoryError, ActiveRunError:
                latest = await self.store.get_execution(execution["id"])
                if latest["state"] != "draining":
                    await self.native.block(latest, "session_unavailable")
                return
        if execution["runtime"].get("pending"):
            if (
                execution["kind"] == "topic"
                and not execution["runtime"].get("native_chat")
                and "topic_sequence" not in execution["runtime"]["pending"]
            ):
                # The previous dispatcher persisted the input and its post
                # watermark separately. Never guess which posts it contained.
                await self.native.block(execution, "delivery_uncertain")
                return
            if not await self._deliverable(execution, execution["runtime"]["pending"]):
                # The durable source remains the owner of any deferred return.
                # Drop the inactive transport reservation, not the obligation.
                await self._change(execution, state="idle", pending=None, next_check=None)
                self.service.request_schedule()
                return
            if execution["state"] == "idle":
                if not await self._capacity(execution):
                    await self._change(execution, next_check=_check_in(5))
                    return
                execution = await self._change(execution, state="admitting", next_check=_check_in())
            self._launch_later(execution)
        elif execution["state"] == "admitting":
            await self.native.block(execution, "run_interrupted")
        elif execution["runtime"].get("next_check"):
            await self._change(execution, next_check=None)

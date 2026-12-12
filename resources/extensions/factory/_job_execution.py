"""Admit and settle durable Job attempts on their exact owned Session."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from core.agents.temporary import TemporaryAgentConfig
from core.agents.temporary_execution import TemporaryRunInput
from core.runs import (
    ActiveRunError,
    RunAdmissionBlockedError,
    RunExecutionOwner,
    RunNotFoundError,
    is_silent_answer,
)
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

from . import _native_agent_text
from ._job_agent_text import JOB_STATUS_TOOL_NAME
from ._job_attempts import fingerprint
from ._jobs_store import FINAL_JOB_RUN_STATES, FactoryJobsStore
from ._native_binding import ASSIGNMENTS, BOARD, PRIVATE, PUBLIC_TOOL_NAME, session_config
from .store import FactoryError

type Json = dict[str, Any]

_LOGGER = get_logger("extensions.factory")
_SUMMARY_LIMIT = 4000


def _error_reason(exc: Exception) -> str:
    message = str(exc).strip()
    return message or type(exc).__name__


class FactoryJobExecution:
    """Admits, runs, reconciles, and handles operator actions for Factory Job Runs."""

    def __init__(self, service: Any) -> None:
        self.service = service
        self._quiescing = False
        self._active_run_ids: dict[str, str] = {}
        self._closing_groups: set[str] = set()
        self._launching: dict[str, asyncio.Event] = {}

    @property
    def jobs(self) -> FactoryJobsStore:
        return self.service.records().jobs  # type: ignore[no-any-return]

    @property
    def native_store(self) -> Any:
        return self.service.records().native

    @property
    def groups(self) -> Any:
        return self.service.host.temporary_agents

    @staticmethod
    def owns(group_id: str) -> bool:
        return group_id.startswith("fjob.")

    async def attention_count(self) -> int:
        count = await self.jobs.attention_count()
        host = self.service.host
        pending_approvals = host.pending_approvals if host is not None else None
        if pending_approvals is not None and self._active_run_ids:
            for group_id, run_id in list(self._active_run_ids.items()):
                if not run_id:
                    continue
                try:
                    result = await pending_approvals(group_id, [run_id])
                except Exception:
                    continue
                count += len(result.get("requests", ()))
        return count

    async def schedule(self) -> None:
        if self._quiescing:
            return
        for run_id in await self.jobs.queued_run_ids():
            async with self.service.lock:
                if self._quiescing or self.service._closing:
                    break
                limit = self.service.wip_limit()
                if limit and await self.jobs.working_count() >= limit:
                    break
                run = await self.jobs.get_run(run_id)
                if (
                    run["group_id"] in self._launching
                    or run["state"] != "queued"
                    or not await self._runnable(run)
                ):
                    continue
                if await self.service.writers_busy(run["factory_id"]):
                    continue
                reserved, attempt = await self.jobs.attempts.reserve(run)
                self._launching[run["group_id"]] = asyncio.Event()
            await self._launch(reserved, attempt)

    async def _runnable(self, run: Json) -> bool:
        factory = await self.native_store.get_factory(run["factory_id"])
        if factory["state"] != "active":
            return False
        if run["assignment_id"]:
            assignment = await self.service.records().assignments.assignment(run["assignment_id"])
            if assignment["factory_id"] != run["factory_id"] or assignment["state"] != "active":
                return False
        return True

    async def _worker(self, run: Json) -> Json:
        member: Json = await self.native_store.get_member(run["member_id"])
        if member["factory_id"] != run["factory_id"] or member["state"] != "active":
            raise FactoryError("member_unavailable", "Selected member is not active.")
        (profile,) = await self.service.native_management.identities.member_profiles([member])
        if not profile["profile_available"]:
            raise FactoryError("member_unavailable", "The original Job worker is unavailable.")
        return member

    async def _binding(self, run: Json) -> Any:
        bindings = await self.groups.list(run["group_id"], limit=10)
        return next(
            (item for item in bindings if item.participant_id == run["participant_id"]),
            None,
        )

    @staticmethod
    def _config(project: Json, factory: Json, member: Json, run: Json) -> TemporaryAgentConfig:
        return session_config(
            project,
            factory,
            member,
            participant=None,
            topic=None,
            jobs_context="",
            job_run=run,
        )

    @staticmethod
    def _check_binding(
        run: Json, binding: Any, requested: TemporaryAgentConfig, factory: Json
    ) -> None:
        if binding is None or (
            run.get("generation_id") and binding.generation_id != run["generation_id"]
        ):
            raise FactoryError("stale_run", "The original Job Session is unavailable.")
        saved = binding.config
        if (
            binding.address.agent_id != requested.identity_agent
            or saved.get("identity_agent") != requested.identity_agent
            or saved.get("identity_incarnation") != requested.identity_incarnation
        ):
            raise FactoryError("member_unavailable", "The original Job worker is unavailable.")
        # The host snapshots these limits at Session creation. A live Tool check
        # alone cannot narrow a saved Skill or Permission ceiling.
        access = saved.get("tool_access")
        grants = saved.get("private_tools")
        if "private_tools" not in saved and isinstance(access, dict):
            # Pre-47 bindings already narrowed the original private Tools to
            # factory_job_status. The two newer Tools require an explicit grant,
            # so their absence from that deny list is equivalent to denial.
            grants = [JOB_STATUS_TOOL_NAME]
            access = {
                **access,
                "denied": sorted(set(access.get("denied", ())) | {ASSIGNMENTS, BOARD}),
            }
        if (
            saved.get("working_project_id") != factory["project_id"]
            or saved.get("cwd") != str(requested.cwd)
            or saved.get("permission_ceiling_profile") != requested.permission_ceiling_profile
            or saved.get("permission_ceiling") != requested.permission_ceiling
            or saved.get("allowed_skills") != requested.allowed_skills
            or saved.get("tools") != requested.tools
            or grants != requested.private_tools
            or access != requested.tool_access.to_dict()
            or saved.get("fixed_tool_access", False) != requested.tool_access.fixed
            or saved.get("exact_tool_access", False) != requested.tool_access.exact
        ):
            raise FactoryError(
                "job_access_changed",
                "Access settings changed. This Job Session cannot continue. "
                "Check the previous work before starting a new Job Run.",
            )

    async def _check_access(self, run: Json, binding: Any = None) -> tuple[Json, Json]:
        factory = await self.native_store.get_factory(run["factory_id"])
        member = await self._worker(run)
        if binding is None:
            binding = await self._binding(run)
        if binding is None:
            raise FactoryError("stale_run", "The original Job Session is unavailable.")
        # Check the immutable policy without rebuilding the host catalog on every Tool call.
        project = {"cwd": binding.config["cwd"]}
        self._check_binding(run, binding, self._config(project, factory, member, run), factory)
        return factory, member

    async def _ensure_participant(self, run: Json) -> tuple[Any, Any]:
        factory = await self.native_store.get_factory(run["factory_id"])
        if factory.get("state") == "archived":
            raise FactoryError("factory_archived", "This Factory is archived.")
        if factory.get("state") != "active":
            raise FactoryError("factory_paused", "This Factory is paused.")
        member = await self._worker(run)
        project = await self.service.project(factory["project_id"])
        config = self._config(project, factory, member, run)
        binding = await self._binding(run)
        if binding is not None:
            self._check_binding(run, binding, config, factory)
        elif run.get("session_address"):
            raise FactoryError("stale_run", "The original Job Session is unavailable.")
        allowed_models = factory.get("config", {}).get("allowed_models")
        if allowed_models is not None:
            preview = await self.service.host.inspect_prompt(config, factory["project_id"])
            if not self.service.native._model_allowed(preview["model"], allowed_models):
                raise FactoryError(
                    "model_unavailable",
                    "This Model is outside the Factory configuration boundary.",
                )
        if binding is None:
            binding = await self.groups.create(
                run["group_id"],
                run["participant_id"],
                config,
                project_id=factory["project_id"],
            )
        handle = await self.groups.open_group(run["group_id"])
        return binding, handle

    async def _current(self, run: Json) -> bool:
        if self._quiescing or self.service._closing:
            return False
        current = await self.jobs.get_run(run["id"])
        return bool(current["state"] == "running" and current["attempt"] == run["attempt"])

    async def _launch(self, run: Json, attempt: Json) -> None:
        group_id = run["group_id"]
        admission = None
        try:
            if fingerprint(attempt["content"]) != attempt["fingerprint"]:
                raise FactoryError("invalid_job", "The saved Job input could not be verified.")
            binding, handle = await self._ensure_participant(run)
            address = {
                "project_id": binding.address.project_id,
                "agent_id": binding.address.agent_id,
                "session_id": binding.address.session_id,
            }
            if (
                (run.get("session_address") and address != run["session_address"])
                or (run.get("generation_id") and run["generation_id"] != binding.generation_id)
                or (attempt["generation_id"] and attempt["generation_id"] != binding.generation_id)
                or attempt["group_id"] != group_id
                or attempt["participant_id"] != run["participant_id"]
            ):
                raise FactoryError("stale_run", "The original Job Session is unavailable.")
            async with self.service.lock:
                if not await self._current(run):
                    return
                if not await self._runnable(run):
                    await self._park(run)
                    return
                run = await self.jobs.attempts.bind(
                    run, address, binding.generation_id, handle.epoch
                )
            await self.publish_run(run)
            async with self.service.lock:
                if not await self._current(run):
                    return
                if not await self._runnable(run):
                    await self._park(run)
                    return
                await self._check_access(run, binding)
            request = TemporaryRunInput(
                attempt["input_kind"], attempt["content"], attempt["request_id"]
            )
            try:
                admission = await self.groups.start(handle, run["participant_id"], request)
            except ActiveRunError:
                # The previous callback can precede release of its Session.
                self.service.spawn(self._after_release(run))
                return
            except RunAdmissionBlockedError, ValueError:
                raise
            except Exception:
                # A lost response cannot distinguish rejection from an admitted Run.
                # Only replay the frozen input against this binding, never a new attempt.
                _LOGGER.debug("Factory job admission deferred (run=%s)", run["id"], exc_info=True)
                return
            async with self.service.lock:
                if not await self._current(run):
                    if not self._quiescing and not self.service._closing:
                        await self.jobs.attempts.cancelled_admission(
                            run, admission.run_id, binding.generation_id, handle.epoch
                        )
                    return
                await self.jobs.attempts.admitted(run, admission.run_id)
                self._active_run_ids[group_id] = admission.run_id
        except Exception as exc:
            if admission is not None:
                # A failed publication is reconciled from the persisted intent.
                raise
            async with self.service.lock:
                if await self._current(run):
                    _LOGGER.warning(
                        "Factory job admission failed (run=%s)", run["id"], exc_info=True
                    )
                    await self._finish(run, "failed", reason=_error_reason(exc))
            return
        finally:
            self._launching.pop(group_id).set()
        if admission.existing and admission.status != "running":
            await self._recheck(run["id"])

    async def _after_release(self, run: Json) -> None:
        previous = await self.jobs.attempts.get({**run, "attempt": run["attempt"] - 1})
        if not previous or not (identifier := previous["current_run_id"]):
            return
        group = run["group_id"]
        inspected = (await self.groups.owned_runs(group, [identifier])).get(identifier)
        if inspected is None or inspected.run is None:
            return
        await inspected.run.wait_settled()
        if not self._quiescing and not self.service._closing:
            await self._recheck(run["id"])

    @staticmethod
    def _owner(attempt: Json) -> RunExecutionOwner:
        return RunExecutionOwner(
            "factory",
            attempt["group_id"],
            attempt["participant_id"],
            attempt["generation_id"],
            attempt["group_epoch"],
        )

    @staticmethod
    def _root(context: Any, run: Json) -> bool:
        address = run["session_address"] or {}
        return (context.agent_id, context.session_id) == (
            address.get("agent_id"),
            address.get("session_id"),
        )

    async def _guard(
        self, context: Any, *, allow_continuation: bool = False
    ) -> tuple[Json, Json, Json]:
        owner = context.execution_owner
        if owner is None or self._quiescing:
            raise FactoryError("stale_run", "This Job Run is no longer active.")
        run = await self.jobs.get_run_by_group(owner.group_id)
        attempt = await self.jobs.attempts.get(run)
        if (
            run["state"] != "running"
            or run["finishing"]
            or not attempt
            or self._owner(attempt) != owner
            or not await self._runnable(run)
        ):
            raise FactoryError("stale_run", "This Job Run is no longer active.")
        factory, member = await self._check_access(run)
        if self._root(context, run) and context.run_id != attempt["current_run_id"]:
            # An owned descendant's completion can start a new Run in the root
            # Session. Verify that Run, keeping the original admission for recovery.
            if not allow_continuation or attempt["phase"] != "waiting":
                raise FactoryError("stale_run", "This Job Run is no longer current.")
            inspection = (await self.groups.owned_runs(owner.group_id, [context.run_id])).get(
                context.run_id
            )
            if (
                not inspection
                or inspection.record.owner != owner
                or inspection.record.terminal_status
                or inspection.record.address != context.binding.address
                or inspection.record.generation_id != owner.generation_id
            ):
                raise FactoryError("stale_run", "This Job Run is no longer current.")
            await self.jobs.attempts.admitted(run, context.run_id, continuation=True)
            self._active_run_ids[owner.group_id] = context.run_id
        return run, factory, member

    async def before_request(self, context: Any) -> None:
        if launched := self._launching.get(context.binding.group_id):
            await launched.wait()
        async with self.service.lock:
            await self._guard(context, allow_continuation=True)

    async def before_model_request(self, context: Any) -> None:
        if launched := self._launching.get(context.binding.group_id):
            await launched.wait()
        async with self.service.lock:
            _, factory, _ = await self._guard(context)
            models = factory.get("config", {}).get("allowed_models")
            physical_model = context.model
            if models is not None and (
                physical_model is None
                or not self.service.native._model_allowed(physical_model, models)
            ):
                raise FactoryError(
                    "model_unavailable", "This Model is outside the Factory configuration boundary."
                )

    async def before_tool_call(
        self, context: Any, *, tool_name: str, tool_call_id: str
    ) -> str | None:
        from ._native_policy import tool_permitted

        async with self.service.lock:
            try:
                run, factory, member = await self._guard(context)
            except FactoryError as exc:
                return str(exc)
            if tool_name == PUBLIC_TOOL_NAME or (
                tool_name in PRIVATE
                and (tool_name != JOB_STATUS_TOOL_NAME or not self._root(context, run))
            ):
                return _native_agent_text.tool_refusal(tool_name)
            if not await tool_permitted(
                self.service,
                [factory.get("config", {}), member.get("config", {})],
                tool_name,
                {JOB_STATUS_TOOL_NAME},
            ):
                return _native_agent_text.tool_refusal(tool_name)
        return None

    async def report(self, context: Any, report: Json) -> Json:
        """A status call ends work. It cannot certify the outcome of a live Run."""
        async with self.service.lock:
            run = await self.jobs.get_run_by_group(context.execution_owner.group_id)
            if run["state"] in FINAL_JOB_RUN_STATES:
                raise FactoryError(
                    "job_run_finished", f"Job Run {run['id']} is already {run['state']}."
                )
            if run["state"] != "running" or run["finishing"] or not self._root(context, run):
                raise FactoryError(
                    "job_run_inactive", "Only the worker of a running Job Run can report status."
                )
            await self._guard(context)
            updated = await self.jobs.attempts.report(run, context.run_id, report)
        context.request_turn_end()
        self.service.request_schedule()
        await self.publish_run(updated)
        return updated

    async def acknowledge_delivery(self, context: Any, delivery: Any) -> None:
        return None

    async def run_finished(self, context: Any, outcome: str) -> None:
        group_id = context.binding.group_id
        if launched := self._launching.get(group_id):
            await launched.wait()
        async with self.service.lock:
            if self._quiescing or self.service._closing:
                return
            run = await self.jobs.get_run_by_group(group_id)
            if run["state"] != "running" or not self._root(context, run):
                return
            attempt = await self.jobs.attempts.get(run)
            if (
                not attempt
                or context.execution_owner != self._owner(attempt)
                or context.run_id != attempt["current_run_id"]
            ):
                return
            if await self._settle_without_summary(run, attempt, outcome):
                return
        await self._finish_with_summary(run, attempt["current_run_id"])

    async def _settle_without_summary(self, run: Json, attempt: Json, outcome: str) -> bool:
        """Under the state lock. Only an unreported success needs a history read."""
        run_id = attempt["current_run_id"]
        if self.groups.has_descendants(
            run["group_id"], run["participant_id"], run_id, attempt["group_epoch"]
        ):
            await self.jobs.attempts.defer(run, descendants=True)
            return True
        if outcome == "cancelled":
            await self._finish(run, "cancelled")
        elif outcome not in {"success", "completed"}:
            reason = f"Job Run ended with outcome {outcome}."
            try:
                await self._check_access(run)
            except FactoryError as exc:
                reason = _error_reason(exc)
            await self._finish(run, "failed", reason=reason)
        elif attempt["report_json"]:
            report = json.loads(attempt["report_json"])
            await self._finish(run, **report)
        else:
            return False
        return True

    async def _finish_with_summary(self, run: Json, run_id: str) -> None:
        summary = (await self._extract_answer(run, run_id=run_id))[:_SUMMARY_LIMIT]
        async with self.service.lock:
            if self._quiescing or self.service._closing:
                return
            current = await self.jobs.get_run(run["id"])
            if current["state"] != "running" or current["revision"] != run["revision"]:
                return
            # A descendant can transfer the attempt to a continuation without
            # changing the Job Run revision while the history read is in flight.
            attempt = await self.jobs.attempts.get(current)
            if not attempt or attempt["current_run_id"] != run_id:
                return
            if not await self._settle_without_summary(current, attempt, "success"):
                await self._finish(current, "done", summary=summary)

    async def _finish(self, run: Json, state: str, **fields: Any) -> Json:
        updated = await self.jobs.attempts.settle(run, state, **fields)
        self._active_run_ids.pop(run["group_id"], None)
        self.service.request_schedule()
        await self.publish_run(updated, notify_attention=state in {"needs_attention", "failed"})
        return updated

    async def answer(self, run: Json) -> str:
        attempt = await self.jobs.attempts.get(run)
        if attempt and attempt["settled_at"] and attempt["current_run_id"]:
            answer = await self._extract_answer(
                run, run_id=attempt["current_run_id"], include_report=True
            )
            if answer:
                return answer
        return str(run["question"] or run["reason"] or run["summary"])

    async def _extract_answer(self, run: Json, *, run_id: str, include_report: bool = False) -> str:
        query: Json = {"limit": 12}
        try:
            while True:
                snapshot = await self.groups.inspect(run["group_id"], run["participant_id"], query)
                for msg in reversed(snapshot.page.messages):
                    if (
                        msg.run_id == run_id
                        and msg.role == "assistant"
                        and (
                            not msg.tool_calls
                            or (
                                include_report
                                and any(
                                    call.name == JOB_STATUS_TOOL_NAME for call in msg.tool_calls
                                )
                            )
                        )
                        and isinstance(msg.content, str)
                        and msg.content.strip()
                    ):
                        if is_silent_answer(msg.content):
                            return ""
                        return msg.content.strip()
                # inspect expands the page to whole Runs. Once this Run is
                # present, an older page cannot supply a missing answer.
                if run_id in snapshot.page.record_run_ids or not snapshot.page.before_cursor:
                    return ""
                query["before"] = snapshot.page.before_cursor
        except RunNotFoundError:
            return ""
        except Exception:
            _LOGGER.exception("Factory job summary could not be read (run=%s)", run["id"])
            return ""

    async def _all_group_ids(self, groups: Any) -> set[str]:
        found: set[str] = set()
        after = ""
        while True:
            page = await groups.groups(after=after, limit=100)
            if not page:
                return found
            found.update(page)
            if len(page) < 100:
                return found
            after = page[-1]

    async def quiesce(self, reason: str = "extension") -> None:
        self._quiescing = True
        host = self.service.host
        groups = host.temporary_agents if host is not None else None
        if groups is None:
            return
        group_ids = set(self._active_run_ids)
        try:
            for group_id in await self._all_group_ids(groups):
                if self.owns(group_id):
                    group_ids.add(group_id)
        except Exception:
            pass
        for group_id in group_ids:
            try:
                await groups.close_group(group_id, reason)
            except Exception:
                _LOGGER.warning("Failed to close job group %s during quiesce", group_id)

    async def reply_run(
        self,
        run_id: str,
        text: str,
        *,
        attempt: int,
        request_id: str,
        authorize: Callable[[Json], Awaitable[None]] | None = None,
    ) -> Json:
        async with self.service.lock:
            run = await self.jobs.get_run(run_id)
            if authorize is not None:
                await authorize(run)
            if not await self._runnable(run):
                raise FactoryError(
                    "job_run_inactive", "Resume the Factory and assignment before replying."
                )
            if (
                run["attempt"] == attempt
                and run["state"] in {"needs_attention", "failed"}
                and run.get("session_address")
            ):
                await self._check_access(run)
            origin = "leader" if authorize else "operator"
            updated, accepted = await self.jobs.attempts.reply(
                run,
                text,
                attempt=attempt,
                request_id=request_id,
                origin=origin,
            )
            if accepted:
                self.service.request_schedule()
                _LOGGER.info("Factory job reply queued (run=%s actor=%s)", run["id"], origin)
                await self.publish_run(updated)
            return updated

    async def cancel_requested_run(
        self,
        run_id: str,
        *,
        read_authorized: Callable[[str], Awaitable[Json]] | None = None,
    ) -> Json:
        async with self.service.lock:
            run = await (read_authorized or self.jobs.get_run)(run_id)
            updated, closing = await settle_before_cancelling(self._cancel(run))
        if closing:
            await asyncio.shield(closing)
        return updated

    async def _park(self, run: Json) -> None:
        parked = await self.jobs.attempts.park(run)
        self.service.request_schedule()
        await self.publish_run(parked)

    async def pause_assignment(self, assignment_id: str) -> None:
        """Cancel admitted work but keep queued submissions on their original receipt."""
        for run in await self.jobs.list_active_runs():
            if run["assignment_id"] != assignment_id or run["state"] != "running":
                continue
            attempt = await self.jobs.attempts.get(run)
            if attempt and attempt["phase"] == "admitting" and not attempt["group_epoch"]:
                await self._park(run)
            else:
                await self._cancel(run)

    async def cancel_assignment(self, assignment_id: str) -> None:
        for run in await self.jobs.list_active_runs():
            if run["assignment_id"] == assignment_id:
                await self._cancel(run)

    async def cancel_run(self, run_id: str) -> Json:
        """Factory or member retirement already holds the state lock."""
        if not self.service.lock.locked():
            return await self.cancel_requested_run(run_id)
        run = await self.jobs.get_run(run_id)
        updated, _ = await self._cancel(run)
        return updated

    async def _cancel(self, run: Json) -> tuple[Json, asyncio.Task[None] | None]:
        if run["state"] in FINAL_JOB_RUN_STATES:
            return run, None
        closing = run["state"] == "running" or bool(run["session_address"])
        updated = await self._finish(run, "cancelled", closing=closing)
        _LOGGER.info("Factory job run cancelled (run=%s prev=%s)", updated["id"], run["state"])
        if closing:
            task = self.service.spawn(self._close(updated))
            if run["group_id"] not in self._launching:
                return updated, task
        return updated, None

    async def _close(self, run: Json) -> None:
        group_id = run["group_id"]
        if group_id in self._closing_groups:
            return
        self._closing_groups.add(group_id)
        try:
            if launched := self._launching.get(group_id):
                await launched.wait()
            try:
                await self.groups.close_group(group_id, reason="cancelled")
            except Exception:
                if not self.service._closing:
                    await self.jobs.attempts.defer(run)
                    self.service.request_schedule()
                raise
            async with self.service.lock:
                if not self.service._closing:
                    await self.jobs.attempts.closed(run)
                    self.service.request_schedule()
        finally:
            self._closing_groups.discard(group_id)

    async def reconcile(self) -> None:
        self._quiescing = False
        async with self.service.lock:
            for run_id in await self.jobs.attempts.fenced():
                await self._cancel(await self.jobs.get_run(run_id))
        for run_id in await self.jobs.attempts.due(startup=True):
            await self._recheck(run_id)

    async def recheck(self) -> None:
        if not self._quiescing:
            for run_id in await self.jobs.attempts.due():
                await self._recheck(run_id)

    def _matches_record(self, run: Json, attempt: Json, record: Any) -> bool:
        address = run["session_address"]
        if (
            record.generation_id != attempt["generation_id"]
            or record.run_id != attempt["current_run_id"]
            or record.address.agent_id != address["agent_id"]
            or record.address.session_id != address["session_id"]
            or record.address.project_id != address["project_id"]
        ):
            return False
        if record.owner == self._owner(attempt):
            return True
        # A replay can find an admission from an earlier process. Only accept
        # terminal evidence on a previously issued epoch and this exact input.
        if (
            not record.terminal_status
            or record.owner.epoch not in json.loads(attempt["prior_epochs"])
            or record.owner != self._owner({**attempt, "group_epoch": record.owner.epoch})
            or attempt["current_run_id"] != attempt["run_id"]
        ):
            return False
        key = f"{attempt['input_kind']}:{attempt['generation_id']}"
        if attempt["input_kind"] == "continuation":
            key += ":" + attempt["request_id"]
        return bool(record.input_id == key)

    async def _recheck(self, run_id: str) -> None:
        async with self.service.lock:
            if self._quiescing or self.service._closing:
                return
            run = await self.jobs.get_run(run_id)
            group_id = run["group_id"]
            if group_id in self._launching or group_id in self._closing_groups:
                return
            attempt = await self.jobs.attempts.get(run)
            if not attempt:
                # The older format has no input receipt or exact owned Run id.
                if run["state"] == "running":
                    await self._finish(run, "failed", reason="Interrupted by server restart.")
                return
            if attempt["phase"] == "closing":
                self.service.spawn(self._close(run))
                return
            if run["state"] != "running":
                return
            if not (identifier := attempt["current_run_id"]):
                if not await self._runnable(run):
                    if not attempt["group_epoch"]:
                        await self._park(run)
                    else:
                        await self.jobs.attempts.defer(run)
                    return
                self._launching[group_id] = asyncio.Event()
            else:
                try:
                    inspection = (await self.groups.owned_runs(group_id, [identifier])).get(
                        identifier
                    )
                except OSError, RuntimeError:
                    _LOGGER.debug(
                        "Factory job reconciliation deferred (run=%s)", run_id, exc_info=True
                    )
                    await self.jobs.attempts.defer(run)
                    return
                if not inspection or not self._matches_record(run, attempt, inspection.record):
                    await self._finish(
                        run,
                        "failed",
                        reason="Cannot verify the Run. Inspect its Session before replying.",
                    )
                    return
                if status := inspection.record.terminal_status:
                    if await self._settle_without_summary(run, attempt, status):
                        return
                elif inspection.run is not None:
                    self._active_run_ids[group_id] = identifier
                    await self.jobs.attempts.defer(run, live=True)
                    return
                else:
                    await self._finish(run, "failed", reason="Interrupted by server restart.")
                    return
        if identifier:
            await self._finish_with_summary(run, identifier)
        else:
            await self._launch(run, attempt)

    async def publish_run(self, run: Json, *, notify_attention: bool = False) -> None:
        host = self.service.host
        if host is None or self.service._closing:
            return
        if host.publish_change is not None:
            host.publish_change("job_runs", [run["id"]], run["revision"])
        await self.service._badge()
        if notify_attention and host.notify is not None:
            label = " ".join((run.get("job_name") or "Job run").split())
            prefix = "Needs attention: " if run["state"] == "needs_attention" else "Job failed: "
            body = run.get("question") or run.get("reason") or "This Job Run needs your attention."
            try:
                await host.notify(
                    f"{prefix}{label}"[:200],
                    str(body).splitlines()[0][:2000],
                    page_id="board",
                    route=f"/job-run/{run['id']}",
                    key=run["id"],
                )
            except Exception:
                _LOGGER.warning(
                    "Factory job attention notification failed (run=%s)", run["id"], exc_info=True
                )

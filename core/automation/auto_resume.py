"""Automatic continuation of working Sessions interrupted by a vBot restart."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.automation import _cron_delivery as cron_delivery
from core.automation._cron_execution import _ceiling_kwargs
from core.automation._cron_jobs import CronStorageError
from core.chat import ChatLoop, ReplySurface, reply_surface_from_note
from core.chat.messages import REPLY_SURFACE_NOTE_PREFIX
from core.database import DatabaseError
from core.runs import ActiveRunError, Run, RunCancelledError, RunKind, RunStatus
from core.sessions import (
    AutoResumeCandidate,
    AutoResumeRecoverySnapshot,
    ChatSessionManager,
    ClosedTerminalRecord,
    SessionAddress,
    SessionNotFoundError,
    SkippedSubAgentResume,
)
from core.utils.logging import get_logger
from core.utils.ssh_authority import ssh_work_scope

if TYPE_CHECKING:
    from core.automation.automation import TriggerService
    from core.automation.cron import CronService
    from core.automation.goals import GoalService

_LOGGER = get_logger("automation.auto_resume")

AUTO_RESUME_MAX_AGE_SECONDS = 30 * 60
AUTO_RESUME_CONCURRENCY = 4

AUTO_RESUME_BASE_REMINDER = (
    "vBot restarted during your previous turn and automatically resumed this Session "
    "so you can finish the unfinished work.\n"
    "Check the current state of any interrupted step before repeating it, "
    "then continue from where work stopped."
)

AUTO_RESUME_SUBAGENTS_RESUMING_HEADER = (
    "These Sub-Agents were also interrupted by the restart and are resuming automatically; "
    "wait for their results instead of starting them again:"
)

AUTO_RESUME_SUBAGENTS_STOPPED_HEADER = (
    "These Sub-Agents were interrupted by the restart and did not resume automatically:"
)

CLOSED_TERMINALS_HEADER = (
    "These interactive terminals attached to this Session were closed by the vBot restart "
    "and are no longer running:"
)


def format_closed_terminals_section(terminals: tuple[ClosedTerminalRecord, ...]) -> str:
    """Format closed interactive Terminals as a concise factual notice."""
    lines = [CLOSED_TERMINALS_HEADER]
    for terminal in terminals:
        host = f" on {terminal.computer_id}" if terminal.computer_id != "server" else ""
        lines.append(f"- {terminal.terminal_id} ({terminal.call_name}, {terminal.program}{host})")
    return "\n".join(lines)


def build_auto_resume_message(
    *,
    resuming_children: tuple[AutoResumeCandidate, ...] = (),
    skipped_children: tuple[SkippedSubAgentResume, ...] = (),
    closed_terminals: tuple[ClosedTerminalRecord, ...] = (),
) -> str:
    """Build the internal System Reminder text for one automatically resumed Run."""
    sections = [AUTO_RESUME_BASE_REMINDER]
    if resuming_children:
        lines = [AUTO_RESUME_SUBAGENTS_RESUMING_HEADER]
        for child in resuming_children:
            label = (
                f"{child.subagent_parent_id} ({child.subagent_title})"
                if child.subagent_title
                else str(child.subagent_parent_id)
            )
            lines.append(f"- {label}")
        sections.append("\n".join(lines))
    if skipped_children:
        lines = [AUTO_RESUME_SUBAGENTS_STOPPED_HEADER]
        for skipped in skipped_children:
            label = (
                f"{skipped.subagent_id} ({skipped.title})" if skipped.title else skipped.subagent_id
            )
            lines.append(f"- {label}")
        sections.append("\n".join(lines))
    if closed_terminals:
        sections.append(format_closed_terminals_section(closed_terminals))
    return "\n\n".join(sections)


@dataclass(frozen=True)
class AutoResumePlan:
    """Startup recovery plan derived once from canonical Session state."""

    candidates: tuple[AutoResumeCandidate, ...]
    resuming_addresses: frozenset[SessionAddress]
    resuming_children_by_parent: dict[SessionAddress, tuple[AutoResumeCandidate, ...]]
    skipped_children_by_parent: dict[SessionAddress, tuple[SkippedSubAgentResume, ...]]
    closed_terminals_by_session: dict[SessionAddress, tuple[ClosedTerminalRecord, ...]]
    keep_active_goal_addresses: frozenset[SessionAddress]
    idle_goals_to_continue: tuple[SessionAddress, ...]

    @classmethod
    def empty(cls) -> AutoResumePlan:
        return cls(
            candidates=(),
            resuming_addresses=frozenset(),
            resuming_children_by_parent={},
            skipped_children_by_parent={},
            closed_terminals_by_session={},
            keep_active_goal_addresses=frozenset(),
            idle_goals_to_continue=(),
        )


def build_plan(snapshot: AutoResumeRecoverySnapshot) -> AutoResumePlan:
    """Group claimed recovery facts by Session and Parent relationship."""
    resuming_addresses = frozenset(candidate.address for candidate in snapshot.candidates)
    resuming_by_parent: dict[SessionAddress, list[AutoResumeCandidate]] = {}
    resuming_parents: set[SessionAddress] = set()
    for candidate in snapshot.candidates:
        if candidate.parent_address is not None and candidate.subagent_parent_id is not None:
            resuming_by_parent.setdefault(candidate.parent_address, []).append(candidate)
            resuming_parents.add(candidate.parent_address)

    skipped_by_parent: dict[SessionAddress, list[SkippedSubAgentResume]] = {}
    for skipped in snapshot.skipped_subagents:
        skipped_by_parent.setdefault(skipped.parent_address, []).append(skipped)

    terminals_by_session: dict[SessionAddress, list[ClosedTerminalRecord]] = {}
    for terminal in snapshot.closed_terminals:
        terminals_by_session.setdefault(terminal.address, []).append(terminal)

    keep_active_goals: set[SessionAddress] = {
        candidate.address for candidate in snapshot.candidates if candidate.has_active_goal
    }
    keep_active_goals.update(resuming_parents)
    idle_goals_to_continue: list[SessionAddress] = []
    for idle_goal in snapshot.idle_active_goals:
        keep_active_goals.add(idle_goal.address)
        if not idle_goal.has_pending_wake and idle_goal.address not in resuming_parents:
            idle_goals_to_continue.append(idle_goal.address)

    return AutoResumePlan(
        candidates=snapshot.candidates,
        resuming_addresses=resuming_addresses,
        resuming_children_by_parent={
            parent: tuple(children) for parent, children in resuming_by_parent.items()
        },
        skipped_children_by_parent={
            parent: tuple(children) for parent, children in skipped_by_parent.items()
        },
        closed_terminals_by_session={
            address: tuple(items) for address, items in terminals_by_session.items()
        },
        keep_active_goal_addresses=frozenset(keep_active_goals),
        idle_goals_to_continue=tuple(idle_goals_to_continue),
    )


class AutoResumeCoordinator:
    """Resume interrupted working Sessions once the server lifespan is ready."""

    def __init__(
        self,
        *,
        sessions: ChatSessionManager,
        chat_loop: ChatLoop,
        trigger_service: TriggerService,
        startup_id: str,
        max_age_seconds: float = AUTO_RESUME_MAX_AGE_SECONDS,
        concurrency: int = AUTO_RESUME_CONCURRENCY,
    ) -> None:
        self._sessions = sessions
        self._chat_loop = chat_loop
        self._trigger_service = trigger_service
        self._startup_id = startup_id
        self._max_age_seconds = max_age_seconds
        self._concurrency = max(1, concurrency)
        self._cron_service: CronService | None = None
        self._goal_service: GoalService | None = None
        self._run_relay: Callable[[Run, ReplySurface], Awaitable[None]] | None = None
        self._plan = AutoResumePlan.empty()
        self._prepared = False
        self._activated = False
        self._closed = False
        self._activation_task: asyncio.Task[None] | None = None
        self._watchers: set[asyncio.Task[Any]] = set()
        self._pending_cron_holds: dict[str, Callable[[], None]] = {}

    @property
    def plan(self) -> AutoResumePlan:
        return self._plan

    def set_cron_service(self, cron_service: CronService | None) -> None:
        self._cron_service = cron_service
        self._hold_cron_jobs()

    def _hold_cron_jobs(self) -> None:
        if self._cron_service is None:
            return
        for candidate in self._plan.candidates:
            if (
                candidate.run_kind == RunKind.CRON.value
                and candidate.schedule_id
                and candidate.run_id not in self._pending_cron_holds
            ):
                self._pending_cron_holds[candidate.run_id] = (
                    self._cron_service._scheduler.hold_for_resume(candidate.schedule_id)
                )

    def _release_pending_cron_holds(self) -> None:
        for release in self._pending_cron_holds.values():
            release()
        self._pending_cron_holds.clear()

    def set_goal_service(self, goal_service: GoalService | None) -> None:
        self._goal_service = goal_service

    def set_run_relay(self, relay: Callable[[Run, ReplySurface], Awaitable[None]] | None) -> None:
        self._run_relay = relay

    def prepare(self, *, enabled: bool) -> AutoResumePlan:
        """Claim unchecked host-stopped Runs and closed Terminals synchronously at bootstrap."""
        if self._prepared:
            return self._plan
        self._prepared = True
        try:
            snapshot = self._sessions.claim_auto_resume_candidates(
                enabled=enabled, max_age_seconds=self._max_age_seconds
            )
        except Exception:
            _LOGGER.warning(
                "Auto-Resume candidate scan failed; continuing without resume", exc_info=True
            )
            self._plan = AutoResumePlan.empty()
            return self._plan
        self._plan = build_plan(snapshot)
        self._hold_cron_jobs()
        if self._plan.resuming_addresses:
            self._trigger_service.hold_completion_wakes(self._plan.resuming_addresses)
        return self._plan

    def activate(self) -> None:
        """Start resuming prepared Sessions and reporting closed Terminals once server is ready."""
        if self._closed or self._activated:
            return
        self._activated = True
        if (
            not self._plan.candidates
            and not self._plan.closed_terminals_by_session
            and not self._plan.idle_goals_to_continue
        ):
            return
        self._activation_task = asyncio.create_task(
            self._run_plan(), name=f"auto-resume:{self._startup_id}"
        )
        self._activation_task.add_done_callback(self._log_task_failure)

    def stop(self) -> None:
        self._closed = True
        self._release_pending_cron_holds()
        self._trigger_service.release_completion_wakes(self._plan.resuming_addresses)
        if self._activation_task is not None and not self._activation_task.done():
            self._activation_task.cancel()
        for task in tuple(self._watchers):
            task.cancel()

    async def aclose(self) -> None:
        self.stop()
        tasks: list[asyncio.Task[Any]] = list(self._watchers)
        if self._activation_task is not None and not self._activation_task.done():
            tasks.append(self._activation_task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._activation_task = None
        self._watchers.clear()

    async def wait_until_idle(self) -> None:
        task = self._activation_task
        if task is not None:
            await asyncio.shield(task)

    async def _run_plan(self) -> None:
        plan = self._plan
        try:
            excluded = await self._system_continuation_addresses()
            candidates = [c for c in plan.candidates if c.address not in excluded]
            skipped_excluded = plan.resuming_addresses & excluded
            if skipped_excluded:
                self._trigger_service.release_completion_wakes(skipped_excluded)

            resuming_now = {c.address for c in candidates}
            # Report closed Terminals for Sessions that are not auto-resuming.
            for address, terminals in plan.closed_terminals_by_session.items():
                if address in resuming_now:
                    continue
                await self._persist_closed_terminals_note(address, terminals)

            # Start Sub-Agents before Parents so a resuming Parent sees live Sub-Agents.
            subagents = [c for c in candidates if c.subagent_parent_id is not None]
            others = [c for c in candidates if c.subagent_parent_id is None]
            semaphore = asyncio.Semaphore(self._concurrency)

            async def run_one(candidate: AutoResumeCandidate) -> None:
                async with semaphore:
                    if self._closed:
                        return
                    await self._resume_candidate(candidate, plan)

            if subagents:
                await asyncio.gather(*(run_one(candidate) for candidate in subagents))
            if others:
                await asyncio.gather(*(run_one(candidate) for candidate in others))

            if self._goal_service is not None and not self._closed:
                for address in plan.idle_goals_to_continue:
                    if address in excluded:
                        continue
                    try:
                        await self._goal_service.continue_after_restart(address)
                    except Exception:
                        _LOGGER.warning(
                            "Failed to continue idle active goal after restart "
                            "(agent=%s session=%s)",
                            address.agent_id,
                            address.session_id,
                            exc_info=True,
                        )
        finally:
            # Excluded candidates and failed admissions have no Run to wait for.
            self._release_pending_cron_holds()
            self._trigger_service.release_completion_wakes(plan.resuming_addresses)

    async def _system_continuation_addresses(self) -> frozenset[SessionAddress]:
        cron = self._cron_service
        if cron is None:
            return frozenset()
        try:
            await cron.load_projection(allow_degraded=False)
        except (CronStorageError, DatabaseError, OSError) as error:
            _LOGGER.warning(
                "Auto-Resume continued without checking startup continuations (error=%s)",
                type(error).__name__,
            )
            return frozenset()
        return cron.startup.system_continuation_addresses()

    async def _persist_closed_terminals_note(
        self, address: SessionAddress, terminals: tuple[ClosedTerminalRecord, ...]
    ) -> None:
        if not terminals:
            return
        body = format_closed_terminals_section(terminals)
        generation_id = terminals[0].generation_id
        delivery_id = f"restart-terminals:{self._startup_id}"
        try:
            await self._sessions.run_async(
                self._sessions.append_notes_once,
                address,
                delivery_id,
                [body],
                generation_id=generation_id,
            )
        except SessionNotFoundError:
            return
        except Exception:
            _LOGGER.warning(
                "Could not record closed terminals notice (agent=%s session=%s)",
                address.agent_id,
                address.session_id,
                exc_info=True,
            )

    async def _resume_candidate(self, candidate: AutoResumeCandidate, plan: AutoResumePlan) -> None:
        address = candidate.address
        message = build_auto_resume_message(
            resuming_children=plan.resuming_children_by_parent.get(address, ()),
            skipped_children=plan.skipped_children_by_parent.get(address, ()),
            closed_terminals=plan.closed_terminals_by_session.get(address, ()),
        )
        try:
            if candidate.run_kind == RunKind.CRON.value and candidate.schedule_id is not None:
                run = await self._start_cron_resume(candidate, message)
            elif candidate.run_kind == RunKind.SUBAGENT.value:
                run = await self._chat_loop.start_run(
                    address.agent_id,
                    message,
                    session_id=address.session_id,
                    project_id=address.project_id,
                    internal=True,
                    run_kind=RunKind.SUBAGENT,
                    work_id=candidate.work_id,
                    contributes_to_agent_activity=candidate.contributes_to_activity,
                    expected_session_generation_id=candidate.generation_id,
                    auto_resume_of=candidate.run_id,
                )
            else:
                run = await self._start_session_resume(candidate, message)
        except ActiveRunError:
            _LOGGER.debug(
                "Auto-Resume skipped for busy Session (agent=%s session=%s run=%s)",
                address.agent_id,
                address.session_id,
                candidate.run_id,
            )
            return
        except Exception:
            _LOGGER.warning(
                "Auto-Resume failed to start Run (agent=%s session=%s run=%s)",
                address.agent_id,
                address.session_id,
                candidate.run_id,
                exc_info=True,
            )
            if candidate.has_active_goal and self._goal_service is not None:
                await self._goal_service.pause_after_failed_resume(address)
            return
        finally:
            if release := self._pending_cron_holds.pop(candidate.run_id, None):
                release()
            self._trigger_service.release_completion_wakes((address,))

        if run is not None:
            _LOGGER.info(
                "Auto-resumed interrupted Run "
                "(run=%s resumed_from=%s agent=%s session=%s%s kind=%s)",
                run.id,
                candidate.run_id,
                address.agent_id,
                address.session_id,
                f" project={address.project_id}" if address.project_id else "",
                run.run_kind.value,
            )

    async def _start_session_resume(self, candidate: AutoResumeCandidate, message: str) -> Run:
        address = candidate.address
        reply_surface = await self._latest_reply_surface(address)
        run = await self._chat_loop.start_run(
            address.agent_id,
            message,
            session_id=address.session_id,
            project_id=address.project_id,
            internal=True,
            reply_surface=reply_surface,
            run_kind=RunKind.SYSTEM,
            contributes_to_agent_activity=candidate.contributes_to_activity,
            expected_session_generation_id=candidate.generation_id,
            auto_resume_of=candidate.run_id,
        )
        if reply_surface is not None and self._run_relay is not None:
            relay = self._run_relay

            async def _relay() -> None:
                await relay(run, reply_surface)

            self._track(_relay(), name=f"auto-resume-relay:{run.id}")
        return run

    async def _start_cron_resume(self, candidate: AutoResumeCandidate, message: str) -> Run:
        address = candidate.address
        cron = self._cron_service
        if cron is None or candidate.schedule_id is None:
            raise RuntimeError("Cron is unavailable for this interrupted Run")
        await cron._run_slots.acquire()
        try:
            job = cron.get_job(candidate.schedule_id)
            with ssh_work_scope(job.ssh_target or False):
                run = await self._chat_loop.start_run(
                    address.agent_id,
                    message,
                    session_id=address.session_id,
                    project_id=address.project_id,
                    internal=True,
                    run_kind=RunKind.CRON,
                    work_id=candidate.work_id,
                    contributes_to_agent_activity=False,
                    schedule_id=job.id,
                    completion_activity=cron_delivery.completion_activity(
                        lambda: cron._jobs.get(job.id)
                    ),
                    notification_policy=lambda: (
                        cron._jobs[job.id].notification_policy
                        if job.id in cron._jobs
                        else job.notification_policy
                    ),
                    cron_approval_scope=job.operator_approval if job.operator_approved else None,
                    expected_session_generation_id=candidate.generation_id,
                    auto_resume_of=candidate.run_id,
                    **_ceiling_kwargs(job),
                    run_overrides=job.run_settings(),
                )
            if latest := cron._jobs.get(job.id):
                latest.last_run_id, latest.last_session_id = run.id, run.session_id
            watcher = self._track(
                self._observe_cron_resume(cron, job.id, run),
                name=f"auto-resume-cron:{run.id}",
            )
        except BaseException:
            cron._run_slots.release()
            raise
        watcher.add_done_callback(lambda _: cron._run_slots.release())
        if release := self._pending_cron_holds.pop(candidate.run_id, None):
            watcher.add_done_callback(lambda _: release())
        return run

    async def _observe_cron_resume(self, cron: CronService, job_id: str, run: Run) -> None:
        try:
            result = await run.wait()
        except asyncio.CancelledError:
            raise
        except RunCancelledError as error:
            if run.cancel_reason in {"shutdown", "update"}:
                return
            latest = cron._jobs.get(job_id)
            if latest is not None:
                await cron._execution.record_failure(latest, RunStatus.CANCELLED, error)
            return
        except Exception as error:
            latest = cron._jobs.get(job_id)
            if latest is not None:
                await cron._execution.record_failure(latest, run.status, error)
            return
        latest = cron._jobs.get(job_id)
        if latest is not None:
            await cron._execution.record_success(latest, result, run.id, run.session_id)

    async def _latest_reply_surface(self, address: SessionAddress) -> ReplySurface | None:
        try:
            session = await self._sessions.get_async(address)
            note = await session.latest_note_async(REPLY_SURFACE_NOTE_PREFIX)
        except SessionNotFoundError:
            return None
        except DatabaseError, OSError:
            _LOGGER.warning(
                "Auto-Resume could not read the reply surface; resuming without a Channel relay "
                "(agent=%s session=%s)",
                address.agent_id,
                address.session_id,
                exc_info=True,
            )
            return None
        return None if note is None else reply_surface_from_note(note)

    def _track(self, coro: Coroutine[Any, Any, Any], *, name: str) -> asyncio.Task[Any]:
        task: asyncio.Task[Any] = asyncio.create_task(coro, name=name)
        self._watchers.add(task)
        task.add_done_callback(self._watchers.discard)
        task.add_done_callback(self._log_task_failure)
        return task

    @staticmethod
    def _log_task_failure(task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            _LOGGER.warning("Auto-Resume background task failed", exc_info=error)

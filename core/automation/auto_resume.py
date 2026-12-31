"""Automatic continuation of working Sessions interrupted by a vBot restart."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from core.automation import _cron_delivery as cron_delivery
from core.automation._cron_execution import _ceiling_kwargs, is_manual_retry
from core.automation._cron_jobs import (
    CronJob,
    CronJobNotFoundError,
    CronJobValidationError,
    CronStorageError,
)
from core.chat import ChatLoop, ReplySurface, reply_surface_from_note
from core.chat.messages import REPLY_SURFACE_NOTE_PREFIX, ChatMessage
from core.database import DatabaseError, DatabaseUnavailableError
from core.projects import AgentOverrides
from core.runs import (
    ActiveRunError,
    Run,
    RunAdmissionBlockedError,
    RunCancelledError,
    RunContinuationSource,
    RunKind,
    RunStatus,
)
from core.sessions import (
    AutoResumeCandidate,
    AutoResumeRecoverySnapshot,
    ChatSessionManager,
    ClosedTerminalRecord,
    IdleActiveGoalCandidate,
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


def _terminal_receipts(terminals: tuple[ClosedTerminalRecord, ...]) -> tuple[str, ...]:
    return tuple(f"terminal:{terminal.terminal_id}" for terminal in terminals)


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
    idle_goals_to_continue: tuple[IdleActiveGoalCandidate, ...]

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
    for candidate in snapshot.candidates:
        if (
            candidate.parent_address is not None
            and candidate.subagent_parent_id is not None
            and candidate.subagent_reply_target == "parent"
        ):
            resuming_by_parent.setdefault(candidate.parent_address, []).append(candidate)

    skipped_by_parent: dict[SessionAddress, list[SkippedSubAgentResume]] = {}
    for skipped in snapshot.skipped_subagents:
        skipped_by_parent.setdefault(skipped.parent_address, []).append(skipped)

    terminals_by_session: dict[SessionAddress, list[ClosedTerminalRecord]] = {}
    for terminal in snapshot.closed_terminals:
        terminals_by_session.setdefault(terminal.address, []).append(terminal)

    keep_active_goals: set[SessionAddress] = {
        candidate.address for candidate in snapshot.candidates if candidate.has_active_goal
    }
    keep_active_goals.update(resuming_by_parent)
    idle_goals_to_continue: list[IdleActiveGoalCandidate] = []
    for idle_goal in snapshot.idle_active_goals:
        keep_active_goals.add(idle_goal.address)
        if not idle_goal.has_pending_wake:
            idle_goals_to_continue.append(idle_goal)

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


async def restore_continuation_source(
    sessions: ChatSessionManager,
    cron: CronService | None,
    address: SessionAddress,
    generation_id: str,
    run_id: str,
) -> RunContinuationSource:
    """Bind the saved Run and ancestor settings to live Automation policy."""
    source = await sessions.continuation_source(address, generation_id, run_id)
    return _bind_source(source, cron)


def _bind_source(source: RunContinuationSource, cron: CronService | None) -> RunContinuationSource:
    if source.parent_source is not None:
        source = replace(source, parent_source=_bind_source(source.parent_source, cron))
    if source.schedule_id is None:
        return source
    if cron is None:
        raise CronJobNotFoundError("The original Automation is unavailable.")
    job = cron.get_job(source.schedule_id)
    if (
        (job.agent_id, job.project_id) != (source.agent_id, source.project_id)
        or (job.session_id is not None and job.session_id != source.session_id)
        or (source.schedule_scope is not None and source.schedule_scope != job.approval_scope())
    ):
        raise CronJobValidationError("The original Automation has changed.")
    # Only Model choices are historical (a program may have supplied its own).
    # Get all permission inputs and notification behavior from the current job.
    settings = job.run_settings()
    if source.run_overrides is not None:
        settings = replace(
            settings or AgentOverrides(),
            model=source.run_overrides.model,
            thinking_effort=source.run_overrides.thinking_effort,
        )
    return replace(
        source,
        run_overrides=settings,
        completion_activity=cron_delivery.completion_activity(lambda: cron._jobs.get(job.id)),
        notification_policy=lambda: cron._jobs.get(job.id, job).notification_policy,
    )


def _current_fire(
    cron: CronService, run: Run, target: cron_delivery.DeliveryTarget
) -> CronJob | None:
    """Only checkpoint a resumed scheduler fire against its original configuration."""
    if run.schedule_id is None or is_manual_retry(run.work_id):
        return None
    job = cron._jobs.get(run.schedule_id)
    if job is None or job._delivery_agent is not target.agent:
        return None
    # A rename keeps the Agent binding. Compare all other settings against
    # the admitted digest without extending that approval to a different Agent.
    original = job if job.agent_id == run.agent_id else replace(job, agent_id=run.agent_id)
    return job if original.approval_scope() == run.schedule_scope else None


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
        self._unassigned_terminal_notices: set[SessionAddress] = set()
        self._prepared = False
        self._activated = False
        self._closed = False
        self._activation_task: asyncio.Task[None] | None = None
        self._watchers: set[asyncio.Task[Any]] = set()
        self._pending_cron_holds: dict[str, Callable[[], None]] = {}
        self._recover_answers: Callable[[], None] | None = None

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
        """Claim unchecked host-stopped Runs and read pending terminal notices at bootstrap."""
        if self._prepared:
            return self._plan
        try:
            snapshot = self._sessions.claim_auto_resume_candidates(
                enabled=enabled, max_age_seconds=self._max_age_seconds
            )
        except DatabaseUnavailableError:
            # This claim is transactional. Retry a transient failure once.
            # A failed scan cannot authorize pausing every active goal.
            _LOGGER.debug("Auto-Resume candidate scan failed, retrying", exc_info=True)
            snapshot = self._sessions.claim_auto_resume_candidates(
                enabled=enabled, max_age_seconds=self._max_age_seconds
            )
        self._plan = build_plan(snapshot)
        self._prepared = True
        self._unassigned_terminal_notices.update(self._plan.closed_terminals_by_session)
        self._hold_cron_jobs()
        if self._plan.resuming_addresses:
            self._trigger_service.hold_completion_wakes(self._plan.resuming_addresses)
        return self._plan

    def coordinate_answer_recovery(self, recover: Callable[[], None]) -> None:
        """At bootstrap, defer the handoff scan only for pending Sub-Agent resumes."""
        if any(child.subagent_parent_id is not None for child in self._plan.candidates):
            self._recover_answers = recover
        else:
            recover()

    def _release_answer_recovery(self) -> None:
        recover, self._recover_answers = self._recover_answers, None
        if recover is not None and not self._closed:
            recover()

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

    def _stop_tasks(self) -> None:
        self._closed = True
        self._recover_answers = None
        self._release_pending_cron_holds()
        self._trigger_service.release_completion_wakes(self._plan.resuming_addresses)
        if self._activation_task is not None and not self._activation_task.done():
            self._activation_task.cancel()
        for task in tuple(self._watchers):
            task.cancel()

    def stop(self) -> None:
        self._stop_tasks()
        # Synchronous startup can end after prepare() but before activation.
        for address in tuple(self._unassigned_terminal_notices):
            with self._terminal_notice_delivery(address):
                self._write_closed_terminals_note(address)

    async def aclose(self) -> None:
        self._stop_tasks()
        tasks: list[asyncio.Task[Any]] = list(self._watchers)
        if self._activation_task is not None and not self._activation_task.done():
            tasks.append(self._activation_task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._activation_task = None
        self._watchers.clear()
        # Activation may have stopped before some Sessions got a turn.
        for address in tuple(self._unassigned_terminal_notices):
            await self._persist_closed_terminals_note(address)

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
            for address in plan.closed_terminals_by_session:
                if address in resuming_now:
                    continue
                await self._persist_closed_terminals_note(address)

            # Start children before their Parents, including nested delegations.
            # Only admitted children can promise a later answer.
            pending = {c.address: c for c in candidates if c.subagent_parent_id is not None}
            others = [c for c in candidates if c.subagent_parent_id is None]
            admitted: set[SessionAddress] = set()
            semaphore = asyncio.Semaphore(self._concurrency)

            async def run_one(candidate: AutoResumeCandidate) -> None:
                async with semaphore:
                    if not self._closed and await self._resume_candidate(candidate, plan, admitted):
                        admitted.add(candidate.address)

            while pending:
                parents = {c.parent_address for c in pending.values()}
                # Even malformed cyclic links cannot block startup.
                ready = [c for c in pending.values() if c.address not in parents] or list(
                    pending.values()
                )
                await asyncio.gather(*(run_one(c) for c in ready))
                for child in ready:
                    del pending[child.address]
            self._release_answer_recovery()
            if others:
                await asyncio.gather(*(run_one(candidate) for candidate in others))

            if self._goal_service is not None and not self._closed:
                for goal in plan.idle_goals_to_continue:
                    address = goal.address
                    if address in excluded or any(
                        child.address in admitted
                        and child.parent_generation_id in (None, goal.generation_id)
                        for child in plan.resuming_children_by_parent.get(address, ())
                    ):
                        continue
                    try:
                        await self._goal_service.continue_after_restart(
                            address, generation_id=goal.generation_id
                        )
                    except SessionNotFoundError:
                        continue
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
            self._release_answer_recovery()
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

    async def _persist_closed_terminals_note(self, address: SessionAddress) -> None:
        with self._terminal_notice_delivery(address):
            await self._sessions.run_async(self._write_closed_terminals_note, address)

    @contextmanager
    def _terminal_notice_delivery(self, address: SessionAddress) -> Iterator[None]:
        # Isolate both dispatch and write failures from the next Session.
        try:
            yield
        except SessionNotFoundError:
            pass
        except Exception:
            _LOGGER.warning(
                "Could not record closed terminals notice (agent=%s session=%s)",
                address.agent_id,
                address.session_id,
                exc_info=True,
            )
            return
        self._unassigned_terminal_notices.discard(address)

    def _write_closed_terminals_note(self, address: SessionAddress) -> None:
        terminals = self._plan.closed_terminals_by_session[address]
        body = format_closed_terminals_section(terminals)
        generation_id = terminals[0].generation_id
        delivery_id = f"restart-terminals:{self._startup_id}"

        def deliver(target: SessionAddress) -> None:
            self._sessions.append_notes_once(
                target,
                delivery_id,
                [body],
                generation_id=generation_id,
                completion_receipts=_terminal_receipts(terminals),
            )

        try:
            deliver(address)
        except SessionNotFoundError:
            # Only the notice follows a moved Session, never the Run.
            moved = self._sessions.generation_address(generation_id)
            if moved is not None and moved != address:
                deliver(moved)

    async def _resume_candidate(
        self, candidate: AutoResumeCandidate, plan: AutoResumePlan, admitted: set[SessionAddress]
    ) -> bool:
        address = candidate.address
        resuming = []
        skipped = [
            child
            for child in plan.skipped_children_by_parent.get(address, ())
            if child.parent_generation_id in (None, candidate.generation_id)
        ]
        for child in plan.resuming_children_by_parent.get(address, ()):
            if child.parent_generation_id not in (None, candidate.generation_id):
                continue
            if child.address in admitted:
                resuming.append(child)
            elif child.subagent_parent_id is not None:
                skipped.append(
                    SkippedSubAgentResume(
                        child.subagent_parent_id,
                        child.subagent_title,
                        child.address,
                        address,
                        child.parent_generation_id,
                    )
                )
        terminals = plan.closed_terminals_by_session.get(address, ())
        message = build_auto_resume_message(
            resuming_children=tuple(resuming),
            skipped_children=tuple(skipped),
            closed_terminals=terminals,
        )
        run = None
        try:
            if candidate.run_kind == RunKind.CRON.value and candidate.schedule_id is not None:
                run = await self._start_cron_resume(candidate, message)
            elif candidate.run_kind == RunKind.SUBAGENT.value:
                run, _ = await self._start_resume(candidate, message, RunKind.SUBAGENT)
            else:
                run = await self._start_session_resume(candidate, message)
        except Exception as error:
            if isinstance(error, ActiveRunError) and not isinstance(
                error, RunAdmissionBlockedError
            ):
                _LOGGER.debug(
                    "Auto-Resume skipped for busy Session (agent=%s session=%s run=%s)",
                    address.agent_id,
                    address.session_id,
                    candidate.run_id,
                )
                return False
            _LOGGER.warning(
                "Auto-Resume failed to start Run (agent=%s session=%s run=%s)",
                address.agent_id,
                address.session_id,
                candidate.run_id,
                exc_info=True,
            )
            if candidate.has_active_goal and self._goal_service is not None:
                try:
                    await self._goal_service.pause_after_failed_resume(
                        address, generation_id=candidate.generation_id
                    )
                except SessionNotFoundError:
                    pass
                except Exception:
                    # A failed pause must not abort recovery for unrelated Sessions.
                    _LOGGER.warning(
                        "Failed to pause goal after Auto-Resume failure (agent=%s session=%s)",
                        address.agent_id,
                        address.session_id,
                        exc_info=True,
                    )
            return False
        finally:
            if address in self._unassigned_terminal_notices:
                await self._persist_closed_terminals_note(address)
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
        return run is not None

    async def _start_resume(
        self,
        candidate: AutoResumeCandidate,
        message: str,
        kind: RunKind,
        reply_surface: ReplySurface | None = None,
    ) -> tuple[Run, CronJob | None]:
        address = candidate.address
        cron = self._cron_service
        source = await restore_continuation_source(
            self._sessions, cron, address, candidate.generation_id, candidate.run_id
        )
        job = cron.get_job(source.schedule_id) if cron and source.schedule_id else None
        scope = job.approval_scope() if job else None
        terminals = self._plan.closed_terminals_by_session.get(address, ())
        persisted = asyncio.Event()

        async def keep_notice_if_unwritten(_status: RunStatus) -> None:
            if not persisted.is_set():
                await self._persist_closed_terminals_note(address)

        def check_target() -> None:
            if (
                cron is not None
                and job is not None
                and cron.get_job(job.id).approval_scope() != scope
            ):
                raise CronJobValidationError("The original Automation has changed.")

        with ssh_work_scope(job.ssh_target or False) if job else nullcontext():
            if cron is not None and job is not None:
                await cron.verify_run_directory(job, address.session_id)
            run = await self._chat_loop.start_run(
                address.agent_id,
                message,
                session_id=address.session_id,
                project_id=address.project_id,
                internal=True,
                reply_surface=reply_surface,
                run_kind=kind,
                work_id=candidate.work_id if kind is not RunKind.SYSTEM else None,
                contributes_to_agent_activity=False if job else candidate.contributes_to_activity,
                expected_session_generation_id=candidate.generation_id,
                auto_resume_of=candidate.run_id,
                context_note=replace(
                    ChatMessage.note(""), completion_receipts=_terminal_receipts(terminals)
                )
                if terminals
                else None,
                input_persisted_hook=persisted.set if terminals else None,
                continuation_source=source,
                schedule_id=source.schedule_id,
                schedule_scope=scope,
                start_guard=check_target if job else None,
                completion_activity=source.completion_activity,
                notification_policy=source.notification_policy,
                run_overrides=source.run_overrides,
                cron_approval_scope=(
                    job.operator_approval
                    if job
                    and kind is RunKind.CRON
                    and job.operator_approved
                    and not is_manual_retry(candidate.work_id)
                    else None
                ),
                **(_ceiling_kwargs(job) if job else {}),
            )
            # Hand off before waiting: shutdown can cancel this wait while Chat
            # still saves the input. Notification can close before status changes.
            if terminals and (
                persisted.is_set() or run.add_completion_observer(keep_notice_if_unwritten)
            ):
                self._unassigned_terminal_notices.discard(address)
            await run.wait_admitted()
            return run, job

    async def _start_session_resume(self, candidate: AutoResumeCandidate, message: str) -> Run:
        # A scheduled follow-up has its own delivery policy. Never reuse
        # a Channel destination from an unrelated earlier conversational turn.
        reply_surface = (
            None if candidate.schedule_id else await self._latest_reply_surface(candidate.address)
        )
        if (
            candidate.run_kind == RunKind.CHANNEL
            and (reply_surface is None or reply_surface.kind != "channel")
        ) or (reply_surface is not None and reply_surface.conversation_kind == "group"):
            # A generic internal Run has no Channel group sender's Tool
            # restrictions. Never infer direct-message access after restart.
            raise RuntimeError("The original Channel access cannot be restored")
        run, _ = await self._start_resume(candidate, message, RunKind.SYSTEM, reply_surface)
        if reply_surface is not None and self._run_relay is not None:
            relay = self._run_relay

            async def _relay() -> None:
                await relay(run, reply_surface)

            self._track(_relay(), name=f"auto-resume-relay:{run.id}")
        return run

    async def _start_cron_resume(self, candidate: AutoResumeCandidate, message: str) -> Run:
        cron = self._cron_service
        if cron is None or candidate.schedule_id is None:
            raise RuntimeError("Cron is unavailable for this interrupted Run")
        await cron._run_slots.acquire()
        try:
            run, job = await self._start_resume(candidate, message, RunKind.CRON)
            assert job is not None
            # Use the detached job checked at admission, even if an edit has
            # already replaced it while Chat committed the resumed Run.
            target = cron_delivery.DeliveryTarget.capture(job)
            if latest := _current_fire(cron, run, target):
                latest.last_run_id, latest.last_session_id = run.id, run.session_id
                if latest.schedule_type == "task":
                    cron.tasks.resume_started(latest, run)
            watcher = self._track(
                self._observe_cron_resume(cron, run, target),
                name=f"auto-resume-cron:{run.id}",
            )
        except BaseException:
            cron._run_slots.release()
            raise
        watcher.add_done_callback(lambda _: cron._run_slots.release())
        if release := self._pending_cron_holds.pop(candidate.run_id, None):
            watcher.add_done_callback(lambda _: release())
        return run

    async def _observe_cron_resume(
        self, cron: CronService, run: Run, target: cron_delivery.DeliveryTarget
    ) -> None:
        result = None
        failure: Exception | None = None
        try:
            result = await run.wait()
        except asyncio.CancelledError:
            cron.tasks.observe_outcome(run, None)
            raise
        except RunCancelledError as error:
            if run.cancel_reason in {"shutdown", "update"}:
                cron.tasks.observe_outcome(run, None)
                return
            failure = error
        except Exception as error:
            failure = error
        latest = _current_fire(cron, run, target)
        cron.tasks.observe_outcome(run, latest)
        if latest is None:
            if run.schedule_id and not is_manual_retry(run.work_id):
                await cron.tasks.settle_after_edit(run.schedule_id)
            if failure is None:
                await cron._execution.deliver_continuation(
                    run, cron_delivery.final_answer_text(result), target
                )
        elif failure is not None:
            await cron._execution.record_failure(latest, run.status, failure, target)
        else:
            await cron._execution.record_success(latest, result, run.id, run.session_id, target)

    async def _latest_reply_surface(self, address: SessionAddress) -> ReplySurface | None:
        try:
            session = await self._sessions.get_async(address)
            note = await session.latest_note_async(REPLY_SURFACE_NOTE_PREFIX)
        except SessionNotFoundError:
            return None
        except DatabaseError, OSError:
            _LOGGER.warning(
                "Auto-Resume could not read the reply surface (agent=%s session=%s)",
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

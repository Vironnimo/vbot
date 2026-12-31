"""The Librarian: scheduled curation of each Identity Agent's own Skills.

A Librarian pass keeps one Agent's private Skill library small, current and
free of duplicates. It never touches a Skill the user pinned (the background
rule of Skill authoring; see ``core.skills``), and every change it makes is a
recorded Skill revision under the actor ``librarian`` that the user can see
and revert.

A pass has two parts:

1. **Aging** (no Model): every unpinned Skill of the Agent, whoever created
   it, whose last activity (created, last changed by the user, an attended
   Agent or an outside edit, last used in a conversation) is older than
   ``librarian.archive_after_days`` is archived with the reason ``inactive``.
   Changes by background Runs do not keep a Skill. Use of a shared Skill by
   the Agents it is shared with counts as use. Live Automations of the owner
   or receivers keep the Skills they trigger. Actual use is only recorded
   when an Automation runs, which can be rarer than the aging period.
2. **Consolidation** (``librarian.consolidate``): when at least two Skills are
   candidates and the candidates changed since the last consolidation (their
   fingerprint: names and latest revision ids), the built-in Librarian Agent
   (``core.agents``: its own Model and Model settings, only the Tools ``skill``
   and ``skill_manage``) gets one internal Run of kind ``librarian`` in a new
   Session of its own. The Session's metadata binds it to the Agent
   (``SKILL_AGENT_ID_KEY`` plus ``SKILL_AGENT_CREATED_AT_KEY``), so the
   Librarian's Tools and System Prompt work on that Agent's Skills there; it is
   titled ``Skills of <Agent name> · <date>``.
   The Run reads the Librarian brief and may merge and fix the candidates. The
   Session is kept: the user can open it and go on talking with the Librarian
   about that Agent's Skills.

The service checks every hour (the first check waits until startup settled)
and runs a pass for each Identity Agent of the user that has Skills of its own,
whose own ``librarian_enabled`` switch is on, whose last pass is
``librarian.interval_days`` old and that has no active or queued Run, while the
Librarian is available and has no active or queued Run itself. An Agent without
a pass is due one interval after the first check that saw it, so a new or
upgraded installation gets a full interval before its first pass. Passes run
one at a time. ``run`` starts a pass at once regardless of the interval and of
``librarian.enabled``; it refuses while a pass runs or the Agent or the
Librarian is not idle, and when no pass can run for the Agent at all
(``UnscheduledReason``).

Each Agent's state is the durable JSON document ``agents/<id>/librarian.json``:
when the schedule first saw the Agent, its recent passes (``last_pass`` and the
``earlier_passes`` before it, at most ``LIBRARIAN_PASS_HISTORY`` together), what
each did (counts, the archive revisions of aging, the consolidation Session and
Run) and the fingerprint of the last consolidation. A running pass keeps a
running record there, written when it starts, after aging archived Skills and
once the consolidation Run started; a pass that ends without a final record
(vBot stopped during it) is reported from that record as interrupted. A pass
that fails records itself as failed. Either way the next scheduled pass comes
one interval later, as after a completed pass. The report of a pass is derived
from the Skill history: the revisions aging recorded and the revisions of the
consolidation Run. vBot never deletes the Session of a pass that started its
Run.

Blocking reads and writes run on the ``librarian`` workers, never on the Event
Loop; Skill writes hold the Agent lifecycle guard.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.agents import (
    LIBRARIAN_AGENT_ID,
    SKILL_AGENT_CREATED_AT_KEY,
    SKILL_AGENT_ID_KEY,
    AgentNotFoundError,
    LibrarianProblem,
    is_builtin_agent,
    is_librarian,
    librarian_problem_message,
)
from core.automation._librarian_history import _ActivePass, _LibrarianHistory
from core.automation._librarian_library import (
    _age_library,
    _fingerprint_now,
    _Library,
    librarian_candidates,
)
from core.automation._librarian_state import (
    LIBRARIAN_OVERVIEW_PASSES,
    LIBRARIAN_PASS_HISTORY,
    LIBRARIAN_STATE_FILENAME,
    LIBRARIAN_STATE_FORMAT,
    LIBRARIAN_STATE_FORMAT_VERSION,
    LIBRARIAN_STATE_SHAPE,
    ConsolidationOutcome,
    LibrarianBusyError,
    LibrarianError,
    LibrarianPass,
    LibrarianState,
    LibrarianStateError,
    LibrarianUnavailableError,
    PassOutcome,
    PassTrigger,
    UnscheduledReason,
    _next_due,
    validate_librarian_state_file,
)
from core.automation.learning import LearningUndoFailedError
from core.json_documents import JsonDocumentWriteError
from core.prompts.briefs import librarian_brief
from core.runs import RunKind, RunNotFoundError
from core.sessions import SESSION_AUTO_TITLE_INITIALIZED_KEY, SESSION_AUTO_TITLE_KEY
from core.skills import SkillAuthoringService
from core.statistics.skills import SkillActivationUse
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp, parse_timestamp
from core.utils.workers import BoundedWorkerPool, finish_despite_cancel, settle_before_cancelling

if TYPE_CHECKING:
    from core.automation.learning import LearningChanges
    from core.runtime.interfaces import RuntimeServices


_LOGGER = get_logger("automation.librarian")

# Blocking state, history and package work of passes and status reads.
_LIBRARIAN_WORKERS = BoundedWorkerPool(name="librarian", max_workers=2)

# The first check waits until startup has settled; later checks run hourly.
FIRST_CHECK_DELAY_SECONDS = 300.0
CHECK_INTERVAL_SECONDS = 3600.0


class LibrarianService(_LibrarianHistory):
    """Scheduled and on-demand Librarian passes over Identity Agents' own Skills.

    Passes run as the built-in Librarian Agent (``core.agents``), one at a time.
    """

    def __init__(
        self,
        runtime: RuntimeServices,
        *,
        authoring: SkillAuthoringService,
        learning: LearningChanges,
        skills_dir: Callable[[str], Path],
        skill_usage: Callable[[], Awaitable[Sequence[SkillActivationUse]]],
        triggered_skill_names: Callable[[str], frozenset[str]],
        shared_skill_receivers: Callable[[str], Mapping[str, frozenset[str]]],
        skills_changed: Callable[[str], None],
        status_changed: Callable[[], None] = lambda: None,
        reviewing: Callable[[str], bool] = lambda _agent_id: False,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Curate the homes ``skills_dir`` names with ``authoring``.

        ``skill_usage`` reads actual package activations, retaining legacy unqualified names;
        ``triggered_skill_names`` names the Skills an Agent's live automations
        trigger, and ``shared_skill_receivers`` (blocking) maps each Skill it
        shares to the Agents it shares it with. ``skills_changed`` runs after
        aging archived Skills of an Agent (consolidation writes report themselves
        through ``skill_manage``), and
        ``status_changed`` whenever a pass starts or ends. ``reviewing(agent_id)``
        says whether a Reflection of the Agent is starting or running; a pass
        waits for it like for any other Run of the Agent.
        """
        super().__init__(runtime, authoring, skills_dir, clock)
        self._learning = learning
        self._skill_usage = skill_usage
        self._triggered_skill_names = triggered_skill_names
        self._shared_skill_receivers = shared_skill_receivers
        self._skills_changed = skills_changed
        self._status_changed = status_changed
        self._reviewing = reviewing
        self._pass_generations: dict[str, int] = {}
        self._undo_tasks: set[asyncio.Task[dict[str, Any]]] = set()
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    # -- lifecycle ---------------------------------------------------------------

    def start(self) -> None:
        """Start the hourly check; call inside the serving Event Loop."""
        if self._task is not None and not self._task.done():
            return
        self._closed = False
        self._task = asyncio.get_running_loop().create_task(self._run(), name="librarian")

    def stop(self) -> None:
        """Stop checking and cancel every pass in progress."""
        self._closed = True
        for task in self._tasks():
            task.cancel()

    async def aclose(self) -> None:
        """Stop, then drain cancelled passes and admitted undo mutations."""
        tasks = self._tasks()
        self.stop()
        if tasks or self._undo_tasks:
            await settle_before_cancelling(
                asyncio.gather(*tasks, *self._undo_tasks, return_exceptions=True)
            )
        self._task = None
        self._active.clear()

    def _tasks(self) -> list[asyncio.Task[None]]:
        tasks = [self._task] if self._task is not None else []
        tasks.extend(active.task for active in self._active.values() if active.task is not None)
        return tasks

    # -- public surface ----------------------------------------------------------

    async def status(self, agent_id: str) -> dict[str, Any]:
        """Return an Agent's Librarian settings, state and the changes of its last pass.

        ``available`` says whether a pass can run for the Agent at all.
        ``unscheduled_reason`` names why it gets no scheduled pass, ``None``
        while it gets them: ``librarian_unavailable`` (the Librarian Agent is
        unavailable; ``librarian_problem`` says why), ``agent_disabled`` (its
        ``librarian_enabled`` is off), ``no_skills`` (it has no Skills of its own)
        or ``schedule_disabled`` (``librarian.enabled`` is off; a pass started by
        hand still runs). ``next_due_at`` is set only while the Agent gets
        scheduled passes. ``running_session_id`` names the Librarian's Session
        of the running pass once its consolidation Run started. ``passes`` are
        its recent passes, newest first, the first being ``last_pass``; a pass
        whose consolidation Run started names the Librarian's Session and Run.

        Raises ``AgentNotFoundError`` unless ``agent_id`` is an Identity Agent,
        :class:`LibrarianUnavailableError` for the Librarian itself and
        :class:`LibrarianStateError` when the state document or a required Skill
        history cannot be read.
        """
        agent = await self._identity_agent(agent_id)
        settings = await _LIBRARIAN_WORKERS.run(self._runtime.storage.load_librarian_settings)
        state = await _LIBRARIAN_WORKERS.run(self._read_state, agent_id)
        active = self._active.get(agent_id)
        if active is None:
            state = state.settled()
        passes, changes = await _LIBRARIAN_WORKERS.run(self._status_passes, agent_id, state.passes)
        last_pass = passes[0] if passes else None
        problem, blocked = await _LIBRARIAN_WORKERS.run(self._blocked, agent_id, agent)
        unscheduled = blocked or (None if settings["enabled"] else "schedule_disabled")
        next_due = None
        if unscheduled is None:
            # Until a check sees the Agent, its first pass is about one interval away.
            seen = state.first_seen_at or format_canonical_timestamp(self._clock())
            next_due = _next_due(replace(state, first_seen_at=seen), settings["interval_days"])
        return {
            "agent_id": agent_id,
            "settings": dict(settings),
            "available": blocked is None,
            "unscheduled_reason": unscheduled,
            "librarian_problem": problem,
            "running": active is not None,
            "running_since": None if active is None else active.started_at,
            "running_session_id": None if active is None else active.session_id,
            "last_pass": last_pass,
            "passes": passes,
            "next_due_at": next_due,
            "changes": [
                {
                    **revision.to_dict(),
                    **({"skill_owner_id": owner} if owner != agent_id else {}),
                }
                for owner, revision in changes
            ],
        }

    async def overview(self, *, all_retained: bool = False) -> dict[str, Any]:
        """Return whether the Librarian is available and its recent passes over all Agents.

        ``problem`` says why the Librarian is unavailable, ``None`` while it is
        available. ``running`` names the Agent whose pass runs, if one does, and
        ``running_session_id`` the Librarian's Session of that pass once its
        consolidation Run started.
        ``passes`` are the recent passes of every Identity Agent, newest first
        (at most ``LIBRARIAN_OVERVIEW_PASSES`` unless all retained passes were
        requested), each with its ``agent_id`` and ``agent_name``. ``total_passes`` counts all
        readable retained passes, including those outside the preview. An Agent
        whose state cannot be read is listed in ``unreadable_agents`` in the
        recent overview. An all-retained read fails instead. Either read fails
        when a Skill history needed to reconstruct counts is unavailable.
        """
        settings = await _LIBRARIAN_WORKERS.run(self._runtime.storage.load_librarian_settings)
        problem, passes, total_passes, unreadable = await _LIBRARIAN_WORKERS.run(
            self._overview_passes, set(self._active), all_retained, LIBRARIAN_OVERVIEW_PASSES
        )
        running = next(iter(self._active.items()), None)
        return {
            "agent_id": LIBRARIAN_AGENT_ID,
            "available": problem is None,
            "problem": problem,
            "settings": dict(settings),
            "running": None if running is None else running[0],
            "running_session_id": None if running is None else running[1].session_id,
            "passes": passes,
            "total_passes": total_passes,
            "unreadable_agents": unreadable,
        }

    async def run(self, agent_id: str) -> dict[str, Any]:
        """Start a pass of ``agent_id`` now, ignoring the interval; return its status.

        Raises :class:`LibrarianUnavailableError` when no pass can run for the
        Agent (see :meth:`status`), :class:`LibrarianBusyError` while a pass
        runs or the Agent or the Librarian has active or queued Runs, and the
        errors of :meth:`status`.
        """
        if self._closed:
            raise LibrarianBusyError("The Librarian is shutting down.")
        agent_created_at = await _LIBRARIAN_WORKERS.run(
            self._runtime.agents.capture_creation_identity, agent_id
        )
        agent = await self._identity_agent(agent_id)
        # An unreadable state document refuses here, before any Skill changes.
        await _LIBRARIAN_WORKERS.run(self._read_state, agent_id)
        problem, reason = await _LIBRARIAN_WORKERS.run(
            self._check_pass_subject, agent_id, agent, agent_created_at
        )
        # Shutdown can finish while admission waits for the blocking checks.
        if self._closed:
            raise LibrarianBusyError("The Librarian is shutting down.")
        if reason is not None:
            raise LibrarianUnavailableError(_unavailable_message(agent_id, reason, problem))
        if self._undo_tasks:
            raise LibrarianBusyError("A Librarian pass is being undone. Wait for it to finish.")
        if agent_id in self._active:
            raise LibrarianBusyError(f"A Librarian pass of Agent {agent_id} is already running.")
        if self._active:
            raise LibrarianBusyError(
                f"A Librarian pass of Agent {next(iter(self._active))} is running; passes run "
                "one at a time, so start this one when it has finished."
            )
        if self._agent_active(agent_id):
            raise LibrarianBusyError(
                f"Agent {agent_id} has an active or queued Run; run the Librarian when it is idle."
            )
        if self._librarian_active():
            raise LibrarianBusyError(
                "The Librarian has an active or queued Run; start the pass when it is idle."
            )
        active = self._begin(agent_id, "manual", agent, agent_created_at=agent_created_at)
        active.task = asyncio.get_running_loop().create_task(
            self._guarded_pass(agent_id, active), name=f"librarian-pass:{agent_id}"
        )
        return await self._status_after_change(agent_id, "The Librarian pass started.")

    async def _status_after_change(self, agent_id: str, outcome: str) -> dict[str, Any]:
        """An unavailable report must not imply the operator can repeat the mutation."""
        try:
            return await self.status(agent_id)
        except LibrarianStateError as error:
            raise LibrarianStateError(f"{outcome} {error}") from error

    async def undo(
        self,
        agent_id: str,
        started_at: str | None = None,
        *,
        pass_id: str | None = None,
        actor: str = "rpc",
    ) -> dict[str, Any]:
        """Undo one retained pass, including aging and every shared Skill owner."""
        if (pass_id is None) == (started_at is None):
            raise LibrarianUnavailableError("Specify either a pass id or its exact start time.")
        if self._closed:
            raise LibrarianBusyError("The Librarian is shutting down.")
        agent = await self._identity_agent(agent_id)
        if self._closed:
            raise LibrarianBusyError("The Librarian is shutting down.")

        async def undo_and_publish() -> dict[str, Any]:
            try:
                owners = await _LIBRARIAN_WORKERS.run(
                    self._undo_pass,
                    agent_id,
                    started_at,
                    pass_id,
                    agent.created_at,
                    Path(agent.workspace),
                    actor,
                )
            except LearningUndoFailedError:
                # A failed compensation can leave changes in any participating home.
                homes, _ = await _LIBRARIAN_WORKERS.run(self._recorded_homes, agent_id)
                for owner in homes:
                    self._skills_changed(owner)
                self._announce()
                raise
            for owner in owners:
                self._skills_changed(owner)
            self._announce()
            return await self._status_after_change(agent_id, "The Librarian pass was undone.")

        task = asyncio.create_task(undo_and_publish(), name=f"librarian-undo:{agent_id}")
        self._undo_tasks.add(task)
        task.add_done_callback(self._undo_tasks.discard)
        return await settle_before_cancelling(task)

    def _pass_to_undo(
        self, agent_id: str, started_at: str | None, pass_id: str | None, agent_created_at: str
    ) -> LibrarianPass:
        """Resolve the exact pass while the caller holds the Agent lifecycle guard."""
        self._require_original_agent(agent_id, agent_created_at)
        if agent_id in self._active:
            raise LibrarianBusyError("The Librarian pass is still running. Undo it after it ends.")
        record = next(
            (
                item
                for item in self._read_state(agent_id).settled().passes
                if (
                    item.pass_id == pass_id
                    if pass_id is not None
                    else item.started_at == started_at
                )
            ),
            None,
        )
        if record is None:
            raise LibrarianUnavailableError(
                "The Librarian pass is no longer in its history. Refresh the pass list."
            )
        if pass_id is None and record.ambiguous_start:
            action = (
                "Refresh the pass list and select the pass by pass_id."
                if record.pass_id
                else "Review its individual Skill revisions instead."
            )
            raise LibrarianUnavailableError(
                f"The start time does not identify one pass safely. {action}"
            )
        return record

    def _undo_pass(
        self,
        agent_id: str,
        started_at: str | None,
        pass_id: str | None,
        agent_created_at: str,
        workspace: Path,
        actor: str,
    ) -> set[str]:
        with self._runtime.agents.lifecycle_guard():
            record = self._pass_to_undo(agent_id, started_at, pass_id, agent_created_at)
        owners: set[str] = set()

        def validate() -> None:
            # Learning owns the lock order: undo lock, Agent guard, Project guard,
            # authoring lock. Recheck the snapshot there, never invert that order.
            if self._pass_to_undo(agent_id, started_at, pass_id, agent_created_at) != record:
                raise LibrarianUnavailableError(
                    "The Librarian pass changed. Refresh the pass list before undoing it."
                )
            # The same snapshot that determines whether the whole pass is
            # available must also identify the owners to refresh after undo.
            reports, changes = self._status_passes(agent_id, (record,))
            if reports[0].get("history_incomplete"):
                raise LibrarianStateError(
                    "Nothing was undone because the Skill history for this pass is incomplete. "
                    "Restore the missing history or Skill owner and try again."
                )
            owners.update(owner for owner, _revision in changes)

        result = self._learning.undo(
            agent_id,
            record.run_id or f"librarian-pass:{agent_id}:{record.pass_id or record.started_at}",
            workspace=workspace,
            actor=actor,
            skill_revisions={agent_id: record.archived_revisions},
            validate=validate,
        )
        return owners if result.skills_changed else set()

    # -- schedule ----------------------------------------------------------------

    async def _run(self) -> None:
        delay = FIRST_CHECK_DELAY_SECONDS
        try:
            while not self._closed:
                await _wait(delay)
                delay = CHECK_INTERVAL_SECONDS
                try:
                    await self._check()
                except Exception:
                    _LOGGER.warning(
                        "Librarian check failed; the next check retries it", exc_info=True
                    )
        except asyncio.CancelledError:
            return

    async def _check(self) -> None:
        """Run one pass for each due, idle and eligible Identity Agent, one at a time.

        One Agent whose check fails is skipped; the others are still checked.
        """
        settings = await _LIBRARIAN_WORKERS.run(self._runtime.storage.load_librarian_settings)
        if not settings["enabled"]:
            return
        if await _LIBRARIAN_WORKERS.run(self._runtime.agents.librarian_problem) is not None:
            return
        # The roster: the user's Agents, never the Librarian itself.
        agent_ids = await _LIBRARIAN_WORKERS.run(
            lambda: [agent.id for agent in self._runtime.agents.list()]
        )
        # Skill use is read once per check, and again after a consolidation Run,
        # during which the other Agents can use Skills for minutes.
        usage: Sequence[SkillActivationUse] | None = None
        for agent_id in agent_ids:
            if self._closed:
                return
            try:
                usage = await self._check_agent(agent_id, settings, usage)
            except Exception:
                _LOGGER.warning(
                    "Librarian check skipped an Agent (agent=%s)", agent_id, exc_info=True
                )

    async def _check_agent(
        self,
        agent_id: str,
        settings: Mapping[str, Any],
        usage: Sequence[SkillActivationUse] | None,
    ) -> Sequence[SkillActivationUse] | None:
        """Run the pass of ``agent_id`` when it is due, idle and eligible.

        ``usage`` is the Skill use read earlier in this check, if any. Returns the
        Skill use the next Agent's pass can reuse, ``None`` when it is stale.
        """
        if agent_id in self._active:
            return usage
        pass_generation = self._pass_generations.get(agent_id, 0)
        try:
            state = await _LIBRARIAN_WORKERS.run(self._read_state, agent_id)
        except LibrarianStateError as error:
            _LOGGER.warning("Librarian skipped an Agent (agent=%s): %s", agent_id, error)
            return usage
        if self._pass_generations.get(agent_id, 0) != pass_generation:
            return usage
        state = state.settled()
        if state.last_pass is None and state.first_seen_at is None:
            # The first pass comes one interval after the Agent was first seen.
            await _LIBRARIAN_WORKERS.run(self._remember_first_seen, agent_id)
            return usage
        due = _next_due(state, settings["interval_days"])
        if due is not None and parse_timestamp(due) > self._clock():
            return usage
        agent_created_at = await _LIBRARIAN_WORKERS.run(
            self._capture_due_agent, agent_id, settings["interval_days"]
        )
        if agent_created_at is None:
            return usage
        try:
            agent = await self._runtime.agent_resolver.resolve_agent_async(None, agent_id)
        except Exception:
            # A removed or broken Agent is skipped; the next check sees it again.
            return usage
        _problem, blocked = await _LIBRARIAN_WORKERS.run(
            self._check_pass_subject, agent_id, agent, agent_created_at
        )
        if blocked is not None or self._busy(agent_id):
            return usage
        if usage is None:
            usage = await self._skill_usage()
        # Checked again after the last await, so no Run or manual pass starts in between.
        if (
            self._closed
            or self._pass_generations.get(agent_id, 0) != pass_generation
            or self._busy(agent_id)
        ):
            return usage
        active = self._begin(agent_id, "schedule", agent, agent_created_at=agent_created_at)
        active.usage = usage
        await self._guarded_pass(agent_id, active)
        return usage if active.run_id is None else None

    async def wait_for_pass(self, agent_id: str) -> None:
        """Wait for an existing pass without cancelling its work with the waiter."""
        active = self._active.get(agent_id)
        if active is not None:
            await active.finished.wait()

    def _busy(self, agent_id: str) -> bool:
        """Whether a pass runs, or the Agent or the Librarian has an active or queued Run."""
        return (
            bool(self._active or self._undo_tasks)
            or self._agent_active(agent_id)
            or self._librarian_active()
        )

    def _agent_active(self, agent_id: str) -> bool:
        """Whether the Agent has an active or queued Run, or a review is starting.

        Only Runs without a Project count: a Project Run executes a Config Agent,
        which never loads an Identity Agent's own Skills nor changes them.
        """
        return self._runtime.chat_run_manager.has_activity_for_agent(
            agent_id, project_id=None
        ) or self._reviewing(agent_id)

    def _librarian_active(self) -> bool:
        """Whether the Librarian has an active or queued Run, a pass's or the user's."""
        return self._runtime.chat_run_manager.has_activity_for_agent(
            LIBRARIAN_AGENT_ID, project_id=None
        )

    async def _identity_agent(self, agent_id: str) -> Any:
        """Resolve ``agent_id`` as an Identity Agent of the user, never a Config Agent,
        a Sub-Agent or the Librarian."""
        if not await _LIBRARIAN_WORKERS.run(self._runtime.agents.exists, agent_id):
            raise AgentNotFoundError(f"Agent not found: {agent_id}")
        agent = await self._runtime.agent_resolver.resolve_agent_async(None, agent_id)
        if is_librarian(agent):
            raise LibrarianUnavailableError(
                "The Librarian maintains the Skills of other Agents and gets no pass itself."
            )
        if is_builtin_agent(agent):
            raise AgentNotFoundError(f"Agent not found: {agent_id}")
        return agent

    def _check_pass_subject(
        self, agent_id: str, agent: Any, agent_created_at: str
    ) -> tuple[LibrarianProblem | None, UnscheduledReason | None]:
        """Check the same durable Agent whose data the pass would curate."""
        with self._runtime.agents.lifecycle_guard():
            self._require_original_agent(agent_id, agent_created_at)
            if agent.created_at != agent_created_at:
                raise AgentNotFoundError(f"Agent not found: {agent_id}")
            return self._blocked(agent_id, agent)

    def _begin(
        self, agent_id: str, trigger: PassTrigger, agent: Any, *, agent_created_at: str
    ) -> _ActivePass:
        active = _ActivePass(
            started_at=format_canonical_timestamp(self._clock()),
            trigger=trigger,
            agent_name=str(getattr(agent, "name", "") or agent_id),
            agent_created_at=agent_created_at,
        )
        self._pass_generations[agent_id] = self._pass_generations.get(agent_id, 0) + 1
        self._active[agent_id] = active
        self._announce()
        return active

    def _announce(self) -> None:
        """Tell observers that a pass started or ended."""
        try:
            self._status_changed()
        except Exception:
            _LOGGER.warning("Librarian status callback failed", exc_info=True)

    async def _guarded_pass(self, agent_id: str, active: _ActivePass) -> None:
        try:
            await self._pass(agent_id, active)
        except asyncio.CancelledError:
            # The running record written so far reports the pass as interrupted.
            raise
        except Exception as error:
            _LOGGER.warning("Librarian pass failed (agent=%s)", agent_id, exc_info=True)
            await self._record_failure(agent_id, active, str(error) or type(error).__name__)
        finally:
            if self._active.get(agent_id) is active:
                del self._active[agent_id]
                self._announce()
            active.finished.set()

    # -- one pass ----------------------------------------------------------------

    async def _pass(self, agent_id: str, active: _ActivePass) -> None:
        # A running record that an interrupted pass left behind becomes the last pass.
        active.base = (await _LIBRARIAN_WORKERS.run(self._read_state, agent_id)).settled()
        await self._write_progress(agent_id, active)
        settings = await _LIBRARIAN_WORKERS.run(self._runtime.storage.load_librarian_settings)
        if active.usage is None:
            active.usage = await self._skill_usage()
        cutoff = self._clock() - timedelta(days=settings["archive_after_days"])
        # An Automation can bind a Skill during the usage read. Keep its triggers
        # stable through the archives, even if shutdown cancels this pass.
        async with self._runtime.automation_references.lock:
            receivers = await _LIBRARIAN_WORKERS.run(self._shared_skill_receivers, agent_id)
            scheduled = {
                target: self._triggered_skill_names(target)
                for target in {agent_id}.union(*receivers.values())
            }
            library = await settle_before_cancelling(
                self._age_and_record(agent_id, active, active.usage, receivers, scheduled, cutoff)
            )
        fingerprint = active.base.consolidation_fingerprint
        error = None
        if not settings["consolidate"]:
            active.consolidation = "disabled"
        elif len(library.candidates) < 2:
            active.consolidation = "too_few"
        elif fingerprint is not None and fingerprint in (
            library.fingerprint,
            library.aging_source_fingerprint,
        ):
            active.consolidation = "unchanged"
            fingerprint = library.fingerprint
        else:
            error = await self._consolidate(agent_id, library, active)
            if active.consolidation == "ran":
                fingerprint = await _LIBRARIAN_WORKERS.run(
                    _fingerprint_now,
                    self,
                    agent_id,
                    library.latest_revision,
                    active.run_id,
                    agent_created_at=active.agent_created_at,
                )
        finished = await self._finish(agent_id, active, "completed", fingerprint, error)
        _LOGGER.info(
            "Librarian pass completed (agent=%s trigger=%s archived=%d candidates=%d "
            "consolidation=%s created=%d changed=%d merged=%d)",
            agent_id,
            active.trigger,
            finished.archived,
            finished.candidates,
            finished.consolidation,
            finished.created,
            finished.changed,
            finished.merged,
        )

    async def _age_and_record(
        self,
        agent_id: str,
        active: _ActivePass,
        usage: Sequence[SkillActivationUse],
        receivers: Mapping[str, frozenset[str]],
        scheduled: Mapping[str, frozenset[str]],
        cutoff: datetime,
    ) -> _Library:
        """Keep archives, invalidation and their pass record together on shutdown."""
        # A later scan can fail after the worker has already moved packages.
        # Keep the receipts independent of its return value.
        archived: list[int | None] = []
        try:
            library = await _LIBRARIAN_WORKERS.run(
                _age_library,
                self,
                agent_id,
                usage,
                receivers,
                scheduled,
                cutoff,
                agent_created_at=active.agent_created_at,
                archived=archived,
            )
            active.candidates = len(library.candidates)
            return library
        finally:
            if archived:
                active.archived = len(archived)
                active.archived_revisions = tuple(item for item in archived if item is not None)
                self._skills_changed(agent_id)
                _LOGGER.info(
                    "Librarian archived inactive Skills (agent=%s count=%d)",
                    agent_id,
                    active.archived,
                )
                await self._write_progress(agent_id, active)

    async def _write_progress(self, agent_id: str, active: _ActivePass) -> None:
        """Record how far the pass got, as the record it has if vBot stops now."""
        assert active.base is not None
        running = active.record(format_canonical_timestamp(self._clock()), "interrupted")
        await _LIBRARIAN_WORKERS.run(
            self._write_state,
            agent_id,
            replace(active.base, running_pass=running),
            agent_created_at=active.agent_created_at,
        )

    async def _finish(
        self,
        agent_id: str,
        active: _ActivePass,
        outcome: PassOutcome,
        fingerprint: str | None,
        error: str | None,
    ) -> LibrarianPass:
        """Write the pass's final record as the last pass of the Agent's state."""
        assert active.base is not None
        counts = (
            await _LIBRARIAN_WORKERS.run(self._run_counts, agent_id, active.run_id)
            if active.run_id is not None
            else (0, 0, 0)
        )
        finished = active.record(
            format_canonical_timestamp(self._clock()), outcome, counts=counts, error=error
        )
        state = replace(active.base.recorded(finished), consolidation_fingerprint=fingerprint)
        await _LIBRARIAN_WORKERS.run(
            self._write_state, agent_id, state, agent_created_at=active.agent_created_at
        )
        return finished

    async def _record_failure(self, agent_id: str, active: _ActivePass, error: str) -> None:
        """Record a pass that an error stopped; a pass over an unreadable state records none."""
        if active.base is None:
            return
        try:
            await self._finish(
                agent_id, active, "failed", active.base.consolidation_fingerprint, error
            )
        except Exception:
            _LOGGER.warning(
                "Librarian could not record a failed pass (agent=%s)", agent_id, exc_info=True
            )

    async def _consolidate(
        self, agent_id: str, library: _Library, active: _ActivePass
    ) -> str | None:
        """Run the Librarian's consolidation Run; return why it failed, if it did.

        The Run executes in a new Session of the Librarian bound to the Agent,
        with the Librarian's own Model, Model settings and Tools. Sets the pass's
        consolidation outcome, Session and Run, and records them before awaiting
        the Run.
        """
        brief = await _LIBRARIAN_WORKERS.run(
            librarian_brief,
            self._runtime.storage,
            library.candidates,
            agent_id=agent_id,
            agent_name=active.agent_name,
        )
        title = f"Skills of {active.agent_name} · {self._clock().astimezone().date().isoformat()}"
        sessions = self._runtime.chat_sessions
        run_manager = self._runtime.chat_run_manager
        async with run_manager.prepare_admission(
            LIBRARIAN_AGENT_ID, project_id=None
        ) as preparation:
            session = await preparation.create_session(
                sessions,
                run_kind=RunKind.LIBRARIAN,
                # The Librarian maintains Skills in its own Workspace.
                working_project_id=None,
                metadata={
                    SKILL_AGENT_ID_KEY: agent_id,
                    SKILL_AGENT_CREATED_AT_KEY: active.agent_created_at,
                    SESSION_AUTO_TITLE_KEY: title,
                    SESSION_AUTO_TITLE_INITIALIZED_KEY: True,
                },
            )
            try:
                run = await self._runtime.chat_loop.start_run(
                    LIBRARIAN_AGENT_ID,
                    brief,
                    session_id=session.id,
                    expected_session_generation_id=session.generation_id,
                    internal=True,
                    run_kind=RunKind.LIBRARIAN,
                )
            except (Exception, asyncio.CancelledError) as error:
                await settle_before_cancelling(preparation.discard_created(sessions, session))
                if isinstance(error, asyncio.CancelledError):
                    raise
                _LOGGER.warning(
                    "Librarian consolidation did not start (agent=%s): %s", agent_id, error
                )
                active.consolidation = "failed"
                return str(error) or type(error).__name__
        active.session_id, active.run_id = session.id, run.id
        active.consolidation = "failed"
        try:
            try:
                await settle_before_cancelling(self._write_progress(agent_id, active))
            except OSError, JsonDocumentWriteError, AgentNotFoundError:
                # Admission already happened. Keep the reservation and try to
                # store the Run's references with the pass's terminal record.
                _LOGGER.warning("Librarian Run references could not be saved (agent=%s)", agent_id)
            # Observers can open the Session while its Run works.
            self._announce()
            await run.wait()
        except asyncio.CancelledError:
            with suppress(RunNotFoundError):
                await finish_despite_cancel(
                    run_manager.cancel(
                        run.id,
                        reason="shutdown" if self._closed else "user",
                        initiator="librarian",
                    )
                )
            raise
        except Exception as error:
            _LOGGER.warning("Librarian consolidation failed (agent=%s): %s", agent_id, error)
            return str(error) or type(error).__name__
        active.consolidation = "ran"
        return None


def _unavailable_message(
    agent_id: str, reason: UnscheduledReason, problem: LibrarianProblem | None
) -> str:
    """Why ``run`` refuses a pass of ``agent_id``, for the user."""
    if problem is not None:
        return librarian_problem_message(problem)
    if reason == "agent_disabled":
        return (
            f"The Librarian is off for Agent {agent_id} (librarian_enabled is false), "
            "so it does not curate its Skills."
        )
    return f"Agent {agent_id} has no Skills of its own, so the Librarian has nothing to curate."


async def _wait(seconds: float) -> None:
    """Sleep between checks (the schedule's test seam)."""
    await asyncio.sleep(seconds)


__all__ = [
    "CHECK_INTERVAL_SECONDS",
    "ConsolidationOutcome",
    "FIRST_CHECK_DELAY_SECONDS",
    "LIBRARIAN_OVERVIEW_PASSES",
    "LIBRARIAN_PASS_HISTORY",
    "LIBRARIAN_STATE_FILENAME",
    "LIBRARIAN_STATE_FORMAT",
    "LIBRARIAN_STATE_FORMAT_VERSION",
    "LIBRARIAN_STATE_SHAPE",
    "LibrarianBusyError",
    "LibrarianError",
    "LibrarianPass",
    "LibrarianService",
    "LibrarianState",
    "LibrarianStateError",
    "LibrarianUnavailableError",
    "PassOutcome",
    "PassTrigger",
    "UnscheduledReason",
    "librarian_candidates",
    "validate_librarian_state_file",
]

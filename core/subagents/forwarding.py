"""Deliver the answers of Sub-Agent Sessions to their Parent Sessions.

Follow Runs in linked Sub-Agent Sessions and deliver only answers whose persisted
recipient is the Parent. Steering changes future answers without redirecting old
ones or changing the durable tree.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.database import DatabaseUnavailableError
from core.runs import (
    Run,
    RunAdmissionBlockedError,
    RunKind,
    RunStatus,
)
from core.runs.run import FORWARDED_RUN_KINDS
from core.sessions import SessionAddress
from core.sessions.errors import SessionNotFoundError
from core.subagents._activity_files import SubAgentActivities
from core.subagents._answers import (
    _parent_answers,
    _run_address,
    _single_line,
    _turn_outcome,
)
from core.subagents._constants import (
    FACTS_ACTIVE_TURN,
    FACTS_NO_SIBLINGS_PENDING_TEXT,
    FACTS_PENDING_RESULT,
    FACTS_QUEUED_INPUT,
    FACTS_RUNNING_TEMPLATE,
    FACTS_SIBLINGS_PENDING_TEMPLATE,
    FORWARDED_SECTION_TEMPLATE,
    REPLY_TO_USER_NOTICE_TEMPLATE,
)
from core.subagents.links import SubAgentLink, children, read_link
from core.tools.terminal_manager import TerminalOwner
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.retry import sleep_for_retry

if TYPE_CHECKING:
    from core.runs import ChatRunManager, QueuedRunItem
    from core.runtime.interfaces import RuntimeServices
    from core.sessions import SubagentAnswerHandoff


_LOGGER = get_logger("subagents")


@dataclass(frozen=True)
class RunningEntry:
    """One piece of a Sub-Agent's work that is still running."""

    kind: str
    id: str
    label: str

    def describe(self) -> str:
        return f"{self.kind} {self.id} ({self.label})" if self.label else f"{self.kind} {self.id}"


class SubAgentForwarding:
    """Follow Runs in Sub-Agent Sessions and forward their answers to the Parent."""

    def __init__(
        self,
        runtime: RuntimeServices,
        trigger_service: Any,
        activities: SubAgentActivities,
        admission_lock: asyncio.Lock,
    ) -> None:
        self._runtime = runtime
        self._trigger_service = trigger_service
        self._activities = activities
        self._admission_lock = admission_lock
        # Followed Runs, so the tasks stay referenced and rename guards see them.
        self._followed: dict[str, tuple[Run, asyncio.Task[None]]] = {}
        # Runs whose Parent stopped them itself; their outcome is in its Tool result.
        self._silenced: set[str] = set()
        self._recovery: asyncio.Task[None] | None = None
        self._scanning_live: set[str] | None = None
        self._awaiting_receipt: set[str] = set()
        self._notifications: set[asyncio.Task[None]] = set()
        self._forwarding_callbacks: list[Callable[[SessionAddress], None]] = []
        self._fact_errors = LoggedConditions()
        self._closed = False

    def install(self, run_manager: ChatRunManager) -> None:
        """Start following Runs as *run_manager* starts them."""
        run_manager.add_run_started_callback(self._on_run_started)

    def silence(self, run_id: str) -> bool:
        """Do not forward the outcome of a Run its Parent stopped itself."""
        followed = self._followed.get(run_id)
        if followed is None or followed[1].done() or run_id in self._silenced:
            return False
        self._silenced.add(run_id)
        self.notify_changed(_run_address(followed[0]))
        return True

    def followed_runs(self) -> list[Run]:
        """Return the Runs currently followed for forwarding."""
        return [run for run, _task in self._followed.values()]

    def pending(self, address: SessionAddress, *, generation_id: str | None = None) -> bool:
        """Whether the Session has followed work not yet handed to delivery."""
        return any(
            generation_id is None or run.session_generation_id in (None, generation_id)
            for run in self._pending_runs(address)
        )

    def pending_in(self, links: Sequence[SubAgentLink]) -> list[tuple[Run, SubAgentLink]]:
        """Match outstanding answers to the live generations in a tree snapshot."""
        by_address = {link.session: link for link in links}
        return [
            (run, link)
            for run_id, (run, task) in self._followed.items()
            if run_id not in self._silenced
            and not task.done()
            and (link := by_address.get(_run_address(run))) is not None
            and run.session_generation_id in (None, link.generation_id)
        ]

    def _pending_runs(self, address: SessionAddress) -> list[Run]:
        return [
            run
            for run_id, (run, task) in self._followed.items()
            if run_id not in self._silenced and not task.done() and _run_address(run) == address
        ]

    async def parent_answer_pending(self, address: SessionAddress) -> bool:
        """Read the actual Parent-directed answers of still-followed Runs.

        The current reply target governs future output, but cannot redirect a
        complete answer committed before user steering. Terminal work uses the
        very same selection as delivery, including failures without an answer.
        """
        for run in self._pending_runs(address):
            try:
                if run.status != RunStatus.RUNNING:
                    directed = await _turn_outcome(self._runtime, run) is not None
                else:
                    session = await self._runtime.chat_sessions.get_async(address)
                    if run.session_generation_id not in (None, session.generation_id):
                        continue
                    messages = await session.load_run_messages_async(run.id)
                    directed = bool(_parent_answers(messages))
            except SessionNotFoundError:
                continue
            if directed and run in self._pending_runs(address):
                return True
        return False

    def add_forwarding_changed_callback(
        self, callback: Callable[[SessionAddress], None]
    ) -> Callable[[], None]:
        """Observe changes to which Parent answers remain pending for a Session."""
        self._forwarding_callbacks.append(callback)

        def remove() -> None:
            if callback in self._forwarding_callbacks:
                self._forwarding_callbacks.remove(callback)

        return remove

    def reply_to_user(
        self, address: SessionAddress, message_id: str, generation_id: str | None
    ) -> None:
        """Tell the Parent when a user input redirects the Sub-Agent's answers."""
        if self._closed:
            return
        task = asyncio.create_task(self._notify_user_reply(address, message_id, generation_id))
        self._notifications.add(task)
        task.add_done_callback(self._notifications.discard)
        task.add_done_callback(_log_task_failure)

    def _on_run_started(self, run: Run) -> None:
        if self._closed or run.run_kind.value not in FORWARDED_RUN_KINDS:
            return
        if self._scanning_live is not None:
            self._scanning_live.add(run.id)
        self._watch(run)

    def start_recovery(self) -> None:
        if not self._closed and self._recovery is None:
            self._recovery = asyncio.create_task(self._recover(), name="subagent-answer-recovery")
            self._recovery.add_done_callback(_log_task_failure)

    async def _recover(self) -> None:
        sessions = self._runtime.chat_sessions
        # Runs already handed to the coordinator and any that start during the
        # worker read belong to this process, even if acknowledged before it returns.
        live = self._scanning_live = set(self._followed) | self._awaiting_receipt
        attempt = 0
        try:
            while True:
                try:
                    pending = await sessions.run_async(sessions.pending_subagent_answers)
                    break
                except DatabaseUnavailableError, OSError:
                    await sleep_for_retry(min(attempt, 6))
                    attempt += 1
        finally:
            self._scanning_live = None
        for handoff in pending:
            if handoff.run_id in live:
                continue
            if handoff.run_kind not in FORWARDED_RUN_KINDS:
                _LOGGER.warning(
                    "Skipping unsupported Sub-Agent answer handoff (run=%s)", handoff.run_id
                )
                continue
            # Reuse the same recipient and history projection as a live completion.
            try:
                status = RunStatus(handoff.status)
            except ValueError:
                status = RunStatus.COMPLETED
            run = Run.from_completed_history(
                handoff.child,
                run_id=handoff.run_id,
                run_kind=RunKind(handoff.run_kind),
                generation_id=handoff.generation_id,
                status=status,
                completion_reason=handoff.completion_reason,
            )
            self._watch(run, recovered=handoff)

    async def close(self) -> None:
        self._closed = True
        tasks = [task for _, task in self._followed.values()]
        tasks.extend(self._notifications)
        if self._recovery is not None:
            tasks.append(self._recovery)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _watch(self, run: Run, *, recovered: SubagentAnswerHandoff | None = None) -> None:
        task = asyncio.create_task(
            self._follow(run, recovered=recovered),
            name=f"subagent-forwarding:{run.id}",
        )
        self._followed[run.id] = (run, task)
        task.add_done_callback(lambda done: self._finish_following(run.id, done))

    def _finish_following(self, run_id: str, task: asyncio.Task[None]) -> None:
        followed = self._followed.pop(run_id, None)
        self._silenced.discard(run_id)
        _log_task_failure(task)
        if followed is None:
            return
        self.notify_changed(_run_address(followed[0]))

    def notify_changed(self, address: SessionAddress) -> None:
        for callback in list(self._forwarding_callbacks):
            try:
                callback(address)
            except Exception, asyncio.CancelledError:
                _LOGGER.warning("A Sub-Agent forwarding callback failed", exc_info=True)

    async def _follow(self, run: Run, *, recovered: SubagentAnswerHandoff | None = None) -> None:
        if run.retry_of is not None or run.auto_resume_of is not None:
            # The retry caller observes a rejected admission. It creates no
            # new outcome for the Parent and must leave the original handoff.
            try:
                await run.wait_admitted()
            except Exception:
                return
        sessions = self._runtime.chat_sessions
        address = _run_address(run)
        link = await self._read_link(address)
        if link is None or run.session_generation_id not in (None, link.generation_id):
            return
        generation_id = link.generation_id
        if recovered is not None and recovered.parent_generation_id != link.parent_generation_id:
            return
        activity = (
            await self._activities.ensure(
                address,
                generation_id,
                parent=link.parent,
                parent_generation_id=link.parent_generation_id,
            )
            if recovered is None
            else None
        )
        if activity is not None:
            self._activities.follow(activity, run)
        try:
            result = await _read_for_forwarding(
                address,
                "answer history",
                lambda: _turn_outcome(
                    self._runtime,
                    run,
                    generation_id=generation_id,
                    answers_only=recovered is not None and recovered.resumed,
                ),
            )
        except SessionNotFoundError:
            return
        if result is None:
            # A silent answer or a switch of recipient can settle without a Parent note.
            if generation_id and run.execution_owner is None and run.status != RunStatus.RUNNING:
                await _read_for_forwarding(
                    address,
                    "retire silent answer",
                    lambda: sessions.run_async(
                        sessions.discard_subagent_answer, generation_id, run.id
                    ),
                )
            return
        outcome, continuation, answer, answer_ids = result
        if run.id in self._silenced:
            return
        siblings: list[SubAgentLink] = []
        with self._optional_fact(address, "siblings"):
            siblings = await self._answering_siblings(link)
        child_links: list[SubAgentLink] = []
        with self._optional_fact(address, "children"):
            child_links = await sessions.run_async(children, sessions, address, strict=True)
        # Reading the activity facts can outlast a Session replacement. Keep
        # the checked link stable through submission, but retry only the reads.
        async with AsyncExitStack() as locks:
            current = await _read_for_forwarding(
                address,
                "metadata",
                lambda: locks.enter_async_context(self._submission_link(address, run.id)),
            )
            if (
                current is None
                or current.generation_id != generation_id
                or current.id != link.id
                or current.parent_generation_id != link.parent_generation_id
                or run.id in self._silenced
            ):
                return
            if current.parent != link.parent:
                siblings = []
            link = current
            parent = link.parent
            # A follow-up can start while we read links or wait for the lock.
            # Sample live work without yielding again before submission.
            work = sibling_work = None
            with self._optional_fact(address, "activity"):
                work = self._work_text(address, run.id, child_links)
            with self._optional_fact(address, "sibling activity"):
                sibling_work = self._siblings_text(siblings)
            body = FORWARDED_SECTION_TEMPLATE.format(
                id=link.id,
                title=link.title or link.id,
                run_id=run.id,
                outcome=outcome,
                answer=answer,
                facts="\n".join(line for line in (work, sibling_work, continuation) if line),
            ).rstrip("\n")
            delivery = self._trigger_service.submit_completion(
                parent,
                notice_id=f"subagent:{run.id}",
                origin_run_id=run.id,
                continuation_source=run.capture_continuation_source(),
                expected_session_generation_id=link.parent_generation_id,
                body=body,
                execution_owner=run.execution_owner,
                # Record recovered answers without starting an unsolicited fresh Run.
                wake=recovered is None,
            )
        self._awaiting_receipt.add(run.id)

        def settled(done: asyncio.Future[None]) -> None:
            self._awaiting_receipt.discard(run.id)
            _log_delivery(done, link, run.id)

        delivery.add_done_callback(settled)
        if activity is not None:
            activity.track_delivery(
                delivery,
                delivery_id=f"subagent:{run.id}",
                run_id=run.id,
                parent=parent,
                answer_ids=answer_ids,
            )

    @asynccontextmanager
    async def _submission_link(
        self, address: SessionAddress, run_id: str
    ) -> AsyncIterator[SubAgentLink | None]:
        """Hold off child archive and Stop all, in the same lock order as a send."""
        sessions = self._runtime.chat_sessions
        async with sessions.write_lock(address):
            link = await sessions.run_async(read_link, sessions, address, strict=True)
            if link is not None and not await sessions.run_async(sessions.exists, link.parent):
                _LOGGER.info(
                    "Sub-Agent answer dropped: its Parent Session no longer exists "
                    "(subagent=%s run=%s)",
                    link.id,
                    run_id,
                )
                link = None
            async with self._admission_lock:
                yield link

    async def _read_link(self, address: SessionAddress) -> SubAgentLink | None:
        """A missing link is terminal; unavailable metadata gets bounded retries."""
        sessions = self._runtime.chat_sessions
        return await _read_for_forwarding(
            address,
            "metadata",
            lambda: sessions.run_async(read_link, sessions, address, strict=True),
        )

    @contextmanager
    def _optional_fact(self, address: SessionAddress, source: str) -> Iterator[None]:
        """An unavailable activity snapshot cannot hold up a verified answer."""
        key = (address, source)
        try:
            yield
        except Exception:
            if self._fact_errors.started(key):
                _LOGGER.warning(
                    "Sub-Agent answer omits unavailable %s (session=%s)",
                    source,
                    address,
                    exc_info=True,
                )
        else:
            if self._fact_errors.ended(key):
                _LOGGER.info("Sub-Agent answer %s available again (session=%s)", source, address)

    def _work_text(
        self, address: SessionAddress, run_id: str, child_links: list[SubAgentLink]
    ) -> str | None:
        """Report observed work of the answering Session, never infer that it is idle."""
        manager = self._runtime.chat_run_manager
        active = manager.active_run(
            agent_id=address.agent_id, session_id=address.session_id, project_id=address.project_id
        )
        work = []
        if active is not None and active.id != run_id:
            work.append(FACTS_ACTIVE_TURN)
        if manager.list_queued(address.agent_id, address.session_id, project_id=address.project_id):
            work.append(FACTS_QUEUED_INPUT)

        entries = _live_entries(self._runtime, address, child_links)
        # Count incoming results, not this answer to the Parent. A command
        # can already have ended before its result reaches the coordinator.
        pending = self._trigger_service.pending_completion_wakes(address)
        if (commands := self._runtime.command_manager) is not None:
            running = {entry.id for entry in entries if entry.kind == "background command"}
            pending += len(set(commands.pending_wake_ids(address)) - running)
        if pending:
            work.append(FACTS_PENDING_RESULT if pending == 1 else f"{pending} pending results")
        work.extend(f"{entry.describe()} still running" for entry in entries)
        if not work:
            return None
        listed = work[0] if len(work) == 1 else f"{', '.join(work[:-1])} and {work[-1]}"
        return FACTS_RUNNING_TEMPLATE.format(entries=listed)

    async def _answering_siblings(self, link: SubAgentLink) -> list[SubAgentLink]:
        """Include redirected siblings only for already committed Parent answers."""
        sessions = self._runtime.chat_sessions
        links = await sessions.run_async(children, sessions, link.parent, strict=True)
        forwarding = {child.session for _, child in self.pending_in(links)}
        return [
            sibling
            for sibling in links
            if sibling.id != link.id
            and (
                sibling.reply_target == "parent"
                or (
                    sibling.session in forwarding
                    and await self.parent_answer_pending(sibling.session)
                )
            )
        ]

    def _siblings_text(self, siblings: list[SubAgentLink]) -> str | None:
        """Sample live work at submission so concurrent answers cannot promise each other."""
        if not siblings:
            return None
        forwarding = {child.session for _, child in self.pending_in(siblings)}
        pending = [
            f"{sibling.id} ({_single_line(sibling.title)})" if sibling.title else sibling.id
            for sibling in siblings
            if sibling.session in forwarding
            or (sibling.reply_target == "parent" and is_working(self._runtime, sibling))
        ]
        if not pending:
            return FACTS_NO_SIBLINGS_PENDING_TEXT
        return FACTS_SIBLINGS_PENDING_TEMPLATE.format(entries="; ".join(pending))

    async def _notify_user_reply(
        self, address: SessionAddress, message_id: str, generation_id: str | None
    ) -> None:
        sessions = self._runtime.chat_sessions
        link = await self._read_link(address)
        if (
            link is None
            or generation_id not in (None, link.generation_id)
            or link.reply_target != "user"
        ):
            return
        if not await _read_for_forwarding(
            address, "Parent", lambda: sessions.run_async(sessions.exists, link.parent)
        ):
            return

        # Parent input and message_parent restore the reply target under this
        # lock. Submit only if their switch has not already committed.
        async def check_and_notify() -> None:
            async with sessions.write_lock(address):
                current = await sessions.run_async(read_link, sessions, address, strict=True)
                if (
                    current is None
                    or current.generation_id != link.generation_id
                    or current.id != link.id
                    or current.parent != link.parent
                    or current.reply_target != "user"
                ):
                    return
                try:
                    delivery = self._trigger_service.submit_completion(
                        current.parent,
                        notice_id=f"subagent-user-reply:{message_id}",
                        origin_run_id=f"subagent-user-reply:{message_id}",
                        expected_session_generation_id=current.parent_generation_id,
                        body=REPLY_TO_USER_NOTICE_TEMPLATE.format(
                            id=current.id, title=current.title or current.id
                        ),
                        wake=False,
                    )
                except Exception:
                    # Only repeat reads. Delivery owns a submitted notice.
                    _LOGGER.warning(
                        "Sub-Agent reply target notice failed (session=%s)", address, exc_info=True
                    )
                    return
                delivery.add_done_callback(lambda done: _log_delivery(done, current, None))

        await _read_for_forwarding(address, "reply target", check_and_notify)


async def _read_for_forwarding[T](
    address: SessionAddress,
    source: str,
    read: Callable[[], Awaitable[T]],
) -> T:
    """Retry a failed read without treating unavailable history as an absent answer."""
    attempt = 0
    while True:
        try:
            result = await read()
        except SessionNotFoundError:
            raise
        except Exception as error:
            if attempt >= 2 and not isinstance(error, (DatabaseUnavailableError, OSError)):
                # Programming errors are not transient storage outages.
                raise
            _LOGGER.log(
                logging.WARNING if attempt == 0 else logging.DEBUG,
                "Sub-Agent forwarding read unavailable (agent=%s session=%s source=%s attempt=%d)",
                address.agent_id,
                address.session_id,
                source,
                attempt + 1,
                exc_info=True,
            )
            await sleep_for_retry(min(attempt, 6))
            attempt += 1
        else:
            if attempt:
                _LOGGER.info(
                    "Sub-Agent forwarding read recovered (agent=%s session=%s source=%s)",
                    address.agent_id,
                    address.session_id,
                    source,
                )
            return result


async def running_entries(runtime: RuntimeServices, address: SessionAddress) -> list[RunningEntry]:
    """Return what of the Sub-Agent at *address* is still running, as of now.

    Its unfinished background commands, attached terminals, and its own
    Sub-Agents that are working (a Run or queued input).
    """
    sessions = runtime.chat_sessions
    links = await sessions.run_async(children, sessions, address)
    return _live_entries(runtime, address, links)


def _live_entries(
    runtime: RuntimeServices, address: SessionAddress, links: list[SubAgentLink]
) -> list[RunningEntry]:
    entries: list[RunningEntry] = []
    command_manager = runtime.command_manager
    if command_manager is not None:
        for report in command_manager.commands([address]):
            if not report.finished:
                entries.append(RunningEntry("background command", report.command_id, report.label))
    owner = TerminalOwner(
        project_id=address.project_id, agent_id=address.agent_id, session_id=address.session_id
    )
    terminal_manager = runtime.terminal_manager
    if terminal_manager is not None:
        for info in terminal_manager.list_terminals():
            if info.attachment != owner or info.finished_at is not None:
                continue
            command = " ".join((info.command, *info.arguments)).strip()
            label = f"{info.call_name}, {command}" if info.call_name else command
            entries.append(RunningEntry("terminal", info.terminal_id, _single_line(label)))
    for link in links:
        if is_working(runtime, link):
            entries.append(RunningEntry("Sub-Agent", link.id, _single_line(link.title)))
    return entries


def current_work(
    runtime: RuntimeServices, link: SubAgentLink
) -> tuple[Run | None, list[QueuedRunItem]]:
    """Select the active Run or waiting input for this snapshot of the child."""
    address = link.session
    manager = runtime.chat_run_manager
    run = manager.active_run(
        agent_id=address.agent_id, session_id=address.session_id, project_id=address.project_id
    )
    # Admission may omit its generation, but a known replacement never belongs
    # to this tree even if the Session address and public id were both reused.
    if run is not None and run.session_generation_id in (None, link.generation_id):
        return run, []
    queue = manager.list_queued(address.agent_id, address.session_id, project_id=address.project_id)
    return None, [
        item
        for item in queue
        if item.admission.expected_session_generation_id in (None, link.generation_id)
    ]


def is_working(runtime: RuntimeServices, link: SubAgentLink) -> bool:
    """Return whether the linked Session has an active Run or queued input."""
    run, queue = current_work(runtime, link)
    return run is not None or bool(queue)


def _log_delivery(delivery: asyncio.Future[None], link: SubAgentLink, run_id: str | None) -> None:
    if delivery.cancelled():
        return
    error = delivery.exception()
    if error is None:
        return
    if isinstance(error, RunAdmissionBlockedError):
        # The execution owner closed (for example its temporary group): an
        # expected end of its lifecycle, not a delivery fault.
        _LOGGER.debug(
            "Sub-Agent delivery dropped for a closed execution owner (subagent=%s run=%s)",
            link.id,
            run_id,
        )
        return
    _LOGGER.error(
        "Sub-Agent delivery to the Parent failed (subagent=%s run=%s): %s",
        link.id,
        run_id,
        error,
        exc_info=(type(error), error, error.__traceback__),
    )


def _log_task_failure(task: asyncio.Future[Any]) -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        _LOGGER.error(
            "Sub-Agent forwarding failed: %s",
            error,
            exc_info=(type(error), error, error.__traceback__),
        )


__all__ = [
    "RunningEntry",
    "SubAgentActivities",
    "SubAgentForwarding",
    "is_working",
    "running_entries",
]

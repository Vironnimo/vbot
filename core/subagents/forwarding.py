"""Deliver the answers of Sub-Agent Sessions to their Parent Sessions.

Follow Runs in linked Sub-Agent Sessions and deliver only answers whose persisted
recipient is the Parent. Steering changes future answers without redirecting old
ones or changing the durable tree.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from core.database import DatabaseUnavailableError
from core.runs import (
    Run,
    RunAdmissionBlockedError,
    RunInterruptedError,
    RunKind,
    RunStatus,
    is_silent_answer,
)
from core.runs.run import FORWARDED_RUN_KINDS
from core.sessions import SessionAddress
from core.sessions.errors import SessionNotFoundError
from core.storage.temp_files import artifact_owner
from core.subagents._constants import (
    FACTS_ACTIVE_TURN,
    FACTS_NO_SIBLINGS_PENDING_TEXT,
    FACTS_PENDING_RESULT,
    FACTS_QUEUED_INPUT,
    FACTS_RUNNING_TEMPLATE,
    FACTS_SIBLINGS_PENDING_TEMPLATE,
    FORWARDED_ANSWER_TEMPLATE,
    FORWARDED_CONTINUE_TEXT,
    FORWARDED_FAILED_TEXT,
    FORWARDED_HISTORY_KEPT_TEXT,
    FORWARDED_NO_ANSWER_TEXT,
    FORWARDED_SECTION_TEMPLATE,
    FORWARDED_USAGE_LIMIT_TEXT,
    PROCESS_RESTART_REASON,
    REPLY_TO_USER_NOTICE_TEMPLATE,
    SHUTDOWN_CANCEL_REASON,
    USER_CANCEL_REASON,
)
from core.subagents.activity import SubAgentActivity
from core.subagents.links import SubAgentLink, children, read_link
from core.tools.terminal_manager import TerminalOwner
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.paths import model_path
from core.utils.retry import sleep_for_retry
from core.utils.surrogates import without_lone_surrogates
from core.utils.workers import BoundedWorkerPool

if TYPE_CHECKING:
    from core.chat import ChatMessage
    from core.runs import ChatRunManager
    from core.runtime.interfaces import RuntimeServices
    from core.sessions import SubagentAnswerHandoff


_LOGGER = get_logger("subagents")
_ACTIVITY_CREATE_TIMEOUT_SECONDS = 1.0
_ACTIVITY_LOOKUPS = BoundedWorkerPool(name="subagent-activity-lookup", max_workers=2, daemon=True)


@dataclass(frozen=True)
class RunningEntry:
    """One piece of a Sub-Agent's work that is still running."""

    kind: str
    id: str
    label: str

    def describe(self) -> str:
        return f"{self.kind} {self.id} ({self.label})" if self.label else f"{self.kind} {self.id}"


@dataclass
class _ActivityCreation:
    task: asyncio.Task[SubAgentActivity | None]
    waiters: int = 0


class SubAgentActivities:
    """Own the activity file of each Sub-Agent Session in this process."""

    def __init__(self, runtime: RuntimeServices) -> None:
        self._runtime = runtime
        self._namespace = secrets.token_bytes(16)
        self._files: WeakValueDictionary[tuple[SessionAddress, str | None], SubAgentActivity] = (
            WeakValueDictionary()
        )
        self._watchers: set[asyncio.Task[None]] = set()
        self._allocated = False
        self._pending_gaps: OrderedDict[Path, None] = OrderedDict()
        self._creating: dict[tuple[SessionAddress, str | None], _ActivityCreation] = {}
        self._slow_writer: asyncio.Task[SubAgentActivity | None] | None = None

    def _file_path(
        self, address: SessionAddress, generation_id: str | None, parent: SessionAddress
    ) -> Path:
        # A restarted server and a replacement generation must each get a new transcript.
        child = artifact_owner(address.project_id, address.agent_id, address.session_id)
        identity = f"{child}/{generation_id or ''}".encode()
        name = hashlib.blake2b(identity, key=self._namespace, digest_size=16).hexdigest()
        owner = artifact_owner(parent.project_id, parent.agent_id, parent.session_id)
        return self._runtime.storage.temporary_files.root / "subagents" / owner / f"{name}.md"

    async def ensure(
        self, address: SessionAddress, generation_id: str | None, *, parent: SessionAddress
    ) -> SubAgentActivity | None:
        """Return the Session's activity file, creating it on first use.

        The file lies in the temporary-file folder of *parent*, which reads it.
        """
        key = (address, generation_id)
        if (activity := self._files.get(key)) is not None:
            return activity
        if self._slow_writer is not None and not self._slow_writer.done():
            return None
        creation = self._creating.get(key)
        if creation is None:
            task = asyncio.create_task(
                SubAgentActivity.create(
                    self._runtime.storage.temporary_files,
                    agent_id=address.agent_id,
                    session_id=address.session_id,
                    path=self._file_path(address, generation_id, parent),
                    pending_gaps=self._pending_gaps,
                )
            )
            creation = self._creating[key] = _ActivityCreation(task)
            task.add_done_callback(lambda _done: self._finish_creation(key, creation))
        creation.waiters += 1
        try:
            async with asyncio.timeout(_ACTIVITY_CREATE_TIMEOUT_SECONDS):
                activity = await asyncio.shield(creation.task)
            if activity is not None and key not in self._files:
                self._files[key] = activity
                self._allocated = True
                # An allocation alone can outlive the Run that requested it. Runs and
                # deliveries acquire their own leases on the same ordered writer.
                activity.release()
            return activity
        except TimeoutError:
            if self._slow_writer is None or self._slow_writer.done():
                _LOGGER.warning("Sub-Agent activity writer delayed; continuing without a file")
            self._slow_writer = creation.task
            return None
        except Exception:
            # Report the shared allocation failure once when its waiters settle.
            return None
        finally:
            creation.waiters -= 1
            self._finish_creation(key, creation)

    def _finish_creation(
        self, key: tuple[SessionAddress, str | None], creation: _ActivityCreation
    ) -> None:
        task = creation.task
        if self._slow_writer is task and task.done():
            self._slow_writer = None
            _LOGGER.info("Sub-Agent activity writer available again")
        if creation.waiters or not task.done() or self._creating.get(key) is not creation:
            return
        del self._creating[key]
        if task.cancelled():
            return
        if error := task.exception():
            _LOGGER.warning(
                "Sub-Agent activity file unavailable (session=%s)", key[0], exc_info=error
            )
        elif key not in self._files:
            # Every caller timed out or was cancelled while the writer allocated.
            activity = task.result()
            if activity is not None:
                activity.release()

    async def paths(self, links: list[SubAgentLink]) -> dict[SessionAddress, str]:
        """Return only transcripts still on disk after temporary-file cleanup."""

        def retained() -> dict[SessionAddress, str]:
            found = {}
            for link in links:
                path = self._file_path(link.session, link.generation_id, link.parent)
                if path.is_file(follow_symlinks=False):
                    found[link.session] = model_path(path.parent.resolve() / path.name)
            return found

        if not self._allocated or not links:
            return {}
        try:
            async with asyncio.timeout(_ACTIVITY_CREATE_TIMEOUT_SECONDS):
                lookup = await _ACTIVITY_LOOKUPS.submit_guarded(None, retained)
                return await asyncio.shield(lookup)
        except TimeoutError:
            return {}

    def follow(self, activity: SubAgentActivity, run: Run) -> None:
        task = activity.follow(run)
        self._watchers.add(task)
        task.add_done_callback(self._watchers.discard)

    async def drain(self) -> None:
        """Wait until every activity file's text so far is on disk."""
        await asyncio.gather(*(activity.drain() for activity in list(self._files.values())))
        await SubAgentActivity.drain_writer()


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

    def pending(self, address: SessionAddress) -> bool:
        """Whether the Session has followed work not yet handed to delivery."""
        return bool(self._pending_runs(address))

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
                    if run.expected_session_generation_id not in (None, session.generation_id):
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
        if link is None or run.expected_session_generation_id not in (None, link.generation_id):
            return
        generation_id = link.generation_id
        if recovered is not None and recovered.parent_generation_id != link.parent_generation_id:
            return
        activity = (
            await self._activities.ensure(address, generation_id, parent=link.parent)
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
        current = await self._read_link(address)
        if (
            current is None
            or current.generation_id != generation_id
            or current.id != link.id
            or run.id in self._silenced
        ):
            return
        link = current
        if not await _read_for_forwarding(
            address, "Parent", lambda: sessions.run_async(sessions.exists, link.parent)
        ):
            _LOGGER.info(
                "Sub-Agent answer dropped: its Parent Session no longer exists "
                "(subagent=%s run=%s)",
                link.id,
                run.id,
            )
            return
        siblings: list[SubAgentLink] = []
        with self._optional_fact(address, "siblings"):
            siblings = await self._answering_siblings(link)
        child_links: list[SubAgentLink] = []
        with self._optional_fact(address, "children"):
            child_links = await sessions.run_async(children, sessions, address, strict=True)
        parent = link.parent
        # A tree stop decides whether to silence this answer after withdrawing
        # queued inputs. If withdrawal fails, the running child still owes it.
        async with self._admission_lock:
            if run.id in self._silenced:
                return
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

    def _forwarding_sessions(self) -> set[SessionAddress]:
        return {
            _run_address(run)
            for run_id, (run, task) in self._followed.items()
            if run_id not in self._silenced and not task.done()
        }

    async def _answering_siblings(self, link: SubAgentLink) -> list[SubAgentLink]:
        """Include redirected siblings only for already committed Parent answers."""
        sessions = self._runtime.chat_sessions
        links = await sessions.run_async(children, sessions, link.parent, strict=True)
        forwarding = self._forwarding_sessions()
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
        forwarding = self._forwarding_sessions()
        pending = [
            f"{sibling.id} ({_single_line(sibling.title)})" if sibling.title else sibling.id
            for sibling in siblings
            if sibling.session in forwarding
            or (sibling.reply_target == "parent" and is_working(self._runtime, sibling.session))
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
        if is_working(runtime, link.session):
            entries.append(RunningEntry("Sub-Agent", link.id, _single_line(link.title)))
    return entries


def is_working(runtime: RuntimeServices, address: SessionAddress) -> bool:
    """Return whether the Session has an active Run or queued input."""
    manager = runtime.chat_run_manager
    return manager.active_run(
        agent_id=address.agent_id, session_id=address.session_id, project_id=address.project_id
    ) is not None or bool(
        manager.list_queued(address.agent_id, address.session_id, project_id=address.project_id)
    )


async def _turn_outcome(
    runtime: RuntimeServices,
    run: Run,
    *,
    generation_id: str | None = None,
    answers_only: bool = False,
) -> tuple[str, str | None, str, tuple[str, ...]] | None:
    """Return the Run's outcome, how to continue, and every complete answer in persistence order.

    Steering can continue a Run after a complete answer. Its return value is
    only the last answer, so the Session is the source for the whole report.
    A stopped or failed Run also retains its latest partial text. Silent
    answers are left out; None when nothing is directed to the Parent.
    """
    # Recovered Runs keep their terminal status but not a live exception.
    # A missing error object must never turn a failed handoff into success.
    await run.wait_settled()
    result = run.result
    outcome = "completed"
    continuation: str | None = FORWARDED_CONTINUE_TEXT
    if run.status == RunStatus.CANCELLED:
        if run.cancel_reason == USER_CANCEL_REASON:
            outcome = "was cancelled by the user"
            continuation = FORWARDED_HISTORY_KEPT_TEXT
        elif run.cancel_reason in {SHUTDOWN_CANCEL_REASON, "update"}:
            outcome = "stopped before it was complete because vBot shut down"
        else:
            outcome = "was cancelled"
    elif run.status == RunStatus.INTERRUPTED:
        if isinstance(run.error, RunInterruptedError) and run.error.cause == PROCESS_RESTART_REASON:
            outcome = "stopped before it was complete because vBot restarted"
        else:
            outcome = "was interrupted"
            failure = run.error.underlying() if isinstance(run.error, RunInterruptedError) else None
            if failure is not None:
                # vBot already repeated the request until its recovery gave up.
                outcome = _with_reason(outcome, failure)
                continuation = FORWARDED_FAILED_TEXT
    elif run.status == RunStatus.FAILED:
        outcome = "failed"
        continuation = (
            FORWARDED_USAGE_LIMIT_TEXT
            if getattr(run.error, "failure_class", None) == "usage_limit"
            else FORWARDED_FAILED_TEXT
        )

    session = await runtime.chat_sessions.get_async(_run_address(run))
    expected = generation_id or run.expected_session_generation_id
    if expected is not None and expected != session.generation_id:
        return None
    messages = await session.load_run_messages_async(run.id)
    progression = [m for m in messages if m.role in {"user", "assistant", "tool", "error"}]
    if run.status == RunStatus.FAILED:
        # A Run recovered after a restart has only its persisted error message.
        reason: object = run.error
        if reason is None:
            reason = next((m.content for m in reversed(progression) if m.role == "error"), None)
        outcome = _with_reason(outcome, reason)
    # A dedicated /compact Run returns the checkpoint itself. Merely storing
    # one must not hide an ordinary turn's returned or persisted answer.
    if not progression and getattr(result, "role", None) == "compaction_checkpoint":
        return None
    ended_silent = bool(progression) and _is_silent_answer(progression[-1])
    # A successor admitted by Auto-Resume owns the unfinished follow-up.
    # A stop during Compaction after a final answer also leaves it complete.
    if answers_only or (
        run.status == RunStatus.CANCELLED
        and (ended_silent or (progression and _is_complete_answer(progression[-1])))
    ):
        outcome = "completed"
    if outcome == "completed":
        continuation = None
    # Each entry keeps the destination at its own commit. A later Run or a later
    # steering message cannot redirect earlier answers. The footer snapshots the
    # terminal destination even when a Run failed without Assistant output.
    final_target = next(
        (
            m.subagent_reply_target
            for m in reversed(messages)
            if m.subagent_reply_target is not None
        ),
        "parent" if run.run_kind.value in {"subagent", "system"} else "user",
    )
    answers = _parent_answers(messages)
    latest = next(
        (m for m in reversed(messages) if m.role == "assistant" and _message_text(m)), None
    )
    # Normal Runs persist their return value. Keep the returned text as a
    # fallback for executors that return an answer without persisting it.
    if (
        result is not None
        and getattr(result, "role", None) == "assistant"
        and not _answer_was_saved(result, messages)
    ):
        if _message_text(result):
            latest = replace(result, subagent_reply_target=final_target)
        elif _is_silent_answer(result):
            ended_silent = True
    if (
        latest is not None
        and latest.subagent_reply_target == "parent"
        # The saved complete answers and latest text come from the same read.
        # Public Message ids can repeat even within a single Run.
        and all(m is not latest for m in answers)
        and (_is_complete_answer(latest) or outcome != "completed")
    ):
        answers.append(latest)
    # The silent answer reports nothing: the Parent is not woken for it.
    if not answers and (
        answers_only or final_target != "parent" or (outcome == "completed" and ended_silent)
    ):
        return None
    sections = [
        FORWARDED_ANSWER_TEMPLATE.format(
            kind="Answer" if _is_complete_answer(m) else "Partial answer",
            message_id=m.id,
            content=_message_text(m),
        )
        for m in answers
    ]
    return (
        outcome,
        continuation,
        "\n\n".join(sections) or FORWARDED_NO_ANSWER_TEXT,
        tuple(m.id for m in answers),
    )


def _answer_was_saved(result: ChatMessage, messages: list[ChatMessage]) -> bool:
    # Sessions stamps the Run and recipient on a copy. Match the answer itself,
    # including user-directed entries: a later target switch cannot redirect one.
    content = without_lone_surrogates(result.content)
    return any(
        m.id == result.id
        and m.role == "assistant"
        and m.content == content
        and m.phase == result.phase
        and m.interrupted == result.interrupted
        and bool(m.tool_calls) == bool(result.tool_calls)
        for m in reversed(messages)
    )


def _parent_answers(messages: list[ChatMessage]) -> list[ChatMessage]:
    return [m for m in messages if _is_complete_answer(m) and m.subagent_reply_target == "parent"]


def _is_complete_answer(message: ChatMessage) -> bool:
    return (
        message.role == "assistant"
        and bool(_message_text(message))
        and not message.interrupted
        and not message.tool_calls
        and message.phase != "commentary"
    )


def _is_silent_answer(message: ChatMessage | Any) -> bool:
    return (
        getattr(message, "role", None) == "assistant"
        and not getattr(message, "interrupted", False)
        and not getattr(message, "tool_calls", None)
        and is_silent_answer(_raw_text(message))
    )


def _message_text(message: ChatMessage | Any) -> str | None:
    """The message's text, or None when it has none or is the silent answer."""
    text = _raw_text(message)
    return None if is_silent_answer(text) else text


def _raw_text(message: ChatMessage | Any) -> str | None:
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content.strip() or None
    if isinstance(content, list):
        parts = [
            block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
            for block in content
        ]
        text = "\n".join(part for part in parts if isinstance(part, str) and part)
        return text.strip() or None
    return None


def _run_address(run: Run) -> SessionAddress:
    return SessionAddress(
        project_id=run.project_id, agent_id=run.agent_id, session_id=run.session_id
    )


def _with_reason(outcome: str, reason: object) -> str:
    try:
        text = _single_line(str(reason or "")).rstrip(".")
    except Exception, asyncio.CancelledError:
        # An exception with a broken formatter cannot cost the Parent its answers.
        return outcome
    return f"{outcome}: {text}" if text else outcome


def _single_line(value: str) -> str:
    return " ".join(value.split())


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

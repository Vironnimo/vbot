"""Live Sub-Agent tree observation and whole-subtree cancellation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from core.chat import parse_bare_model
from core.runs import (
    Run,
    RunKind,
    RunNotFoundError,
    RunStatus,
    is_silent_answer,
)
from core.sessions import (
    SessionAddress,
)
from core.subagents._constants import (
    PARENT_AGENT_CANCEL_REASON,
    SUBAGENT_STATUS_CHANGED_EVENT,
    USER_CANCEL_REASON,
)
from core.subagents._interpretation import (
    subagent_address,
)
from core.subagents.forwarding import (
    SubAgentActivities,
    SubAgentForwarding,
    is_working,
    running_entries,
)
from core.subagents.links import (
    SubAgentLink,
    descendants,
    read_link,
    read_links,
)
from core.tools.terminal_manager import TerminalOwner
from core.tools.tools import (
    JsonObject,
    ToolContext,
)
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.runtime.interfaces import RuntimeServices
    from core.sessions import SessionRunRecord

from core.subagents._delegation import _emit, _event_data, _latest_tool_name, _run_end
from core.subagents._types import SubAgentState, SubAgentStatus, SubAgentStop, SubAgentStopOutcome

# The WebUI's names for the kinds of running work `inspect` reports.
_INSPECTED_WORK_KINDS = {
    "Sub-Agent": "subagent",
    "background command": "command",
    "terminal": "terminal",
}


@dataclass(frozen=True)
class _CurrentTurn:
    status: SubAgentStatus
    run: Run | None = None
    item_id: str | None = None

    @property
    def run_id(self) -> str | None:
        return self.run.id if self.run is not None else None


class SubAgentTreeControl:
    """Read and stop the durable tree against one shared admission lock."""

    def __init__(
        self,
        runtime: RuntimeServices,
        admission_lock: asyncio.Lock,
        activities: SubAgentActivities,
        forwarding: SubAgentForwarding,
        suppress_wakes: Callable[[Sequence[SessionAddress], str, str], Awaitable[int]],
        pending_wakes: Callable[[SessionAddress], int],
    ) -> None:
        self._runtime = runtime
        self._admission_lock = admission_lock
        self._activities = activities
        self._forwarding = forwarding
        self._suppress_wakes = suppress_wakes
        self._pending_wakes = pending_wakes

    def _current_turn(self, link: SubAgentLink) -> _CurrentTurn:
        """One selection rule for the displayed work and the stop precondition."""
        address = link.session
        manager = self._runtime.chat_run_manager
        run = manager.active_run(
            agent_id=address.agent_id, session_id=address.session_id, project_id=address.project_id
        )
        if run is not None:
            return _CurrentTurn("working", run=run)
        queue = manager.list_queued(
            address.agent_id, address.session_id, project_id=address.project_id
        )
        # The Session can also hold human input and other producers' work.
        # Only a transient Parent send belongs to this Sub-Agent control.
        for item in queue:
            admission = item.admission
            if (
                admission.run_kind == RunKind.SUBAGENT
                and admission.work_id == link.id
                and admission.expected_session_generation_id == link.generation_id
                and admission.accessor_input_id is None
                and not item.internal
            ):
                return _CurrentTurn("queued", item_id=item.item_id)
        return _CurrentTurn("queued" if queue else "idle")

    async def inspect(
        self,
        agent_id: str,
        session_id: str,
        subagent_id: str,
        *,
        project_id: str | None = None,
    ) -> JsonObject | None:
        """Return the WebUI projection of one Sub-Agent Session's current state.

        ``running`` lists what the Sub-Agent still runs besides its own Run: its
        working Sub-Agents, background commands and terminals.
        """
        address = SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id)
        sessions = self._runtime.chat_sessions
        session = await sessions.get_async(address)
        projection: JsonObject = {
            "id": subagent_id,
            "generation_id": session.generation_id,
            "agent_id": agent_id,
            "session_id": session_id,
            "running": [
                {"kind": _INSPECTED_WORK_KINDS[entry.kind], "id": entry.id, "label": entry.label}
                for entry in await running_entries(self._runtime, address)
            ],
        }
        if project_id is not None:
            projection["project_id"] = project_id
        # A stale task row must not inherit work from a replacement Session.
        link = await sessions.run_async(read_link, sessions, address, strict=True)
        if link is None or link.id != subagent_id or link.generation_id != session.generation_id:
            return None
        projection["reply_target"] = link.reply_target
        turn = self._current_turn(link)
        active = turn.run
        if active is not None:
            return {
                **projection,
                "run_id": active.id,
                "status": active.status.value,
                "model": active.model,
                "thinking_effort": active.thinking_effort,
                "result": None,
                "usage": None,
                "timing": None,
                "started_at": active.created_at,
                "tool_name": _latest_tool_name(active),
            }
        if turn.status == "queued":
            return {
                **projection,
                "run_id": None,
                "status": "queued",
                "item_id": turn.item_id,
                "result": None,
            }
        result = await session.load_run_result_async()
        if result is None or result.summary.run_id is None or result.summary.status is None:
            return {**projection, "run_id": None, "status": "idle", "result": None}
        assistant, summary = result.assistant, result.summary
        content = assistant.content if assistant is not None else None
        return {
            **projection,
            "run_id": summary.run_id,
            "status": summary.status,
            "model": parse_bare_model(result.latest_model) if result.latest_model else None,
            "thinking_effort": result.latest_thinking_effort,
            "reply_target": summary.subagent_reply_target or link.reply_target,
            "result": None if is_silent_answer(content) else content,
            "usage": assistant.usage if assistant is not None else None,
            "timing": summary.timing,
            "started_at": None,
            "tool_name": result.latest_tool_name,
        }

    async def inspect_tree(self, caller: SessionAddress) -> list[JsonObject]:
        """Project the Session panel's rows without activity files or individual inspections."""
        sessions = self._runtime.chat_sessions

        def read() -> tuple[list[SubAgentLink], dict[str, SessionRunRecord]]:
            links = descendants(sessions, caller)
            generations = [link.generation_id for link in links if link.generation_id]
            return links, sessions.latest_finished_run_records(generations)

        links, settled = await sessions.run_async(read)
        ids = {link.session: link.id for link in links}
        rows = []
        for link in links:
            turn = self._current_turn(link)
            active = turn.run
            # Keep settled identities out of the operator's selection for Stop.
            last = settled.get(link.generation_id or "") if turn.status == "idle" else None
            started_at = last.timing_started_at if last else None
            rows.append(
                {
                    "id": link.id,
                    "title": link.title,
                    "agent_id": subagent_address(link),
                    "session_id": link.session.session_id,
                    "parent_id": ids.get(link.parent),
                    "status": turn.status,
                    "generation_id": link.generation_id,
                    "run_id": turn.run_id,
                    "item_id": turn.item_id,
                    "started_at": active.created_at if active else started_at,
                    "tool_name": _latest_tool_name(active) if active else None,
                    "duration_ms": last.duration_ms if last else None,
                    "last_run_id": last.run_id if last else None,
                    "last_run_status": last.status if last else None,
                }
            )
        return rows

    async def stop_tree(
        self,
        address: SessionAddress,
        *,
        reason: str = USER_CANCEL_REASON,
        initiator: str = "user_stop_all",
    ) -> int:
        """Stop a Session's current Run, its background work and every Sub-Agent below it.

        The user's "Stop all"; returns how many Runs, queued messages, commands and
        terminals were stopped. The Session keeps its own queued messages. Answers of
        the stopped Sub-Agents are not forwarded, so they do not wake the Sessions
        above them that are stopped too. The complete subtree is stopped regardless
        of where its answers go.
        """
        manager = self._runtime.chat_run_manager
        async with (
            manager.prepare_admission(
                address.agent_id, project_id=address.project_id, session_id=address.session_id
            ),
            manager.pause_queue(address),
            AsyncExitStack() as reservations,
        ):
            stopped = await settle_before_cancelling(
                self._stop_subtree(
                    address,
                    reservations,
                    reason=reason,
                    initiator=initiator,
                    silence_root=None,
                    clear_root_queue=False,
                )
            )
        # Without stopped_by the Session the user works in is always stopped.
        return stopped or 0

    async def work_snapshot(
        self, address: SessionAddress, *, include_entries: bool = False
    ) -> JsonObject:
        """Project Stop all's live scope, independently of loaded History.

        The root's own Queue is retained by Stop all and does not make background
        work stoppable. Descendant Queues, commands and Terminal attachments do.
        An unavailable tree read propagates instead of reporting an idle tree.
        """
        runtime = self._runtime
        sessions = runtime.chat_sessions
        async with self._admission_lock:
            links = await sessions.run_async(descendants, sessions, address, strict=True)
            below = {link.session for link in links}
            tree = {address, *below}
            run_active = (
                runtime.chat_run_manager.active_run(
                    agent_id=address.agent_id,
                    session_id=address.session_id,
                    project_id=address.project_id,
                )
                is not None
            )
            background = any(
                is_working(runtime, child) or self._forwarding.pending(child) for child in below
            ) or any(self._pending_wakes(owner) for owner in tree)
            commands = runtime.command_manager
            if commands is not None:
                background |= bool(commands.busy_addresses() & below) or any(
                    not report.finished for report in commands.commands([address])
                )
                if not run_active:
                    background |= address in commands.busy_addresses()
            terminals = runtime.terminal_manager
            if terminals is not None:
                background |= bool(terminals.busy_addresses() & tree) or any(
                    info.finished_at is None
                    and any(
                        owner is not None
                        and SessionAddress(owner.project_id, owner.agent_id, owner.session_id)
                        in tree
                        for owner in (info.lifecycle_owner, info.attachment)
                    )
                    for info in terminals.list_terminals()
                )
            snapshot: JsonObject = {
                "run_active": run_active,
                "background_work_running": background,
            }
            if not include_entries:
                return snapshot

            # The same strict tree read also supplies an Accessor's activity
            # list. Keep exact addresses with each entry so opening a child
            # never depends on a historical Tool row being loaded.
            ids = {link.session: link.id for link in links}

            def owner_fields(owner: SessionAddress) -> JsonObject:
                return {
                    "agent_id": owner.agent_id,
                    "session_id": owner.session_id,
                    "project_id": owner.project_id,
                    "subagent_id": ids.get(owner),
                }

            running: list[JsonObject] = []
            for link in links:
                child = link.session
                turn = self._current_turn(link)
                active = turn.run
                if turn.status == "idle":
                    continue
                running.append(
                    {
                        "kind": "subagent",
                        "id": link.id,
                        "label": link.title,
                        "status": "running" if active is not None else "queued",
                        **owner_fields(child),
                        "parent_id": ids.get(link.parent),
                        "generation_id": link.generation_id,
                        "run_id": turn.run_id,
                        "item_id": turn.item_id,
                        "reply_target": link.reply_target,
                        "tool_name": _latest_tool_name(active) if active is not None else None,
                    }
                )
            if commands is not None:
                running.extend(
                    {
                        "kind": "command",
                        "id": report.command_id,
                        "label": report.label,
                        "status": report.status,
                        "still_running": bool(report.still_running),
                        **owner_fields(report.owner),
                    }
                    for report in commands.commands(tree)
                    if not report.finished
                )
            if terminals is not None:
                for info in terminals.list_terminals():
                    if info.finished_at is not None:
                        continue
                    owner = next(
                        (
                            scoped
                            for candidate in (info.attachment, info.lifecycle_owner)
                            if candidate is not None
                            and (
                                scoped := SessionAddress(
                                    candidate.project_id, candidate.agent_id, candidate.session_id
                                )
                            )
                            in tree
                        ),
                        None,
                    )
                    if owner is None:
                        continue
                    command = " ".join((info.command, *info.arguments)).strip()
                    running.append(
                        {
                            "kind": "terminal",
                            "id": info.terminal_id,
                            "label": f"{info.call_name}, {command}" if info.call_name else command,
                            "status": "running",
                            **owner_fields(owner),
                        }
                    )
            snapshot["running"] = running
            return snapshot

    async def subagents(
        self, caller: SessionAddress, *, strict: bool = False
    ) -> list[SubAgentState]:
        """Return *caller*'s Sub-Agents at every depth, breadth first, as they are now.

        ``background_tasks`` lists, checks and stops them, and shows the caller
        the background commands of their Sessions.
        """
        runtime = self._runtime
        sessions = runtime.chat_sessions
        tree = await sessions.run_async(descendants, sessions, caller, strict=strict)
        activity_paths = await self._activities.paths(tree)
        ids = {link.session: link.id for link in tree}
        states: list[SubAgentState] = []
        for link in tree:
            address = link.session
            turn = self._current_turn(link)
            states.append(
                SubAgentState(
                    id=link.id,
                    title=link.title,
                    agent_id=subagent_address(link),
                    session=address,
                    parent_id=ids.get(link.parent) if link.parent != caller else None,
                    status=turn.status,
                    run_id=turn.run_id,
                    item_id=turn.item_id,
                    waiting_for_resume_upload=(
                        turn.run is not None and turn.run.waiting_for_resume_upload
                    ),
                    last_tool=_latest_tool_name(turn.run) if turn.run is not None else None,
                    activity_file=activity_paths.get(address),
                    reply_target=link.reply_target,
                    last_run_status=link.last_run_status,
                    last_run_reason=link.last_run_reason,
                    generation_id=link.generation_id,
                )
            )
        return states

    async def running_work(self, subagent: SubAgentState) -> list[str]:
        """Name what *subagent* still runs besides its own turn, as ``kind id (label)``.

        Its background commands, its terminals and its own working Sub-Agents.
        """
        return [
            entry.describe() for entry in await running_entries(self._runtime, subagent.session)
        ]

    @asynccontextmanager
    async def _stop_target(
        self, target: SubAgentState | SubAgentStop
    ) -> AsyncIterator[SubAgentLink | None]:
        # A Session can be archived and its address reused between listing
        # and stopping. Keep the checked generation stable through cleanup.
        address = target.session
        sessions = self._runtime.chat_sessions
        async with self._runtime.chat_run_manager.prepare_admission(
            address.agent_id, project_id=address.project_id, session_id=address.session_id
        ):
            link = await sessions.run_async(read_link, sessions, address, strict=True)
            if link is None or link.id != target.id or link.generation_id != target.generation_id:
                yield None
            else:
                yield link

    async def stop_work(
        self,
        target: SubAgentStop,
        *,
        stop_all: Callable[[SessionAddress], Awaitable[tuple[int, bool]]] | None,
        on_withdraw: Callable[[SessionAddress], None] | None,
    ) -> int:
        """Stop an operator's exact selection. A successor is never a substitute."""
        address = target.session
        manager = self._runtime.chat_run_manager
        async with self._stop_target(target) as link:
            if link is None:
                raise RunNotFoundError("The selected Sub-Agent is no longer available.")
            # Keep successors out of tree cleanup. Wait for any Parent send to
            # finish admission, but release the tree lock before awaiting a Run.
            async with manager.pause_queue(address):
                async with self._admission_lock:
                    turn = self._current_turn(link)
                    if (turn.run_id, turn.item_id) != (target.run_id, target.item_id):
                        return 0
                    withdrawn = 0
                    if turn.item_id is not None:
                        if not manager.remove_queued(
                            address.agent_id,
                            address.session_id,
                            turn.item_id,
                            project_id=address.project_id,
                        ):
                            return 0
                        withdrawn = 1
                        # Withdrawal is final even if Stop all fails or is cancelled.
                        if on_withdraw is not None:
                            on_withdraw(address)
                if stop_all is not None:
                    stopped, paused = await stop_all(address)
                    return withdrawn + stopped + int(paused)
                if turn.run_id is not None:
                    run = await manager.cancel(
                        turn.run_id, reason=USER_CANCEL_REASON, initiator="rpc"
                    )
                    return int(run.status == RunStatus.CANCELLED)
                return withdrawn

    async def stop_subagent(
        self, context: ToolContext, subagent: SubAgentState
    ) -> SubAgentStopOutcome:
        """Stop *subagent*: its turn, its queue, its background work and its own Sub-Agents.

        The caller learns the outcome from its Tool result, so a direct
        Sub-Agent's stopped turn is not forwarded to it; a deeper one's is
        forwarded to its own Parent when its answer is addressed there.
        """
        address = subagent.session
        async with self._stop_target(subagent) as link, AsyncExitStack() as reservations:
            if link is None:
                return "idle"
            stopped = await settle_before_cancelling(
                self._stop_subtree(
                    address,
                    reservations,
                    reason=PARENT_AGENT_CANCEL_REASON,
                    initiator=f"parent_run:{context.run_id}",
                    silence_root=link if subagent.parent_id is None else None,
                    clear_root_queue=True,
                )
            )
        if not stopped:
            return "idle"
        await _emit(
            context,
            SUBAGENT_STATUS_CHANGED_EVENT,
            _event_data(subagent.id, subagent.session, status="cancelled"),
        )
        return "stopped"

    async def _reserve_descendants(
        self, root: SessionAddress, reservations: AsyncExitStack
    ) -> list[SubAgentLink]:
        """Keep the captured generations stable until address-based cleanup finishes."""
        sessions = self._runtime.chat_sessions
        manager = self._runtime.chat_run_manager
        below = await sessions.run_async(descendants, sessions, root, strict=True)
        if not below:
            return []
        addresses = [link.session for link in below]
        for address in addresses:
            await reservations.enter_async_context(
                manager.prepare_admission(
                    address.agent_id, project_id=address.project_id, session_id=address.session_id
                )
            )
        # An idle Session may have been archived or replaced while the tree
        # was being read. Drop that entire branch, even if its public id survived.
        current = await sessions.run_async(read_links, sessions, addresses)
        reachable = {root}
        retained = []
        for link in below:  # Breadth first, so each Parent has already been checked.
            live = current.get(link.session)
            if (
                live is not None
                and live.generation_id == link.generation_id
                and live.id == link.id
                and live.parent == link.parent
                and live.parent in reachable
            ):
                retained.append(live)
                reachable.add(live.session)
        return retained

    async def _stop_subtree(
        self,
        root: SessionAddress,
        reservations: AsyncExitStack,
        *,
        reason: str,
        initiator: str,
        silence_root: SubAgentLink | None,
        clear_root_queue: bool,
    ) -> int:
        """Cancel a complete admitted tree before awaiting any of its cleanup.

        Includes every descendant, whatever its current answer destination.
        """
        sessions = self._runtime.chat_sessions
        manager = self._runtime.chat_run_manager
        terminals = self._runtime.terminal_manager
        commands = self._runtime.command_manager
        stopped = 0
        runs: list[Run] = []
        handoffs: list[tuple[str, str]] = []
        failure: Exception | None = None
        cancellation: asyncio.CancelledError | None = None

        @contextmanager
        def cleanup_step() -> Iterator[None]:
            # A failed resource must not prevent cleanup of the rest of the tree.
            nonlocal failure, cancellation
            try:
                yield
            except asyncio.CancelledError as error:
                if cancellation is None:
                    cancellation = error
            except Exception as error:
                if failure is None:
                    failure = error

        # A child start already in flight must finish before the tree is read.
        # Cancel every captured Run while admissions are still excluded, so a
        # descendant cannot create or resume work during another Run's cleanup.
        async with self._admission_lock:
            below = await self._reserve_descendants(root, reservations)
            addresses = [root, *(link.session for link in below)]
            silenced_generations = {link.session: link.generation_id for link in below}
            if silence_root is not None:
                silenced_generations[root] = silence_root.generation_id
            stopped += await manager.clear_queued_many(
                [address for address in addresses if address != root or clear_root_queue]
            )
            for followed in self._forwarding.followed_runs():
                followed_address = SessionAddress(
                    followed.project_id, followed.agent_id, followed.session_id
                )
                if followed_address not in silenced_generations or not self._forwarding.silence(
                    followed.id
                ):
                    continue
                stopped += followed.status != RunStatus.RUNNING
                # Admission can omit the generation check. The captured link still
                # identifies the exact Session whose pending answer must be retired.
                generation = (
                    followed.expected_session_generation_id
                    or silenced_generations[followed_address]
                )
                if generation and followed.execution_owner is None:
                    handoffs.append((generation, followed.id))
            for address in addresses:
                run = manager.active_run(
                    agent_id=address.agent_id,
                    session_id=address.session_id,
                    project_id=address.project_id,
                )
                if run is not None:
                    run.request_cancel(reason=reason, initiator=initiator)
                    runs.append(run)
                    stopped += 1
            # Mark held wakes and cancel their pending admission while the
            # captured tree is still stable; await settlement outside its lock.
            wake_cleanup = None
            with cleanup_step():
                wake_cleanup = self._suppress_wakes(addresses, reason, initiator)

        # Cleanup can wait on other work; never hold the admission lock here.
        if wake_cleanup is not None:
            with cleanup_step():
                stopped += await wake_cleanup
        if terminals is not None:
            owners = [
                TerminalOwner(address.project_id, address.agent_id, address.session_id)
                for address in addresses
            ]
            with cleanup_step():
                stopped += await terminals.close_scopes(owners)
        if commands is not None:
            for address in addresses:
                # Commands still inside their call end with the cancelled Run;
                # only background ones count as work of their own.
                with cleanup_step():
                    stopped += sum(
                        1 for report in commands.commands([address]) if not report.finished
                    )
                with cleanup_step():
                    await commands.close_scope(address)
        if runs:
            await asyncio.gather(*(_run_end(run) for run in runs))
        for generation, run_id in handoffs:
            with cleanup_step():
                await sessions.run_async(sessions.discard_subagent_answer, generation, run_id)
        if cancellation is not None:
            raise cancellation from failure
        if failure is not None:
            raise failure
        return stopped

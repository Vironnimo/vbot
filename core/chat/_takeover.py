"""Finish the work outside the committed Session transaction for Agent Takeover."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
from typing import TYPE_CHECKING, cast

from core.agents import AgentNotFoundError
from core.chat._command_types import CommandChangeObserver, CommandResourceChange
from core.chat.messages import ReplySurface, ReplySurfaceKind
from core.sessions import TAKEOVER_TASK_INPUT_PREFIX, PendingSessionTakeover, SessionTakeover
from core.tools.terminal_manager import TerminalOwner
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.ssh_authority import admitted_ssh_scope
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.agents import AgentStore
    from core.automation import AutomationReferences
    from core.chat._accessor_inputs import AccessorChatSubmission
    from core.chat.chat import ChatLoop
    from core.runs import Run
    from core.sessions import ChatSessionManager
    from core.tools.command_manager import CommandManager
    from core.tools.terminal_manager import TerminalManager

_LOGGER = get_logger("chat.takeover")
_RETRY_SECONDS = 5


class TakeoverFollowUps:
    """Retry the effect owners for one immutable Session generation."""

    def __init__(
        self,
        sessions: ChatSessionManager,
        agents: AgentStore,
        references: AutomationReferences,
        *,
        chat_loop: ChatLoop | None,
        terminal_manager: TerminalManager | None,
        command_manager: CommandManager | None,
    ) -> None:
        self.sessions = sessions
        self.agents = agents
        self.references = references
        self.chat_loop = chat_loop
        self.terminal_manager = terminal_manager
        self.command_manager = command_manager
        self._wake = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None
        self._failures = LoggedConditions()

    def start(self, on_change: CommandChangeObserver) -> None:
        if self._worker is None:
            self._wake.set()
            self._worker = asyncio.create_task(self._retry(on_change), name="agent-takeovers")

    async def aclose(self) -> None:
        if self._worker is not None:
            worker, self._worker = self._worker, None
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    def _retry_failure(self, takeover: SessionTakeover, step: str, error: Exception) -> None:
        key = (takeover.operation_id, step)
        if self._failures.started(key, type(error).__name__):
            _LOGGER.warning(
                "Agent Takeover requires follow-up (operation=%s step=%s error=%s)",
                takeover.operation_id,
                step,
                type(error).__name__,
            )

    async def apply_ownership(self, takeover: SessionTakeover) -> bool:
        """Retry idempotent ownership changes under the shared reference lock."""
        source, target = takeover.source, takeover.target
        try:
            # A newly created Session at the original address owns its own
            # processes, selection and deliveries.
            if not await self._source_reused(takeover):
                if self.terminal_manager is not None:
                    await self.terminal_manager.transfer_scope(
                        TerminalOwner(source.project_id, source.agent_id, source.session_id),
                        TerminalOwner(target.project_id, target.agent_id, target.session_id),
                    )
                if self.command_manager is not None:
                    await self.command_manager.transfer_scope(source, target)
                if source.project_id is None:
                    with suppress(AgentNotFoundError):
                        await self.sessions.run_async(
                            self.agents.reset_current_after_session_removed,
                            source.agent_id,
                            source.session_id,
                            expected_incarnation=takeover.source_incarnation,
                        )
            if takeover.target_selection is not None:
                with suppress(AgentNotFoundError):
                    await self.sessions.run_async(
                        self.agents.select_session_after_takeover,
                        target.agent_id,
                        target.session_id,
                        takeover.target_selection,
                    )
        except Exception as error:
            self._retry_failure(takeover, "ownership", error)
            return False
        self._failures.ended((takeover.operation_id, "ownership"))
        return True

    async def _source_reused(self, takeover: SessionTakeover) -> bool:
        source = takeover.source
        if await self.sessions.run_async(self.sessions.exists, source):
            return True
        if source.project_id is None:
            with suppress(AgentNotFoundError):
                selection = await self.sessions.run_async(
                    self.agents.current_session_selection, source.agent_id
                )
                return selection[0] != takeover.source_incarnation
        return False

    async def finish(
        self, takeover: SessionTakeover, generation_id: str, *, owned: bool
    ) -> tuple[Run | None, bool]:
        """Accept one optional task, then retire the record when every effect settled."""
        run = None
        accepted = takeover.task is None
        if takeover.task is not None:
            try:
                with admitted_ssh_scope(takeover.ssh_authority):
                    submission = await self._submit_task(takeover, generation_id)
                accepted = True
                run = submission.run
                self._failures.ended((takeover.operation_id, "task"))
            except Exception as error:
                self._retry_failure(takeover, "task", error)
        if owned and accepted:
            try:
                await self.sessions.complete_takeover(takeover.operation_id)
                self._failures.ended((takeover.operation_id, "retire"))
            except Exception as error:
                self._retry_failure(takeover, "retire", error)
                self._wake.set()
        else:
            self._wake.set()
        return run, accepted

    async def _submit_task(
        self, takeover: SessionTakeover, generation_id: str
    ) -> AccessorChatSubmission:
        assert self.chat_loop is not None and takeover.task is not None
        target = takeover.target
        # Prefix is outside the operator RPC's validated input ID namespace.
        receipt_id = TAKEOVER_TASK_INPUT_PREFIX + takeover.operation_id
        return await self.chat_loop.submit_accessor_input(
            target.agent_id,
            takeover.task,
            session_id=target.session_id,
            project_id=target.project_id,
            expected_generation_id=generation_id,
            input_id=receipt_id,
            request_hash=receipt_id,
            reply_surface=ReplySurface(cast(ReplySurfaceKind, takeover.reply_surface)),
        )

    async def recover(self, on_change: CommandChangeObserver | None = None) -> bool:
        """Attempt each pending operation once. The caller may retry remaining work."""
        async with self.references.lock:
            return await settle_before_cancelling(self._recover(on_change))

    async def _recover(self, on_change: CommandChangeObserver | None) -> bool:
        for pending in await self.sessions.pending_takeovers():
            try:
                await self._recover_one(pending, on_change)
                self._failures.ended((pending.takeover.operation_id, "recovery"))
            except Exception as error:
                self._retry_failure(pending.takeover, "recovery", error)
        return bool(await self.sessions.pending_takeovers())

    async def _recover_one(
        self, pending: PendingSessionTakeover, on_change: CommandChangeObserver | None
    ) -> None:
        takeover = pending.takeover
        if not pending.at_destination:
            # Archive/restore or later lifecycle changes cannot send old work
            # into a different Session or a different Agent incarnation.
            await self.sessions.complete_takeover(takeover.operation_id)
            return
        if takeover.target_selection is not None:
            selection = await self.sessions.run_async(
                self.agents.current_session_selection, takeover.target.agent_id
            )
            if selection[0] != takeover.target_selection[0]:
                _LOGGER.warning(
                    "Agent Takeover abandoned after destination identity changed (operation=%s)",
                    takeover.operation_id,
                )
                await self.sessions.complete_takeover(takeover.operation_id)
                return
        owned = await self.apply_ownership(takeover)
        if (
            owned
            and on_change is not None
            and (takeover.source.project_id is None or takeover.target.project_id is None)
        ):
            on_change(CommandResourceChange(kind="agents"))
        if pending.sealed_task is not None:
            takeover = replace(takeover, task=await self.sessions.read_takeover_task(pending))
        await self.finish(takeover, pending.generation_id, owned=owned)

    async def _retry(self, on_change: CommandChangeObserver) -> None:
        pending = False
        while True:
            if pending:
                await asyncio.sleep(_RETRY_SECONDS)
            else:
                await self._wake.wait()
            self._wake.clear()
            try:
                pending = await self.recover(on_change)
                self._failures.ended("read")
            except Exception as error:
                pending = True
                if self._failures.started("read", type(error).__name__):
                    _LOGGER.warning(
                        "Could not read pending Agent Takeovers (error=%s)", type(error).__name__
                    )

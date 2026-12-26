"""Foreground wait, background handoff and lifetime of Shell command grants."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import TYPE_CHECKING, Any

from core.tools._shell_arguments import _ShellCall
from core.tools._shell_call_result import (
    background_result,
    shell_result,
    waited_hint,
)
from core.tools._shell_results import ToolNames
from core.tools.command_manager import (
    CommandManager,
    CommandManagerError,
    CommandNotFoundError,
    CommandReport,
    CommandWaitOutcome,
    StopReason,
)
from core.tools.tools import (
    JsonObject,
    ToolContext,
)
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.runs.run import ToolBackgroundReason
    from core.subagents import SubAgentTree
    from core.tools.shell_cli import ShellCliGrant


_LOGGER = get_logger("tools.shell")

# A pending Steer leaves a command this long after its start before it moves it
# to the background: most commands end within it, and each moved one costs a
# delivery message.
_STEERING_GRACE_SECONDS = 2.0


class ShellHandoff:
    """Keep a launched command owned across waits, Steers and cancellation."""

    def __init__(self, command_manager: CommandManager, subagents: SubAgentTree | None) -> None:
        self._commands = command_manager
        self._subagents = subagents
        # Tasks that outlive their call: releasing handoff tokens, stopping commands.
        self._tasks: set[asyncio.Task[Any]] = set()

    def release_when_finished(
        self, command_id: str, release: Callable[[], Awaitable[None]]
    ) -> None:
        """Keep the grants live exactly while the command's processes run."""

        async def release_grants() -> None:
            try:
                await self._commands.wait_finished(command_id)
            except CommandNotFoundError:
                pass
            finally:
                await release()

        self._keep(release_grants())

    async def result(
        self,
        context: ToolContext,
        call: _ShellCall,
        command_id: str,
        names: ToolNames,
        cli_grant: ShellCliGrant | None,
        *,
        console_reads_wait: bool,
    ) -> JsonObject:
        if call.background:
            report = self._commands.to_background(command_id, deliver=True)
            return await background_result(
                self._commands, call, report, names, context, reason="background"
            )
        moved: asyncio.Future[tuple[CommandReport, ToolBackgroundReason]] = (
            asyncio.get_running_loop().create_future()
        )
        grace: asyncio.Task[None] | None = None

        async def end_grace(seconds: float) -> None:
            nonlocal grace
            outcome = await self._commands.wait(command_id, seconds=seconds)
            grace = None
            if outcome != "ended" and not moved.done():
                # The Run moves the command now if the Steer is still pending.
                context.register_background_wait(move_to_background)

        def move_to_background(reason: ToolBackgroundReason) -> bool:
            nonlocal grace
            # A script can depend on the result. A restricted CLI invocation
            # can still need the active Run for approval after launch.
            if reason == "steering" and (context.programmatic or cli_grant is not None):
                return False
            report = self._commands.report(command_id)
            if report.background or report.ended:
                return False
            remaining = _STEERING_GRACE_SECONDS - report.elapsed_seconds
            if reason == "steering" and remaining > 0:
                if grace is None:
                    grace = asyncio.ensure_future(end_grace(remaining))
                return False
            # Transfer ownership and arm delivery before acknowledging the move.
            moved.set_result((self._commands.to_background(command_id, deliver=True), reason))
            return True

        def cancel() -> asyncio.Task[Any] | None:
            if self._commands.report(command_id).background:
                return None
            reason: StopReason = "run_cancelled" if context.is_cancelled() else "user"
            return self._keep(self._stop(command_id, reason))

        context.register_background_wait(move_to_background)
        context.on_cancel(cancel)

        async def wait_for_command() -> CommandWaitOutcome:
            while True:
                outcome = await self._commands.wait(
                    command_id,
                    seconds=call.wait_seconds,
                    check_idle=console_reads_wait and context.ssh_directory is None,
                )
                if outcome == "ended" or cli_grant is None or not cli_grant.reviewing:
                    return outcome
                # Human review time is separate from the shell command's execution budget.
                await cli_grant.wait_for_reviews()

        waiting = asyncio.ensure_future(wait_for_command())
        try:
            try:
                await asyncio.wait((waiting, moved), return_when=asyncio.FIRST_COMPLETED)
            finally:
                waits = [waiting] if grace is None else [waiting, grace]
                for wait in waits:
                    wait.cancel()
                await asyncio.gather(*waits, return_exceptions=True)
        except asyncio.CancelledError:
            report = self._commands.report(command_id)
            if not report.background and not report.ended:
                self._keep(self._stop(command_id, "run_cancelled"))
            raise

        if moved.done():
            report, move_reason = moved.result()
            return await background_result(
                self._commands, call, report, names, context, reason=move_reason
            )
        idle = waiting.result() == "idle"
        report = self._commands.report(command_id)
        if report.ended and not report.still_running:
            waited = await waited_hint(self._commands, self._subagents, context, report)
            return await shell_result(call, report, names, context, waited=waited)
        # Listed from now on, so the user and the Agent can see and stop it; a
        # command that ended is delivered by this result, not later.
        report = self._commands.to_background(command_id, deliver=not report.ended)
        reason = "timeout" if call.timeout_given else "default"
        return await background_result(
            self._commands, call, report, names, context, reason=reason, idle=idle
        )

    async def _stop(self, command_id: str, reason: StopReason) -> None:
        try:
            await self._commands.stop(command_id, reason)
        except CommandManagerError:
            _LOGGER.warning("Stopping command %s failed", command_id, exc_info=True)

    # Background work

    def _keep(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._settled)
        return task

    def _settled(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.warning("Shell background work failed", exc_info=task.exception())

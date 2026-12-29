"""The ``subagent`` and ``message_parent`` Tools over the durable Sub-Agent tree.

A Sub-Agent is a Session linked to the Parent Session that started it, with one
public id for its whole life. ``run`` starts a new Sub-Agent in the background
and ``send`` gives one of the caller's Sub-Agents another message. The
``background_tasks`` Tool lists, checks and stops the caller's whole tree
through :meth:`SubAgentCoordinator.subagents`, ``running_work`` and
``stop_subagent``. Answers reach the Parent through
:mod:`core.subagents.forwarding`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any, cast

from core.projects import InvalidAgentAddressError
from core.runs import ChatRunManager
from core.sessions import (
    SessionAddress,
    TemporarySessionBinding,
)
from core.settings import SettingsValidationError
from core.subagents import _parent_delivery, _send, _start
from core.subagents._constants import (
    MESSAGE_PARENT_NOT_SUBAGENT_MESSAGE,
    MESSAGE_PARENT_PARENT_GONE_MESSAGE,
    SUBAGENT_ACTIVE_LIMIT_MESSAGE_TEMPLATE,
    SUBAGENT_AMBIGUOUS_SESSION_MESSAGE_TEMPLATE,
    SUBAGENT_APP_LIMIT_MESSAGE_TEMPLATE,
    SUBAGENT_CONFLICTING_SELECTORS_MESSAGE_TEMPLATE,
    SUBAGENT_ID_WITHOUT_ACTION_MESSAGE_TEMPLATE,
    SUBAGENT_ID_WITHOUT_ACTION_STOP_TEMPLATE,
    SUBAGENT_LIMIT_STOP_TEXT,
    SUBAGENT_SEND_APP_LIMIT_MESSAGE_TEMPLATE,
    SUBAGENT_SEND_LIMIT_MESSAGE_TEMPLATE,
    USER_CANCEL_REASON,
)
from core.subagents._delegation import (
    _caller,
    _nesting_limit_reached,
)
from core.subagents._interpretation import (
    call_text,
    has_message,
    implies_send,
    optional_text,
    quoted,
)
from core.subagents._tree import SubAgentTreeControl
from core.subagents._types import SubAgentState, SubAgentStop, SubAgentStopOutcome
from core.subagents._types import SubAgentStatus as SubAgentStatus
from core.subagents._types import SubAgentTree as SubAgentTree
from core.subagents.catalog import SubAgentPromptTarget, build_subagent_prompt_targets
from core.subagents.forwarding import (
    SubAgentActivities,
    SubAgentForwarding,
)
from core.subagents.links import (
    SubAgentLink,
    ancestors,
    children,
    descendants,
    read_link,
    read_links,
)
from core.tools.background_tasks import BACKGROUND_TASKS_TOOL_NAME
from core.tools.contracts import ToolContractError
from core.tools.tools import (
    JsonObject,
    ToolContext,
    tool_failure,
)

if TYPE_CHECKING:
    from core.computers.ssh import SshDirectory
    from core.runtime.interfaces import RuntimeServices
    from core.secrets.agent_secrets import AgentSecrets


def _subagent_count(count: int) -> str:
    return f"{count} Sub-Agent" if count == 1 else f"{count} Sub-Agents"


class SubAgentCoordinator:
    """Run the Sub-Agent Tools and forward Sub-Agent answers to their Parents."""

    def __init__(
        self,
        runtime: RuntimeServices,
        trigger_service: Any,
        *,
        secrets: AgentSecrets | None = None,
        can_suggest_cli: Callable[[ToolContext, str], Awaitable[bool]] | None = None,
    ) -> None:
        self._runtime = runtime
        self._secrets = secrets
        self._can_suggest_cli = can_suggest_cli
        self._trigger_service = trigger_service
        self._activities = SubAgentActivities(runtime)
        # One Sub-Agent start at a time: the limit checks count working Sub-Agents,
        # a count that is stale once another start has finished meanwhile.
        self._admission_lock = asyncio.Lock()
        self._forwarding = SubAgentForwarding(
            runtime, trigger_service, self._activities, self._admission_lock
        )
        self._tree = SubAgentTreeControl(
            self._runtime,
            self._admission_lock,
            self._activities,
            self._forwarding,
            lambda addresses, reason, initiator: trigger_service.suppress_completion_wakes(
                addresses, reason=reason, initiator=initiator
            ),
            lambda address: trigger_service.pending_completion_wakes(address),
        )

    async def _limit_refusal(
        self,
        parent: SessionAddress,
        settings: dict[str, int],
        idle_id: str | None = None,
        *,
        can_stop: bool,
    ) -> JsonObject | None:
        """Refuse a start when *parent* or the whole app has its limit of working Sub-Agents.

        *idle_id* names the idle Sub-Agent a ``send`` would start; omitted for ``run``.
        *can_stop*: the caller can call ``background_tasks``, so the refusal names its stop.
        All working Sub-Agents count. Call it under the admission lock.
        """
        runtime, sessions = self._runtime, self._runtime.chat_sessions
        manager = runtime.chat_run_manager
        busy = {
            SessionAddress(
                project_id=run.project_id, agent_id=run.agent_id, session_id=run.session_id
            )
            for run in manager.active_runs()
        }
        busy.update(address for address, _item in manager.all_queued())
        limit = settings["max_active_subagents"]
        if len(busy) < min(limit, settings["max_active_subagents_total"]):
            return None
        parents = await sessions.run_async(sessions.subagent_parents, list(busy))
        if sum(owner == parent for owner in parents.values()) >= limit:
            template = (
                SUBAGENT_ACTIVE_LIMIT_MESSAGE_TEMPLATE
                if idle_id is None
                else SUBAGENT_SEND_LIMIT_MESSAGE_TEMPLATE
            )
            return tool_failure(
                "subagent_limit_exceeded",
                template.format(
                    count=_subagent_count(limit),
                    id=idle_id,
                    or_stop=SUBAGENT_LIMIT_STOP_TEXT if can_stop else "",
                ),
            )
        limit = settings["max_active_subagents_total"]
        if len(parents) >= limit:
            template = (
                SUBAGENT_APP_LIMIT_MESSAGE_TEMPLATE
                if idle_id is None
                else SUBAGENT_SEND_APP_LIMIT_MESSAGE_TEMPLATE
            )
            return tool_failure(
                "subagent_app_limit_exceeded",
                template.format(count=_subagent_count(limit), id=idle_id),
            )
        return None

    def install(self, run_manager: ChatRunManager) -> None:
        """Start following the Runs *run_manager* starts in Sub-Agent Sessions.

        Called while the runtime is being built, before its services count as
        started, so the Run manager is passed in.
        """
        self._forwarding.install(run_manager)

    def prompt_targets(
        self, agent: Any, project_id: str | None, *, ssh_directory: SshDirectory | None = None
    ) -> list[SubAgentPromptTarget]:
        """Return additional targets for the Tool-owned System Prompt block."""
        return build_subagent_prompt_targets(
            self._runtime, agent, project_id, ssh_directory=ssh_directory
        )

    def subagent_reply_target_changed(
        self, address: SessionAddress, target: str, message_id: str, generation_id: str | None
    ) -> None:
        """Recheck the Parent's wait even if the child is still working."""
        self._forwarding.notify_changed(address)
        if target == "user":
            self._forwarding.reply_to_user(address, message_id, generation_id)

    def subagent_tool_usable(self, address: SessionAddress) -> bool:
        """Return whether the Session at *address* has a use for ``subagent``. Blocking.

        Chat asks this for each Run of a Sub-Agent Session and leaves the Tool
        out of its Tool list when not. Below the nesting limit the Session can
        start Sub-Agents. At the limit, ``run`` is always refused, and only
        Sub-Agents of its own, started before the limit was lowered, give the
        Tool a use (``send``).
        """
        runtime = self._runtime
        if _nesting_limit_reached(runtime, address) is None:
            return True
        return bool(children(runtime.chat_sessions, address))

    async def spawn(self, context: ToolContext, arguments: JsonObject) -> JsonObject:
        """Handle one ``subagent`` call."""
        try:
            selected = await self.validate_selectors(context, arguments)
            action = arguments.get("action")
            if action is None:
                implied = _implied_action(
                    arguments, can_stop=context.can_call(BACKGROUND_TASKS_TOOL_NAME)
                )
                if not isinstance(implied, str):
                    return implied
                action = implied
            if selected is not None and action in ("run", "send"):
                return await _send.send(self, context, arguments, selected.id, selected)
            if action == "run":
                return await _start.start(self, context, arguments)
            if action == "send":
                return await _send.send_call(self, context, arguments)
        except (ToolContractError, InvalidAgentAddressError, SettingsValidationError) as error:
            return tool_failure("invalid_arguments", str(error))
        return tool_failure(
            "invalid_arguments", "subagent was not run: action must be one of: run, send."
        )

    async def validate_selectors(
        self, context: ToolContext, arguments: JsonObject, *, whole_tree: bool = False
    ) -> SubAgentLink | None:
        """Check selectors and retain the generation selected by a Session id.

        Former status/stop actions use this same check before the Tool forwards
        them to ``background_tasks``. Authorization stays with the operation.
        """
        subagent_id = optional_text(arguments, "id")
        session_id = optional_text(arguments, "session_id")
        if not session_id:
            return None
        sessions = self._runtime.chat_sessions
        own = await sessions.run_async(
            descendants if whole_tree else children, sessions, _caller(context), strict=True
        )
        matches = [link for link in own if link.id == session_id] if whole_tree else []
        if not matches:
            matches = [link for link in own if link.session.session_id == session_id]
        if not subagent_id:
            if len(matches) > 1:
                raise ToolContractError(
                    SUBAGENT_AMBIGUOUS_SESSION_MESSAGE_TEMPLATE.format(
                        session_id=quoted(session_id)
                    )
                )
            return matches[0] if matches else None
        targets = [link for link in own if link.id == subagent_id]
        if not targets and whole_tree:
            targets = [link for link in own if link.session.session_id == subagent_id]
        if len(targets) == 1 and targets[0] in matches:
            return targets[0]
        raise ToolContractError(
            SUBAGENT_CONFLICTING_SELECTORS_MESSAGE_TEMPLATE.format(
                id=quoted(subagent_id), session_id=quoted(session_id)
            )
        )

    async def message_parent(self, context: ToolContext, arguments: JsonObject) -> JsonObject:
        """Handle one ``message_parent`` call from a Sub-Agent."""
        if not has_message(arguments):
            return tool_failure(
                "invalid_arguments", '"content" must carry the message for your Parent Agent.'
            )
        sessions = self._runtime.chat_sessions
        link = await sessions.run_async(read_link, sessions, _caller(context))
        if link is None:
            return tool_failure("not_a_subagent", MESSAGE_PARENT_NOT_SUBAGENT_MESSAGE)
        if (
            context.session_generation_id is not None
            and context.session_generation_id != link.generation_id
        ):
            return tool_failure(
                "session_changed", "This Sub-Agent Session ended. Nothing was sent."
            )
        if not await sessions.run_async(sessions.exists, link.parent):
            return tool_failure("parent_not_found", MESSAGE_PARENT_PARENT_GONE_MESSAGE)
        return await _parent_delivery.deliver_to_parent(
            self, context, link, cast(str, arguments["content"])
        )

    async def inspect(
        self, agent_id: str, session_id: str, subagent_id: str, *, project_id: str | None = None
    ) -> JsonObject | None:
        return await self._tree.inspect(agent_id, session_id, subagent_id, project_id=project_id)

    async def inspect_tree(self, caller: SessionAddress) -> list[JsonObject]:
        return await self._tree.inspect_tree(caller)

    async def stop_tree(
        self,
        address: SessionAddress,
        *,
        reason: str = USER_CANCEL_REASON,
        initiator: str = "user_stop_all",
    ) -> int:
        return await self._tree.stop_tree(address, reason=reason, initiator=initiator)

    async def stop_work(
        self,
        target: SubAgentStop,
        *,
        stop_all: Callable[[SessionAddress], Awaitable[tuple[int, bool]]] | None = None,
        on_withdraw: Callable[[SessionAddress], None] | None = None,
    ) -> int:
        """Stop the selected turn, optionally including the Session's background work."""
        return await self._tree.stop_work(target, stop_all=stop_all, on_withdraw=on_withdraw)

    async def work_snapshot(
        self, address: SessionAddress, *, include_entries: bool = False
    ) -> JsonObject:
        return await self._tree.work_snapshot(address, include_entries=include_entries)

    async def subagents(
        self, caller: SessionAddress, *, strict: bool = False
    ) -> list[SubAgentState]:
        return await self._tree.subagents(caller, strict=strict)

    async def running_work(self, subagent: SubAgentState) -> list[str]:
        return await self._tree.running_work(subagent)

    async def stop_subagent(
        self, context: ToolContext, subagent: SubAgentState
    ) -> SubAgentStopOutcome:
        return await self._tree.stop_subagent(context, subagent)

    def start_answer_recovery(self) -> None:
        self._forwarding.start_recovery()

    async def close_forwarding(self) -> None:
        """Cancel forwarding, reply-target notice and recovery tasks."""
        await self._forwarding.close()

    async def drain_activity(self) -> None:
        """Wait until the activity files' text so far is on disk."""
        await self._activities.drain()

    def forwarding_pending(
        self, address: SessionAddress, *, generation_id: str | None = None
    ) -> bool:
        """Whether a Run of the Session at *address* has not yet handed its answer
        to delivery; a Run its Parent stopped itself forwards nothing."""
        return self._forwarding.pending(address, generation_id=generation_id)

    def add_forwarding_changed_callback(
        self, callback: Callable[[SessionAddress], None]
    ) -> Callable[[], None]:
        """Observe changes to pending forwarding and committed reply targets."""
        return self._forwarding.add_forwarding_changed_callback(callback)

    async def parent_link(self, address: SessionAddress) -> SubAgentLink | None:
        """Read the Session's Parent link off the Event Loop.

        None for a Session without one or one that no longer exists; raises when
        its metadata cannot be read.
        """
        sessions = self._runtime.chat_sessions
        return await sessions.run_async(read_link, sessions, address, strict=True)

    async def child_sessions(self, address: SessionAddress) -> list[SessionAddress]:
        """Read the indexed direct children, before resolving their current links."""
        sessions = self._runtime.chat_sessions
        return await sessions.run_async(sessions.subagent_children, address)

    async def parent_links(
        self, addresses: Sequence[SessionAddress]
    ) -> dict[SessionAddress, SubAgentLink]:
        """Read several live Parent links strictly on one Sessions worker."""
        sessions = self._runtime.chat_sessions
        return await sessions.run_async(read_links, sessions, addresses)

    async def ancestor_sessions(self, address: SessionAddress) -> list[SessionAddress]:
        """Read the live Parent chain, nearest first, for operator attention."""
        sessions = self._runtime.chat_sessions
        return await sessions.run_async(ancestors, sessions, address, strict=True)

    async def parent_answer_pending(self, address: SessionAddress) -> bool:
        """Whether followed work already owes Parent an answer despite a later redirect."""
        return await self._forwarding.parent_answer_pending(address)

    def references_identity_agent(self, agent_id: str) -> bool:
        """Return whether a followed Run in an Identity Agent's Session is still forwarding."""
        return any(
            run.project_id is None and run.agent_id == agent_id
            for run in self._forwarding.followed_runs()
        )

    async def _temporary_parent(
        self, context: ToolContext, target_agent_id: str, target_project_id: str | None
    ) -> TemporarySessionBinding | None:
        """Return the temporary Agent binding a copy of a temporary caller runs under."""
        owner = context.execution_owner
        if owner is None or (target_agent_id, target_project_id) != (
            context.agent_id,
            context.project_id,
        ):
            return None
        sessions = self._runtime.chat_sessions
        binding = await sessions.run_async(
            sessions.temporary_binding_by_participant,
            owner_name=owner.extension,
            group_id=owner.group_id,
            participant_id=owner.participant_id,
        )
        if binding is None or (
            binding.generation_id != owner.generation_id
            or binding.address.agent_id != target_agent_id
            or binding.address.project_id != target_project_id
        ):
            return None
        return cast(TemporarySessionBinding, binding)


def _implied_action(arguments: JsonObject, *, can_stop: bool) -> str | JsonObject:
    """Return the action a call without ``action`` clearly means, or its refusal.

    *can_stop*: the caller can call ``background_tasks``, so the refusal names its stop.
    """
    if implies_send(arguments):
        return "send"
    subagent_id = arguments.get("id")
    if isinstance(subagent_id, str) and subagent_id.strip():
        stop = (
            SUBAGENT_ID_WITHOUT_ACTION_STOP_TEMPLATE.format(
                stop_call=call_text({"action": "stop", "id": subagent_id})
            )
            if can_stop
            else ""
        )
        return tool_failure(
            "invalid_arguments",
            SUBAGENT_ID_WITHOUT_ACTION_MESSAGE_TEMPLATE.format(
                id=subagent_id,
                stop=stop,
            ),
        )
    return "run"


__all__ = [
    "SubAgentCoordinator",
    "SubAgentState",
    "SubAgentStatus",
    "SubAgentStop",
    "SubAgentStopOutcome",
]

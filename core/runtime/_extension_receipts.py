"""Capture and restore Extension Tool calls and deliver deferred outcomes."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.computers.policy import working_directory_execution
from core.permissions import PermissionBoundary
from core.runs import (
    Run,
    RunExecutionOwner,
    RunNotFoundError,
)
from core.runtime._workers import _RUNTIME_WORKERS
from core.sessions import (
    SUBAGENT_PARENT_META_KEY,
    SessionAddress,
    SessionNotFoundError,
)
from core.tools.tools import ToolContext

if TYPE_CHECKING:
    from core.runtime._extension_host import ExtensionHostFactory


class ToolReceipts:
    """Retain the live origin of a receipt only while its registration is active."""

    def __init__(self, factory: ExtensionHostFactory) -> None:
        self._factory = factory
        self._deferred_runs: dict[tuple[Any, str], Run] = {}

    def release(self, identity: Any) -> None:
        for key in tuple(self._deferred_runs):
            if key[0] == identity:
                self._deferred_runs.pop(key)

    async def capture(
        self, identity: Any, context: ToolContext, *, deferred: bool = False
    ) -> str | None:
        self._factory._require_registration(identity)
        if self._factory.tools.get(context.tool_name).extension != identity.name:
            raise ValueError("Extension does not own this Tool")
        receipt = await self._factory.chat_sessions.capture_tool_receipt_async(
            SessionAddress(context.project_id, context.agent_id, context.session_id),
            owner_name=identity.name,
            run_id=context.run_id,
            tool_call_id=context.tool_call_id,
            tool_name=context.tool_name,
            execution_owner=asdict(context.execution_owner) if context.execution_owner else None,
            deferred=deferred,
        )
        self._factory._require_registration(identity)
        if deferred and receipt is not None:
            # Keep the origin independently of the Run manager's bounded history.
            # It also retains cancellation and temporary continuation settings.
            with suppress(RunNotFoundError):
                self._deferred_runs.setdefault(
                    (identity, receipt), self._factory.chat_run_manager.get(context.run_id)
                )
        return receipt

    async def restore(self, identity: Any, receipt: str) -> ToolContext | None:
        self._factory._require_registration(identity)
        record = await self._factory.chat_sessions.resolve_tool_receipt_async(
            receipt, owner_name=identity.name
        )
        while record is not None:
            context = None
            error = None
            try:
                context = await self._restored_tool_context(record)
            except Exception as failure:
                # A move or Agent rename can invalidate an intermediate lookup.
                # Only retry it when the canonical invocation actually moved.
                error = failure
            current = await self._factory.chat_sessions.resolve_tool_receipt_async(
                receipt, owner_name=identity.name
            )
            self._factory._require_registration(identity)
            if current == record:
                if error is not None:
                    raise error
                return context
            # A missing original ends restoration; a move of the same generation
            # rebuilds its Agent, cwd and Permission Boundary at the new address.
            record = current
        self._deferred_runs.pop((identity, receipt), None)
        return None

    async def _restored_tool_context(self, record: dict[str, Any]) -> ToolContext:
        """Resolve a receipt snapshot; the caller revalidates it after this async work."""
        address = SessionAddress(record["project_id"], record["agent_id"], record["session_id"])
        parent = await self._factory.chat_sessions.metadata_value_async(
            address, SUBAGENT_PARENT_META_KEY
        )
        context = ToolContext(
            agent_id=record["agent_id"],
            session_id=record["session_id"],
            session_generation_id=record["generation_id"],
            subagent_session=isinstance(parent, dict),
            project_id=record["project_id"],
            run_id=record["run_id"],
            tool_call_id=record["tool_call_id"],
            tool_name=record["tool_name"],
            tool_call_index=0,
            workspace=self._factory._host.data_dir,
            data_root=self._factory._host.data_dir,
            vbot_root=Path(__file__).resolve().parents[2],
            execution_owner=RunExecutionOwner(**record["execution_owner"])
            if record["execution_owner"]
            else None,
            # Placeholder until the Session's own boundary replaces it below;
            # the context leaves this method only with that boundary.
            permissions=PermissionBoundary.UNRESTRICTED,
        )
        assert self._factory._host.resolve_tool_agent_async is not None
        agent = await self._factory._host.resolve_tool_agent_async(context)
        working_project = await self._factory.agent_resolver.resolve_working_project_async(
            context.project_id, agent, session_id=context.session_id
        )
        project = (
            await _RUNTIME_WORKERS.run(self._factory.projects.get, working_project)
            if working_project
            else None
        )
        # The Session's boundary as its Runs compose it, so a recovered call
        # (MCP roots, for example) reaches no more than the original call could.
        ceiling = (await self._factory.agent_resolver.session_overrides_async(address)).ceiling()
        permissions = await _RUNTIME_WORKERS.run(
            self._factory._session_boundary,
            agent,
            project.local_cwd if project else None,
            ceiling,
            address,
        )
        ssh_directory = (
            project.ssh_directory
            if project
            else (await self._factory.chat_sessions.working_project_async(address)).ssh_directory
        )
        return replace(
            context,
            workspace=Path(agent.workspace),
            cwd=project.local_cwd if project else None,
            ssh_directory=ssh_directory,
            execution=working_directory_execution(
                await self._factory.chat_sessions.metadata_value_async(address, "execution"),
                ssh_directory,
            ),
            working_project_id=working_project,
            skill_project_id=working_project,
            permissions=permissions,
        )

    async def deliver(self, identity: Any, receipt: str, content: str) -> bool:
        self._factory._require_registration(identity)
        record = await self._factory.chat_sessions.resolve_tool_receipt_async(
            receipt, owner_name=identity.name
        )
        if record is None:
            self._deferred_runs.pop((identity, receipt), None)
            return False
        if not record["deferred"]:
            try:
                protected = await _RUNTIME_WORKERS.run(
                    self._factory._secrets.protect_output,
                    SessionAddress(record["project_id"], record["agent_id"], record["session_id"]),
                    content,
                    resolve_scope=partial(
                        self._factory.chat_sessions.generation_scope, record["generation_id"]
                    ),
                )
            except SessionNotFoundError:
                return False
            self._factory._require_registration(identity)
            return await self._factory.chat_sessions.deliver_tool_outcome_async(
                receipt, content, owner_name=identity.name, protected_content=protected
            )
        outcome = await self._factory.chat_sessions.prepare_tool_outcome_async(
            receipt, content, owner_name=identity.name
        )
        if outcome is None:
            return False
        if outcome["delivered"]:
            self._deferred_runs.pop((identity, receipt), None)
            return True
        self._factory._require_registration(identity)
        # A restart cannot revive an old execution epoch. Its receipt still
        # permits the outcome Note in the same live generation, as for recovery
        # of a captured call, but never a replay or an owned continuation.
        origin = self._deferred_runs.get((identity, receipt))
        wake = origin is not None and origin.cancel_reason != "user"
        owner = (
            RunExecutionOwner(**outcome["execution_owner"]) if outcome["execution_owner"] else None
        )
        if origin is None:
            owner = None
        source = origin.capture_continuation_source() if origin else None
        if source is not None:
            # Receipt lookup already followed the same generation through a
            # move; preserve its continuation settings at that current address.
            source = replace(
                source,
                project_id=outcome["project_id"],
                agent_id=outcome["agent_id"],
                session_id=outcome["session_id"],
            )
        await self._factory._triggers.submit_completion(
            SessionAddress(outcome["project_id"], outcome["agent_id"], outcome["session_id"]),
            notice_id=f"extension:{identity.name}/task:{receipt}",
            origin_run_id=outcome["run_id"],
            body=outcome["content"],
            execution_owner=owner,
            wake=wake,
            continuation_source=source,
            expected_session_generation_id=outcome["generation_id"],
        )
        # Records the durable acknowledgement; a crash before this write is
        # recovered by the canonical Note check in prepare_tool_outcome.
        completed = await self._factory.chat_sessions.prepare_tool_outcome_async(
            receipt, content, owner_name=identity.name
        )
        delivered = completed is not None and completed["delivered"]
        if delivered:
            self._deferred_runs.pop((identity, receipt), None)
        return delivered

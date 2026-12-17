"""Tool lifecycle dispatch and deterministic skill activation."""

from __future__ import annotations

import asyncio
import contextvars
import json
import time
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from core.agents.temporary import TemporaryAgent
from core.chat._programmatic_tools import ProgrammaticTools
from core.chat._skill_activation import _active_skill_env_keys
from core.chat._tool_context import (
    ToolDispatchContext as ToolDispatchContext,
)
from core.chat._tool_context import (
    _agent_workspace as _agent_workspace,
)
from core.chat._tool_context import (
    _dispatch_allowed_tools as _dispatch_allowed_tools,
)
from core.chat._tool_context import (
    _resolve_tool_cwd as _resolve_tool_cwd,
)
from core.chat._tool_context import (
    _runtime_allowed_tools as _runtime_allowed_tools,
)
from core.chat._tool_registry import TOOL_REMOVED_ERROR_CODE as TOOL_REMOVED_ERROR_CODE
from core.chat._tool_registry import _EmittingToolRegistry, _leaving_call, _safe_schema_fingerprint
from core.chat._tool_result_projection import (
    _read_media_outputs,
    _tool_display_payload,
)
from core.chat.errors import ChatError
from core.chat.events import _emit_tool_context_event, _timing_payload
from core.chat.messages import ChatMessage, JsonObject, ToolCall, ToolCallRejection
from core.permissions import (
    ApprovalRequirement,
    GrantSuggestion,
    PermissionBoundary,
    permitted_folder_reads,
    run_permission_decision,
    suggest_session_grants,
)
from core.runs import TOOL_CALL_DELTA_EVENT, TOOL_CALL_RESULT_EVENT, TOOL_CALL_STARTED_EVENT
from core.secrets.agent_secrets import EMPTY_MASKER, SecretMasker
from core.sessions.history import skill_tool_activation_name
from core.skills.policy import SkillPackageRef
from core.tools import ToolCall as ScheduledToolCall
from core.tools import (
    ToolContext,
    ToolExecutionConfig,
    ToolExecutor,
    ToolNotAllowedError,
    tool_failure,
)
from core.tools.availability import (
    MEMORY_TOOL_NAME,
    agent_tool_settings,
)
from core.tools.memory import is_memory_read_action
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp
from core.utils.workers import settle_before_cancelling

_LOGGER = get_logger("chat")

# How long tool_result hooks of a finished call may still run after a Run cancel.


async def _session_grant_suggestion(
    boundary: PermissionBoundary, requirements: Sequence[ApprovalRequirement]
) -> GrantSuggestion | None:
    """The rules that would remember an approval for the Session, if any can."""
    if not boundary.restricted:
        return None
    try:
        return await run_permission_decision(lambda: suggest_session_grants(boundary, requirements))
    except OSError, ValueError:
        # The approval stays possible once; only remembering it is not offered.
        _LOGGER.warning("Could not suggest Session permission grants", exc_info=True)
        return None


class ToolRound:
    """Run one Assistant turn's Tool Calls, each as soon as it is known.

    Chat opens a round before the Model request, so a Tool Call the stream has
    completed starts while the Model still writes the rest of its turn
    (:meth:`start`). :meth:`finish` adds the calls that arrived only with the
    end of the response, waits for every call and returns the Tool Results in
    call order. Calls keep the positions they have in the Assistant turn.

    Notes the Tools add are held until :meth:`finish` and then added to the
    Session, so they land after the Assistant turn they belong to even when a
    call finished before that turn was persisted.

    While the Model still writes a call, :meth:`preview` shows it as its Tool
    displays the argument fields completed so far.
    """

    def __init__(
        self,
        context: ToolDispatchContext,
        *,
        assistant_message_id: str | None,
        iteration_number: int,
    ) -> None:
        run = context.run
        session = context.session
        agent = context.agent
        self._context = context
        self._calls: list[ToolCall] = []
        self._rejections: dict[int, ToolCallRejection] = {}
        self._notes: list[str] = []
        self._skill_packages: dict[str, SkillPackageRef] = {}
        self._programmatic: dict[str, ProgrammaticTools] = {}
        self._started_ids: set[str] = set()
        self._preview_fields: dict[str, tuple[str, JsonObject]] = {}
        self._preview_tasks: dict[str, asyncio.Task[None]] = {}
        self._closed = False
        self._registry = _EmittingToolRegistry(
            context.registry,
            run,
            context.extension_registry,
            note_hook=self._notes.append,
            assistant_message_id=assistant_message_id,
            denial_resolver=context.tool_denial_resolver,
            tool_restriction=context.tool_restriction,
            removed_tool_names=context.removed_tool_names,
            rejections=self._rejections,
            result_payloads=context,
            tool_repetition_observer=context.tool_repetition_observer,
        )
        workspace = _agent_workspace(agent, context.data_root)

        async def refresh_ssh_authority(force: bool) -> tuple[PermissionBoundary, JsonObject]:
            assert context.approval_refresh_hook is not None
            try:
                return await context.approval_refresh_hook(force)
            except (ChatError, PermissionError, ValueError) as error:
                # A revoked grant or a changed Project refuses the pending call.
                raise ToolNotAllowedError(str(error)) from error

        async def request_approval(tool_context, reason, requirements, arguments, cwd):
            manager = context.approval_manager
            assert manager is not None
            if tool_context.permissions.refuses_approvals:
                # Refused unasked: only the Run's list of refused accesses learns of it.
                refused = {
                    "tool_call_id": tool_context.tool_call_id,
                    "tool_name": tool_context.tool_name,
                    "requirements": [item.to_payload() for item in requirements],
                }
                await manager.refuse_approval(
                    run,
                    _leaving_call(
                        self._registry.secret_masker_for(tool_context),
                        tool_context.mask_prepared_secrets(refused),
                    ),
                )
                return False
            checked_computer = tool_context.permission_access.computer_id
            computer = requirements[0].computer_id if requirements else checked_computer
            uses_boundary = all(item.computer_id == checked_computer for item in requirements)
            suggestion = (
                await _session_grant_suggestion(tool_context.permissions, requirements)
                if uses_boundary
                else None
            )
            ancestors = (
                await context.approval_ancestors(session.address)
                if context.approval_ancestors is not None
                else []
            )
            payload = {
                "tool_call_id": tool_context.tool_call_id,
                "tool_name": tool_context.tool_name,
                "execution": tool_context.execution,
                "reason": reason,
                "requirements": [item.to_payload() for item in requirements],
                "arguments": arguments,
                "cwd": str(cwd) if cwd is not None else None,
                "session_grant": suggestion.to_dict() if suggestion is not None else None,
            }

            if tool_context.shell_credential_sources:
                payload["shell_credential_sources"] = dict(tool_context.shell_credential_sources)
            safe_payload = _leaving_call(
                self._registry.secret_masker_for(tool_context),
                tool_context.mask_prepared_secrets(payload),
            )
            safe_payload["display_redacted"] = safe_payload != payload
            if safe_payload["session_grant"] != payload["session_grant"]:
                # A masked rule would grant something else than it shows.
                safe_payload["session_grant"] = None
            safe_payload["computer_id"] = computer
            # Navigation identities are system-owned, like the Run's address
            # added by the manager; masking prepared arguments must not change them.
            safe_payload["ancestors"] = [
                {
                    "project_id": address.project_id,
                    "agent_id": address.agent_id,
                    "session_id": address.session_id,
                }
                for address in ancestors
            ]
            checks = [key for item in requirements for key in item.suppression_keys()]
            rejected = [item.suppression_key for item in requirements]

            async def recheck_folder_reads() -> bool:
                boundary, execution = await tool_context.approval_refresh_hook(False)
                if execution.get("computer_id", "server") != tool_context.execution.get(
                    "computer_id", "server"
                ):
                    return False
                return await run_permission_decision(
                    lambda: permitted_folder_reads(boundary, requirements)
                )

            can_recheck = (
                tool_context.approval_refresh_hook is not None
                and uses_boundary
                and all(item.kind == "path" and item.access == "read" for item in requirements)
            )
            return await manager.request_approval(
                run,
                safe_payload,
                checks,
                rejected,
                recheck=recheck_folder_reads if can_recheck else None,
            )

        allowed_skills = getattr(agent, "allowed_skills", ["*"])
        config = ToolExecutionConfig(
            agent_id=run.agent_id,
            session_id=run.session_id,
            session_generation_id=session.generation_id,
            run_id=run.id,
            workspace=workspace,
            vbot_root=context.vbot_root,
            data_root=context.data_root,
            iteration_number=iteration_number,
            agent_model=agent.model,
            agent_thinking_effort=agent.thinking_effort,
            execution_owner=run.execution_owner,
            cwd=None
            if context.ssh_directory
            else _resolve_tool_cwd(context.project_cwd, workspace),
            ssh_directory=context.ssh_directory,
            # The owning run's project rides onto every ToolContext so the
            # subagent tool can inherit it; None keeps the identity path.
            project_id=context.project_id,
            # The run's effective skill project (its working Project) and, in a Librarian
            # Session, the Agent whose Skills it maintains, so the skill tools
            # resolve the same pool the run's catalog advertises.
            skill_project_id=context.skill_project_id,
            working_project_id=run.working_project_id,
            memory_prompt_mode=agent.memory_prompt_mode,
            project_memory_enabled=agent.project_memory_enabled,
            skill_agent_id=getattr(agent, "skill_agent_id", None),
            run_kind=run.run_kind,
            direct_user_input=context.direct_user_input,
            subagent_session=context.subagent_session,
            permissions=context.permissions,
            # Nobody answers a background or Cron Run: its Tools get the plain refusal.
            approval_hook=(
                request_approval
                if context.approval_manager is not None and not run.refuses_approvals
                else None
            ),
            approval_refresh_hook=(
                refresh_ssh_authority
                if context.ssh_directory is not None and context.approval_refresh_hook is not None
                else context.approval_refresh_hook
            ),
            execution=context.execution,
            reply_surface=context.reply_surface,
            allowed_tools=_dispatch_allowed_tools(
                agent,
                context.registry,
                context.tool_restriction,
                base_allowed_tools=context.base_allowed_tools,
                session_tool_grants=context.session_tool_grants,
            ),
            session_tool_grants=context.session_tool_grants,
            allowed_skills=allowed_skills,
            skill_ceiling=getattr(context.skill_registry, "selection_ceiling", None),
            temporary_agent=isinstance(agent, TemporaryAgent),
            skill_env_keys=_active_skill_env_keys(session, context.skill_registry, allowed_skills),
            tool_settings=agent_tool_settings(getattr(agent, "tools", {})),
            delegation_bindings=dict(getattr(agent, "delegation_bindings", {})),
            scoped_delegation_bindings=getattr(agent, "scoped_delegation_bindings", None),
            emit_hook=lambda event_type, payload: _emit_tool_context_event(
                run,
                event_type,
                payload,
            ),
            cancellation_hook=lambda: run.cancel_requested,
            tool_call_cancel_registrar=lambda tool_call_id, callback: run.register_tool_cancel(
                tool_call_id, callback
            ),
            tool_call_cancel_check=lambda tool_call_id: run.tool_call_cancelled(tool_call_id),
            note_hook=self._notes.append,
            skill_activation_hook=self._activate_skill,
            tool_call_result_persisted_registrar=context.register_result_persisted,
            tool_delivery_receipt_registrar=(
                context.register_delivery_receipt if context.allow_owned_effects else None
            ),
            tool_turn_end_registrar=context.request_turn_end,
            tool_result_payload_registrar=context.stage_result_payload,
            input_contracts=context.tool_contracts,
            loadable_tools=context.loadable_tools,
            unloadable_tools=context.unloadable_tools,
            tool_load_registrar=context.record_tool_load,
            worked_paths_registrar=context.record_worked_paths,
            change_tracker=context.change_tracker,
            tool_call_hook=self._call_tool,
        )
        self._config = config
        # Calls run in the context the round was opened in, never in the
        # Model request's scope (its retry ownership belongs to that request).
        self._batch = ToolExecutor(self._registry).start_batch(
            config, context=contextvars.copy_context()
        )

    @property
    def calls(self) -> list[ToolCall]:
        """The calls started so far, in Assistant-turn order."""
        return list(self._calls)

    def start(self, tool_calls: Sequence[ToolCall]) -> None:
        """Start calls at the next positions of the Assistant turn."""
        self._context.run.raise_if_cancelled()
        for tool_call in tool_calls:
            # Its started event carries the display of the final arguments.
            self._started_ids.add(tool_call.id)
            self._preview_fields.pop(tool_call.id, None)
            if (task := self._preview_tasks.pop(tool_call.id, None)) is not None:
                task.cancel()
            index = len(self._calls)
            if tool_call.rejection is not None:
                self._rejections[index] = tool_call.rejection
            self._calls.append(tool_call)
            self._batch.add(
                ScheduledToolCall(
                    id=tool_call.id,
                    name=tool_call.name,
                    arguments=tool_call.arguments,
                )
            )

    def preview(self, tool_call_id: str, name: str, fields: JsonObject) -> None:
        """Show a call the Model is still writing as its Tool displays ``fields``.

        Chat calls this each time a top-level argument field completes. The
        display is built off the stream, one at a time per call from the latest
        fields, and dropped once the call starts or the round closes. The
        fields are already public as the row's preview, so the display adds
        no Session context.
        """
        if self._closed or tool_call_id in self._started_ids:
            return
        self._preview_fields[tool_call_id] = (name, fields)
        if tool_call_id not in self._preview_tasks:
            self._preview_tasks[tool_call_id] = asyncio.create_task(
                self._show_preview(tool_call_id)
            )

    async def _show_preview(self, tool_call_id: str) -> None:
        registry = self._context.registry
        masker = getattr(registry, "secret_masker", None)
        if not isinstance(masker, SecretMasker):
            masker = EMPTY_MASKER
        try:
            while (latest := self._preview_fields.pop(tool_call_id, None)) is not None:
                name, fields = latest
                try:
                    display = await _tool_display_payload(registry, name, fields)
                except Exception:
                    # A preview is optional; the started event shows the call.
                    _LOGGER.debug("Tool preview display failed for %s", name, exc_info=True)
                    continue
                if self._closed or tool_call_id in self._started_ids:
                    return
                if display.get("primary") or display.get("summary"):
                    self._context.run.emit(
                        TOOL_CALL_DELTA_EVENT,
                        {"tool_call_id": tool_call_id, "display": _leaving_call(masker, display)},
                    )
        finally:
            if self._preview_tasks.get(tool_call_id) is asyncio.current_task():
                del self._preview_tasks[tool_call_id]

    async def finish(
        self, remaining: Sequence[ToolCall] = ()
    ) -> tuple[list[ChatMessage], list[JsonObject]]:
        """Start ``remaining``, wait for every call and return ordered Tool Results."""
        self.start(remaining)
        results = await self._batch.results()
        return self._tool_results(list(zip(self._calls, results, strict=True)))

    async def settle_cancelled(self) -> tuple[list[ChatMessage], list[JsonObject]]:
        """Stop the unfinished calls and return the Results of those that finished.

        After a Run cancel, a call that already finished keeps its real Result;
        the calls that did not finish get none and are repaired as missing
        Results in the next request.
        """
        results = await self._batch.settle()
        return self._tool_results(
            [
                (tool_call, result)
                for tool_call, result in zip(self._calls, results, strict=True)
                if result is not None
            ]
        )

    def _activate_skill(
        self, tool_call_id: str, name: str, content: str, package: SkillPackageRef | None
    ) -> bool:
        activated = self._context.session.register_skill_activation(name, content, package)
        if activated and package is not None:
            self._skill_packages[tool_call_id] = package
        return activated

    async def _call_tool(
        self, parent: ToolContext, name: str, arguments: JsonObject, positional: Sequence[Any]
    ) -> JsonObject:
        calls = self._programmatic.get(parent.tool_call_id)
        if calls is None:
            calls = ProgrammaticTools(self._context, self._config, parent)
            self._programmatic[parent.tool_call_id] = calls
        return await calls.call(name, arguments, positional)

    def _tool_results(
        self, completed: list[tuple[ToolCall, JsonObject]]
    ) -> tuple[list[ChatMessage], list[JsonObject]]:
        session = self._context.session
        for note in self._notes:
            session.add_note(note)
        self._notes.clear()
        tool_messages: list[ChatMessage] = []
        media_outputs: list[JsonObject] = []
        registry = self._registry
        for tool_call, result in completed:
            tool_message = ChatMessage.tool(
                tool_call_id=tool_call.id,
                name=tool_call.name,
                content=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                timing=registry.timing_for_call(tool_call.id),
                tool_display=registry.display_for_completed_call(tool_call.id),
            )
            package = self._skill_packages.pop(tool_call.id, None)
            if package is not None and skill_tool_activation_name(tool_message) is not None:
                tool_message = replace(tool_message, skill_package=package)
            tool_messages.append(tool_message)
            media_outputs.extend(
                _read_media_outputs(
                    result, tool_call_id=tool_call.id, tool_message_id=tool_message.id
                )
            )
            media_outputs.extend(
                registry.take_media_for_call(tool_call.id, tool_message_id=tool_message.id)
            )
        return tool_messages, media_outputs

    async def aclose(self) -> None:
        """Cancel every call that has not finished and wait until all settled."""
        self._closed = True
        previews = list(self._preview_tasks.values())
        for task in previews:
            task.cancel()
        await asyncio.gather(*previews, return_exceptions=True)
        await self._batch.aclose()
        for calls in self._programmatic.values():
            await calls.aclose()


async def _fail_tool_calls_without_dispatch(
    context: ToolDispatchContext,
    tool_calls: list[ToolCall],
    *,
    code: str,
    message: str,
    retryable: bool | None = None,
    start_index: int = 0,
) -> list[ChatMessage]:
    """Produce normal correlated failure Results without invoking any handler.

    Chat uses this when the Provider's terminal outcome proves the emitted Tool
    Calls are unsafe to execute. Lifecycle events and canonical envelopes stay
    identical in shape to ordinary dispatch; extensions and handlers are
    deliberately bypassed because no untrusted call may cross the execution
    boundary.
    """

    tool_messages: list[ChatMessage] = []
    for index, tool_call in enumerate(tool_calls, start=start_index):
        started_at = datetime.now(UTC)
        started_perf = time.perf_counter()
        contract = context.tool_contracts.get(tool_call.name)
        fingerprint = (
            contract.schema_fingerprint
            if contract is not None
            else _safe_schema_fingerprint(context.registry, tool_call.name)
        )
        display = await _tool_display_payload(
            context.registry,
            tool_call.name,
            tool_call.arguments,
        )

        async def admitted(call: ToolCall = tool_call, began: datetime = started_at) -> None:
            await context.record_tool_started(call.id, call.name, format_canonical_timestamp(began))
            context.run.record_tool_call(call.name)
            if call.name == MEMORY_TOOL_NAME and not is_memory_read_action(call.arguments):
                context.run.memory_write_called = True

        await settle_before_cancelling(admitted())
        context.run.emit(
            TOOL_CALL_STARTED_EVENT,
            {
                "assistant_message_id": context.session.assistant_message_id,
                "tool_call": {
                    "id": tool_call.id,
                    "index": index,
                    "name": tool_call.name,
                    "arguments": tool_call.arguments,
                },
                "display": display,
                "schema_fingerprint": fingerprint,
            },
        )
        result = tool_failure(code, message, retryable=retryable)
        timing = _timing_payload(context.run, tool_call.id, started_at, started_perf)
        context.run.emit(
            TOOL_CALL_RESULT_EVENT,
            {
                "assistant_message_id": context.session.assistant_message_id,
                "tool_call": {
                    "id": tool_call.id,
                    "index": index,
                    "name": tool_call.name,
                },
                "result": result,
                "display": display,
                "timing": timing,
                "schema_fingerprint": fingerprint,
                "error_code": code,
            },
        )
        tool_messages.append(
            ChatMessage.tool(
                tool_call_id=tool_call.id,
                name=tool_call.name,
                content=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                timing=timing,
                tool_display=display,
            )
        )
    return tool_messages

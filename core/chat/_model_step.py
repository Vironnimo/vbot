"""Materialize Model inputs and prepare completed Assistant persistence boundaries."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from core.chat._request_history import _prepare_request_context
from core.chat._request_images import expand_repeated_images
from core.chat._run_state import RequestState, refresh_run_permissions
from core.chat._step_outcomes import (
    _prepare_assistant_context,
    _prepare_completed_assistant,
    _terminal_outcome_error,
    _with_assistant_output_files,
    _with_offered_tool_names,
)
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.messages import (
    ChatMessage,
    JsonObject,
)
from core.chat.output_files import OutputFileScope
from core.chat.tool_dispatch import ToolDispatchContext, ToolRound
from core.chat.usage import (
    RequestContextEstimate,
)
from core.chat.wire_shaping import (
    extend_request_with_notes,
    mask_request_messages,
)
from core.extensions import HookContext, SessionRequestContext
from core.providers.adapter import (
    ProviderAdapter,
    TerminalOutcome,
)
from core.providers.providers import context_capacity
from core.runs import (
    Run,
)
from core.sessions import (
    DeliveryReceiptWrite,
    SessionAddress,
    SessionReadBatch,
    SessionReadCursor,
    ToolResultFacts,
    project_tool_context_id,
)

if TYPE_CHECKING:
    from core.chat._output_speed import OutputTimer
    from core.chat._request_builder import RequestBuilder
    from core.chat._run_state import ChatLoopDependencies, _ModelTarget, _RunExecutionContext
    from core.usage import CacheProbe


def _take_cache_probe(
    context: _RunExecutionContext, target: _ModelTarget, request_context_usage: JsonObject
) -> CacheProbe | None:
    """Learn only when the previous measurement still applies to the sent request."""
    probe, context.cache_probe = context.cache_probe, None
    # The Context anchor checks route, scope, System Prompt and Tools and ends
    # at a checkpoint. Image retirement can also rewrite the old prefix.
    if (
        probe is None
        or probe.provider != target.provider_id
        or probe.prefix_tokens != request_context_usage.get("provider_input_tokens")
        or context.image_budget.has_unsaved_pins
    ):
        return None
    return probe


class ModelStepBoundary:
    """Keep request hooks and completed Assistant accounting outside loop policy."""

    def __init__(self, dependencies: ChatLoopDependencies, requests: RequestBuilder) -> None:
        self._dependencies = dependencies
        self._requests = requests

    @asynccontextmanager
    async def _assistant_persistence_boundary(
        self,
        run: Run,
        *,
        project_id: str | None,
        preserve_after_cancel: bool,
    ) -> AsyncIterator[None]:
        """Acquire the Session lock without losing already streamed readable output."""
        write_lock = self._dependencies.sessions.write_lock(
            SessionAddress(project_id=project_id, agent_id=run.agent_id, session_id=run.session_id)
        )
        while True:
            try:
                await write_lock.__aenter__()
                break
            except asyncio.CancelledError:
                if not (preserve_after_cancel and run.cancel_requested):
                    raise
                # Run cancellation is forceful, but this completed readable
                # stream is already visible. Defer that cancellation only until
                # the competing writer releases the append boundary.
        try:
            yield
        finally:
            # The concrete Session lock never suppresses body exceptions and
            # needs no exception details to release its ContextVar ownership.
            await write_lock.__aexit__(None, None, None)

    async def _prepare_model_request(
        self,
        context: _RunExecutionContext,
        target: _ModelTarget,
        state: RequestState,
    ) -> tuple[list[JsonObject], RequestContextEstimate, int | None, int | None]:
        """Apply request hooks, count the selected wire and resolve its current limits."""
        run = context.run
        session = context.session
        messages = state.messages
        tools = state.tools
        # Tool work or Compaction can cross midnight without another Run input.
        date_note = await _CHAT_TRANSFORM_WORKERS.run(
            self._dependencies.local_date_reminder, context.session_snapshot.active_messages
        )
        if date_note is not None:
            note = ChatMessage.note(date_note)
            async with self._dependencies.sessions.write_lock(session.address):
                await context.session_snapshot.append(session, [note])
            arrived, _ = await context.session_snapshot.missing_arrived_notes(
                messages,
                replay_policy=target.replay_policy,
                agent_model=target.model_reference,
                server_files=context.ssh_directory is None,
            )
            extend_request_with_notes(
                messages,
                [*arrived, note],
                context.session_snapshot.active_messages,
                server_files=context.ssh_directory is None,
            )
            context.session_snapshot.forget_arrived_notes()
        extension_registry = self._dependencies.get_extension_registry()
        # The request shares the live message dicts read-only: context hooks
        # receive their own copies, image limiting copies on write, and
        # Provider adapters never mutate the messages they are sent. Image
        # limiting always returns a new list, so later in-place updates of
        # the live list leave this request view unchanged.
        messages_for_request = messages
        if extension_registry is not None and extension_registry.has_context_handlers:
            masker = self._dependencies.secret_masker_for(
                session.address, passed_only=context.subagent_session
            )
            hook_messages = await _CHAT_TRANSFORM_WORKERS.run(expand_repeated_images, messages)
            if masker:
                hook_messages = await _CHAT_TRANSFORM_WORKERS.run(
                    mask_request_messages, hook_messages, masker
                )
            system_contents = [
                message["content"]
                for message in hook_messages
                if message.get("role") == "system" and isinstance(message.get("content"), str)
            ]
            session.begin_defer_notes()
            extension_ctx = HookContext(
                session_id=run.session_id,
                agent_id=run.agent_id,
                run_id=run.id,
                add_note=session.add_note,
            )
            try:
                messages_for_request = await extension_registry.dispatch_context(
                    extension_ctx,
                    messages=hook_messages,
                )
            finally:
                async with self._dependencies.sessions.write_lock(session.address):
                    await context.session_snapshot.flush_deferred_notes(session)
            if masker and system_contents:
                from core.chat._secret_history import restore_secret_catalog

                for message in messages_for_request:
                    if message.get("role") == "system" and isinstance(
                        content := message.get("content"), str
                    ):
                        marked = restore_secret_catalog(content, system_contents)
                        if marked is not content:
                            message["content"] = marked
            if masker:
                from core.chat._secret_history import guard_hook_secret_notices

                guard_hook_secret_notices(hook_messages, messages_for_request)
            # Another writer can commit before the deferred hook notes. Include
            # both in Session order now so replay never inserts a note between them.
            hook_notes = session.drain_pending_notes()
            arrived, _ = await context.session_snapshot.missing_arrived_notes(
                messages,
                replay_policy=target.replay_policy,
                agent_model=target.model_reference,
                server_files=context.ssh_directory is None,
                delivering=hook_notes,
            )
            notes = [*arrived, *hook_notes]
            for request_view in (
                [messages] if messages_for_request is messages else [messages, messages_for_request]
            ):
                extend_request_with_notes(
                    request_view,
                    notes,
                    context.session_snapshot.active_messages,
                    server_files=context.ssh_directory is None,
                )
            context.session_snapshot.forget_arrived_notes()

        if isinstance(target.adapter, ProviderAdapter):
            await target.adapter.refresh_admission_context(target.model_id)

        def prepare_context() -> tuple[
            list[JsonObject], RequestContextEstimate, int | None, int | None
        ]:
            prepared, estimate = _prepare_request_context(
                messages_for_request,
                budget=context.image_budget,
                image_limit=target.max_request_images,
                accounting=context.context_usage,
                target=target,
                tools=tools,
                scope=context.prompt_cache_affinity_id,
            )
            window = self._requests.targets.resolve_context_window(context.agent, target)
            capacity = (
                context_capacity(window, target.adapter.input_token_limit(target.model_id))
                if window is not None
                else None
            )
            return prepared, estimate, window, capacity

        return await _CHAT_TRANSFORM_WORKERS.run(prepare_context)

    async def finish_response(
        self,
        assistant_message: ChatMessage,
        call_id: str | None,
        status: str,
        failure: Exception | Literal["incomplete"],
        timer: OutputTimer,
        *,
        context: _RunExecutionContext,
        target: _ModelTarget,
        messages_for_request: list[JsonObject],
        output_scope: OutputFileScope,
        request_context_usage: JsonObject,
        request_estimate: RequestContextEstimate,
        offered_tool_names: list[str],
        removed_tool_names: frozenset[str],
        tool_round: ToolRound | None,
    ) -> ChatMessage:
        """Settle the attempt with its completed counters before returning the Assistant."""
        recorder = self._dependencies.usage_recorder
        raw_usage = assistant_message.usage
        if recorder is not None and call_id is not None:
            recorder.capture_duration_ms(call_id)
        try:
            started_tool_calls = tool_round.calls if tool_round is not None else []
            assistant_message = _with_offered_tool_names(
                assistant_message,
                offered_tool_names,
                self._dependencies.tools,
                removed=removed_tool_names,
                shell_name=context.ssh_directory.shell_name if context.ssh_directory else None,
            )
            if started_tool_calls:
                # The turn records its started calls exactly as they run.
                later_calls = (assistant_message.tool_calls or [])[len(started_tool_calls) :]
                assistant_message = replace(
                    assistant_message, tool_calls=[*started_tool_calls, *later_calls]
                )
            assistant_message = await _CHAT_TRANSFORM_WORKERS.run(
                _prepare_completed_assistant,
                assistant_message,
                messages_for_request,
                int(request_context_usage["tokens"]),
                self._dependencies.models.pricing_for(target.model_reference),
                timer,
            )
            assistant_message = await _with_assistant_output_files(
                assistant_message,
                run=context.run,
                scope=output_scope,
                preserve_after_cancel=False,
            )
            cache_probe = _take_cache_probe(context, target, request_context_usage)
            if cache_probe is not None and not await _CHAT_TRANSFORM_WORKERS.run(
                context.context_usage.preserves_measured_prefix, request_estimate
            ):
                cache_probe = None
        except BaseException:
            # Local preparation or cancellation cannot erase the Provider's outcome.
            if recorder is not None and call_id is not None:
                await recorder.finish(call_id, raw_usage, status=status, failure=failure)
            raise
        if recorder is not None and call_id is not None:
            usage = await recorder.finish(
                call_id,
                assistant_message.usage,
                status=status,
                failure=failure,
                input_estimate=request_estimate.calibration_sample
                if context.context_usage.calibration is recorder
                else None,
                cache_probe=cache_probe,
            )
            assistant_message = replace(assistant_message, usage=usage)
        return assistant_message

    async def prepare_assistant(
        self,
        context: _RunExecutionContext,
        target: _ModelTarget,
        assistant_message: ChatMessage,
        *,
        terminal_outcome: TerminalOutcome | None,
        messages_for_request: list[JsonObject],
        request_estimate: RequestContextEstimate,
        request_tools: list[JsonObject],
    ) -> tuple[ChatMessage, JsonObject, list[JsonObject], JsonObject, RequestContextEstimate]:
        recorder = self._dependencies.usage_recorder
        calibrated = recorder is not None and context.context_usage.calibration is recorder

        def prepare_with_current_capacity() -> tuple[
            ChatMessage, JsonObject, list[JsonObject], JsonObject, RequestContextEstimate
        ]:
            # Loading a local Model can reveal its actual window during the response.
            return _prepare_assistant_context(
                assistant_message,
                messages_for_request,
                request_estimate,
                replay_policy=target.replay_policy,
                accounting=context.context_usage,
                calibrated=calibrated,
                target=target,
                tools=request_tools,
                scope=context.prompt_cache_affinity_id,
                context_window=self._requests.targets.resolve_context_capacity(
                    context.agent, target
                ),
            )

        if (
            not assistant_message.interrupted
            and _terminal_outcome_error(
                terminal_outcome, has_tool_calls=bool(assistant_message.tool_calls)
            )
            is None
        ):
            budget = context.image_budget

            def record_delivery_and_prepare() -> (
                tuple[ChatMessage, JsonObject, list[JsonObject], JsonObject, RequestContextEstimate]
                | None
            ):
                budget.record_delivered(messages_for_request)
                if budget.has_unsaved_pins:
                    return None
                return prepare_with_current_capacity()

            prepared = await _CHAT_TRANSFORM_WORKERS.run(record_delivery_and_prepare)
            if prepared is not None:
                return prepared
            # A changed pin keeps its own durable boundary before Context preparation.
            await self._requests.persist_image_retirement(context.session, budget)
        return await _CHAT_TRANSFORM_WORKERS.run(prepare_with_current_capacity)

    def tool_context(
        self,
        context: _RunExecutionContext,
        target: _ModelTarget,
        state: RequestState,
        removed_tool_names: frozenset[str],
    ) -> ToolDispatchContext:
        """Materialize the admitted Tool policy and runtime inputs for one Model step."""
        run, agent, session, project_id = (
            context.run,
            context.agent,
            context.session,
            context.project_id,
        )

        async def refresh_approval(force: bool):
            await refresh_run_permissions(self._dependencies, context, force=force)
            return context.permissions, context.execution

        async def guard_tool(tool):
            registry = self._dependencies.get_extension_registry()
            if registry is None:
                raise RuntimeError("Session owner is unavailable")
            return await registry.dispatch_session_before_tool_call(
                context.owner_binding,
                self._dependencies.tools,
                SessionRequestContext(
                    binding=context.owner_binding,
                    run_id=run.id,
                    agent_id=run.agent_id,
                    session_id=run.session_id,
                    execution_owner=run.execution_owner,
                ),
                tool_name=tool.tool_name,
                tool_call_id=tool.tool_call_id,
            )

        return ToolDispatchContext(
            registry=self._dependencies.tools,
            extension_registry=self._dependencies.get_extension_registry(),
            agent=replace(
                agent,
                model=target.model_reference,
                thinking_effort=state.effort.current
                if state.effort is not None
                else agent.thinking_effort,
            ),
            session=session,
            run=run,
            vbot_root=Path(self._dependencies.get_system_prompts().vbot_root),
            data_root=Path(self._dependencies.storage.data_dir),
            project_cwd=context.project_cwd,
            ssh_directory=context.ssh_directory,
            project_id=project_id,
            skill_project_id=context.skill_project_id,
            skill_registry=context.skill_registry,
            reply_surface=context.request.reply_surface,
            subagent_session=context.subagent_session,
            direct_user_input=context.direct_user_input,
            permissions=context.permissions,
            approval_manager=self._dependencies.run_manager,
            approval_ancestors=self._dependencies.subagent_ancestors,
            approval_refresh_hook=refresh_approval,
            execution=context.execution,
            tool_restriction=context.request.tool_restriction,
            tool_denial_resolver=context.request.tool_denial_resolver,
            base_allowed_tools=state.allowed_tool_names,
            session_tool_grants=state.session_tool_grants,
            tool_contracts=state.tool_contracts,
            removed_tool_names=removed_tool_names,
            loadable_tools=state.loadable_tools,
            unloadable_tools=state.unloadable_tools,
            change_tracker=self._dependencies.change_tracker,
            allow_owned_effects=context.request.temporary_binding is not None,
            owner_tool_guard=guard_tool if context.owner_binding is not None else None,
            activity_writer=partial(self._persist_programmatic_activity, context),
            current_skill_context=lambda: (context.skill_project_id, context.skill_registry),
            tool_repetition_observer=partial(
                context.tool_progress.repeated_calls.observe,
                shell_name=context.ssh_directory.shell_name if context.ssh_directory else None,
            ),
        )

    async def _persist_programmatic_activity(
        self,
        context: _RunExecutionContext,
        assistant_message_id: str,
        messages: list[ChatMessage],
        facts: Mapping[str, ToolResultFacts],
        receipts: Sequence[DeliveryReceiptWrite],
        media: list[JsonObject],
    ) -> None:
        """Keep script activity and receipts durable without admitting a Model turn."""
        session = context.session
        messages, _ = await self._requests.media.store_tool_media(messages, media)
        project_ids: list[str] = []
        if context.project_id is None:
            notes: list[ChatMessage] = []
            for message in messages:
                project_id = project_tool_context_id(message)
                if project_id is None:
                    continue
                project_ids.append(project_id)
                data = json.loads(str(message.content))["data"]
                # Loading Project instructions is itself a context effect. Keep
                # its existing fields and body visible without replaying the
                # internal Tool declaration or creating a second instruction text.
                metadata = {key: value for key, value in data.items() if key != "content"}
                body = data.get("content")
                content = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
                if isinstance(body, str) and body:
                    content += "\n\n" + body
                notes.append(ChatMessage.note(content))
            messages = [*messages, *notes]
        binding = context.request.temporary_binding
        async with self._dependencies.sessions.write_lock(session.address):
            if binding is not None and receipts:
                write = partial(
                    self._dependencies.sessions.append_messages_with_receipts_async,
                    binding.address,
                    generation_id=binding.generation_id,
                    owner_name=binding.owner_name,
                    messages=messages,
                    run_id=context.run.id,
                    assistant_message_id=assistant_message_id,
                    tool_results=facts,
                    receipts=receipts,
                )
            else:
                write = partial(
                    session.append_many_async,
                    messages,
                    assistant_message_id=assistant_message_id,
                    tool_results=facts,
                )

            async def write_context(*, since: SessionReadCursor) -> SessionReadBatch | None:
                committed = await write(since=since)
                # The snapshot serializes commit and adoption together: a slow
                # resolver for an earlier Project cannot replace a later load.
                for project_id in project_ids:
                    await self._requests._apply_project_skill_context(context, project_id)
                return committed

            await context.session_snapshot.commit(
                session,
                write_context,
                # Context notes arrive for the next request. The child rows
                # themselves are internal activity, never delivered to the Model.
                written=[message for message in messages if message.role != "note"],
            )

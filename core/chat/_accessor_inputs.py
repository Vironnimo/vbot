"""Durable ordinary Accessor input, using the shared Session store and Run Queue."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext, suppress
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from core.agents import app_chat_profile
from core.chat._queued_input import QueuedChatInput
from core.chat._run_state import _RunRequest, ssh_scope_fields
from core.chat._secret_capture import capture_user_input
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.app_view import app_view_note
from core.chat.content_blocks import ContentBlock, masked_content
from core.chat.errors import ChatError, QueueItemChangedError, QueueItemSteeringError
from core.chat.file_mentions import MentionRead, record_mention_reads
from core.chat.messages import (
    ChatMessage,
    InputOrigin,
    MessageSender,
    ReplySurface,
    _display_content_preview,
    queue_content_is_editable,
)
from core.chat.model_resolution import validate_run_model
from core.computers.ssh import SshDirectory
from core.projects import AgentOverrides
from core.runs import QueuedRunItem, Run, RunAdmission, RunExecutionOwner, RunKind, RunNotFoundError
from core.sessions import (
    AGENT_DEFAULT_PROJECT,
    AccessorInputRecord,
    SessionAddress,
    TemporarySessionBinding,
    WorkingProjectChoice,
)
from core.sessions.errors import AccessorInputConflictError
from core.utils.ids import new_id
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.agents.temporary_execution import TemporaryExecutionGroups
    from core.chat.chat import ChatLoop


@dataclass(frozen=True)
class AccessorChatSubmission:
    """Durable acceptance plus its optional current-process execution projection."""

    record: AccessorInputRecord
    run: Run | None = None
    queued_item: QueuedRunItem | None = None


class AccessorInputs:
    """Chat-owned serialization and recovery; Runs remains the only scheduler."""

    def __init__(self, loop: ChatLoop) -> None:
        self.loop = loop
        self._input_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._session_locks: WeakValueDictionary[SessionAddress, asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._restore_lock = asyncio.Lock()
        self._restored = False

    def _groups(self, binding: TemporarySessionBinding) -> TemporaryExecutionGroups:
        deps = self.loop._dependencies
        registry = deps.get_extension_registry()
        capability = (
            registry.session_capability(binding, deps.tools) if registry is not None else None
        )
        if (
            registry is not None
            and capability is not None
            and capability.runtime is not None
            and capability.runtime.input_policy is not None
        ):
            groups: TemporaryExecutionGroups | None = registry.host_for(
                capability.identity
            ).temporary_agents
            if groups is not None:
                return groups
        raise ChatError("This Session does not accept Chat input.")

    async def chat_owner(self, binding: TemporarySessionBinding) -> RunExecutionOwner:
        try:
            return await self._groups(binding).chat_owner(binding)
        except Exception as error:
            raise ChatError("This Session does not currently accept Chat input.") from error

    async def owned_binding(
        self, address: SessionAddress, owner: RunExecutionOwner
    ) -> TemporarySessionBinding:
        _, binding = await self.loop._dependencies.sessions.get_input_target_async(
            address, expected_generation_id=owner.generation_id
        )
        if binding is None or (binding.owner_name, binding.group_id, binding.participant_id) != (
            owner.extension,
            owner.group_id,
            owner.participant_id,
        ):
            raise ChatError("This input no longer matches the original Session.")
        return binding

    async def _reserve(
        self, address: SessionAddress, input_id: str, working: str | None, owner: RunExecutionOwner
    ) -> Callable[[Run | None], Awaitable[None]] | None:
        binding = await self.owned_binding(address, owner)
        if binding.config.get("working_project_id", address.project_id) != working:
            raise ChatError("This input no longer matches the original Working Project.")
        try:
            groups = self._groups(binding)
        except ChatError:
            # Reload can detach the registration between Queue acceptance and drain.
            return None
        return await groups.reserve_input(binding, owner, input_id)

    async def check_queued_owner(
        self, address: SessionAddress, item: QueuedRunItem
    ) -> TemporarySessionBinding | None:
        if item.admission.reserve_start is None:
            return None
        owner = item.admission.owner
        if owner is not None:
            binding = await self.owned_binding(address, owner)
            if await self.chat_owner(binding) == owner:
                return binding
        raise ChatError("The Extension no longer owns this queued input.")

    async def lookup(
        self, input_id: str, request_hash: str, *, owned_operator: bool = False
    ) -> AccessorChatSubmission | None:
        record = await self.loop._dependencies.sessions.lookup_accessor_input_async(
            input_id, request_hash=request_hash
        )
        if record is not None and record.owned_chat is not None:
            if not owned_operator:
                raise ChatError("Only the user can retry this input.")
            if record.live and record.state not in {"unavailable", "removed"}:
                await self.chat_owner(
                    await self.owned_binding(
                        record.address, RunExecutionOwner(*record.owned_chat, "")
                    )
                )
        return self.project(record) if record is not None else None

    def project(self, record: AccessorInputRecord) -> AccessorChatSubmission:
        manager = self.loop._dependencies.run_manager
        run = None
        if record.live and record.run_id is not None:
            with suppress(RunNotFoundError):
                run = manager.get(record.run_id)
        queued = (
            next(
                (
                    item
                    for address, item in manager.all_queued()
                    if address == record.address and item.item_id == record.queue_id
                ),
                None,
            )
            if record.live and record.state == "queued"
            else None
        )
        if record.live and record.task_input and record.state == "queued" and queued is None:
            # Queue drain installs the Run before Session admission commits its
            # id. A program waiting for this input must still follow that Run.
            address = record.address
            active = manager.active_run(
                project_id=address.project_id,
                agent_id=address.agent_id,
                session_id=address.session_id,
            )
            if (
                active is not None
                and active.accessor_input_id == record.input_id
                and active.expected_session_generation_id == record.generation_id
            ):
                run = active
        return AccessorChatSubmission(record, run=run, queued_item=queued)

    async def submit(
        self,
        agent_id: str,
        content: str | list[ContentBlock],
        *,
        input_id: str,
        request_hash: str,
        fresh_input_id: bool = False,
        owned_operator: bool = False,
        steering: bool = False,
        before_accept: Callable[[], None] | None = None,
        session_id: str | None = None,
        new_session: bool = False,
        agent_overrides: AgentOverrides | None = None,
        run_overrides: AgentOverrides | None = None,
        input_source_id: str | None = None,
        automation_id: str | None = None,
        schedule_scope: str | None = None,
        working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
        ssh_directory: SshDirectory | None = None,
        ephemeral: bool = False,
        fast_mode: bool = False,
        execution: dict[str, Any] | None = None,
        input_origin: InputOrigin | None = None,
        reply_surface: ReplySurface | None = None,
        project_id: str | None = None,
        context_note: str | ChatMessage | None = None,
        ui_context: dict[str, str | list[str]] | None = None,
        sender: MessageSender | None = None,
        expected_generation_id: str | None = None,
        source: SessionAddress | None = None,
        expected_source_generation_id: str | None = None,
        file_reads: Sequence[MentionRead] = (),
    ) -> AccessorChatSubmission:
        await self.restore()
        # Once mutation begins, cancellation waits for both durable acceptance
        # and installation of its live projection. A lost response remains retryable.
        # Keep exact retries atomic even if they name another Session. Different
        # inputs to the same Session retain their admission order.
        async with (
            self._input_locks.setdefault(input_id, asyncio.Lock()),
            self._session_locks.setdefault(
                SessionAddress(project_id, agent_id, session_id), asyncio.Lock()
            )
            if session_id is not None
            else nullcontext(),
        ):
            return await settle_before_cancelling(
                self._submit(
                    agent_id,
                    content,
                    input_id=input_id,
                    request_hash=request_hash,
                    fresh_input_id=fresh_input_id,
                    owned_operator=owned_operator,
                    steering=steering,
                    before_accept=before_accept,
                    session_id=session_id,
                    new_session=new_session,
                    agent_overrides=agent_overrides,
                    run_overrides=run_overrides,
                    input_source_id=input_source_id,
                    automation_id=automation_id,
                    schedule_scope=schedule_scope,
                    working_project_id=working_project_id,
                    ephemeral=ephemeral,
                    ssh_directory=ssh_directory,
                    fast_mode=fast_mode,
                    execution=execution,
                    input_origin=input_origin,
                    reply_surface=reply_surface,
                    project_id=project_id,
                    context_note=context_note,
                    ui_context=ui_context,
                    sender=sender,
                    expected_generation_id=expected_generation_id,
                    source=source,
                    expected_source_generation_id=expected_source_generation_id,
                    file_reads=file_reads,
                )
            )

    async def _submit(
        self,
        agent_id: str,
        content: str | list[ContentBlock],
        *,
        input_id: str,
        request_hash: str,
        fresh_input_id: bool,
        owned_operator: bool,
        steering: bool,
        before_accept: Callable[[], None] | None,
        session_id: str | None,
        new_session: bool,
        agent_overrides: AgentOverrides | None,
        run_overrides: AgentOverrides | None,
        input_source_id: str | None,
        automation_id: str | None,
        schedule_scope: str | None,
        working_project_id: WorkingProjectChoice,
        ssh_directory: SshDirectory | None,
        ephemeral: bool,
        fast_mode: bool,
        execution: dict[str, Any] | None,
        input_origin: InputOrigin | None,
        reply_surface: ReplySurface | None,
        project_id: str | None,
        context_note: str | ChatMessage | None,
        ui_context: dict[str, str | list[str]] | None,
        sender: MessageSender | None,
        expected_generation_id: str | None,
        source: SessionAddress | None,
        expected_source_generation_id: str | None,
        file_reads: Sequence[MentionRead],
    ) -> AccessorChatSubmission:
        from core.chat._session_admission import (
            _NewSession,
            _reject_live_input,
            _stored_working_project,
            discard_new_session,
        )

        if reply_surface is not None and reply_surface.kind == "channel":
            raise ChatError("ordinary Accessor input requires a WebUI, TUI or CLI reply surface")
        if steering and (new_session or expected_generation_id is None):
            raise ChatError("Steering requires an existing Session generation.")
        if not fresh_input_id:
            prior = await self.lookup(input_id, request_hash, owned_operator=owned_operator)
            if prior is not None:
                return prior
        async with self.loop._dependencies.run_manager.prepare_admission(
            agent_id, project_id=project_id, session_id=session_id
        ) as preparation:
            deps = self.loop._dependencies
            resolver, sessions = deps.agent_resolver, deps.sessions
            app_chat_binding = None
            owner = None
            new = (
                _NewSession(
                    session_id=session_id,
                    agent_overrides=agent_overrides or AgentOverrides(),
                    working_project_id=working_project_id,
                    ephemeral=ephemeral,
                    ssh_directory=ssh_directory,
                    fast_mode=fast_mode,
                    execution=execution,
                    actor=f"input:{input_source_id}" if input_source_id else "rpc",
                )
                if new_session
                else None
            )
            if new is None:
                if ssh_directory is not None:
                    raise ChatError("SSH directory selection can accompany only a new Session.")
                if execution is not None:
                    raise ChatError("Computer selection can accompany only a new Session.")
                if session_id is None:
                    raise ChatError("ordinary input requires an existing or explicitly new Session")
                session, binding = await sessions.get_input_target_async(
                    SessionAddress(project_id, agent_id, session_id),
                    expected_generation_id=expected_generation_id,
                )
                if (
                    binding is not None
                    and not binding.config.get("app_chat_profile")
                    and owned_operator
                    and expected_generation_id is not None
                    and not fresh_input_id
                    and sender is None
                    and input_source_id is None
                    and run_overrides is None
                    and source is None
                    and automation_id is None
                    and ui_context is None
                    and agent_overrides is None
                    and not fast_mode
                    and not ephemeral
                    and input_origin != "live_voice"
                    and working_project_id is AGENT_DEFAULT_PROJECT
                ):
                    owner = await self.chat_owner(binding)
                else:
                    app_chat_binding = self.loop._owned_runs.checked_input_binding(
                        binding,
                        allow_app_chat=sender is None
                        and input_source_id is None
                        and run_overrides is None,
                    )
                if app_chat_binding is not None or owner is not None:
                    assert binding is not None
                    if ui_context is not None:
                        view = ui_context["view"]
                        prefix = f"extension:{binding.owner_name}:"
                        if (
                            not isinstance(view, str)
                            or not view.startswith(prefix)
                            or view == prefix
                        ):
                            raise ChatError(
                                "UI context must name a page of this Session's Extension."
                            )
                    agent = await resolver.resolve_temporary_agent_async(
                        session.address,
                        generation_id=binding.generation_id,
                        session=session.address,
                    )
                else:
                    agent = await resolver.resolve_agent_async(
                        project_id, agent_id, session_id=session_id, run_overrides=run_overrides
                    )
                working = await resolver.resolve_working_project_async(
                    project_id, agent, session_id=session_id
                )
            else:
                agent = await resolver.resolve_agent_async(
                    project_id,
                    agent_id,
                    new_session_overrides=new.agent_overrides,
                    run_overrides=run_overrides,
                )
                working = await resolver.resolve_working_project_async(
                    project_id, agent, requested=new.working_project_id
                )
            if (
                ui_context is not None
                and app_chat_binding is None
                and app_chat_profile(agent) is None
            ):
                raise ChatError("UI context requires a specialist app chat")
            await preparation.bind_working_project(working)
            run_kind = (
                RunKind.CRON
                if automation_id
                else RunKind.SESSION_MESSAGE
                if sender and sender.kind == "session"
                else RunKind.USER
            )
            _reject_live_input(agent, run_kind)
            await _CHAT_TRANSFORM_WORKERS.run(validate_run_model, deps, agent)
            session_agent = agent
            if run_overrides is not None and not run_overrides.is_empty:
                session_agent = await resolver.resolve_agent_async(
                    project_id,
                    agent_id,
                    session_id=session_id if new is None else None,
                    new_session_overrides=new.agent_overrides if new else None,
                    require_model=False,
                )
            if new is not None:
                session = await preparation.create_session(
                    sessions,
                    actor=new.actor,
                    run_kind=run_kind if run_kind is RunKind.CRON else None,
                    ssh_directory=new.ssh_directory,
                    metadata={
                        **new.metadata(session_agent, None),
                        **({"input_source_id": input_source_id} if input_source_id else {}),
                    },
                    working_project_id=_stored_working_project(project_id, working),
                )
            elif owner is None:
                await sessions.run_async(
                    resolver.capture_session_settings, session.address, session_agent
                )
            try:
                passed_only = await deps.input_passed_only(session.address)
                if sender is None or sender.kind == "user":
                    content = await capture_user_input(
                        deps, session.address, content, passed_only=passed_only
                    )
                masker = deps.secret_masker_for(session.address, passed_only=passed_only)
                if sender is not None and sender.kind != "user":
                    content = masked_content(content, masker)
            except BaseException:
                if new is not None:
                    preparation.release()
                    await discard_new_session(deps, session)
                raise
            if isinstance(context_note, str):
                # Execution and the crash/terminal fallback share the same Note
                # identity, including when the input append itself never succeeds.
                context_note = ChatMessage.note(masker.mask(context_note)) if context_note else None
            elif context_note is not None and isinstance(context_note.content, str):
                context_note = replace(context_note, content=masker.mask(context_note.content))
            request = _RunRequest(
                content=content,
                automation_id=automation_id,
                extension_app_chat=app_chat_binding is not None,
                owned_chat=owner is not None,
                sender=sender,
                input_origin=input_origin,
                reply_surface=reply_surface,
                context_note=context_note,
                app_view=app_view_note(ui_context, mask=masker.mask)
                if ui_context is not None
                else None,
                run_overrides=run_overrides,
            )
            payload = _payload(request, working)
            if steering:
                if not request.supports_steering:
                    raise ChatError("This input cannot steer a Run.")
                payload["steering"] = True
            if schedule_scope is not None:
                payload["schedule_scope"] = schedule_scope
            if owner is not None:
                payload["owned_chat"] = [
                    owner.extension,
                    owner.group_id,
                    owner.participant_id,
                    owner.generation_id,
                ]
            queue_id = new_id("que")

            record: AccessorInputRecord | None = None

            async def accept() -> None:
                nonlocal record
                if owner is not None:
                    assert binding is not None
                    if await self.chat_owner(binding) != owner:
                        raise ChatError("The Session owner changed during admission.")
                if before_accept is not None:
                    before_accept()
                record, created = await sessions.accept_accessor_input_async(
                    session.address,
                    input_id,
                    request_hash=request_hash,
                    payload=payload,
                    queue_id=queue_id,
                    expected_generation_id=session.generation_id,
                    attachment_ids=_attachment_ids(payload),
                    fallback_input=ChatMessage.from_dict(payload["message"]),
                    fallback_notes=_fallback_notes(payload),
                    source=source,
                    expected_source_generation_id=expected_source_generation_id,
                )
                if not created:
                    raise AccessorInputConflictError("Accessor input id was already accepted")
                record_mention_reads(deps.file_read_state, session.generation_id, file_reads)

            try:
                item = await deps.run_manager.enqueue(
                    session.address,
                    QueuedChatInput(self.loop, request),
                    display_content=_display_content_preview(content),
                    editable=not request.session_message and queue_content_is_editable(content),
                    steerable=request.supports_steering,
                    steering=payload["steering"],
                    admission=RunAdmission(
                        run_kind=run_kind,
                        schedule_id=automation_id,
                        schedule_scope=schedule_scope,
                        run_overrides=run_overrides,
                        contributes_to_agent_activity=automation_id is None,
                        working_project_id=working,
                        expected_session_generation_id=session.generation_id,
                        accessor_input_id=input_id,
                        owner=owner,
                        reserve_start=partial(self._reserve, session.address, input_id, working)
                        if owner is not None
                        else None,
                    ),
                    item_id=queue_id,
                    persist_input=accept,
                )
            except BaseException:
                # No accepted receipt: roll back only our still-unused new Session.
                if new is not None:
                    receipt = record or await sessions.lookup_accessor_input_async(input_id)
                    if receipt is None or receipt.generation_id != session.generation_id:
                        preparation.release()
                        await discard_new_session(deps, session)
                raise
            assert record is not None
            if item.future.done() and not item.future.cancelled():
                run = item.future.result()
                try:
                    await run.wait_admitted()
                except BaseException:
                    await sessions.withdraw_unadmitted_accessor_input(session.address, input_id)
                    raise
                return AccessorChatSubmission(
                    replace(record, state="started", run_id=run.id, run_status=run.status.value),
                    run=run,
                )
            return AccessorChatSubmission(record, queued_item=item)

    async def restore(self) -> None:
        async with self._restore_lock:
            if not self._restored:
                sessions = self.loop._dependencies.sessions
                self._install(await sessions.run_async(self._recover))

    def prepare(self) -> None:
        if not self._restored:
            self._install(self._recover())

    def _recover(self) -> list[tuple[AccessorInputRecord, _RunRequest]]:
        return self.loop._dependencies.sessions.recover_accessor_inputs(_request)

    def _install(self, prepared: list[tuple[AccessorInputRecord, _RunRequest]]) -> None:
        if self._restored:
            return
        event_loop = asyncio.get_running_loop()
        prepared.sort(key=lambda pair: not bool(pair[0].payload.get("steering")))
        inputs: list[tuple[SessionAddress, QueuedRunItem]] = []
        for record, request in prepared:
            assert request.content is not None
            inputs.append(
                (
                    record.address,
                    QueuedRunItem(
                        item_id=record.queue_id,
                        display_content=_display_content_preview(request.content),
                        executor=QueuedChatInput(self.loop, request),
                        internal=False,
                        future=event_loop.create_future(),
                        editable=not request.session_message
                        and queue_content_is_editable(request.content),
                        steerable=request.supports_steering,
                        steering=bool(record.payload.get("steering")),
                        admission=RunAdmission(
                            schedule_id=request.automation_id,
                            schedule_scope=record.payload.get("schedule_scope"),
                            run_overrides=request.run_overrides,
                            contributes_to_agent_activity=request.automation_id is None,
                            run_kind=RunKind.CRON
                            if request.automation_id
                            else RunKind.SESSION_MESSAGE
                            if request.session_message
                            else RunKind.USER,
                            working_project_id=record.payload.get("working_project_id"),
                            expected_session_generation_id=record.generation_id,
                            accessor_input_id=record.input_id,
                            owner=RunExecutionOwner(*record.owned_chat, "")
                            if record.owned_chat
                            else None,
                            reserve_start=partial(
                                self._reserve,
                                record.address,
                                record.input_id,
                                record.payload.get("working_project_id"),
                            )
                            if record.owned_chat
                            else None,
                        ),
                        created_at=record.created_at,
                    ),
                )
            )
        self.loop._dependencies.run_manager.restore_queued_inputs(inputs)
        self._restored = True

    async def remove(self, address: SessionAddress, item_id: str) -> bool:
        manager = self.loop._dependencies.run_manager
        async with manager.queued_input_mutation(address):

            async def change() -> bool:
                item = self._item(address, item_id)
                if item is None:
                    return False
                if item.parked and (owner := item.admission.owner) is not None:
                    # Withdrawal by the operator needs the exact original binding,
                    # even when the owner is offline and cannot grant execution.
                    await self.owned_binding(address, owner)
                else:
                    await self.check_queued_owner(address, item)
                if item.steering_in_flight:
                    raise QueueItemSteeringError(
                        "queued item is being delivered into the running Run "
                        "and can no longer be removed"
                    )
                if item.admission.accessor_input_id is not None:
                    await self.loop._dependencies.sessions.remove_accessor_input_async(
                        address, item.admission.accessor_input_id
                    )
                return manager.remove_queued(
                    address.agent_id, address.session_id, item_id, project_id=address.project_id
                )

            return await settle_before_cancelling(change())

    async def steer(self, address: SessionAddress, item_id: str) -> QueuedRunItem:
        manager = self.loop._dependencies.run_manager
        async with manager.queued_input_mutation(address):

            async def change() -> QueuedRunItem:
                item = self._item(address, item_id)
                if item is None:
                    raise RunNotFoundError(f"queued item not found: {item_id}")
                await self.check_queued_owner(address, item)
                if not manager.can_steer(
                    item,
                    manager.active_run(
                        agent_id=address.agent_id,
                        session_id=address.session_id,
                        project_id=address.project_id,
                    ),
                ):
                    raise ChatError("this queued input cannot steer a Run")
                if item.steering_in_flight:
                    raise QueueItemSteeringError("queued input is already being delivered")
                patch: dict[str, Any] = {"steering": True}
                executor = item.executor
                if isinstance(executor, QueuedChatInput):
                    authority = await executor.check_target(address, "steer")
                    if authority != executor.request.ssh_authority:
                        request = replace(executor.request, **ssh_scope_fields(authority))
                        executor = replace(executor, request=request)
                        patch.update(
                            allow_ssh=request.allow_ssh,
                            ssh_target=request.ssh_target.to_dict() if request.ssh_target else None,
                        )
                if item.admission.accessor_input_id is not None:
                    await self.loop._dependencies.sessions.update_accessor_input_async(
                        address, item.admission.accessor_input_id, payload_patch=patch
                    )
                # We hold the Queue lock and already accepted this selection.
                # If the Run ended during the write, this input leads the next turn.
                item.executor = executor
                manager.commit_steering_selection(address, item)
                return item

            return await settle_before_cancelling(change())

    def _edit_executor(self, item: QueuedRunItem) -> QueuedChatInput:
        executor = item.executor
        if not isinstance(executor, QueuedChatInput) or executor.loop is not self.loop:
            raise ChatError("queued item is not an editable chat request")
        return executor

    async def _validate_edit(self, address: SessionAddress, item: QueuedRunItem) -> None:
        """Resolve the target before taking the Queue lock. Another edit can still win."""
        executor = self._edit_executor(item)
        await executor.check_target(address, "edit")
        deps = self.loop._dependencies
        resolver = deps.agent_resolver
        if executor.request.owned_chat or executor.request.extension_app_chat:
            if executor.request.owned_chat:
                binding = await self.check_queued_owner(address, item)
                assert binding is not None
            else:
                binding = await executor.app_chat_binding(
                    address, item.admission.expected_session_generation_id
                )
            agent = await resolver.resolve_temporary_agent_async(
                address, generation_id=binding.generation_id, session=address
            )
        else:
            agent = await resolver.resolve_agent_async(
                address.project_id,
                address.agent_id,
                session_id=address.session_id,
                run_overrides=executor.request.run_overrides,
            )
        await _CHAT_TRANSFORM_WORKERS.run(validate_run_model, deps, agent)
        await deps.sessions.get_async(address)

    async def update(
        self,
        address: SessionAddress,
        item_id: str,
        content: str | list[ContentBlock],
        *,
        input_origin: InputOrigin | None,
        reply_surface: ReplySurface | None,
        file_reads: Sequence[MentionRead],
        expected_content: str | None,
    ) -> bool:
        item = self._item(address, item_id)
        if item is None:
            return False
        await self._validate_edit(address, item)

        manager = self.loop._dependencies.run_manager
        async with manager.queued_input_mutation(address):

            async def change() -> bool:
                current = self._item(address, item_id)
                if current is not item:
                    return False
                if current.steering:
                    raise QueueItemSteeringError(
                        "queued item is selected for steering and can no longer be edited"
                    )
                if not current.editable:
                    return False
                if expected_content is not None and current.display_content != expected_content:
                    raise QueueItemChangedError("The queued message changed since editing began.")
                await self.check_queued_owner(address, current)
                if current.admission.reserve_start is not None and input_origin == "live_voice":
                    raise ChatError("A Live relay cannot edit this queued input.")
                current_executor = self._edit_executor(current)
                safe_content = await capture_user_input(self.loop._dependencies, address, content)
                replacement = current_executor.with_edited_content(
                    safe_content, input_origin, reply_surface
                )
                if current.admission.accessor_input_id is not None:
                    payload = _payload(replacement.request, current.admission.working_project_id)
                    await self.loop._dependencies.sessions.update_accessor_input_async(
                        address,
                        current.admission.accessor_input_id,
                        payload_patch=payload,
                        attachment_ids=_attachment_ids(payload),
                        fallback_input=ChatMessage.from_dict(payload["message"]),
                        fallback_notes=_fallback_notes(payload),
                    )
                updated = manager.update_queued(
                    address.agent_id,
                    address.session_id,
                    item_id,
                    replacement,
                    _display_content_preview(safe_content),
                    project_id=address.project_id,
                    editable=queue_content_is_editable(safe_content),
                )
                if updated:
                    record_mention_reads(
                        self.loop._dependencies.file_read_state,
                        current.admission.expected_session_generation_id,
                        file_reads,
                    )
                return updated

            return await settle_before_cancelling(change())

    def _item(self, address: SessionAddress, item_id: str) -> QueuedRunItem | None:
        return next(
            (
                item
                for item in self.loop._dependencies.run_manager.list_queued(
                    address.agent_id, address.session_id, project_id=address.project_id
                )
                if item.item_id == item_id
            ),
            None,
        )


def _payload(request: _RunRequest, working_project_id: str | None) -> dict[str, Any]:
    assert request.content is not None
    note = request.context_note
    return {
        "format_version": 1,
        **({"automation_id": request.automation_id} if request.automation_id else {}),
        "allow_ssh": request.allow_ssh,
        "ssh_target": request.ssh_target.to_dict() if request.ssh_target else None,
        "message": ChatMessage.user(
            request.content, input_origin=request.input_origin, sender=request.sender
        ).to_dict(),
        "reply_surface": request.reply_surface.kind if request.reply_surface is not None else None,
        "context_note": note.to_dict() if isinstance(note, ChatMessage) else note,
        **({"app_view": request.app_view.to_dict()} if request.app_view is not None else {}),
        "working_project_id": working_project_id,
        **({"extension_app_chat": True} if request.extension_app_chat else {}),
        "steering": request.session_message,
        **(
            {"run_overrides": request.run_overrides.as_dict()}
            if request.run_overrides is not None
            else {}
        ),
    }


def _request(record: AccessorInputRecord) -> _RunRequest:
    payload = record.payload
    version = payload.get("format_version")
    if type(version) is not int or version != 1:
        raise ChatError("unsupported accepted-input payload version")
    for flag in ("steering", "allow_ssh", "extension_app_chat"):
        if flag in payload and not isinstance(payload[flag], bool):
            raise ChatError(f"accepted input has an invalid {flag} flag")
    working = payload.get("working_project_id")
    if working is not None and not isinstance(working, str):
        raise ChatError("accepted input has an invalid Working Project")
    message = ChatMessage.from_dict(payload["message"])
    if message.role != "user":
        raise ChatError("accepted input must contain a User message")
    surface = ReplySurface.from_accessor_kind(payload.get("reply_surface"))
    if surface is None and payload.get("reply_surface") is not None:
        raise ChatError("accepted input has an invalid reply surface")
    note = payload.get("context_note")
    if isinstance(note, str):
        # Older accepted inputs kept text here and the prepared Note only in
        # their canonical fallback. Reuse that identity when restoring them.
        note = next((saved for saved in record.fallback_notes if saved.content == note), note)
    elif isinstance(note, dict):
        note = ChatMessage.from_dict(note)
        if note.role != "note":
            raise ChatError("accepted input has an invalid context Note")
    elif note is not None:
        raise ChatError("accepted input has an invalid context Note")
    app_view = ChatMessage.from_dict(payload["app_view"]) if "app_view" in payload else None
    if app_view is not None and app_view.role != "note":
        raise ChatError("accepted input has an invalid app view Note")
    if record.owned_chat is not None and (
        record.task_input
        or message.sender is not None
        or message.input_origin == "live_voice"
        or payload.get("extension_app_chat")
        or payload.get("automation_id") is not None
        or "run_overrides" in payload
        or app_view is not None
    ):
        raise ChatError("Invalid owned Chat input")
    return _RunRequest(
        content=message.content,
        owned_chat=record.owned_chat is not None,
        automation_id=payload.get("automation_id"),
        # Older Task input receipts could record an unrestricted caller. A program
        # may resume remote work only with an explicitly captured directory.
        allow_ssh=payload.get("allow_ssh") is True
        and (not record.task_input or payload.get("ssh_target") is not None),
        ssh_target=SshDirectory.from_dict(payload["ssh_target"])
        if payload.get("ssh_target") is not None
        else None,
        extension_app_chat=payload.get("extension_app_chat") is True,
        run_overrides=AgentOverrides.from_stored(payload["run_overrides"])
        if "run_overrides" in payload
        else None,
        sender=message.sender,
        input_origin=message.input_origin,
        reply_surface=surface,
        context_note=note,
        app_view=app_view,
    )


def _attachment_ids(payload: dict[str, Any]) -> tuple[str, ...]:
    content = payload["message"]["content"]
    return (
        tuple(
            dict.fromkeys(
                block["attachment_id"]
                for block in content
                if isinstance(block, dict) and isinstance(block.get("attachment_id"), str)
            )
        )
        if isinstance(content, list)
        else ()
    )


def _fallback_notes(payload: dict[str, Any]) -> tuple[ChatMessage, ...]:
    notes: list[ChatMessage] = []
    note = payload.get("context_note")
    if isinstance(note, str):
        notes.append(ChatMessage.note(note))
    elif isinstance(note, dict):
        notes.append(ChatMessage.from_dict(note))
    if "app_view" in payload:
        notes.append(ChatMessage.from_dict(payload["app_view"]))
    return tuple(notes)

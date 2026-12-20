"""Pinned prompt, history, media and Model-route request construction."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any

from core.agents import skill_subject_id
from core.chat._effort_epoch import (
    EffortPin,
    thinking_effort,
)
from core.chat._prompt_block_epoch import (
    PromptBlockPin,
    ensure_prompt_block_pin,
    plan_prompt_block_change,
)
from core.chat._request_history import (
    _prepare_request_messages,
)
from core.chat._request_media import RequestMedia
from core.chat._request_targets import RequestTargets
from core.chat._request_tool_catalog import RequestToolCatalog
from core.chat._run_permissions import (
    PERMISSIONS_BLOCK_ID,
    describe_permissions_change,
    permissions_prompt_block,
)
from core.chat._run_state import RequestBuildInputs, _RequestState
from core.chat._secret_history import with_secret_catalog
from core.chat._tool_epoch import (
    LiveToolCatalog,
    ToolEpochPin,
)
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.block_resolver import ContentBlockResolver
from core.chat.errors import ChatError
from core.chat.messages import (
    ChatMessage,
    JsonObject,
)
from core.chat.model_resolution import (
    _model_family,
    _model_input_modalities,
)
from core.chat.wire_shaping import (
    PINNED_IMAGE_DELIVERY_SLOT,
    PINNED_IMAGE_RETIREMENT_SLOT,
    RequestImageBudget,
    _restore_in_run_assistant_reasoning,
)
from core.extensions import invoke_extension_handler
from core.projects import ProjectError
from core.prompts import BLOCK_KIND_DATA, BlockDefinition
from core.prompts.pinned_context import (
    PINNED_DYNAMIC_BLOCKS_SLOT,
    PINNED_THINKING_EFFORT_SLOT,
    PINNED_TOOL_DEFINITIONS_SLOT,
    stamp_prompt_files_read,
)
from core.sessions import (
    SKILL_AVAILABLE_NOTE_PREFIX,
    ChatSession,
    PromptPinCandidate,
    PromptStateSnapshot,
    SeenSkillsUpdate,
    SessionAddress,
)
from core.skills.skills import SkillRegistry
from core.tools.file_state import FileRead
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.chat._run_state import ChatLoopDependencies, _RunExecutionContext
    from core.chat.request_runner import WireRequestRunner

from core.chat._request_epoch import (
    _fold_prompt_epoch,
    _live_session_tool_grants,
    _withheld_session_tools,
)

_LOGGER = get_logger("chat")


SKILL_AVAILABLE_NEW_SKILLS_HEADER = (
    "New skills are now available to you. Load one by name with the `skill` tool when relevant:"
)


@dataclass(frozen=True)
class _SkillAnnouncement:
    """A newly-available-Skill note and the seen-Skill change it commits with."""

    note: str | None = None
    record_seen: SeenSkillsUpdate | None = None


class RequestBuilder:
    """Build Chat requests from canonical history, pinned prompts and Model routes."""

    def __init__(
        self,
        dependencies: ChatLoopDependencies,
        wire_requests: WireRequestRunner,
        attachment_resolver: ContentBlockResolver | None,
    ) -> None:
        self._dependencies = dependencies
        self._wire_requests = wire_requests
        self.media = RequestMedia(attachment_resolver, dependencies.sessions)
        self.targets = RequestTargets(
            dependencies,
            max_image_bytes=attachment_resolver.max_image_bytes if attachment_resolver else None,
        )

        self.tool_catalog = RequestToolCatalog(dependencies, self.targets)

    async def _apply_project_skill_context(
        self,
        context: _RunExecutionContext,
        project_id: str,
    ) -> None:
        """Make one explicitly loaded Project's Skills active for an Identity Run.

        The Project Tool Result remains the sole persisted context carrier. This
        updates only the Run-local Skill resolver used by activation and Tool
        dispatch; the current prompt-epoch Skill catalog and therefore the System Prompt
        remain unchanged.
        """
        registry = await _CHAT_TRANSFORM_WORKERS.run(
            self.resolve_activation_skills,
            project_id,
            skill_subject_id(context.agent),
            context.session.address,
        )
        context.skill_project_id = project_id
        from core.chat._run_state import owned_skill_registry

        context.skill_registry = owned_skill_registry(registry, context.owner_binding)

    def resolve_activation_skills(
        self, project_id: str | None, identity_agent_id: str | None, address: SessionAddress
    ) -> SkillRegistry:
        """Resolve the activation registry without substituting another Project's Skills."""
        try:
            return self._dependencies.resolve_skills(project_id, identity_agent_id)
        except (ProjectError, OSError) as error:
            if project_id is None or identity_agent_id is None:
                raise
            _LOGGER.warning(
                "Loaded Project Skill context is unavailable (agent=%s session=%s project=%s): %s",
                address.agent_id,
                address.session_id,
                project_id,
                error,
            )
            # Keep the selected Project for the next lookup. Falling back here can
            # activate a same-named Skill from a different Project or private home.
            return SkillRegistry({}, environment={})

    @staticmethod
    def available_skill_names(agent: Any, skill_registry: SkillRegistry) -> list[str]:
        """Return the currently advertised Skill names."""
        allowed_skills = getattr(agent, "allowed_skills", None)
        allowed = ["*"] if allowed_skills is None else allowed_skills
        return sorted(str(skill.name) for skill in skill_registry.filter_allowed(allowed))

    def _plan_skill_announcement(
        self,
        seen: frozenset[str] | None,
        agent: Any,
        skill_registry: SkillRegistry,
    ) -> _SkillAnnouncement:
        """Plan the note for Skills that became available during this prompt epoch.

        The Session's ``<available_skills>`` block stays pinned between Compactions,
        so a Skill that becomes available mid-epoch does not change the prompt. The
        plan is a one-time ``<system-reminder>`` note for each newly available+allowed
        Skill, leaving the cached prefix untouched. Additions only - a Skill that
        becomes unavailable is not announced. The first Run and every successful
        Compaction seed the baseline from the catalog without announcing it. The diff
        uses the registry already resolved for this Run, so it is an in-memory set
        comparison against one stored value rather than another scan.

        Nothing is written here: the caller commits ``record_seen`` in the same
        transaction as the note, so a Skill is marked seen exactly when its
        announcement persists. A Session without a seen set records the whole
        catalog as its baseline instead.
        """
        available_names = self.available_skill_names(agent, skill_registry)
        allowed_skills = getattr(agent, "allowed_skills", None)
        allowed = ["*"] if allowed_skills is None else allowed_skills
        available = {
            str(skill.name): str(skill.description)
            for skill in skill_registry.filter_allowed(allowed)
        }
        baseline = tuple(available_names)
        if seen is None:
            return _SkillAnnouncement(record_seen=SeenSkillsUpdate(baseline))
        new_names = sorted(set(available) - seen)
        if not new_names:
            return _SkillAnnouncement()
        lines = [SKILL_AVAILABLE_NEW_SKILLS_HEADER]
        lines.extend(f"- {name}: {available[name]}" for name in new_names)
        return _SkillAnnouncement(
            note=SKILL_AVAILABLE_NOTE_PREFIX + "\n".join(lines),
            record_seen=SeenSkillsUpdate(baseline, tuple(new_names)),
        )

    async def plan_prompt_block_change(
        self, context: _RunExecutionContext, *, only: Collection[str] | None = None
    ) -> str | None:
        """Return the note telling the Model which pinned prompt blocks changed, if any.

        The System Prompt keeps showing the prompt epoch's pinned Tool and Extension
        block texts. This compares a live render of those blocks with what the
        Model knows of them (the pin plus the epoch's earlier notes in the Run's
        snapshot) and returns one note for every change, which the Run persists
        with its input. ``None`` when the Session has no pins yet or nothing changed.
        *only* compares just those block ids: a Run whose Permission Boundary
        changed tells the Model at its next request (:meth:`plan_permissions_change`).
        """
        inputs = RequestBuildInputs.from_context(context, context.primary_target)
        failed_blocks: set[str] = set()
        # A live comparison follows the same epoch as the request the Model saw.
        # Pins without an order still need the full Session inventory for migration.
        state = context.request_state
        pin = state.prompt_blocks if state else None
        snapshot = context.initial_prompt_state
        if pin is None and snapshot is not None and PINNED_DYNAMIC_BLOCKS_SLOT not in snapshot.pins:
            return None
        session_blocks = await self._session_prompt_blocks(
            inputs,
            only=only if pin is not None and pin.order else None,
            failed_blocks=failed_blocks,
        )
        read_paths: list[FileRead] = []
        note = await _CHAT_TRANSFORM_WORKERS.run(
            self._plan_prompt_block_change,
            context.agent,
            context.session.address,
            inputs,
            context.session_snapshot.active_messages,
            session_blocks,
            failed_blocks,
            read_paths,
            only,
            state,
            snapshot,
        )
        if read_paths:
            await _CHAT_TRANSFORM_WORKERS.run(
                stamp_prompt_files_read,
                self._dependencies.file_read_state,
                context.session.generation_id,
                read_paths,
            )
        return note

    def _plan_prompt_block_change(
        self,
        agent: Any,
        address: SessionAddress,
        inputs: RequestBuildInputs,
        messages: list[ChatMessage],
        session_blocks: Sequence[BlockDefinition],
        failed_blocks: set[str],
        read_paths: list[FileRead],
        only: Collection[str] | None,
        state: _RequestState | None,
        snapshot: PromptStateSnapshot | None,
    ) -> str | None:
        tool_pin: ToolEpochPin | None
        if state is not None and state.tool_epoch is not None:
            pin = state.prompt_blocks
            tool_pin = state.tool_epoch.pin
            effort_pin = state.effort.pin if state.effort else None
        else:
            snapshot = snapshot or self._dependencies.sessions.prompt_state_snapshot(address)
            pin = PromptBlockPin.from_payload(snapshot.pins.get(PINNED_DYNAMIC_BLOCKS_SLOT))
            tool_pin = ToolEpochPin.from_payload(snapshot.pins.get(PINNED_TOOL_DEFINITIONS_SLOT))
            effort_pin = EffortPin.from_payload(snapshot.pins.get(PINNED_THINKING_EFFORT_SLOT))
        if pin is None or tool_pin is None:
            return None
        render_inputs = self._block_render_inputs(
            inputs, tool_pin, prompt_effort=effort_pin.effort if effort_pin is not None else None
        )
        agent = inputs.prompt_agent(agent)
        # Complete an older partial inventory before comparing it with live
        # state, so an already visible static block is not announced as new.
        if not pin.order:
            pin = self._prompt_block_pin(
                agent,
                address,
                render_inputs,
                fresh=False,
                snapshot=snapshot,
                session_blocks=session_blocks,
                read_paths=read_paths,
            )
        live = self._dependencies.get_system_prompts().render_dynamic_blocks(
            agent,
            block_ids=only,
            request_block_definitions=session_blocks,
            failed_blocks=failed_blocks,
            **render_inputs,
        )
        change = plan_prompt_block_change(
            pin,
            messages,
            live,
            unavailable=failed_blocks,
            describe={PERMISSIONS_BLOCK_ID: describe_permissions_change},
            only=only,
        )
        return None if change is None else change.note_content()

    async def plan_permissions_change(self, context: _RunExecutionContext) -> str | None:
        """The note telling the Model that its Permission Boundary changed during the Run.

        The boundary applies at once (``refresh_run_permissions``); the
        ``core:permissions`` text would otherwise reach the Model only at the
        next Run, after Tool rounds it planned under the old rules.
        """
        return await self.plan_prompt_block_change(context, only=(PERMISSIONS_BLOCK_ID,))

    async def _session_prompt_blocks(
        self,
        inputs: RequestBuildInputs,
        *,
        only: Collection[str] | None = None,
        failed_blocks: set[str] | None = None,
    ) -> tuple[BlockDefinition, ...]:
        """Render temporary Session contributions for snapshots and change notes.

        The Run's ``core:permissions`` block joins them: like them it follows the
        Run, not the prompt layout, and is pinned per prompt epoch.
        """
        blocks: list[BlockDefinition] = []
        if inputs.permissions is not None and (only is None or PERMISSIONS_BLOCK_ID in only):
            blocks.append(permissions_prompt_block(inputs.permissions))
        binding = inputs.temporary_binding
        if binding is None:
            return tuple(blocks)
        registry = self._dependencies.get_extension_registry()
        capability = (
            registry.session_capability(binding, self._dependencies.tools)
            if registry is not None
            else None
        )
        if capability is None or registry is None:
            raise ChatError(
                "This Session has an invalid configuration. "
                "Ask the user to check it through its Extension."
            )
        for declaration in capability.prompt_blocks:
            block_id = f"extension_session:{declaration.slug}"
            if only is not None and block_id not in only:
                continue
            try:
                rendered = await invoke_extension_handler(
                    declaration.render, binding, extension_name=capability.identity.name
                )
            except Exception:
                _LOGGER.warning("Session prompt block %r failed", declaration.slug, exc_info=True)
                if failed_blocks is not None:
                    failed_blocks.add(block_id)
                continue
            if isinstance(rendered, str):
                blocks.append(
                    BlockDefinition(
                        id=block_id,
                        owner="always",
                        kind=BLOCK_KIND_DATA,
                        default_text=rendered.strip(),
                        default_rank=10_000,
                    )
                )
            elif failed_blocks is not None:
                failed_blocks.add(block_id)
        if not registry.is_registration_current(capability.identity):
            raise ChatError(
                "This Session has an invalid configuration. "
                "Ask the user to check it through its Extension."
            )
        return tuple(blocks)

    def _block_render_inputs(
        self,
        inputs: RequestBuildInputs,
        tool_pin: ToolEpochPin,
        *,
        prompt_effort: str | None = None,
    ) -> dict[str, Any]:
        """The System Prompt inputs dynamic blocks render from, for builds and pins alike."""
        return {
            "project_context": inputs.project_context,
            "ssh_directory": inputs.ssh_directory,
            "working_project_context": inputs.working_project_context,
            "soul_context": inputs.soul_context,
            "memory_files_context": inputs.memory_files_context,
            "agent_project_id": inputs.agent_project_id,
            "subagent_session": inputs.subagent_session,
            "skill_registry": inputs.skill_registry,
            "skill_catalog": inputs.skill_catalog,
            "thinking_effort": prompt_effort,
            "model_direct_inputs": inputs.model_direct_inputs,
            "effective_tool_definitions": tool_pin.definitions,
            "on_demand_tools": tool_pin.on_demand,
            "tool_groups": tool_pin.tool_groups,
        }

    def _prompt_block_pin(
        self,
        agent: Any,
        address: SessionAddress,
        render_inputs: Mapping[str, Any],
        *,
        fresh: bool,
        snapshot: PromptStateSnapshot | None,
        session_blocks: Sequence[BlockDefinition],
        read_paths: list[FileRead],
    ) -> PromptBlockPin:
        """Return the prompt epoch's immutable block inventory, texts and layout order.

        A *fresh* pin starts a new epoch from the blocks as they render now; the
        caller persists it (Compaction commit).
        """
        system_prompts = self._dependencies.get_system_prompts()
        captured: PromptBlockPin | None = None
        captured_reads: list[FileRead] = []

        def render(previous: PromptBlockPin | None) -> PromptBlockPin:
            nonlocal captured
            order: list[str] = []
            existing_includes = previous.workspace_includes if previous is not None else None
            includes = dict(existing_includes or {})
            blocks = system_prompts.render_dynamic_blocks(
                agent,
                block_ids=() if previous is not None and previous.order else None,
                skip=previous.blocks.keys() if previous is not None else (),
                static_contributions_only=previous is not None,
                workspace_includes=includes if existing_includes is None else None,
                block_order=order,
                request_block_definitions=session_blocks,
                read_paths=captured_reads,
                **render_inputs,
            )
            if existing_includes is None and includes:
                masker = self._dependencies.secret_masker_for(
                    address, passed_only=render_inputs["subagent_session"]
                )
                # A file snapshot can use existing references but never grants new Secrets.
                includes = {key: masker.mask_unbound(text) for key, text in includes.items()}
            captured = PromptBlockPin.start(blocks, order=order, workspace_includes=includes)
            return captured

        if fresh:
            pin = render(None)
        else:
            pin = ensure_prompt_block_pin(
                self._dependencies.sessions, address, render, snapshot=snapshot
            )
        # An inventory extension keeps the old epoch id. A concurrent winning
        # pin can hold different text from what this request just captured.
        # Stamp only files whose captured content this request actually shows.
        if (
            captured is not None
            and captured.workspace_includes == pin.workspace_includes
            and all(
                pin.blocks.get(block_id) == block for block_id, block in captured.blocks.items()
            )
        ):
            read_paths.extend(captured_reads)
        return pin

    async def build_request_state(
        self,
        agent: Any,
        session: ChatSession,
        *,
        inputs: RequestBuildInputs,
        live_messages: list[JsonObject] | None = None,
    ) -> _RequestState:
        # For a project-born session the Working Project context lands in the system
        # prompt; for an identity session working in its Workspace it is empty. The
        # config-agent body is inserted verbatim (never re-expanded) by the builder.
        # ``skill_registry`` scopes the skills block to the project pool (``None`` =
        # the global registry); ``inputs.skill_catalog`` is the current prompt-epoch
        # snapshot the skills block renders from, so only Compaction replaces it. The
        # ``working_project_context`` / ``soul_context`` / ``memory_files_context``
        # prompt-epoch snapshots behave the same way.
        #
        # The Tool list is the prompt epoch's pin: the Session's first request
        # pins the Tools it offers, and every later request sends the same
        # definitions (plus announced additions on routes that must list them).
        # An Agent that loads Tools on demand pins only the Tools its Tool list
        # keeps; the System Prompt lists the others and ``load_tools`` returns
        # their definitions.
        # Tool changes since the pin reach the Model as ``[tool-change]`` notes,
        # which the Run announces at its request boundaries; dispatch follows
        # what they told the Model. Tool and Extension dynamic blocks show the
        # epoch's pinned texts the same way; their changes reach the Model as
        # ``[prompt-block-change]`` notes at Run start.
        session_messages = (
            await session.load_active_async()
            if inputs.session_messages_override is None
            else list(inputs.session_messages_override)
        )
        system_prompts = self._dependencies.get_system_prompts()
        session_capability = None
        extension_registry = self._dependencies.get_extension_registry()
        if inputs.temporary_binding is not None and extension_registry is not None:
            session_capability = extension_registry.session_capability(
                inputs.temporary_binding, self._dependencies.tools
            )
        live_tool_grants = _live_session_tool_grants(
            session_capability,
            agent=agent,
            subagent_session=inputs.subagent_session,
            goal_session=inputs.goal_session,
        )
        effective_input_modalities = (
            inputs.input_modalities
            if inputs.input_modalities is not None
            else _model_input_modalities(self._dependencies, agent)
        )
        prompt_state = inputs.initial_prompt_state
        if prompt_state is None and not inputs.fresh_prompt_epoch:
            sessions = self._dependencies.sessions
            prompt_state = await sessions.run_async(sessions.prompt_state_snapshot, session.address)
        pins = (
            prompt_state.pins if prompt_state is not None and not inputs.fresh_prompt_epoch else {}
        )
        pin = await _CHAT_TRANSFORM_WORKERS.run(
            ToolEpochPin.from_payload, pins.get(PINNED_TOOL_DEFINITIONS_SLOT)
        )
        effort_pin = EffortPin.from_payload(pins.get(PINNED_THINKING_EFFORT_SLOT))
        candidates: dict[str, PromptPinCandidate] = {}
        catalog_revision = self._dependencies.tools.revision
        proposed_epoch: str | None = None
        catalog: LiveToolCatalog | None = None

        async def measure_catalog(
            *, known: Collection[str] = (), told: Collection[str] = ()
        ) -> LiveToolCatalog:
            # Measured on the Run's primary route, like every Tool announcement,
            # even while a fallback target serves this request.
            return await self.tool_catalog._live_tool_catalog(
                agent,
                session_tool_grants=live_tool_grants,
                withheld_tools=_withheld_session_tools(
                    subagent_tool_withheld=inputs.subagent_tool_withheld
                ),
                input_modalities=(
                    effective_input_modalities
                    if inputs.tool_route_input_modalities is None
                    else inputs.tool_route_input_modalities
                ),
                wire_media_types=(
                    inputs.wire_media_types
                    if inputs.tool_route_wire_media_types is None
                    else inputs.tool_route_wire_media_types
                ),
                model_family=(
                    _model_family(self._dependencies, agent)
                    if inputs.tool_route_model_family is None
                    else inputs.tool_route_model_family
                ),
                ssh_directory=inputs.ssh_directory,
                known=known,
                told=told,
            )

        if pin is None or inputs.temporary_binding is not None:
            catalog = await measure_catalog(told=pin.names if pin is not None else ())
        if pin is None:
            assert catalog is not None
            started_pin, payload = await _CHAT_TRANSFORM_WORKERS.run(
                self._start_tool_pin, catalog, inputs, pins.get(PINNED_DYNAMIC_BLOCKS_SLOT)
            )
            pin = started_pin
            proposed_epoch = pin.epoch
            if payload is not None:
                candidates[PINNED_TOOL_DEFINITIONS_SLOT] = PromptPinCandidate(
                    payload, lambda current: ToolEpochPin.from_payload(current) is not None
                )
        if effort_pin is None:
            effort_pin = EffortPin.start(
                inputs.fresh_thinking_effort
                if inputs.fresh_prompt_epoch and inputs.fresh_thinking_effort is not None
                else thinking_effort(agent)
            )
            if not inputs.fresh_prompt_epoch:
                candidates[PINNED_THINKING_EFFORT_SLOT] = PromptPinCandidate(
                    effort_pin.to_payload(),
                    lambda current: EffortPin.from_payload(current) is not None,
                )
        if candidates:
            assert prompt_state is not None
            winners = await self._dependencies.sessions.ensure_prompt_pins_async(
                session.address,
                candidates,
                generation_id=prompt_state.generation_id,
            )
            if PINNED_TOOL_DEFINITIONS_SLOT in winners:
                pin = await _CHAT_TRANSFORM_WORKERS.run(
                    ToolEpochPin.from_payload, winners[PINNED_TOOL_DEFINITIONS_SLOT]
                )
                assert pin is not None
            if PINNED_THINKING_EFFORT_SLOT in winners:
                effort_pin = EffortPin.from_payload(winners[PINNED_THINKING_EFFORT_SLOT])
                assert effort_pin is not None
        render_inputs = self._block_render_inputs(inputs, pin, prompt_effort=effort_pin.effort)
        prompt_agent = inputs.prompt_agent(agent)
        prompt_read_paths: list[FileRead] = []
        request_block_definitions = await self._session_prompt_blocks(inputs)
        prompt_blocks = await _CHAT_TRANSFORM_WORKERS.run(
            partial(
                self._prompt_block_pin,
                prompt_agent,
                session.address,
                render_inputs,
                fresh=inputs.fresh_prompt_epoch,
                snapshot=prompt_state,
                session_blocks=request_block_definitions,
                read_paths=prompt_read_paths,
            )
        )
        if inputs.fresh_prompt_epoch and inputs.session_model_alias is not None:
            prompt_blocks = replace(prompt_blocks, session_model_alias=inputs.session_model_alias)
        tool_epoch, effort, session_messages = await _CHAT_TRANSFORM_WORKERS.run(
            _fold_prompt_epoch, pin, prompt_blocks, effort_pin, session_messages
        )
        # A temporary Session's capability Tools must be offered now; the first
        # request boundary announces any the Model does not know yet.
        if inputs.temporary_binding is not None and (
            session_capability is None
            or catalog is None
            or not set(session_capability.tool_names).issubset(catalog.offered_by_name)
        ):
            raise ChatError(
                "This Session has an invalid configuration. "
                "Ask the user to check it through its Extension."
            )
        tool_loads = tool_epoch.loads(catalog) if catalog is not None else None
        (
            tools,
            allowed_tool_names,
            session_tool_grants,
            tool_contracts,
        ) = await self.tool_catalog._tool_fields(
            tool_epoch,
            live_tool_grants,
            list_all=inputs.list_all_tools,
            ssh_work=inputs.ssh_directory is not None,
            tool_loads=tool_loads,
        )
        if session_capability is not None and inputs.temporary_binding is not None:
            assert extension_registry is not None and catalog is not None
            if not extension_registry.is_registration_current(session_capability.identity):
                raise ChatError(
                    "This Session has an invalid configuration. "
                    "Ask the user to check it through its Extension."
                )
            current_capability = extension_registry.session_capability(
                inputs.temporary_binding, self._dependencies.tools
            )
            if (
                current_capability is None
                or current_capability.identity != session_capability.identity
                or not set(current_capability.tool_names).issubset(catalog.offered_by_name)
            ):
                raise ChatError(
                    "This Session has an invalid configuration. "
                    "Ask the user to check it through its Extension."
                )
        # The System Prompt describes the pinned Tool list (``render_inputs``)
        # and shows the pinned dynamic block texts and thinking effort, so it
        # stays unchanged for the whole prompt epoch too.
        system_prompt = await system_prompts.build_system_prompt_async(
            prompt_agent,
            agent_body=inputs.agent_body,
            read_paths=prompt_read_paths,
            pinned_blocks=prompt_blocks.blocks,
            pinned_block_order=prompt_blocks.order,
            workspace_includes=prompt_blocks.workspace_includes,
            request_block_definitions=request_block_definitions,
            **render_inputs,
        )
        # A projected Compaction prompt may still be discarded. Keep its file
        # reads with the projection until the Session accepts the new epoch.
        if prompt_read_paths and not inputs.fresh_prompt_epoch:
            await _CHAT_TRANSFORM_WORKERS.run(
                stamp_prompt_files_read,
                self._dependencies.file_read_state,
                session.generation_id,
                prompt_read_paths,
            )
        prepared_messages = await _CHAT_TRANSFORM_WORKERS.run(
            _prepare_request_messages,
            system_prompt=with_secret_catalog(
                system_prompt, prompt_blocks.blocks.get("tool:secrets")
            ),
            agent_model=agent.model,
            session_messages=session_messages,
            replay_policy=inputs.replay_policy,
            reasoning_scope_model=inputs.reasoning_scope_model or agent.model,
            readable_replay=inputs.readable_replay is not None
            and inputs.readable_replay(effort.current),
            server_files=inputs.ssh_directory is None,
        )
        effective_messages = prepared_messages.effective_messages
        request_messages = prepared_messages.messages

        session.drain_pending_notes()

        startup_catalog = (
            (catalog_revision, inputs.goal_session, catalog)
            if catalog is not None and pin.epoch == proposed_epoch and not tool_epoch.changes
            else None
        )
        quick_chat = None
        if (
            inputs.quick_chat
            and prepared_messages.has_quick_chat
            and "image" in effective_input_modalities
        ):
            # The next boundary announces Tool changes after media preparation.
            # Bind the image with that same live catalog, even on an older pin.
            if startup_catalog is None:
                revision = self._dependencies.tools.revision
                live = await measure_catalog(
                    known=tool_epoch.allowed_names, told=tool_epoch.known_names
                )
                startup_catalog = (revision, inputs.goal_session, live)
            quick_chat = inputs.quick_chat(self._dependencies, startup_catalog[2].offered_by_name)

        return _RequestState(
            await self.media.resolve_history(
                request_messages,
                effective_messages,
                session,
                inputs,
                effective_input_modalities,
                prompt_state,
                can_read_files=inputs.ssh_directory is None and "read" in allowed_tool_names,
                quick_chat=quick_chat,
                live_messages=live_messages,
            ),
            tools,
            allowed_tool_names,
            session_tool_grants,
            tool_contracts,
            tool_epoch,
            prompt_blocks,
            tool_loads,
            effort,
            model_shell_name=inputs.ssh_directory.shell_name if inputs.ssh_directory else None,
            startup_catalog=startup_catalog,
            tool_groups=catalog.tool_groups if catalog is not None else frozenset(),
            pending_prompt_reads=tuple(prompt_read_paths) if inputs.fresh_prompt_epoch else (),
        )

    @staticmethod
    def _start_tool_pin(
        catalog: LiveToolCatalog, inputs: RequestBuildInputs, existing_blocks: JsonObject | None
    ) -> tuple[ToolEpochPin, JsonObject | None]:
        pin = ToolEpochPin.start(
            catalog,
            keep=inputs.keep_listed_tools,
            shell_name=inputs.ssh_directory.shell_name if inputs.ssh_directory else None,
        )
        if pin.tool_groups and PromptBlockPin.from_payload(existing_blocks) is not None:
            # Replacing an obsolete Tool pin preserves the Session's earlier
            # System Prompt. Its blocks never listed these apps. Let the first
            # request boundary announce them as newly available instead.
            pin = replace(
                pin,
                on_demand=tuple(
                    entry for entry in pin.on_demand if entry[0] not in pin.tool_groups
                ),
                tool_groups=frozenset(),
            )
        return pin, None if inputs.fresh_prompt_epoch else pin.to_payload()

    async def rebuild_live_request_state(
        self,
        agent: Any,
        session: ChatSession,
        *,
        inputs: RequestBuildInputs,
        live_messages: list[JsonObject] | None,
        route_changed: bool = False,
    ) -> _RequestState:
        """Rebuild an active Run's request without losing its live-only state.

        Canonical history shaping cannot see what exists only in the live
        request: current-Run native Reasoning (stripped from history under
        ``current_run``) and Run-local Tool media. Steering, stale-Compaction
        recovery, post-Compaction projection and Model fallback all rebuild
        through this path. On a route change only the rebuilt history can
        supply native Reasoning: the live fields belong to the previous route.
        """
        state = await self.build_request_state(
            agent, session, inputs=inputs, live_messages=live_messages
        )
        messages = state.messages
        if live_messages is not None:
            if not route_changed:
                messages = _restore_in_run_assistant_reasoning(messages, live_messages)
            messages = await self.media.restore_tool_results(messages, live_messages, inputs)
        return replace(state, messages=messages)

    async def persist_image_retirement(
        self, session: ChatSession, image_budget: RequestImageBudget
    ) -> None:
        """Persist retirement and successful delivery evidence for later Runs."""
        for slot, pin in (
            (PINNED_IMAGE_RETIREMENT_SLOT, image_budget.take_unsaved_pin()),
            (PINNED_IMAGE_DELIVERY_SLOT, image_budget.take_unsaved_delivery_pin()),
        ):
            if pin is not None:
                await _CHAT_TRANSFORM_WORKERS.run(
                    self._dependencies.sessions.ensure_prompt_pin,
                    session.address,
                    slot,
                    pin,
                    lambda current, expected=pin: current == expected,
                )

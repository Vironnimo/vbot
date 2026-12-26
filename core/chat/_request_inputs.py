"""Immutable Provider request inputs and prompt refresh values."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from core.chat._effort_epoch import thinking_effort
from core.chat._quick_chat import FrameSource
from core.chat._run_permissions import RunPermissions
from core.chat.messages import ChatMessage
from core.chat.wire_shaping import RequestImageBudget
from core.computers.ssh import SshDirectory
from core.permissions import PermissionBoundary
from core.prompts import PinnedSkillCatalog, ProjectPromptContext
from core.providers.reasoning import DEFAULT_REASONING_REPLAY_POLICY, ReasoningReplayPolicy
from core.sessions import PromptStateSnapshot, TemporarySessionBinding
from core.tools.file_state import FileRead

if TYPE_CHECKING:
    from core.attachments.images import ImageResolution
    from core.chat._run_state import _ModelTarget, _RunExecutionContext
    from core.projects import RuntimeAgent
    from core.skills.skills import SkillRegistry


@dataclass(frozen=True)
class _CompactionPromptRefresh:
    """Run and prompt inputs prepared together for the next prompt epoch."""

    run_agent: RuntimeAgent
    permission_sources: RunPermissions
    agent_body: str
    project_prompt_context: ProjectPromptContext | None
    working_project_context: str | None
    soul_context: str | None
    memory_files_context: str | None
    skill_registry: SkillRegistry
    skill_catalog: PinnedSkillCatalog
    # The Project whose Skill pool the refreshed catalog advertises (qualifies its pin).
    skill_project_id: str | None
    prompt_read_paths: tuple[FileRead, ...]
    available_skill_names: tuple[str, ...]
    memory_project_id: str | None = None
    # Whether ``agent_body`` is a prompt-epoch pin (a Workspace-less Agent's body).
    pins_agent_body: bool = False


@dataclass(frozen=True)
class RequestBuildInputs:
    """One immutable bundle of everything that shapes a provider request build.

    Groups the Model-target-derived wire inputs and the pinned prompt-epoch
    state so call sites pass one value instead of thirteen field-by-field
    kwargs, and so a Compaction prompt refresh derives the next epoch's inputs
    in one step instead of re-fusing each field.
    """

    # Derived from the resolved model target serving this request.
    replay_policy: ReasoningReplayPolicy = DEFAULT_REASONING_REPLAY_POLICY
    reasoning_scope_model: str | None = None
    # A Run adopts its admitted effort before sending. Manual Compaction
    # sends the effort folded from the prompt epoch instead.
    readable_replay: Callable[[str], bool] | None = None
    input_modalities: frozenset[str] | None = None
    wire_media_types: frozenset[str] = frozenset()
    max_image_bytes: int | None = None
    image_resolution: ImageResolution | None = None
    max_request_images: int | None = None
    # The Run's primary route, whose gates decide the Tools a new Tool pin
    # offers, also while a fallback target serves this request. ``None`` uses
    # this request's own route.
    tool_route_input_modalities: frozenset[str] | None = None
    tool_route_wire_media_types: frozenset[str] | None = None
    tool_route_model_family: str | None = None
    # The configured Model's description stays with its name on fallback requests.
    model_direct_inputs: str = ""
    session_model_alias: tuple[str, str] | None = None
    # Pinned prompt-epoch state; replaced wholesale by a Compaction refresh.
    agent_body: str = ""
    project_context: ProjectPromptContext | None = None
    working_project_context: str | None = None
    soul_context: str | None = None
    memory_files_context: str | None = None
    agent_project_id: str | None = None
    ssh_directory: SshDirectory | None = None
    skill_registry: SkillRegistry | None = None
    skill_catalog: PinnedSkillCatalog | None = None
    initial_prompt_state: PromptStateSnapshot | None = None
    # Request-only message source; ``None`` loads the Session transcript.
    session_messages_override: list[ChatMessage] | None = None
    image_budget: RequestImageBudget | None = None
    temporary_route: bool = False
    temporary_binding: TemporarySessionBinding | None = None
    # The Session is linked to a Parent Agent: the System Prompt shows the
    # Sub-Agent role and the Session grants the Sub-Agent's own Tools.
    subagent_session: bool = False
    # The Session leaves ``subagent`` out of its Tool list (a Sub-Agent at the
    # nesting limit).
    subagent_tool_withheld: bool = False
    # The Session has an open goal and grants ``update_goal``.
    goal_session: bool = False
    # The Run's Permission Boundary, which the ``core:permissions`` block
    # describes, pinned per prompt epoch like the temporary Session blocks;
    # ``None`` (a build outside a Run) shows no block.
    permissions: PermissionBoundary | None = None
    # Start a new prompt epoch's Tool pin and dynamic block pin from the current
    # Tools and blocks instead of reading the Session's pins; the caller persists
    # them (Compaction commit).
    fresh_prompt_epoch: bool = False
    # List every Tool the Model may call, On-demand Tools included: for a
    # fallback route whose Model calls only listed Tools.
    list_all_tools: bool = False
    # With ``fresh_prompt_epoch``: On-demand Tools the new Tool pin lists anyway
    # (those the Agent called in the epoch a Compaction ended).
    keep_listed_tools: frozenset[str] = frozenset()
    # With ``fresh_prompt_epoch``: the thinking effort the new epoch pins (the
    # effort the Run's requests use now); ``None`` pins the Agent's.
    fresh_thinking_effort: str | None = None
    quick_chat: FrameSource | None = None

    @classmethod
    def from_context(
        cls,
        context: _RunExecutionContext,
        target: _ModelTarget,
    ) -> RequestBuildInputs:
        """Collect the context's pinned epoch plus one target's wire inputs.

        Tools are always measured on the Run's primary route, so a Compaction
        on a fallback target pins what the primary route offers.
        """
        admitted_effort = thinking_effort(context.agent)
        return cls(
            replay_policy=target.replay_policy,
            quick_chat=FrameSource.from_context(context),
            reasoning_scope_model=target.model_reference,
            readable_replay=lambda _current: target.supports_readable_replay(admitted_effort),
            input_modalities=target.input_modalities,
            wire_media_types=target.wire_media_types,
            max_image_bytes=target.max_image_bytes,
            image_resolution=target.image_resolution,
            max_request_images=target.max_request_images,
            model_direct_inputs=context.configured_model_inputs,
            session_model_alias=context.session_model_alias,
            tool_route_input_modalities=context.primary_target.input_modalities,
            tool_route_wire_media_types=context.primary_target.wire_media_types,
            tool_route_model_family=context.primary_target.model_family,
            agent_body=context.agent_body,
            project_context=context.project_prompt_context,
            working_project_context=context.working_project_context,
            soul_context=context.soul_context,
            memory_files_context=context.memory_files_context,
            agent_project_id=context.project_id,
            ssh_directory=context.ssh_directory,
            skill_registry=context.skill_registry,
            skill_catalog=context.skill_catalog,
            initial_prompt_state=context.initial_prompt_state
            if context.request_state is None
            else None,
            image_budget=context.image_budget,
            temporary_route=context.temporary_route(target),
            temporary_binding=context.request.temporary_binding,
            subagent_session=context.subagent_session,
            subagent_tool_withheld=context.subagent_tool_withheld,
            goal_session=context.goal_session,
            permissions=context.permissions,
            list_all_tools=context.fallback_lists_all_tools(target),
        )

    def prompt_agent(self, agent: Any) -> Any:
        """Use the Session spelling only when rendering System Prompt blocks."""
        if self.session_model_alias is None:
            return agent
        return replace(agent, model=self.session_model_alias[0])

    def with_session_messages(self, messages: list[ChatMessage]) -> RequestBuildInputs:
        """Return the same bundle reading its request messages from *messages*."""
        return replace(self, session_messages_override=messages)

    def merged_with_refresh(
        self,
        refresh: _CompactionPromptRefresh | None,
    ) -> RequestBuildInputs:
        """Apply one prepared Compaction prompt refresh, or return unchanged."""
        if refresh is None:
            return self
        return replace(
            self,
            agent_body=refresh.agent_body,
            project_context=refresh.project_prompt_context,
            working_project_context=refresh.working_project_context,
            soul_context=refresh.soul_context,
            memory_files_context=refresh.memory_files_context,
            permissions=refresh.permission_sources.boundary,
            quick_chat=replace(
                self.quick_chat,
                agent=refresh.run_agent,
                permissions=refresh.permission_sources.boundary,
            )
            if self.quick_chat is not None
            else None,
            skill_registry=refresh.skill_registry,
            skill_catalog=refresh.skill_catalog,
        )

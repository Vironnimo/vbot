"""Validated Agent creation, configuration updates and compensated Workspace relocation."""

from __future__ import annotations

import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.agents import _current_session, _delegation, _placement
from core.agents import _workspace as workspace_ops
from core.agents._config import (
    DEFAULT_MODEL,
    DEFAULT_TEMPERATURE,
    DEFAULT_THINKING_EFFORT,
    _apply_defaults,
    _normalize_agent_description,
    _normalize_agent_name,
    _validate_agent_id,
    _validate_allowed_items,
    _validate_bool_field,
    _validate_context_commands,
    _validate_excluded_skills,
    _validate_fallback_models,
    _validate_memory_prompt_mode,
    _validate_permission_profile,
    _validate_permission_rules,
    _validate_root_project_id,
    _validate_string_field,
    _validate_temperature,
    _validate_thinking_effort,
    _validate_tool_access,
    _validate_tool_loading,
    _validate_top_p,
    _with_builtin_capabilities,
    normalize_agent_tools,
)
from core.agents._types import (
    DEFAULT_CUSTOM_SYSTEM_PROMPT_ENABLED,
    DEFAULT_LIBRARIAN_ENABLED,
    LIVE_BACKEND_BUILTIN,
    LIVE_VOICE_BUILTIN,
    Agent,
    AgentAlreadyExistsError,
    AgentError,
    AgentPlacement,
    AgentUpdateResult,
    BuiltinAgent,
    BuiltinAgentError,
)
from core.agents._workspace import _resolve_workspace, _WorkspaceRelocation
from core.memory import DEFAULT_MEMORY_PROMPT_MODE, MemoryPromptMode
from core.permissions import PermissionRules
from core.settings.normalizers import normalize_compaction_policy
from core.tools.availability import ToolAccess
from core.utils.file_status import exists_strict
from core.utils.logging import get_logger
from core.utils.timestamps import utc_now_timestamp

if TYPE_CHECKING:
    from core.agents.agents import AgentStore


_LOGGER = get_logger("agents")


def _log_permission_rules(agent_id: str, rules: PermissionRules | None) -> None:
    """Log a change of an Agent's Permission Rules: which parts, never their contents."""
    if rules is None:
        _LOGGER.info("Agent permission rules removed (agent=%s)", agent_id)
        return
    parts = [part for part in ("read", "write", "commands", "web") if getattr(rules, part)]
    _LOGGER.info(
        "Agent permission rules set (agent=%s, bases=%s, allow=%d, deny=%d)",
        agent_id,
        ",".join(parts) or "-",
        len(rules.allow or ()),
        len(rules.deny or ()),
    )


class AgentMutations:
    def __init__(self, owner: AgentStore) -> None:
        self._owner = owner

    def _create(
        self,
        agent_id: str,
        name: str | None,
        *,
        builtin: BuiltinAgent | None,
        model: str = DEFAULT_MODEL,
        fallback_models: list[str] | None = None,
        workspace: str | Path | None = None,
        temperature: float | None = DEFAULT_TEMPERATURE,
        top_p: float | None = None,
        thinking_effort: str | None = DEFAULT_THINKING_EFFORT,
        memory_prompt_mode: MemoryPromptMode = DEFAULT_MEMORY_PROMPT_MODE,
        project_memory_enabled: bool | None = None,
        tool_access: ToolAccess | Mapping[str, Any] | None = None,
        allowed_skills: list[str] | None = None,
        excluded_skills: list[str] | None = None,
        tools: Mapping[str, Any] | None = None,
        custom_system_prompt_enabled: bool = DEFAULT_CUSTOM_SYSTEM_PROMPT_ENABLED,
        seed_custom_prompt: Callable[[str], None] | None = None,
        compaction_policy: dict[str, Any] | None = None,
        tool_loading: Mapping[str, Any] | None = None,
        permission_rules: PermissionRules | Mapping[str, Any] | None = None,
        permission_profile: str | None = None,
        librarian_enabled: bool = DEFAULT_LIBRARIAN_ENABLED,
        description: str | None = None,
        placement: AgentPlacement | None = None,
        extension_owner: str | None = None,
        extension_creation_request: dict[str, str] | None = None,
    ) -> Agent:
        """:meth:`create` past the reserved-id rules; ``builtin`` marks a built-in Agent."""
        with self._owner._snapshot_barrier.compound_mutation(), self._owner._change():
            _validate_agent_id(agent_id)
            agent_dir = self._owner._agent_dir(agent_id)
            if exists_strict(agent_dir):
                raise AgentAlreadyExistsError(f"Agent already exists: {agent_id}")
            if agent_dir in self._owner._renames._pending_rename_paths():
                raise AgentError(
                    f"Agent id {agent_id} belongs to an unfinished rename; "
                    "restart vBot to finish it"
                )

            validated_name = _normalize_agent_name(agent_id, name)
            validated_description = _normalize_agent_description(description)
            validated_model = _validate_string_field("model", model, allow_empty=True)
            validated_fallback_models = _validate_fallback_models(
                "fallback_models", fallback_models or []
            )
            validated_temperature = _validate_temperature(temperature)
            validated_top_p = _validate_top_p(top_p)
            validated_thinking_effort = _validate_thinking_effort(thinking_effort)
            validated_memory_prompt_mode = _validate_memory_prompt_mode(memory_prompt_mode)
            validated_project_memory_enabled = (
                validated_memory_prompt_mode != "off"
                if project_memory_enabled is None
                else _validate_bool_field("project_memory_enabled", project_memory_enabled)
            )
            if builtin is None and (tool_access is None or allowed_skills is None):
                template = self._owner._agent_defaults()
                if tool_access is None:
                    tool_access = template.tool_access
                if allowed_skills is None:
                    allowed_skills = list(template.allowed_skills)
            validated_tool_access = _validate_tool_access(tool_access)
            validated_allowed_skills = _validate_allowed_items("allowed_skills", allowed_skills)
            validated_excluded_skills = _validate_excluded_skills(excluded_skills)
            placement = _placement.transition(self._owner, agent_id, placement, None)
            validated_tools = normalize_agent_tools(tools)
            if placement is not None and "subagent" not in validated_tools:
                validated_tools["subagent"] = {"allowed_agents": []}
            validated_custom_system_prompt_enabled = _validate_bool_field(
                "custom_system_prompt_enabled", custom_system_prompt_enabled
            )
            validated_librarian_enabled = _validate_bool_field(
                "librarian_enabled", librarian_enabled
            )
            validated_compaction_policy = (
                normalize_compaction_policy(compaction_policy)
                if compaction_policy is not None
                else None
            )
            validated_tool_loading = _validate_tool_loading(tool_loading)
            validated_permission_rules = _validate_permission_rules(permission_rules)
            validated_profile = _validate_permission_profile(permission_profile, permission_rules)
            now = _delegation.new_creation_timestamp(self._owner)
            workspace_value = workspace
            if workspace_value is None or (
                isinstance(workspace_value, str) and not workspace_value.strip()
            ):
                workspace_value = self._owner._default_workspace(agent_id)
            workspace_path = _resolve_workspace(workspace_value, data_dir=self._owner._data_dir)

            # A new Agent has no Session: its first message creates one.
            agent_dir.mkdir(parents=True)
            agent = Agent(
                id=agent_id,
                name=validated_name,
                description=validated_description,
                model=validated_model,
                fallback_models=validated_fallback_models,
                workspace=str(workspace_path.resolve()),
                root_project_id=None,
                temperature=validated_temperature,
                top_p=validated_top_p,
                thinking_effort=validated_thinking_effort,
                memory_prompt_mode=validated_memory_prompt_mode,
                project_memory_enabled=validated_project_memory_enabled,
                tool_access=validated_tool_access,
                allowed_skills=validated_allowed_skills,
                excluded_skills=validated_excluded_skills,
                tools=validated_tools,
                custom_system_prompt_enabled=validated_custom_system_prompt_enabled,
                compaction_policy=validated_compaction_policy,
                tool_loading=validated_tool_loading,
                permission_rules=validated_permission_rules,
                permission_profile=validated_profile,
                librarian_enabled=validated_librarian_enabled,
                created_at=now,
                updated_at=now,
                builtin=builtin,
                extension_owner=extension_owner,
                extension_creation_request=extension_creation_request,
                placement=placement,
            )
            agent = _with_builtin_capabilities(agent)

            try:
                _placement.reject_new_private_grants(self._owner, agent, None)
                agent = _delegation.bind_changes(self._owner, agent, None)
                if agent.custom_system_prompt_enabled and seed_custom_prompt is not None:
                    seed_custom_prompt(agent.id)
                # Stage the complete config before touching an external Workspace.
                self._owner._write_agent(agent)
                self._owner._seed_workspace(Path(agent.workspace))
            except Exception:
                shutil.rmtree(agent_dir, ignore_errors=True)
                raise
            if placement is not None and placement.kind == "private":
                # Future grants to this previously absent id do not survive private placement.
                _delegation.remove_from_allow_lists(
                    self._owner, agent_id, best_effort=True, preserve_own=True
                )
            # ``list_with_order`` appends this newly valid Agent after every existing
            # roster entry and persists that projection. Config and Workspace are
            # already prepared; an auxiliary order write failure is logged there
            # and never turns a successfully created identity into a false failure.
            if agent.permission_rules is not None:
                _log_permission_rules(agent.id, agent.permission_rules)
            self._owner.list_with_order()
            return _apply_defaults(agent, self._owner._agent_defaults())

    def update_with_metadata(
        self,
        agent_id: str,
        *,
        copy_workspace_identity_files: bool = False,
        require_no_permission_profile: bool = False,
        **changes: Any,
    ) -> AgentUpdateResult:
        """Update an Agent and transactionally relocate its identity files.

        The copy directive is operation input, not persisted configuration. Only
        ``SOUL.md``, ``USER.md``, and ``MEMORY.md`` can move. Sources are preserved,
        replaced destination files are backed up under the Agent's data home, and
        a failure restores every destination touched before leaving the config on
        its original Workspace.
        """
        with self._owner._change():
            _validate_agent_id(agent_id)
            if "id" in changes and changes["id"] != agent_id:
                raise AgentError("Agent id is immutable")

            changes.pop("id", None)
            agent_path = self._owner._require_agent_path(agent_id)
            agent = self._owner._load_verified_agent(agent_path)
            if require_no_permission_profile and agent.permission_profile is not None:
                raise AgentError(
                    "A permission profile is selected. Switch to inline rules before editing them."
                )
            if "subagent_allow" in changes:
                if "tools" in changes:
                    raise AgentError("subagent_allow cannot be combined with tools")
                # Patch only this setting, using the current Agent while the store's
                # mutation lock is held; a CLI read/replace would lose sibling changes.
                subagent = dict(agent.tools.get("subagent", {}))
                subagent["allowed_agents"] = changes.pop("subagent_allow")
                changes["tools"] = {**agent.tools, "subagent": subagent}
            if agent.builtin is not None:
                editable = _BUILTIN_EDITABLE_FIELDS.get(agent.builtin, _BUILTIN_MODEL_FIELDS)
                fixed_fields = sorted(set(changes) - editable)
                if fixed_fields or copy_workspace_identity_files:
                    names = ", ".join(sorted(editable - {"current_session_id"}))
                    raise BuiltinAgentError(
                        f"The {agent.name} Agent is built into vBot: only its {names} can "
                        "change, not "
                        f"{', '.join(fixed_fields or ['copy_workspace_identity_files'])}"
                    )
            if not changes:
                if copy_workspace_identity_files:
                    raise AgentError("copy_workspace_identity_files requires a workspace change")
                return AgentUpdateResult(_apply_defaults(agent, self._owner._agent_defaults()))

            placement = agent.placement
            if "placement" in changes:
                placement = _placement.transition(
                    self._owner, agent_id, changes.pop("placement"), agent
                )

            allowed_fields = set(Agent.__dataclass_fields__) - {
                "id",
                "builtin",
                "skill_agent_id",
                "created_at",
                "creation_time_persisted",
                "extension_owner",
                "extension_creation_request",
                "updated_at",
                "delegation_bindings",
                "placement",
            }
            unknown_fields = sorted(set(changes) - allowed_fields)
            if unknown_fields:
                raise AgentError(f"Unknown agent fields: {', '.join(unknown_fields)}")

            if "name" in changes:
                changes["name"] = _normalize_agent_name(agent_id, changes["name"])
            if "description" in changes:
                changes["description"] = _normalize_agent_description(changes["description"])
            # An empty current_session_id clears the pointer: the Agent opens a new Session.
            string_fields = {"model", "current_session_id"}
            for field_name in sorted(string_fields & set(changes)):
                changes[field_name] = _validate_string_field(
                    field_name, changes[field_name], allow_empty=True
                )
            if "fallback_models" in changes:
                changes["fallback_models"] = _validate_fallback_models(
                    "fallback_models", changes["fallback_models"]
                )
            if "workspace" in changes:
                workspace = changes["workspace"]
                if workspace is None or (isinstance(workspace, str) and not workspace.strip()):
                    workspace = self._owner._default_workspace(agent_id)
                changes["workspace"] = str(
                    _resolve_workspace(workspace, data_dir=self._owner._data_dir)
                )
                if changes["workspace"] == agent.workspace:
                    if copy_workspace_identity_files:
                        raise AgentError(
                            "copy_workspace_identity_files requires a changed workspace"
                        )
                    changes.pop("workspace")
            elif copy_workspace_identity_files:
                raise AgentError("copy_workspace_identity_files requires a workspace change")
            if "root_project_id" in changes:
                changes["root_project_id"] = _validate_root_project_id(changes["root_project_id"])
            if "temperature" in changes:
                changes["temperature"] = _validate_temperature(changes["temperature"])
            if "top_p" in changes:
                changes["top_p"] = _validate_top_p(changes["top_p"])
            if "thinking_effort" in changes:
                changes["thinking_effort"] = _validate_thinking_effort(changes["thinking_effort"])
            if "memory_prompt_mode" in changes:
                changes["memory_prompt_mode"] = _validate_memory_prompt_mode(
                    changes["memory_prompt_mode"]
                )
            if "tool_access" in changes:
                if changes["tool_access"] is None:
                    raise AgentError("tool_access must be an object")
                changes["tool_access"] = _validate_tool_access(changes["tool_access"])
            if "allowed_skills" in changes:
                if changes["allowed_skills"] is None:
                    raise AgentError("allowed_skills must be a list of strings")
                changes["allowed_skills"] = _validate_allowed_items(
                    "allowed_skills", changes["allowed_skills"]
                )
            if "excluded_skills" in changes:
                changes["excluded_skills"] = _validate_excluded_skills(changes["excluded_skills"])
            if "context_commands" in changes:
                changes["context_commands"] = _validate_context_commands(
                    changes["context_commands"]
                )
            if "tools" in changes:
                changes["tools"] = normalize_agent_tools(changes["tools"])
            for bool_field in (
                "custom_system_prompt_enabled",
                "librarian_enabled",
                "project_memory_enabled",
            ):
                if bool_field in changes:
                    changes[bool_field] = _validate_bool_field(bool_field, changes[bool_field])
            if "compaction_policy" in changes:
                policy = changes["compaction_policy"]
                changes["compaction_policy"] = (
                    normalize_compaction_policy(policy) if policy is not None else None
                )
            if "tool_loading" in changes:
                changes["tool_loading"] = _validate_tool_loading(changes["tool_loading"])
            if "permission_profile" in changes:
                profile = _validate_permission_profile(
                    changes["permission_profile"], changes.get("permission_rules")
                )
                changes["permission_profile"] = profile
                if profile is not None:
                    changes["permission_rules"] = None
            if "permission_rules" in changes:
                changes["permission_rules"] = _validate_permission_rules(
                    changes["permission_rules"]
                )
                if changes["permission_rules"] is not None:
                    changes["permission_profile"] = None
            if changes.get("current_session_id"):
                _current_session.validate(self._owner, agent_id, changes["current_session_id"])

            if not changes and placement == agent.placement:
                return AgentUpdateResult(_apply_defaults(agent, self._owner._agent_defaults()))

            updated_agent = _with_builtin_capabilities(
                replace(agent, **changes, placement=placement, updated_at=utc_now_timestamp())
            )
            _placement.reject_new_private_grants(self._owner, updated_agent, agent)
            updated_agent = _delegation.bind_changes(self._owner, updated_agent, agent)
            relocation = _WorkspaceRelocation()
            try:
                if "workspace" in changes:
                    relocation = workspace_ops.relocate_workspace(
                        self._owner._agent_dir(agent_id),
                        self._owner._template_dir,
                        agent,
                        Path(updated_agent.workspace),
                        copy_identity_files=copy_workspace_identity_files,
                    )
                self._owner._write_agent(updated_agent)
            except Exception:
                relocation.rollback()
                raise
            if placement != agent.placement:
                if placement is not None and placement.kind == "private":
                    _delegation.remove_from_allow_lists(
                        self._owner, agent_id, best_effort=True, preserve_own=True
                    )
                _LOGGER.info(
                    "Agent placement changed (agent=%s kind=%s owner=%s)",
                    agent_id,
                    placement.kind if placement else "chat",
                    placement.owner_id if placement else None,
                )
            if updated_agent.permission_rules != agent.permission_rules:
                _log_permission_rules(agent_id, updated_agent.permission_rules)
            return AgentUpdateResult(
                agent=_apply_defaults(updated_agent, self._owner._agent_defaults()),
                copied_files=relocation.copied_files,
                backed_up_files=relocation.backed_up_files,
                backup_dir=str(relocation.backup_dir) if relocation.backup_dir else None,
                created_files=relocation.created_files,
                destination=str(relocation.destination) if relocation.destination else None,
            )

    def apply_access_defaults(
        self,
        agent_ids: Sequence[str],
        *,
        tool_access: ToolAccess | Mapping[str, Any] | None = None,
        allowed_skills: Sequence[str] | None = None,
    ) -> tuple[list[str], list[str], list[Agent]]:
        """Stamp Tool access and/or Skill selection onto personal Identity Agents.

        Validates every target Agent before writing any file. Built-in Agents and
        Extension-owned identities are refused so callers can only update the
        user's personal Identity Agents. Returns ``(updated_ids, unchanged_ids,
        baked_agents)`` in the deduplicated request order.
        """
        with self._owner._change():
            defaults = self._owner._agent_defaults()
            if tool_access is None and allowed_skills is None:
                target_tool_access: ToolAccess | None = _validate_tool_access(defaults.tool_access)
                target_allowed_skills: list[str] | None = _validate_allowed_items(
                    "allowed_skills", list(defaults.allowed_skills)
                )
            else:
                target_tool_access = (
                    _validate_tool_access(tool_access) if tool_access is not None else None
                )
                target_allowed_skills = (
                    _validate_allowed_items("allowed_skills", list(allowed_skills))
                    if allowed_skills is not None
                    else None
                )

            unique_ids = list(dict.fromkeys(agent_ids))
            targets: list[Agent] = []
            for agent_id in unique_ids:
                _validate_agent_id(agent_id)
                agent_path = self._owner._require_agent_path(agent_id)
                agent = self._owner._load_verified_agent(agent_path)
                if agent.builtin is not None:
                    raise BuiltinAgentError(
                        f"The {agent.name} Agent is built into vBot and cannot receive "
                        "shared Tool and Skill defaults"
                    )
                if agent.extension_owner is not None:
                    raise AgentError(
                        f"Agent {agent.id} is managed by Extension {agent.extension_owner} "
                        "and cannot receive shared Tool and Skill defaults"
                    )
                targets.append(agent)

            updated_ids: list[str] = []
            unchanged_ids: list[str] = []
            results: list[Agent] = []
            now = utc_now_timestamp()
            for agent in targets:
                next_tool_access = (
                    target_tool_access if target_tool_access is not None else agent.tool_access
                )
                next_allowed_skills = (
                    list(target_allowed_skills)
                    if target_allowed_skills is not None
                    else agent.allowed_skills
                )
                if (
                    next_tool_access == agent.tool_access
                    and next_allowed_skills == agent.allowed_skills
                ):
                    unchanged_ids.append(agent.id)
                    results.append(_apply_defaults(agent, defaults))
                    continue
                updated = replace(
                    agent,
                    tool_access=next_tool_access,
                    allowed_skills=next_allowed_skills,
                    updated_at=now,
                )
                self._owner._write_agent(updated)
                updated_ids.append(agent.id)
                results.append(_apply_defaults(updated, defaults))
            return updated_ids, unchanged_ids, results

    def adjust_tool_access(
        self,
        adjust: Callable[[ToolAccess], ToolAccess],
        *,
        agent_ids: Sequence[str] | None = None,
        include_extension_owned: bool = False,
    ) -> list[str]:
        """Rewrite the Tool policy of the user's Agents; return the ids that changed.

        ``adjust`` maps each Agent's stored policy to its new one. Built-in
        Agents are never touched, Extension-owned ones only when included;
        ``agent_ids`` limits the change to these Agents.
        """
        with self._owner._change():
            wanted = set(agent_ids) if agent_ids is not None else None
            updated: list[str] = []
            now = utc_now_timestamp()
            for listed in self._owner.list():
                if wanted is not None and listed.id not in wanted:
                    continue
                agent = self._owner._load_verified_agent(self._owner._require_agent_path(listed.id))
                if agent.builtin is not None:
                    continue
                if agent.extension_owner is not None and not include_extension_owned:
                    continue
                next_tool_access = adjust(agent.tool_access)
                if next_tool_access == agent.tool_access:
                    continue
                self._owner._write_agent(
                    replace(agent, tool_access=next_tool_access, updated_at=now)
                )
                updated.append(agent.id)
            return updated

    def restore_update(self, previous_agent: Agent, result: AgentUpdateResult) -> None:
        """Compensate a completed update during a larger coordinated operation."""
        with self._owner._change():
            if result.destination is not None:
                relocation = _WorkspaceRelocation(
                    destination=Path(result.destination),
                    copied_files=result.copied_files,
                    backed_up_files=result.backed_up_files,
                    created_files=result.created_files,
                    backup_dir=Path(result.backup_dir) if result.backup_dir else None,
                )
                relocation.rollback()
            self._owner._write_agent(previous_agent)


# What the user may change on a built-in Agent: its Model settings, and on the
# Agents of a Live call also their Tools. The current Session follows the
# Session the user opens.
_BUILTIN_MODEL_FIELDS = frozenset(
    {
        "model",
        "fallback_models",
        "temperature",
        "top_p",
        "thinking_effort",
        "current_session_id",
    }
)


_BUILTIN_EDITABLE_FIELDS: dict[str, frozenset[str]] = {
    LIVE_VOICE_BUILTIN: _BUILTIN_MODEL_FIELDS | {"tool_access"},
    LIVE_BACKEND_BUILTIN: _BUILTIN_MODEL_FIELDS | {"tool_access"},
}

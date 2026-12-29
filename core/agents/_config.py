"""Identity Agent field normalization and conversion between records and documents."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast

from core.agents._types import (
    BUILTIN_AGENT_IDS,
    BUILTIN_AGENT_NAMES,
    DEFAULT_CUSTOM_SYSTEM_PROMPT_ENABLED,
    DEFAULT_LIBRARIAN_ENABLED,
    LIBRARIAN_BUILTIN,
    LIBRARIAN_TOOLS,
    Agent,
    AgentError,
    AgentPlacement,
    AgentRename,
    InvalidAgentIdError,
    _AgentOrderDocument,
)
from core.agents._workspace import (
    _workspace_from_data,
)
from core.agents.app_chats import app_chat_profile
from core.config_validation import (
    JsonObject,
)
from core.memory import (
    DEFAULT_MEMORY_PROMPT_MODE,
    MEMORY_PROMPT_MODE_OFF,
    MEMORY_PROMPT_MODES,
    MemoryPromptMode,
    validate_memory_prompt_mode,
)
from core.permissions import (
    PermissionRules,
    PermissionRulesError,
    normalize_permission_profile_name,
    normalize_permission_rules,
    permission_rules_to_dict,
)
from core.settings import (
    AgentDefaults,
    SettingsValidationError,
    bake_agent_defaults,
    is_valid_agent_id,
    validate_temperature,
    validate_thinking_effort,
    validate_top_p,
)
from core.settings.agent_defaults import shipped_agent_default, validate_fallback_chain
from core.tools.availability import (
    BASH_ALLOWED_ENV_KEY,
    BASH_TOOL_SETTINGS_KEY,
    TOOL_ACCESS_MODE_SELECTED,
    ToolAccess,
    normalize_env_keys,
    normalize_tool_access,
)
from core.tools.tool_loading import normalize_tool_loading
from core.utils.context_commands import normalize_context_commands
from core.utils.ids import is_reserved_name, reserved_name_message
from core.utils.timestamps import utc_now_timestamp

DEFAULT_FALLBACK_MODELS: list[str] = []

DEFAULT_MODEL = ""

DEFAULT_TEMPERATURE: float | None = None

DEFAULT_THINKING_EFFORT: str | None = None

DEFAULT_ALLOWED_ITEMS = ("*",)

_ALLOWLIST_WILDCARD = "*"

_EXCLUDED_SKILLS_WILDCARD_ERROR = (
    'excluded_skills cannot contain "*"; set allowed_skills to [] to allow no Skills'
)

# What a built-in Agent keeps whatever its ``agent.json`` says: the Librarian
# can only load and maintain Skills; the Agents of a Live call keep the Tools the
# user picks plus the Live Tools. None has Memory, a Project, a custom System
# Prompt or Librarian passes of its own.
_LIBRARIAN_TOOL_ACCESS = ToolAccess(
    mode=TOOL_ACCESS_MODE_SELECTED, allowed=LIBRARIAN_TOOLS, fixed=True
)


_BUILTIN_BY_ID = {agent_id: builtin for builtin, agent_id in BUILTIN_AGENT_IDS.items()}

_SUBAGENT_TOOL_SETTING_FIELDS = frozenset({"allowed_agents"})

_BASH_TOOL_SETTING_FIELDS = frozenset({BASH_ALLOWED_ENV_KEY})


def _validate_permission_profile(value: Any, inline_rules: Any) -> str | None:
    if value is None:
        return None
    if inline_rules is not None:
        raise AgentError("Choose a permission profile or inline permission rules.")
    try:
        return normalize_permission_profile_name(value)
    except PermissionRulesError as error:
        raise AgentError(str(error)) from error


def _validate_permission_rules(value: Any) -> PermissionRules | None:
    if value is None:
        return None
    try:
        return normalize_permission_rules(value)
    except PermissionRulesError as error:
        raise AgentError(str(error)) from error


def _validate_tool_loading(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    try:
        # A setting that sets neither part inherits both, the same as none.
        return normalize_tool_loading(value) or None
    except ValueError as error:
        raise AgentError(str(error)) from error


def _validate_string_field(field: str, value: Any, *, allow_empty: bool) -> str:
    if not isinstance(value, str):
        raise AgentError(f"{field} must be a string")
    if not allow_empty and not value:
        raise AgentError(f"{field} must be a non-empty string")
    return value


AGENT_NAME_MAX_LENGTH = 80


def _normalize_agent_name(agent_id: str, value: Any) -> str:
    """Return a written display name: trimmed, one line, the id when none is configured.

    The name reaches the Agent's System Prompt and other Models' prompts, so a
    write refuses line breaks and other control characters instead of letting a
    name add its own lines there. Readers keep accepting stored names.
    """
    if value is None:
        return agent_id
    if not isinstance(value, str):
        raise AgentError("name must be a string or null")
    name = value.strip()
    if not name:
        return agent_id
    if any(not character.isprintable() for character in name):
        raise AgentError("name must be one line without control characters")
    if len(name) > AGENT_NAME_MAX_LENGTH:
        raise AgentError(f"name must be at most {AGENT_NAME_MAX_LENGTH} characters")
    return name


AGENT_DESCRIPTION_MAX_LENGTH = 160


def _normalize_agent_description(value: Any) -> str:
    """Return a written description: trimmed, one line, empty when none is configured.

    The description reaches other Agents' System Prompts as one catalog line, so a
    write refuses line breaks and other control characters. Readers keep accepting
    stored text.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise AgentError("description must be a string or null")
    description = value.strip()
    if any(not character.isprintable() for character in description):
        raise AgentError("description must be one line without control characters")
    if len(description) > AGENT_DESCRIPTION_MAX_LENGTH:
        raise AgentError(f"description must be at most {AGENT_DESCRIPTION_MAX_LENGTH} characters")
    return description


def _validate_temperature(value: Any) -> float | None:
    try:
        return validate_temperature(value, label="temperature", allow_none=True)
    except SettingsValidationError as exc:
        raise AgentError(str(exc)) from exc


def _validate_top_p(value: Any) -> float | None:
    try:
        return validate_top_p(value, label="top_p", allow_none=True)
    except SettingsValidationError as exc:
        raise AgentError(str(exc)) from exc


def _validate_thinking_effort(value: Any) -> str | None:
    try:
        return validate_thinking_effort(value, label="thinking_effort", allow_none=True)
    except SettingsValidationError as exc:
        raise AgentError(str(exc)) from exc


def _validate_memory_prompt_mode(value: Any) -> MemoryPromptMode:
    if not isinstance(value, str):
        raise AgentError("memory_prompt_mode must be a string")
    try:
        return validate_memory_prompt_mode(value)
    except ValueError as exc:
        allowed = ", ".join(repr(item) for item in MEMORY_PROMPT_MODES)
        raise AgentError(f"memory_prompt_mode must be one of: {allowed}") from exc


def _validate_allowed_items(field: str, items: list[str] | None) -> list[str]:
    if items is None:
        return list(DEFAULT_ALLOWED_ITEMS)
    if not isinstance(items, list):
        raise AgentError(f"{field} must be a list of strings")
    if not all(isinstance(item, str) for item in items):
        raise AgentError(f"{field} must be a list of strings")
    return list(items)


def _validate_excluded_skills(items: Any) -> list[str]:
    """Return the Skill names removed from the allowlist grant, deduplicated in order."""
    if items is None:
        return []
    if not isinstance(items, list) or any(
        not isinstance(item, str) or not item.strip() for item in items
    ):
        raise AgentError("excluded_skills must be a list of non-empty strings")
    if _ALLOWLIST_WILDCARD in items:
        raise AgentError(_EXCLUDED_SKILLS_WILDCARD_ERROR)
    return list(dict.fromkeys(items))


def _validate_context_commands(items: Any) -> list[str]:
    """Return the stored context commands stripped and once each, in order."""
    try:
        return normalize_context_commands(items)
    except ValueError as error:
        raise AgentError(f"context_commands {error}") from error


def _validate_fallback_models(field: str, items: Any) -> list[str]:
    if not isinstance(items, list) or any(not isinstance(item, str) for item in items):
        raise AgentError(f"{field} must be a list of strings")
    try:
        return validate_fallback_chain(items)
    except ValueError as error:
        raise AgentError(f"{field} {error}") from error


def _validate_tool_access(value: ToolAccess | Mapping[str, Any] | None) -> ToolAccess:
    try:
        return normalize_tool_access(value)
    except ValueError as error:
        raise AgentError(str(error)) from error


def normalize_agent_tools(tools: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and copy the optional Tool-settings blocks from agent.json."""
    if tools is None:
        return {}
    if not isinstance(tools, Mapping):
        raise AgentError("tools must be an object")
    normalized_tools: dict[str, Any] = {}
    for tool_name, tool_settings in tools.items():
        if not isinstance(tool_name, str) or not tool_name:
            raise AgentError("tools keys must be non-empty strings")
        if tool_settings is None:
            continue
        if not isinstance(tool_settings, Mapping):
            raise AgentError(f"tools.{tool_name} must be an object")
        normalized_tools[tool_name] = deepcopy(dict(tool_settings))
    bash = normalized_tools.get(BASH_TOOL_SETTINGS_KEY)
    if isinstance(bash, dict):
        unsupported_bash = sorted(set(bash) - _BASH_TOOL_SETTING_FIELDS)
        if unsupported_bash:
            raise AgentError(
                f"Unsupported tools.{BASH_TOOL_SETTINGS_KEY} fields: " + ", ".join(unsupported_bash)
            )
        if BASH_ALLOWED_ENV_KEY in bash:
            try:
                bash[BASH_ALLOWED_ENV_KEY] = normalize_env_keys(
                    bash[BASH_ALLOWED_ENV_KEY],
                    field_name=f"tools.{BASH_TOOL_SETTINGS_KEY}.{BASH_ALLOWED_ENV_KEY}",
                )
            except ValueError as error:
                raise AgentError(str(error)) from error
    subagent = normalized_tools.get("subagent")
    if isinstance(subagent, dict):
        unsupported_subagent = sorted(set(subagent) - _SUBAGENT_TOOL_SETTING_FIELDS)
        if unsupported_subagent:
            raise AgentError(
                "Unsupported tools.subagent fields: " + ", ".join(unsupported_subagent)
            )
        if "allowed_agents" in subagent:
            subagent["allowed_agents"] = _validate_allowed_items(
                "tools.subagent.allowed_agents",
                subagent["allowed_agents"],
            )
    return normalized_tools


def _validate_bool_field(field: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise AgentError(f"{field} must be a boolean")
    return value


def _replace_list_item_once(items: list[str], old: str, new: str) -> list[str]:
    """Replace an exact list item and preserve order without creating duplicates."""
    replaced: list[str] = []
    for item in items:
        candidate = new if item == old else item
        if candidate not in replaced:
            replaced.append(candidate)
    return replaced


def _validate_root_project_id(project_id: Any) -> str | None:
    if project_id is None:
        return None
    if not isinstance(project_id, str) or not project_id.strip():
        raise AgentError("root_project_id must be null or a non-empty string")
    return project_id


def _agent_from_dict(
    data: dict[str, Any],
    *,
    data_dir: str | Path,
    default_workspace: str | Path | None = None,
) -> Agent:
    """Build an Agent from a mapping already validated by ``load_validated_agent_json``.

    Field rules are enforced once by this domain's ``validate_agent_data`` at load
    time; this constructor only normalizes shapes (workspace fallback, tool
    sanitization, optional-field defaults) without re-validating.
    """
    agent_id = cast(str, data["id"])
    timestamp_default = utc_now_timestamp()
    temperature = data.get("temperature")
    top_p = data.get("top_p")
    memory_prompt_mode = data.get("memory_prompt_mode")
    project_memory_enabled = data.get("project_memory_enabled")
    librarian_enabled = data.get("librarian_enabled")
    agent = Agent(
        id=agent_id,
        name=data.get("name") or agent_id,
        description=data.get("description") or "",
        model=data.get("model") or "",
        fallback_models=_validate_fallback_models(
            "fallback_models", data.get("fallback_models") or []
        ),
        workspace=str(
            _workspace_from_data(
                data.get("workspace"),
                data_dir=data_dir,
                default_workspace=default_workspace,
            )
        ),
        root_project_id=data.get("root_project_id"),
        temperature=None if temperature is None else float(temperature),
        top_p=None if top_p is None else float(top_p),
        # ``""`` (the retired Provider default) reads as no own value.
        thinking_effort=data.get("thinking_effort") or None,
        memory_prompt_mode=cast(MemoryPromptMode, memory_prompt_mode or DEFAULT_MEMORY_PROMPT_MODE),
        project_memory_enabled=(
            memory_prompt_mode != MEMORY_PROMPT_MODE_OFF
            if project_memory_enabled is None
            else bool(project_memory_enabled)
        ),
        tool_access=_validate_tool_access(
            data.get("tool_access")
            if data.get("tool_access") is not None
            else shipped_agent_default("tool_access")
        ),
        allowed_skills=_validate_allowed_items(
            "allowed_skills",
            data.get("allowed_skills")
            if data.get("allowed_skills") is not None
            else shipped_agent_default("allowed_skills"),
        ),
        excluded_skills=_validate_excluded_skills(data.get("excluded_skills")),
        context_commands=_validate_context_commands(data.get("context_commands")),
        tools=normalize_agent_tools(data.get("tools")),
        delegation_bindings=dict(data.get("delegation_bindings", {})),
        placement=AgentPlacement(**data["placement"]) if "placement" in data else None,
        custom_system_prompt_enabled=bool(
            data.get("custom_system_prompt_enabled", DEFAULT_CUSTOM_SYSTEM_PROMPT_ENABLED)
        ),
        compaction_policy=(
            dict(data["compaction_policy"])
            if isinstance(data.get("compaction_policy"), dict)
            else None
        ),
        # Even an empty modeled object may have unknown fields to merge back.
        # Only an explicit clear through the mutation validator removes it.
        tool_loading=(
            normalize_tool_loading(data["tool_loading"])
            if data.get("tool_loading") is not None
            else None
        ),
        permission_rules=_validate_permission_rules(data.get("permission_rules")),
        permission_profile=data.get("permission_profile"),
        librarian_enabled=(
            DEFAULT_LIBRARIAN_ENABLED if librarian_enabled is None else bool(librarian_enabled)
        ),
        current_session_id=data.get("current_session_id") or "",
        created_at=data.get("created_at") or timestamp_default,
        creation_time_persisted=bool(data.get("created_at")),
        updated_at=data.get("updated_at") or timestamp_default,
        builtin=data.get("builtin"),
        extension_owner=data.get("extension_owner"),
        extension_creation_request=data.get("extension_creation_request"),
    )
    return _with_builtin_capabilities(agent)


def _with_builtin_capabilities(agent: Agent) -> Agent:
    """Return ``agent`` with the fixed capabilities of a built-in Agent; others unchanged."""
    if agent.builtin is None:
        return agent
    profile = app_chat_profile(agent)
    if profile is not None:
        tool_access = ToolAccess(
            mode=TOOL_ACCESS_MODE_SELECTED, allowed=profile.tools, fixed=True, exact=True
        )
    elif agent.builtin == LIBRARIAN_BUILTIN:
        tool_access = _LIBRARIAN_TOOL_ACCESS
    else:
        tool_access = live_agent_tool_access(agent.tool_access)
    return replace(
        agent,
        tool_access=tool_access,
        allowed_skills=list(profile.skills) if profile is not None else agent.allowed_skills,
        memory_prompt_mode=MEMORY_PROMPT_MODE_OFF,
        project_memory_enabled=False,
        custom_system_prompt_enabled=False,
        librarian_enabled=False,
        root_project_id=None,
        context_commands=[],
        tools={},
        tool_loading=None,
        permission_rules=None,
        permission_profile=None,
    )


def live_agent_tool_access(tool_access: ToolAccess) -> ToolAccess:
    """Return a Live Agent's Tool policy: the user's choice, with the Live Tools usable.

    Only a policy with ``live_call`` resolves the Live Tools, and only a Live
    Agent's has it. The policy is fixed: only the Tools it names activate, together with their
    followers (such as ``background_tasks`` beside the shell Tool).
    """
    return replace(tool_access, fixed=True, live_call=True)


def _agent_document(agent: Agent, *, workspace: str) -> JsonObject:
    """Return the persisted ``agent.json`` fields of one Agent."""
    persisted = asdict(agent)
    persisted["tool_access"] = agent.tool_access.to_dict()
    if agent.placement is None:
        persisted.pop("placement")
    else:
        persisted["placement"] = {
            key: value for key, value in asdict(agent.placement).items() if value is not None
        }
    if not persisted["tools"]:
        persisted.pop("tools")
    if not persisted["delegation_bindings"]:
        persisted.pop("delegation_bindings")
    if not persisted["excluded_skills"]:
        persisted.pop("excluded_skills")
    if not persisted["context_commands"]:
        persisted.pop("context_commands")
    if persisted["top_p"] is None:
        persisted.pop("top_p")
    if persisted["tool_loading"] is None:
        persisted.pop("tool_loading")
    if agent.permission_profile is None:
        persisted.pop("permission_profile")
    if agent.permission_rules is None or agent.permission_profile is not None:
        persisted.pop("permission_rules")
    else:
        persisted["permission_rules"] = permission_rules_to_dict(agent.permission_rules)
    if persisted["extension_creation_request"] is None:
        persisted.pop("extension_creation_request")
    if persisted["extension_owner"] is None:
        persisted.pop("extension_owner")
    if persisted["builtin"] is None:
        persisted.pop("builtin")
    if not persisted["description"]:
        persisted.pop("description")
    persisted.pop("skill_agent_id")
    if not persisted.pop("creation_time_persisted"):
        persisted.pop("created_at")
    persisted["workspace"] = workspace
    return persisted


def _agent_order_document(order: _AgentOrderDocument) -> JsonObject:
    return {"revision": order.revision, "agent_ids": list(order.agent_ids)}


def _agent_rename_document(rename: AgentRename) -> JsonObject:
    return {
        "source_id": rename.source_id,
        "target_id": rename.target_id,
        "staging_name": rename.staging_name,
        "rollback": rename.rollback,
        "channel_reply_keys": [list(key) for key in rename.channel_reply_keys],
    }


def _agent_rename_from_data(data: Mapping[str, Any]) -> AgentRename:
    """Build the record from a document validated by ``validate_agent_rename_data``."""
    return AgentRename(
        source_id=data["source_id"],
        target_id=data["target_id"],
        staging_name=data.get("staging_name"),
        rollback=bool(data.get("rollback", False)),
        channel_reply_keys=tuple(
            (channel_id, reply_id) for channel_id, reply_id in data.get("channel_reply_keys", [])
        ),
    )


def _apply_defaults(agent: Agent, defaults: AgentDefaults) -> Agent:
    changes = bake_agent_defaults(
        model=agent.model,
        fallback_models=agent.fallback_models,
        temperature=agent.temperature,
        top_p=agent.top_p,
        thinking_effort=agent.thinking_effort,
        tool_loading=agent.tool_loading,
        permission_rules=agent.permission_rules,
        defaults=defaults,
    )
    if agent.builtin is not None:
        # Built-in Agents never load Tools on demand and keep full access.
        changes.pop("tool_loading", None)
        changes.pop("permission_rules", None)
    elif agent.tool_loading == {}:
        changes.setdefault("tool_loading", None)
    if not changes:
        return agent
    return replace(agent, **changes)


def _validate_agent_id(agent_id: str) -> None:
    if not is_valid_agent_id(agent_id):
        raise InvalidAgentIdError(
            "Agent id must be 1-64 characters using only letters, numbers, hyphen, or underscore"
        )


def _validate_new_agent_id(agent_id: str) -> None:
    """Validate an id a user picks for a new or renamed Agent.

    The id names the Agent's directory, so a name Windows reserves is refused on
    every platform, and so are the ids of the built-in Agents in any case; existing
    Agents keep their ids.
    """
    _validate_agent_id(agent_id)
    if is_reserved_name(agent_id):
        raise InvalidAgentIdError(reserved_name_message("Agent id", agent_id))
    builtin = _BUILTIN_BY_ID.get(agent_id.casefold())
    if builtin is not None:
        raise InvalidAgentIdError(
            f"Agent id {agent_id} is reserved for vBot's built-in "
            f"{BUILTIN_AGENT_NAMES[builtin]} Agent; choose another id"
        )

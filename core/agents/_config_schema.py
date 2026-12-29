"""Document shapes, diagnostics and validated reads for the Identity Agent store."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, cast

from core.agents._types import (
    BUILTIN_AGENT_IDS,
    BUILTIN_AGENT_NAMES,
    BUILTIN_AGENTS,
    AgentError,
    BuiltinAgent,
)
from core.config_validation import (
    JsonConfigValidationError,
    JsonDiagnostic,
    JsonObject,
    JsonValidationReport,
    add_error,
    error_diagnostic,
    load_validated_json_file,
    validate_allowed_string,
    validate_json_file,
    validate_non_empty_string,
    validate_optional_path_string,
    validate_optional_string_list,
    validate_required_fields,
    validate_string,
    validate_string_list,
    warn_unknown_keys,
)
from core.json_documents import (
    OPAQUE,
    JsonDocumentFormat,
    json_document,
    json_map,
    json_object,
    strip_unknown_fields,
    validate_format_version,
    warn_unknown_fields,
)
from core.memory import (
    MEMORY_PROMPT_MODES,
)
from core.permissions import (
    normalize_permission_rules,
)
from core.settings import (
    is_valid_agent_id,
)
from core.settings.validation import (
    COMPACTION_POLICY_SHAPE,
    validate_optional_compaction_policy,
    validate_temperature_diagnostic,
    validate_thinking_effort_diagnostic,
    validate_top_p_diagnostic,
)
from core.tools.availability import (
    BASH_ALLOWED_ENV_KEY,
    BASH_TOOL_SETTINGS_KEY,
    TOOL_ACCESS_FIELDS,
    normalize_env_keys,
    normalize_tool_access,
)
from core.tools.tool_loading import TOOL_LOADING_FIELDS, normalize_tool_loading
from core.utils.context_commands import context_commands_problem
from core.utils.user_order import validate_order_fields

from ._config import (
    _ALLOWLIST_WILDCARD,
    _BASH_TOOL_SETTING_FIELDS,
    _BUILTIN_BY_ID,
    _EXCLUDED_SKILLS_WILDCARD_ERROR,
    _SUBAGENT_TOOL_SETTING_FIELDS,
    _validate_fallback_models,
    _validate_permission_profile,
)
from ._workspace import _validate_workspace


def _builtin_id_taken_warning(builtin: str) -> str:
    """Say that an Agent of the user holds the reserved id of a built-in Agent."""
    agent_id = BUILTIN_AGENT_IDS[builtin]  # type: ignore[index]
    name = BUILTIN_AGENT_NAMES[builtin]  # type: ignore[index]
    return (
        f"{agent_id} is the id of vBot's built-in {name} Agent, so that Agent is unavailable "
        f"while this Agent holds it; rename this Agent (vbot agent rename {agent_id} <new-id>) "
        f"and restart vBot to create the {name} Agent"
    )


_AGENT_CONFIG_FIELDS = frozenset(
    {
        "allowed_skills",
        "builtin",
        "extension_owner",
        "extension_creation_request",
        "compaction_policy",
        "context_commands",
        "created_at",
        "delegation_bindings",
        "placement",
        "current_session_id",
        "description",
        "custom_system_prompt_enabled",
        "excluded_skills",
        "fallback_models",
        "id",
        "librarian_enabled",
        "memory_prompt_mode",
        "project_memory_enabled",
        "model",
        "name",
        "permission_profile",
        "permission_rules",
        "root_project_id",
        "tools",
        "temperature",
        "thinking_effort",
        "tool_access",
        "tool_loading",
        "top_p",
        "updated_at",
        "workspace",
    }
)

_AGENT_ORDER_FIELDS = frozenset({"agent_ids", "revision"})

_AGENT_RENAME_FIELDS = frozenset(
    {"source_id", "target_id", "staging_name", "rollback", "channel_reply_keys"}
)

# The sibling directory a case-only rename passes through: ``.<id>.rename-<hex>.tmp``.
_RENAME_STAGING_NAME = re.compile(r"\.[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.rename-[0-9a-f]{32}\.tmp")

AGENT_FORMAT_VERSION = 1
AGENT_ORDER_FORMAT_VERSION = 1
AGENT_RENAME_FORMAT_VERSION = 1

TOOL_ACCESS_SHAPE = json_object(TOOL_ACCESS_FIELDS)
TOOL_LOADING_SHAPE = json_object(TOOL_LOADING_FIELDS)
AGENT_SHAPE = json_document(
    _AGENT_CONFIG_FIELDS,
    {
        "compaction_policy": COMPACTION_POLICY_SHAPE,
        "tool_access": TOOL_ACCESS_SHAPE,
        "tool_loading": TOOL_LOADING_SHAPE,
        # A part this vBot does not know makes the Agent invalid instead of being
        # left out (``validate_permission_rules_diagnostics``), so there is nothing
        # to strip or merge back: the owner writes the whole set.
        "permission_rules": OPAQUE,
        # Unknown placement fields invalidate the lock rather than silently opening it.
        "placement": OPAQUE,
        "delegation_bindings": json_map(OPAQUE),
        "tools": json_map(
            OPAQUE,
            known={
                BASH_TOOL_SETTINGS_KEY: json_object(_BASH_TOOL_SETTING_FIELDS),
                "subagent": json_object(_SUBAGENT_TOOL_SETTING_FIELDS),
            },
        ),
    },
)
AGENT_ORDER_SHAPE = json_document(_AGENT_ORDER_FIELDS)
AGENT_RENAME_SHAPE = json_document(_AGENT_RENAME_FIELDS)


def validate_agent_order_file(order_path: str | Path) -> JsonValidationReport:
    """Validate the optional persisted Identity Agent order document."""
    return validate_json_file(order_path, validate_agent_order_data, missing_ok=True)


def validate_agent_order_data(data: Any) -> list[JsonDiagnostic]:
    """Validate a decoded raw ``agents/order.json`` document."""
    diagnostics: list[JsonDiagnostic] = []
    if not isinstance(data, dict):
        return [error_diagnostic("$", f"Expected a JSON object, got {type(data).__name__}")]
    if not validate_format_version(diagnostics, data, AGENT_ORDER_FORMAT_VERSION):
        return diagnostics

    warn_unknown_keys(diagnostics, "$", data, AGENT_ORDER_SHAPE.fields, "agent order field")
    validate_order_fields(
        diagnostics, data, ids_field="agent_ids", valid_id=is_valid_agent_id, item_label="Agent"
    )
    return diagnostics


def validate_agent_rename_file(rename_path: str | Path) -> JsonValidationReport:
    """Validate the optional pending Identity Agent rename record."""
    return validate_json_file(rename_path, validate_agent_rename_data, missing_ok=True)


def validate_agent_rename_data(data: Any) -> list[JsonDiagnostic]:
    """Validate a decoded raw ``agents/rename-pending.json`` document."""
    diagnostics: list[JsonDiagnostic] = []
    if not isinstance(data, dict):
        return [error_diagnostic("$", f"Expected a JSON object, got {type(data).__name__}")]
    if not validate_format_version(diagnostics, data, AGENT_RENAME_FORMAT_VERSION):
        return diagnostics

    warn_unknown_keys(diagnostics, "$", data, AGENT_RENAME_SHAPE.fields, "agent rename field")
    validate_required_fields(diagnostics, "$", data, frozenset({"source_id", "target_id"}))
    for field_name in ("source_id", "target_id"):
        if field_name in data and not is_valid_agent_id(data[field_name]):
            add_error(diagnostics, f"$.{field_name}", "must be a valid Agent id")
    if "source_id" in data and data.get("source_id") == data.get("target_id"):
        add_error(diagnostics, "$.target_id", "must differ from source_id")
    staging_name = data.get("staging_name")
    if staging_name is not None and not (
        isinstance(staging_name, str) and _RENAME_STAGING_NAME.fullmatch(staging_name)
    ):
        add_error(diagnostics, "$.staging_name", "must be null or a rename staging directory name")
    if "rollback" in data and not isinstance(data["rollback"], bool):
        add_error(diagnostics, "$.rollback", "must be a boolean")
    keys = data.get("channel_reply_keys", [])
    if not isinstance(keys, list) or any(
        not isinstance(key, list)
        or len(key) != 2
        or not all(isinstance(part, str) and part for part in key)
        for key in keys
    ):
        add_error(
            diagnostics, "$.channel_reply_keys", "must be an array of Channel and reply id pairs"
        )
    return diagnostics


def validate_agent_file(agent_path: str | Path) -> JsonValidationReport:
    """Validate one persisted ``agent.json`` without consuming it."""
    return validate_json_file(agent_path, validate_agent_data, missing_ok=False)


def load_validated_agent_json(agent_path: str | Path) -> JsonObject:
    """Load the modeled fields of one schema-valid ``agent.json``.

    Unknown fields are left out; the Agent writer merges them back from disk.
    """
    try:
        data = load_validated_json_file(agent_path, validate_agent_data, missing_ok=False)
    except JsonConfigValidationError as error:
        raise AgentError(str(error)) from error
    return cast("JsonObject", strip_unknown_fields(data, AGENT_SHAPE))


def validate_agent_data(data: Any) -> list[JsonDiagnostic]:
    """Validate a decoded raw ``agent.json`` document."""
    diagnostics: list[JsonDiagnostic] = []
    if not isinstance(data, dict):
        return [error_diagnostic("$", f"Expected a JSON object, got {type(data).__name__}")]
    if not validate_format_version(diagnostics, data, AGENT_FORMAT_VERSION):
        return diagnostics

    warn_unknown_keys(diagnostics, "$", data, AGENT_SHAPE.fields, "agent field")
    if "delegation_bindings" in data:
        from ._delegation import validate_bindings

        diagnostics.extend(validate_bindings(data["delegation_bindings"]))
    if "placement" in data:
        from ._placement import validate_placement

        diagnostics.extend(
            validate_placement(
                data["placement"], agent_id=data.get("id"), builtin=data.get("builtin")
            )
        )
    creation = data.get("extension_creation_request")
    if creation is not None and (
        not isinstance(creation, dict)
        or set(creation) != {"id", "hash"}
        or not all(isinstance(value, str) and value for value in creation.values())
    ):
        add_error(
            diagnostics, "$.extension_creation_request", "must hold nonempty id and hash strings"
        )
    agent_id = data.get("id")
    _validate_agent_config_id(diagnostics, "$.id", agent_id)
    validate_non_empty_string(diagnostics, "$.name", data.get("name"), required=False)
    validate_non_empty_string(
        diagnostics, "$.extension_owner", data.get("extension_owner"), required=False
    )
    validate_string(diagnostics, "$.description", data.get("description"), required=False)
    validate_string(diagnostics, "$.model", data.get("model"), required=False)
    _validate_fallback_models_diagnostics(
        diagnostics, "$.fallback_models", data.get("fallback_models")
    )
    workspace = data.get("workspace")
    validate_optional_path_string(diagnostics, "$.workspace", workspace)
    if isinstance(workspace, str) and workspace:
        try:
            _validate_workspace(workspace)
        except AgentError as error:
            add_error(diagnostics, "$.workspace", str(error).removeprefix("workspace "))
    validate_non_empty_string(
        diagnostics,
        "$.root_project_id",
        data.get("root_project_id"),
        required=False,
    )
    validate_temperature_diagnostic(
        diagnostics, "$.temperature", data.get("temperature"), allow_none=True
    )
    validate_top_p_diagnostic(diagnostics, "$.top_p", data.get("top_p"), allow_none=True)
    validate_thinking_effort_diagnostic(
        diagnostics,
        "$.thinking_effort",
        data.get("thinking_effort"),
        allow_none=True,
    )
    if data.get("memory_prompt_mode") is not None:
        validate_allowed_string(
            diagnostics,
            "$.memory_prompt_mode",
            data["memory_prompt_mode"],
            frozenset(MEMORY_PROMPT_MODES),
        )
    if data.get("project_memory_enabled") is not None and not isinstance(
        data["project_memory_enabled"], bool
    ):
        add_error(diagnostics, "$.project_memory_enabled", "must be a boolean")
    if data.get("tool_access") is not None:
        tool_access = data["tool_access"]
        warn_unknown_fields(
            diagnostics, "$.tool_access", tool_access, TOOL_ACCESS_SHAPE, label="tool_access field"
        )
        try:
            normalize_tool_access(strip_unknown_fields(tool_access, TOOL_ACCESS_SHAPE))
        except ValueError as error:
            add_error(diagnostics, "$.tool_access", str(error))
    if data.get("tool_loading") is not None:
        validate_tool_loading_diagnostics(diagnostics, "$.tool_loading", data["tool_loading"])
    if data.get("permission_rules") is not None:
        validate_permission_rules_diagnostics(
            diagnostics, "$.permission_rules", data["permission_rules"]
        )
    if data.get("permission_profile") is not None:
        try:
            _validate_permission_profile(data["permission_profile"], data.get("permission_rules"))
        except AgentError as error:
            add_error(diagnostics, "$.permission_profile", str(error))
    if data.get("allowed_skills") is not None:
        validate_string_list(diagnostics, "$.allowed_skills", data["allowed_skills"])
    excluded_skills = data.get("excluded_skills")
    validate_optional_string_list(diagnostics, "$.excluded_skills", excluded_skills)
    if isinstance(excluded_skills, list) and _ALLOWLIST_WILDCARD in excluded_skills:
        add_error(
            diagnostics,
            "$.excluded_skills",
            _EXCLUDED_SKILLS_WILDCARD_ERROR.removeprefix("excluded_skills "),
        )
    if (problem := context_commands_problem(data.get("context_commands"))) is not None:
        add_error(diagnostics, "$.context_commands", problem)
    if data.get("tools") is not None:
        _validate_agent_tools_diagnostics(diagnostics, data["tools"])
    if data.get("custom_system_prompt_enabled") is not None and not isinstance(
        data["custom_system_prompt_enabled"], bool
    ):
        add_error(diagnostics, "$.custom_system_prompt_enabled", "must be a boolean")
    if data.get("librarian_enabled") is not None and not isinstance(
        data["librarian_enabled"], bool
    ):
        add_error(diagnostics, "$.librarian_enabled", "must be a boolean")
    builtin = data.get("builtin")
    if builtin is not None:
        if not isinstance(builtin, str) or builtin not in BUILTIN_AGENTS:
            add_error(diagnostics, "$.builtin", f"must be null or one of: {sorted(BUILTIN_AGENTS)}")
        elif agent_id != (expected_id := BUILTIN_AGENT_IDS[cast(BuiltinAgent, builtin)]):
            add_error(
                diagnostics,
                "$.builtin",
                f"is valid only for the Agent id {expected_id}",
            )
    elif isinstance(agent_id, str) and agent_id in _BUILTIN_BY_ID:
        # The Agent of the user keeps working; doctor says why the built-in one does not.
        diagnostics.append(
            JsonDiagnostic(
                severity="warning",
                path="$.id",
                message=_builtin_id_taken_warning(_BUILTIN_BY_ID[agent_id]),
            )
        )
    validate_optional_compaction_policy(
        diagnostics, data.get("compaction_policy"), "$.compaction_policy"
    )
    validate_string(diagnostics, "$.created_at", data.get("created_at"), required=False)
    validate_string(diagnostics, "$.updated_at", data.get("updated_at"), required=False)
    if data.get("current_session_id") is not None:
        validate_string(
            diagnostics, "$.current_session_id", data.get("current_session_id"), required=False
        )
    return diagnostics


def _validate_agent_tools_diagnostics(diagnostics: list[JsonDiagnostic], tools: Any) -> None:
    if not isinstance(tools, dict):
        add_error(diagnostics, "$.tools", "must be an object")
        return
    for tool_name, tool_settings in tools.items():
        if not isinstance(tool_name, str) or not tool_name:
            add_error(diagnostics, "$.tools", "keys must be non-empty strings")
            continue
        path = f"$.tools.{tool_name}"
        if tool_settings is None:
            continue
        if not isinstance(tool_settings, dict):
            add_error(diagnostics, path, "must be an object")
    bash = tools.get(BASH_TOOL_SETTINGS_KEY)
    if isinstance(bash, dict):
        bash_path = f"$.tools.{BASH_TOOL_SETTINGS_KEY}"
        warn_unknown_keys(
            diagnostics,
            bash_path,
            bash,
            _BASH_TOOL_SETTING_FIELDS,
            "bash setting",
        )
        if BASH_ALLOWED_ENV_KEY in bash:
            try:
                normalize_env_keys(
                    bash[BASH_ALLOWED_ENV_KEY],
                    field_name=f"tools.{BASH_TOOL_SETTINGS_KEY}.{BASH_ALLOWED_ENV_KEY}",
                )
            except ValueError as error:
                add_error(
                    diagnostics,
                    f"{bash_path}.{BASH_ALLOWED_ENV_KEY}",
                    str(error),
                )
    subagent = tools.get("subagent")
    if not isinstance(subagent, dict):
        return
    warn_unknown_keys(
        diagnostics,
        "$.tools.subagent",
        subagent,
        _SUBAGENT_TOOL_SETTING_FIELDS,
        "subagent setting",
    )
    if subagent.get("allowed_agents") is not None:
        validate_string_list(
            diagnostics,
            "$.tools.subagent.allowed_agents",
            subagent["allowed_agents"],
        )


def validate_tool_loading_diagnostics(
    diagnostics: list[JsonDiagnostic], path: str, value: Any
) -> None:
    """Report a stored ``tool_loading`` object that cannot load; unknown fields only warn."""
    warn_unknown_fields(diagnostics, path, value, TOOL_LOADING_SHAPE, label="tool_loading field")
    try:
        normalize_tool_loading(strip_unknown_fields(value, TOOL_LOADING_SHAPE))
    except ValueError as error:
        add_error(diagnostics, path, str(error))


def validate_permission_rules_diagnostics(
    diagnostics: list[JsonDiagnostic], path: str, value: Any
) -> None:
    """Report a stored ``permission_rules`` object that cannot apply, an unknown part included.

    An invalid rule set makes its whole document invalid, so the Agent never runs
    with fewer restrictions than its stored rules name: a part this vBot does not
    know, such as one a newer vBot added, may restrict. The write guard then keeps
    the file as it is.
    """
    try:
        normalize_permission_rules(value)
    except ValueError as error:
        add_error(diagnostics, path, str(error))


def _validate_agent_config_id(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    if not isinstance(value, str) or not value:
        add_error(diagnostics, path, "must be a non-empty string")
    elif not is_valid_agent_id(value):
        add_error(
            diagnostics,
            path,
            "must be 1-64 characters using only letters, numbers, hyphen, or underscore",
        )


def _validate_fallback_models_diagnostics(
    diagnostics: list[JsonDiagnostic], path: str, items: Any
) -> None:
    if items is None:
        return
    try:
        _validate_fallback_models(path, items)
    except AgentError as error:
        add_error(diagnostics, path, str(error).removeprefix(f"{path} "))


AGENT_FORMAT = JsonDocumentFormat(
    name="Agent config",
    version=AGENT_FORMAT_VERSION,
    shape=AGENT_SHAPE,
    validate=validate_agent_data,
)
AGENT_ORDER_FORMAT = JsonDocumentFormat(
    name="Agent order",
    version=AGENT_ORDER_FORMAT_VERSION,
    shape=AGENT_ORDER_SHAPE,
    validate=validate_agent_order_data,
)
AGENT_RENAME_FORMAT = JsonDocumentFormat(
    name="Agent rename",
    version=AGENT_RENAME_FORMAT_VERSION,
    shape=AGENT_RENAME_SHAPE,
    validate=validate_agent_rename_data,
)


def _validated_agent_data(agent_path: Path) -> JsonObject:
    data = load_validated_agent_json(agent_path)
    directory_id = agent_path.parent.name
    if data["id"] != directory_id:
        raise AgentError(
            f"{agent_path}: Agent id {data['id']!r} does not match directory {directory_id!r}"
        )
    return data

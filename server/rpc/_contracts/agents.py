"""Identity Agent and Project contracts, including shared defaults and Team overrides."""

from __future__ import annotations

from core.memory import MEMORY_PROMPT_MODES
from core.settings import ALLOWED_THINKING_EFFORTS
from core.settings.agent_defaults import MAX_TEMPERATURE, MAX_TOP_P, MIN_TEMPERATURE, MIN_TOP_P

from .common import (
    ServiceDefinition,
    array,
    boolean,
    enum,
    integer,
    nonempty,
    nullable,
    obj,
    params,
    service,
    string,
)

_ID = nonempty("Existing entity id; the owning service validates its scope and existence.")
_EXPECTED_INCARNATION = nonempty("Creation stamp of the Identity Agent the caller opened.")
_STRINGS = array(string())
_NAMES = array(nonempty())
_TEMPERATURE = {"type": "number", "minimum": MIN_TEMPERATURE, "maximum": MAX_TEMPERATURE}
_TOP_P = {"type": "number", "minimum": MIN_TOP_P, "maximum": MAX_TOP_P}
_THINKING = enum(*sorted(ALLOWED_THINKING_EFFORTS))
_TOOL_NAME = {**nonempty(), "not": {"const": "*"}}
_TOOL_NAMES = array(_TOOL_NAME)

PERMISSION_RULES = obj(
    {
        "read": nullable(enum("anywhere", "work_area")),
        "write": nullable(enum("anywhere", "work_area", "scratch")),
        "commands": nullable(enum("any", "listed")),
        "web": nullable(enum("any", "listed")),
        "allow": nullable(array(string("Permission Rule, e.g. Read({workdir}/docs/**)."))),
        "deny": nullable(array(string("Permission Rule, e.g. Shell(git push)."))),
    }
)
TOOL_LOADING = obj({"on_demand": boolean(), "always_loaded": _TOOL_NAMES})
TOOL_ACCESS = {
    "oneOf": [
        obj(
            {
                "mode": enum("selected"),
                "allowed": _TOOL_NAMES,
                "denied": _TOOL_NAMES,
                "granted": _TOOL_NAMES,
            },
            ("mode", "allowed"),
        ),
        obj(
            {"mode": enum("all", "none"), "denied": _TOOL_NAMES, "granted": _TOOL_NAMES}, ("mode",)
        ),
    ]
}
COMPACTION_POLICY = obj(
    {
        "enabled": boolean(),
        "trigger": nullable(
            {
                "oneOf": [
                    obj(
                        {
                            "type": enum("context_ratio"),
                            "threshold": nullable(
                                {"type": "number", "exclusiveMinimum": 0, "maximum": 1}
                            ),
                            "tokens": nullable(integer(1)),
                        }
                    ),
                    obj({"type": enum("input_tokens"), "tokens": nullable(integer(1))}, ("type",)),
                ]
            }
        ),
        "strategy": nullable(
            {
                "oneOf": [
                    obj(
                        {
                            "type": enum("summary_tail"),
                            "tail_tokens": nullable(integer(1)),
                            "summary_model": nullable(
                                string("Model binding, or null for inheritance.")
                            ),
                        }
                    ),
                    obj({"type": enum("continuation")}, ("type",)),
                ]
            }
        ),
    },
    ("enabled", "trigger", "strategy"),
)
_CONTEXT_COMMANDS = nullable(
    array(
        {
            **nonempty("One shell command line run when a Session starts."),
            "maxLength": 4000,
            "pattern": r"^[^\r\n]+$",
        }
    )
)
_PLACEMENT = {
    "oneOf": [
        obj({"kind": enum("chat", "helper")}, ("kind",)),
        obj({"kind": enum("private"), "owner_id": _ID}, ("kind", "owner_id")),
    ]
}
# Tool-specific settings are deliberately extensible: Extensions own their own
# nested configuration. The built-in special cases still have useful schemas.
_TOOLS = obj(
    {
        "bash": nullable(obj({"allowed_env": _STRINGS})),
        "subagent": nullable(obj({"allowed_agents": _STRINGS}, additional=True)),
    },
    additional=True,
)
_TOOLS["description"] = "Per-Tool settings keyed by Tool name; Extension Tools own their values."

AGENT_FIELDS = {
    "name": nullable(string()),
    "description": nullable(string()),
    "model": string("Model binding; an empty value inherits the shared default."),
    "fallback_models": {**_STRINGS, "maxItems": 5},
    "memory_prompt_mode": enum(*MEMORY_PROMPT_MODES),
    "project_memory_enabled": boolean(),
    "temperature": nullable(_TEMPERATURE),
    "top_p": nullable(_TOP_P),
    "thinking_effort": nullable(_THINKING),
    "tool_access": TOOL_ACCESS,
    "allowed_skills": _STRINGS,
    "excluded_skills": array({**nonempty(), "not": {"const": "*"}}),
    "tools": _TOOLS,
    "custom_system_prompt_enabled": boolean(),
    "compaction_policy": nullable(COMPACTION_POLICY),
    "tool_loading": nullable(TOOL_LOADING),
    "librarian_enabled": boolean(),
    "permission_rules": nullable(PERMISSION_RULES),
    "permission_profile": nullable(nonempty("Named permission profile.")),
    "placement": _PLACEMENT,
}
OPERATOR_AGENT_FIELDS = frozenset({"permission_rules", "permission_profile", "tool_access"})
_SERVICE_AGENT_FIELDS = {
    name: schema for name, schema in AGENT_FIELDS.items() if name not in OPERATOR_AGENT_FIELDS
}
_AGENT_UPDATE_FIELDS = {
    **AGENT_FIELDS,
    "expected_incarnation": _EXPECTED_INCARNATION,
    "current_session_id": nullable(_ID),
    "workspace": nullable(string("Absolute Workspace path, or null to use the default.")),
    "root_project_id": nullable(_ID),
    "copy_workspace_identity_files": boolean(),
    "subagent_allow": _STRINGS,
    "context_commands": _CONTEXT_COMMANDS,
}
_AGENT_UPDATE = {
    **params(
        {
            "id": _ID,
            **{
                name: schema
                for name, schema in _AGENT_UPDATE_FIELDS.items()
                if name not in OPERATOR_AGENT_FIELDS
            },
        },
        ("id",),
    ),
    "not": {"required": ["tools", "subagent_allow"]},
}
_PROJECT_FIELDS = {
    "cwd": nonempty("Existing repository directory; its files remain owned by the repository."),
    "display_name": nullable(string()),
    "default_agent": nullable(_ID),
    "default_model": nullable(nonempty("Configured Model binding.")),
    "default_temperature": nullable(_TEMPERATURE),
    "default_thinking_effort": nullable(_THINKING),
    "default_top_p": nullable(_TOP_P),
    "sources": array(
        obj(
            {
                "id": nonempty("Source catalog id or folder:<path>; unknown ids remain inert."),
                "enabled": boolean(),
                "agent_paths": nullable(_NAMES),
            },
            ("id",),
        )
    ),
    "model_mappings": obj(additional=nonempty("Configured vBot Model binding.")),
    "auto_load": nullable(_NAMES),
    "auto_instructions": boolean(),
    "folder_instructions": boolean(),
    "memory_enabled": boolean(),
    "skills_project_disabled": _NAMES,
}
_PROJECT_OVERRIDES = {
    "model": nonempty("Configured Model binding."),
    "temperature": _TEMPERATURE,
    "top_p": _TOP_P,
    "thinking_effort": _THINKING,
    "compaction_policy": COMPACTION_POLICY,
    "tool_access": nullable(TOOL_ACCESS),
    "tool_loading": TOOL_LOADING,
    "project_memory_enabled": boolean(),
    "permission_rules": PERMISSION_RULES,
}

SERVICE_DEFINITIONS: tuple[ServiceDefinition, ...] = (
    service("agent.list", "query", params(), ("agents",), "List Identity Agents in user order."),
    service(
        "agent.get",
        "query",
        params({"id": _ID, "expected_incarnation": _EXPECTED_INCARNATION}, ("id",)),
        ("agents",),
        "Read an Identity Agent's effective configuration.",
    ),
    service(
        "agent.create",
        "execute",
        params({"id": _ID, **_SERVICE_AGENT_FIELDS}, ("id",)),
        ("agents",),
        "Create an Identity Agent through the canonical Agent store.",
    ),
    service(
        "agent.update",
        "execute",
        _AGENT_UPDATE,
        ("agents", "sessions"),
        "Update Agent configuration; Tools and subagent_allow cannot be sent together.",
    ),
    service(
        "agent.rename",
        "execute",
        params({"id": _ID, "new_id": _ID}, ("id", "new_id")),
        ("agents", "sessions", "channels", "cron", "inputs"),
        "Rename an Identity Agent and retarget references under lifecycle guards.",
    ),
    service(
        "agent.delete",
        "execute",
        params(
            {"id": _ID, "permanent": boolean(), "expected_incarnation": _EXPECTED_INCARNATION},
            ("id",),
        ),
        ("agents", "sessions", "archive"),
        "Archive an Agent; permanent also purges its archive.",
    ),
    service(
        "agent.reorder",
        "execute",
        params(
            {"agent_ids": _STRINGS, "expected_revision": integer(0)},
            ("agent_ids", "expected_revision"),
        ),
        ("agents",),
        "Store the complete Agent order against the last observed order_revision.",
    ),
    service(
        "agent.soul.get",
        "query",
        params({"id": _ID, "expected_incarnation": _EXPECTED_INCARNATION}, ("id",)),
        ("agents",),
        "Read SOUL.md content and its optimistic-concurrency revision.",
    ),
    service(
        "agent.soul.set",
        "execute",
        params(
            {
                "id": _ID,
                "content": string(),
                "revision": string(),
                "expected_incarnation": _EXPECTED_INCARNATION,
            },
            ("id", "content", "revision"),
        ),
        ("agents",),
        "Replace SOUL.md only when the supplied revision is current.",
    ),
    service(
        "agent.suggest_description",
        "execute",
        params({"id": _ID, "expected_incarnation": _EXPECTED_INCARNATION}, ("id",)),
        (),
        "Ask the Agent's Model to draft a description without saving it.",
    ),
    service(
        "project.list",
        "query",
        params({"include_scan": boolean()}),
        ("projects",),
        "List Projects in user order, optionally including cached source scans.",
    ),
    service(
        "project.show",
        "query",
        params({"project_id": _ID}, ("project_id",)),
        ("projects", "skills"),
        "Read a Project and refresh its source and Skill scan.",
    ),
    service(
        "project.detect",
        "query",
        params({"cwd": nullable(_ID)}),
        ("projects",),
        "Detect supported Project sources in an existing directory.",
    ),
    service(
        "project.add",
        "execute",
        params(_PROJECT_FIELDS, ("cwd",)),
        ("projects",),
        "Register a repository as a Project, deriving its stable id from its display name.",
    ),
    service(
        "project.set",
        "execute",
        {
            **params(
                {"project_id": _ID, **_PROJECT_FIELDS, "context_commands": _CONTEXT_COMMANDS},
                ("project_id",),
            ),
            "minProperties": 2,
        },
        ("projects", "skills"),
        "Update at least one Project field and invalidate derived catalogs.",
    ),
    service(
        "project.reorder",
        "execute",
        params(
            {"project_ids": _STRINGS, "expected_revision": integer(0)},
            ("project_ids", "expected_revision"),
        ),
        ("projects",),
        "Store the complete Project order against the last observed order_revision.",
    ),
    service(
        "project.rm",
        "execute",
        params(
            {
                "project_id": _ID,
                "copy_rooted_agent_identity_files": boolean(),
                "permanent": boolean(),
            },
            ("project_id",),
        ),
        ("projects", "agents", "sessions", "archive"),
        "Archive a Project and its Sessions without deleting its repository.",
    ),
    service(
        "project.set_override",
        "execute",
        {
            **params(
                {
                    "project_id": _ID,
                    "agent_id": _ID,
                    "field": enum(
                        *(name for name in _PROJECT_OVERRIDES if name not in OPERATOR_AGENT_FIELDS)
                    ),
                    "value": {"description": "Value matching the selected override field."},
                },
                ("project_id", "agent_id", "field", "value"),
            ),
            "allOf": [
                {
                    "if": {"properties": {"field": {"const": field}}},
                    "then": {"properties": {"value": schema}},
                }
                for field, schema in _PROJECT_OVERRIDES.items()
            ],
        },
        ("projects", "agents", "skills"),
        "Override one Project Team Agent setting.",
    ),
    service(
        "project.clear_override",
        "execute",
        params(
            {
                "project_id": _ID,
                "agent_id": _ID,
                "field": enum(
                    *(name for name in _PROJECT_OVERRIDES if name not in OPERATOR_AGENT_FIELDS)
                ),
            },
            ("project_id", "agent_id", "field"),
        ),
        ("projects", "agents", "skills"),
        "Clear one Project Team Agent override and resume inheritance.",
    ),
)

_AGENT_OPERATOR_FIELDS = dict.fromkeys(
    OPERATOR_AGENT_FIELDS,
    "Agent Permission Rules and Tool access are operator-owned configuration.",
)
_INLINE_RULE_GUARD = {
    "require_no_permission_profile": "Inline rule editors can require an unbound Agent.",
}
_REVIEWED_RULES = {
    "expected_profile_rules": "Reviewed permission changes require the approved effective rules.",
}
RPC_ONLY_FIELDS: dict[str, dict[str, str]] = {
    "agent.list": {"compact": "Accessors can share defaults across the roster."},
    "agent.create": {**_AGENT_OPERATOR_FIELDS, **_REVIEWED_RULES},
    "agent.update": {**_AGENT_OPERATOR_FIELDS, **_INLINE_RULE_GUARD, **_REVIEWED_RULES},
    "project.detect": {"ssh_directory": "Only an operator chooses an SSH destination."},
    "project.add": {"ssh_directory": "Only an operator can register an SSH working directory."},
    "project.set": {"ssh_directory": "Only an operator can change an SSH working directory."},
    "project.set_override": {**_INLINE_RULE_GUARD, **_REVIEWED_RULES},
    "project.clear_override": _REVIEWED_RULES,
}

SERVICE_EXCLUSIONS = {
    "agent.apply_access_defaults": (
        "Applying shared Tool and Skill defaults across Agents is an operator-only action."
    ),
    "agent.new_tools": "The WebUI's New Tools dialog asks the user; accessor-only.",
    "agent.apply_new_tools": (
        "Records the user's decision which Agents get new Tools; an operator-only action."
    ),
}

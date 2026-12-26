"""Public Settings edits and prompt configuration contracts."""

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
from .settings import SETTINGS_PATCH, SETTINGS_UPDATE

_STRING = string()
_ID = nonempty()
_PROMPT_SCOPE = nullable(
    {
        "oneOf": [
            obj({"type": enum("default"), "agent_id": enum(None, "")}),
            obj({"type": enum("agent"), "agent_id": _ID}, ("type", "agent_id")),
        ]
    }
)
_SCOPE = {"scope": _PROMPT_SCOPE}

SERVICE_DEFINITIONS: tuple[ServiceDefinition, ...] = (
    service(
        "settings.values",
        "query",
        params(),
        ("settings",),
        "Read effective public Settings without raw or secret values.",
    ),
    service(
        "settings.get",
        "query",
        params(),
        ("settings",),
        "Read the Settings editor projection and available configuration choices.",
    ),
    service(
        "settings.catalog",
        "query",
        params({"prefix": nullable(_STRING)}),
        ("settings",),
        "Discover public Settings paths with their types, defaults and current values.",
    ),
    service(
        "settings.get_path",
        "query",
        params({"path": _ID, "allow_missing": boolean()}, ("path",)),
        ("settings",),
        "Read one public Settings path with its effective/configured value and provenance.",
    ),
    service(
        "settings.patch",
        "execute",
        SETTINGS_PATCH,
        ("settings",),
        (
            "Atomically set or unset public Settings paths; canonical validation and "
            "live apply effects are preserved."
        ),
    ),
    service(
        "settings.update",
        "execute",
        SETTINGS_UPDATE,
        ("settings",),
        (
            "Apply structured Settings sections with optional base values for "
            "compare-and-set. Individual section schemas describe sparse versus "
            "complete updates."
        ),
    ),
)

PROMPT_SERVICES: tuple[ServiceDefinition, ...] = (
    service(
        "prompt.list",
        "query",
        params(_SCOPE),
        (),
        "Read System Prompt block definitions, content and available scopes.",
    ),
    service(
        "prompt.preview",
        "query",
        params(
            {
                **_SCOPE,
                "agent_id": _ID,
                "session_id": _ID,
                "working_project_id": nullable(_ID),
                "include_tools": boolean(),
                "include_blocks": boolean(),
            }
        ),
        (),
        (
            "Render an Agent's effective System Prompt and optionally Tool "
            "definitions; agent_id is required unless scope selects an Agent."
        ),
    ),
    service(
        "prompt.update",
        "execute",
        params({**_SCOPE, "id": _ID, "content": _STRING}, ("id", "content")),
        (),
        "Replace one System Prompt block through the live prompt owner.",
    ),
    service(
        "prompt.reset",
        "execute",
        params({**_SCOPE, "id": _ID}, ("id",)),
        (),
        "Reset one System Prompt block to its built-in content.",
    ),
    service(
        "prompt.set_layout",
        "execute",
        params(
            {
                **_SCOPE,
                "layout": array(
                    obj({"id": _ID, "enabled": boolean(), "source": nullable(_STRING)}, ("id",))
                ),
            },
            ("layout",),
        ),
        (),
        "Set ordered System Prompt blocks and their enabled states.",
    ),
    service(
        "prompt.create_block",
        "execute",
        params(
            {**_SCOPE, "slug": _ID, "content": nullable(_STRING), "position": nullable(integer(0))},
            ("slug",),
        ),
        (),
        "Create a custom System Prompt block at an optional zero-based position.",
    ),
    service(
        "prompt.remove_block",
        "execute",
        params({**_SCOPE, "id": _ID}, ("id",)),
        (),
        "Remove a custom System Prompt block.",
    ),
    service(
        "prompt.reset_layout",
        "execute",
        params(_SCOPE),
        (),
        "Restore the built-in System Prompt block layout.",
    ),
)

RPC_ONLY_FIELDS = {
    "settings.get": {"include_timezones": "Accessors can request the timezone catalog separately."},
    "settings.update": {
        "include_timezones": "Accessors can request the timezone catalog separately.",
    },
}

SERVICE_EXCLUSIONS = {
    "settings.get_raw": (
        "Raw persisted Settings bypass the public, secret-free Settings "
        "contract; use settings.values or settings.get_path."
    ),
    "settings.timezones": "The Accessor's Settings editor reads the server's IANA catalog.",
    "settings.set_service_key": (
        "Writes global web-service credentials; use the operator credential surface."
    ),
}

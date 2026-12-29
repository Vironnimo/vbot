"""Connection, Provider, Model and Task Model contracts."""

from core.model_tasks.constants import SUPPORTED_TASK_TYPES
from core.models.models import MODEL_TASK_ORDER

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
from .settings import MODEL_TASKS, TASK_OPTIONS

_STRING = string()
_ID = nonempty()
_STRINGS = array(_STRING)
_CONNECTION = {"provider_id": _ID, "connection_id": _ID, "account": nullable(_ID)}
_MODEL_FILTER = nullable({"anyOf": [_STRING, _STRINGS]})
_CUSTOM_CAPABILITIES = obj(
    {
        "vision": boolean(),
        "tools": boolean(),
        "json_mode": boolean(),
        "reasoning": boolean(),
        "input_modalities": _STRINGS,
        "output_modalities": _STRINGS,
        "supported_parameters": _STRINGS,
        "supported_voices": _STRINGS,
        "task_types": array(enum(*MODEL_TASK_ORDER)),
        "task_options": {
            **obj(additional=True),
            "description": "Task-owned option definitions, validated by the Provider catalog.",
        },
    }
)
_CUSTOM_MODEL = obj(
    {
        "name": _ID,
        "context_window": nullable(integer(1)),
        "max_output_tokens": nullable(integer(1)),
        "capabilities": _CUSTOM_CAPABILITIES,
    }
)
_CUSTOM_PROVIDER = obj(
    {
        "id": {**_ID, "pattern": "^[a-z0-9]+(?:-[a-z0-9]+)*$"},
        "name": _ID,
        "adapter": enum("openai_compatible"),
        "base_url": {
            **_ID,
            "format": "uri",
            "description": "HTTP(S) API base URL without credentials, query or fragment.",
        },
        "auth": enum("api_key", "none"),
        "models_endpoint": nullable(_ID),
        "defaults": {
            **obj(
                {
                    "max_tokens": integer(1),
                    "temperature": {"type": "number"},
                    "top_p": {"type": "number"},
                },
                additional=True,
            ),
            "description": "Adapter-owned request defaults; additional JSON fields are retained.",
        },
        "models": obj(additional=_CUSTOM_MODEL),
        "wire": nullable(
            {
                **obj(additional=True),
                "description": (
                    "Provider-owned wire profile; the canonical wire parser validates its "
                    "versioned format. Null removes the profile."
                ),
            }
        ),
    },
    ("id", "name", "adapter", "base_url"),
)

SERVICE_DEFINITIONS: tuple[ServiceDefinition, ...] = (
    service(
        "connection.list",
        "query",
        params(),
        ("providers",),
        "List Provider Connections without credentials.",
    ),
    service(
        "connection.set_enabled",
        "execute",
        params(
            {"provider_id": _ID, "connection_id": _ID, "enabled": boolean()},
            ("provider_id", "connection_id", "enabled"),
        ),
        ("providers", "models"),
        "Enable or disable an existing Provider Connection.",
    ),
    service(
        "provider.custom_list",
        "query",
        params(),
        ("providers",),
        "List Custom Provider definitions and revision tokens, without API keys.",
    ),
    service(
        "provider.custom_save",
        "execute",
        params({"provider": _CUSTOM_PROVIDER, "expected_revision": _ID}, ("provider",)),
        ("providers", "models"),
        (
            "Create or replace a secret-free Custom Provider. Use expected_revision "
            "for optimistic concurrency, or 'absent' to create only if the id is free; "
            "configure credentials through the "
            "operator's credential surface."
        ),
    ),
    service(
        "provider.custom_delete",
        "execute",
        params({"provider_id": _ID}, ("provider_id",)),
        ("providers", "models", "data_store"),
        "Delete a Custom Provider through its canonical owner, including its stored credential.",
    ),
    service(
        "provider.connection_status",
        "query",
        params(_CONNECTION, ("provider_id", "connection_id")),
        ("providers",),
        "Read a Connection's authentication status without returning credentials.",
    ),
    service(
        "provider.disconnect",
        "execute",
        params(_CONNECTION, ("provider_id", "connection_id")),
        ("providers",),
        "Disconnect a Provider account or disable an external Connection.",
    ),
    service(
        "provider.routing_options",
        "query",
        params({"provider_id": enum("openrouter"), "model_id": nullable(_ID)}, ("provider_id",)),
        ("providers", "models"),
        "Read available OpenRouter routing providers for all Models or one Model.",
    ),
    service(
        "provider.usage",
        "query",
        params({"connections": nullable(array(_ID))}),
        ("providers",),
        "Read selected Connections' current upstream usage windows and limits.",
    ),
    service(
        "provider.usage_history",
        "query",
        params(
            {
                "since": nullable(string("ISO 8601 timestamp; missing offset means UTC.")),
                "until": nullable(string("ISO 8601 timestamp; missing offset means UTC.")),
            }
        ),
        ("providers",),
        "Read retained Provider usage observations in an optional time window.",
    ),
    service(
        "provider.usage_history.clear",
        "execute",
        params(),
        ("providers",),
        "Delete retained Provider usage observations; Session statistics are unchanged.",
    ),
    service(
        "model.list",
        "query",
        params(
            {
                "provider_id": nullable(_STRING),
                **dict.fromkeys(
                    (
                        "capability",
                        "capabilities",
                        "task",
                        "tasks",
                        "task_type",
                        "task_types",
                        "input_modality",
                        "input_modalities",
                        "output_modality",
                        "output_modalities",
                        "query",
                    ),
                    _MODEL_FILTER,
                ),
                "min_context_window": nullable(integer(0)),
                "sort": enum("name", "usage"),
            }
        ),
        ("models", "providers"),
        (
            "Find usable Models by capability, task, modalities and text, ordered by "
            "name or recent usage."
        ),
    ),
    service(
        "model.get",
        "query",
        params({"model": _ID}, ("model",)),
        ("models", "providers"),
        "Read one Model's catalog facts and effective Connection wire profiles.",
    ),
    service(
        "model.favorites",
        "query",
        params(),
        ("model_favorites",),
        "Read the shared favorite Model ids.",
    ),
    service(
        "model.set_favorite",
        "execute",
        params({"model": _ID, "favorite": boolean()}, ("model", "favorite")),
        ("model_favorites",),
        "Set a Model's shared favorite state.",
    ),
    service(
        "model.forget_wire_facts",
        "execute",
        params({"model": _ID, "connection": nullable(_ID)}, ("model",)),
        ("models",),
        "Forget learned wire facts for a Provider or Model, optionally limited to one Connection.",
    ),
    service(
        "model.refresh_db",
        "execute",
        params({"provider_id": nullable(_ID), "target": enum("runtime")}),
        ("models",),
        (
            "Refresh the running application's Model catalog. Editing packaged "
            "system resources is not part of this service."
        ),
    ),
)

TASK_MODEL_SERVICES: tuple[ServiceDefinition, ...] = (
    service("task_model.settings", "query", params(), ("settings",), "Read Task Model bindings."),
    service(
        "task_model.update",
        "execute",
        params(
            {
                "model_tasks": MODEL_TASKS,
                "base": nullable(obj({"model_tasks": MODEL_TASKS}, ("model_tasks",))),
            },
            ("model_tasks",),
        ),
        ("settings",),
        "Update Task Model bindings through their owner, optionally checking previous bindings.",
    ),
    service(
        "task_model.list_targets",
        "query",
        params({"task_type": enum(*sorted(SUPPORTED_TASK_TYPES))}, ("task_type",)),
        ("models", "providers"),
        "Discover usable local and Provider Task Model targets.",
    ),
    service(
        "task_model.status",
        "query",
        params({"task_type": enum(*sorted(SUPPORTED_TASK_TYPES))}, ("task_type",)),
        ("settings", "models"),
        "Read whether one bound Task Model is configured and usable.",
    ),
    service(
        "task_model.options",
        "query",
        params(
            {"task_type": enum(*sorted(SUPPORTED_TASK_TYPES)), "target": nullable(_ID)},
            ("task_type",),
        ),
        ("settings", "models"),
        "Discover a Task Model target's complete option schema, defaults and effective values.",
    ),
    service(
        "task_model.patch_options",
        "execute",
        params(
            {
                "task_type": enum(*sorted(SUPPORTED_TASK_TYPES)),
                "set": TASK_OPTIONS,
                "unset": array(_ID),
            },
            ("task_type",),
        ),
        ("settings",),
        "Set or unset target-owned options; overlapping or empty changes are rejected.",
    ),
    service(
        "task_model.local_setup_status",
        "query",
        params({"target": {**_ID, "pattern": "^local/"}}, ("target",)),
        (),
        "Read one local Task Model engine's installation state.",
    ),
    service(
        "task_model.local_setup_install",
        "execute",
        params({"target": {**_ID, "pattern": "^local/"}}, ("target",)),
        (),
        "Start or join the fixed installation of one local Task Model engine.",
    ),
    service(
        "task_model.local_setup_cancel",
        "execute",
        params({"target": {**_ID, "pattern": "^local/"}}, ("target",)),
        (),
        "Cancel a local Task Model engine installation while retaining completed downloads.",
    ),
    service(
        "task_model.local_memory_status",
        "query",
        params(),
        (),
        "Read loaded local Task Models and memory use.",
    ),
    service(
        "task_model.local_unload",
        "execute",
        params({"target": {**_ID, "pattern": "^local/"}}, ("target",)),
        (),
        "Unload a local Task Model when its owner can release it.",
    ),
)

RPC_ONLY_FIELDS = {
    "provider.custom_delete": {
        "expected_revision": "Accessors can pin deletion to the definition the operator confirmed.",
    },
    "provider.custom_save": {
        "api_key": "Provider credentials are configured through the operator credential surface.",
    },
    "provider.connection_status": {
        "recheck_rejected": "Accessors can request an explicit check after a rejected sign-in.",
    },
    "model.list": {
        "compact": "Accessor Model pickers use a sparse list projection.",
        "include_connection_matches": "The CLI can list explicit alternative Connection matches.",
    },
    "model.refresh_db": {
        "expected_resources_dir": (
            "Packaged system catalogs are maintained by the serving checkout's operator."
        ),
    },
}

SERVICE_EXCLUSIONS = {
    "provider.connect": (
        "Starts an interactive account authentication flow and returns a login "
        "code; use the operator authentication surface."
    ),
    "provider.claude_code_login": (
        "Opens an interactive sign-in console for the installation's local Desktop."
    ),
    "provider.set_key": "Writes global Provider credentials; use the operator credential surface.",
    "provider.unset_key": (
        "Removes global Provider credentials; use the operator credential surface."
    ),
}

"""In-memory Settings section merges and effective-value conflict detection.

Storage owns the transaction and persistence. These rules keep its tolerant
normalization contract distinct from strict public update parsing.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from copy import deepcopy
from typing import Any

from core.model_tasks import SUPPORTED_TASK_TYPES, task_model_targets_equal
from core.model_tasks._binding_config import normalize_fallbacks
from core.settings._json_settings import settings_values_equal
from core.settings._rules import (
    APPEARANCE_FIELDS,
    ARCHIVE_FIELDS,
    DEBUG_FIELDS,
    LIBRARIAN_FIELDS,
    LOCAL_MODELS_FIELDS,
    MODEL_TASK_BINDING_FIELDS,
    RECALL_FIELDS,
    REFLECTION_FIELDS,
    WEB_SEARCH_FIELDS,
    SettingsValidationError,
    effective_timezone_name,
    validate_timezone_name,
)
from core.settings.normalizers import (
    coerce_defaults_section,
    coerce_defaults_update,
    coerce_skills_update,
    extension_config_collision_message,
    normalize_agent_default_value,
    normalize_agent_defaults,
    normalize_appearance_settings,
    normalize_archive_settings,
    normalize_compaction_settings,
    normalize_debug_settings,
    normalize_defaults_settings,
    normalize_extensions_settings,
    normalize_json_object,
    normalize_librarian_settings,
    normalize_live_assistant_settings,
    normalize_local_models_settings,
    normalize_model_task_settings,
    normalize_notification_settings,
    normalize_permission_settings,
    normalize_providers_settings,
    normalize_recall_settings,
    normalize_reflection_settings,
    normalize_session_title_settings,
    normalize_skill_directories,
    normalize_speech_settings,
    normalize_subagent_integer,
    normalize_web_fetch_settings,
    normalize_web_search_settings,
    stored_extension_config_keys,
    validate_supported_agent_default_fields,
)
from core.settings.paths import SUBAGENT_SETTING_DEFAULTS, build_effective_settings
from core.utils.errors import StorageError

_MISSING = object()


def updated_permission_profiles(
    current: object, changes: Mapping[str, Any], base: Mapping[str, Any] | None
) -> tuple[dict[str, dict[str, object]], tuple[str, ...]]:
    """Apply whole-profile edits to a private copy and report any stale base values."""
    from core.permissions import (
        custom_permission_profile_name,
        normalize_custom_permission_profile,
        normalize_permission_profiles,
        permission_rules_to_dict,
    )

    def definition(name: str, value: object) -> dict[str, object] | None:
        if value is None:
            custom_permission_profile_name(name)
            return None
        return permission_rules_to_dict(normalize_custom_permission_profile(name, value))

    profiles = normalize_permission_profiles(current)
    stale = []
    for name, value in changes.items():
        edited = definition(name, value)
        previous = profiles.get(name)
        if edited == previous:
            continue
        if base is not None and name in base and definition(name, base[name]) != previous:
            stale.append(f"permission_profiles[{json.dumps(name, ensure_ascii=False)}]")
        if edited is None:
            del profiles[name]
        else:
            profiles[name] = edited
    return profiles, tuple(stale)


def apply_appearance_settings(
    settings: dict[str, Any],
    appearance: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge Appearance settings into an in-memory settings mapping."""

    if not isinstance(appearance, Mapping):
        raise StorageError("Appearance settings must be a mapping")

    unsupported_fields = sorted(set(appearance) - APPEARANCE_FIELDS)
    if unsupported_fields:
        raise StorageError(f"Unsupported appearance settings: {', '.join(unsupported_fields)}")

    previous = settings.get("appearance")
    merged = dict(previous) if isinstance(previous, Mapping) else {}
    merged.update(appearance)
    settings["appearance"] = {**merged, **normalize_appearance_settings(merged)}
    return dict(settings["appearance"])


def apply_speech_settings(
    settings: dict[str, Any],
    speech: Mapping[str, Any],
) -> dict[str, Any]:
    """Replace the complete server-owned speech settings section."""

    normalized = normalize_speech_settings(speech)
    settings["speech"] = normalized
    return normalized


def apply_skill_directory_settings(
    settings: dict[str, Any],
    directories: Any,
) -> list[str]:
    """Merge extra skill directories into an in-memory settings mapping."""

    normalized_directories = normalize_skill_directories(directories)
    settings["skill_directories"] = normalized_directories
    return normalized_directories


def apply_subagent_settings(
    settings: dict[str, Any],
    subagents: Mapping[str, Any],
) -> dict[str, int]:
    """Merge Sub-Agent settings into an in-memory settings mapping."""

    if not isinstance(subagents, Mapping):
        raise StorageError("Sub-agent settings must be a mapping")

    expected_fields = set(SUBAGENT_SETTING_DEFAULTS)
    unsupported_fields = sorted(set(subagents) - expected_fields)
    if unsupported_fields:
        raise StorageError(f"Unsupported sub-agent settings: {', '.join(unsupported_fields)}")

    missing_fields = sorted(expected_fields - set(subagents))
    if missing_fields:
        raise StorageError(f"Missing sub-agent settings: {', '.join(missing_fields)}")

    normalized_subagents = {
        key: normalize_subagent_integer(key, subagents[key], default)
        for key, default in SUBAGENT_SETTING_DEFAULTS.items()
    }
    settings.update(normalized_subagents)
    return normalized_subagents


def apply_session_title_settings(
    settings: dict[str, Any],
    session_titles: Mapping[str, Any],
) -> dict[str, Any]:
    """Replace the complete automatic Session-title settings section."""
    normalized = normalize_session_title_settings(session_titles)
    settings["session_titles"] = normalized
    return normalized


def apply_local_models_settings(
    settings: dict[str, Any],
    local_models: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge local-models settings into an in-memory settings mapping.

    Sparse per-key merge: a ``null`` window removes the key (the model
    falls back to the default cap), an integer sets it, and unmentioned
    keys are preserved.
    """

    if not isinstance(local_models, Mapping):
        raise StorageError("Local-models settings must be a mapping")

    unsupported_fields = sorted(set(local_models) - LOCAL_MODELS_FIELDS)
    if unsupported_fields:
        raise StorageError(f"Unsupported local_models settings: {', '.join(unsupported_fields)}")

    update_windows = local_models.get("context_windows")
    if not isinstance(update_windows, Mapping):
        raise StorageError("local_models.context_windows must be a mapping")

    merged = dict(normalize_local_models_settings(settings.get("local_models"))["context_windows"])
    for key, value in update_windows.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value

    normalized = normalize_local_models_settings({"context_windows": merged})
    settings["local_models"] = normalized
    return dict(normalized)


def apply_providers_settings(
    settings: dict[str, Any],
    providers: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge Provider configuration while preserving Connections and Custom Providers."""

    if not isinstance(providers, Mapping):
        raise StorageError("Provider settings must be a mapping")
    unsupported_fields = sorted(set(providers) - {"openrouter", "claude_agent"})
    if unsupported_fields:
        raise StorageError(
            f"Unsupported public providers settings: {', '.join(unsupported_fields)}"
        )
    if not providers:
        raise StorageError("Provider settings must include a Provider setting")

    current = normalize_providers_settings(settings.get("providers"))
    candidate = {
        "connections": current["connections"],
        "custom": current["custom"],
        "openrouter": providers.get("openrouter", current["openrouter"]),
        "claude_agent": providers.get("claude_agent", current["claude_agent"]),
    }
    normalized = normalize_providers_settings(candidate)
    settings["providers"] = normalized
    return dict(normalized)


def apply_reflection_settings(
    settings: dict[str, Any],
    reflection: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge reflection settings into an in-memory settings mapping."""

    if not isinstance(reflection, Mapping):
        raise StorageError("Reflection settings must be a mapping")

    unsupported_fields = sorted(set(reflection) - REFLECTION_FIELDS)
    if unsupported_fields:
        raise StorageError(f"Unsupported reflection settings: {', '.join(unsupported_fields)}")

    normalized_reflection = normalize_reflection_settings(
        {
            **normalize_reflection_settings(settings.get("reflection")),
            **dict(reflection),
        }
    )
    settings["reflection"] = normalized_reflection
    return dict(normalized_reflection)


def apply_librarian_settings(
    settings: dict[str, Any],
    librarian: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge Librarian settings into an in-memory settings mapping."""

    if not isinstance(librarian, Mapping):
        raise StorageError("Librarian settings must be a mapping")
    unsupported_fields = sorted(set(librarian) - LIBRARIAN_FIELDS)
    if unsupported_fields:
        raise StorageError(f"Unsupported librarian settings: {', '.join(unsupported_fields)}")

    normalized_librarian = normalize_librarian_settings(
        {
            **normalize_librarian_settings(settings.get("librarian")),
            **dict(librarian),
        }
    )
    settings["librarian"] = normalized_librarian
    return dict(normalized_librarian)


def apply_notification_settings(
    settings: dict[str, Any],
    notifications: Mapping[str, Any],
) -> dict[str, bool]:
    """Merge desktop-notification switches into an in-memory settings mapping."""

    if not isinstance(notifications, Mapping):
        raise StorageError("Notification settings must be a mapping")

    normalized = normalize_notification_settings(
        {
            **normalize_notification_settings(settings.get("notifications")),
            **dict(notifications),
        }
    )
    settings["notifications"] = normalized
    return dict(normalized)


def apply_extensions_settings(
    settings: dict[str, Any],
    extensions: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge the ``extensions`` section into an in-memory settings mapping."""

    if not isinstance(extensions, Mapping):
        raise StorageError("Extensions settings must be a mapping")

    normalized_extensions = normalize_extensions_settings(extensions, for_update=True)
    # A section save (including enable/disable) sends only the effective config.
    # Preserve the original keys and the inactive data the caller never saw.
    stored = dict(normalized_extensions["config"])
    for name, keys in stored_extension_config_keys(settings).items():
        if name not in stored:
            if len(keys) > 1:
                raise StorageError(extension_config_collision_message(keys))
            continue
        value = stored.pop(name)
        for key in keys[:-1]:
            stored[key] = settings["extensions"]["config"][key]
        stored[keys[-1]] = value
    settings["extensions"] = {**normalized_extensions, "config": stored}
    return normalized_extensions


def apply_recall_settings(
    settings: dict[str, Any],
    recall: Mapping[str, Any],
) -> dict[str, str]:
    """Merge recall settings into an in-memory settings mapping."""

    if not isinstance(recall, Mapping):
        raise StorageError("Recall settings must be a mapping")

    unsupported_fields = sorted(set(recall) - RECALL_FIELDS)
    if unsupported_fields:
        raise StorageError(f"Unsupported recall settings: {', '.join(unsupported_fields)}")

    normalized_recall = normalize_recall_settings(recall)
    settings["recall"] = normalized_recall
    return dict(normalized_recall)


def apply_debug_settings(
    settings: dict[str, Any],
    debug: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge debug settings into an in-memory settings mapping."""

    if not isinstance(debug, Mapping):
        raise StorageError("Debug settings must be a mapping")

    unsupported_fields = sorted(set(debug) - DEBUG_FIELDS)
    if unsupported_fields:
        raise StorageError(f"Unsupported debug settings: {', '.join(unsupported_fields)}")

    normalized_debug = normalize_debug_settings(
        {
            **normalize_debug_settings(settings.get("debug")),
            **dict(debug),
        }
    )
    previous_debug = settings.get("debug")
    settings["debug"] = {
        **(dict(previous_debug) if isinstance(previous_debug, Mapping) else {}),
        **normalized_debug,
    }
    return dict(normalized_debug)


def apply_permission_settings(
    settings: dict[str, Any],
    permissions: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge the ``permissions`` section into an in-memory settings mapping."""

    if not isinstance(permissions, Mapping):
        raise StorageError("Permissions settings must be a mapping")
    previous = settings.get("permissions")
    normalized = normalize_permission_settings(
        {**normalize_permission_settings(previous), **dict(permissions)}
    )
    settings["permissions"] = normalized
    return dict(normalized)


def apply_archive_settings(
    settings: dict[str, Any],
    archive: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge archive settings into an in-memory settings mapping."""

    if not isinstance(archive, Mapping):
        raise StorageError("Archive settings must be a mapping")

    unsupported_fields = sorted(set(archive) - ARCHIVE_FIELDS)
    if unsupported_fields:
        raise StorageError(f"Unsupported archive settings: {', '.join(unsupported_fields)}")

    normalized_archive = normalize_archive_settings(
        {
            **normalize_archive_settings(settings.get("archive")),
            **dict(archive),
        }
    )
    settings["archive"] = normalized_archive
    return dict(normalized_archive)


def apply_server_settings(
    settings: dict[str, Any],
    server: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge server settings into an in-memory settings mapping.

    The public ``server`` section persists to flat raw keys; unspecified
    fields keep their stored values (sparse merge).
    """

    if not isinstance(server, Mapping):
        raise StorageError("Server settings must be a mapping")

    unsupported_fields = sorted(set(server) - {"keep_awake", "resume_interrupted_runs", "timezone"})
    if unsupported_fields:
        raise StorageError(f"Unsupported server settings: {', '.join(unsupported_fields)}")

    if "keep_awake" in server:
        keep_awake = server["keep_awake"]
        if not isinstance(keep_awake, bool):
            raise StorageError("Server keep_awake setting must be a boolean")
        settings["keep_awake"] = keep_awake

    if "resume_interrupted_runs" in server:
        resume_interrupted_runs = server["resume_interrupted_runs"]
        if not isinstance(resume_interrupted_runs, bool):
            raise StorageError("Server resume_interrupted_runs setting must be a boolean")
        settings["resume_interrupted_runs"] = resume_interrupted_runs

    if "timezone" in server:
        try:
            settings["timezone"] = validate_timezone_name(
                server["timezone"], label="Server timezone setting"
            )
        except SettingsValidationError as error:
            raise StorageError(str(error)) from error

    return {
        "keep_awake": settings.get("keep_awake") is True,
        "resume_interrupted_runs": (
            settings["resume_interrupted_runs"]
            if isinstance(settings.get("resume_interrupted_runs"), bool)
            else True
        ),
        "timezone": effective_timezone_name(settings),
    }


def apply_web_fetch_settings(settings: dict[str, Any], value: Mapping[str, Any]) -> dict[str, Any]:
    current = normalize_web_fetch_settings(settings.get("web_fetch"))
    settings["web_fetch"] = normalize_web_fetch_settings({**current, **value})
    return dict(settings["web_fetch"])


def apply_web_search_settings(
    settings: dict[str, Any],
    web_search: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge web search settings into an in-memory settings mapping."""

    if not isinstance(web_search, Mapping):
        raise StorageError("Web search settings must be a mapping")

    unsupported_fields = sorted(set(web_search) - WEB_SEARCH_FIELDS)
    if unsupported_fields:
        raise StorageError(f"Unsupported web_search settings: {', '.join(unsupported_fields)}")

    current_settings = normalize_web_search_settings(settings.get("web_search"))
    raw_searxng_update = web_search.get("searxng", {})
    if raw_searxng_update is None:
        raw_searxng_update = {}
    if not isinstance(raw_searxng_update, Mapping):
        raise StorageError("Expected settings.web_search.searxng to be an object")

    normalized_web_search = normalize_web_search_settings(
        {
            **current_settings,
            **dict(web_search),
            "searxng": {
                **current_settings["searxng"],
                **dict(raw_searxng_update),
            },
        }
    )
    settings["web_search"] = normalized_web_search
    return dict(normalized_web_search)


def apply_model_task_settings(
    settings: dict[str, Any],
    model_tasks: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Merge task-model bindings into an in-memory settings mapping."""

    stored = settings.get("model_tasks")
    merged_model_tasks = normalize_model_task_settings(stored)

    for task_type, raw_binding in model_tasks.items():
        if task_type not in SUPPORTED_TASK_TYPES:
            raise StorageError(f"Unsupported model task type: {task_type}")
        if not isinstance(raw_binding, Mapping):
            raise StorageError(f"Model task binding {task_type} must be a mapping")

        unsupported_fields = sorted(set(raw_binding) - MODEL_TASK_BINDING_FIELDS)
        if unsupported_fields:
            raise StorageError(
                f"Unsupported model task settings for {task_type}: {', '.join(unsupported_fields)}"
            )

        current_binding = dict(merged_model_tasks.get(task_type, {}))
        target = current_binding.get("target", "")
        if "target" in raw_binding:
            raw_target = raw_binding["target"]
            if not isinstance(raw_target, str):
                raise StorageError(f"Model task target for {task_type} must be a string")
            target = raw_target.strip()

        if not target:
            merged_model_tasks.pop(task_type, None)
            continue

        options = (
            current_binding.get("options", {})
            if task_model_targets_equal(target, current_binding.get("target"))
            else {}
        )
        if "options" in raw_binding:
            options = normalize_json_object(
                raw_binding["options"],
                f"settings.model_tasks.{task_type}.options",
            )

        merged_model_tasks[task_type] = {
            "target": target,
            "options": options,
        }

        if "fallbacks" in raw_binding or "fallbacks" in current_binding:
            merged_model_tasks[task_type]["fallbacks"] = normalize_fallbacks(
                task_type, raw_binding.get("fallbacks", current_binding.get("fallbacks", []))
            )

    # Keep unedited inactive bindings on disk, including any future fields
    # the document writer restores into their otherwise empty objects.
    if merged_model_tasks or "model_tasks" in settings:
        settings["model_tasks"] = {
            **{key: value for key, value in (stored or {}).items() if key not in model_tasks},
            **merged_model_tasks,
        }

    return normalize_model_task_settings(settings.get("model_tasks"))


def apply_defaults(
    settings: dict[str, Any],
    section: str,
    values: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge defaults into an in-memory settings mapping."""

    merged_defaults = coerce_defaults_section(settings.get("defaults"))

    if section == "agent":
        current_agent_defaults = normalize_agent_defaults(merged_defaults.get("agent"))
        validate_supported_agent_default_fields(values)
        for field, value in values.items():
            normalized_value = normalize_agent_default_value(field, value)
            if normalized_value is None:
                current_agent_defaults.pop(field, None)
                continue
            current_agent_defaults[field] = normalized_value

        # A field reset does not remove its containing objects: the writer
        # restores unknown sibling fields into these otherwise-empty shapes.
        if current_agent_defaults or "agent" in merged_defaults:
            merged_defaults["agent"] = current_agent_defaults

    if merged_defaults or "defaults" in settings:
        settings["defaults"] = merged_defaults

    return normalize_defaults_settings(merged_defaults)


def apply_compaction_settings(
    settings: dict[str, Any],
    compaction: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge compaction settings into an in-memory settings mapping."""

    if not isinstance(compaction, Mapping):
        raise StorageError("Compaction settings must be a mapping")

    normalized_compaction = normalize_compaction_settings(
        {
            **normalize_compaction_settings(settings.get("compaction"), stored=True),
            **dict(compaction),
        }
    )
    settings["compaction"] = normalized_compaction
    return dict(normalized_compaction)


def _apply_live_assistant(settings: dict[str, Any], value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise StorageError("Live assistant settings must be a mapping")
    current = normalize_live_assistant_settings(settings.get("live_assistant"))
    normalized = normalize_live_assistant_settings({**current, **value})
    settings["live_assistant"] = normalized
    return dict(normalized)


def _apply_skills(settings: dict[str, Any], value: Any) -> dict[str, Any]:
    directories = coerce_skills_update(value)["directories"]
    return {"directories": apply_skill_directory_settings(settings, directories)}


def _apply_agent_defaults(settings: dict[str, Any], value: Any) -> dict[str, Any]:
    return apply_defaults(settings, "agent", coerce_defaults_update(value)["agent"])


_SECTION_APPLIERS: dict[str, Callable[[dict[str, Any], Any], Any]] = {
    "appearance": apply_appearance_settings,
    "speech": apply_speech_settings,
    "skills": _apply_skills,
    "subagents": apply_subagent_settings,
    "compaction": apply_compaction_settings,
    "defaults": _apply_agent_defaults,
    "recall": apply_recall_settings,
    "web_fetch": apply_web_fetch_settings,
    "web_search": apply_web_search_settings,
    "model_tasks": apply_model_task_settings,
    "providers": apply_providers_settings,
    "debug": apply_debug_settings,
    "archive": apply_archive_settings,
    "permissions": apply_permission_settings,
    "server": apply_server_settings,
    "extensions": apply_extensions_settings,
    "reflection": apply_reflection_settings,
    "librarian": apply_librarian_settings,
    "local_models": apply_local_models_settings,
    "live_assistant": _apply_live_assistant,
    "session_titles": apply_session_title_settings,
    "notifications": apply_notification_settings,
}


def apply_settings_update(
    settings: dict[str, Any], settings_update: Mapping[str, Any]
) -> dict[str, Any]:
    """Normalize and merge Settings sections into ``settings``; return each section's result."""

    unsupported_sections = sorted(set(settings_update) - set(_SECTION_APPLIERS))
    if unsupported_sections:
        raise StorageError(f"Unsupported settings sections: {', '.join(unsupported_sections)}")
    return {
        section: apply(settings, settings_update[section])
        for section, apply in _SECTION_APPLIERS.items()
        if section in settings_update
    }


def stale_setting_paths(
    settings: Mapping[str, Any],
    settings_update: Mapping[str, Any],
    base: Mapping[str, Any],
) -> tuple[str, ...]:
    """Public Settings paths the update would change although they no longer match ``base``.

    ``base`` holds the caller's view of the sections it edited, in the update's
    shape. Comparing effective values leaf by leaf means that only leaves the
    update actually changes are checked: another writer's change to a leaf the
    update leaves alone, or to the same value, is no conflict, while writing a
    stale value over a newer one is. A leaf absent from ``base`` is not checked.
    """

    current = build_effective_settings(dict(settings))
    candidate_settings = deepcopy(dict(settings))
    apply_settings_update(candidate_settings, settings_update)
    believed_settings = deepcopy(dict(settings))
    if "extensions" in base:
        # A replacement section in the caller's view does not remove stored keys.
        believed_settings.pop("extensions", None)
    apply_settings_update(believed_settings, base)
    believed = build_effective_settings(believed_settings)
    return tuple(
        ".".join(path)
        for path in _changed_leaves(current, build_effective_settings(candidate_settings), ())
        if not settings_values_equal(_lookup(believed, path), _lookup(current, path))
    )


def _changed_leaves(before: Any, after: Any, path: tuple[str, ...]) -> list[tuple[str, ...]]:
    if settings_values_equal(before, after):
        return []
    if path == ("appearance", "ui_layout"):
        return [path]
    if isinstance(before, Mapping) and isinstance(after, Mapping):
        return [
            changed
            for key in sorted(set(before) | set(after), key=str)
            for changed in _changed_leaves(
                before.get(key, _MISSING), after.get(key, _MISSING), (*path, str(key))
            )
        ]
    return [path]


def _lookup(document: Any, path: tuple[str, ...]) -> Any:
    for key in path:
        if not isinstance(document, Mapping) or key not in document:
            return _MISSING
        document = document[key]
    return document

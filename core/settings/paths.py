"""Resolve public Settings paths and prepare validated atomic patches over persisted Settings."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from difflib import get_close_matches
from typing import Any

from core.extensions.settings_schema import extension_name_error
from core.json_documents import OPAQUE, JsonShape, preserve_unknown_fields
from core.model_tasks.constants import SUPPORTED_TASK_TYPES
from core.settings._json_settings import settings_values_equal
from core.settings._path_definitions import (
    _DEFINITIONS,
    DEFAULT_ATTACHMENT_MAX_SIZE_BYTES,
    DEFAULT_SPEECH_UPLOAD_MAX_SIZE_BYTES,
    SUBAGENT_SETTING_DEFAULTS,
)
from core.settings._path_types import (
    _MISSING,
    APPLICATION_LIVE,
    APPLICATION_RESTART,
    DefinitionSegment,
    DynamicRemainder,
    DynamicSegment,
    JsonObject,
    PathSegment,
    ResolvedSetting,
    SettingDefinition,
    SettingsPatchOperation,
    SettingsPath,
    SettingsPathError,
)
from core.settings.agent_defaults import effective_agent_defaults
from core.settings.normalizers import (
    extension_config_collision_message,
    normalize_appearance_settings,
    normalize_archive_settings,
    normalize_compaction_settings,
    normalize_debug_settings,
    normalize_defaults_settings,
    normalize_extensions_settings,
    normalize_librarian_settings,
    normalize_live_assistant_settings,
    normalize_local_models_settings,
    normalize_model_favorites,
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
    normalize_transcription_audio_settings,
    normalize_web_fetch_settings,
    normalize_web_search_settings,
    stored_extension_config_keys,
)
from core.settings.settings import (
    effective_timezone_name,
)
from core.settings.validation import SETTINGS_SHAPE, validate_settings_data
from core.utils.config import DEFAULT_PORT, PORT_SETTING_KEYS
from core.utils.errors import StorageError

_IDENTIFIER_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


def parse_settings_path(raw_path: str) -> SettingsPath:
    """Parse dotted identifiers plus JSON-quoted bracket segments."""

    if not isinstance(raw_path, str) or not raw_path:
        raise SettingsPathError("settings path must be a non-empty string")
    if raw_path != raw_path.strip():
        raise SettingsPathError("settings path must not have surrounding whitespace")

    position = 0
    match = _IDENTIFIER_PATTERN.match(raw_path, position)
    if match is None:
        raise SettingsPathError(
            "settings path must start with an identifier such as 'web_search.provider'"
        )
    segments = [PathSegment(match.group(), quoted=False)]
    position = match.end()

    while position < len(raw_path):
        marker = raw_path[position]
        if marker == ".":
            match = _IDENTIFIER_PATTERN.match(raw_path, position + 1)
            if match is None:
                raise SettingsPathError(f"invalid identifier after position {position + 1}")
            segments.append(PathSegment(match.group(), quoted=False))
            position = match.end()
            continue
        if marker == "[":
            if not raw_path.startswith('"', position + 1):
                raise SettingsPathError("bracket path segments must be non-empty JSON strings")
            try:
                value, closing = json.JSONDecoder().raw_decode(raw_path, position + 1)
            except json.JSONDecodeError as error:
                raise SettingsPathError(
                    f"invalid quoted key at position {position}: {error.msg}"
                ) from error
            if closing >= len(raw_path) or raw_path[closing] != "]":
                raise SettingsPathError(f"quoted key at position {position} is missing closing ]")
            if not isinstance(value, str) or not value:
                raise SettingsPathError("bracket path segments must be non-empty JSON strings")
            segments.append(PathSegment(value, quoted=True))
            position = closing + 1
            continue
        raise SettingsPathError(
            f"unexpected character {marker!r} at position {position}; expected '.' or '['"
        )

    return SettingsPath(tuple(segments))


def setting_definitions() -> tuple[SettingDefinition, ...]:
    """Return the complete public Settings definition catalog."""

    return _DEFINITIONS


def resolve_setting(raw_path: str | SettingsPath) -> ResolvedSetting:
    """Resolve one concrete public path against the definition catalog."""

    path = parse_settings_path(raw_path) if isinstance(raw_path, str) else raw_path
    for definition in _DEFINITIONS:
        parameters = _match_definition(definition.pattern, path.segments)
        if parameters is not None:
            _validate_dynamic_parameters(parameters)
            return ResolvedSetting(path, definition, parameters)

    rendered = _format_input_path(path)
    templates = [definition.template for definition in _DEFINITIONS]
    suggestions = get_close_matches(rendered, templates, n=3, cutoff=0.35)
    suffix = f"; did you mean: {', '.join(suggestions)}" if suggestions else ""
    raise SettingsPathError(f"unknown settings path {rendered!r}{suffix}")


def build_effective_settings(raw_settings: JsonObject) -> JsonObject:
    """Build the normalized public Settings document from persisted data."""

    port = DEFAULT_PORT
    for key in PORT_SETTING_KEYS:
        if key in raw_settings:
            port = int(raw_settings[key])
            break

    appearance = normalize_appearance_settings(raw_settings.get("appearance"))
    defaults = normalize_defaults_settings(raw_settings.get("defaults"))
    defaults["agent"] = effective_agent_defaults(defaults.get("agent"))
    extensions = normalize_extensions_settings(raw_settings.get("extensions"))
    providers = normalize_providers_settings(raw_settings.get("providers"))
    speech = normalize_speech_settings(raw_settings.get("speech"))
    profiles: JsonObject = {}
    if "permission_profiles" in raw_settings:
        from core.permissions import normalize_permission_profiles

        profiles = normalize_permission_profiles(raw_settings["permission_profiles"])
    return {
        "server": {
            "port": port,
            "keep_awake": raw_settings.get("keep_awake") is True,
            "resume_interrupted_runs": resume_interrupted_runs_enabled(raw_settings),
            "timezone": effective_timezone_name(raw_settings),
        },
        "appearance": appearance,
        "models": {"favorites": normalize_model_favorites(raw_settings.get("model_favorites"))},
        "skills": {
            "directories": normalize_skill_directories(raw_settings.get("skill_directories"))
        },
        "extensions": {
            "directories": normalize_skill_directories(raw_settings.get("extension_directories")),
            **extensions,
        },
        "attachments": {
            "max_size_bytes": raw_settings.get("attachment_max_size_bytes")
            or DEFAULT_ATTACHMENT_MAX_SIZE_BYTES
        },
        "speech": {
            "upload_max_size_bytes": raw_settings.get("speech_upload_max_size_bytes")
            or DEFAULT_SPEECH_UPLOAD_MAX_SIZE_BYTES,
            **speech,
        },
        "subagents": {
            field: normalize_subagent_integer(field, raw_settings.get(field), default)
            for field, default in SUBAGENT_SETTING_DEFAULTS.items()
        },
        "compaction": normalize_compaction_settings(raw_settings.get("compaction"), stored=True),
        "defaults": defaults,
        "permission_profiles": profiles,
        "permissions": _tolerant_permission_settings(raw_settings.get("permissions")),
        "providers": providers,
        "recall": normalize_recall_settings(raw_settings.get("recall")),
        "reflection": normalize_reflection_settings(raw_settings.get("reflection")),
        "librarian": normalize_librarian_settings(raw_settings.get("librarian")),
        "web_search": normalize_web_search_settings(raw_settings.get("web_search")),
        "web_fetch": normalize_web_fetch_settings(raw_settings.get("web_fetch")),
        "debug": normalize_debug_settings(raw_settings.get("debug")),
        "archive": normalize_archive_settings(raw_settings.get("archive")),
        "live_assistant": normalize_live_assistant_settings(raw_settings.get("live_assistant")),
        "session_titles": normalize_session_title_settings(raw_settings.get("session_titles")),
        "local_models": normalize_local_models_settings(raw_settings.get("local_models")),
        "model_tasks": normalize_model_task_settings(raw_settings.get("model_tasks")),
        "notifications": normalize_notification_settings(raw_settings.get("notifications")),
    }


def parse_patch_operations(raw_operations: Any) -> list[SettingsPatchOperation]:
    """Validate a public patch payload before any Settings mutation."""

    if not isinstance(raw_operations, list) or not raw_operations:
        raise SettingsPathError("settings.patch requires a non-empty operations list")

    operations: list[SettingsPatchOperation] = []
    for index, raw_operation in enumerate(raw_operations):
        if not isinstance(raw_operation, dict):
            raise SettingsPathError(f"operations[{index}] must be an object")
        unknown = sorted(set(raw_operation) - {"op", "path", "value"})
        if unknown:
            raise SettingsPathError(
                f"operations[{index}] has unsupported fields: {', '.join(unknown)}"
            )
        operation = raw_operation.get("op")
        if not isinstance(operation, str) or operation not in {"set", "unset"}:
            raise SettingsPathError(f"operations[{index}].op must be set or unset")
        raw_path = raw_operation.get("path")
        if not isinstance(raw_path, str):
            raise SettingsPathError(f"operations[{index}].path must be a string")
        resolved = resolve_setting(raw_path)

        if operation == "set":
            if "value" not in raw_operation:
                raise SettingsPathError(f"operations[{index}] set requires value")
            value = raw_operation["value"]
            _validate_value(resolved.definition, value, resolved.canonical_path)
            try:
                copied_value = deepcopy(value)
            except RecursionError as error:
                # The JSON decoder can accept deeper values than a copy can visit.
                raise SettingsPathError(
                    f"operations[{index}].value exceeds JSON nesting limits"
                ) from error
            operations.append(SettingsPatchOperation("set", resolved, copied_value))
            continue

        if "value" in raw_operation:
            raise SettingsPathError(f"operations[{index}] unset must not include value")
        if not resolved.definition.unsettable:
            raise SettingsPathError(
                f"{resolved.canonical_path} cannot be unset independently; "
                "unset its owning object or set an explicit value"
            )
        operations.append(SettingsPatchOperation("unset", resolved))

    _reject_overlapping_operations(operations)
    return operations


def apply_settings_patch(
    raw_settings: JsonObject,
    operations: list[SettingsPatchOperation],
    *,
    preservation_source: JsonObject | None = None,
) -> tuple[JsonObject, tuple[str, ...]]:
    """Return a validated candidate for an atomic patch over known Settings.

    ``preservation_source`` is the validated document snapshot before unknown
    fields were stripped. It only decides whether an emptied ancestor still
    owns unknown fields; new values retain the usual strict validation.
    """

    original = deepcopy(raw_settings)
    candidate = deepcopy(raw_settings)
    source = original if preservation_source is None else preservation_source
    _prepare_structured_patch(candidate, operations)
    changed_paths: list[str] = []
    extension_keys = stored_extension_config_keys(original)
    for operation in operations:
        public_path = operation.resolved.path.values
        extension = operation.resolved.parameters.get("extension")
        keys = extension_keys.get(extension, []) if extension else []
        raw_path = _raw_path(public_path, keys)
        if operation.operation == "set":
            if public_path == ("server", "port"):
                before = next(
                    (original[key] for key in PORT_SETTING_KEYS if key in original),
                    _MISSING,
                )
                for key in PORT_SETTING_KEYS:
                    candidate.pop(key, None)
            else:
                before = _lookup(original, raw_path, _MISSING)
            _set_nested(candidate, raw_path, operation.value)
            if before is _MISSING or not settings_values_equal(before, operation.value):
                changed_paths.append(operation.resolved.canonical_path)
            continue

        before = _lookup(original, raw_path, _MISSING)
        if public_path == ("server", "port"):
            before = next(
                (original[key] for key in PORT_SETTING_KEYS if key in original),
                _MISSING,
            )
            for key in PORT_SETTING_KEYS:
                candidate.pop(key, None)
        elif (
            len(public_path) == 3
            and public_path[0] == "model_tasks"
            and public_path[-1] == "target"
        ):
            before = _lookup(original, raw_path[:-1], _MISSING)
            _delete_nested(candidate, raw_path[:-1], preservation_source=source)
        elif len(keys) > 1:
            if len(public_path) == 3:
                raise SettingsPathError(extension_config_collision_message(keys))
            # Keep even an empty winning object so older settings stay inactive.
            candidate["extensions"]["config"][keys[-1]].pop(raw_path[-1], None)
        else:
            _delete_nested(candidate, raw_path, preservation_source=source)
        if before is not _MISSING:
            changed_paths.append(operation.resolved.canonical_path)

    # A stored targetless binding stays inactive. Require a target on any
    # binding the patch writes, even when it edits only one of its options.
    checked = candidate
    tasks = candidate.get("model_tasks")
    if isinstance(tasks, dict):
        edited = {op.resolved.parameters.get("task") for op in operations}
        checked = {
            **candidate,
            "model_tasks": {
                name: binding
                for name, binding in tasks.items()
                if name in edited or not isinstance(binding, dict) or "target" in binding
            },
        }
    errors = [
        diagnostic
        for diagnostic in validate_settings_data(checked)
        if diagnostic.severity == "error"
    ]
    if errors:
        details = "; ".join(f"{item.path}: {item.message}" for item in errors)
        raise SettingsPathError(f"invalid settings patch: {details}")

    try:
        build_effective_settings(candidate)
        _check_patched_compaction(candidate, operations)
    except (StorageError, TypeError, ValueError) as error:
        raise SettingsPathError(f"invalid settings patch: {error}") from error

    return candidate, tuple(changed_paths)


def _check_patched_compaction(
    candidate: JsonObject, operations: list[SettingsPatchOperation]
) -> None:
    """Refuse a patched Compaction part that keeps a field its type does not use.

    Effective Settings ignore such a stored field (a hand edit must not break
    reads), so the parts a patch sets are checked here like any other input.
    """
    compaction = candidate.get("compaction")
    if not isinstance(compaction, dict):
        return
    parts = {
        operation.resolved.path.values[1]
        for operation in operations
        if operation.operation == "set"
        and operation.resolved.path.values[0] == "compaction"
        and len(operation.resolved.path.values) > 1
    }
    normalize_compaction_settings({part: compaction[part] for part in parts if part in compaction})


def setting_details(
    raw_settings: JsonObject,
    raw_path: str | SettingsPath,
    *,
    allow_missing: bool = False,
    effective: JsonObject | None = None,
    runtime_default: object | None = None,
) -> JsonObject:
    """Resolve one path, including any default from the live Provider or Extension schema."""

    resolved = resolve_setting(raw_path)
    if effective is None:
        effective = build_effective_settings(raw_settings)
    public_values = resolved.path.values
    extension = resolved.parameters.get("extension")
    keys = stored_extension_config_keys(raw_settings).get(extension, []) if extension else []
    raw_values = _raw_path(public_values, keys)
    value = _lookup(effective, public_values, _MISSING)
    configured_value = _lookup(raw_settings, raw_values, _MISSING)
    if public_values == ("server", "port"):
        configured_value = next(
            (raw_settings[key] for key in PORT_SETTING_KEYS if key in raw_settings),
            _MISSING,
        )

    definition = resolved.definition
    if runtime_default is not None:
        definition = replace(definition, default=runtime_default)
    elif public_values[:2] == ("speech", "transcription_audio") and public_values[2] != "profile":
        profile = effective["speech"]["transcription_audio"]["profile"]
        defaults = normalize_transcription_audio_settings({"profile": profile})
        definition = replace(definition, default=defaults[public_values[2]])
    elif (
        len(public_values) == 3 and public_values[0] == "compaction" and public_values[2] != "type"
    ):
        # Resetting one leaf keeps the selected Trigger or Strategy. Its
        # defaults can differ from the shipped Policy or omit that leaf.
        _, part, field = public_values
        variant = effective["compaction"][part]["type"]
        defaults = normalize_compaction_settings({part: {"type": variant}})[part]
        definition = replace(definition, default=defaults.get(field, _MISSING))

    if value is _MISSING and definition.has_default:
        value = definition.default
    if value is _MISSING and not allow_missing:
        raise SettingsPathError(f"settings path {resolved.canonical_path!r} is not configured")

    details = _definition_payload(definition)
    details.update(
        {
            "path": resolved.canonical_path,
            "configured": configured_value is not _MISSING,
            "source": (
                "configured"
                if configured_value is not _MISSING
                else "default"
                if value is not _MISSING
                else "unconfigured"
            ),
            "restart_required": False,
        }
    )
    if value is not _MISSING:
        details["value"] = deepcopy(value)
    if configured_value is not _MISSING:
        details["configured_value"] = deepcopy(configured_value)
    return details


def catalog_payload(prefix: str | None = None) -> list[JsonObject]:
    """Return definition metadata, optionally filtered by path prefix."""

    normalized_prefix = (prefix or "").strip()
    entries = []
    for definition in _DEFINITIONS:
        if normalized_prefix and not definition.template.startswith(normalized_prefix):
            continue
        entries.append({"path": definition.template, **_definition_payload(definition)})
    return entries


def _definition_payload(definition: SettingDefinition) -> JsonObject:
    payload: JsonObject = {
        "template": definition.template,
        "type": definition.value_type,
        "description": definition.description,
        "application": definition.application,
        "nullable": definition.nullable,
        "unsettable": definition.unsettable,
        "has_default": definition.has_default,
    }
    if definition.has_default:
        payload["default"] = deepcopy(definition.default)
    if definition.allowed_values:
        payload["allowed_values"] = list(definition.allowed_values)
    if definition.minimum is not None:
        payload["minimum"] = definition.minimum
        payload["exclusive_minimum"] = definition.exclusive_minimum
    if definition.maximum is not None:
        payload["maximum"] = definition.maximum
    return payload


def _prepare_structured_patch(
    candidate: JsonObject,
    operations: list[SettingsPatchOperation],
) -> None:
    """Seed discriminator-owned objects before applying independent leaf edits."""

    from core.model_tasks.model_tasks import task_model_targets_equal

    for operation in operations:
        path = operation.resolved.path.values
        if operation.operation != "set" or len(path) != 3:
            continue
        if path[0] == "model_tasks" and path[2] == "target":
            binding = _lookup(candidate, path[:-1], None)
            if isinstance(binding, dict):
                previous_target = binding.get("target")
                if not task_model_targets_equal(previous_target, operation.value):
                    binding.pop("options", None)
        elif path[0] == "compaction" and path[2] == "type":
            current_type = _lookup(candidate, path, operation.resolved.definition.default)
            if current_type != operation.value:
                _set_nested(candidate, path[:-1], {})


def _match_definition(
    pattern: tuple[DefinitionSegment, ...],
    segments: tuple[PathSegment, ...],
) -> dict[str, Any] | None:
    has_remainder = bool(pattern) and isinstance(pattern[-1], DynamicRemainder)
    if (not has_remainder and len(segments) != len(pattern)) or (
        has_remainder and len(segments) < len(pattern)
    ):
        return None

    parameters: dict[str, Any] = {}
    for index, expected in enumerate(pattern):
        if isinstance(expected, DynamicRemainder):
            remaining = segments[index:]
            if not remaining or any(not segment.quoted for segment in remaining):
                return None
            parameters[expected.name] = tuple(segment.value for segment in remaining)
            return parameters
        actual = segments[index]
        if isinstance(expected, DynamicSegment):
            if not actual.quoted:
                return None
            parameters[expected.name] = actual.value
            continue
        if actual.quoted or actual.value != expected:
            return None
    return parameters


def _validate_dynamic_parameters(parameters: dict[str, Any]) -> None:
    extension = parameters.get("extension")
    if extension is not None and (error := extension_name_error(extension)):
        raise SettingsPathError(error)
    task = parameters.get("task")
    if task is not None and task not in SUPPORTED_TASK_TYPES:
        allowed = ", ".join(sorted(SUPPORTED_TASK_TYPES))
        raise SettingsPathError(f"unsupported model task {task!r}; available tasks: {allowed}")
    model = parameters.get("model")
    if model is not None and not isinstance(model, str):
        raise SettingsPathError("dynamic Model key must be a string")
    connection = parameters.get("connection")
    if connection is not None and ":" not in connection:
        raise SettingsPathError("Provider Connection key must be '<provider>:<connection>'")


def _validate_value(definition: SettingDefinition, value: Any, path: str) -> None:
    if value is None:
        if definition.nullable:
            return
        raise SettingsPathError(f"{path} does not accept null")

    valid = {
        "boolean": isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, int | float)
        and not isinstance(value, bool)
        and (not isinstance(value, float) or math.isfinite(value)),
        "string": isinstance(value, str),
        "array": isinstance(value, list),
        "object": isinstance(value, dict),
        "json": True,
    }.get(definition.value_type, False)
    if not valid:
        raise SettingsPathError(f"{path} must be {definition.value_type}")
    if path == "extensions.disabled":
        for name in value:
            if isinstance(name, str) and (error := extension_name_error(name)):
                raise SettingsPathError(error)
    if definition.non_empty and isinstance(value, str) and not value.strip():
        raise SettingsPathError(f"{path} must be a non-empty string")
    if definition.allowed_values and value not in definition.allowed_values:
        allowed = ", ".join(repr(item) for item in definition.allowed_values)
        raise SettingsPathError(f"{path} must be one of: {allowed}")
    if definition.minimum is not None and isinstance(value, int | float):
        below = (
            value <= definition.minimum
            if definition.exclusive_minimum
            else value < definition.minimum
        )
        if below:
            operator = "greater than" if definition.exclusive_minimum else "at least"
            raise SettingsPathError(f"{path} must be {operator} {definition.minimum:g}")
    if (
        definition.maximum is not None
        and isinstance(value, int | float)
        and value > definition.maximum
    ):
        raise SettingsPathError(f"{path} must be at most {definition.maximum:g}")


def _reject_overlapping_operations(operations: list[SettingsPatchOperation]) -> None:
    paths = []
    for operation in operations:
        path = operation.resolved.path.values
        # Removing a Task Model target removes its entire binding.
        if (
            operation.operation == "unset"
            and len(path) == 3
            and path[0] == "model_tasks"
            and path[2] == "target"
        ):
            path = path[:-1]
        paths.append(path)
    for index, path in enumerate(paths):
        for other in paths[index + 1 :]:
            shared = min(len(path), len(other))
            if path[:shared] == other[:shared]:
                raise SettingsPathError(
                    "settings.patch operations must not duplicate or overlap paths: "
                    f"{_format_values(path)} and {_format_values(other)}"
                )


def refuse_approvals_default(raw_settings: Mapping[str, Any]) -> bool:
    """Whether Sessions without a choice of their own refuse approval requests without asking."""
    return bool(_tolerant_permission_settings(raw_settings.get("permissions"))["refuse_approvals"])


def resume_interrupted_runs_enabled(raw_settings: Mapping[str, Any]) -> bool:
    """Whether interrupted working Sessions resume automatically after a restart."""
    value = raw_settings.get("resume_interrupted_runs")
    return value if isinstance(value, bool) else True


def _tolerant_permission_settings(value: Any) -> JsonObject:
    """Read the ``permissions`` section; an invalid value keeps asking for approval."""
    try:
        return normalize_permission_settings(value)
    except StorageError:
        return normalize_permission_settings(None)


def _raw_path(public_path: tuple[str, ...], extension_keys: list[str]) -> tuple[str, ...]:
    if extension_keys:
        # A stored name can have padding. Address the same object that supplies
        # the effective config, or a field patch would hide all its siblings.
        return (*public_path[:2], extension_keys[-1], *public_path[3:])
    if public_path == ("server", "port"):
        return ("server_port",)
    if public_path == ("server", "keep_awake"):
        return ("keep_awake",)
    if public_path == ("server", "resume_interrupted_runs"):
        return ("resume_interrupted_runs",)
    if public_path == ("server", "timezone"):
        return ("timezone",)
    prefix_mappings = {
        ("models", "favorites"): ("model_favorites",),
        ("skills", "directories"): ("skill_directories",),
        ("extensions", "directories"): ("extension_directories",),
        ("attachments", "max_size_bytes"): ("attachment_max_size_bytes",),
        ("speech", "upload_max_size_bytes"): ("speech_upload_max_size_bytes",),
    }
    for public_prefix, raw_prefix in prefix_mappings.items():
        if public_path[: len(public_prefix)] == public_prefix:
            return raw_prefix + public_path[len(public_prefix) :]
    if public_path and public_path[0] == "subagents" and len(public_path) == 2:
        return (public_path[1],)
    return public_path


def _lookup(root: Any, path: tuple[str, ...], default: Any) -> Any:
    current = root
    for segment in path:
        if not isinstance(current, dict) or segment not in current:
            return default
        current = current[segment]
    return current


def _set_nested(root: JsonObject, path: tuple[str, ...], value: Any) -> None:
    current = root
    for segment in path[:-1]:
        child = current.get(segment)
        if child is None:
            child = {}
            current[segment] = child
        if not isinstance(child, dict):
            raise SettingsPathError(
                f"cannot set {_format_values(path)} because {_format_values(path[:-1])} "
                "is not an object"
            )
        current = child
    current[path[-1]] = deepcopy(value)


def _delete_nested(
    root: JsonObject, path: tuple[str, ...], *, preservation_source: JsonObject
) -> None:
    # Prune only genuinely empty ancestors. The writer restores unknown fields
    # from this same snapshot, so an apparently empty modeled object may still
    # own data. Explicitly removing an object still removes its unknown fields.
    current = root
    previous: Any = preservation_source
    shape = SETTINGS_SHAPE
    ancestors: list[tuple[JsonObject, str, Any, JsonShape]] = []
    for segment in path[:-1]:
        child = current.get(segment)
        if not isinstance(child, dict):
            return
        if shape.kind == "object":
            shape = shape.nested.get(segment, OPAQUE)
        elif shape.kind == "map":
            shape = shape.known.get(segment, shape.values or OPAQUE)
        else:
            shape = OPAQUE
        previous = previous.get(segment) if isinstance(previous, dict) else None
        ancestors.append((current, segment, previous, shape))
        current = child
    if path[-1] not in current:
        return
    del current[path[-1]]
    for parent, segment, previous_child, child_shape in reversed(ancestors):
        if parent[segment] or preserve_unknown_fields(previous_child, parent[segment], child_shape):
            break
        del parent[segment]


def _format_input_path(path: SettingsPath) -> str:
    output = ""
    for segment in path.segments:
        if segment.quoted:
            output += f"[{json.dumps(segment.value, ensure_ascii=False)}]"
        else:
            output += ("." if output else "") + segment.value
    return output


def _format_values(path: tuple[str, ...]) -> str:
    return ".".join(path)


__all__ = [
    "APPLICATION_LIVE",
    "APPLICATION_RESTART",
    "DEFAULT_ATTACHMENT_MAX_SIZE_BYTES",
    "DEFAULT_SPEECH_UPLOAD_MAX_SIZE_BYTES",
    "DefinitionSegment",
    "DynamicRemainder",
    "DynamicSegment",
    "JsonObject",
    "PathSegment",
    "ResolvedSetting",
    "SUBAGENT_SETTING_DEFAULTS",
    "SettingDefinition",
    "SettingsPatchOperation",
    "SettingsPath",
    "SettingsPathError",
    "apply_settings_patch",
    "build_effective_settings",
    "catalog_payload",
    "parse_patch_operations",
    "parse_settings_path",
    "resolve_setting",
    "setting_definitions",
    "setting_details",
]

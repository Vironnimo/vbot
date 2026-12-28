"""Transport-neutral diagnostics for raw Settings sections."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from core.config_validation import JsonDiagnostic
from core.config_validation import add_error as _error
from core.config_validation import child_path as _child_path
from core.config_validation import validate_positive_integer as _validate_positive_integer
from core.config_validation import warn_unknown_keys as _warn_unknown_keys
from core.json_documents import json_object, strip_unknown_fields, warn_unknown_fields
from core.model_tasks._binding_config import normalize_fallbacks
from core.model_tasks.constants import (
    DEFAULT_TRANSCRIPTION_AUDIO_SETTINGS,
    SUPPORTED_TASK_TYPES,
    SUPPORTED_TRANSCRIPTION_AUDIO_FORMATS,
    SUPPORTED_TRANSCRIPTION_AUDIO_PROFILES,
    SUPPORTED_TRANSCRIPTION_AUDIO_SAMPLE_RATES,
    TRANSCRIPTION_AUDIO_PRESETS,
)
from core.search_config import (
    FIRST_PARTY_WEB_SEARCH_PROVIDERS,
    MAX_WEB_SEARCH_COUNT,
    MIN_WEB_SEARCH_COUNT,
    fallback_provider_error,
)
from core.settings._json_settings import normalize_json_object
from core.settings._raw_schema import (
    _RETIRED_LIBRARIAN_MODEL_WARNING,
    APPEARANCE_FIELDS,
    ARCHIVE_FIELDS,
    COMPACTION_FIELDS,
    CUSTOM_PROVIDER_SHAPE,
    DEBUG_FIELDS,
    DEFAULTS_SECTIONS,
    EXTENSIONS_FIELDS,
    LIBRARIAN_FIELDS,
    LIVE_ASSISTANT_FIELDS,
    LOCAL_MODELS_FIELDS,
    MAX_TRACE_LIMIT,
    MODEL_TASK_BINDING_FIELDS,
    NOTIFICATION_FIELD_SET,
    OPENROUTER_PROVIDER_FIELDS,
    OPENROUTER_ROUTING_SHAPE,
    PERMISSIONS_FIELDS,
    PROVIDERS_FIELDS,
    RECALL_FIELDS,
    REFLECTION_FIELDS,
    REFLECTION_INTERVAL_FIELDS,
    SESSION_TITLE_FIELDS,
    SPEECH_FIELDS,
    TRANSCRIPTION_AUDIO_FIELDS,
    WEB_SEARCH_FIELDS,
    WEB_SEARCH_SEARXNG_FIELDS,
)
from core.settings._rules import live_assistant_field_error
from core.settings._ui_layout import UiLayoutError, normalize_ui_layout
from core.settings.agent_defaults import diagnose_agent_default_value
from core.settings.normalizers import (
    SUPPORTED_APPEARANCE_LANGUAGES,
    is_absolute_or_home_relative_path,
    normalize_custom_provider_settings,
)
from core.settings.settings import (
    AGENT_DEFAULT_FIELDS,
    ARCHIVE_RETENTION_DAYS_RULE,
    LIBRARIAN_BOOLEAN_FIELDS,
    LIBRARIAN_DAY_FIELDS,
    MAX_LIBRARIAN_DAYS,
    NOTIFICATION_FIELDS,
    RECALL_BACKEND_PATTERN,
    SUPPORTED_APPEARANCE_CHAT_WIDTHS,
    SUPPORTED_APPEARANCE_CHAT_WORKING_MODES,
    SettingsValidationError,
    is_archive_retention_days,
    parse_openrouter_routing,
    validate_temperature,
    validate_thinking_effort,
    validate_timezone_name,
    validate_top_p,
)
from core.utils.config import PORT_SETTING_KEYS
from core.utils.errors import StorageError


def _validate_notifications(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.notifications", "must be an object")
        return

    _warn_unknown_keys(
        diagnostics, "$.notifications", value, NOTIFICATION_FIELD_SET, "notifications field"
    )
    for field in NOTIFICATION_FIELDS:
        if field in value and not isinstance(value[field], bool):
            _error(diagnostics, f"$.notifications.{field}", "must be a boolean")


def _validate_permission_profiles(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    from core.permissions import PermissionRulesError, normalize_custom_permission_profile

    if not isinstance(value, dict):
        _error(diagnostics, "$.permission_profiles", "must be an object of named rule sets")
        return
    for name, rules in value.items():
        try:
            normalize_custom_permission_profile(name, rules)
        except PermissionRulesError as error:
            _error(diagnostics, _child_path("$.permission_profiles", str(name)), str(error))


def _validate_speech(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.speech", "must be an object")
        return
    _warn_unknown_keys(diagnostics, "$.speech", value, SPEECH_FIELDS, "speech field")

    audio = value.get("transcription_audio")
    if audio is None:
        return
    if not isinstance(audio, Mapping):
        _error(diagnostics, "$.speech.transcription_audio", "must be an object")
        return
    _warn_unknown_keys(
        diagnostics,
        "$.speech.transcription_audio",
        audio,
        TRANSCRIPTION_AUDIO_FIELDS,
        "transcription_audio field",
    )

    profile = audio.get("profile", DEFAULT_TRANSCRIPTION_AUDIO_SETTINGS["profile"])
    if not isinstance(profile, str) or profile not in SUPPORTED_TRANSCRIPTION_AUDIO_PROFILES:
        allowed = ", ".join(sorted(SUPPORTED_TRANSCRIPTION_AUDIO_PROFILES))
        _error(
            diagnostics,
            "$.speech.transcription_audio.profile",
            f"must be one of: {allowed}",
        )

    audio_format = audio.get("format")
    if "format" in audio and (
        not isinstance(audio_format, str)
        or audio_format not in SUPPORTED_TRANSCRIPTION_AUDIO_FORMATS
    ):
        allowed = ", ".join(sorted(SUPPORTED_TRANSCRIPTION_AUDIO_FORMATS))
        _error(
            diagnostics,
            "$.speech.transcription_audio.format",
            f"must be one of: {allowed}",
        )

    sample_rate_hz = audio.get("sample_rate_hz")
    if "sample_rate_hz" in audio and (
        not isinstance(sample_rate_hz, int)
        or isinstance(sample_rate_hz, bool)
        or sample_rate_hz not in SUPPORTED_TRANSCRIPTION_AUDIO_SAMPLE_RATES
    ):
        allowed = ", ".join(
            str(sample_rate) for sample_rate in sorted(SUPPORTED_TRANSCRIPTION_AUDIO_SAMPLE_RATES)
        )
        _error(
            diagnostics,
            "$.speech.transcription_audio.sample_rate_hz",
            f"must be one of: {allowed}",
        )

    preset = TRANSCRIPTION_AUDIO_PRESETS.get(profile) if isinstance(profile, str) else None
    if preset is None:
        return
    for field, preset_value in preset.items():
        if field in audio and audio[field] != preset_value:
            _error(
                diagnostics,
                f"$.speech.transcription_audio.{field}",
                f"must be {preset_value!r} for profile {profile!r}",
            )


def _validate_live_assistant(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.live_assistant", "must be an object")
        return
    _warn_unknown_keys(
        diagnostics, "$.live_assistant", value, LIVE_ASSISTANT_FIELDS, "live_assistant field"
    )
    for field in sorted(LIVE_ASSISTANT_FIELDS):
        if field in value and (error := live_assistant_field_error(field, value[field])):
            _error(diagnostics, f"$.live_assistant.{field}", error)


def _validate_session_titles(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.session_titles", "must be an object")
        return

    _warn_unknown_keys(
        diagnostics,
        "$.session_titles",
        value,
        SESSION_TITLE_FIELDS,
        "session_titles field",
    )
    enabled = value.get("enabled")
    if "enabled" in value and not isinstance(enabled, bool):
        _error(diagnostics, "$.session_titles.enabled", "must be a boolean")
    model = value.get("model")
    if "model" in value and not isinstance(model, str):
        _error(diagnostics, "$.session_titles.model", "must be a string")


def _validate_port_settings(diagnostics: list[JsonDiagnostic], data: Mapping[str, Any]) -> None:
    for key in sorted(PORT_SETTING_KEYS):
        if key in data:
            _validate_port(diagnostics, f"$.{key}", data[key])


def _validate_port(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, int | str):
        _error(diagnostics, path, "must be an integer port")
        return
    try:
        port = int(value)
    except ValueError:
        _error(diagnostics, path, "must be an integer port")
        return
    if port < 1 or port > 65535:
        _error(diagnostics, path, "must be between 1 and 65535")


def _validate_timezone(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    try:
        validate_timezone_name(value, label="timezone")
    except SettingsValidationError as exc:
        _error(diagnostics, "$.timezone", str(exc).removeprefix("timezone "))


def _validate_appearance(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.appearance", "must be an object")
        return

    _warn_unknown_keys(diagnostics, "$.appearance", value, APPEARANCE_FIELDS, "appearance field")
    _validate_appearance_chat_width(diagnostics, value.get("chat_width"))
    _validate_appearance_chat_working_mode(diagnostics, value.get("chat_working_mode"))
    try:
        normalize_ui_layout(value.get("ui_layout"), "$.appearance.ui_layout")
    except UiLayoutError as error:
        _error(diagnostics, error.path, error.detail)

    language = value.get("language")
    if language is None:
        return
    if not isinstance(language, str) or not language:
        _error(diagnostics, "$.appearance.language", "must be a non-empty string")
        return
    if language not in SUPPORTED_APPEARANCE_LANGUAGES:
        supported = ", ".join(sorted(SUPPORTED_APPEARANCE_LANGUAGES))
        _error(
            diagnostics, "$.appearance.language", f"unsupported language; supported: {supported}"
        )


def _validate_appearance_chat_width(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, str) or value not in SUPPORTED_APPEARANCE_CHAT_WIDTHS:
        supported = ", ".join(sorted(SUPPORTED_APPEARANCE_CHAT_WIDTHS))
        _error(
            diagnostics,
            "$.appearance.chat_width",
            f"unsupported chat width; supported: {supported}",
        )


def _validate_appearance_chat_working_mode(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, str) or value not in SUPPORTED_APPEARANCE_CHAT_WORKING_MODES:
        supported = ", ".join(sorted(SUPPORTED_APPEARANCE_CHAT_WORKING_MODES))
        _error(
            diagnostics,
            "$.appearance.chat_working_mode",
            f"unsupported chat working mode; supported: {supported}",
        )


def _validate_directory_list(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, list):
        _error(diagnostics, path, "must be a list")
        return
    for index, item in enumerate(value):
        item_path = f"{path}[{index}]"
        if not isinstance(item, str) or not item.strip():
            _error(diagnostics, item_path, "must be a non-empty string")
            continue
        if not is_absolute_or_home_relative_path(item.strip()):
            _error(diagnostics, item_path, "must be an absolute or home-relative path")


def _validate_model_favorites(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, list):
        _error(diagnostics, "$.model_favorites", "must be a list")
        return
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            _error(diagnostics, f"$.model_favorites[{index}]", "must be a non-empty string")


def _validate_compaction(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.compaction", "must be an object")
        return

    _warn_unknown_keys(diagnostics, "$.compaction", value, COMPACTION_FIELDS, "compaction field")
    if "enabled" in value and not isinstance(value["enabled"], bool):
        _error(diagnostics, "$.compaction.enabled", "must be a boolean")
    _validate_compaction_trigger(diagnostics, value.get("trigger"), "$.compaction.trigger")
    _validate_compaction_strategy(diagnostics, value.get("strategy"), "$.compaction.strategy")


def validate_optional_compaction_policy(
    diagnostics: list[JsonDiagnostic], value: Any, path: str
) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, path, "must be an object or null")
        return
    _warn_unknown_keys(
        diagnostics,
        path,
        value,
        frozenset({"enabled", "trigger", "strategy"}),
        "compaction Policy field",
    )
    if "enabled" in value and not isinstance(value["enabled"], bool):
        _error(diagnostics, f"{path}.enabled", "must be a boolean")
    _validate_compaction_trigger(diagnostics, value.get("trigger"), f"{path}.trigger")
    _validate_compaction_strategy(diagnostics, value.get("strategy"), f"{path}.strategy")


def _validate_compaction_trigger(diagnostics: list[JsonDiagnostic], value: Any, path: str) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, path, "must be an object")
        return
    trigger_type = value.get("type", "context_ratio")
    if trigger_type == "context_ratio":
        _warn_unknown_keys(
            diagnostics,
            path,
            value,
            frozenset({"type", "threshold", "tokens"}),
            "trigger field",
        )
        if "threshold" in value:
            threshold = value["threshold"]
            if isinstance(threshold, bool) or not isinstance(threshold, int | float):
                _error(diagnostics, f"{path}.threshold", "must be a number")
            elif not 0 < threshold <= 1:
                _error(diagnostics, f"{path}.threshold", "must be in (0, 1]")
        if "tokens" in value:
            _validate_positive_integer(
                diagnostics, f"{path}.tokens", value["tokens"], required=True
            )
        return
    if trigger_type == "input_tokens":
        _warn_unknown_keys(diagnostics, path, value, frozenset({"type", "tokens"}), "trigger field")
        _validate_positive_integer(
            diagnostics, f"{path}.tokens", value.get("tokens"), required=False
        )
        return
    _error(diagnostics, f"{path}.type", "must be context_ratio or input_tokens")


def _validate_compaction_strategy(diagnostics: list[JsonDiagnostic], value: Any, path: str) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, path, "must be an object")
        return
    strategy_type = value.get("type", "summary_tail")
    if strategy_type == "summary_tail":
        _warn_unknown_keys(
            diagnostics,
            path,
            value,
            frozenset({"type", "tail_tokens", "summary_model"}),
            "strategy field",
        )
        _validate_positive_integer(
            diagnostics, f"{path}.tail_tokens", value.get("tail_tokens"), required=False
        )
        summary_model = value.get("summary_model")
        if summary_model is not None and not isinstance(summary_model, str):
            _error(diagnostics, f"{path}.summary_model", "must be a string or null")
        return
    if strategy_type == "continuation":
        _warn_unknown_keys(diagnostics, path, value, frozenset({"type"}), "strategy field")
        return
    _error(diagnostics, f"{path}.type", "must be summary_tail or continuation")


def _validate_defaults(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.defaults", "must be an object")
        return

    _warn_unknown_keys(diagnostics, "$.defaults", value, DEFAULTS_SECTIONS, "defaults section")

    agent_defaults = value.get("agent")
    if agent_defaults is None:
        return
    if not isinstance(agent_defaults, Mapping):
        _error(diagnostics, "$.defaults.agent", "must be an object")
        return

    _warn_unknown_keys(
        diagnostics,
        "$.defaults.agent",
        agent_defaults,
        AGENT_DEFAULT_FIELDS,
        "defaults.agent setting",
    )

    for field, item in agent_defaults.items():
        if field not in AGENT_DEFAULT_FIELDS:
            continue
        if item is None:
            continue
        item_path = _child_path("$.defaults.agent", field)
        diagnose_agent_default_value(diagnostics, item_path, item)


def _validate_recall(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.recall", "must be an object")
        return

    _warn_unknown_keys(diagnostics, "$.recall", value, RECALL_FIELDS, "recall field")
    backend = value.get("backend")
    if "backend" not in value:
        return
    if not isinstance(backend, str) or not backend.strip():
        _error(diagnostics, "$.recall.backend", "must be a non-empty string")
        return
    if RECALL_BACKEND_PATTERN.fullmatch(backend.strip()) is None:
        _error(diagnostics, "$.recall.backend", "must use lowercase snake_case")


def _validate_extensions(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.extensions", "must be an object")
        return

    _warn_unknown_keys(diagnostics, "$.extensions", value, EXTENSIONS_FIELDS, "extensions field")

    disabled = value.get("disabled")
    if disabled is not None:
        if not isinstance(disabled, list):
            _error(diagnostics, "$.extensions.disabled", "must be a list")
        else:
            for index, item in enumerate(disabled):
                if not isinstance(item, str) or not item.strip():
                    _error(
                        diagnostics,
                        f"$.extensions.disabled[{index}]",
                        "must be a non-empty string",
                    )

    config = value.get("config")
    if config is None:
        return
    if not isinstance(config, Mapping):
        _error(diagnostics, "$.extensions.config", "must be an object")
        return
    for key, item in config.items():
        item_path = _child_path("$.extensions.config", str(key))
        if not isinstance(key, str) or not key.strip():
            _error(diagnostics, item_path, "Extension name must be a non-empty string")
            continue
        if not isinstance(item, Mapping):
            _error(diagnostics, item_path, "must be an object")
            continue
        try:
            normalize_json_object(item, item_path)
        except StorageError as error:
            _error(diagnostics, item_path, str(error))


def _validate_web_search(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.web_search", "must be an object")
        return

    _warn_unknown_keys(diagnostics, "$.web_search", value, WEB_SEARCH_FIELDS, "web_search field")
    provider = value.get("provider")
    if "provider" in value and (
        not isinstance(provider, str) or provider not in FIRST_PARTY_WEB_SEARCH_PROVIDERS
    ):
        allowed = ", ".join(sorted(FIRST_PARTY_WEB_SEARCH_PROVIDERS))
        _error(diagnostics, "$.web_search.provider", f"must be one of: {allowed}")

    if problem := fallback_provider_error(value.get("fallback_provider", "none")):
        _error(diagnostics, "$.web_search.fallback_provider", problem)
    default_count = value.get("default_count")
    if "default_count" in value and (
        isinstance(default_count, bool)
        or not isinstance(default_count, int)
        or not (MIN_WEB_SEARCH_COUNT <= default_count <= MAX_WEB_SEARCH_COUNT)
    ):
        _error(
            diagnostics,
            "$.web_search.default_count",
            f"must be an integer between {MIN_WEB_SEARCH_COUNT} and {MAX_WEB_SEARCH_COUNT}",
        )

    searxng = value.get("searxng")
    if searxng is None:
        return
    if not isinstance(searxng, Mapping):
        _error(diagnostics, "$.web_search.searxng", "must be an object")
        return

    _warn_unknown_keys(
        diagnostics,
        "$.web_search.searxng",
        searxng,
        WEB_SEARCH_SEARXNG_FIELDS,
        "SearXNG field",
    )
    base_url = searxng.get("base_url")
    if "base_url" in searxng and (not isinstance(base_url, str) or not base_url.strip()):
        _error(diagnostics, "$.web_search.searxng.base_url", "must be a non-empty string")


MISSING_TASK_TARGET = "missing_task_target"


def _validate_model_tasks(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.model_tasks", "must be an object")
        return

    _warn_unknown_keys(diagnostics, "$.model_tasks", value, SUPPORTED_TASK_TYPES, "model task type")
    for task_type, binding in value.items():
        task_path = _child_path("$.model_tasks", str(task_type))
        if task_type not in SUPPORTED_TASK_TYPES:
            continue
        if not isinstance(binding, Mapping):
            _error(diagnostics, task_path, "must be an object")
            continue

        _warn_unknown_keys(
            diagnostics,
            task_path,
            binding,
            MODEL_TASK_BINDING_FIELDS,
            "model task field",
        )
        if "fallbacks" in binding:
            try:
                normalize_fallbacks(
                    str(task_type),
                    binding["fallbacks"],
                    stored=True,
                    primary_target=binding.get("target"),
                )
            except StorageError as error:
                _error(diagnostics, _child_path(task_path, "fallbacks"), str(error))
        target = binding.get("target")
        if "target" not in binding:
            diagnostics.append(
                JsonDiagnostic(
                    "error",
                    _child_path(task_path, "target"),
                    "binding has no target",
                    code=MISSING_TASK_TARGET,
                )
            )
        elif not isinstance(target, str) or not target.strip():
            _error(diagnostics, _child_path(task_path, "target"), "must be a non-empty string")
        options = binding.get("options")
        if "options" in binding and not isinstance(options, Mapping):
            _error(diagnostics, _child_path(task_path, "options"), "must be an object")
        elif isinstance(options, Mapping):
            options_path = _child_path(task_path, "options")
            try:
                normalize_json_object(options, options_path)
            except StorageError as error:
                _error(diagnostics, options_path, str(error))


def _validate_debug(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.debug", "must be an object")
        return

    _warn_unknown_keys(diagnostics, "$.debug", value, DEBUG_FIELDS, "debug field")
    if "enabled" in value and not isinstance(value["enabled"], bool):
        _error(diagnostics, "$.debug.enabled", "must be a boolean")
    for field in ("trace_limit", "speech_recording_limit"):
        if field not in value:
            continue
        limit = value[field]
        if isinstance(limit, bool) or not isinstance(limit, int):
            _error(
                diagnostics, f"$.debug.{field}", f"must be a positive integer (1-{MAX_TRACE_LIMIT})"
            )
        elif limit <= 0:
            _error(diagnostics, f"$.debug.{field}", "must be at least 1")
        elif limit > MAX_TRACE_LIMIT:
            _error(diagnostics, f"$.debug.{field}", f"must be at most {MAX_TRACE_LIMIT}")


def _validate_archive(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.archive", "must be an object")
        return

    _warn_unknown_keys(diagnostics, "$.archive", value, ARCHIVE_FIELDS, "archive field")
    if "retention_days" in value and not is_archive_retention_days(value["retention_days"]):
        _error(diagnostics, "$.archive.retention_days", ARCHIVE_RETENTION_DAYS_RULE)


def _validate_permissions(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.permissions", "must be an object")
        return
    _warn_unknown_keys(diagnostics, "$.permissions", value, PERMISSIONS_FIELDS, "permissions field")
    if "refuse_approvals" in value and not isinstance(value["refuse_approvals"], bool):
        _error(diagnostics, "$.permissions.refuse_approvals", "must be a boolean")


def _validate_local_models(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.local_models", "must be an object")
        return

    _warn_unknown_keys(
        diagnostics, "$.local_models", value, LOCAL_MODELS_FIELDS, "local_models field"
    )
    context_windows = value.get("context_windows")
    if context_windows is None:
        return
    if not isinstance(context_windows, Mapping):
        _error(diagnostics, "$.local_models.context_windows", "must be an object")
        return
    for key, window in context_windows.items():
        key_path = f"$.local_models.context_windows['{key}']"
        if not isinstance(key, str) or "/" not in key or not key.strip():
            _error(diagnostics, key_path, "key must be a '<provider>/<model_id>' string")
            continue
        if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
            _error(diagnostics, key_path, "must be a positive integer")


def _warn_custom_provider_wire(
    diagnostics: list[JsonDiagnostic],
    provider_path: str,
    provider_id: str,
    provider: Mapping[str, Any],
) -> None:
    """Report wire block entries the Provider ignores; they never invalidate the record."""

    if provider.get("wire") is None:
        return
    # Imported here: the Providers package imports Settings modules at import time.
    from core.providers.wire_profiles import custom_provider_wire_file

    issues: list[str] = []
    custom_provider_wire_file(provider_id, provider, report=issues.append, source="wire")
    wire_path = _child_path(provider_path, "wire")
    diagnostics.extend(
        JsonDiagnostic(severity="warning", path=wire_path, message=issue) for issue in issues
    )


def _validate_providers(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.providers", "must be an object")
        return

    _warn_unknown_keys(diagnostics, "$.providers", value, PROVIDERS_FIELDS, "providers field")
    connections = value.get("connections")
    if "connections" in value:
        if not isinstance(connections, Mapping):
            _error(diagnostics, "$.providers.connections", "must be an object")
        else:
            for key, enabled in connections.items():
                key_path = _child_path("$.providers.connections", str(key))
                if not isinstance(key, str) or ":" not in key or not key.strip():
                    _error(diagnostics, key_path, "key must be a '<provider>:<connection>' string")
                    continue
                if not isinstance(enabled, bool):
                    _error(diagnostics, key_path, "must be a boolean")

    custom = value.get("custom")
    if custom is not None:
        if not isinstance(custom, Mapping):
            _error(diagnostics, "$.providers.custom", "must be an object")
        else:
            for provider_id, provider in custom.items():
                provider_path = _child_path("$.providers.custom", str(provider_id))
                warn_unknown_fields(
                    diagnostics,
                    provider_path,
                    provider,
                    CUSTOM_PROVIDER_SHAPE,
                    label="custom provider field",
                )
                try:
                    normalized = normalize_custom_provider_settings(
                        str(provider_id), strip_unknown_fields(provider, CUSTOM_PROVIDER_SHAPE)
                    )
                except RecursionError:
                    _error(diagnostics, provider_path, "JSON nesting exceeds reader limits")
                except StorageError as exc:
                    _error(
                        diagnostics,
                        provider_path,
                        str(exc).replace("settings.providers.custom.", "", 1),
                    )
                else:
                    _warn_custom_provider_wire(
                        diagnostics, provider_path, str(provider_id), normalized
                    )

    if "claude_agent" in value:
        from core.settings._provider_settings import normalize_claude_agent_settings

        warn_unknown_fields(
            diagnostics,
            "$.providers.claude_agent",
            value["claude_agent"],
            json_object({"executable_path"}),
            label="Claude Agent field",
        )
        try:
            normalize_claude_agent_settings(
                strip_unknown_fields(value["claude_agent"], json_object({"executable_path"}))
            )
        except StorageError as exc:
            _error(diagnostics, "$.providers.claude_agent", str(exc))

    openrouter = value.get("openrouter")
    if "openrouter" not in value:
        return
    if not isinstance(openrouter, Mapping):
        _error(diagnostics, "$.providers.openrouter", "must be an object")
        return
    _warn_unknown_keys(
        diagnostics,
        "$.providers.openrouter",
        openrouter,
        OPENROUTER_PROVIDER_FIELDS,
        "providers.openrouter field",
    )
    routing = openrouter.get("routing")
    if "routing" not in openrouter:
        return
    warn_unknown_fields(
        diagnostics,
        "$.providers.openrouter.routing",
        routing,
        OPENROUTER_ROUTING_SHAPE,
        label="routing field",
    )
    try:
        parse_openrouter_routing(strip_unknown_fields(routing, OPENROUTER_ROUTING_SHAPE))
    except SettingsValidationError as exc:
        _error(
            diagnostics,
            "$.providers.openrouter.routing",
            str(exc).replace("params.providers.openrouter.routing", "routing"),
        )


def _validate_reflection(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.reflection", "must be an object")
        return

    _warn_unknown_keys(diagnostics, "$.reflection", value, REFLECTION_FIELDS, "reflection field")
    if "enabled" in value and not isinstance(value["enabled"], bool):
        _error(diagnostics, "$.reflection.enabled", "must be a boolean")
    for field in REFLECTION_INTERVAL_FIELDS:
        if field not in value:
            continue
        interval = value[field]
        if isinstance(interval, bool) or not isinstance(interval, int):
            _error(diagnostics, f"$.reflection.{field}", "must be a positive integer")
        elif interval <= 0:
            _error(diagnostics, f"$.reflection.{field}", "must be at least 1")


def _validate_librarian(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        _error(diagnostics, "$.librarian", "must be an object")
        return

    _warn_unknown_keys(
        diagnostics, "$.librarian", value, LIBRARIAN_FIELDS | {"model"}, "librarian field"
    )
    if "model" in value:
        diagnostics.append(
            JsonDiagnostic(
                severity="warning",
                path="$.librarian.model",
                message=_RETIRED_LIBRARIAN_MODEL_WARNING,
            )
        )
    for field in LIBRARIAN_BOOLEAN_FIELDS:
        if field in value and not isinstance(value[field], bool):
            _error(diagnostics, f"$.librarian.{field}", "must be a boolean")
    for field in LIBRARIAN_DAY_FIELDS:
        if field not in value:
            continue
        days = value[field]
        if isinstance(days, bool) or not isinstance(days, int):
            _error(diagnostics, f"$.librarian.{field}", "must be a positive integer")
        elif days <= 0:
            _error(diagnostics, f"$.librarian.{field}", "must be at least 1")
        elif days > MAX_LIBRARIAN_DAYS:
            _error(diagnostics, f"$.librarian.{field}", f"must be at most {MAX_LIBRARIAN_DAYS}")


def validate_temperature_diagnostic(
    diagnostics: list[JsonDiagnostic], path: str, value: Any, *, allow_none: bool
) -> None:
    _delegate_field_rule(diagnostics, path, validate_temperature, value, allow_none=allow_none)


def validate_top_p_diagnostic(
    diagnostics: list[JsonDiagnostic], path: str, value: Any, *, allow_none: bool
) -> None:
    _delegate_field_rule(diagnostics, path, validate_top_p, value, allow_none=allow_none)


def validate_thinking_effort_diagnostic(
    diagnostics: list[JsonDiagnostic], path: str, value: Any, *, allow_none: bool
) -> None:
    if value == "":
        return  # The retired Provider default of older files reads as no own value.
    _delegate_field_rule(diagnostics, path, validate_thinking_effort, value, allow_none=allow_none)


def _delegate_field_rule(
    diagnostics: list[JsonDiagnostic],
    path: str,
    validator: Callable[..., Any],
    value: Any,
    *,
    allow_none: bool,
) -> None:
    """Run a canonical raise-based field validator, turning its error into a diagnostic.

    Keeps the canonical validators in ``core.settings.settings`` the single
    implementation of the value rules; the only adaptation is dropping the
    ``label`` prefix they embed (the diagnostic carries ``path`` separately).
    """
    try:
        validator(value, label=path, allow_none=allow_none)
    except SettingsValidationError as exc:
        _error(diagnostics, path, str(exc).removeprefix(f"{path} "))

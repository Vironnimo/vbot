"""Per-member Project override schema, diagnostics and input normalization."""

from __future__ import annotations

from collections.abc import Mapping
from functools import cache
from typing import Any, cast

from core.config_validation import (
    JsonDiagnostic,
    add_error,
    child_path,
)
from core.json_documents import (
    OPAQUE,
    JsonShape,
    json_object,
    strip_unknown_fields,
    warn_unknown_fields,
)
from core.settings import (
    SettingsValidationError,
    validate_temperature,
    validate_thinking_effort,
    validate_top_p,
)
from core.settings.normalizers import normalize_compaction_policy
from core.settings.validation import (
    COMPACTION_POLICY_SHAPE,
    validate_optional_compaction_policy,
    validate_temperature_diagnostic,
    validate_thinking_effort_diagnostic,
    validate_top_p_diagnostic,
)

from ._project_fields import ProjectError, _validate_switch

# The optional fields a per-agent override may carry. Each maps to the top tier of
# the matching config-agent resolver chain (model / temperature / top_p / thinking effort);
# ``tool_loading`` inherits each part it does not set from ``defaults.agent.tool_loading``;
# ``permission_rules`` resolves per part over the repository profile and the defaults.
OVERRIDE_FIELDS: frozenset[str] = frozenset(
    {
        "model",
        "temperature",
        "top_p",
        "thinking_effort",
        "compaction_policy",
        "tool_access",
        "tool_loading",
        "permission_rules",
        "permission_profile",
        "project_memory_enabled",
    }
)


@cache
def override_shape() -> JsonShape:
    """Build lazily to avoid loading Tools while Projects initializes."""
    from core.tools.availability import TOOL_ACCESS_FIELDS
    from core.tools.tool_loading import TOOL_LOADING_FIELDS

    return json_object(
        OVERRIDE_FIELDS,
        {
            "compaction_policy": COMPACTION_POLICY_SHAPE,
            "tool_access": json_object(TOOL_ACCESS_FIELDS),
            "tool_loading": json_object(TOOL_LOADING_FIELDS),
            # An unknown part makes the Project invalid instead of being
            # left out, so the owner writes the whole set.
            "permission_rules": OPAQUE,
        },
    )


def validate_override_schema(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        add_error(diagnostics, path, "must be an object")
        return
    for agent_id, override in value.items():
        if not isinstance(agent_id, str) or not agent_id.strip():
            add_error(diagnostics, path, "keys must be non-empty agent id strings")
            continue
        _validate_one_override_schema(diagnostics, child_path(path, agent_id), override)


def _validate_one_override_schema(
    diagnostics: list[JsonDiagnostic], path: str, override: Any
) -> None:
    if not isinstance(override, Mapping):
        add_error(diagnostics, path, "must be an object")
        return
    if not override:
        add_error(diagnostics, path, "must set at least one field")
    shape = override_shape()
    warn_unknown_fields(diagnostics, path, override, shape, label="override field")
    override = cast("Mapping[str, Any]", strip_unknown_fields(dict(override), shape))
    if "project_memory_enabled" in override and not isinstance(
        override["project_memory_enabled"], bool
    ):
        add_error(diagnostics, child_path(path, "project_memory_enabled"), "must be true or false")
    if "model" in override and (
        not isinstance(override["model"], str) or not override["model"].strip()
    ):
        add_error(diagnostics, child_path(path, "model"), "must be a non-empty string")
    if "temperature" in override:
        validate_temperature_diagnostic(
            diagnostics,
            child_path(path, "temperature"),
            override["temperature"],
            allow_none=False,
        )
    if "top_p" in override:
        validate_top_p_diagnostic(
            diagnostics, child_path(path, "top_p"), override["top_p"], allow_none=False
        )
    if "thinking_effort" in override:
        validate_thinking_effort_diagnostic(
            diagnostics,
            child_path(path, "thinking_effort"),
            override["thinking_effort"],
            allow_none=False,
        )
    if "compaction_policy" in override:
        validate_optional_compaction_policy(
            diagnostics,
            override["compaction_policy"],
            child_path(path, "compaction_policy"),
        )
    if "tool_access" in override:
        try:
            _normalize_tool_access_policy(override["tool_access"])
        except ValueError as error:
            add_error(diagnostics, child_path(path, "tool_access"), str(error))
    if "tool_loading" in override:
        try:
            _normalize_tool_loading(override["tool_loading"])
        except ValueError as error:
            add_error(diagnostics, child_path(path, "tool_loading"), str(error))
    if "permission_profile" in override:
        try:
            _override_profile_name(override)
        except ValueError as error:
            add_error(diagnostics, child_path(path, "permission_profile"), str(error))
    if "permission_rules" in override:
        from core.permissions import normalize_permission_rules

        try:
            # A part this vBot does not know is an error too: it may restrict.
            normalize_permission_rules(override["permission_rules"])
        except ValueError as error:
            add_error(diagnostics, child_path(path, "permission_rules"), str(error))


def _override_profile_name(override: Mapping[str, Any]) -> str:
    from core.permissions import normalize_permission_profile_name

    if "permission_rules" in override:
        raise ProjectError("Choose a permission profile or inline permission rules.")
    try:
        return normalize_permission_profile_name(override["permission_profile"])
    except ValueError as error:
        raise ProjectError(str(error)) from error


def normalize_overrides(value: dict[str, dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    """Validate the per-agent override map; ``None`` → ``{}``.

    Each key is a non-empty ``agent_id`` string; each value is an override object with
    any of the optional fields in :data:`OVERRIDE_FIELDS`. ``model`` is a non-empty
    model string (shape only, exactly like ``default_model`` — the model's
    *configured-ness* is the ``/model`` set-time gate, not a file-load concern, so a
    credential going away never makes an existing ``project.json`` fail to load).
    ``temperature``, ``top_p`` and ``thinking_effort`` reuse the canonical agent field validators,
    so their ranges and effort ladder can never drift from an agent's. An empty
    override object stands for an entry whose fields this vBot does not model (or whose
    last modeled field was cleared): it overrides nothing, keeps the entry's unknown
    fields on write, and is not written once it holds no field at all.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ProjectError("overrides must be an object")
    validated: dict[str, dict[str, Any]] = {}
    for agent_id, override in value.items():
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ProjectError("overrides keys must be non-empty agent id strings")
        validated[agent_id] = _validate_override(agent_id, override)
    return validated


def _validate_override(agent_id: str, override: Any) -> dict[str, Any]:
    """Validate one agent's override object, returning a normalized copy."""
    if not isinstance(override, dict):
        raise ProjectError(f"overrides[{agent_id!r}] must be an object")
    unknown = sorted(set(override) - OVERRIDE_FIELDS)
    if unknown:
        raise ProjectError(f"overrides[{agent_id!r}] has unknown fields: {', '.join(unknown)}")
    validated: dict[str, Any] = {}
    if "permission_profile" in override:
        validated["permission_profile"] = _override_profile_name(override)
    if "project_memory_enabled" in override:
        validated["project_memory_enabled"] = _validate_switch(
            "project_memory_enabled", override["project_memory_enabled"]
        )
    if "model" in override:
        model = override["model"]
        if not isinstance(model, str) or not model.strip():
            raise ProjectError(f"overrides[{agent_id!r}].model must be a non-empty model string")
        validated["model"] = model
    if "temperature" in override:
        validated["temperature"] = _validate_override_temperature(agent_id, override["temperature"])
    if "top_p" in override:
        validated["top_p"] = _validate_override_top_p(agent_id, override["top_p"])
    if "thinking_effort" in override:
        validated["thinking_effort"] = _validate_override_thinking_effort(
            agent_id, override["thinking_effort"]
        )
    if "compaction_policy" in override:
        try:
            validated["compaction_policy"] = normalize_compaction_policy(
                override["compaction_policy"]
            )
        except Exception as exc:
            raise ProjectError(str(exc)) from exc
    if "tool_access" in override:
        try:
            policy = _normalize_tool_access_policy(override["tool_access"])
        except ValueError as exc:
            raise ProjectError(str(exc)) from exc
        validated["tool_access"] = policy.to_dict()
    if "tool_loading" in override:
        try:
            validated["tool_loading"] = _normalize_tool_loading(override["tool_loading"])
        except ValueError as exc:
            raise ProjectError(f"overrides[{agent_id!r}].{exc}") from exc
    if "permission_rules" in override:
        from core.permissions import normalize_permission_rules, permission_rules_to_dict

        try:
            validated["permission_rules"] = permission_rules_to_dict(
                normalize_permission_rules(override["permission_rules"])
            )
        except ValueError as exc:
            raise ProjectError(f"overrides[{agent_id!r}].{exc}") from exc
    return validated


def _validate_override_temperature(agent_id: str, value: Any) -> float:
    """Validate an override ``temperature`` via the canonical rule (``None`` is not one)."""
    try:
        temperature = validate_temperature(
            value, label=f"overrides[{agent_id!r}].temperature", allow_none=False
        )
    except SettingsValidationError as exc:
        raise ProjectError(str(exc)) from exc
    return cast("float", temperature)


def _validate_override_top_p(agent_id: str, value: Any) -> float:
    """Validate an override ``top_p`` via the canonical rule (``None`` is not one)."""
    try:
        top_p = validate_top_p(value, label=f"overrides[{agent_id!r}].top_p", allow_none=False)
    except SettingsValidationError as exc:
        raise ProjectError(str(exc)) from exc
    return cast("float", top_p)


def _validate_override_thinking_effort(agent_id: str, value: Any) -> str:
    """Validate an override ``thinking_effort`` via the canonical rule."""
    try:
        effort = validate_thinking_effort(
            value, label=f"overrides[{agent_id!r}].thinking_effort", allow_none=False
        )
    except SettingsValidationError as exc:
        raise ProjectError(str(exc)) from exc
    return cast("str", effort)


def overrides_from_data(value: Any) -> dict[str, dict[str, Any]]:
    """Return the persisted override map from validated data, normalizing shapes.

    The Projects-owned schema validator runs before this, so a malformed value is
    already rejected. An override that set only fields this vBot does not know is
    empty after loading and stays in the map, so the Project writer keeps its
    fields on disk.
    """
    if not isinstance(value, dict):
        return {}
    overrides: dict[str, dict[str, Any]] = {}
    for agent_id, override in value.items():
        if not isinstance(override, dict):
            continue
        fields = dict(override)
        if fields.get("thinking_effort") == "":
            del fields["thinking_effort"]  # The retired Provider default overrides nothing.
        # A later edit rebuilds every override under strict input rules. Carry
        # the same complete Policy a Run uses, or no override for a stored null.
        policy = fields.pop("compaction_policy", None)
        if policy is not None:
            fields["compaction_policy"] = normalize_compaction_policy(
                policy, use_defaults=True, stored=True
            )
        overrides[agent_id] = fields
    return overrides


def _normalize_tool_access_policy(value: Any) -> Any:
    """Import the Tools-owned policy validator lazily to avoid package cycles."""

    from core.tools.availability import normalize_tool_access

    return normalize_tool_access(value)


def _normalize_tool_loading(value: Any) -> dict[str, Any]:
    """Import the Tools-owned ``tool_loading`` validator lazily to avoid package cycles."""

    from core.tools.tool_loading import normalize_tool_loading

    return normalize_tool_loading(value)

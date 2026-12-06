"""Single source of truth for the ``defaults.agent`` field surface.

Every consumer of ``defaults.agent`` — the public ``settings.update`` parser
(``settings.py``), raw-file validation (``validation.py``), storage normalization
(``normalizers.py`` + ``storage.py``), the Settings-path catalog (``paths.py``),
and the Agent store's default baking (``agents.py``) / resolver provenance
(``resolver.py``) — derives its field knowledge from this module. No other module
hardcodes the field list or per-field rules; the literal field set below is the
only one.

The module is a leaf: it imports only ``core.utils.errors`` at top level, and
reaches into ``core.settings.settings`` / ``core.settings.validation`` lazily
inside the behavior callables so the package has no import cycle. That keeps the
canonical validators in those modules the one implementation of each value rule.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import TYPE_CHECKING, Any

from core.config_validation import JsonDiagnostic
from core.utils.errors import StorageError

if TYPE_CHECKING:
    from core.permissions import PermissionRules

# Only literal enumeration of the defaults.agent field names. Every consumer
# imports this; none may repeat the set.
AGENT_DEFAULT_FIELDS = frozenset(
    {
        "model",
        "fallback_models",
        "temperature",
        "top_p",
        "thinking_effort",
        "tool_loading",
        "tool_access",
        "allowed_skills",
        "permission_rules",
    }
)

# Stable catalog order (matches the historical Settings-path listing).
AGENT_DEFAULT_FIELD_ORDER = (
    "model",
    "fallback_models",
    "temperature",
    "top_p",
    "thinking_effort",
    "tool_loading",
    "tool_access",
    "allowed_skills",
    "permission_rules",
)

# Sampling bounds, shared with the canonical validators in ``settings.py``.
MIN_TEMPERATURE = 0.0
MAX_TEMPERATURE = 2.0
MIN_TOP_P = 0.0
MAX_TOP_P = 1.0

# Value kinds: the shape each field carries. Consumers branch on shape through
# these names rather than re-listing field names.
KIND_MODEL_BINDING = "model_binding"
KIND_MODEL_BINDING_LIST = "model_binding_list"
KIND_NULLABLE_NUMBER = "nullable_number"
KIND_NULLABLE_ENUM = "nullable_enum"
KIND_TOOL_LOADING = "tool_loading"
KIND_PERMISSION_RULES = "permission_rules"
KIND_TOOL_ACCESS = "tool_access"
KIND_SKILL_LIST = "skill_list"

# The Tools an Agent gets while neither it nor the user sets others: what Agents
# mostly need to work in files and the shell, research the web, use and keep
# their Skills and Memory, delegate, and load Project Context.
SHIPPED_AGENT_TOOLS: tuple[str, ...] = (
    "read",
    "write",
    "edit",
    "apply_patch",
    "bash",
    "web_search",
    "web_fetch",
    "skill",
    "skill_manage",
    "memory",
    "subagent",
    "project",
    "session_search",
)

# The fields that always have a value: a ``defaults.agent`` field of these the
# user leaves unset takes vBot's own value (``shipped_agent_default``).
SHIPPED_AGENT_DEFAULT_FIELDS = (
    "tool_access",
    "allowed_skills",
    "permission_rules",
    "thinking_effort",
)

# The shared thinking effort when settings.json sets none: every Agent always
# resolves to a level (user decision 2026-12-06).
SHIPPED_THINKING_EFFORT = "medium"


def shipped_agent_default(name: str) -> Any:
    """Return vBot's own value of field ``name``, ``None`` when it has none.

    The Permission Rules are the ``restricted`` Permission Profile's.
    """
    if name == "tool_access":
        return {"mode": "selected", "allowed": list(SHIPPED_AGENT_TOOLS)}
    if name == "allowed_skills":
        return ["*"]
    if name == "thinking_effort":
        return SHIPPED_THINKING_EFFORT
    if name == "permission_rules":
        from core.permissions import BUILTIN_PERMISSION_PROFILES, permission_rules_to_dict

        return permission_rules_to_dict(BUILTIN_PERMISSION_PROFILES["restricted"])
    return None


def effective_agent_defaults(stored: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return ``defaults.agent`` as Agents inherit it: the stored values over the shipped ones."""
    effective = {name: shipped_agent_default(name) for name in SHIPPED_AGENT_DEFAULT_FIELDS}
    effective.update(
        {
            name: copy.deepcopy(value)
            for name, value in (stored or {}).items()
            # ``""`` is the retired Provider default effort: the shipped level applies.
            if value is not None and not (name == "thinking_effort" and value == "")
        }
    )
    return effective


# Runtime-only stand-in for a stored ``defaults.agent.permission_rules`` that is
# invalid: the runtime Settings loader keeps it in place of the value, so Agents
# that inherit the default refuse to run instead of running with full access.
# No write path accepts it (the stored form is an object).
INVALID_PERMISSION_RULES = "invalid"

type AgentDefaultValue = str | list[str] | float | dict[str, Any] | None


@dataclass(frozen=True)
class AgentDefaultSpec:
    """One ``defaults.agent`` field's shared rules, keyed by id."""

    name: str
    kind: str
    value_type: str
    description: str
    parse: Callable[[Any, str], Any]
    diagnose: Callable[[list[JsonDiagnostic], str, Any], None]
    normalize: Callable[[Any], AgentDefaultValue]
    # Inclusive bounds of a number field.
    bounds: tuple[float, float] | None = None


def _parse_model_binding(value: Any, label: str) -> str:
    from core.settings.settings import SettingsValidationError

    if not isinstance(value, str):
        raise SettingsValidationError(f"{label} must be a string or null")
    return value


def validate_fallback_chain(items: Any) -> list[str]:
    """Return the cleaned ordered fallback chain or raise ``ValueError``.

    The one implementation of the chain rules — plain strings, non-empty after
    strip, capped at ``MAX_FALLBACK_MODELS``, no duplicates. Callers wrap the
    ``ValueError`` into their surface's exception type and prefix its message.
    """
    from core.settings.settings import MAX_FALLBACK_MODELS

    if not isinstance(items, list) or any(not isinstance(item, str) for item in items):
        raise ValueError("must be a string list")
    cleaned = [item.strip() for item in items]
    if any(not item for item in cleaned):
        raise ValueError("entries must be non-empty model bindings")
    if len(cleaned) > MAX_FALLBACK_MODELS:
        raise ValueError(f"accepts at most {MAX_FALLBACK_MODELS} entries, got {len(cleaned)}")
    duplicates = sorted({item for item in cleaned if cleaned.count(item) > 1})
    if duplicates:
        raise ValueError(f"must not contain duplicates: {', '.join(duplicates)}")
    return cleaned


def _parse_fallback_models(value: Any, label: str) -> list[str]:
    from core.settings.settings import SettingsValidationError

    try:
        return validate_fallback_chain(value)
    except ValueError as error:
        raise SettingsValidationError(f"{label} {error}") from error


def _parse_temperature(value: Any, label: str) -> float | None:
    from core.settings.settings import validate_temperature

    return validate_temperature(value, label=label, allow_none=True)


def _parse_top_p(value: Any, label: str) -> float | None:
    from core.settings.settings import validate_top_p

    return validate_top_p(value, label=label, allow_none=True)


def _parse_thinking_effort(value: Any, label: str) -> str | None:
    from core.settings.settings import validate_thinking_effort

    return validate_thinking_effort(value, label=label, allow_none=True)


def _parse_tool_loading(value: Any, label: str) -> dict[str, Any] | None:
    from core.settings.settings import SettingsValidationError
    from core.tools.tool_loading import normalize_tool_loading

    try:
        normalized = normalize_tool_loading(value)
    except ValueError as error:
        raise SettingsValidationError(f"{label}: {error}") from error
    return normalized or None


def _parse_permission_rules(value: Any, label: str) -> dict[str, Any]:
    from core.permissions import normalize_permission_rules, permission_rules_to_dict
    from core.settings.settings import SettingsValidationError

    try:
        return permission_rules_to_dict(normalize_permission_rules(value))
    except ValueError as error:
        raise SettingsValidationError(f"{label}: {error}") from error


def _parse_tool_access(value: Any, label: str) -> dict[str, Any]:
    from core.settings.settings import SettingsValidationError

    try:
        return _tool_access_value(value)
    except ValueError as error:
        raise SettingsValidationError(f"{label}: {error}") from error


def _parse_allowed_skills(value: Any, label: str) -> list[str]:
    from core.settings.settings import SettingsValidationError

    try:
        return _skill_list_value(value)
    except ValueError as error:
        raise SettingsValidationError(f"{label} {error}") from error


def _tool_access_value(value: Any) -> dict[str, Any]:
    """The one rule of a default Tool access: an Agent's ``tool_access`` without grants."""
    from core.tools.availability import normalize_tool_access

    if not isinstance(value, Mapping):
        raise ValueError("must be an object")
    access = normalize_tool_access(value)
    if access.granted:
        raise ValueError("granted belongs to one Agent, not to the default")
    return access.to_dict()


def _skill_list_value(value: Any) -> list[str]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError("must be a list of Skill names")
    return list(dict.fromkeys(item.strip() for item in value))


def _diagnose_model_binding(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    from core.config_validation import add_error

    if value is not None and not isinstance(value, str):
        add_error(diagnostics, path, "must be a string or null")


def _diagnose_fallback_models(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    from core.config_validation import add_error

    if value is None:
        return
    try:
        validate_fallback_chain(value)
    except ValueError as error:
        add_error(diagnostics, path, str(error))


def _diagnose_temperature(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    from core.settings.validation import validate_temperature_diagnostic

    validate_temperature_diagnostic(diagnostics, path, value, allow_none=True)


def _diagnose_top_p(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    from core.settings.validation import validate_top_p_diagnostic

    validate_top_p_diagnostic(diagnostics, path, value, allow_none=True)


def _diagnose_thinking_effort(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    from core.settings.validation import validate_thinking_effort_diagnostic

    validate_thinking_effort_diagnostic(diagnostics, path, value, allow_none=True)


def _diagnose_tool_loading(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    from core.config_validation import add_error
    from core.json_documents import json_object, strip_unknown_fields, warn_unknown_fields
    from core.tools.tool_loading import TOOL_LOADING_FIELDS, normalize_tool_loading

    if value is None:
        return
    shape = json_object(TOOL_LOADING_FIELDS)
    warn_unknown_fields(diagnostics, path, value, shape, label="tool_loading field")
    try:
        normalize_tool_loading(strip_unknown_fields(value, shape))
    except ValueError as error:
        add_error(diagnostics, path, str(error))


def _diagnose_permission_rules(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    from core.config_validation import add_error
    from core.permissions import normalize_permission_rules

    if value is None:
        return
    try:
        # A part this vBot does not know is an error too: it may restrict.
        normalize_permission_rules(value)
    except ValueError as error:
        add_error(diagnostics, path, str(error))


def _diagnose_tool_access(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    from core.config_validation import add_error

    if value is None:
        return
    try:
        _tool_access_value(value)
    except ValueError as error:
        add_error(diagnostics, path, str(error))


def _diagnose_allowed_skills(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    from core.config_validation import add_error

    if value is None:
        return
    try:
        _skill_list_value(value)
    except ValueError as error:
        add_error(diagnostics, path, str(error))


def _normalize_tool_access(value: Any) -> dict[str, Any]:
    try:
        return _tool_access_value(value)
    except ValueError as error:
        raise StorageError(f"Agent default tool_access {error}") from error


def _normalize_allowed_skills(value: Any) -> list[str]:
    try:
        return _skill_list_value(value)
    except ValueError as error:
        raise StorageError(f"Agent default allowed_skills {error}") from error


def _normalize_model_binding(value: Any) -> str:
    if not isinstance(value, str):
        raise StorageError("Agent default model must be a string")
    return value


def _normalize_fallback_models(value: Any) -> list[str]:
    try:
        return validate_fallback_chain(value)
    except ValueError as error:
        raise StorageError(f"Agent default fallback_models {error}") from error


def _normalize_temperature(value: Any) -> float:
    from core.settings.settings import SettingsValidationError, validate_temperature

    if isinstance(value, bool) or not isinstance(value, int | float):
        raise StorageError("Agent default temperature must be a number or null")
    try:
        temperature = validate_temperature(value, label="Agent default temperature")
    except SettingsValidationError as error:
        raise StorageError(str(error)) from error
    assert temperature is not None
    return temperature


def _normalize_top_p(value: Any) -> float:
    from core.settings.settings import SettingsValidationError, validate_top_p

    if isinstance(value, bool) or not isinstance(value, int | float):
        raise StorageError("Agent default top_p must be a number or null")
    try:
        top_p = validate_top_p(value, label="Agent default top_p")
    except SettingsValidationError as error:
        raise StorageError(str(error)) from error
    assert top_p is not None
    return top_p


def _normalize_thinking_effort(value: Any) -> str:
    from core.settings.settings import ALLOWED_THINKING_EFFORTS

    if not isinstance(value, str):
        raise StorageError("Agent default thinking_effort must be a string or null")
    if value not in ALLOWED_THINKING_EFFORTS:
        allowed = ", ".join(repr(item) for item in sorted(ALLOWED_THINKING_EFFORTS))
        raise StorageError(f"Agent default thinking_effort must be one of: {allowed}")
    return value


def _normalize_tool_loading(value: Any) -> dict[str, Any] | None:
    from core.tools.tool_loading import normalize_tool_loading

    try:
        normalized = normalize_tool_loading(value)
    except ValueError as error:
        raise StorageError(f"Agent default {error}") from error
    return normalized or None


def _normalize_permission_rules(value: Any) -> dict[str, Any] | str:
    from core.permissions import normalize_permission_rules, permission_rules_to_dict

    if value == INVALID_PERMISSION_RULES:
        return INVALID_PERMISSION_RULES
    try:
        return permission_rules_to_dict(normalize_permission_rules(value))
    except ValueError as error:
        raise StorageError(f"Agent default {error}") from error


_AGENT_DEFAULT_SPECS: dict[str, AgentDefaultSpec] = {
    "model": AgentDefaultSpec(
        name="model",
        kind=KIND_MODEL_BINDING,
        value_type="string",
        description="Default Chat Model binding.",
        parse=_parse_model_binding,
        diagnose=_diagnose_model_binding,
        normalize=_normalize_model_binding,
    ),
    "fallback_models": AgentDefaultSpec(
        name="fallback_models",
        kind=KIND_MODEL_BINDING_LIST,
        value_type="array",
        description="Ordered fallback Chat Model bindings tried when the primary fails.",
        parse=_parse_fallback_models,
        diagnose=_diagnose_fallback_models,
        normalize=_normalize_fallback_models,
    ),
    "temperature": AgentDefaultSpec(
        name="temperature",
        kind=KIND_NULLABLE_NUMBER,
        value_type="number",
        description="Default sampling temperature; unset leaves it to the Provider.",
        parse=_parse_temperature,
        diagnose=_diagnose_temperature,
        normalize=_normalize_temperature,
        bounds=(MIN_TEMPERATURE, MAX_TEMPERATURE),
    ),
    "top_p": AgentDefaultSpec(
        name="top_p",
        kind=KIND_NULLABLE_NUMBER,
        value_type="number",
        description="Default nucleus sampling top_p; unset leaves it to the Provider.",
        parse=_parse_top_p,
        diagnose=_diagnose_top_p,
        normalize=_normalize_top_p,
        bounds=(MIN_TOP_P, MAX_TOP_P),
    ),
    "thinking_effort": AgentDefaultSpec(
        name="thinking_effort",
        kind=KIND_NULLABLE_ENUM,
        value_type="string",
        description="Default Reasoning effort.",
        parse=_parse_thinking_effort,
        diagnose=_diagnose_thinking_effort,
        normalize=_normalize_thinking_effort,
    ),
    "tool_loading": AgentDefaultSpec(
        name="tool_loading",
        kind=KIND_TOOL_LOADING,
        value_type="object",
        description=(
            "Default On-demand Tools setting {on_demand, always_loaded}; an Agent inherits "
            "each part it does not set itself."
        ),
        parse=_parse_tool_loading,
        diagnose=_diagnose_tool_loading,
        normalize=_normalize_tool_loading,
    ),
    "permission_rules": AgentDefaultSpec(
        name="permission_rules",
        kind=KIND_PERMISSION_RULES,
        value_type="object",
        description=(
            "Default Permission Rules {read, write, commands, web, allow, deny}; an Agent "
            "inherits each part it does not set itself. Unset gives the restricted "
            "Permission Profile's rules."
        ),
        parse=_parse_permission_rules,
        diagnose=_diagnose_permission_rules,
        normalize=_normalize_permission_rules,
    ),
    "tool_access": AgentDefaultSpec(
        name="tool_access",
        kind=KIND_TOOL_ACCESS,
        value_type="object",
        description=(
            "Default Tool access {mode, allowed, denied} of every Agent that sets none "
            "itself. Unset gives vBot's working set of Tools."
        ),
        parse=_parse_tool_access,
        diagnose=_diagnose_tool_access,
        normalize=_normalize_tool_access,
    ),
    "allowed_skills": AgentDefaultSpec(
        name="allowed_skills",
        kind=KIND_SKILL_LIST,
        value_type="array",
        description=(
            'Default Skill names of every Agent that sets none itself; "*" allows all. '
            "Unset allows all."
        ),
        parse=_parse_allowed_skills,
        diagnose=_diagnose_allowed_skills,
        normalize=_normalize_allowed_skills,
    ),
}


def agent_default_specs() -> Mapping[str, AgentDefaultSpec]:
    """Return the field specs keyed by field name (read-only snapshot)."""
    return _AGENT_DEFAULT_SPECS


def parse_agent_default_value(field: str, value: Any, label: str) -> Any:
    """Validate and normalize one ``defaults.agent`` field for ``settings.update``.

    Raises ``SettingsValidationError`` on a bad value. Mirrors the public update
    parser's messages exactly. Callers must skip ``None`` (the parser handles the
    null-passthrough itself).
    """
    spec = _AGENT_DEFAULT_SPECS.get(field)
    if spec is None:
        raise StorageError(f"Unsupported defaults.agent setting: {field}")
    return spec.parse(value, label)


def diagnose_agent_default_value(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
    """Append a diagnostic for one ``defaults.agent`` field when invalid.

    No-op for ``None`` (the caller skips absent values). Mirrors the raw-file
    validator's messages exactly.
    """
    spec = _AGENT_DEFAULT_SPECS.get(path.rsplit(".", 1)[-1])
    if spec is None:
        return
    spec.diagnose(diagnostics, path, value)


def normalize_agent_default_value(field: str, value: Any) -> AgentDefaultValue:
    """Validate and normalize a single ``defaults.agent`` field value for storage.

    Raises ``StorageError`` on a bad value; ``None`` passes through unchanged, and a
    value that sets nothing (an empty ``tool_loading``) becomes ``None``.
    Centralizes the storage-layer messages so no caller re-implements them.
    """
    if value is None:
        return None
    spec = _AGENT_DEFAULT_SPECS.get(field)
    if spec is None:
        raise StorageError(f"Unsupported defaults.agent setting: {field}")
    return spec.normalize(value)


def agent_default_catalog() -> list[
    tuple[str, str, str, tuple[str, ...], float | None, float | None]
]:
    """Return ``(field, value_type, description, allowed_values, minimum, maximum)``.

    Ordered to match ``AGENT_DEFAULT_FIELDS``; consumed by the Settings-path catalog
    so the public path entries never drift from the registry. Bounds and allowed
    values are derived from the field's kind, not re-listed per field name.
    """
    from core.settings.settings import ALLOWED_THINKING_EFFORTS

    entries: list[tuple[str, str, str, tuple[str, ...], float | None, float | None]] = []
    for field in AGENT_DEFAULT_FIELD_ORDER:
        spec = _AGENT_DEFAULT_SPECS[field]
        allowed: tuple[str, ...] = (
            tuple(sorted(ALLOWED_THINKING_EFFORTS)) if spec.kind == KIND_NULLABLE_ENUM else ()
        )
        minimum, maximum = spec.bounds if spec.bounds is not None else (None, None)
        entries.append((field, spec.value_type, spec.description, allowed, minimum, maximum))
    return entries


@dataclass(frozen=True)
class AgentDefaults:
    """Typed ``defaults.agent`` map consumed internally by baking and resolution.

    ``None`` on a field means "no global default for that field" (absent key). A
    present-but-empty value (``""`` model, ``[]`` fallback chain) is a real default
    and is preserved through ``to_dict`` so the persisted shape round-trips unchanged.
    """

    model: str | None = None
    fallback_models: list[str] | None = None
    temperature: float | None = None
    top_p: float | None = None
    # Always a level (user decision 2026-12-06): unset in settings.json, the shipped one.
    thinking_effort: str = SHIPPED_THINKING_EFFORT
    tool_loading: dict[str, Any] | None = None
    # Stored form, or ``INVALID_PERMISSION_RULES`` when the stored value is invalid.
    # This field and the two below always have a value: unset in settings.json,
    # they take the shipped one (``shipped_agent_default``).
    permission_rules: dict[str, Any] | str | None = dataclass_field(
        default_factory=lambda: shipped_agent_default("permission_rules")
    )
    tool_access: dict[str, Any] = dataclass_field(
        default_factory=lambda: shipped_agent_default("tool_access")
    )
    allowed_skills: list[str] = dataclass_field(
        default_factory=lambda: shipped_agent_default("allowed_skills")
    )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> AgentDefaults:
        """Build from a stored ``defaults.agent`` mapping (``effective_agent_defaults``)."""
        data = effective_agent_defaults(data)
        fallback_models = data.get("fallback_models")
        tool_loading = data.get("tool_loading")
        permission_rules = data.get("permission_rules")
        return cls(
            model=data.get("model"),
            fallback_models=list(fallback_models) if fallback_models is not None else None,
            temperature=data.get("temperature"),
            top_p=data.get("top_p"),
            thinking_effort=data["thinking_effort"],
            tool_loading=copy.deepcopy(dict(tool_loading)) if tool_loading is not None else None,
            permission_rules=(
                copy.deepcopy(permission_rules)
                if isinstance(permission_rules, dict | str)
                else None
            ),
            tool_access=copy.deepcopy(data["tool_access"]),
            allowed_skills=list(data["allowed_skills"]),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the non-``None`` fields as a plain ``defaults.agent`` mapping."""
        result: dict[str, Any] = {}
        if self.model is not None:
            result["model"] = self.model
        if self.fallback_models is not None:
            result["fallback_models"] = list(self.fallback_models)
        if self.temperature is not None:
            result["temperature"] = self.temperature
        if self.top_p is not None:
            result["top_p"] = self.top_p
        result["thinking_effort"] = self.thinking_effort
        if self.tool_loading is not None:
            result["tool_loading"] = copy.deepcopy(self.tool_loading)
        if self.permission_rules is not None:
            result["permission_rules"] = copy.deepcopy(self.permission_rules)
        result["tool_access"] = copy.deepcopy(self.tool_access)
        result["allowed_skills"] = list(self.allowed_skills)
        return result

    def resolved_permission_rules(self) -> PermissionRules | None:
        """The default rule set; raises :class:`InvalidPermissionRulesDefaultError` if unusable."""
        if self.permission_rules is None:
            return None
        if self.permission_rules == INVALID_PERMISSION_RULES:
            raise InvalidPermissionRulesDefaultError()
        from core.permissions import normalize_permission_rules

        try:
            # Also refuses a part this vBot does not know, such as one a newer vBot added.
            return normalize_permission_rules(self.permission_rules)
        except (TypeError, ValueError) as error:
            raise InvalidPermissionRulesDefaultError() from error


class InvalidPermissionRulesDefaultError(StorageError):
    """``defaults.agent.permission_rules`` is stored but invalid; inheriting Agents cannot run."""

    def __init__(self) -> None:
        super().__init__(
            "defaults.agent.permission_rules in settings.json is invalid, so Agents that "
            "inherit it do not run until it is fixed; `vbot doctor config` names the problem"
        )


def bake_agent_defaults(
    *,
    model: str,
    fallback_models: list[str],
    temperature: float | None,
    top_p: float | None,
    thinking_effort: str | None,
    tool_loading: Mapping[str, Any] | None,
    defaults: AgentDefaults,
    permission_rules: PermissionRules | None = None,
    inherits: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Compute the fields changed by baking global defaults into one agent.

    Mirrors the resolver's identity-branch provenance exactly: a default applies
    only when the agent's own value is empty/absent, and ``tool_loading`` fills in each
    part (``on_demand``, ``always_loaded``) the agent does not set, and each field
    named in ``inherits`` (``tool_access``, ``allowed_skills``) takes the default
    whatever the agent's stand-in value is. Every applied value passes
    through the field's storage normalizer first, so a stale or hand-edited
    settings file cannot bake an invalid chain, range, or enum into agents.
    Returns the changed fields; an empty dict means nothing changed. Shared by
    ``AgentStore._apply_defaults`` and the server test double so the baking rule
    lives in one place.
    """
    changes: dict[str, Any] = {}
    if "tool_access" in inherits:
        from core.tools.availability import normalize_tool_access

        changes["tool_access"] = normalize_tool_access(_normalize_tool_access(defaults.tool_access))
    if "allowed_skills" in inherits:
        changes["allowed_skills"] = _normalize_allowed_skills(defaults.allowed_skills)
    if model == "" and defaults.model is not None:
        changes["model"] = _normalize_model_binding(defaults.model)
    if fallback_models == [] and defaults.fallback_models is not None:
        changes["fallback_models"] = _normalize_fallback_models(defaults.fallback_models)
    if temperature is None and defaults.temperature is not None:
        changes["temperature"] = _normalize_temperature(defaults.temperature)
    if top_p is None and defaults.top_p is not None:
        changes["top_p"] = _normalize_top_p(defaults.top_p)
    if thinking_effort is None and defaults.thinking_effort is not None:
        changes["thinking_effort"] = _normalize_thinking_effort(defaults.thinking_effort)
    if defaults.tool_loading is not None:
        from core.tools.tool_loading import inherit_tool_loading

        default_tool_loading = _normalize_tool_loading(defaults.tool_loading)
        inherited = inherit_tool_loading(tool_loading, default_tool_loading)
        if inherited != tool_loading:
            changes["tool_loading"] = inherited
    if isinstance(defaults.permission_rules, dict):
        # An invalid default is refused where a Run resolves its Agent
        # (``ProjectResolver``), so an Agent listing still shows every Agent.
        from core.permissions import resolve_rule_set

        try:
            default_rules = defaults.resolved_permission_rules()
        except InvalidPermissionRulesDefaultError:
            default_rules = None
        if default_rules is not None:
            inherited_rules = resolve_rule_set(permission_rules, default_rules)
            if inherited_rules != permission_rules:
                changes["permission_rules"] = inherited_rules
    return changes

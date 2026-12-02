"""Project entity, ``project.json`` schema, and field validation.

This is the public/main file of the ``core/projects`` deep module. A Project is
a first-class entity (see GLOSSARY → Project): a stable ``project_id`` slug, a
changeable ``display_name``, the repo ``cwd`` that tools resolve relative paths
against, optional project-default agent/model pointers, and its instruction settings:
whether the repository's main instruction file loads on its own
(``auto_instructions``), an ordered list of additional files (``auto_load``),
and whether folder instructions reach Agents working in subfolders
(``folder_instructions``). The minimal valid Project is just a cwd; which file is
the main instruction file is decided by ``core/projects/instructions.py``.

This module owns the persisted schema and enforces it once at load time before
constructing the entity. The on-disk anchor lifecycle and CRUD live in
``core/projects/store.py``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from core.computers.ssh import SshDirectory
from core.config_validation import (
    JsonConfigValidationError,
    JsonDiagnostic,
    JsonObject,
    JsonValidationReport,
    add_error,
    child_path,
    error_diagnostic,
    load_validated_json_file,
    validate_json_file,
    validate_non_empty_string,
    validate_optional_string,
    validate_optional_string_list,
    validate_string,
    warn_unknown_keys,
)
from core.json_documents import (
    OPAQUE,
    JsonDocumentFormat,
    JsonShape,
    json_document,
    json_list,
    json_map,
    json_object,
    strip_unknown_fields,
    validate_format_version,
    warn_unknown_fields,
)
from core.projects.instructions import (
    FolderInstructions,
    SshFolderInstructions,
    resolve_instruction_files,
)
from core.projects.paths import normalize_cwd
from core.projects.sources.catalog import detect_sources, initial_sources, normalize_sources
from core.projects.sources.profile import SourceSelection
from core.settings import (
    SettingsValidationError,
    is_valid_project_id,
    validate_temperature,
    validate_thinking_effort,
    validate_top_p,
)
from core.settings.validation import (
    COMPACTION_POLICY_SHAPE,
    validate_optional_compaction_policy,
    validate_temperature_diagnostic,
    validate_thinking_effort_diagnostic,
    validate_top_p_diagnostic,
)
from core.utils.context_commands import context_commands_problem, normalize_context_commands
from core.utils.timestamps import utc_now_timestamp

if TYPE_CHECKING:
    from core.projects._ssh_repository import SshProjectSources


DEFAULT_DEFAULT_AGENT = ""
DEFAULT_DEFAULT_MODEL = ""
# A project may carry default reasoning/sampling knobs alongside its default
# model; unset (``None``) means "fall through the resolution chain" to the global
# agent default and finally the provider default, exactly like ``default_model``.
DEFAULT_DEFAULT_TEMPERATURE: float | None = None
DEFAULT_DEFAULT_TOP_P: float | None = None
DEFAULT_DEFAULT_THINKING_EFFORT: str | None = None


def project_tool_configurability_reason(
    *, activation: str, constraints: Sequence[str]
) -> str | None:
    """Return why declarative Tool metadata excludes Project configuration."""
    if activation == "follows":
        return "follows_another_tool"
    if activation == "memory_mode":
        return "activated_by_memory_mode"
    if activation == "session_grant":
        return "requires_session_grant"
    if "identity_agent" in constraints:
        return "requires_identity_agent"
    return None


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

_PROJECT_CONFIG_FIELDS = frozenset(
    {
        "auto_instructions",
        "auto_load",
        "context_commands",
        "created_at",
        "cwd",
        "ssh_directory",
        "default_agent",
        "default_model",
        "default_temperature",
        "default_thinking_effort",
        "default_top_p",
        "display_name",
        "folder_instructions",
        "overrides",
        "project_id",
        "skills_bundled_enabled",
        "skills_global_enabled",
        "skills_project_disabled",
        "sources",
        "model_mappings",
        "memory_enabled",
        "updated_at",
    }
)
# Version 2 changed the meaning of the instruction settings and version 3 removed
# the Project Tool Whitelist; older documents are converted by
# ``core/projects/conversion.py``, never read.
PROJECT_FORMAT_VERSION = 4
_SSH_DIRECTORY_FIELDS = frozenset({"host", "path", "platform", "os_name"})


@cache
def project_shape() -> JsonShape:
    """Return the modeled fields of ``project.json``.

    Built on first use because the Tools-owned ``tool_access`` and ``tool_loading``
    fields are imported lazily (see :func:`_normalize_tool_access_policy`).
    """
    from core.tools.availability import TOOL_ACCESS_FIELDS
    from core.tools.tool_loading import TOOL_LOADING_FIELDS

    return json_document(
        _PROJECT_CONFIG_FIELDS,
        {
            # An override holding only fields this vBot does not model loads as an
            # empty entry and keeps those fields on write; an entry left with no
            # field at all is not written.
            "ssh_directory": json_object(_SSH_DIRECTORY_FIELDS),
            "sources": json_list(json_object({"id", "enabled", "agent_paths"}), key="id"),
            "overrides": json_map(
                json_object(
                    OVERRIDE_FIELDS,
                    {
                        "compaction_policy": COMPACTION_POLICY_SHAPE,
                        "tool_access": json_object(TOOL_ACCESS_FIELDS),
                        "tool_loading": json_object(TOOL_LOADING_FIELDS),
                        # An unknown part makes the Project invalid instead of being
                        # left out, so the owner writes the whole set.
                        "permission_rules": OPAQUE,
                    },
                ),
                drop_empty=True,
            ),
        },
    )


class ProjectError(ValueError):
    """Base error for expected project lifecycle failures."""


class SshProjectAccessError(ProjectError):
    """This caller lacks authority to select this SSH Project."""


class ProjectAlreadyExistsError(ProjectError):
    """Raised when creating a project whose id (or cwd) already exists."""


class ProjectNotFoundError(ProjectError):
    """Raised when a project cannot be found."""


class InvalidProjectIdError(ProjectError):
    """Raised when a project id is unsafe for filesystem use."""


def validate_project_file(project_path: str | Path) -> JsonValidationReport:
    """Validate one persisted ``project.json`` without consuming it."""
    return validate_json_file(project_path, validate_project_data, missing_ok=False)


def load_validated_project_json(project_path: str | Path) -> JsonObject:
    """Load the modeled fields of one schema-valid ``project.json``.

    Unknown fields are left out; the Project writer merges them back from disk.
    """
    return project_config_fields(load_raw_project_json(project_path))


def load_raw_project_json(project_path: str | Path) -> JsonObject:
    """Read a validated Anchor without consulting its repository for a legacy Source backfill."""
    try:
        data = load_validated_json_file(project_path, validate_project_data, missing_ok=False)
        return cast("JsonObject", data)
    except JsonConfigValidationError as error:
        raise ProjectError(str(error)) from error


def project_config_fields(data: JsonObject) -> JsonObject:
    """Normalize Sources and select the modeled fields of a validated config."""
    from core.projects.source_migration import project_sources_v1

    try:
        data = project_sources_v1(data)
    except ValueError as error:
        raise ProjectError(str(error)) from error
    return cast("JsonObject", strip_unknown_fields(data, project_shape()))


def validate_project_data(data: Any) -> list[JsonDiagnostic]:
    """Validate a decoded raw ``project.json`` document."""
    diagnostics: list[JsonDiagnostic] = []
    if not isinstance(data, dict):
        return [error_diagnostic("$", f"Expected a JSON object, got {type(data).__name__}")]
    if not validate_format_version(
        diagnostics,
        data,
        PROJECT_FORMAT_VERSION,
        older_hint="convert it with `vbot data-store convert --yes`",
    ):
        return diagnostics

    warn_unknown_keys(diagnostics, "$", data, project_shape().fields, "project field")
    _validate_project_config_id(diagnostics, data.get("project_id"))
    validate_optional_string(diagnostics, "$.display_name", data.get("display_name"))
    # A moved repository remains a valid re-point candidate, so the file rule
    # checks only that cwd is a non-empty path string, never that it exists.
    validate_non_empty_string(diagnostics, "$.cwd", data.get("cwd"), required=True)
    if "ssh_directory" in data:
        try:
            location = SshDirectory.from_dict(data["ssh_directory"])
            warn_unknown_keys(
                diagnostics,
                "$.ssh_directory",
                data["ssh_directory"],
                _SSH_DIRECTORY_FIELDS,
                "SSH directory field",
            )
            if location.path != data.get("cwd"):
                raise ValueError("cwd must match the SSH directory path")
            validate_ssh_project_inputs(data.get("auto_load") or [], data.get("sources") or [])
        except ValueError as error:
            add_error(diagnostics, "$.ssh_directory", str(error))
    validate_optional_string(diagnostics, "$.default_agent", data.get("default_agent"))
    validate_optional_string(diagnostics, "$.default_model", data.get("default_model"))
    validate_temperature_diagnostic(
        diagnostics, "$.default_temperature", data.get("default_temperature"), allow_none=True
    )
    validate_top_p_diagnostic(
        diagnostics, "$.default_top_p", data.get("default_top_p"), allow_none=True
    )
    validate_thinking_effort_diagnostic(
        diagnostics,
        "$.default_thinking_effort",
        data.get("default_thinking_effort"),
        allow_none=True,
    )
    if "sources" in data:
        try:
            entries = data["sources"]
            if isinstance(entries, list):
                entries = [
                    {
                        key: value
                        for key, value in item.items()
                        if key in {"id", "enabled", "agent_paths"}
                    }
                    if isinstance(item, dict)
                    else item
                    for item in entries
                ]
            normalize_sources(entries)
        except ValueError as error:
            add_error(diagnostics, "$.sources", str(error))
    try:
        _validate_model_mappings(data.get("model_mappings", {}))
    except ProjectError as error:
        add_error(diagnostics, "$.model_mappings", str(error))
    validate_optional_string_list(diagnostics, "$.auto_load", data.get("auto_load"))
    if (problem := context_commands_problem(data.get("context_commands"))) is not None:
        add_error(diagnostics, "$.context_commands", problem)
    for switch in ("auto_instructions", "folder_instructions", "memory_enabled"):
        if switch in data and not isinstance(data[switch], bool):
            add_error(diagnostics, f"$.{switch}", "must be true or false")
    validate_optional_string_list(
        diagnostics, "$.skills_bundled_enabled", data.get("skills_bundled_enabled")
    )
    validate_optional_string_list(
        diagnostics, "$.skills_global_enabled", data.get("skills_global_enabled")
    )
    validate_optional_string_list(
        diagnostics, "$.skills_project_disabled", data.get("skills_project_disabled")
    )
    _validate_override_schema(diagnostics, "$.overrides", data.get("overrides"))
    validate_string(diagnostics, "$.created_at", data.get("created_at"), required=False)
    validate_string(diagnostics, "$.updated_at", data.get("updated_at"), required=False)
    return diagnostics


def _validate_project_config_id(diagnostics: list[JsonDiagnostic], value: Any) -> None:
    if not isinstance(value, str) or not value:
        add_error(diagnostics, "$.project_id", "must be a non-empty string")
    elif not is_valid_project_id(value):
        add_error(
            diagnostics,
            "$.project_id",
            "must be 1-64 characters using only letters, numbers, hyphen, or underscore",
        )


def _validate_override_schema(diagnostics: list[JsonDiagnostic], path: str, value: Any) -> None:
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
    override_shape = _override_shape()
    warn_unknown_fields(diagnostics, path, override, override_shape, label="override field")
    override = cast("Mapping[str, Any]", strip_unknown_fields(dict(override), override_shape))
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


@dataclass(frozen=True)
class Project:
    """Persisted project configuration stored in ``project.json``.

    The anchor directory name is the ``project_id``; the ``cwd`` lives in the
    file (not the directory name) so the repo folder can move without breaking
    the key or its Sessions.
    """

    project_id: str
    display_name: str
    cwd: str
    created_at: str
    updated_at: str
    default_agent: str
    default_model: str
    default_temperature: float | None
    default_thinking_effort: str | None
    default_top_p: float | None
    sources: list[SourceSelection]
    model_mappings: dict[str, str]
    # The repository's main instruction file loads on its own while true
    # (``core/projects/instructions.py``); ``auto_load`` holds additional files.
    auto_instructions: bool
    auto_load: list[str]
    # Agents working in a subfolder receive its folder instructions while true.
    folder_instructions: bool
    # Shell lines every new Session working in this Project runs before its first
    # Model request (``core.utils.context_commands``); written only when set.
    context_commands: list[str]
    # The Project Skill Whitelist as a rule, not a resolved set (decision 3): which
    # bundled and global skills are opted in, and which project skills are exceptionally
    # off. All empty by default → only the project's own scanned skills are active.
    skills_bundled_enabled: list[str]
    skills_global_enabled: list[str]
    skills_project_disabled: list[str]
    # Per-agent overrides keyed by scanned ``agent_id`` → an override object with
    # optional ``model`` (user-facing ``<provider>/<model-id>[::connection]``),
    # ``temperature`` / ``top_p`` (numbers), and ``thinking_effort`` (effort string, ``""`` = force
    # provider default). The vBot-owned per-agent override layer (GLOSSARY → Model):
    # data-dir only (never the repo); the resolver applies each override field as the
    # **top** tier of the matching config-agent chain, so an override wins over the
    # repo-declared value. Empty by default. Set/cleared per field through the store
    # (``set_override`` / ``clear_override``), not the generic ``project.set`` field
    # surface. An empty override object is an entry holding only fields this vBot does
    # not model: it overrides nothing, and the writer keeps those fields on disk.
    overrides: dict[str, dict[str, Any]]
    memory_enabled: bool = True
    ssh_directory: SshDirectory | None = None
    source_cache: SshProjectSources | None = field(default=None, repr=False, compare=False)
    source_snapshot: Path | None = field(default=None, repr=False, compare=False)

    @property
    def local_cwd(self) -> Path | None:
        """The server directory only if this Project works on the server."""
        return Path(self.cwd) if self.ssh_directory is None else None

    def source_path(self, file: Path) -> str:
        """The actual path of a repository input, suitable for display to an operator."""
        if self.ssh_directory is not None and self.source_cache is not None:
            return self.source_cache.source_path(self.ssh_directory, file)
        return str(file)

    @property
    def cached_repository_root(self) -> Path | None:
        from core.projects._ssh_repository import require_source_access

        require_source_access(self.ssh_directory)
        if self.source_snapshot is not None:
            return self.source_snapshot
        if self.ssh_directory is None:
            return Path(self.cwd)
        if self.source_cache is None:
            return None
        return self.source_cache.cached(self.ssh_directory, self.auto_load, self.sources)

    def repository_root(self, *, refresh: bool = False) -> Path:
        """Server-readable Project configuration; SSH repositories supply a bounded snapshot."""
        from core.projects._ssh_repository import require_source_access

        require_source_access(self.ssh_directory)
        if self.source_snapshot is not None and not refresh:
            return self.source_snapshot
        if self.ssh_directory is None:
            return Path(self.cwd)
        if self.source_cache is None:
            raise ProjectError("The SSH Project has no configuration reader.")
        return self.source_cache.root(
            self.ssh_directory, self.auto_load, self.sources, refresh=refresh, project=self
        )

    @property
    def skill_roots(self) -> list[Path]:
        from core.projects.sources.catalog import skill_roots

        return skill_roots(self.repository_root(), self.sources)

    @property
    def instruction_files(self) -> list[str]:
        """The files this Project's instructions load from, in order. Blocking."""
        return resolve_instruction_files(
            self.repository_root(), automatic=self.auto_instructions, additional=self.auto_load
        )

    def folder_instructions_finder(self) -> FolderInstructions | SshFolderInstructions | None:
        """The finder for this Project's folder instructions, or ``None`` when off.

        Blocking: resolves the instruction files the System Prompt carries.
        """
        if not self.folder_instructions:
            return None
        if self.ssh_directory is not None:
            return SshFolderInstructions(self.ssh_directory, tuple(self.auto_load))
        return FolderInstructions.for_project(Path(self.cwd), self.instruction_files)

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-serializable mapping persisted to ``project.json``.

        ``default_top_p`` is written only when set, so a Project without one keeps
        the document earlier vBot versions read without a field warning.
        """
        data = {
            "project_id": self.project_id,
            "display_name": self.display_name,
            "cwd": self.cwd,
            "default_agent": self.default_agent,
            "default_model": self.default_model,
            "default_temperature": self.default_temperature,
            "default_thinking_effort": self.default_thinking_effort,
            "sources": [source.to_dict() for source in self.sources],
            "model_mappings": dict(self.model_mappings),
            "auto_load": list(self.auto_load),
            "skills_bundled_enabled": list(self.skills_bundled_enabled),
            "skills_global_enabled": list(self.skills_global_enabled),
            "skills_project_disabled": list(self.skills_project_disabled),
            "overrides": {
                agent_id: dict(override) for agent_id, override in self.overrides.items()
            },
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.ssh_directory is not None:
            data["ssh_directory"] = self.ssh_directory.to_dict()
        if self.default_top_p is not None:
            data["default_top_p"] = self.default_top_p
        if self.context_commands:
            data["context_commands"] = list(self.context_commands)
        # The switches are written only when off, like ``default_top_p`` above.
        for switch, enabled in (
            ("auto_instructions", self.auto_instructions),
            ("folder_instructions", self.folder_instructions),
            ("memory_enabled", self.memory_enabled),
        ):
            if not enabled:
                data[switch] = False
        return data


def build_project(
    project_id: str,
    display_name: str,
    cwd: str | os.PathLike[str],
    *,
    ssh_directory: SshDirectory | None = None,
    source_cache: SshProjectSources | None = None,
    default_agent: str = DEFAULT_DEFAULT_AGENT,
    default_model: str = DEFAULT_DEFAULT_MODEL,
    default_temperature: float | None = DEFAULT_DEFAULT_TEMPERATURE,
    default_thinking_effort: str | None = DEFAULT_DEFAULT_THINKING_EFFORT,
    default_top_p: float | None = DEFAULT_DEFAULT_TOP_P,
    sources: list[dict[str, Any]] | None = None,
    model_mappings: dict[str, str] | None = None,
    auto_load: list[str] | None = None,
    auto_instructions: bool = True,
    folder_instructions: bool = True,
    memory_enabled: bool = True,
    context_commands: list[str] | None = None,
    skills_bundled_enabled: list[str] | None = None,
    skills_global_enabled: list[str] | None = None,
    skills_project_disabled: list[str] | None = None,
    overrides: dict[str, dict[str, Any]] | None = None,
    created_at: str | None = None,
    updated_at: str | None = None,
) -> Project:
    """Validate fields and construct a :class:`Project` with normalized cwd.

    The ``cwd`` is resolved (symlinks, ``.``/``..``) and stored as an absolute
    path; case is preserved. The skill lists default to empty. Timestamps default to now (UTC
    ISO 8601 with offset). Raises :class:`ProjectError` /
    :class:`InvalidProjectIdError` on bad input.
    """
    validated_id = _validate_project_id(project_id)
    validated_display_name = _normalize_project_display_name(validated_id, display_name)
    validated_cwd = ssh_directory.path if ssh_directory is not None else str(_normalize_cwd(cwd))
    validated_default_agent = _validate_optional_string("default_agent", default_agent)
    validated_default_model = _validate_optional_string("default_model", default_model)
    validated_default_temperature = _validate_default_temperature(default_temperature)
    validated_default_thinking_effort = _validate_default_thinking_effort(default_thinking_effort)
    validated_default_top_p = _validate_default_top_p(default_top_p)
    validated_auto_load = _validate_auto_load(auto_load)
    try:
        validated_context_commands = normalize_context_commands(context_commands)
    except ValueError as error:
        raise ProjectError(f"context_commands {error}") from error
    if ssh_directory is not None:
        validate_ssh_project_inputs(validated_auto_load, sources or [])
    if sources is None:
        if ssh_directory is None:
            root = Path(validated_cwd)
        elif source_cache is not None:
            root = source_cache.root(ssh_directory, validated_auto_load, [])
        else:
            raise ProjectError("The SSH Project has no configuration reader.")
        sources = [item.to_dict() for item in initial_sources(detect_sources(root))]
    try:
        validated_sources = normalize_sources(sources)
    except ValueError as error:
        raise ProjectError(str(error)) from error
    validated_mappings = _validate_model_mappings({} if model_mappings is None else model_mappings)
    validated_skills_bundled = _validate_string_list(
        "skills_bundled_enabled", skills_bundled_enabled
    )
    validated_skills_global = _validate_string_list("skills_global_enabled", skills_global_enabled)
    validated_skills_disabled = _validate_string_list(
        "skills_project_disabled", skills_project_disabled
    )
    validated_overrides = _validate_overrides(overrides)
    now = utc_now_timestamp()
    return Project(
        project_id=validated_id,
        display_name=validated_display_name,
        cwd=validated_cwd,
        ssh_directory=ssh_directory,
        source_cache=source_cache,
        default_agent=validated_default_agent,
        default_model=validated_default_model,
        default_temperature=validated_default_temperature,
        default_thinking_effort=validated_default_thinking_effort,
        default_top_p=validated_default_top_p,
        sources=validated_sources,
        model_mappings=validated_mappings,
        auto_instructions=_validate_switch("auto_instructions", auto_instructions),
        auto_load=validated_auto_load,
        folder_instructions=_validate_switch("folder_instructions", folder_instructions),
        memory_enabled=_validate_switch("memory_enabled", memory_enabled),
        context_commands=validated_context_commands,
        skills_bundled_enabled=validated_skills_bundled,
        skills_global_enabled=validated_skills_global,
        skills_project_disabled=validated_skills_disabled,
        overrides=validated_overrides,
        created_at=created_at or now,
        updated_at=updated_at or now,
    )


def project_from_dict(data: dict[str, Any]) -> Project:
    """Build a Project from a mapping already validated by this domain.

    ``validate_project_data`` enforces the field rules at load
    time; this constructor only normalizes shapes (optional-field defaults,
    auto_load list copy), it does not re-validate.
    """
    project_id = cast("str", data["project_id"])
    timestamp_default = utc_now_timestamp()
    return Project(
        project_id=project_id,
        display_name=data.get("display_name") or project_id,
        cwd=data["cwd"],
        ssh_directory=SshDirectory.from_dict(data["ssh_directory"])
        if "ssh_directory" in data
        else None,
        default_agent=data.get("default_agent") or DEFAULT_DEFAULT_AGENT,
        default_model=data.get("default_model") or DEFAULT_DEFAULT_MODEL,
        default_temperature=data.get("default_temperature", DEFAULT_DEFAULT_TEMPERATURE),
        default_thinking_effort=data.get(
            "default_thinking_effort", DEFAULT_DEFAULT_THINKING_EFFORT
        ),
        default_top_p=data.get("default_top_p", DEFAULT_DEFAULT_TOP_P),
        sources=normalize_sources(data.get("sources", [])),
        model_mappings=dict(data.get("model_mappings", {})),
        auto_instructions=data.get("auto_instructions", True),
        auto_load=list(cast("list[str]", data.get("auto_load") or [])),
        folder_instructions=data.get("folder_instructions", True),
        memory_enabled=data.get("memory_enabled", True),
        context_commands=normalize_context_commands(data.get("context_commands")),
        skills_bundled_enabled=list(cast("list[str]", data.get("skills_bundled_enabled") or [])),
        skills_global_enabled=list(cast("list[str]", data.get("skills_global_enabled") or [])),
        skills_project_disabled=list(cast("list[str]", data.get("skills_project_disabled") or [])),
        overrides=_overrides_from_data(data.get("overrides")),
        created_at=data.get("created_at") or timestamp_default,
        updated_at=data.get("updated_at") or timestamp_default,
    )


def validate_ssh_project_inputs(names: Any, sources: Any) -> None:
    from core.projects._ssh_repository import relative_input
    from core.projects.sources.catalog import folder_source_path

    try:
        if isinstance(names, list):
            for name in names:
                relative_input(name)
        if isinstance(sources, list):
            for source in sources:
                if (
                    isinstance(source, dict)
                    and isinstance(source.get("id"), str)
                    and (folder := folder_source_path(source["id"]))
                ):
                    relative_input(folder)
    except ValueError as error:
        raise ProjectError(str(error)) from error


def _normalize_project_display_name(project_id: str, value: Any) -> str:
    """Use the stable Project id when no display name is configured."""
    if value is None:
        return project_id
    if not isinstance(value, str):
        raise ProjectError("display_name must be a string or null")
    return value if value.strip() else project_id


def _normalize_cwd(cwd: str | os.PathLike[str]) -> Any:
    try:
        return normalize_cwd(cwd)
    except ValueError as exc:
        raise ProjectError(str(exc)) from exc


def _validate_project_id(project_id: Any) -> str:
    if not is_valid_project_id(project_id):
        raise InvalidProjectIdError(
            "Project id must be 1-64 characters using only letters, numbers, hyphen, or underscore"
        )
    return cast("str", project_id)


def _validate_optional_string(field_name: str, value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ProjectError(f"{field_name} must be a string")
    return value


def _validate_default_temperature(value: Any) -> float | None:
    """Validate the optional project-default temperature via the canonical rule.

    Delegates to ``core.settings.validate_temperature`` (the single sampling-range
    authority) so the project default obeys the same ``[0, 2]`` bounds as an
    agent's; ``None`` means "no project default". The settings error is rewrapped
    as a :class:`ProjectError`, mirroring how the agent store wraps it.
    """
    try:
        return validate_temperature(value, label="default_temperature", allow_none=True)
    except SettingsValidationError as exc:
        raise ProjectError(str(exc)) from exc


def _validate_default_top_p(value: Any) -> float | None:
    """Validate the optional project-default ``top_p`` via the canonical ``[0, 1]`` rule."""
    try:
        return validate_top_p(value, label="default_top_p", allow_none=True)
    except SettingsValidationError as exc:
        raise ProjectError(str(exc)) from exc


def _validate_default_thinking_effort(value: Any) -> str | None:
    """Validate the optional project-default thinking effort via the canonical rule.

    Delegates to ``core.settings.validate_thinking_effort`` so the project default
    accepts exactly the same effort ladder as an agent's, including ``""`` as the
    explicit "provider default" value; ``None`` means "no project default".
    """
    try:
        return validate_thinking_effort(value, label="default_thinking_effort", allow_none=True)
    except SettingsValidationError as exc:
        raise ProjectError(str(exc)) from exc


def _validate_model_mappings(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or any(
        not isinstance(key, str)
        or not key.strip()
        or not isinstance(model, str)
        or not model.strip()
        for key, model in value.items()
    ):
        raise ProjectError("model_mappings must map non-empty Model wishes to vBot Model ids")
    return dict(value)


def _validate_switch(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ProjectError(f"{name} must be true or false")
    return value


def _validate_auto_load(auto_load: list[str] | None) -> list[str]:
    if auto_load is None:
        return []
    if not isinstance(auto_load, list):
        raise ProjectError("auto_load must be a list of strings")
    for item in auto_load:
        if not isinstance(item, str) or not item.strip():
            raise ProjectError("auto_load entries must be non-empty strings")
    return list(auto_load)


def _validate_string_list(field_name: str, values: list[str] | None) -> list[str]:
    """Validate an optional list-of-non-empty-strings field; ``None`` → ``[]``."""
    if values is None:
        return []
    if not isinstance(values, list):
        raise ProjectError(f"{field_name} must be a list of strings")
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise ProjectError(f"{field_name} entries must be non-empty strings")
    return list(values)


def _override_profile_name(override: Mapping[str, Any]) -> str:
    from core.permissions import normalize_permission_profile_name

    if "permission_rules" in override:
        raise ProjectError("Choose a permission profile or inline permission rules.")
    try:
        return normalize_permission_profile_name(override["permission_profile"])
    except ValueError as error:
        raise ProjectError(str(error)) from error


def _validate_overrides(value: dict[str, dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    """Validate the per-agent override map; ``None`` → ``{}``.

    Each key is a non-empty ``agent_id`` string; each value is an override object with
    any of the optional fields in :data:`OVERRIDE_FIELDS`. ``model`` is a non-empty
    model string (shape only, exactly like ``default_model`` — the model's
    *configured-ness* is the ``/model`` set-time gate, not a file-load concern, so a
    credential going away never makes an existing ``project.json`` fail to load).
    ``temperature``, ``top_p`` and ``thinking_effort`` reuse the canonical agent field validators,
    so their ranges and effort ladder can never drift from an agent's;
    ``thinking_effort = ""`` is a real value meaning "force provider default". An empty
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
        from core.settings.normalizers import normalize_compaction_policy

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
    """Validate an override ``thinking_effort`` via the canonical rule (``""`` allowed)."""
    try:
        effort = validate_thinking_effort(
            value, label=f"overrides[{agent_id!r}].thinking_effort", allow_none=False
        )
    except SettingsValidationError as exc:
        raise ProjectError(str(exc)) from exc
    return cast("str", effort)


def _overrides_from_data(value: Any) -> dict[str, dict[str, Any]]:
    """Return the persisted override map from validated data, normalizing shapes.

    The Projects-owned schema validator runs before this, so a malformed value is
    already rejected; this only copies each override object. A missing field defaults
    to an empty map. An override that set only fields this vBot does not know is
    empty after loading and stays in the map, so the Project writer keeps its
    fields on disk.
    """
    if not isinstance(value, dict):
        return {}
    return {
        agent_id: dict(cast("dict[str, Any]", override))
        for agent_id, override in value.items()
        if isinstance(override, dict)
    }


def _override_shape() -> JsonShape:
    overrides = project_shape().nested["overrides"]
    assert overrides.values is not None
    return overrides.values


@cache
def project_format() -> JsonDocumentFormat:
    """Return how ``project.json`` is versioned, preserved, and guarded."""
    return JsonDocumentFormat(
        name="Project config",
        version=PROJECT_FORMAT_VERSION,
        shape=project_shape(),
        validate=validate_project_data,
    )


def _normalize_tool_access_policy(value: Any) -> Any:
    """Import the Tools-owned policy validator lazily to avoid package cycles."""

    from core.tools.availability import normalize_tool_access

    return normalize_tool_access(value)


def _normalize_tool_loading(value: Any) -> dict[str, Any]:
    """Import the Tools-owned ``tool_loading`` validator lazily to avoid package cycles."""

    from core.tools.tool_loading import normalize_tool_loading

    return normalize_tool_loading(value)

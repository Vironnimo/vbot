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
from collections.abc import Sequence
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
from core.projects.sources.catalog import detect_sources, initial_sources, normalize_sources
from core.projects.sources.profile import SourceSelection
from core.settings import (
    is_valid_project_id,
)
from core.settings.validation import (
    validate_temperature_diagnostic,
    validate_thinking_effort_diagnostic,
    validate_top_p_diagnostic,
)
from core.utils.context_commands import context_commands_problem, normalize_context_commands
from core.utils.timestamps import utc_now_timestamp

from ._overrides import OVERRIDE_FIELDS as OVERRIDE_FIELDS
from ._overrides import (
    normalize_overrides,
    override_shape,
    overrides_from_data,
    validate_override_schema,
)
from ._project_fields import InvalidProjectIdError as InvalidProjectIdError
from ._project_fields import ProjectAlreadyExistsError as ProjectAlreadyExistsError
from ._project_fields import ProjectError as ProjectError
from ._project_fields import ProjectNotFoundError as ProjectNotFoundError
from ._project_fields import SshProjectAccessError as SshProjectAccessError
from ._project_fields import (
    _normalize_cwd,
    _normalize_project_display_name,
    _validate_default_temperature,
    _validate_default_thinking_effort,
    _validate_default_top_p,
    _validate_model_mappings,
    _validate_optional_string,
    _validate_project_id,
    _validate_string_list,
    _validate_switch,
)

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
        "skills_project_disabled",
        "disabled_skill_packages",
        "sources",
        "model_mappings",
        "memory_enabled",
        "updated_at",
    }
)
# Version 2 changed the meaning of the instruction settings, version 3 removed
# the Project Tool Whitelist, version 4 fenced SSH Projects, and version 5
# removed the bundled/global Project Skill allowlists; older documents are
# converted by ``core/projects/conversion.py``, never read.
PROJECT_FORMAT_VERSION = 5
_SSH_DIRECTORY_FIELDS = frozenset({"host", "path", "platform", "os_name"})


@cache
def project_shape() -> JsonShape:
    """Return the modeled fields of ``project.json``.

    Built on first use because the Tools-owned ``tool_access`` and ``tool_loading``
    fields are imported lazily by the Team override schema.
    """

    return json_document(
        _PROJECT_CONFIG_FIELDS,
        {
            # An override holding only fields this vBot does not model loads as an
            # empty entry and keeps those fields on write; an entry left with no
            # field at all is not written.
            "ssh_directory": json_object(_SSH_DIRECTORY_FIELDS),
            "sources": json_list(json_object({"id", "enabled", "agent_paths"}), key="id"),
            "overrides": json_map(
                override_shape(),
                drop_empty=True,
            ),
        },
    )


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


def valid_skill_package_selector(source: object, directory: object) -> bool:
    return (
        isinstance(source, str)
        and bool(source)
        and isinstance(directory, str)
        and directory not in ("", "..")
        and "/" not in directory
        and "\0" not in directory
    )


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
        shape = project_shape().nested["sources"]
        warn_unknown_fields(diagnostics, "$.sources", data["sources"], shape, label="Source field")
        try:
            normalize_sources(strip_unknown_fields(data["sources"], shape))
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
        diagnostics, "$.skills_project_disabled", data.get("skills_project_disabled")
    )
    packages = data.get("disabled_skill_packages", [])
    if not isinstance(packages, list):
        add_error(diagnostics, "$.disabled_skill_packages", "must be a list of package selectors")
    else:
        for index, pair in enumerate(packages):
            if (
                not isinstance(pair, list)
                or len(pair) != 2
                or not valid_skill_package_selector(*pair)
            ):
                add_error(
                    diagnostics,
                    f"$.disabled_skill_packages[{index}]",
                    "must be a pair of Source id and package directory",
                )
    validate_override_schema(diagnostics, "$.overrides", data.get("overrides"))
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
    # Project Skills are active by default; names listed here stay off in this Project.
    skills_project_disabled: list[str]
    # Per-agent overrides keyed by scanned ``agent_id`` → an override object with
    # optional ``model`` (user-facing ``<provider>/<model-id>[::connection]``),
    # ``temperature`` / ``top_p`` (numbers), and ``thinking_effort`` (an effort level).
    # The vBot-owned per-agent override layer (GLOSSARY → Model):
    # data-dir only (never the repo); the resolver applies each override field as the
    # **top** tier of the matching config-agent chain, so an override wins over the
    # repo-declared value. Empty by default. Set/cleared per field through the store
    # (``set_override`` / ``clear_override``), not the generic ``project.set`` field
    # surface. An empty override object is an entry holding only fields this vBot does
    # not model: it overrides nothing, and the writer keeps those fields on disk.
    overrides: dict[str, dict[str, Any]]
    # Package switches survive Source reordering and repository moves. "." selects
    # a package rooted directly in the Source. These are keys, never paths to open.
    disabled_skill_packages: frozenset[tuple[str, str]] = frozenset()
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
    def skill_sources(self) -> list[tuple[str, Path]]:
        from core.projects.sources.catalog import skill_source_roots

        return skill_source_roots(self.repository_root(), self.sources)

    @property
    def skill_roots(self) -> list[Path]:
        return [root for _, root in self.skill_sources]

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
        data: dict[str, Any] = {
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
        if self.disabled_skill_packages:
            data["disabled_skill_packages"] = [
                list(pair) for pair in sorted(self.disabled_skill_packages)
            ]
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
    skills_project_disabled: list[str] | None = None,
    disabled_skill_packages: frozenset[tuple[str, str]] = frozenset(),
    overrides: dict[str, dict[str, Any]] | None = None,
    created_at: str | None = None,
    updated_at: str | None = None,
    _stored_cwd: bool = False,
) -> Project:
    """Validate fields and construct a :class:`Project` with normalized cwd.

    The ``cwd`` is resolved (symlinks, ``.``/``..``) and stored as an absolute
    path; case is preserved. The skill lists default to empty. Timestamps default to now (UTC
    ISO 8601 with offset). Raises :class:`ProjectError` /
    :class:`InvalidProjectIdError` on bad input.
    """
    validated_id = _validate_project_id(project_id)
    validated_display_name = _normalize_project_display_name(validated_id, display_name)
    if ssh_directory is not None:
        validated_cwd = ssh_directory.path
    elif _stored_cwd:
        # Re-resolving an unchanged path can persist a temporary link target.
        validated_cwd = os.fspath(cwd)
    else:
        validated_cwd = str(_normalize_cwd(cwd))
    validated_default_agent = _validate_optional_string("default_agent", default_agent)
    validated_default_model = _validate_optional_string("default_model", default_model)
    validated_default_temperature = _validate_default_temperature(default_temperature)
    validated_default_thinking_effort = _validate_default_thinking_effort(default_thinking_effort)
    validated_default_top_p = _validate_default_top_p(default_top_p)
    validated_auto_load = _validate_string_list("auto_load", auto_load)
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
    validated_skills_disabled = _validate_string_list(
        "skills_project_disabled", skills_project_disabled
    )
    if not all(valid_skill_package_selector(*pair) for pair in disabled_skill_packages):
        raise ProjectError("Invalid disabled Project Skill package")
    validated_overrides = normalize_overrides(overrides)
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
        skills_project_disabled=validated_skills_disabled,
        disabled_skill_packages=disabled_skill_packages,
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
        display_name=_normalize_project_display_name(project_id, data.get("display_name")),
        cwd=data["cwd"],
        ssh_directory=SshDirectory.from_dict(data["ssh_directory"])
        if "ssh_directory" in data
        else None,
        default_agent=data.get("default_agent") or DEFAULT_DEFAULT_AGENT,
        default_model=data.get("default_model") or DEFAULT_DEFAULT_MODEL,
        default_temperature=data.get("default_temperature", DEFAULT_DEFAULT_TEMPERATURE),
        # ``""`` (the retired Provider default) reads as no project default.
        default_thinking_effort=data.get("default_thinking_effort")
        or DEFAULT_DEFAULT_THINKING_EFFORT,
        default_top_p=data.get("default_top_p", DEFAULT_DEFAULT_TOP_P),
        sources=normalize_sources(data.get("sources", [])),
        model_mappings=dict(data.get("model_mappings", {})),
        auto_instructions=data.get("auto_instructions", True),
        auto_load=list(cast("list[str]", data.get("auto_load") or [])),
        folder_instructions=data.get("folder_instructions", True),
        memory_enabled=data.get("memory_enabled", True),
        context_commands=normalize_context_commands(data.get("context_commands")),
        skills_project_disabled=list(cast("list[str]", data.get("skills_project_disabled") or [])),
        disabled_skill_packages=frozenset(
            (source, directory) for source, directory in data.get("disabled_skill_packages", [])
        ),
        overrides=overrides_from_data(data.get("overrides")),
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


@cache
def project_format() -> JsonDocumentFormat:
    """Return how ``project.json`` is versioned, preserved, and guarded."""
    return JsonDocumentFormat(
        name="Project config",
        version=PROJECT_FORMAT_VERSION,
        shape=project_shape(),
        validate=validate_project_data,
    )

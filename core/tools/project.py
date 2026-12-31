"""Explicit Project Context loading for Identity Agents."""

from __future__ import annotations

import copy
import errno
import hashlib
import json
import stat
from collections.abc import Callable, Sequence
from dataclasses import replace
from difflib import get_close_matches
from typing import TYPE_CHECKING, Any, Protocol

from core.memory import MemoryError, MemoryService
from core.permissions import PermissionDenied, run_permission_decision
from core.projects import (
    InvalidProjectIdError,
    Project,
    ProjectError,
    ProjectNotFoundError,
    ProjectStore,
)
from core.projects._ssh_repository import ssh_source_resolution
from core.projects.projects import SshProjectAccessError
from core.settings import PROJECT_ID_PATTERN
from core.tools._permission_preflight import authorize_paths
from core.tools.arguments import required_string
from core.tools.call_syntax import SpellingAliases, normalize_call_arguments
from core.tools.contracts import ToolContractError, compile_tool_contract
from core.tools.file_state import FileRead, FileReadState
from core.tools.model_names import SHELL_MODEL_NAME
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDefinitionProfile,
    ToolDefinitionProfileContext,
    ToolDisplay,
    ToolDisplayField,
    ToolRegistry,
    display_notice,
    display_text,
    offload_tool_handler,
    run_tool_worker,
    tool_failure,
    tool_success,
)
from core.utils.file_status import stat_or_none
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.paths import model_path
from core.utils.ssh_authority import ssh_work_scope

if TYPE_CHECKING:
    from core.prompts.blocks import PromptFileIssue

_LOGGER = get_logger("tools.project")
PROJECT_TOOL_NAME = "project"
PROJECT_TOOL_DESCRIPTION = (
    "Load a registered Project's instructions, path, and Skills before working there. "
    "Your Working Project starts loaded. Wait for the result before dependent calls. "
    "Your working directory stays unchanged."
)
PROJECT_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "project_id": {"type": "string", "description": "ID of the Project to load."},
    },
    "required": ["project_id"],
}
_NO_LOAD = "No new Project Context was loaded."
_REFUSED_FILE = "is refused by the permission rules. If the task needs it, tell the user."
_FIELD_ALIASES = SpellingAliases({"project_id": ("project", "id", "name", "project_name")})
_PROJECT_CONTRACT = compile_tool_contract(
    name=PROJECT_TOOL_NAME, input_schema=PROJECT_TOOL_PARAMETERS, require_closed_input=False
)
_TRANSIENT_ERRNOS = {
    errno.EAGAIN,
    errno.EBUSY,
    errno.EINTR,
    errno.EIO,
    errno.ETIMEDOUT,
    errno.ENETDOWN,
    errno.ENETUNREACH,
    errno.ECONNRESET,
    errno.ECONNABORTED,
}


class ProjectContextRenderer(Protocol):
    """The shared file and Skill rendering supplied by the prompt owner."""

    def render_project_files(
        self,
        project_context: Any,
        *,
        tool_available: Callable[[str], bool],
        on_read: Callable[[FileRead], None] | None = None,
        on_issue: Callable[[PromptFileIssue], None] | None = None,
    ) -> str: ...

    def render_project_skills(
        self, project_name: str, skills: Sequence[Any], *, tool_available: Callable[[str], bool]
    ) -> str: ...


ProjectContextRendererResolver = Callable[[], ProjectContextRenderer]
ProjectSkillsResolver = Callable[[str, str, Sequence[str] | None, frozenset[str] | None], list[Any]]


def _work_location_mismatch() -> JsonObject:
    return tool_failure(
        "project_work_location_mismatch",
        f"{_NO_LOAD} This Project uses a different working location. "
        "Ask the user to start a Session in that Project.",
        retryable=False,
    )


def make_project_handler(
    projects: ProjectStore,
    get_renderer: ProjectContextRendererResolver,
    list_project_skills: ProjectSkillsResolver,
    file_state: FileReadState,
    memory_service: MemoryService | None = None,
) -> Any:
    """Create the loader; only a successful persisted result activates its context."""

    @ssh_source_resolution()
    def load(context: ToolContext, project: Project) -> JsonObject:
        from core.prompts import ProjectPromptContext

        project_path = (
            project.ssh_directory.display_path if project.ssh_directory else model_path(project.cwd)
        )
        if project.ssh_directory != context.ssh_directory:
            return _work_location_mismatch()
        if project.ssh_directory:
            context.permissions.require_ssh_access()
            project = replace(project, source_snapshot=project.repository_root(refresh=True))
        else:
            refusal = context.permission_access.check_path(project.cwd, "read")
            if refusal is not None:
                raise PermissionDenied(refusal)
        root = project.repository_root()
        status = stat_or_none(root)
        if status is None:
            return tool_failure(
                "project_path_missing",
                f"{_NO_LOAD} Project '{project.project_id}' points to a missing directory: "
                f"{project_path}. Restore the directory or update the Project's path in vBot, "
                "then load this Project again.",
                retryable=False,
            )
        if not stat.S_ISDIR(status.st_mode):
            return tool_failure(
                "project_path_not_directory",
                f"{_NO_LOAD} Project '{project.project_id}' points to a file, not a directory: "
                f"{project_path}. Update the Project's path to its repository directory in "
                "vBot, then load this Project again.",
                retryable=False,
            )

        renderer = get_renderer()
        read_paths: list[FileRead] = []
        issues: list[PromptFileIssue] = []
        refused: list[str] = []
        permitted: list[str] = []
        for name in project.instruction_files:
            path = root / name
            if context.permissions.check_path(path, "read") is None or (
                context.permission_access.search_read_allowed(path, project.cwd)
            ):
                permitted.append(name)
            else:
                refused.append(f"Not included: {model_path(path)} {_REFUSED_FILE}")
        rendered_files = renderer.render_project_files(
            ProjectPromptContext.from_project(
                project.project_id,
                project.display_name,
                root,
                permitted,
                ssh_directory=project.ssh_directory,
            ),
            tool_available=context.can_call,
            on_read=read_paths.append,
            on_issue=issues.append,
        )
        skills = list_project_skills(
            project.project_id,
            context.skill_subject_id,
            context.allowed_skills,
            context.skill_ceiling,
        )
        rendered_skills = renderer.render_project_skills(
            project.display_name, skills, tool_available=context.can_call
        )
        has_instructions = bool(read_paths)
        rendered_memory = ""
        if memory_service is not None and getattr(context, "project_memory_enabled", False):
            with projects.memory_guard(project.project_id) as (workspace, enabled):
                if enabled:
                    rendered_memory = memory_service.read_prompt_scopes(
                        workspace,
                        ("project",),
                        memory_tool="memory" if context.can_call("memory") else None,
                        on_read=read_paths.append,
                        strict=True,
                    )
                    rendered_memory = (
                        f"Project {project.project_id!r}:\n{rendered_memory}"
                        if rendered_memory
                        else ""
                    )
        content = _render_project_context(
            context, project, has_instructions, rendered_files, rendered_skills, rendered_memory
        )
        data: JsonObject = {
            "status": "loaded",
            "project_id": project.project_id,
            "project_path": project_path,
            "content": content,
        }
        if issues or refused:
            notices = [
                *refused,
                *(_file_issue_text(issue) for issue in issues if issue.reason != "too_large"),
            ]
            # Oversized files already carry their size and reading hint in content.
            data["note"] = "Some Project instruction files were not included." + (
                "\n" + "\n".join(notices) if notices else " See the file notices below."
            )
        for file_key, stamp in read_paths:
            file_state.record_tool_read(context, file_key, stamp)
        return tool_success(data)

    def project_handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        if context.project_id is not None:
            return tool_failure(
                "project_identity_required",
                f"{_NO_LOAD} This Tool loads context for Identity Agents. Use the context "
                "of your Working Project; to work in another Project, ask the user to start "
                "a Session there.",
                retryable=False,
            )
        try:
            project_id = required_string(arguments.get("project_id"), field_name="project_id")
        except ValueError:
            return tool_failure(
                "invalid_arguments",
                _project_choices_message(projects, ""),
                retryable=False,
            )
        subject = f"Project '{project_id}'"
        try:
            if PROJECT_ID_PATTERN.fullmatch(project_id) is None:
                raise ProjectNotFoundError(project_id)
            project = projects.get(project_id)
            location = (
                project.ssh_directory.display_path
                if project.ssh_directory
                else model_path(project.cwd)
            )
            subject += f" at {location}"
            with ssh_work_scope(context.ssh_directory or False):
                return load(context, project)
        except PermissionDenied:
            # Tool execution reports the refusal as permission_denied.
            raise
        except SshProjectAccessError:
            return _work_location_mismatch()
        except InvalidProjectIdError, ProjectNotFoundError:
            return tool_failure(
                "project_not_found",
                _project_choices_message(projects, project_id),
                retryable=False,
            )
        except MemoryError as error:
            return _load_failure(error, f"Project Memory for {project_id!r}")
        except (ProjectError, OSError) as error:
            _LOGGER.warning("Project context load failed (project=%s)", project_id, exc_info=True)
            return _load_failure(error, subject)
        except Exception:
            _LOGGER.exception("Project context load failed unexpectedly (project=%s)", project_id)
            return tool_failure(
                "project_load_failed",
                f"{_NO_LOAD} {subject} could not be loaded because of an internal error. "
                "Retry this load once; if it fails again, report the failure to the user "
                "so the vBot logs can be inspected.",
                retryable=True,
            )

    return project_handler


def _load_failure(error: Exception, subject: str) -> JsonObject:
    memory = isinstance(error, MemoryError)
    cause: BaseException | None = error
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, OSError):
            transient = cause.errno in _TRANSIENT_ERRNOS or getattr(cause, "winerror", None) in {
                32,
                33,
                53,
                64,
                121,
                1231,
            }
            if isinstance(cause, PermissionError) and not transient:
                return tool_failure(
                    "project_memory_unavailable" if memory else "project_access_denied",
                    f"{_NO_LOAD} Access to {subject} was denied. Restore read access for "
                    "the vBot server, then load this Project again.",
                    retryable=False,
                )
            remedy = (
                "Retry this load once after the storage or connection is available. If it "
                "fails again, report the failure to the user."
                if transient
                else "Restore access to the Project's storage, then load this Project again."
            )
            return tool_failure(
                "project_memory_unavailable" if memory else "project_io_error",
                f"{_NO_LOAD} {subject} could not be read. {remedy}",
                retryable=transient,
            )
        cause = cause.__cause__
    if memory:
        return tool_failure(
            "project_memory_unavailable",
            f"{_NO_LOAD} {subject} could not be read. "
            "Ask the user to repair or restore its Memory in the Project settings, "
            "then load the Project again.",
            retryable=False,
        )
    return tool_failure(
        "project_configuration_invalid",
        f"{_NO_LOAD} {subject} has invalid or incompatible Project configuration. "
        "Repair or restore its Project configuration in vBot, then load the same id again.",
        retryable=False,
    )


def _file_issue_text(issue: PromptFileIssue) -> str:
    problem, remedy = {
        "missing": (
            "does not exist",
            "If these instructions are needed, restore the file and reload the Project. "
            "If the entry is no longer wanted, remove it from the Project's instruction files.",
        ),
        "access_denied": (
            "could not be read because access was denied",
            "Restore read access for the vBot server, then reload the Project.",
        ),
        "not_file": (
            "is not a readable file",
            "Select an instruction file in the Project configuration, then reload the Project.",
        ),
        "encoding": (
            "is not valid UTF-8 text",
            "Restore the instructions as UTF-8 text, then reload the Project.",
        ),
        "unreadable": (
            "could not be read",
            "Check the file's availability and read access, then reload the Project.",
        ),
        "too_large": ("exceeds the automatic loading limit", "See its file notice below."),
    }[issue.reason]
    return f"Not included: {model_path(issue.path)} {problem}. {remedy}"


def _project_detail_blocks(arguments: JsonObject, result: JsonObject | None) -> list[JsonObject]:
    data = result.get("data") if isinstance(result, dict) and result.get("ok") is True else None
    if not isinstance(data, dict):
        return []
    path = data.get("project_path")
    return [
        display_notice(
            "info", "Project Context loaded.", subject=path if isinstance(path, str) else None
        ),
        *([display_notice("warning", data["note"])] if data.get("note") else []),
        display_text("content", source="result", path=("data", "content")),
    ]


def register_project_tool(
    registry: ToolRegistry,
    projects: ProjectStore,
    get_renderer: ProjectContextRendererResolver,
    list_project_skills: ProjectSkillsResolver,
    file_state: FileReadState,
    memory_service: MemoryService | None = None,
) -> None:
    """Register the loader with its Project choices in the Tool definition."""
    conditions = LoggedConditions()

    def profile(_context: ToolDefinitionProfileContext) -> ToolDefinitionProfile:
        try:
            registered = projects.list()
        except Exception:
            if conditions.started("catalog", "unavailable"):
                _LOGGER.warning("Project Tool catalog could not be read", exc_info=True)
            listing = (
                "The Project list is unavailable. Pass a known exact Project id, or ask the "
                "user to restore access to the Project configuration."
            )
        else:
            if conditions.ended("catalog"):
                _LOGGER.info("Project Tool catalog became readable again")
            listing = (
                "Available Projects:\n"
                + "\n".join(_project_choice(project) for project in registered)
                if registered
                else "No loadable Projects are available."
            )
        parameters = copy.deepcopy(PROJECT_TOOL_PARAMETERS)
        parameters["properties"]["project_id"]["description"] += " " + listing
        return ToolDefinitionProfile(
            key=hashlib.sha256(listing.encode("utf-8")).hexdigest(),
            description=PROJECT_TOOL_DESCRIPTION,
            parameters=parameters,
        )

    async def preflight(context: ToolContext, arguments: JsonObject) -> None:
        project_id = arguments.get("project_id")
        if context.project_id is not None or not isinstance(project_id, str):
            return
        project_id = project_id.strip()
        if PROJECT_ID_PATTERN.fullmatch(project_id) is None:
            return
        try:
            project = await run_tool_worker(projects.get, project_id)
        except Exception:
            # The handler owns the Project-specific failure and logging.
            return
        if project.ssh_directory != context.ssh_directory:
            return  # The handler reports the mismatch before opening either repository.
        if project.ssh_directory:
            context.permissions.require_ssh_access()
        else:
            await authorize_paths(
                context, [(project.cwd, "read", {"filtered": True})], arguments=arguments
            )

        async def unchanged() -> None:
            try:
                current = await run_permission_decision(lambda: projects.get(project_id))
            except (ProjectError, OSError) as error:
                raise ToolContractError(
                    "The Project changed while it was being loaded. Call project again."
                ) from error
            if current.cwd != project.cwd or current.ssh_directory != project.ssh_directory:
                raise ToolContractError(
                    "The Project changed while it was being loaded. Call project again."
                )

        context.add_permission_recheck(unchanged)

    registry.register(
        PROJECT_TOOL_NAME,
        PROJECT_TOOL_DESCRIPTION,
        PROJECT_TOOL_PARAMETERS,
        offload_tool_handler(
            make_project_handler(
                projects, get_renderer, list_project_skills, file_state, memory_service
            )
        ),
        summary="Load context for a registered Project.",
        constraints=("identity_agent",),
        open_input_schema=True,
        argument_normalizer=_normalize_project_arguments,
        preflight=preflight,
        definition_profile_resolver=profile,
        announce_changes=("parameters.project_id",),
        result_schema={
            "type": "object",
            "required": ["status", "project_id", "project_path", "content"],
        },
        display=ToolDisplay(
            primary_candidates=(
                ToolDisplayField("project_id", kind="identifier", truncate="middle"),
            ),
            detail_builder=_project_detail_blocks,
        ),
        parallel_safe=True,
        family="vbot",
    )


def _project_choice(project: Project) -> str:
    name = " ".join(project.display_name.split())
    return f"- {project.project_id}" + (f": {name}" if name != project.project_id else "")


def _render_project_context(
    context: ToolContext,
    project: Project,
    has_instructions: bool,
    rendered_files: str,
    rendered_skills: str,
    rendered_memory: str = "",
) -> str:
    preamble = f"Project Context loaded for '{project.display_name}'."
    if has_instructions:
        preamble += " Follow the files below when working in this Project."
    if any(context.can_call(name) for name in ("read", "edit", "write", "apply_patch")):
        preamble += " For file work in this Project, use absolute file paths."
    if context.can_call("bash"):
        shell_name = context.ssh_directory.shell_name if context.ssh_directory else SHELL_MODEL_NAME
        preamble += (
            " For shell work in this Project, set `workdir` to `project_path` "
            f"on each `{shell_name}` call."
        )
    if context.can_call("skill") and context.skill_project_id != project.project_id:
        preamble += " Project Skills now resolve from this Project."
        if context.skill_project_id is not None:
            preamble += " This replaces the previous Project Skill context."
        if context.working_project_id and context.working_project_id != project.project_id:
            preamble += (
                f" To use your Working Project's Skills again, load {context.working_project_id!r}."
            )
    return "\n\n".join(
        section
        for section in (preamble, rendered_files, rendered_memory, rendered_skills)
        if section.strip()
    )


def _normalize_project_arguments(arguments: Any) -> Any:
    return normalize_call_arguments(_PROJECT_CONTRACT, arguments, field_aliases=_FIELD_ALIASES)


def _project_choices_message(projects: ProjectStore, project_id: str) -> str:
    reason = (
        f"Project id {json.dumps(project_id, ensure_ascii=False)} was not found."
        if project_id
        else "project_id is empty."
    )
    start = f"{_NO_LOAD} {reason}"
    try:
        registered = projects.list()
    except Exception:
        _LOGGER.warning("Project choices could not be read after an unknown id", exc_info=True)
        return (
            f"{start} The available Project ids could not be read. Restore access to the "
            "Project configuration, then use an exact registered id."
        )
    if not registered:
        return (
            f"{start} No loadable Projects are available. Register or restore the intended "
            "Project in vBot before loading it."
        )
    by_label: dict[str, set[str]] = {}
    for project in registered:
        for label in (project.project_id, project.display_name):
            by_label.setdefault(label.casefold(), set()).add(project.project_id)
    matches = get_close_matches(project_id.casefold(), list(by_label), n=3, cutoff=0.5)
    matches.extend(word for word in project_id.casefold().split() if word in by_label)
    selected_ids = {project_id for match in matches for project_id in by_label[match]}
    choices = [project for project in registered if project.project_id in selected_ids][
        :3
    ] or registered[:3]
    listing = "\n".join(_project_choice(project) for project in choices)
    more = (
        "\nOther choices are in project_id's description." if len(registered) > len(choices) else ""
    )
    return (
        f"{start} Choose the intended Project and call project with its exact id "
        f"as project_id:\n{listing}{more}"
    )


__all__ = [
    "PROJECT_TOOL_DESCRIPTION",
    "PROJECT_TOOL_NAME",
    "PROJECT_TOOL_PARAMETERS",
    "make_project_handler",
    "register_project_tool",
]

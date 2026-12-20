"""Tool, skill, command, and cwd-file catalog RPC handlers."""

from __future__ import annotations

from typing import Any

from core.chat.file_mentions import (
    list_mention_directory,
    list_mention_files,
)
from core.projects import (
    WorkingProjectMissingError,
    project_tool_configurability_reason,
    resolve_prompt_project,
)
from core.sessions import AGENT_DEFAULT_PROJECT, WorkingProjectChoice
from core.tools import current_tool_readiness
from core.tools.availability import activation_sources
from core.tools.on_demand import always_loaded_tools, tool_group_names
from core.utils.workers import OwnerWorkerPools
from server.rpc._chat_reads import _chat_skill_registry, _display_mention_root, _mention_root
from server.rpc._session_execution import (
    optional_ssh_directory,
)
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.payloads import (
    _invalid_skill_response,
    _skill_response,
    _tool_response,
)
from server.rpc.validation import (
    _chat_reply_surface,
    _draft_working_project,
    _optional_string,
    _reject_unsupported,
    _required_agent_address,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
_COMMAND_CATALOG_OUTPUT = {
    "notice": "toast",
    "detail": "transient",
    "state_change": "action",
}
_CATALOG_WORKERS = OwnerWorkerPools[tuple[str, str]](name="catalog", max_workers=4)
_DEFAULT_ALWAYS_LOADED = always_loaded_tools(None)


async def _list_tools(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("tool.list"), "tool.list")
    try:
        # All registered tools (readiness default off): the Tool access editors see
        # every tool and style a not-ready one from the per-tool
        # ``ready``/``readiness_hint`` fields, rather than the tool vanishing. The
        # model-facing surfaces (provider/prompt definitions) still filter readiness.
        while True:
            registry = state.runtime.tools
            revision = getattr(registry, "revision", None)
            tools = registry.list_tools(include_session_scoped=True, include_catalog_hidden=False)
            ready = await current_tool_readiness(tools)
            result = await _CATALOG_WORKERS.for_owner(("tools", "")).run(
                _project_tool_catalog, tools, ready
            )
            if state.runtime.tools is registry and revision == getattr(registry, "revision", None):
                return result
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def _project_tool_catalog(tools: list[Any], ready: dict[str, bool]) -> JsonObject:
    _validate_tool_relationships(tools)
    apps = tool_group_names(tools)
    return {
        "tools": [
            _project_annotated_tool_response(tool, ready[tool.name], is_app=tool.name in apps)
            for tool in tools
        ]
    }


def _project_annotated_tool_response(tool: Any, ready: bool, *, is_app: bool) -> JsonObject:
    """Expose Tool access and loading choices to the editors."""
    response = _tool_response(tool, ready=ready)
    if is_app:
        # Access is granted to the app. Its description documents management
        # calls for the CLI, so access editors use its short label instead.
        response["is_app"] = True
        response["summary"] = tool.summary
    reason = project_tool_configurability_reason(
        activation=tool.activation,
        constraints=tool.constraints,
    )
    response["project_configurable"] = reason is None
    response["project_configurability_reason"] = reason
    # Whether an Agent with On-demand Tools keeps this Tool in its Tool list
    # while neither it nor the shared default chooses its always-loaded Tools.
    response["loaded_by_default"] = not is_app and tool.name in _DEFAULT_ALWAYS_LOADED
    return response


def _validate_tool_relationships(tools: list[Any]) -> None:
    """Reject follower references that cannot activate at runtime."""

    names = {tool.name for tool in tools}
    for tool in tools:
        if getattr(tool, "activation", "configurable") != "follows":
            continue
        sources = activation_sources(tool)
        if not any(source in names for source in sources):
            raise ValueError(
                f"Tool '{tool.name}' follows an unregistered Tool: "
                f"{', '.join(sources) if sources else None}"
            )


async def _list_skills(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("skill.list"), "skill.list")
    try:
        while True:
            registry = state.runtime.skills
            result = await _CATALOG_WORKERS.for_owner(("skills", "")).run(
                _project_skill_catalog, registry
            )
            if state.runtime.skills is registry:
                return result
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def _project_skill_catalog(registry: Any) -> JsonObject:
    return {
        "skills": [_skill_response(registry, skill) for skill in registry.list_all()],
        "invalid_skills": [
            _invalid_skill_response(diagnostic) for diagnostic in registry.invalid_diagnostics()
        ],
    }


async def _list_commands(state: Any, params: JsonObject) -> JsonObject:
    # The optional ``agent_id`` (a bare id or an ``agent@project`` address) scopes
    # the skill suggestions to that agent's effective skills; without it the call
    # returns the global skill list (today's behavior). The optional ``session_id``
    # names that Agent's Session, whose Skills may be another Agent's (a Librarian
    # Session) and which works in its own Project. Without a Session, the optional
    # ``working_project_id`` names the Project a draft's new Session would work in
    # (left out: the Agent's default Project; null: its Workspace). Validated as a
    # request shape before the domain work so a malformed address is a clean
    # client error.
    _reject_unsupported(params, rpc_request_fields("chat.commands"), "chat.commands")
    reply_surface = _chat_reply_surface(params)
    address = _required_agent_address(params, "agent_id") if "agent_id" in params else None
    session_id = _optional_string(params, "session_id")
    if address is None and ("session_id" in params or "working_project_id" in params):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.session_id and params.working_project_id need params.agent_id",
        )
    working_project_id = _draft_working_project(
        params, None if address is None else address[1], session_id
    )
    try:
        command_specs = state.command_dispatcher.catalog()
        command_items = [
            {
                "name": spec.name,
                "description": spec.description,
                "type": "command",
                # The public presentation hint is projected from Chat's neutral
                # result category; the catalog never drives command execution.
                "argument": spec.argument,
                "argument_hint": spec.argument_hint,
                "output": _COMMAND_CATALOG_OUTPUT[spec.catalog_result],
            }
            for spec in command_specs
            if reply_surface.kind not in spec.unavailable_surfaces
        ]
        skills = await _command_skill_suggestions(state, address, session_id, working_project_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    # Chat takes `/name` as the command of that name, also where the command is
    # unavailable (it refuses it there), so a Skill a command shadows runs only
    # as `$name`: `slash` tells accessors whether to offer it under `/`.
    command_names = {spec.name for spec in command_specs}
    skill_items = [
        {
            "name": skill.name,
            "description": skill.description,
            "type": "skill",
            "slash": skill.name.lower() not in command_names,
        }
        for skill in skills
    ]
    return {"items": [*command_items, *skill_items]}


async def _command_skill_suggestions(
    state: Any,
    address: tuple[str, str | None] | None,
    session_id: str | None = None,
    working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
) -> list[Any]:
    """Return the skills offered for autocomplete, sorted by name.

    ``address is None`` → the Skill pool without an Agent's access. With an address,
    the agent is resolved and its effective skills are filtered against the
    agent-aware project-scoped registry, so an agent's suggestions are exactly the
    skills it could actually activate. The scope comes from the same shared policy
    a run uses (``resolve_prompt_project`` + ``resolve_skill_scope``): a project
    address suggests that project's pool, an identity agent working in a Project
    additionally sees that Project's skills, and the private-skill layer applies to
    identity agents only (a team slug colliding with an identity agent's id must
    not surface that agent's private skills here). With ``session_id`` the Agent
    resolves as that Session runs it, in the Session's working Project, so a
    Librarian Session suggests the Skills it maintains; without one the working
    Project is *working_project_id* (a draft's new Session). A Session whose
    Project no longer exists cannot run, so it is offered no Skills.

    A Chat asks whenever its Agent address changes, so nothing here runs on the
    Event Loop: the Agent resolves on its own pools, and the scope and
    availability checks (Project and Agent files, Skill directories, binary
    requirements on ``PATH``) run on the catalog pool.
    """
    if address is None:
        return await _CATALOG_WORKERS.for_owner(("skills", "")).run(
            _unscoped_skill_suggestions, state.runtime
        )
    agent_id, project_id = address
    resolver = state.runtime.agent_resolver
    agent = await resolver.resolve_agent_async(
        project_id, agent_id, session_id=session_id, require_model=False, include_temporary=True
    )
    try:
        working_project = await resolver.resolve_working_project_async(
            project_id, agent, session_id=session_id, requested=working_project_id
        )
    except WorkingProjectMissingError:
        return []
    owner = ("project", working_project) if working_project else ("agent", agent_id)
    return await _CATALOG_WORKERS.for_owner(owner).run(
        _agent_skill_suggestions, state.runtime, project_id, agent, working_project
    )


def _agent_skill_suggestions(
    runtime: Any, project_id: str | None, agent: Any, working_project_id: str | None
) -> list[Any]:
    allowed_skills = getattr(agent, "allowed_skills", ["*"])
    prompt_project = resolve_prompt_project(runtime.projects, working_project_id)
    registry = _chat_skill_registry(runtime, project_id, prompt_project, agent)
    return _sorted_filtered_skills(registry, allowed_skills)


def _unscoped_skill_suggestions(runtime: Any) -> list[Any]:
    return _sorted_filtered_skills(runtime.skills_for(None), ["*"])


def _sorted_filtered_skills(skill_registry: Any, allowed_skills: list[str]) -> list[Any]:
    return sorted(skill_registry.filter_allowed(allowed_skills), key=lambda skill: skill.name)


async def _list_files(state: Any, params: JsonObject) -> JsonObject:
    """List the mention root for the composer's ``@``-mention picker.

    Resolves the working directory exactly like tool path resolution (the repo
    of the Project the Session works in, else the agent workspace). The optional
    ``session_id`` names the Session whose working Project counts; without one,
    the optional ``working_project_id`` names a draft's (left out: the Agent's
    default Project; null: its Workspace). Without ``directory`` the result is
    the index of the files and directories the search Tools would search there;
    the client fetches it once per picker open and filters locally. With
    ``directory`` (relative to the root, ``""`` is the root) it carries that
    directory's direct ``entries`` instead, ignored ones included and marked.
    """
    _reject_unsupported(params, rpc_request_fields("files.list"), "files.list")
    agent_id, project_id = _required_agent_address(params, "agent_id")
    session_id = _optional_string(params, "session_id")
    working_project_id = _draft_working_project(params, project_id, session_id)
    ssh_directory = optional_ssh_directory(params, project_id)
    if session_id and ssh_directory:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "An existing Session uses its saved SSH directory."
        )
    directory = params.get("directory")
    if directory is not None and not isinstance(directory, str):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.directory must be a string or null")
    try:
        async with _mention_root(
            state,
            agent_id,
            project_id,
            session_id=session_id,
            working_project_id=working_project_id,
            ssh_directory=ssh_directory,
        ) as root:
            if root is None:
                result: JsonObject = {
                    "root": None,
                    "files": [],
                    "directories": [],
                    "truncated": False,
                }
                if directory is not None:
                    result["entries"] = []
                return result
            shown_root = _display_mention_root(root)
            if directory is not None:
                listed = await list_mention_directory(
                    root, directory, ssh_draft=ssh_directory is not None
                )
                return {
                    "root": shown_root,
                    "files": [],
                    "directories": [],
                    "truncated": listed.truncated,
                    "entries": [
                        {"name": entry.name, "kind": entry.kind, "ignored": entry.ignored}
                        for entry in listed.entries
                    ],
                }
            index = await list_mention_files(root, ssh_draft=ssh_directory is not None)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {
        "root": shown_root,
        "files": list(index.files),
        "directories": list(index.directories),
        "truncated": index.truncated,
    }


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return read-only catalog RPC handlers."""

    return {
        "tool.list": _list_tools,
        "skill.list": _list_skills,
        "chat.commands": _list_commands,
        "files.list": _list_files,
    }

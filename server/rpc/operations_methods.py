"""File preview, log and prompt RPC handlers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

from core.chat._run_permissions import require_ssh_prompt_access
from core.projects import (
    resolve_prompt_project,
    resolve_skill_scope,
    runtime_agent_body,
)
from core.prompts import ProjectPromptContext, PromptError, SystemPromptManager
from core.sessions import SessionAddress
from core.tools.on_demand import on_demand_tools
from core.utils.log_viewer import LogViewer
from core.utils.logging import get_logger
from core.utils.ssh_authority import require_ssh_work
from core.utils.tokens import estimate_json_tokens, estimate_tokens
from core.utils.workers import BoundedWorkerPool
from server.file_delivery import PREVIEW_URL_PREFIX
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_DOMAIN, RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.validation import (
    _draft_working_project,
    _optional_bool,
    _optional_positive_integer,
    _optional_string,
    _reject_unsupported,
    _required_agent_address,
    _required_block_slug,
    _required_string,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
_LOGGER = get_logger("server.rpc.prompts")
_PROMPT_RPC_WORKERS = BoundedWorkerPool(name="prompt-rpc", max_workers=1)


async def _open_file_preview(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, {"source"}, "file.preview_open")
    source = _required_string(params, "source")
    try:
        return cast(
            JsonObject,
            await state.file_delivery.workers_for(source).run(
                state.file_delivery.open_preview, source
            ),
        )
    except ValueError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc


async def _file_preview_revision(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, {"token"}, "file.preview_revision")
    token = _required_string(params, "token")
    try:
        revision = await state.file_delivery.workers_for(PREVIEW_URL_PREFIX + token).run(
            state.file_delivery.preview_revision, token
        )
        return {"revision": revision}
    except ValueError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc


async def _list_logs(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("log.list"), "log.list")
    return await _log_viewer(state).list_files()


async def _read_log(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("log.read"), "log read")

    file_name = _required_string(params, "file")
    before = _optional_positive_integer(params, "before")
    try:
        return await _log_viewer(state).read_file(file_name, before=before)
    except ValueError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except FileNotFoundError as exc:
        raise RpcError(RPC_ERROR_DOMAIN, str(exc)) from exc


def _list_prompts(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("prompt.list"), "prompt.list")
    try:
        manager = _prompt_manager(state)
        blocks = manager.list_blocks(params.get("scope"))
        scopes = manager.list_scopes()
    except PromptError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"blocks": blocks, "scopes": scopes}


def _update_prompt(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("prompt.update"), "prompt.update")
    block_id = _required_string(params, "id")
    content = params.get("content")
    if not isinstance(content, str):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.content must be a string")
    try:
        manager = _prompt_manager(state)
        before = _find_prompt_block(manager, block_id, params.get("scope"))
        result = manager.update_block(block_id, content, params.get("scope"))
    except PromptError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if before is None or before.get("text") != result.get("text"):
        _log_prompt_mutation("updated", block_id, params.get("scope"))
    return result


def _reset_prompt(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("prompt.reset"), "prompt.reset")
    block_id = _required_string(params, "id")
    try:
        manager = _prompt_manager(state)
        before = _find_prompt_block(manager, block_id, params.get("scope"))
        result = manager.reset_block(block_id, params.get("scope"))
    except PromptError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if before is not None and before.get("is_modified"):
        _log_prompt_mutation("reset", block_id, params.get("scope"))
    return result


def _set_prompt_layout(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("prompt.set_layout"), "prompt.set_layout")
    layout = params.get("layout")
    if not isinstance(layout, list):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.layout must be a list")
    try:
        manager = _prompt_manager(state)
        before = _prompt_layout_signature(manager, params.get("scope"))
        result = manager.set_layout(layout, params.get("scope"))
        after = _prompt_layout_signature(manager, params.get("scope"))
    except PromptError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if before != after:
        _log_prompt_mutation("layout_updated", None, params.get("scope"))
    return result


def _create_prompt_block(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("prompt.create_block"), "prompt.create_block")
    slug = _required_block_slug(params, "slug")
    content = params.get("content")
    if content is not None and not isinstance(content, str):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.content must be a string")
    position = _optional_layout_position(params)
    try:
        result = _prompt_manager(state).create_block(
            slug, content, params.get("scope"), position=position
        )
    except PromptError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    _log_prompt_mutation("created", result.get("id"), params.get("scope"))
    return result


def _remove_prompt_block(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("prompt.remove_block"), "prompt.remove_block")
    block_id = _required_string(params, "id")
    try:
        manager = _prompt_manager(state)
        existed = _find_prompt_block(manager, block_id, params.get("scope")) is not None
        result = manager.remove_block(block_id, params.get("scope"))
    except PromptError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if existed:
        _log_prompt_mutation("removed", block_id, params.get("scope"))
    return result


def _reset_prompt_layout(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("prompt.reset_layout"), "prompt.reset_layout")
    try:
        manager = _prompt_manager(state)
        before = _prompt_layout_signature(manager, params.get("scope"))
        result = manager.reset_layout(params.get("scope"))
        after = _prompt_layout_signature(manager, params.get("scope"))
    except PromptError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if before != after:
        _log_prompt_mutation("layout_reset", None, params.get("scope"))
    return result


def _find_prompt_block(
    manager: SystemPromptManager, block_id: str, scope: Any
) -> JsonObject | None:
    return next(
        (block for block in manager.list_blocks(scope) if block.get("id") == block_id), None
    )


def _prompt_layout_signature(
    manager: SystemPromptManager, scope: Any
) -> tuple[tuple[str, bool], ...]:
    return tuple(
        (str(block.get("id", "")), bool(block.get("enabled", False)))
        for block in manager.list_blocks(scope)
    )


def _log_prompt_mutation(operation: str, block_id: object, scope: Any) -> None:
    scope_name = "default"
    if isinstance(scope, dict) and scope.get("type") == "agent":
        scope_name = f"agent:{scope.get('agent_id', '')}"
    fields = [f"operation={operation}", f"scope={scope_name}"]
    if isinstance(block_id, str) and block_id:
        fields.append(f"block={block_id}")
    _LOGGER.info("Prompt mutated (%s)", " ".join(fields))


def _optional_layout_position(params: JsonObject) -> int | None:
    """Read an optional 0-based layout insertion index (``None`` = append).

    A custom block can be created at a position in the layout; the index is
    non-negative (0 inserts at the front) and the manager clamps it to the list
    length. Distinct from :func:`_optional_positive_integer`, which forbids 0.
    """
    value = params.get("position")
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.position must be a non-negative integer")
    return value


async def _preview_prompt(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params,
        rpc_request_fields("prompt.preview"),
        "prompt.preview",
    )
    include_tools = _optional_bool(params, "include_tools", default=False)
    include_blocks = _optional_bool(params, "include_blocks", default=False)
    blocks: list[JsonObject] | None = [] if include_blocks else None
    scope = params.get("scope")
    try:
        # An Agent scope reads its Agent, so validation runs off the Event Loop.
        prompt_scope = (
            await _PROMPT_RPC_WORKERS.run(_prompt_manager(state).validate_scope, scope)
            if scope is not None
            else None
        )
    except PromptError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc

    # An Agent prompt scope is identity-only: its ``agent_id`` names a store agent
    # with custom prompts enabled, never a project/config agent (those have no
    # Agent scope), so that path forces ``project_id`` to ``None``. Otherwise the
    # ``agent_id`` param is an ``agent@project`` address — a bare value stays
    # identity (unchanged), a qualified one previews that project's config agent
    # so the Working Project block and imported body render like a real run.
    if prompt_scope is not None and prompt_scope.type == "agent":
        agent_id = cast(str, prompt_scope.agent_id)
        project_id: str | None = None
    else:
        agent_id, project_id = _required_agent_address(params, "agent_id")
    # The preview renders the Project the Run would work in: an existing
    # Session's (``session_id``, which also applies its Agent overrides), else a
    # draft's new Session's (``working_project_id``; left out, the Agent's
    # default Project; null, its Workspace).
    session_id = _optional_string(params, "session_id")
    requested_project = _draft_working_project(params, project_id, session_id)

    def resolve_preview_agent() -> tuple[Any, Any | None, Any | None]:
        resolver = state.runtime.agent_resolver
        resolved_agent = resolver.resolve_agent(project_id, agent_id, session_id=session_id)
        working_project_id = resolver.resolve_working_project(
            project_id, resolved_agent, session_id=session_id, requested=requested_project
        )
        address = SessionAddress(project_id, agent_id, session_id) if session_id else None

        def check_ssh() -> None:
            ceiling = resolver.session_overrides(address).ceiling() if address else None
            require_ssh_prompt_access(resolved_agent, ceiling)

        project = resolve_prompt_project(
            state.runtime.projects, working_project_id, check_ssh=check_ssh
        )
        ssh_directory = project.ssh_directory if project is not None else None
        if project is None and address is not None:
            ssh_directory = resolver.session_ssh_directory(address)
            if ssh_directory:
                require_ssh_work(ssh_directory)
                check_ssh()
        return resolved_agent, project, ssh_directory

    try:
        agent, prompt_project, ssh_directory = await _PROMPT_RPC_WORKERS.run(resolve_preview_agent)
        project_context = (
            ProjectPromptContext.from_project(
                prompt_project.project_id,
                prompt_project.display_name,
                await _PROMPT_RPC_WORKERS.run(prompt_project.repository_root),
                prompt_project.auto_load,
                ssh_directory=ssh_directory,
                memory_workspace=await _PROMPT_RPC_WORKERS.run(
                    state.runtime.projects.memory_workspace, prompt_project.project_id
                ),
                memory_enabled=prompt_project.memory_enabled,
            )
            if prompt_project is not None
            else None
        )
        # Skill scope mirrors the chat loop through the shared policy: an identity
        # preview working in a Project sees its skills like the run would, and the
        # private-skill layer applies to identity previews only (a project-qualified
        # preview renders a config agent, whose slug must not resolve a same-named
        # identity agent's private home).
        skill_project_id, identity_agent_id = resolve_skill_scope(project_id, prompt_project, agent)

        prompt_manager = state.runtime.system_prompts
        working_project_context = (
            await prompt_manager.render_working_project_context_async(agent, project_context)
            if project_id is None and prompt_project is not None and project_context is not None
            else None
        )
        skill_registry = await _PROMPT_RPC_WORKERS.run(
            state.runtime.skills_for,
            skill_project_id,
            identity_agent_id,
        )
        # The provider tool-definition array occupies model context alongside the
        # prompt text but is not part of it — report it separately so the preview
        # reflects the request's real prompt-side footprint. An On-demand Tool is
        # not in that array (the prompt text lists it), so only listed Tools count.
        tool_definitions, model_direct_inputs = await state.chat_loop.preview_prompt_inputs(
            agent, ssh_directory=ssh_directory
        )
        text = await prompt_manager.build_system_prompt_async(
            agent,
            scope=prompt_scope,
            block_details=blocks,
            agent_body=runtime_agent_body(agent),
            project_context=project_context,
            working_project_context=working_project_context,
            ssh_directory=ssh_directory,
            agent_project_id=project_id,
            skill_registry=skill_registry,
            effective_tool_definitions=tool_definitions if ssh_directory else None,
            model_direct_inputs=model_direct_inputs,
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    left_out = on_demand_tools(agent, (str(d["name"]) for d in tool_definitions))
    listed = [definition for definition in tool_definitions if definition["name"] not in left_out]

    def estimate_preview() -> tuple[int, bool, int, list[JsonObject]]:
        # Corrected like every Context estimate: local count times the learned
        # input estimate factor of the Agent's Model.
        factor = (
            state.runtime.usage_recorder.input_estimate_factor(agent.model) if agent.model else 1.0
        )

        def corrected(count: int) -> int:
            return round(count * factor)

        token_count, estimated = estimate_tokens(text)
        tool_tokens = estimate_json_tokens(listed)[0] if listed else 0
        tools = (
            [
                {
                    "definition": definition,
                    "tokens": corrected(estimate_json_tokens(definition)[0]),
                    **({"on_demand": True} if definition["name"] in left_out else {}),
                }
                for definition in tool_definitions
            ]
            if include_tools
            else []
        )
        return corrected(token_count), estimated, corrected(tool_tokens), tools

    token_count, estimated, tool_tokens, tools = await _PROMPT_RPC_WORKERS.run(estimate_preview)
    result: JsonObject = {
        "text": text,
        "tokens": token_count,
        "tool_tokens": tool_tokens,
        "tool_count": len(listed),
        "estimated": estimated,
    }
    if include_tools:
        result["tools"] = tools
    if blocks is not None:
        result["blocks"] = blocks
    return result


def _log_viewer(state: Any) -> LogViewer:
    return cast(LogViewer, state.log_viewer)


def _prompt_manager(state: Any) -> SystemPromptManager:
    """Return the runtime's live block-edit/assembly facade.

    The single prompt-edit facade is the ``SystemPromptManager`` on the runtime —
    the same instance that assembles prompts, so block listing/editing and the
    preview share one definition collection, block store, and default layout.
    """
    return cast(SystemPromptManager, state.runtime.system_prompts)


def _offload_prompt_rpc(handler: Callable[[Any, JsonObject], JsonObject]) -> RpcMethodHandler:
    """Keep each block-edit read/write/projection together in the named pool."""

    async def run(state: Any, params: JsonObject) -> JsonObject:
        return await _PROMPT_RPC_WORKERS.run(handler, state, params)

    return run


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return file preview, log and prompt RPC handlers."""

    return {
        "file.preview_open": _open_file_preview,
        "file.preview_revision": _file_preview_revision,
        "log.list": _list_logs,
        "log.read": _read_log,
        "prompt.list": _offload_prompt_rpc(_list_prompts),
        "prompt.update": _offload_prompt_rpc(_update_prompt),
        "prompt.reset": _offload_prompt_rpc(_reset_prompt),
        "prompt.set_layout": _offload_prompt_rpc(_set_prompt_layout),
        "prompt.create_block": _offload_prompt_rpc(_create_prompt_block),
        "prompt.remove_block": _offload_prompt_rpc(_remove_prompt_block),
        "prompt.reset_layout": _offload_prompt_rpc(_reset_prompt_layout),
        "prompt.preview": _preview_prompt,
    }

"""Page registration checks and projections of owner-bound Sessions and Runs."""

from __future__ import annotations

from typing import Any

from core.chat import latest_session_context_usage
from core.extensions import ExtensionRegistrationIdentity
from core.extensions.operations import ExtensionOperationError
from core.runs import Run, RunAdmissionBlockedError
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool
from server.rpc._extension_catalog import (
    _SETTINGS_WORKERS,
    PAGE_CATALOG_WORKERS,
)
from server.rpc._session_execution import is_ssh_operator as is_operator
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.payloads import (
    history_message,
    projected_file_urls,
    windowed_history_message,
)
from server.rpc.validation import (
    _reject_unsupported,
    _required_string,
)

JsonObject = dict[str, Any]
_LOGGER = get_logger("server.rpc.extensions")
# Projects an already-read temporary Session History snapshot (CPU and file
# capability checks); the Session read itself runs on the Session database's pool.
_HISTORY_WORKERS = BoundedWorkerPool(name="extension-history", max_workers=2)


async def _extension_pages(state: Any, params: JsonObject) -> JsonObject:
    """Project current Extension pages without disclosing local asset paths."""
    _reject_unsupported(params, set(), "extensions.pages")
    registry = state.runtime.extensions
    if registry is None:
        return {"pages": []}
    try:
        pages = await PAGE_CATALOG_WORKERS.for_owner(id(registry)).run(
            _page_projection, registry, state.file_delivery
        )
        return {"pages": pages}
    except (OSError, ValueError) as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error


async def _extension_page_run(state: Any, params: JsonObject) -> JsonObject:
    """Open a parent-owned SSE capability for one live, owner-scoped Run."""
    _reject_unsupported(
        params,
        {"name", "page", "group_id", "run_id", "after_sequence", "timeline", "child_limit"},
        "extensions.page_run",
    )
    name = _required_string(params, "name")
    group_id = _required_string(params, "group_id")
    run_id = _required_string(params, "run_id")
    timeline = params.get("timeline", False)
    if not isinstance(timeline, bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "extensions.page_run timeline must be a boolean")
    child_limit = _child_limit(params, "child_limit", "extensions.page_run child_limit")
    if child_limit and not timeline:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "extensions.page_run child_limit requires timeline"
        )
    after_sequence = params.get("after_sequence", 0)
    if (
        not isinstance(after_sequence, int)
        or isinstance(after_sequence, bool)
        or after_sequence < 0
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "extensions.page_run after_sequence must be a non-negative integer",
        )
    registry = state.runtime.extensions
    if registry is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Extension page is unavailable; refresh the page")
    try:
        _validate_page_context(state.runtime, registry, name, params.get("page"))
        page = params["page"]
        identity = ExtensionRegistrationIdentity(name, page["epoch"])
        host = registry.host_for(identity)
        temporary_agents = host.temporary_agents
        if temporary_agents is None:
            raise ValueError("Extension page is unavailable; refresh the page")
        inspection = await temporary_agents.owned_run(group_id, run_id)
        if inspection.run is None:
            return {"stream": None}
        # The durable inspection stays valid while the same registration and page own it.
        _validate_page_context(state.runtime, registry, name, page)
        if registry.host_for(identity).temporary_agents is None:
            raise ValueError("Extension page is unavailable; refresh the page")
        # Read the live replay watermark after the ownership was re-verified.
        return {
            "replay_through_sequence": inspection.run.last_sequence,
            "participant_id": inspection.record.owner.participant_id,
            "stream": state.file_delivery.open_extension_run(
                extension=name,
                page=page["id"],
                epoch=page["epoch"],
                group_id=group_id,
                run_id=run_id,
                after_sequence=after_sequence,
                timeline=timeline,
                child_limit=child_limit,
            ),
        }
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


async def _extension_page_cancel_tool(state: Any, params: JsonObject) -> JsonObject:
    """Cancel one Tool Call through the page's existing owned-Run boundary."""
    _reject_unsupported(
        params,
        {"name", "page", "group_id", "run_id", "tool_call_id"},
        "extensions.page_cancel_tool",
    )
    name = _required_string(params, "name")
    group_id = _required_string(params, "group_id")
    run_id = _required_string(params, "run_id")
    tool_call_id = _required_string(params, "tool_call_id")
    registry = state.runtime.extensions
    if registry is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Extension page is unavailable; refresh the page")
    try:
        _validate_page_context(state.runtime, registry, name, params.get("page"))
        identity = ExtensionRegistrationIdentity(name, params["page"]["epoch"])
        temporary_agents = registry.host_for(identity).temporary_agents
        if temporary_agents is None:
            raise ValueError("Extension page is unavailable; refresh the page")
        inspection = await temporary_agents.owned_run(group_id, run_id)
        if state.runtime.extensions is not registry or not registry.is_registration_current(
            identity
        ):
            raise ValueError("Extension page is unavailable; refresh the page")
        if inspection.run is None or not inspection.run.cancel_tool_call(tool_call_id):
            raise ValueError("Tool Call is no longer active; refresh the Session")
        return {"ok": True}
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


async def _extension_page_session(state: Any, params: JsonObject) -> JsonObject:
    """Resolve the Session to display in a host-rendered participant view."""
    _reject_unsupported(
        params,
        {"name", "page", "group_id", "participant_id", "generation_id", "interaction"},
        "extensions.page_session",
    )
    if "interaction" in params and not isinstance(params["interaction"], bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "interaction must be a boolean")
    if "generation_id" in params:
        _required_string(params, "generation_id")
    return await _resolve_page_session(state, params, draft=False)


async def _extension_page_session_draft(state: Any, params: JsonObject) -> JsonObject:
    """Resolve an opaque host-composer draft on first send. Chat owns the message."""
    _reject_unsupported(
        params,
        {"name", "page", "target", "draft_key", "request_id"},
        "extensions.page_session_draft",
    )
    if not is_operator():
        raise RpcError("access_denied", "Only the user can start an Extension chat.")
    for key, limit in (("target", 1024), ("draft_key", 256), ("request_id", 128)):
        value = _required_string(params, key)
        if not value.strip() or len(value) > limit or not value.isprintable():
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"{key} must be a bounded printable id")
    return await _resolve_page_session(state, params, draft=True)


async def _resolve_page_session(state: Any, params: JsonObject, *, draft: bool) -> JsonObject:
    name = _required_string(params, "name")
    registry = state.runtime.extensions
    requested = draft or params.get("interaction", False)
    operator = is_operator()
    try:
        _validate_page_context(state.runtime, registry, name, params.get("page"))
        page = params["page"]
        identity = ExtensionRegistrationIdentity(name, page["epoch"])
        target = params
        if draft:
            target = await registry.resolve_session_draft(
                identity, page["id"], params["target"], params["draft_key"], params["request_id"]
            )
            _validate_page_context(state.runtime, registry, name, page)
        group_id = _required_string(target, "group_id")
        participant_id = _required_string(target, "participant_id")
        sessions = state.runtime.chat_sessions
        binding = await sessions.run_async(
            sessions.temporary_binding_by_participant,
            owner_name=name,
            group_id=group_id,
            participant_id=participant_id,
        )
        _validate_page_context(state.runtime, registry, name, page)
        if binding is None:
            raise ValueError("This participant has no Session in this Extension.")
        if "generation_id" in target and target["generation_id"] != binding.generation_id:
            raise RpcError("session_replaced", "This Session has been replaced. Refresh the page.")
        address = binding.address
        result = {
            "agent_id": address.agent_id,
            "project_id": address.project_id,
            "session_id": address.session_id,
        }
        if not draft and "interaction" not in params and "generation_id" not in params:
            return result
        writable = False
        if requested and operator:
            groups = registry.host_for(identity).temporary_agents
            if groups is not None:
                try:
                    await groups.chat_owner(binding)
                except RunAdmissionBlockedError:
                    pass  # The old conversation is still readable.
                else:
                    writable = True
                _validate_page_context(state.runtime, registry, name, page)
        return {
            **(target if draft else {}),
            **result,
            "group_id": group_id,
            "participant_id": participant_id,
            "generation_id": binding.generation_id,
            "writable": writable,
        }
    except ExtensionOperationError as error:
        raise RpcError(error.code, str(error)) from error
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


async def _extension_page_open_specialist(state: Any, params: JsonObject) -> JsonObject:
    """Open or recover one page request's operator Session under its declared task profile."""
    from core.settings.agent_defaults import AgentDefaults
    from server.rpc.session_methods import app_chat_model

    _reject_unsupported(
        params, {"name", "page", "profile", "request_id"}, "extensions.page_open_specialist"
    )
    name = _required_string(params, "name")
    profile_id = _required_string(params, "profile")
    request_id = _required_string(params, "request_id")
    if len(request_id) > 128 or not request_id.isascii() or not request_id.isprintable():
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "request_id must be a bounded printable id")
    runtime = state.runtime
    registry = runtime.extensions
    group = f"app-chat:{request_id}"
    try:
        _validate_page_context(runtime, registry, name, params.get("page"))
        identity = ExtensionRegistrationIdentity(name, params["page"]["epoch"])
        profile = registry.current_app_chat_profile(identity, profile_id)
        if profile is None:
            raise ValueError("This Extension does not declare the requested app chat profile")
        if unavailable := profile.unavailable_tool(name, runtime.tools):
            raise ValueError(f"App chat Tool '{unavailable}' is unavailable to this profile")
        host = registry.host_for(identity)
        sessions = runtime.chat_sessions
        binding = await sessions.run_async(
            sessions.temporary_binding_by_participant,
            owner_name=name,
            group_id=group,
            participant_id="operator",
        )
        if binding is None:
            defaults = await _SETTINGS_WORKERS.run(runtime.storage.load_defaults)
            agent_defaults = AgentDefaults.from_dict(defaults.get("agent"))
            model = await app_chat_model(runtime, profile.model or agent_defaults.model)
            config = profile.configuration(model, agent_defaults, host.state_dir)
            await _SETTINGS_WORKERS.run(
                runtime.agent_resolver.require_chat_model_configured, config.model
            )
            _validate_page_context(runtime, registry, name, params["page"])
            binding = await host.temporary_agents.create(group, "operator", config)
        _validate_page_context(runtime, registry, name, params["page"])
        if (
            binding.config.get("app_chat_profile") != profile.id
            or registry.session_capability(binding, runtime.tools) is None
        ):
            raise ValueError(
                "This chat has a different or unavailable profile. Open a new conversation."
            )
        return {
            "agent_id": binding.address.agent_id,
            "session_id": binding.address.session_id,
            "project_id": binding.address.project_id,
            "generation_id": binding.generation_id,
        }
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


async def _extension_page_history(state: Any, params: JsonObject) -> JsonObject:
    """Project one owner-bound temporary Session history for a registered page."""
    from server.timeline import capture_run_timeline

    _reject_unsupported(
        params,
        {"name", "page", "group_id", "participant_id", "query"},
        "extensions.page_history",
    )
    name = _required_string(params, "name")
    group_id = _required_string(params, "group_id")
    participant_id = _required_string(params, "participant_id")
    query = params.get("query", {})
    if not isinstance(query, dict):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "extensions.page_history query must be an object")
    # `child_limit` bounds the delivered steps of each Run, as in `chat.timeline`;
    # the page still reads complete Runs, so it is not part of the History query.
    child_limit = _child_limit(query, "child_limit", "extensions.page_history query.child_limit")
    query = {key: value for key, value in query.items() if key != "child_limit"}
    registry = state.runtime.extensions
    if registry is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Extension page is unavailable; refresh the page")
    try:
        _validate_page_context(state.runtime, registry, name, params.get("page"))
        page = params["page"]
        identity = ExtensionRegistrationIdentity(name, page["epoch"])
        host = registry.host_for(identity)
        temporary_agents = host.temporary_agents
        if temporary_agents is None:
            raise ValueError("Extension page is unavailable; refresh the page")

        def active_candidates() -> dict[str, Run]:
            if query.get("before"):
                return {}
            return {
                run.id: run
                for run in state.chat_runs.active_runs()
                if (owner := run.execution_owner) is not None
                and (owner.extension, owner.group_id, owner.participant_id)
                == (name, group_id, participant_id)
            }

        while True:
            candidates = active_candidates()
            snapshot = await temporary_agents.inspect(group_id, participant_id, query)
            if active_candidates() == candidates:
                break
        # Only a Run in this canonical participant's History may replace its
        # visible segment; descendants can share an execution owner.
        active_run = next(
            (
                run
                for record in snapshot.runs
                if (run := candidates.get(record["run_id"])) is not None
                and run.execution_owner is not None
                and run.execution_owner.generation_id == snapshot.generation_id
            ),
            None,
        )
        active_snapshot = capture_run_timeline(active_run) if active_run is not None else None
        projection = await _HISTORY_WORKERS.run(
            _temporary_history_projection,
            snapshot,
            state.file_delivery,
            active_snapshot,
            child_limit,
            newest=query.get("before") is None,
        )
        _validate_page_context(state.runtime, registry, name, page)
        return projection
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


async def _extension_page_timeline_children(state: Any, params: JsonObject) -> JsonObject:
    """Read the steps before a history gap of one participant's owned Run."""
    from server.timeline import timeline_children

    _reject_unsupported(
        params,
        {
            "name",
            "page",
            "group_id",
            "participant_id",
            "run_id",
            "before",
            "history_generation",
            "limit",
        },
        "extensions.page_timeline_children",
    )
    name = _required_string(params, "name")
    group_id = _required_string(params, "group_id")
    participant_id = _required_string(params, "participant_id")
    run_id = _required_string(params, "run_id")
    before = _required_string(params, "before")
    generation = _required_string(params, "history_generation")
    limit = _child_limit(params, "limit", "extensions.page_timeline_children limit") or 100
    registry = state.runtime.extensions
    if registry is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Extension page is unavailable; refresh the page")
    try:
        _validate_page_context(state.runtime, registry, name, params.get("page"))
        page = params["page"]
        identity = ExtensionRegistrationIdentity(name, page["epoch"])
        temporary_agents = registry.host_for(identity).temporary_agents
        if temporary_agents is None:
            raise ValueError("Extension page is unavailable; refresh the page")
        # Ownership names the participant's Session; the read stays inside it.
        record = (await temporary_agents.owned_run(group_id, run_id)).record
        if record.owner.participant_id != participant_id:
            raise ValueError("The history position is unavailable; reload the conversation.")
        result = await timeline_children(
            state, record.address, run_id, before, limit, generation, include_file_urls=True
        )
        _validate_page_context(state.runtime, registry, name, page)
        return result
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


async def _extension_page_tool_call(state: Any, params: JsonObject) -> JsonObject:
    """Read the complete arguments and result of one Tool row of a participant's Run."""
    from server.timeline import timeline_tool_call

    _reject_unsupported(
        params,
        {
            "name",
            "page",
            "group_id",
            "participant_id",
            "run_id",
            "tool_id",
            "history_generation",
        },
        "extensions.page_tool_call",
    )
    name = _required_string(params, "name")
    group_id = _required_string(params, "group_id")
    participant_id = _required_string(params, "participant_id")
    run_id = _required_string(params, "run_id")
    tool_id = _required_string(params, "tool_id")
    generation = _required_string(params, "history_generation")
    registry = state.runtime.extensions
    if registry is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Extension page is unavailable; refresh the page")
    try:
        _validate_page_context(state.runtime, registry, name, params.get("page"))
        page = params["page"]
        identity = ExtensionRegistrationIdentity(name, page["epoch"])
        temporary_agents = registry.host_for(identity).temporary_agents
        if temporary_agents is None:
            raise ValueError("Extension page is unavailable; refresh the page")
        # Ownership names the participant's Session; the read stays inside it.
        record = (await temporary_agents.owned_run(group_id, run_id)).record
        if record.owner.participant_id != participant_id:
            raise ValueError("The history position is unavailable; reload the conversation.")
        result = await timeline_tool_call(
            state, record.address, run_id, tool_id, generation, include_file_urls=True
        )
        _validate_page_context(state.runtime, registry, name, page)
        return result
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error


def _child_limit(params: JsonObject, key: str, label: str) -> int:
    """A number of Run steps from 1 to 200 under ``key``, or 0 when absent."""
    value = params.get(key)
    if value is None:
        return 0
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 200:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"{label} must be an integer from 1 to 200")
    return value


def _temporary_history_projection(
    snapshot: Any,
    delivery: Any,
    active_snapshot: JsonObject | None = None,
    child_limit: int = 0,
    *,
    newest: bool,
) -> JsonObject:
    """Use the ordinary client projection while withholding internal Session records."""
    from server.timeline import project_timeline_history

    project_record = windowed_history_message if child_limit else history_message
    messages = [
        {
            **record,
            "history_sequence": snapshot.page.record_sequences[index],
            "history_run_id": snapshot.page.record_run_ids[index],
        }
        for index, message in enumerate(snapshot.page.messages)
        if (record := project_record(message, file_delivery=delivery)) is not None
    ]
    response: JsonObject = {
        "messages": messages,
        "has_more": snapshot.page.has_more,
        "runs": list(snapshot.runs),
        "history_generation": snapshot.generation_id,
        "next_after": snapshot.after_cursor,
        "incremental": snapshot.incremental,
        "has_newer": snapshot.has_newer,
        "session_usage": snapshot.session_usage,
        "run_usage": snapshot.run_usage,
        "context_usage": latest_session_context_usage(list(snapshot.context_messages)),
    }
    if snapshot.page.before_cursor is not None:
        response["next_before"] = snapshot.page.before_cursor
    if active_snapshot is not None:
        response["active_run"] = {
            "run_id": active_snapshot["run_id"],
            "status": active_snapshot["state"]["status"],
            "started_at": active_snapshot["state"]["started_at"],
        }
    projection = project_timeline_history(
        response,
        active_snapshot,
        child_limit or None,
        context_messages=snapshot.context_messages if newest else (),
        file_delivery=delivery,
    )
    # Grant only the files of what the page receives; steps outside a Run's
    # window are granted with the page that loads them.
    projection["file_urls"] = projected_file_urls(
        {"messages": projection["messages"], "items": projection["items"]}, delivery
    )
    return projection


def _validate_page_context(runtime: Any, registry: Any, name: str, page: Any) -> None:
    """Require a page the installed registry's current registration declared.

    Reads only registry memory, so a check and the code after it see the same
    registration without an intervening await.
    """
    if not isinstance(page, dict):
        raise ValueError("page must be an object")
    page_id = page.get("id")
    epoch = page.get("epoch")
    if not isinstance(page_id, str) or not isinstance(epoch, str):
        raise ValueError("page requires id and epoch strings")
    identity = ExtensionRegistrationIdentity(name, epoch)
    if (
        registry is None
        or runtime.extensions is not registry
        or registry.current_page(identity, page_id) is None
    ):
        raise ValueError("Extension page is unavailable; refresh the page")


def _page_projection(registry: Any, delivery: Any) -> list[JsonObject]:
    """Read local page assets and mint capability URLs off the Event Loop."""
    pages = []
    for identity, declaration, entry in registry.page_declarations():
        try:
            page = delivery.open_extension_page(
                extension=identity.name,
                page=declaration.page_id,
                epoch=identity.epoch,
                entry=entry,
            )
        except (ValueError, OSError) as exc:
            # The file can change between the registry scan and URL creation.
            _LOGGER.debug(
                "Skipping unavailable Extension page (extension=%s page=%s): %s",
                identity.name,
                declaration.page_id,
                exc,
            )
            continue
        pages.append(
            {
                "extension": identity.name,
                "page": declaration.page_id,
                "title": declaration.title,
                "icon": declaration.icon,
                "route": f"extension:{identity.name}:{declaration.page_id}",
                "entry_url": page["url"],
                "epoch": identity.epoch,
                "badge": registry.page_badge(identity, declaration.page_id),
                "navigation": declaration.navigation,
                "services": list(declaration.services),
            }
        )
    return pages

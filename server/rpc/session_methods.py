"""Session methods.

Blocking work that reads or writes Sessions, including Agent store reads that
verify an Identity Agent's current-Session pointer, runs on the Session
database's worker pool (``ChatSessionManager.run_async``). Standalone Agent
resolution uses the resolver's own async API.
"""

from __future__ import annotations

from typing import Any, cast

from core.archive import ArchiveSubjectInUseError
from core.channels import ChannelConfigError
from core.compaction import COMPACTION_POLICY_META_KEY, effective_compaction_policy
from core.projects import (
    AGENT_OVERRIDE_FIELDS,
    format_agent_address,
)
from core.runs import RunAdmissionBlockedError
from core.sessions import SessionAddress
from core.sessions.errors import SessionNotFoundError
from core.settings import validate_thinking_effort
from core.subagents.links import descendants
from core.tools.update_plan import PLAN_META_KEY
from core.utils.errors import StorageError
from core.utils.logging import get_logger
from server.events import (
    RESOURCE_KIND_AGENTS,
    RESOURCE_KIND_PROJECTS,
)
from server.rpc._session_creation import (
    _create_app_chat,
    _create_session,
    _create_side_chat,
    _fork_session,
    app_chat_model,
)
from server.rpc._session_execution import (
    describe_session_execution,
    require_user_managed_session,
    set_session_execution,
)
from server.rpc._session_lists import (
    SESSION_LIST_DEFAULT_LIMIT,
    SESSION_LIST_MAX_AGENT_BATCH,
    SESSION_LIST_MAX_LIMIT,
    SESSION_PROJECT_GROUP_DEFAULT_LIMIT,
    SESSION_PROJECT_GROUP_MAX_LIMIT,
    _list_session_project_groups,
    _list_sessions,
)
from server.rpc._session_notifications import (
    _list_session_activity,
    _mark_session_read,
    _notification_status,
    _set_notification_policy,
)
from server.rpc._session_reads import show_session
from server.rpc.agent_refs import _agent_reference_lock, _guard_agent_lifecycle
from server.rpc.archive_methods import not_purged, purge_permanently
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_SESSION_BUSY,
    RPC_ERROR_SESSION_IN_USE,
    RpcError,
)
from server.rpc.event_bridge import (
    publish_archived_sessions,
    publish_resource_changed,
    publish_session_changed,
)
from server.rpc.validation import (
    _optional_agent_overrides,
    _optional_bool,
    _optional_string,
    _reject_unsupported,
    _required_session_address,
    _required_string,
    rpc_request_fields,
)

__all__ = [
    "SESSION_LIST_DEFAULT_LIMIT",
    "SESSION_LIST_MAX_AGENT_BATCH",
    "SESSION_LIST_MAX_LIMIT",
    "SESSION_PROJECT_GROUP_DEFAULT_LIMIT",
    "SESSION_PROJECT_GROUP_MAX_LIMIT",
    "app_chat_model",
    "method_handlers",
]

JsonObject = dict[str, Any]

_LOGGER = get_logger("server.rpc.agents")


@_guard_agent_lifecycle
async def _set_session_agent_overrides(state: Any, params: JsonObject) -> JsonObject:
    """Set or clear some of one Session's Agent overrides; other fields keep their value."""
    _reject_unsupported(
        params,
        rpc_request_fields("session.set_agent_overrides"),
        "session.set_agent_overrides",
    )
    address = _required_session_address(params)
    changes = _optional_agent_overrides(params, allow_clear=True)
    if not changes:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.agent_overrides must name at least one of: " + ", ".join(AGENT_OVERRIDE_FIELDS),
        )
    remember = _optional_bool(params, "remember", default=False)
    expected = {
        name: _optional_string(params, f"expected_{name}")
        for name in ("model", "thinking_effort")
        if f"expected_{name}" in params
    }
    if "thinking_effort" in expected:
        try:
            validate_thinking_effort(
                expected["thinking_effort"],
                label="params.expected_thinking_effort",
                allow_none=True,
            )
        except ValueError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    expected_generation_id = (
        _required_string(params, "expected_generation_id")
        if "expected_generation_id" in params
        else None
    )
    if remember and expected:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "expected_model and expected_thinking_effort require a Session-only change.",
        )
    await require_user_managed_session(state, address)
    try:
        if remember:
            overrides = await state.runtime.chat_sessions.run_async(
                state.runtime.agent_resolver.remember_session_settings,
                address,
                changes,
                expected_generation_id=expected_generation_id,
            )
        else:
            overrides = await state.runtime.agent_resolver.update_session_overrides_async(
                address,
                changes,
                expected=expected,
                expected_generation_id=expected_generation_id,
            )
        effective = await state.runtime.chat_sessions.run_async(
            state.runtime.agent_resolver.effective_config,
            address.project_id,
            address.agent_id,
            session_id=address.session_id,
        )
    except Exception as exc:
        if expected_generation_id is not None and isinstance(exc, SessionNotFoundError):
            raise RpcError(
                "session_not_found", "The selected Session is no longer available."
            ) from exc
        raise _map_expected_error(exc) from exc
    publish_session_changed(state, address)
    if remember:
        publish_resource_changed(
            state, RESOURCE_KIND_PROJECTS if address.project_id else RESOURCE_KIND_AGENTS
        )
    _LOGGER.info(
        "Session agent overrides updated (agent=%s session=%s fields=%s)",
        format_agent_address(address.agent_id, address.project_id),
        address.session_id,
        ",".join(sorted(changes)),
    )
    return {
        "agent_id": format_agent_address(address.agent_id, address.project_id),
        "session_id": address.session_id,
        "agent_overrides": overrides.as_dict(),
        "effective": {name: effective[name] for name in AGENT_OVERRIDE_FIELDS if name in effective},
    }


@_guard_agent_lifecycle
async def _set_session_fast_mode(state: Any, params: JsonObject) -> JsonObject:
    """Persist the speed preference for this Session's next Chat request."""
    _reject_unsupported(
        params, rpc_request_fields("session.set_fast_mode"), "session.set_fast_mode"
    )
    address = _required_session_address(params)
    enabled = params.get("enabled")
    if not isinstance(enabled, bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.enabled must be true or false")
    sessions = state.runtime.chat_sessions
    await require_user_managed_session(state, address)
    try:
        previous, updated = await sessions.run_async(
            sessions.mutate_metadata_with_previous,
            address,
            lambda metadata: metadata.update({"fast_mode": enabled}),
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if previous.get("fast_mode", False) != updated["fast_mode"]:
        _LOGGER.info(
            "Session speed preference updated (agent=%s session=%s)",
            format_agent_address(address.agent_id, address.project_id),
            address.session_id,
        )
        publish_session_changed(state, address)
    return {"fast_mode": enabled}


async def _delete_session(state: Any, params: JsonObject) -> JsonObject:
    """Archive one session and report where the viewing accessor should land.

    Decisions baked in: the session moves into an archive entry, not hard-deleted
    (#1, recoverable), unless ``permanent`` purges that entry right after the
    archive; deletion is refused while a run is active or queued on it
    (#4) and while a Bootstrap job or Cron job pins it; the
    response carries ``next_session_id`` for #2 navigation; and the removed
    session is dropped from the active recall index immediately (#6). Channel-
    bound and sub-agent sessions need no special handling — a channel session
    simply resumes empty on the next inbound message, and an active sub-agent
    child is already covered by the per-session busy guard.
    """
    _reject_unsupported(params, rpc_request_fields("session.delete"), "session.delete")

    address = _required_session_address(params)
    permanent = _optional_bool(params, "permanent", default=False)
    try:
        # Validate the owner, but archiving a conversation needs no runnable Model.
        await state.runtime.agent_resolver.resolve_agent_async(
            address.project_id, address.agent_id, require_model=False
        )
        try:
            async with _agent_reference_lock(state):
                outcome = await state.runtime.archive.archive_session(address)
        except ArchiveSubjectInUseError as exc:
            raise RpcError(
                RPC_ERROR_SESSION_IN_USE,
                f"cannot delete Session referenced by {', '.join(exc.references)}",
                data={"references": [dict(reference) for reference in exc.details]},
            ) from exc
        except RunAdmissionBlockedError as exc:
            raise RpcError(
                RPC_ERROR_SESSION_BUSY,
                "This Session or one of its Reflection Sessions has an active or queued Run. "
                "Wait until it finishes or stop it, then try again.",
            ) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    # Same emit point as session.create/rename: other windows on this agent
    # refresh their list (and the current marking), scoped to the agent. The
    # scope names each archived Session and its landing so windows still
    # displaying or holding it release it and follow, like the deleting window.
    owner = (address.project_id, address.agent_id)
    landings = await publish_archived_sessions(
        state,
        outcome.addresses,
        landings={owner: outcome.next_session_id} if address.project_id is None else None,
    )
    # Re-aiming the identity current pointer is an agent-config change, so refresh
    # agent state in other windows (the current marking + return-to-current path).
    if outcome.was_current:
        publish_resource_changed(state, RESOURCE_KIND_AGENTS)
    # The purge runs after the reference lock is released; it needs none.
    purge = (
        await purge_permanently(state, outcome.entry_id)
        if permanent
        else {"archive_entry_id": outcome.entry_id, **not_purged()}
    )
    return {
        "agent_id": address.agent_id,
        "session_id": address.session_id,
        "next_session_id": landings.get(owner),
        **purge,
    }


async def _get_session(state: Any, params: JsonObject) -> JsonObject:
    """Return one live Session's list summary by exact address, or ``None``.

    A point read for callers that need one Session's titles and provenance
    (such as its Parent Session link) without paging the Agent's Session list.
    The row matches a ``session.list`` row except that Compaction Policy and
    active-Run fields are not resolved.
    """
    _reject_unsupported(params, rpc_request_fields("session.get"), "session.get")
    address = _required_session_address(params)
    try:
        chat_sessions = state.runtime.chat_sessions

        def read() -> JsonObject | None:
            summary = chat_sessions.summary(address, metadata_keys=("execution", PLAN_META_KEY))
            if summary is None:
                return None
            summary["execution"] = describe_session_execution(state, summary)
            return cast(JsonObject, summary)

        summary = await chat_sessions.run_async(read)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if summary is None:
        return {"session": None}
    session = dict(summary)
    session.pop("agent_id", None)
    session.pop("project_id", None)
    session.pop(COMPACTION_POLICY_META_KEY, None)
    session["agent_address"] = format_agent_address(address.agent_id, address.project_id)
    return {"session": session}


async def _session_change_stats(state: Any, params: JsonObject) -> JsonObject:
    """Return a live Session's change totals and optional per-file counts.

    ``change_stats`` is null when the Session changed no file. Otherwise
    ``include_files: false`` returns ``listed_files`` in place of ``file_stats``.
    An incomplete file page supplies ``next_cursor`` beside ``change_stats``.
    With ``include_subagents``, the Runs of its Sub-Agents at every depth count
    as its own and ``subagents`` names how many Sub-Agent Sessions were merged.
    """
    _reject_unsupported(params, rpc_request_fields("session.change_stats"), "session.change_stats")
    address = _required_session_address(params)
    include_subagents = _optional_bool(params, "include_subagents", default=False)
    include_files = _optional_bool(params, "include_files", default=True)
    cursor = _optional_string(params, "cursor")
    if cursor is not None and not include_files:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.cursor requires file details")
    chat_sessions = state.runtime.chat_sessions

    def read() -> JsonObject:
        merged = (
            [link.session for link in descendants(chat_sessions, address)]
            if include_subagents
            else []
        )
        stats = chat_sessions.change_stats(
            address, merged=merged, include_files=include_files, cursor=cursor
        )
        result: JsonObject = {"change_stats": stats}
        if stats and "next_cursor" in stats:
            result["next_cursor"] = stats.pop("next_cursor")
        if include_subagents:
            result["subagents"] = len(merged)
        return result

    try:
        return cast(JsonObject, await chat_sessions.run_async(read))
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _link_session_to_channel(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("session.link_channel"), "session.link_channel")

    agent_id = _required_string(params, "agent_id")
    session_id = _required_string(params, "session_id")
    address = SessionAddress(None, agent_id, session_id)
    channel_id = _required_string(params, "channel_id")
    platform_conv_id = _required_string(params, "platform_conv_id")

    try:
        channel_service = state.runtime.channel_service
        channel_config = await channel_service.get_channel(channel_id)
        if channel_config.agent_id != agent_id:
            raise ChannelConfigError(
                f"Channel {channel_id} belongs to agent {channel_config.agent_id}, not {agent_id}"
            )

        target = platform_conv_id
        if channel_config.platform == "whatsapp":
            if platform_conv_id != "self":
                raise ChannelConfigError("WhatsApp supports only the self chat")
            target = await channel_service.whatsapp_reply_target(channel_id)
        reply_target = {"channel_id": channel_id, "platform_target": target}

        # The metadata mutation itself rejects a missing Session.
        def link_channel(metadata: JsonObject) -> None:
            metadata.update(
                {
                    "source_channel_id": channel_id,
                    "platform": channel_config.platform,
                    "platform_conv_id": platform_conv_id,
                    "last_reply_target": reply_target,
                }
            )

        chat_sessions = state.runtime.chat_sessions
        previous, _updated = await chat_sessions.run_async(
            chat_sessions.mutate_metadata_with_previous,
            address,
            link_channel,
        )
        previous_link = (
            previous.get("source_channel_id"),
            previous.get("platform"),
            previous.get("platform_conv_id"),
            previous.get("last_reply_target"),
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if previous_link != (channel_id, channel_config.platform, platform_conv_id, reply_target):
        publish_session_changed(state, address)
        _LOGGER.info(
            "Session linked to Channel (agent=%s session=%s channel=%s)",
            agent_id,
            session_id,
            channel_id,
        )
    return {"ok": True}


async def _rename_session(state: Any, params: JsonObject) -> JsonObject:
    """Set or clear a session's display title (the WebUI rename and ``/rename``).

    Thin over the single titling seam ``chat_sessions.set_title``: an empty (or
    absent) title clears it, so the session reverts to its automatic display.
    The response carries the stored title (``None`` when cleared) so the caller
    can confirm what was applied after normalization.
    """
    _reject_unsupported(params, rpc_request_fields("session.rename"), "session.rename")

    address = _required_session_address(params)
    title = _session_title_param(params)
    try:
        stored_title = await state.runtime.chat_sessions.set_title_async(address, title)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    # A rename changes the session's list display, so other windows on this agent
    # refresh their session list — scoped to the Session like session.create.
    publish_session_changed(state, address)
    return {"agent_id": address.agent_id, "session_id": address.session_id, "title": stored_title}


async def _set_session_pinned(state: Any, params: JsonObject) -> JsonObject:
    """Pin or unpin one Session for the Session lists of every Accessor."""
    _reject_unsupported(params, rpc_request_fields("session.set_pinned"), "session.set_pinned")
    address = _required_session_address(params)
    pinned = params.get("pinned")
    if not isinstance(pinned, bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.pinned must be a boolean")
    try:
        pinned_at = await state.runtime.chat_sessions.set_pinned_async(address, pinned)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_session_changed(state, address)
    return {
        "agent_id": address.agent_id,
        "session_id": address.session_id,
        "pinned_at": pinned_at,
    }


async def _set_session_compaction_policy(state: Any, params: JsonObject) -> JsonObject:
    """Set a full Session Policy override, or clear it back to live inheritance."""
    _reject_unsupported(
        params, rpc_request_fields("session.set_compaction_policy"), "session.set_compaction_policy"
    )
    address = _required_session_address(params)
    policy = params.get("policy")
    try:
        from core.settings.normalizers import normalize_compaction_policy

        normalized = normalize_compaction_policy(policy) if policy is not None else None
        await require_user_managed_session(state, address)
        agent = await state.runtime.agent_resolver.resolve_agent_async(
            address.project_id, address.agent_id, require_model=False
        )
        chat_sessions = state.runtime.chat_sessions

        # The metadata mutation itself rejects a missing Session.
        def set_policy(metadata: JsonObject) -> None:
            if normalized is None:
                metadata.pop(COMPACTION_POLICY_META_KEY, None)
            else:
                metadata[COMPACTION_POLICY_META_KEY] = normalized

        def apply_policy() -> tuple[Any, JsonObject]:
            # Resolve the effective Policy first: unreadable Compaction settings
            # reject the request before the override is stored.
            effective = effective_compaction_policy(
                normalized,
                getattr(agent, "compaction_policy", None),
                state.runtime.storage.load_compaction_settings,
            )
            previous, _updated = chat_sessions.mutate_metadata_with_previous(address, set_policy)
            return previous.get(COMPACTION_POLICY_META_KEY), effective

        previous_override, effective = await chat_sessions.run_async(apply_policy)
    except StorageError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_session_changed(state, address)
    if previous_override != normalized:
        _LOGGER.info(
            "Session compaction policy %s (agent=%s session=%s)",
            "set" if normalized is not None else "cleared",
            format_agent_address(address.agent_id, address.project_id),
            address.session_id,
        )
    return {
        "agent_id": format_agent_address(address.agent_id, address.project_id),
        "session_id": address.session_id,
        "override": normalized,
        "effective": effective,
        "source": "session" if normalized is not None else "agent_or_global",
    }


def _session_title_param(params: JsonObject) -> str:
    """Read the rename title: any string, empty allowed (an empty title clears).

    Unlike ``_required_string``/``_optional_string`` this accepts the empty
    string, which is the explicit "clear the title" signal; an absent field is
    treated the same way.
    """
    value = params.get("title", "")
    if not isinstance(value, str):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.title must be a string")
    return value


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return the registered session RPC handlers."""
    return {
        "session.create": _create_session,
        "session.create_app_chat": _create_app_chat,
        "session.create_side_chat": _create_side_chat,
        "session.activity_list": _list_session_activity,
        "session.list": _list_sessions,
        "session.show": show_session,
        "session.project_groups": _list_session_project_groups,
        "session.get": _get_session,
        "session.change_stats": _session_change_stats,
        "session.mark_read": _mark_session_read,
        "session.notification_policy": _set_notification_policy,
        "session.notification_status": _notification_status,
        "session.fork": _fork_session,
        "session.delete": _delete_session,
        "session.rename": _rename_session,
        "session.set_pinned": _set_session_pinned,
        "session.set_compaction_policy": _set_session_compaction_policy,
        "session.set_agent_overrides": _set_session_agent_overrides,
        "session.set_fast_mode": _set_session_fast_mode,
        "session.set_execution": set_session_execution,
        "session.link_channel": _link_session_to_channel,
    }

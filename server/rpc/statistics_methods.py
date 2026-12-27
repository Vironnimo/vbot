"""Statistics RPC handler.

``statistics.report`` returns the requested report sections (default: all of
``REPORT_SECTIONS``) for an optional hour-aligned window, with day series in an
IANA timezone (default: the Settings timezone). ``period=True`` selects the
shared exact start managed by ``statistics.period`` and its start/clear methods.
``statistics.run_activity``
returns the bounded Run projection overlapping a required time window for
Provider-limit correlation. ``statistics.session_usage`` sums the usage of one
Session's own Runs and of its Sub-Agents' Runs at every depth. All run on the
Statistics index database's worker pool and expose no raw Tool arguments or
Reasoning.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, cast

from core.projects import format_agent_address
from core.sessions import SessionAddress
from core.sessions.errors import SessionNotFoundError
from core.settings.settings import SettingsValidationError, validate_timezone_name
from core.skills import project_skill_origin, scan_skill_names
from core.statistics import REPORT_SECTIONS, StatisticsService, StatisticsWindowBoundsError
from core.statistics.statistics import MAX_RUN_ACTIVITY, UsageDetail
from core.subagents.links import descendants
from core.utils.timestamps import parse_timestamp
from server.rpc._mutations import serialized_mutation, serialized_read
from server.rpc._session_reads import resolve_session
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.event_bridge import publish_resource_changed
from server.rpc.settings_methods import SETTINGS_RPC_WORKERS
from server.rpc.validation import (
    _optional_bool,
    _optional_positive_integer,
    _optional_string,
    _reject_unsupported,
    _required_agent_address,
    _required_string,
    _validate_string_list,
    rpc_request_fields,
)

JsonObject = dict[str, Any]


async def _statistics_report(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("statistics.report"), "statistics.report")

    since = _optional_utc_timestamp(params, "since")
    until = _optional_utc_timestamp(params, "until")
    period = params.get("period", False)
    if not isinstance(period, bool) or (period and (since is not None or until is not None)):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.period must be a boolean and cannot combine with bounds",
        )
    if since is not None and until is not None and since > until:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.since must not be after params.until")

    timezone = await SETTINGS_RPC_WORKERS.run(_report_timezone, state, params)
    sections = _report_sections(params)
    usage_detail = params.get("usage_detail", "full")
    if usage_detail not in ("full", "summary", "calls"):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "params.usage_detail must be full, summary or calls"
        )
    sparse_usage_series = params.get("sparse_usage_series", False)
    if not isinstance(sparse_usage_series, bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.sparse_usage_series must be a boolean")
    try:
        return await statistics_service(state).report_async(
            since=since,
            until=until,
            timezone=timezone,
            sections=sections,
            period=period,
            usage_detail=cast(UsageDetail, usage_detail),
            sparse_usage_series=sparse_usage_series,
        )
    except StatisticsWindowBoundsError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _statistics_period(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("statistics.period"), "statistics.period")
    try:
        return await statistics_service(state).measurement_period_async()
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _statistics_period_start(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("statistics.period.start"), "statistics.period.start"
    )
    try:
        result = await statistics_service(state).start_measurement_period_async()
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_resource_changed(state, "statistics")
    return result


async def _statistics_period_clear(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("statistics.period.clear"), "statistics.period.clear"
    )
    try:
        result = await statistics_service(state).clear_measurement_period_async()
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_resource_changed(state, "statistics")
    return result


def _report_timezone(state: Any, params: JsonObject) -> str:
    value = params.get("timezone")
    if value is None:
        return cast(str, state.runtime.timezone_name())
    try:
        return validate_timezone_name(value, label="params.timezone")
    except SettingsValidationError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error


def _report_sections(params: JsonObject) -> tuple[str, ...] | None:
    value = params.get("sections")
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "params.sections must be a non-empty list of section names"
        )
    unknown = sorted(set(value) - set(REPORT_SECTIONS))
    if unknown:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"unknown statistics sections: {', '.join(unknown)}; "
            f"expected any of {', '.join(REPORT_SECTIONS)}",
        )
    return tuple(name for name in REPORT_SECTIONS if name in value)


async def _statistics_run_activity(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params,
        rpc_request_fields("statistics.run_activity"),
        "statistics.run_activity",
    )
    since = _required_utc_timestamp(params, "since")
    until = _required_utc_timestamp(params, "until")
    if since > until:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.since must not be after params.until")
    limit = _optional_positive_integer(params, "limit", max_value=MAX_RUN_ACTIVITY)
    include_revision = _optional_bool(params, "include_revision", default=False)
    offset = params.get("offset", 0)
    if type(offset) is not int or not 0 <= offset < 2**63:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "params.offset must be a non-negative 64-bit integer"
        )
    try:
        report = await statistics_service(state).run_activity_async(
            since=since, until=until, limit=limit, offset=offset, include_revision=include_revision
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return report.to_dict()


def _required_utc_timestamp(params: JsonObject, key: str) -> datetime:
    parsed = _optional_utc_timestamp(params, key)
    if parsed is None:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.{key} must be an ISO 8601 timestamp string with an explicit offset",
        )
    return parsed


def _optional_utc_timestamp(params: JsonObject, key: str) -> datetime | None:
    value = params.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.{key} must be an ISO 8601 timestamp string with an explicit offset",
        )
    parsed = _parse_iso_utc(value)
    if parsed is None:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.{key} must be an ISO 8601 timestamp string with an explicit offset",
        )
    return parsed


def _parse_iso_utc(value: str) -> datetime | None:
    try:
        return parse_timestamp(value)
    except ValueError:
        return None


class _RuntimeSkillInventory:
    """Thin ``SkillInventorySource`` adapter over the runtime for the skills join.

    Wiring only: it reads the current skill inventory live from the runtime so
    "never used" is authoritative against the same registry every accessor sees.
    Global (bundled+global) skills carry the runtime-tagged origin; a project's
    own skills are tagged ``project:<display-name>`` here (the runtime scan
    returns them untagged); an agent's private home yields its bare skill names.
    """

    def __init__(self, runtime: Any) -> None:
        self._runtime = runtime

    def global_skills(self) -> list[tuple[str, str | None]]:
        return [
            (skill.name, skill.origin) for skill in self._runtime.skills_for(None, None).list_all()
        ]

    def agent_skill_names(self, agent_id: str) -> frozenset[str]:
        skills_dir = self._runtime.agent_skills_dir(agent_id)
        if not skills_dir.is_dir():
            return frozenset()
        return scan_skill_names(skills_dir)

    def project_skills(self, project_id: str) -> list[tuple[str, str | None]]:
        origin = project_skill_origin(self._runtime.projects.get(project_id).display_name)
        return [(skill.name, origin) for skill in self._runtime.project_own_skills(project_id)]


async def _statistics_session_usage(state: Any, params: JsonObject) -> JsonObject:
    """Return ``{session, subagents, total}`` usage Totals of one live Session's tree.

    ``session`` covers the Session's own Runs, ``subagents`` the Runs of its
    Sub-Agents at every depth, and ``subagent_count`` how many Sub-Agent
    Sessions that is.
    """
    if "session_ids" in params or "agent_id" not in params:
        return await _statistics_session_usages(state, params)
    _reject_unsupported(
        params, rpc_request_fields("statistics.session_usage"), "statistics.session_usage"
    )
    agent_id, project_id = _required_agent_address(params, "agent_id")
    session_id = _required_string(params, "session_id")
    address = SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id)
    chat_sessions = state.runtime.chat_sessions

    def subagent_sessions() -> list[SessionAddress]:
        if chat_sessions.summary(address) is None:
            raise SessionNotFoundError(f"session does not exist: {session_id}")
        return [link.session for link in descendants(chat_sessions, address)]

    try:
        subagents = await chat_sessions.run_async(subagent_sessions)
        usage = await statistics_service(state).session_tree_usage_async(address, subagents)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {**usage, "subagent_count": len(subagents)}


async def _statistics_session_usages(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("statistics.session_usage"), "statistics.session_usage"
    )
    if ("session_id" in params) == ("session_ids" in params):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Pass session_id or session_ids")
    ids = (
        [_required_string(params, "session_id")]
        if "session_id" in params
        else _validate_string_list("session_ids", params["session_ids"])
    )
    if not 1 <= len(ids) <= 20:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Select 1 to 20 Session ids")
    agent = _optional_string(params, "agent_id")
    sessions = state.runtime.chat_sessions

    def select() -> list[tuple[SessionAddress, list[SessionAddress]]]:
        roots = list(dict.fromkeys(resolve_session(state, id_, agent) for id_ in ids))
        return [(root, [link.session for link in descendants(sessions, root)]) for root in roots]

    try:
        trees = await sessions.run_async(select)
        report = await statistics_service(state).session_usages_async(trees)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    for row, (root, children) in zip(report["sessions"], trees, strict=True):
        row.update(
            session_id=root.session_id,
            agent_address=format_agent_address(root.agent_id, root.project_id),
            subagent_count=len(children),
        )
    return report


def statistics_service(state: Any) -> StatisticsService:
    service = getattr(state, "statistics_service", None)
    if service is not None:
        return cast(StatisticsService, service)
    service = StatisticsService(
        state.runtime.chat_sessions,
        state.runtime.agents,
        state.runtime.projects,
        _RuntimeSkillInventory(state.runtime),
        pricing_lookup=state.runtime.models.pricing_for,
        index=state.runtime.statistics_index,
        usage_recorder=state.runtime.usage_recorder,
    )
    state.statistics_service = service
    return service


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return the statistics RPC handlers."""

    return {
        "statistics.report": _statistics_report,
        "statistics.period": serialized_read(
            _statistics_period, lock_attribute="_statistics_period_lock"
        ),
        "statistics.period.start": serialized_mutation(
            _statistics_period_start, lock_attribute="_statistics_period_lock"
        ),
        "statistics.period.clear": serialized_mutation(
            _statistics_period_clear, lock_attribute="_statistics_period_lock"
        ),
        "statistics.run_activity": _statistics_run_activity,
        "statistics.session_usage": _statistics_session_usage,
    }

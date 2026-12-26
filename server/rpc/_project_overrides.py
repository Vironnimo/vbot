"""Validate and persist changes to individual Project Team members."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from core.permissions import normalize_permission_rules, permission_rules_to_dict
from core.projects import Project
from core.projects.projects import OVERRIDE_FIELDS
from core.projects.sources import AgentProfile
from core.settings import (
    SettingsValidationError,
    validate_temperature,
    validate_thinking_effort,
    validate_top_p,
)
from core.tools.availability import normalize_tool_access
from core.tools.tool_loading import normalize_tool_loading
from core.utils.logging import get_logger
from server.rpc._permission_profiles import (
    check_reviewed_rules,
    inline_profile_precondition,
    validate_profile_selection,
)
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_INVALID_REQUEST,
    RpcError,
)
from server.rpc.validation import (
    _reject_unsupported,
    _required_string,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
_LOGGER = get_logger("server.rpc.projects")
_MISSING = object()


def _set_override_record(state: Any, params: JsonObject) -> tuple[Project, bool]:
    """Override one field (``model`` / ``temperature`` / ``top_p`` / …) for an agent.

    Validates the field name and its value before the store write: ``model`` through
    the same usable-model check the ``/model`` command uses (configured here + any
    pinned ``::connection`` allowed), ``temperature`` / ``top_p`` / ``thinking_effort`` through
    the canonical agent field validators. Returns the refreshed project + scan
    (``clear_override`` returns the same shape) and whether the stored value
    changed. No cache invalidation is needed — ``project.json`` is read fresh on
    every resolve.
    """
    _reject_unsupported(params, rpc_request_fields("project.set_override"), "project.set_override")

    project_id = _required_string(params, "project_id")
    agent_id = _required_string(params, "agent_id")
    field = _required_override_field(params)
    unbound = inline_profile_precondition(params, inline_rules=field == "permission_rules")

    try:
        current_project = state.runtime.projects.get(project_id)
        value = _validate_override_value(
            state,
            field,
            params.get("value"),
            project=current_project,
        )
        previous_value = current_project.overrides.get(agent_id, {}).get(field, _MISSING)
        team = state.runtime.agent_resolver.scan_project_report(current_project).team
        member = next((member for member in team if member.agent_id == agent_id), None)
        if member is None:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"agent '{agent_id}' is not on project '{project_id}' team",
            )
        if field in {"model", "thinking_effort"} and previous_value != value:
            state.runtime.agent_resolver.preserve_agent_sessions(project_id, agent_id)
        if "expected_profile_rules" in params:
            _check_reviewed_override(
                state, params, current_project, member, field, value, clear=False
            )
        if field in {"permission_profile", "permission_rules"} and previous_value != value:
            state.runtime.agent_resolver.preserve_agent_access(
                project_id,
                agent_id,
                current_project.overrides.get(agent_id, {}).get("permission_profile"),
            )
        project = state.runtime.projects.set_override(
            project_id, agent_id, field, value, require_no_permission_profile=unbound
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    changed = project.overrides != current_project.overrides
    if changed:
        _LOGGER.info(
            "Project Agent override set (project=%s agent=%s field=%s)",
            project_id,
            agent_id,
            field,
        )
    return project, changed


def _check_reviewed_override(
    state: Any,
    params: JsonObject,
    project: Project,
    member: AgentProfile,
    field: str,
    value: Any,
    *,
    clear: bool,
) -> None:
    own = dict(project.overrides.get(member.agent_id, {}))
    if clear:
        own.pop(field, None)
    else:
        own.pop("permission_rules" if field == "permission_profile" else "permission_profile", None)
        own[field] = value
    expected_project = replace(project, overrides={**project.overrides, member.agent_id: own})
    effective = state.runtime.agent_resolver.effective_config_for_member(expected_project, member)
    check_reviewed_rules(params, effective["permission_rules"])


def _clear_override_record(state: Any, params: JsonObject) -> tuple[Project, bool]:
    """Clear one overridden field for an agent; return the refreshed project and a change.

    Clearing an absent field (or the agent's last field, which removes the entry) is
    a no-op success. No cache invalidation is needed — ``project.json`` is read fresh
    on every resolve, so the dropped override takes effect on the next run.
    """
    _reject_unsupported(
        params, rpc_request_fields("project.clear_override"), "project.clear_override"
    )

    project_id = _required_string(params, "project_id")
    agent_id = _required_string(params, "agent_id")
    field = _required_override_field(params)
    try:
        current_project = state.runtime.projects.get(project_id)
        had_override = field in current_project.overrides.get(agent_id, {})
        if "expected_profile_rules" in params:
            team = state.runtime.agent_resolver.scan_project_report(current_project).team
            member = next((member for member in team if member.agent_id == agent_id), None)
            if member is None:
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST, "The reviewed Project Agent is unavailable."
                )
            _check_reviewed_override(
                state, params, current_project, member, field, None, clear=True
            )
        if had_override and field in {"model", "thinking_effort"}:
            state.runtime.agent_resolver.preserve_agent_sessions(project_id, agent_id)
        if had_override and field in {"permission_profile", "permission_rules"}:
            state.runtime.agent_resolver.preserve_agent_access(
                project_id, agent_id, current_project.overrides[agent_id].get("permission_profile")
            )
        project = state.runtime.projects.clear_override(project_id, agent_id, field)
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    if had_override:
        _LOGGER.info(
            "Project Agent override cleared (project=%s agent=%s field=%s)",
            project_id,
            agent_id,
            field,
        )
    return project, had_override


def _required_override_field(params: JsonObject) -> str:
    """Return the override field name, rejecting an unknown one as ``invalid_request``."""
    field = _required_string(params, "field")
    if field not in OVERRIDE_FIELDS:
        allowed = ", ".join(sorted(OVERRIDE_FIELDS))
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.field must be one of: {allowed}",
        )
    return field


def _validate_override_value(
    state: Any,
    field: str,
    value: Any,
    *,
    project: Project,
) -> Any:
    """Validate an override value against the field's rule; raise ``invalid_request`` on error.

    ``model`` reuses the ``/model`` usable-model gate (configured in this instance +
    any pinned connection allowed); ``temperature`` / ``top_p`` / ``thinking_effort`` reuse the
    canonical agent field validators. ``None`` is never a valid override value — clearing is
    ``project.clear_override``.
    """
    if field == "model":
        if not isinstance(value, str) or not value.strip():
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST, "params.value must be a non-empty model string"
            )
        state.runtime.agent_resolver.require_model_configured(value)
        return value
    if field == "temperature":
        try:
            return validate_temperature(value, label="params.value", allow_none=False)
        except SettingsValidationError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if field == "top_p":
        try:
            return validate_top_p(value, label="params.value", allow_none=False)
        except SettingsValidationError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if field == "compaction_policy":
        try:
            from core.settings.normalizers import normalize_compaction_policy

            return normalize_compaction_policy(value)
        except Exception as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if field == "tool_access":
        try:
            policy = normalize_tool_access(value)
        except ValueError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
        return policy.to_dict()
    if field == "tool_loading":
        try:
            return normalize_tool_loading(value)
        except ValueError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if field == "project_memory_enabled":
        if not isinstance(value, bool):
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.value must be a boolean")
        return value
    if field == "permission_profile":
        return validate_profile_selection(state, value)
    if field == "permission_rules":
        try:
            return permission_rules_to_dict(normalize_permission_rules(value))
        except ValueError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.value: {exc}") from exc
    try:
        return validate_thinking_effort(value, label="params.value", allow_none=False)
    except SettingsValidationError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc

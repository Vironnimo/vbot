"""Extension values."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.agents.temporary import TemporaryAgentConfig
from core.sessions import TemporarySessionBinding
from core.tools import ToolContext, tool_failure
from core.tools.availability import normalize_tool_access
from core.tools.tools import run_tool_worker

from ._store_values import _hash, _permission_selections
from .agent_text import (
    ERRORS,
    LIMIT_CLAMPED,
    REMINDER_TEXTS,
)
from .store import Page, SwarmStoreError

Json = dict[str, Any]


class AgentCallError(Exception):
    """A Session Tool call that failed before any effect, with its Agent-facing explanation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _call_request_id(context: ToolContext) -> str:
    """Derive a mutation's idempotency key from the Tool Call that requested it."""

    return _hash(
        [context.session_id, context.run_id, context.iteration_number, context.tool_call_id]
    )


def _call_step_id(context: ToolContext) -> str | None:
    """Identify the Model response whose Tool Calls include this one; None outside a Run."""

    if not context.run_id:
        return None
    return _hash([context.session_id, context.run_id, context.iteration_number])


def _management_page(page: Page) -> Json:
    result: Json = {"entries": list(page.entries), "has_more": page.has_more}
    # A read after a post number continues with a new number, not a cursor.
    if page.has_more and page.cursor is not None:
        result["cursor"] = page.cursor
    return result


def _exact(arguments: Json, allowed: set[str], *, required: set[str] | None = None) -> None:
    if set(arguments) - allowed or not (required or set()).issubset(arguments):
        raise SwarmStoreError("invalid_arguments")


def _string(arguments: Json, key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value:
        raise SwarmStoreError("invalid_arguments", field=key)
    return value


def _integer(arguments: Json, key: str, *, minimum: int) -> int:
    value = arguments.get(key)
    if type(value) is not int or value < minimum:
        raise SwarmStoreError("invalid_arguments", field=key)
    return value


def _page_arguments(arguments: Json) -> Json:
    _exact(arguments, {"cursor", "limit"})
    result: Json = {}
    if "cursor" in arguments:
        result["cursor"] = _string(arguments, "cursor")
    if "limit" in arguments:
        result["limit"] = _integer(arguments, "limit", minimum=1)
    return result


def _pagination_arguments(arguments: Json) -> Json:
    return _page_arguments(
        {key: value for key, value in arguments.items() if key in {"cursor", "limit"}}
    )


async def _profile_cwd(profile: Json, catalog: Json) -> tuple[Path, str | None]:
    """The Run directory and Project id of ``profile``.

    A path that names no existing absolute folder, also a Project's folder
    that is gone, fails with ``directory_not_found``.
    """
    working = profile["working_directory"]
    if working["kind"] == "directory":
        path = Path(working["path"])
        if not path.is_absolute() or not await run_tool_worker(lambda: path.is_dir()):
            raise SwarmStoreError("directory_not_found", field="working_directory")
        return path, None
    project = next(
        (item for item in catalog.get("projects", []) if item.get("id") == working["project_id"]),
        None,
    )
    if project is None:
        raise SwarmStoreError("invalid_arguments", field="working_directory")
    path = Path(project["cwd"])
    if not await run_tool_worker(lambda: path.is_dir()):
        raise SwarmStoreError("directory_not_found", field="working_directory")
    return path, working["project_id"]


def _swarm_projection(swarm: Json) -> Json:
    result = dict(swarm)
    result.pop("execution_epoch", None)
    return result


def _validate_profile_catalog(profile: Json, catalog: Json) -> None:
    """Refuse a profile whose participants cannot run with the current catalog.

    A Model or Team Agent the catalog no longer offers stops the Run. Skills and
    Tools it no longer has are left out, as core does for an Agent's allowlists:
    such an entry only narrows the grant.
    """
    _validate_permission_profiles(_permission_selections(profile), catalog)
    known_models = {item.get("id") for item in catalog.get("models", [])}
    if any(item["model"] not in known_models for item in profile["participants"]):
        raise SwarmStoreError("model_unavailable", field="participants")
    project = next(
        (
            item
            for item in catalog.get("projects", [])
            if item.get("id") == profile["working_directory"].get("project_id")
        ),
        None,
    )
    known_profiles = {item.get("id") for item in (project or {}).get("agent_profiles", [])}
    if any(
        item.get("repository_profile") and item["repository_profile"] not in known_profiles
        for item in profile["participants"]
    ):
        raise SwarmStoreError("invalid_arguments", field="repository_profile")


def _validate_permission_profiles(selections: list[tuple[str, Any]], catalog: Json) -> None:
    names = catalog.get("permission_profiles", [])
    for field, name in selections:
        if name not in names:
            raise SwarmStoreError("permission_profile_unavailable", field=field)


def _template_tool_access(catalog: Json) -> Json:
    """Turn ``catalog["agent_defaults"]["tool_access"]`` into a Swarm ``selected`` policy.

    Swarm profiles store only ``mode: selected``; an inherited ``none`` becomes
    an empty selection so private Swarm Tools stay controllable by denial, and
    ``all`` materializes the non-identity catalog Tools.
    """
    raw = (catalog.get("agent_defaults") or {}).get("tool_access")
    access = dict(raw) if isinstance(raw, dict) else {"mode": "selected", "allowed": []}
    denied = list(access.get("denied", []))
    mode = access.get("mode", "selected")
    if mode == "none":
        result: Json = {"mode": "selected", "allowed": []}
    elif mode == "all":
        denied_set = set(denied)
        allowed = [
            tool["name"]
            for tool in catalog.get("tools", [])
            if "identity_agent" not in (tool.get("constraints") or ())
            and tool["name"] not in denied_set
        ]
        result = {"mode": "selected", "allowed": allowed}
    else:
        result = {"mode": "selected", "allowed": list(access.get("allowed", []))}
    if denied:
        result["denied"] = denied
    return result


def _template_allowed_skills(catalog: Json) -> list[str]:
    """Return the starting Skill selection from ``catalog["agent_defaults"]``."""
    raw = (catalog.get("agent_defaults") or {}).get("allowed_skills")
    return list(raw) if isinstance(raw, list) else ["*"]


def _with_template_access(profile: Json, catalog: Json) -> Json:
    """Fill omitted ``tool_access`` / ``allowed_skills`` from the starting template."""
    if "tool_access" in profile and "allowed_skills" in profile:
        return profile
    patched = dict(profile)
    if "tool_access" not in patched:
        patched["tool_access"] = _template_tool_access(catalog)
    if "allowed_skills" not in patched:
        patched["allowed_skills"] = _template_allowed_skills(catalog)
    return patched


def _participant_config(profile: Json, participant: Json, cwd: Path) -> TemporaryAgentConfig:
    """Return one participant's configuration when its Session is created."""
    ordinal = participant["ordinal"]
    formation = next(
        item for item in profile["participants"] if (ordinal := ordinal - item["count"]) <= 0
    )
    return TemporaryAgentConfig(
        model=participant["model"],
        repository_profile=formation.get("repository_profile"),
        permission_profile=formation.get("permission_profile"),
        inherit_permission_defaults=not formation.get("repository_profile")
        and not formation.get("permission_profile"),
        permission_ceiling_profile=profile.get("permission_ceiling_profile"),
        cwd=cwd,
        tool_access=normalize_tool_access(_tool_access(profile)),
        allowed_skills=list(profile.get("allowed_skills", [])),
        tools=profile["tools"],
        name=participant["display_name"],
        temperature=formation.get("temperature"),
        top_p=formation.get("top_p"),
        thinking_effort=formation.get("thinking_effort"),
        fallback_models=formation.get("fallback_models", []),
        instructions=profile["instructions"],
        prompt_blocks=["core:agent_body", *profile["prompt_blocks"]],
        # Profiles and snapshots saved before the optional field inherit.
        compaction_policy=profile.get("compaction_policy"),
    )


def _reminder(swarm: Json, event: str) -> str:
    enabled = swarm["profile_snapshot"]["reminders"][event]
    return REMINDER_TEXTS[event] if enabled else ""


def _tool_access(profile: Json) -> Json:
    """Return the profile's Tool access, without swarm_inbox when it cannot help.

    When every route delivers automatically, pending messages reach the Agent
    before its next request anyway; the Inbox would only add round trips.
    """

    access = dict(profile.get("tool_access") or {"mode": "selected", "allowed": []})
    delivery = profile["delivery"]
    if all(delivery[route]["mode"] == "all" for route in ("main", "discussion", "ping")):
        denied = list(access.get("denied", []))
        access["denied"] = denied if "swarm_inbox" in denied else [*denied, "swarm_inbox"]
        if "allowed" in access:
            access["allowed"] = [name for name in access["allowed"] if name != "swarm_inbox"]
    return access


def _inbox_available(binding: TemporarySessionBinding) -> bool:
    """Whether this participant's Session offers swarm_inbox, fixed when it was created."""

    return "swarm_inbox" not in binding.config["tool_access"].get("denied", [])


def _clamped_limit(arguments: Json, notes: list[str], maximum: int = 100, default: int = 20) -> int:
    """Return the requested page size, lowered to ``maximum`` with a note."""

    limit = arguments.get("limit", default)
    if type(limit) is not int or limit < 1:
        raise SwarmStoreError("invalid_arguments", field="limit")
    if limit > maximum:
        notes.append(LIMIT_CLAMPED.format(requested=limit, maximum=maximum))
        arguments["limit"] = limit = maximum
    return limit


def _initial_message(swarm: Json, binding: TemporarySessionBinding) -> str:
    from ._store_values import post_ref
    from .agent_text import INITIAL_MESSAGE

    denied = binding.config["tool_access"].get("denied", [])
    if "swarm_board" not in denied:
        return INITIAL_MESSAGE.format(goal_post=post_ref(swarm["goal_post_sequence"]))
    guidance = (
        "Use your available shared collaboration Tools to discuss and examine the request "
        "with your peers before implementation. Decide together when you are ready to work."
        if "swarm_wiki" not in denied
        else (
            "Work toward the request with the Tools available to you. Other "
            "participants may be working in parallel."
        )
    )
    return f"{guidance}\n\nUser request:\n{swarm['prompt']}"


def _swarm_command_argument(argument: str) -> tuple[str, str]:
    profile_id, separator, remainder = argument.strip().partition(" ")
    prompt = remainder.strip()
    if not profile_id or not separator or not prompt:
        raise SwarmStoreError("invalid_arguments", field="argument")
    if prompt.startswith('"'):
        try:
            value = json.loads(prompt)
        except json.JSONDecodeError as error:
            raise SwarmStoreError("invalid_arguments", field="argument") from error
        if not isinstance(value, str) or not value.strip():
            raise SwarmStoreError("invalid_arguments", field="argument")
        prompt = value
    return profile_id, prompt


def _failure(
    error: SwarmStoreError, arguments: Json | None = None, parameters: Json | None = None
) -> Json:
    code = error.code
    if code == "scope_mismatch":
        return tool_failure(
            "invalid_arguments",
            f"{error.field} does not match this Session's Swarm or participant. "
            "Omit it only if you intend to use this Session's bound identity. "
            "No change was applied.",
        )
    if code in {"stale_epoch", "swarm_not_found"}:
        code = "swarm_closed"
    elif code == "participant_not_found":
        code = "participant_inactive"
    guidance = ERRORS.get(code, ERRORS["invalid_arguments"])
    if code == "exact_message_arguments":
        code = "invalid_arguments"
    if error.field:
        field = error.field
        properties = (parameters or {}).get("properties", {})
        if code == "inapplicable_field":
            code = "invalid_arguments"
            action = (arguments or {}).get("action")
            guidance = (
                f"Field '{field}' is not accepted for action '{action}'. "
                "Omit it. No change was applied."
            )
        elif field in properties:
            specification = properties[field]
            correction = specification["description"]
            if "enum" in specification:
                correction += " Choose one of: " + ", ".join(specification["enum"]) + "."
            guidance = f"{field}: {correction} No change was applied."
        elif parameters is not None:
            action = (arguments or {}).get("action")
            guidance = (
                f"Field '{field}' is not accepted"
                + (f" for action '{action}'" if isinstance(action, str) else "")
                + ". Omit it. No change was applied."
            )
        else:
            guidance = f"{field}: {ERRORS['invalid_value']}"
    return tool_failure(code, guidance)


def _validate_state(arguments: Json) -> None:
    unexpected = sorted(set(arguments) - {"cursor", "limit"})
    if unexpected:
        raise SwarmStoreError("inapplicable_field", field=unexpected[0])
    cursor = arguments.get("cursor")
    if cursor is not None and not (isinstance(cursor, str) and cursor.strip()):
        raise SwarmStoreError("invalid_arguments", field="cursor")

"""Librarian commands of the vBot CLI: inspect, start and undo Librarian passes."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from cli._output import json_requested
from cli._pagination import list_result, paging_requested
from cli._recovery import format_command, target_options
from cli.formatting import inline_text
from cli.formatting import string_or_default as _string_or_default
from cli.rpc_client import public_fields
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance
from cli.skill_management import format_skill_revision

_CONSOLIDATION_TEXT = {
    "ran": "merged and fixed overlapping skills",
    "unchanged": "skipped, no skill it may change has changed since the last merge",
    "too_few": "skipped, fewer than 2 skills it may change",
    "disabled": "off",
    "failed": "did not finish",
}
# Why the built-in Librarian agent is unavailable (`librarian_problem`).
_PROBLEM_TEXT = {
    "agent_id_taken": (
        "one of your agents uses the id librarian. Inspect it before renaming it and restarting "
        "vBot to create the Librarian. Run vbot agent show librarian {target}"
    ),
    "invalid_config": (
        "agents/librarian/agent.json cannot be loaded on {server}. "
        "Check the file in that server's data directory and restart it after repair."
    ),
    "missing": "it does not exist yet. Restart vBot on {server} to create it.",
}
# Why an agent gets no scheduled pass (`unscheduled_reason`); status shows one reason.
_UNSCHEDULED_TEXT = {
    "librarian_unavailable": "not scheduled: the Librarian is unavailable: {problem}",
    "agent_disabled": (
        "not scheduled: the Librarian is off for this agent. To enable it, run "
        "vbot agent update {agent_id} --librarian true {target}"
    ),
    "no_skills": (
        "not scheduled: the agent has no skills of its own, so the Librarian has nothing to curate"
    ),
    "schedule_disabled": (
        "not scheduled: scheduled passes are off (librarian.enabled); a pass can still be started"
    ),
}
# A pass that stopped before it finished; the next scheduled pass still waits a full interval.
_OUTCOME_TEXT = {
    "failed": "stopped early by an error",
    "interrupted": "stopped early because vBot stopped",
}
_INCOMPLETE_HISTORY = "The counts come from the saved pass. Some Skill revisions may be missing."
_AMBIGUOUS_START = "The start time cannot safely identify this pass for undo."
# Each consolidation runs in a kept Session of the Librarian agent.
_SESSION_HINT = (
    "read a pass's session in the WebUI under Settings > Memory > Skill maintenance, or ask the "
    'Librarian about it with: vbot chat --agent librarian --session <session-id> "<message>"'
)
_MODEL_HINT = (
    "the Librarian is an agent with its own model; change it with: vbot agent update librarian "
    "--model <provider/model> --thinking-effort <level>"
)


def _problem_text(instance: ServerInstance, problem: str) -> str:
    if problem not in _PROBLEM_TEXT:
        return inline_text(problem)
    return _PROBLEM_TEXT[problem].format(
        target=format_command(target_options(instance)), server=inline_text(instance.url)
    )


def librarian_overview(instance: ServerInstance) -> CommandResult:
    """Show whether the Librarian is available and its recent passes (`librarian.overview`)."""

    params = {"all_retained": True} if paging_requested() else {}
    payload = _rpc_call(instance, "librarian.overview", params)
    if not payload.ok:
        return payload.to_command_result()
    passes = payload.data.get("passes")
    if not isinstance(passes, list) or not all(isinstance(row, dict) for row in passes):
        return CommandResult(
            False, "The server returned no valid Librarian pass history.", instance
        )
    result = list_result(
        instance,
        passes,
        lambda page: "\n".join(_format_overview(instance, {**payload.data, "passes": page})),
        project=lambda page: {**payload.data, "passes": page},
    )
    if not result.ok:
        return result
    unreadable = payload.data.get("unreadable_agents")
    if unreadable:
        result = replace(result, attention=("Incomplete Librarian history",))
    total = payload.data.get("total_passes")
    if paging_requested() or type(total) is not int or total <= len(passes):
        return result
    message = f"{result.message}\nShowing {len(passes)} of {total} readable passes."
    if unreadable:
        # --all requires readable histories for every Agent.
        return replace(result, message=message)
    mode = ("--json",) if json_requested() else ()
    command = format_command(
        ("vbot", "librarian", "status", "--all", *mode, *target_options(instance))
    )
    return replace(
        result,
        message=f"{message}\nNext: {command}",
        data={**payload.data, "next_command": command},
    )


def librarian_status(instance: ServerInstance, agent_id: str) -> CommandResult:
    """Show an agent's recent Librarian passes and the next one (`librarian.status`)."""

    payload = _rpc_call(instance, "librarian.status", {"agent_id": agent_id})
    if not payload.ok:
        return payload.to_command_result()
    passes = payload.data.get("passes", [])
    if not isinstance(passes, list) or not all(isinstance(row, dict) for row in passes):
        return CommandResult(
            False, "The server returned no valid Librarian pass history.", instance
        )

    def render(page: list[dict[str, Any]]) -> str:
        if page and passes and page[0] != passes[0]:
            lines = [f"Earlier Librarian passes of {agent_id}, newest first:"]
            lines.extend(f"- {_pass_line(record, agent=False)}" for record in page)
            return "\n".join(lines)
        return "\n".join(_format_status(instance, agent_id, {**payload.data, "passes": page}))

    return list_result(
        instance, passes, render, project=lambda page: {**payload.data, "passes": page}
    )


def librarian_run(instance: ServerInstance, agent_id: str) -> CommandResult:
    """Start a Librarian pass of an agent now, regardless of the interval (`librarian.run`)."""

    payload = _rpc_call(instance, "librarian.run", {"agent_id": agent_id})
    if not payload.ok:
        return payload.to_command_result()
    lines = [
        f"Librarian pass of {agent_id} started",
        "see its result with: "
        + format_command(("vbot", "librarian", "status", agent_id, *target_options(instance))),
    ]
    return CommandResult(
        ok=True,
        message="\n".join(lines),
        instance=instance,
        data={
            "agent_id": agent_id,
            **public_fields(payload.data, "running", "running_session_id", "running_since"),
        },
    )


def librarian_undo(
    instance: ServerInstance,
    agent_id: str,
    *,
    started_at: str | None,
    pass_id: str | None,
    as_json: bool = False,
) -> CommandResult:
    """Undo one exact pass through the server's cross-owner learning transaction."""
    if pass_id is not None:
        selector = {"pass_id": pass_id}
        reference = f"id {inline_text(pass_id)}"
    else:
        assert started_at is not None
        selector = {"started_at": started_at}
        reference = f"at {inline_text(started_at)}"
    payload = _rpc_call(instance, "librarian.undo", {"agent_id": agent_id, **selector})
    if not payload.ok:
        result = payload.to_command_result()
        if as_json:
            error: dict[str, Any] = {"message": result.message, "data": dict(payload.error_data)}
            if result.failure is not None:
                error.update(code=result.failure.code, request_state=result.failure.request_state)
            return replace(result, message=json.dumps({"ok": False, "error": error}))
        return result
    message = (
        json.dumps(payload.data, ensure_ascii=False, indent=2)
        if as_json
        else "\n".join(
            [
                f"Librarian pass of {inline_text(agent_id)} {reference} undone",
                *_format_status(instance, agent_id, payload.data),
            ]
        )
    )
    return CommandResult(ok=True, message=message, instance=instance, data=payload.data)


def _format_overview(instance: ServerInstance, data: Mapping[str, Any]) -> list[str]:
    settings = _mapping(data.get("settings"))
    target = format_command(target_options(instance))
    lines = ["Librarian (agent librarian)"]
    problem = data.get("problem")
    if isinstance(problem, str):
        lines.append(f"unavailable: {_problem_text(instance, problem)}")
    if settings.get("enabled"):
        lines.append(_schedule_line(settings))
    elif problem:
        lines.append("scheduled passes: off (librarian.enabled)")
    else:
        lines.append(
            "scheduled passes: off (librarian.enabled); start one with: "
            f"vbot librarian run <agent-id> {target}"
        )
    if isinstance(data.get("running"), str):
        lines.append(f"a pass of {data['running']} is running{_running_session(data)}")
    passes = _records(data.get("passes"))
    unreadable = data.get("unreadable_agents")
    if unreadable:
        lines.append(
            "Incomplete history. Cannot read passes for "
            + ", ".join(inline_text(agent) for agent in unreadable)
            + f". Retry later with vbot librarian status {target}"
        )
    if not passes and not unreadable:
        lines.append("no pass has run yet")
    elif passes:
        lines.append("recent passes, newest first:")
        lines.extend(f"- {_pass_line(record, agent=True)}" for record in passes)
    lines.append(
        "see an agent's passes and undo their changes with: "
        f"vbot librarian status <agent-id> {target}"
    )
    if not problem and any(isinstance(record.get("session_id"), str) for record in passes):
        lines.append(f"{_SESSION_HINT} {target}")
    if not problem:
        lines.append(f"{_MODEL_HINT} {target}")
    return lines


def _format_status(instance: ServerInstance, agent_id: str, data: Mapping[str, Any]) -> list[str]:
    settings = _mapping(data.get("settings"))
    target = format_command(target_options(instance))
    lines = [f"Librarian of {agent_id}"]
    reason = _UNSCHEDULED_TEXT.get(str(data.get("unscheduled_reason")))
    if reason is not None:
        problem = str(data.get("librarian_problem"))
        lines.append(
            reason.format(
                agent_id=format_command((agent_id,)),
                target=target,
                problem=_problem_text(instance, problem),
            )
        )
    if settings.get("enabled"):
        lines.append(_schedule_line(settings))
    if data.get("running"):
        since = _string_or_default(data.get("running_since"), "?")
        lines.append(f"a pass is running since {since}{_running_session(data)}")
    if isinstance(data.get("next_due_at"), str):
        lines.append(f"next scheduled pass: {data['next_due_at']} (when the agent is idle)")
    last_pass = data.get("last_pass")
    if not isinstance(last_pass, dict):
        lines.append("no pass has run yet")
        if not data.get("librarian_problem") and _running_session(data):
            lines.append(f"{_SESSION_HINT} {target}")
        return lines
    lines.extend(_format_pass(last_pass))
    earlier = _records(data.get("passes"))[1:]
    if earlier:
        lines.append("earlier passes, newest first:")
        lines.extend(f"- {_pass_line(record, agent=False)}" for record in earlier)
    changes = _records(data.get("changes"))
    if changes:
        lines.append(f"recorded changes of the last pass: {len(changes)} revisions, newest first")
        for revision in changes:
            owner = revision.get("skill_owner_id")
            displayed = (
                {**revision, "skill": f"{revision.get('skill', '?')} ({owner})"}
                if isinstance(owner, str) and owner
                else revision
            )
            lines.extend(format_skill_revision(displayed))
    if last_pass.get("history_incomplete"):
        lines.append("Restore the missing Skill history or owner before undoing this pass.")
    elif not changes:
        lines.append("the last pass changed no skill")
    elif data.get("running"):
        lines.append("Check status again after the running pass ends.")
    else:
        started_at = _string_or_default(last_pass.get("started_at"), "")
        pass_id = _string_or_default(last_pass.get("pass_id"), "")
        if pass_id or (started_at and not last_pass.get("ambiguous_start")):
            command = format_command(
                (
                    "vbot",
                    "librarian",
                    "undo",
                    agent_id,
                    "--pass-id" if pass_id else "--started-at",
                    pass_id or started_at,
                    *target_options(instance),
                )
            )
            lines.append(f"Undo: {command}")
    if not data.get("librarian_problem") and (
        _running_session(data)
        or any(isinstance(record.get("session_id"), str) for record in (last_pass, *earlier))
    ):
        lines.append(f"{_SESSION_HINT} {target}")
    return lines


def _running_session(data: Mapping[str, Any]) -> str:
    session_id = data.get("running_session_id")
    return f"; its session: {session_id}" if isinstance(session_id, str) and session_id else ""


def _schedule_line(settings: Mapping[str, Any]) -> str:
    merging = "on" if settings.get("consolidate") else "off"
    return (
        f"scheduled passes: every {settings.get('interval_days')} days; unpinned skills are "
        f"archived after {settings.get('archive_after_days')} days unused; "
        f"merging overlapping skills: {merging}"
    )


def _format_pass(last_pass: Mapping[str, Any]) -> list[str]:
    outcome = str(last_pass.get("consolidation"))
    lines = [
        f"last pass: {_string_or_default(last_pass.get('finished_at'), '?')} "
        f"({_trigger_text(last_pass)})"
    ]
    if isinstance(last_pass.get("started_at"), str):
        lines.append(f"  started {last_pass['started_at']}")
    if last_pass.get("pass_id"):
        lines.append(f"  pass id {inline_text(last_pass['pass_id'])}")
    elif last_pass.get("ambiguous_start"):
        lines.append(f"  {_AMBIGUOUS_START}")
    stopped = _OUTCOME_TEXT.get(str(last_pass.get("outcome")))
    if stopped is not None:
        lines.append(f"  {stopped}")
    lines += [
        f"  archived {last_pass.get('archived', 0)} unused skills",
        f"  merge: {_CONSOLIDATION_TEXT.get(outcome, outcome)} "
        f"({last_pass.get('candidates', 0)} skills it may change)",
    ]
    if outcome in ("ran", "failed"):
        lines.append(
            f"  created {last_pass.get('created', 0)}, changed {last_pass.get('changed', 0)}, "
            f"merged away {last_pass.get('merged', 0)}"
        )
    if isinstance(last_pass.get("session_id"), str):
        lines.append(f"  session {last_pass['session_id']}, run {last_pass.get('run_id')}")
    if isinstance(last_pass.get("error"), str):
        lines.append(f"  error: {last_pass['error']}")
    if last_pass.get("history_incomplete"):
        lines.append(f"  {_INCOMPLETE_HISTORY}")
    return lines


def _pass_line(record: Mapping[str, Any], *, agent: bool) -> str:
    """One pass in a list: when, whose, how it ended and its Session."""
    outcome = str(record.get("consolidation"))
    parts = [_string_or_default(record.get("finished_at"), "?")]
    if agent:
        agent_id = _string_or_default(record.get("agent_id"), "?")
        name = _string_or_default(record.get("agent_name"), agent_id)
        parts.append(agent_id if name == agent_id else f"{name} ({agent_id})")
    parts.append(_trigger_text(record))
    if isinstance(record.get("started_at"), str):
        parts.append(f"started {record['started_at']}")
    if record.get("pass_id"):
        parts.append(f"pass id {inline_text(record['pass_id'])}")
    elif record.get("ambiguous_start"):
        parts.append(_AMBIGUOUS_START)
    stopped = _OUTCOME_TEXT.get(str(record.get("outcome")))
    if stopped is not None:
        parts.append(stopped)
    parts.append(f"archived {record.get('archived', 0)}")
    parts.append(f"merge: {_CONSOLIDATION_TEXT.get(outcome, outcome)}")
    if outcome in ("ran", "failed"):
        parts.append(
            f"created {record.get('created', 0)}, changed {record.get('changed', 0)}, "
            f"merged away {record.get('merged', 0)}"
        )
    if isinstance(record.get("session_id"), str):
        parts.append(f"session {record['session_id']}")
    if record.get("history_incomplete"):
        parts.append(_INCOMPLETE_HISTORY)
    return "; ".join(parts)


def _trigger_text(record: Mapping[str, Any]) -> str:
    return "started by hand" if record.get("trigger") == "manual" else "scheduled"


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _records(value: Any) -> list[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []

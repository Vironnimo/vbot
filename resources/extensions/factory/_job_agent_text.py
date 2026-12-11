"""Agent-facing texts, Tool schemas, and run prompts for Simplified Factory Jobs."""

from __future__ import annotations

from typing import Any

from ._native_agent_text import _bounded, _data

type Json = dict[str, Any]

TRIGGER_SCHEMA: Json = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "type": {"type": "string", "enum": ["schedule", "webhook"]},
        "title": {"type": "string"},
        "schedule": {"type": "string"},
        "enabled": {"type": "boolean"},
    },
    "required": ["type"],
    "additionalProperties": False,
}

ACTIVATE_LEADER_SCHEMA = {
    "type": "boolean",
    "description": (
        "When creating or editing a Job, request a Project Leader review after each successful "
        "standalone Job Run. "
        "Off by default. Assignment Jobs always report back to their Leader."
    ),
}

JOB_STATUS_TOOL_NAME = "factory_job_status"
LEADER_JOBS_TOOL_NAME = "factory_jobs"

_JOB_STATUS_DESCRIPTION = (
    "Report this Job Run's status and end the turn. Finishing normally marks the Job Run done."
)

_JOB_STATUS_PARAMETERS: Json = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["needs_attention", "failed", "done"],
            "description": (
                "Use needs_attention to pause and ask the user, failed when the job "
                "cannot be completed, or done for a separate dashboard summary."
            ),
        },
        "summary": {
            "type": "string",
            "description": ("1-2 sentence plain-text summary of the outcome for the dashboard."),
        },
        "question": {
            "type": "string",
            "description": (
                "Required for needs_attention. Clear question or approval prompt for the user."
            ),
        },
        "reason": {
            "type": "string",
            "description": (
                "Required for failed; optional context for needs_attention. "
                "Explain what blocked or failed."
            ),
        },
    },
    "required": ["status"],
}

_LEADER_JOBS_DESCRIPTION = "Manage and trigger your Factory's recurring or on-demand jobs."

_LEADER_JOBS_PARAMETERS: Json = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": [
                "list",
                "get",
                "create",
                "update",
                "delete",
                "trigger",
                "runs",
                "cancel",
                "reply",
                "result",
            ],
            "description": (
                "update changes only the fields you send. trigger queues a Job Run. "
                "runs lists recent job runs. cancel stops a queued/running/waiting run. "
                "reply queues a response to a waiting or failed Job Run. "
                "Use result to inspect a Job Run's answer. trigger and reply end your turn."
            ),
        },
        "job_id": {
            "type": "string",
            "description": (
                "Required for update. Identifies a job for get, delete, trigger, or runs."
            ),
        },
        "name": {
            "type": "string",
            "description": (
                "Required for create. Exact job name can identify a job for get, delete, or "
                "trigger or runs when job_id is omitted."
            ),
        },
        "prompt": {
            "type": "string",
            "description": "Required for create. Instructions executed when the job runs.",
        },
        "description": {
            "type": "string",
            "description": ("When to use this job (shown in your job catalog)."),
        },
        "agent_member_id": {
            "type": "string",
            "description": (
                "Factory member id. The default is the Leader. Send an empty string to restore it."
            ),
        },
        "member_id": {
            "type": "string",
            "description": (
                "For trigger: Factory member id, role, or name to run this execution "
                "instead of the job default. Omit to use the job default."
            ),
        },
        "triggers": {
            "type": "array",
            "items": TRIGGER_SCHEMA,
            "description": (
                "Schedule (5-field cron, every <duration>, in <duration>, or ISO timestamp) "
                "or webhook triggers. On update, [] removes all triggers."
            ),
        },
        "enabled": {
            "type": "boolean",
            "description": (
                "Enable automatic triggers (default on create). A manual trigger can still run "
                "a disabled Job."
            ),
        },
        "activate_leader": ACTIVATE_LEADER_SCHEMA,
        "input_note": {
            "type": "string",
            "description": (
                "For trigger: extra context or parameters passed to this run. Each job run "
                "starts in a fresh session without chat history, so include needed context here."
            ),
        },
        "state": {
            "type": "string",
            "enum": ["queued", "running", "needs_attention", "done", "failed", "cancelled"],
            "description": "For runs: filter by run state. Omit to include all states.",
        },
        "run_id": {
            "type": "string",
            "description": "For cancel, reply or result, use the Job Run id from runs or trigger.",
        },
        "attempt": {
            "type": "integer",
            "minimum": 1,
            "description": "For reply, copy the attempt number of the question or failure.",
        },
        "offset": {
            "type": "integer",
            "minimum": 0,
            "description": "For result, pass next_offset to read the next part.",
        },
        "reply": {
            "type": "string",
            "description": "For reply: message sent to resume a needs_attention or failed run.",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 100,
            "description": "For runs: maximum number of runs to return (1-100). Omit for 20.",
        },
    },
    "required": ["action"],
}

JOB_PRIVATE_TOOLS: dict[str, tuple[str, Json]] = {
    JOB_STATUS_TOOL_NAME: (_JOB_STATUS_DESCRIPTION, _JOB_STATUS_PARAMETERS),
    LEADER_JOBS_TOOL_NAME: (_LEADER_JOBS_DESCRIPTION, _LEADER_JOBS_PARAMETERS),
}


def _summarize_triggers(triggers: list[Json]) -> str:
    if not triggers:
        return "manual only"
    parts: list[str] = []
    for trigger in triggers:
        trigger_type = str(trigger.get("type") or "trigger")
        if trigger_type == "schedule":
            schedule = str(trigger.get("schedule") or "").strip()
            label = f"schedule ({schedule})" if schedule else "schedule"
        else:
            label = trigger_type
        if not trigger.get("enabled", True):
            label += " [disabled]"
        parts.append(label)
    return ", ".join(parts)


def format_leader_jobs_context(jobs: list[Json]) -> str:
    """Render a concise catalog of the Factory's jobs for the Leader's context."""
    if not jobs:
        return ""
    lines = ["Factory jobs:"]
    for job in jobs:
        status = "" if job.get("enabled", True) else " [disabled]"
        if job.get("activate_leader"):
            status += " [Leader review]"
        assignee = str(job.get("agent_member_id") or "").strip() or "Leader (default)"
        trigger_summary = _summarize_triggers(list(job.get("triggers") or []))
        line = (
            f"- {job['name']} (id: {job['id']}{status}) | "
            f"assignee: {assignee} | triggers: {trigger_summary}"
        )
        description = str(job.get("description") or "").strip()
        if description:
            single_line = " ".join(description.split())
            if len(single_line) > 200:
                single_line = single_line[:197] + "..."
            line += f" — {single_line}"
        lines.append(line)
    return "\n".join(lines)


def build_job_run_instructions(factory: Json, member: Json, job_run: Json) -> str:
    """Build concise runtime instructions for a Job Run participant."""
    parts = [
        (
            f"You are running a Factory job for Factory {factory.get('name') or factory['id']} "
            f"(run {job_run['id']})."
        ),
        _data("Factory remit", _bounded(factory.get("remit", ""), [4000])),
        _data(
            "Your Factory role and instructions",
            _bounded(
                {key: member.get(key, "") for key in ("id", "name", "role", "instructions")},
                [5000],
            ),
        ),
        (
            "Your final answer completes the job and becomes its dashboard summary. "
            "For a long report, write it in the same message as factory_job_status "
            "with status='done' and a separate 1-2 sentence summary. "
            "If you need user input or approval, use needs_attention with question. "
            "If the job cannot be completed, use failed with reason."
        ),
    ]
    return "\n\n".join(parts)


def build_job_run_message(job_run: Json) -> str:
    """Build the initial prompt message for a Job Run."""
    parts: list[str] = []
    job_name = str(job_run.get("job_name") or "").strip()
    if job_name:
        parts.append(f"Job: {job_name}")
    prompt = str(job_run.get("prompt") or "").strip()
    if prompt:
        parts.append(prompt)
    input_note = str(job_run.get("input_note") or "").strip()
    if input_note:
        parts.append(_data("Input note", _bounded(input_note, [6000])))
    trigger_event = job_run.get("trigger_event")
    if trigger_event is not None:
        parts.append(_data("Trigger event", _bounded(trigger_event, [8000])))
    return "\n\n".join(parts)

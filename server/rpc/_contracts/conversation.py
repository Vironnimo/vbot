"""Canonical RPC envelopes and Extension schemas for conversation domains.

RPC and Extension admission share these fields; explicitly reasoned RPC-only
parameters keep human input and execution grants out of Extension calls. Domain
handlers retain state-dependent checks and value normalization.
"""

from __future__ import annotations

from core.chat.content_blocks import FILE_MENTION_STATUSES

from . import agents, skills
from .agents import (
    _ID,
    _STRINGS,
    _TEMPERATURE,
    _THINKING,
    _TOP_P,
    COMPACTION_POLICY,
)
from .agents import AGENT_FIELDS as AGENT_FIELDS
from .agents import OPERATOR_AGENT_FIELDS as OPERATOR_AGENT_FIELDS
from .agents import PERMISSION_RULES as PERMISSION_RULES
from .agents import TOOL_ACCESS as TOOL_ACCESS
from .agents import TOOL_LOADING as TOOL_LOADING
from .common import (
    ServiceDefinition,
    array,
    boolean,
    enum,
    integer,
    nonempty,
    nullable,
    obj,
    params,
    service,
    string,
)

_AGENT = nonempty("Identity Agent id, or a Project Team address such as coder@my-project.")
_ADDRESS = {"agent_id": _AGENT, "session_id": _ID}
_ADDRESS_REQUIRED = ("agent_id", "session_id")
_SESSION_OVERRIDE_FIELDS = {
    "model": nonempty("Configured Model binding."),
    "temperature": _TEMPERATURE,
    "top_p": _TOP_P,
    "thinking_effort": _THINKING,
}
_SESSION_FILTERS = {
    name: boolean()
    for name in (
        "include_subagents",
        "include_memory_reflections",
        "include_skill_reflections",
        "include_cron",
        "include_channels",
        "split_pinned",
    )
}
_LIST_TIMESTAMP = {**string("Canonical UTC timestamp from next_cursor."), "format": "date-time"}
_PINNED_POSITION = obj(
    {**_ADDRESS, "pinned_at": _LIST_TIMESTAMP},
    ("pinned_at", *_ADDRESS_REQUIRED),
)
_LIST_CURSOR = {
    "oneOf": [
        obj(
            {**_ADDRESS, "last_activity_at": _LIST_TIMESTAMP, "pinned": _PINNED_POSITION},
            ("last_activity_at", *_ADDRESS_REQUIRED),
        ),
        obj({"pinned": _PINNED_POSITION}, ("pinned",)),
    ]
}
_INSPECTION_CURSOR = obj(
    {
        "history_id": _ID,
        "generation": _ID,
        "revision": integer(0),
        "summary": boolean(),
        "run_id": nullable(_ID),
        "before": integer(0),
        "floor_sequence": integer(0),
    },
    ("history_id", "generation", "revision", "summary", "run_id", "before", "floor_sequence"),
)
_HISTORY_FIELDS = {
    "agent_id": _AGENT,
    "session_id": nullable(_ID),
    "include_summary_state": boolean(
        "Include whole-Session usage and Context on an older page (default true)."
    ),
    "include_inherited": boolean(
        "Include the history inherited from a fork's source (default true)."
    ),
    "limit": nullable(integer(1, 500)),
    "before": nullable(_ID),
    "after": nullable(_ID),
}
_CONTENT_BLOCK = {
    "oneOf": [
        obj({"type": enum("text"), "text": string()}, ("type", "text")),
        obj(
            {
                "type": enum("media"),
                "attachment_id": string(),
                "filename": string(),
                "media_type": string(),
                "image_reference": nullable(integer(1)),
                "transcription": nullable(nonempty()),
            },
            ("type", "attachment_id", "filename", "media_type"),
        ),
        obj(
            {
                "type": enum("file"),
                "attachment_id": string(),
                "filename": string(),
                "media_type": string(),
            },
            ("type", "attachment_id", "filename", "media_type"),
        ),
        {
            **obj(
                {
                    "type": enum("file_mention"),
                    "path": string(),
                    "status": enum(*FILE_MENTION_STATUSES),
                    "text": nullable(string()),
                    "size_bytes": nullable(integer()),
                },
                ("type", "path", "status"),
            ),
            "if": {"properties": {"status": {"const": "inlined"}}},
            "then": {"required": ["text"], "properties": {"text": string()}},
            "else": {"properties": {"text": {"type": "null"}}},
        },
    ]
}
_CHAT_INPUT = params(
    {**_ADDRESS, "content": {"anyOf": [nonempty(), array(_CONTENT_BLOCK)]}},
    (*_ADDRESS_REQUIRED, "content"),
)

SERVICE_DEFINITIONS: tuple[ServiceDefinition, ...] = (
    *agents.SERVICE_DEFINITIONS,
    service(
        "session.list",
        "query",
        {
            **params(
                {
                    "agent_id": _AGENT,
                    "agent_ids": {**_STRINGS, "maxItems": 100},
                    "parent_session_id": nullable(_ID),
                    "parent_agent_id": nullable(_AGENT),
                    "working_project_id": nullable(_ID),
                    "limit": nullable(integer(1, 100)),
                    "cursor": nullable(_LIST_CURSOR),
                    "required_session": nullable(obj(_ADDRESS, _ADDRESS_REQUIRED)),
                    **_SESSION_FILTERS,
                }
            ),
            "if": {
                "required": ["cursor"],
                "properties": {"cursor": {"type": "object", "required": ["pinned"]}},
            },
            "then": {
                "required": ["split_pinned"],
                "properties": {"split_pinned": {"const": True}},
            },
            "allOf": [
                {"not": {"required": pair}}
                for pair in (
                    ["agent_id", "agent_ids"],
                    ["agent_id", "working_project_id"],
                    ["agent_ids", "working_project_id"],
                )
            ],
        },
        ("sessions", "runs"),
        "Page Session summaries with canonical address and source filters.",
    ),
    service(
        "session.project_groups",
        "query",
        params({"limit": nullable(integer(1, 20)), **_SESSION_FILTERS}),
        ("sessions", "projects", "runs"),
        "Read recent Sessions grouped by Working Project.",
    ),
    service(
        "session.activity_list",
        "query",
        params({"agent_ids": _STRINGS}, ("agent_ids",)),
        ("sessions", "runs"),
        "Read completion activity for a batch of Agent addresses.",
    ),
    service(
        "session.get",
        "query",
        params(_ADDRESS, _ADDRESS_REQUIRED),
        ("sessions",),
        "Read one exact Session's summary, or null when it does not exist.",
    ),
    service(
        "session.show",
        "query",
        params(
            {
                "session_id": _ID,
                "agent_id": nullable(_AGENT),
                "summary": boolean(),
                "cursor": nullable(_INSPECTION_CURSOR),
                "limit": nullable(integer(1, 100)),
                "run_id": nullable(_ID),
                "entry": nullable(integer(0)),
                "offset": nullable(integer(0)),
            },
            ("session_id",),
        ),
        ("sessions", "runs"),
        "Inspect a Session transcript; ambiguous Session ids require the Agent address.",
    ),
    service(
        "session.change_stats",
        "query",
        params({**_ADDRESS, "include_subagents": boolean()}, _ADDRESS_REQUIRED),
        ("sessions", "runs"),
        "Read file-change totals for a Session and optionally its Sub-Agents.",
    ),
    service(
        "session.create",
        "execute",
        params(
            {
                "agent_id": _AGENT,
                "session_id": nullable(_ID),
                "make_current": boolean(),
                "working_project_id": nullable(_ID),
                "agent_overrides": nullable(obj(_SESSION_OVERRIDE_FIELDS)),
            },
            ("agent_id",),
        ),
        ("sessions", "agents"),
        "Create a Session without granting Computer execution access.",
    ),
    service(
        "session.delete",
        "execute",
        params({**_ADDRESS, "permanent": boolean()}, _ADDRESS_REQUIRED),
        ("sessions", "agents", "archive"),
        "Archive an idle, unreferenced Session; optionally purge it.",
    ),
    service(
        "session.fork",
        "execute",
        params({**_ADDRESS, "target_agent_id": nullable(_AGENT)}, _ADDRESS_REQUIRED),
        ("sessions",),
        "Fork a Session, optionally into another Agent, preserving fork provenance.",
    ),
    service(
        "session.rename",
        "execute",
        params({**_ADDRESS, "title": string()}, _ADDRESS_REQUIRED),
        ("sessions",),
        "Set the Session title; empty or absent title restores automatic naming.",
    ),
    service(
        "session.set_pinned",
        "execute",
        params({**_ADDRESS, "pinned": boolean()}, (*_ADDRESS_REQUIRED, "pinned")),
        ("sessions",),
        "Pin or unpin a Session for all accessors.",
    ),
    service(
        "session.set_fast_mode",
        "execute",
        params({**_ADDRESS, "enabled": boolean()}, (*_ADDRESS_REQUIRED, "enabled")),
        ("sessions",),
        "Set the speed preference for subsequent Runs in this Session.",
    ),
    service(
        "session.set_agent_overrides",
        "execute",
        params(
            {
                **_ADDRESS,
                "agent_overrides": {
                    **obj(
                        {key: nullable(value) for key, value in _SESSION_OVERRIDE_FIELDS.items()}
                    ),
                    "minProperties": 1,
                },
                "remember": boolean(),
                "expected_model": nullable(
                    nonempty("Exact Session Model binding. Null requires an unconfigured Model.")
                ),
                "expected_thinking_effort": nullable(_THINKING),
                "expected_generation_id": nonempty("Session generation the user opened."),
            },
            (*_ADDRESS_REQUIRED, "agent_overrides"),
        ),
        ("sessions", "agents", "projects"),
        "Set Session Model settings; null clears a field and remember also saves Agent defaults.",
    ),
    service(
        "session.set_compaction_policy",
        "execute",
        params({**_ADDRESS, "policy": nullable(COMPACTION_POLICY)}, _ADDRESS_REQUIRED),
        ("sessions",),
        "Replace the full Session Compaction Policy; null or omission clears it.",
    ),
    service(
        "session.link_channel",
        "execute",
        params(
            {**_ADDRESS, "channel_id": _ID, "platform_conv_id": _ID},
            (*_ADDRESS_REQUIRED, "channel_id", "platform_conv_id"),
        ),
        ("sessions", "channels"),
        "Link an Identity Agent's Session to its Channel conversation.",
    ),
    service(
        "session.mark_read",
        "execute",
        {
            **params(
                {
                    **_ADDRESS,
                    "run_id": _ID,
                    "run_ids": {**_STRINGS, "minItems": 1, "maxItems": 200},
                    "through": _ID,
                },
                _ADDRESS_REQUIRED,
            ),
            "oneOf": [
                {"required": ["run_id"]},
                {"required": ["run_ids"]},
                {"required": ["through"]},
            ],
        },
        ("sessions",),
        "Acknowledge completed Runs by exact id or through a displayed Run.",
    ),
    service(
        "session.notification_status",
        "query",
        params({**_ADDRESS, "run_id": _ID}, (*_ADDRESS_REQUIRED, "run_id")),
        ("sessions", "runs", "cron"),
        "Check whether a completed Run is eligible for notification.",
    ),
    service(
        "session.notification_policy",
        "execute",
        params(
            {**_ADDRESS, "policy": enum("all", "errors", "muted")}, (*_ADDRESS_REQUIRED, "policy")
        ),
        ("sessions",),
        "Set a Session's notification policy.",
    ),
    service(
        "chat.commands",
        "query",
        params(
            {
                "agent_id": _AGENT,
                "session_id": nullable(_ID),
                "working_project_id": nullable(_ID),
                "reply_surface": enum("webui", "tui", "cli"),
            }
        ),
        ("skills", "agents", "projects", "extensions"),
        "List available Slash Commands and Skill suggestions for a Session or draft.",
    ),
    service(
        "chat.history",
        "query",
        params(_HISTORY_FIELDS, ("agent_id",)),
        ("sessions", "runs"),
        "Read paged Chat History with canonical continuation cursors.",
    ),
    service(
        "chat.timeline",
        "query",
        params({**_HISTORY_FIELDS, "child_limit": nullable(integer(0, 200))}, ("agent_id",)),
        ("sessions", "runs"),
        "Read the presented Chat timeline and optional Tool children.",
    ),
    service(
        "chat.search",
        "query",
        params(
            {
                **_ADDRESS,
                "query": {**nonempty(), "maxLength": 256},
                "include_inherited": _HISTORY_FIELDS["include_inherited"],
                "limit": integer(1, 200),
                "cursor": obj(
                    {"scope": _ID, "time": _ID, "key": integer(1), "end": integer(0)},
                    ("scope", "time", "key", "end"),
                ),
            },
            (*_ADDRESS_REQUIRED, "query"),
        ),
        ("sessions",),
        "Search the displayed Session for User and Assistant messages, newest first.",
    ),
    service(
        "chat.timeline_children",
        "query",
        params(
            {
                **_ADDRESS,
                "run_id": _ID,
                "before": _ID,
                "history_generation": _ID,
                "limit": nullable(integer(1, 200)),
            },
            (*_ADDRESS_REQUIRED, "run_id", "before", "history_generation"),
        ),
        ("sessions", "runs"),
        "Page a Run's timeline children against an exact History generation.",
    ),
    service(
        "chat.tool_call",
        "query",
        params(
            {**_ADDRESS, "run_id": _ID, "tool_id": _ID, "history_generation": _ID},
            (*_ADDRESS_REQUIRED, "run_id", "tool_id", "history_generation"),
        ),
        ("sessions", "runs"),
        "Read the full arguments and result of a timeline Tool row.",
    ),
    service(
        "chat.run_result",
        "query",
        params(
            {**_ADDRESS, "run_id": _ID, "include_live": boolean()}, (*_ADDRESS_REQUIRED, "run_id")
        ),
        ("sessions", "runs"),
        "Read the final response of an exact Run or its live events when requested.",
    ),
    service(
        "chat.reflections",
        "query",
        params(_ADDRESS, _ADDRESS_REQUIRED),
        ("sessions", "runs"),
        "Read Reflection Runs associated with a Session.",
    ),
    service(
        "chat.send",
        "execute",
        _CHAT_INPUT,
        ("sessions", "runs"),
        "Submit nonhuman SYSTEM input to an existing idle Session and await its result; "
        "no commands.",
    ),
    service(
        "chat.stream",
        "execute",
        _CHAT_INPUT,
        ("sessions", "runs"),
        "Start nonhuman SYSTEM input in an existing idle Session and return its Run; no commands.",
    ),
    service(
        "chat.cancel",
        "execute",
        params(
            {"run_id": _ID, "reason": nullable({**_ID, "not": enum("user", "parent_agent")})},
            ("run_id",),
        ),
        ("runs", "sessions"),
        "Cancel an active Run by id.",
    ),
    service(
        "chat.stop_all",
        "execute",
        params(_ADDRESS, _ADDRESS_REQUIRED),
        ("runs", "sessions", "commands", "terminals"),
        "Stop all work in a Session and its Sub-Agent tree.",
    ),
    service(
        "chat.work",
        "query",
        params(_ADDRESS, _ADDRESS_REQUIRED),
        ("runs", "sessions", "commands", "terminals"),
        "Inspect stoppable work in a Session subtree.",
    ),
    service(
        "chat.command_output",
        "query",
        params({"session_id": _ID, "command_id": _ID}, ("session_id", "command_id")),
        ("commands",),
        "Read recent clean output and status of a Session background command.",
    ),
    service(
        "chat.control_run",
        "execute",
        {
            **params(
                {
                    **_ADDRESS,
                    "run_id": _ID,
                    "action": enum("compact", "background_tool"),
                    "tool_call_id": _ID,
                },
                (*_ADDRESS_REQUIRED, "run_id", "action"),
            ),
            "if": {"properties": {"action": {"const": "background_tool"}}},
            "then": {"required": ["tool_call_id"]},
            "else": {"not": {"required": ["tool_call_id"]}},
        },
        ("runs", "sessions"),
        "Request compaction or move an active Tool call into the background.",
    ),
    service(
        "chat.queue_list",
        "query",
        params(_ADDRESS, _ADDRESS_REQUIRED),
        ("queue", "runs"),
        "List public queued input for an exact Session.",
    ),
    service(
        "chat.queue_remove",
        "execute",
        params({**_ADDRESS, "item_id": _ID}, (*_ADDRESS_REQUIRED, "item_id")),
        ("queue", "runs"),
        "Remove public queued input unless steering is already in flight.",
    ),
    service(
        "chat.queue_steer",
        "execute",
        params({**_ADDRESS, "item_id": _ID}, (*_ADDRESS_REQUIRED, "item_id")),
        ("queue", "runs"),
        "Deliver existing queued input into its active Run without changing its provenance.",
    ),
    service(
        "subagent.inspect",
        "query",
        params({**_ADDRESS, "id": _ID}, (*_ADDRESS_REQUIRED, "id")),
        ("sessions", "runs"),
        "Inspect Sub-Agent work identified within its parent Session.",
    ),
    service(
        "subagent.tree",
        "query",
        params(_ADDRESS, _ADDRESS_REQUIRED),
        ("sessions", "runs"),
        "List a Session's current Sub-Agent descendants breadth first.",
    ),
    service(
        "tool.list",
        "query",
        params(),
        ("extensions", "settings"),
        "List registered public Tools with readiness and configuration annotations.",
    ),
    *skills.SERVICE_DEFINITIONS,
)

# These fields belong to the Accessor envelope, but must never be exposed by the
# Extension facade. Every exception is explicit so new shared fields become
# visible to Extensions without maintaining a second accepted-field list.
_CHAT_RPC_ONLY_FIELDS = {
    "content_mode": "Accessors may explicitly send a message or invoke a Slash Command.",
    "new_session": (
        "Extensions submit SYSTEM input to existing Sessions; "
        "Accessors own human new-Session admission."
    ),
    "input_origin": (
        "Speech and live-voice provenance describes human Accessor input, "
        "not Extension SYSTEM input."
    ),
    "file_mentions": (
        "Accessor file mentions snapshot files into human input; "
        "Extensions supply explicit content."
    ),
    "expected_file_root": "Binds a human file selection to its files.list working location.",
    "reply_surface": (
        "Accessor response routing must not turn Extension SYSTEM input "
        "into a human command surface."
    ),
    "widget_states": (
        "Widget return state records a human interaction and cannot be claimed by an Extension."
    ),
    "ui_context": "Only the human Accessor can attach its current view to a specialist Session.",
    "expected_generation_id": "Binds Accessor input to the Session generation the user opened.",
    "input_id": (
        "Durable Accessor input receipts belong to human submission; "
        "Extension SYSTEM Runs use their own admission."
    ),
}
RPC_ONLY_FIELDS: dict[str, dict[str, str]] = {
    **agents.RPC_ONLY_FIELDS,
    "chat.send": dict(_CHAT_RPC_ONLY_FIELDS),
    "chat.stream": {
        **_CHAT_RPC_ONLY_FIELDS,
        "steer": "Live voice can select a correction for steering at human input admission.",
    },
    "chat.timeline": {
        "refresh_compaction_policy": "Accessors can refresh the Policy without new messages.",
        "include_reflections": "Accessors can load outcomes separately via chat.reflections.",
    },
    "chat.stop_all": {
        "expected_generation_id": "Binds an Accessor's Stop all to the Session the user opened."
    },
    "session.create": {
        "ssh_directory": "Only the operator may select an SSH working directory.",
        "execution": (
            "Computer execution grants require an authenticated human principal; "
            "Extensions cannot create grants."
        ),
    },
    "session.list": {"compact": "Accessors can share Compaction Policy across rows."},
    "session.change_stats": {
        "include_files": "Accessors can omit per-file details while Changes is folded.",
        "cursor": "Accessors can continue the file list when Changes is expanded.",
    },
    "session.project_groups": {"compact": "Accessors can share Compaction Policy across rows."},
    **skills.RPC_ONLY_FIELDS,
}

SERVICE_EXCLUSIONS = {
    "session.create_app_chat": "The WebUI starts a user-facing specialist conversation.",
    "session.create_side_chat": "The side-chat composer opens a fork for its first send.",
    "chat.cancel_tool_call": (
        "Tool cancellation sets human-stop authority and user-cancelled Tool results; "
        "Extensions use neutral Run cancellation instead."
    ),
    **skills.SERVICE_EXCLUSIONS,
    "session.set_execution": "Computer execution grants require an authenticated human principal.",
    "chat.edit": "Replaces human input and submits a human rerun; Extensions use SYSTEM input.",
    "chat.retry": "Only the operator can manually resume an unfinished turn.",
    "chat.queue_update": "Edits human content while retaining human provenance; accessor-only.",
    "chat.stop_command": "Records a user stop and delivers a user-stop notice; accessor-only.",
    "subagent.stop": "Stops the operator's selected Sub-Agent work with user authority.",
    **agents.SERVICE_EXCLUSIONS,
}

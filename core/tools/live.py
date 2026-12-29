"""The Live Tools: how the Agents of a Live voice call operate vBot.

A voice Agent talking about one working Session uses ``live_session`` or
``vbot_request``. In an operator call, the voice Agent and its backend Agent
can look at what runs, start and steer Agents and coding agents, and show
things in the app.

The call binds the voice Session and any backend Session to its
:class:`LiveToolHost` in :class:`LiveToolHosts`. Handlers find the host by
the calling Session. Operator Tools pass arguments through for the host to
interpret. Voice Tools validate requests before handing them on.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from core.tools._argument_repair import load_json_value
from core.tools._tool_results import tool_failure
from core.tools.availability import TOOL_ACTIVATION_SESSION_GRANT, TOOL_CONSTRAINT_LIVE_CALL
from core.tools.call_syntax import SpellingAliases, normalize_call_arguments
from core.tools.contracts import ToolContractError, compile_tool_contract
from core.tools.tools import ToolContext, ToolDisplay, ToolDisplayField, ToolRegistry

JsonObject = dict[str, Any]

TOOL_OVERVIEW = "overview"
TOOL_START_AGENT_SESSION = "start_agent_session"
TOOL_START_CODING_TERMINAL = "start_coding_terminal"
TOOL_SEND_MESSAGE = "send_message"
TOOL_READ_OUTPUT = "read_output"
TOOL_STOP = "stop"
TOOL_OPEN = "open"
TOOL_MANAGE_TERMINALS = "manage_terminals"
TOOL_END_CALL = "end_call"
LIVE_TOOL_NAMES = (
    TOOL_OVERVIEW,
    TOOL_START_AGENT_SESSION,
    TOOL_START_CODING_TERMINAL,
    TOOL_SEND_MESSAGE,
    TOOL_READ_OUTPUT,
    TOOL_STOP,
    TOOL_OPEN,
    TOOL_MANAGE_TERMINALS,
    TOOL_END_CALL,
)
# Live Tools that only look; every other Live Tool can change something.
LIVE_READ_ONLY_TOOLS = frozenset({TOOL_OVERVIEW, TOOL_READ_OUTPUT})
# The voice Agent's line to the backend Agent; offered only while a call uses it.
TOOL_VBOT_REQUEST = "vbot_request"
# A call focused on an Agent's Session grants this Tool instead of the operator Tools.
TOOL_LIVE_SESSION = "live_session"
LIVE_TOOL_FAMILY = "live"

# The coding programs start_coding_terminal starts (``server/live/_programs.py``).
LIVE_CODING_PROGRAMS = ("codex", "claude")
MAX_LIVE_COUNT = 10
MAX_LIVE_TEXT_CHARS = 16_000
MAX_LIVE_NAME_CHARS = 80
# Views open can show a thing in, by the kind of thing.
TARGET_VIEWS = ("chat", "terminals", "agents", "projects")
# Every view open can switch to.
LIVE_VIEWS = (*TARGET_VIEWS, "calendar", "cron", "skills", "settings", "statistics", "logs")
LIVE_KEYS = ("enter", "escape", "tab", "up", "down", "left", "right", "ctrl-c")
LIVE_TERMINAL_ACTIONS = (
    "maximize",
    "restore",
    "key",
    "close",
    "reorder",
    "create_group",
    "rename_group",
    "delete_group",
)

# Agent-facing: the result of a Live Tool called while no call runs.
_NO_CALL = (
    "This Tool works only during a Live voice call, and none is running for this Session. "
    "Nothing was done."
)


class LiveToolHost(Protocol):
    """The running call a Session's Live Tool calls reach.

    ``run_live_tool`` runs one Live Tool by its name with the validated
    ``live_session`` action or the original operator arguments. Failures come back
    as a failure envelope naming the next valid call. ``vbot_request`` answers
    one request of the voice Agent; *request* is ``None`` when the Model sent
    none, and the answer is then taken from the conversation.
    """

    async def run_live_tool(self, name: str, arguments: Any) -> JsonObject: ...

    async def vbot_request(self, request: str | None) -> JsonObject: ...


class LiveToolHosts:
    """Which running call each Session's Live Tool calls reach."""

    def __init__(self) -> None:
        self._hosts: dict[str, LiveToolHost] = {}

    def bind(self, session_id: str, host: LiveToolHost) -> None:
        self._hosts[session_id] = host

    def unbind(self, session_id: str, host: LiveToolHost) -> None:
        """Forget *session_id*'s host, unless another call bound it since."""
        if self._hosts.get(session_id) is host:
            del self._hosts[session_id]

    def get(self, session_id: str) -> LiveToolHost | None:
        return self._hosts.get(session_id)


# Agent-facing: one-line summaries for Tools whose description's first sentence
# is too long to list them by.
_SUMMARIES = {
    TOOL_OVERVIEW: (
        "Show what is going on in vBot: Agents, Projects, running and recently finished "
        "Sessions, and coding Terminals."
    ),
    TOOL_VBOT_REQUEST: (
        "Hand one request to vBot, which operates the app for the user; its result arrives "
        "later as this Tool's output."
    ),
}

# A Live Tool row shows what the call acts on, else the task or text it passes on.
_LIVE_TOOL_DISPLAY = ToolDisplay(
    primary_candidates=(
        ToolDisplayField("target"),
        ToolDisplayField("agent"),
        ToolDisplayField("program"),
        ToolDisplayField("view"),
        ToolDisplayField("task", quote=True),
        ToolDisplayField("text", quote=True),
    )
)


def register_live_tools(registry: ToolRegistry, hosts: LiveToolHosts) -> None:
    """Register the Live Tools and the two call-specific voice Tools."""
    for definition in live_tool_definitions():
        registry.register(
            definition["name"],
            definition["description"],
            definition["parameters"],
            _live_tool_handler(hosts),
            summary=_SUMMARIES.get(definition["name"]),
            family=LIVE_TOOL_FAMILY,
            display=_LIVE_TOOL_DISPLAY,
            result_schema={"type": "object"},
            constraints=(TOOL_CONSTRAINT_LIVE_CALL,),
            open_input_schema=True,
            handler_validates_arguments=True,
            coerce_arguments=False,
        )
    request = vbot_request_definition()
    registry.register(
        request["name"],
        request["description"],
        request["parameters"],
        _vbot_request_handler(hosts),
        summary=_SUMMARIES[TOOL_VBOT_REQUEST],
        family=LIVE_TOOL_FAMILY,
        display=ToolDisplay(primary_candidates=(ToolDisplayField("request", quote=True),)),
        result_schema={"type": "object", "required": ["content"]},
        catalog_visible=False,
        constraints=(TOOL_CONSTRAINT_LIVE_CALL,),
        open_input_schema=True,
        handler_validates_arguments=True,
        coerce_arguments=False,
    )
    _register_live_session(registry, hosts)


def _register_live_session(registry: ToolRegistry, hosts: LiveToolHosts) -> None:
    parameters = _object(
        {
            "action": _text(
                "ask sends a task, question or answer to the Agent. "
                "steer sends a correction. Both steer ongoing work. "
                "Use queue only when the user explicitly wants a separate task after ongoing work. "
                "It starts now if idle. "
                "status reads progress and recent messages without sending anything. "
                "stop cancels current work only on explicit request. "
                "switch changes the Session you are talking to. "
                "end_call hangs up and leaves work running.",
                enum=["ask", "steer", "queue", "status", "stop", "switch", "end_call"],
            ),
            "text": _text(
                "For ask, steer or queue, send only the intended message in the user's words.",
                minLength=1,
                maxLength=MAX_LIVE_TEXT_CHARS,
            ),
            "target": _text(
                "For switch, give the Agent name, Session title or previous to return.",
                minLength=1,
                maxLength=MAX_LIVE_TEXT_CHARS,
            ),
        },
        required=["action"],
    )
    # Keep the Provider schema flat. Enforce the closed set locally before an
    # unexpected target or instruction could be discarded by a voice action.
    contract = compile_tool_contract(
        name=TOOL_LIVE_SESSION, input_schema={**parameters, "additionalProperties": False}
    )
    aliases = SpellingAliases(
        {
            "text": ("message", "request", "task", "content"),
            "target": ("agent", "session", "session_title"),
        }
    )

    def normalize(arguments: Any) -> Any:
        value = normalize_call_arguments(
            contract,
            arguments,
            enum_fields=("action",),
            field_aliases=aliases,
            empty_as_omitted=("text", "target"),
        )
        contract.validate_arguments(value)
        action = value["action"]
        if action in ("ask", "steer", "queue"):
            if "target" in value:
                raise ToolContractError(
                    "Nothing was sent. Switch to the intended Session first, "
                    "then send the message without target."
                )
            if not value.get("text", "").strip():
                raise ToolContractError(
                    f"Nothing was sent. For {action}, put the message for the Agent in text."
                )
        elif action == "switch":
            if "text" in value or not value.get("target", "").strip():
                raise ToolContractError(
                    "Nothing changed. For switch, give only target with the Agent name, "
                    "Session title or previous. Send any message after switching."
                )
        elif "text" in value or "target" in value:
            raise ToolContractError(f"Nothing was done. For {action}, send only action.")
        return value

    registry.register(
        TOOL_LIVE_SESSION,
        "Work with the Agent in the current Session or switch the conversation.",
        parameters,
        _live_tool_handler(hosts),
        family=LIVE_TOOL_FAMILY,
        display=ToolDisplay(
            primary_candidates=(
                ToolDisplayField("target"),
                ToolDisplayField("text", quote=True),
                ToolDisplayField("action"),
            )
        ),
        result_schema={"type": "object", "required": ["content"]},
        catalog_visible=False,
        # Even a Live Agent with All access needs the call's explicit grant.
        activation=TOOL_ACTIVATION_SESSION_GRANT,
        constraints=(TOOL_CONSTRAINT_LIVE_CALL,),
        open_input_schema=True,
        argument_normalizer=normalize,
        parallel_safe=False,
    )


def _live_tool_handler(hosts: LiveToolHosts) -> Callable[..., Any]:
    async def handle(context: ToolContext, arguments: Any) -> JsonObject:
        host = hosts.get(context.session_id or "")
        if host is None:
            return tool_failure("no_live_call", _NO_CALL)
        result = await host.run_live_tool(context.tool_name, arguments)
        if (
            (
                context.tool_name == TOOL_END_CALL
                or (context.tool_name == TOOL_LIVE_SESSION and arguments["action"] == TOOL_END_CALL)
            )
            and result.get("ok") is True
            and context.request_turn_end_hook is not None
        ):
            context.request_turn_end()
        return result

    return handle


def _vbot_request_handler(hosts: LiveToolHosts) -> Callable[..., Any]:
    async def handle(context: ToolContext, arguments: Any) -> JsonObject:
        host = hosts.get(context.session_id or "")
        if host is None:
            return tool_failure("no_live_call", _NO_CALL)
        if isinstance(arguments, str):
            if arguments.lstrip().startswith(("{", "[")):
                try:
                    arguments = load_json_value(arguments)
                except ValueError:
                    arguments = None
            else:
                arguments = {"request": arguments}
        if arguments == {}:
            # Native voice delegations can hand on the conversation without explicit wording.
            return await host.vbot_request(None)
        if (
            not isinstance(arguments, dict)
            or set(arguments) != {"request"}
            or not isinstance(arguments["request"], str)
        ):
            return tool_failure(
                "invalid_arguments",
                'Nothing was handed on. Send {"request":"<the request>"} '
                "with the exact names and wording.",
            )
        text = arguments["request"]
        if not text.strip():
            return tool_failure(
                "invalid_arguments",
                "Nothing was handed on. The request is blank. Send the user's exact wording.",
            )
        if len(text) > MAX_LIVE_TEXT_CHARS:
            return tool_failure(
                "invalid_arguments",
                "Nothing was handed on. Send one request of at most "
                f"{MAX_LIVE_TEXT_CHARS} characters.",
            )
        return await host.vbot_request(text)

    return handle


_TARGET_DESCRIPTION = (
    "The Session or Terminal: its ref (such as s2 or t1), or an Agent name when that Agent has "
    "one clear Session."
)


def vbot_request_definition() -> JsonObject:
    """A fresh definition of the voice Agent's request Tool."""
    return {
        "name": TOOL_VBOT_REQUEST,
        "description": (
            "Hand a request to vBot to start or steer Agents and coding Terminals, send messages, "
            "read or summarize Sessions and Terminals, stop work, or show things in the app. "
            "Keep talking with the user while you wait. Follow-up requests can steer ongoing work "
            "and share its result. Report changes only when the result confirms them."
        ),
        "parameters": _object(
            {
                "request": _text(
                    "The user's request, passed on faithfully with exact names and wording.",
                    minLength=1,
                    maxLength=MAX_LIVE_TEXT_CHARS,
                )
            },
            required=["request"],
        ),
    }


def live_tool_definitions() -> list[JsonObject]:
    """Fresh definitions of the Live Tools, in ``LIVE_TOOL_NAMES`` order."""
    return [
        {
            "name": TOOL_OVERVIEW,
            "description": (
                "Show the app's selection, available Agents and Projects, running or recently "
                "finished Sessions, and coding Terminals. Use the returned Session and Terminal "
                "refs in other calls."
            ),
            "parameters": _object(
                {
                    "agent": _text(
                        "Show only this Agent's Sessions: its name as listed. Omit it for the "
                        "full overview."
                    )
                }
            ),
        },
        {
            "name": TOOL_START_AGENT_SESSION,
            "description": (
                "Start background Chat Sessions at a vBot Agent, all with the same task. Each "
                "appears in the sidebar and sends an update when its Run finishes. Codex and "
                "Claude Code run in coding Terminals."
            ),
            "parameters": _object(
                {
                    "agent": _text("The Agent's name, as overview lists it.", minLength=1),
                    "task": _text(
                        "The task in the user's words.",
                        minLength=1,
                        maxLength=MAX_LIVE_TEXT_CHARS,
                    ),
                    "count": _count("How many Sessions to start with this task."),
                    "project": _text(
                        "For an Agent of a Project's team that overview does not list: that "
                        "Project's name. Omit it for the Agents overview lists."
                    ),
                },
                required=["agent", "task"],
            ),
        },
        {
            "name": TOOL_START_CODING_TERMINAL,
            "description": (
                "Start the coding agent Codex or Claude Code in new Terminals and type the task "
                "into each once it is ready. vBot Agents run in Sessions."
            ),
            "parameters": _object(
                {
                    "program": _text(
                        "codex for Codex, claude for Claude Code.", enum=list(LIVE_CODING_PROGRAMS)
                    ),
                    "task": _text(
                        "The task to type in, in the user's words. Omit it to only start the "
                        "program.",
                        maxLength=MAX_LIVE_TEXT_CHARS,
                    ),
                    "folder": _text(
                        "A Project name or an existing absolute folder path. Omit it to use the "
                        "selected Project's folder."
                    ),
                    "count": _count("How many Terminals to start with this task."),
                },
                required=["program"],
            ),
        },
        {
            "name": TOOL_SEND_MESSAGE,
            "description": (
                "Send the user's answer or follow-up to an existing Session or coding Terminal. "
                "Sessions receive literal text, including a leading slash. Terminals pass the "
                "text to the running Codex or Claude Code program."
            ),
            "parameters": _object(
                {
                    "target": _text(_TARGET_DESCRIPTION, minLength=1),
                    "text": _text(
                        "The message, in the user's words.",
                        minLength=1,
                        maxLength=MAX_LIVE_TEXT_CHARS,
                    ),
                },
                required=["target", "text"],
            ),
        },
        {
            "name": TOOL_READ_OUTPUT,
            "description": (
                "Read the latest messages of a Session or the screen of a coding Terminal. "
                "With an Agent name and no running or recent Session, read its latest Session."
            ),
            "parameters": _object(
                {"target": _text(_TARGET_DESCRIPTION, minLength=1)}, required=["target"]
            ),
        },
        {
            "name": TOOL_STOP,
            "description": (
                "Cancel a Session's active Run or interrupt a coding Terminal. The Session or "
                "Terminal stays open for new messages."
            ),
            "parameters": _object(
                {"target": _text(_TARGET_DESCRIPTION, minLength=1)}, required=["target"]
            ),
        },
        {
            "name": TOOL_OPEN,
            "description": (
                "Show something in the vBot app: a Session, a Terminal or Terminal group, an "
                "Agent's page, a Project's page, or one of the app's views."
            ),
            "parameters": _object(
                {
                    "target": _text(
                        "What to show: a Session or Terminal ref, a Terminal group name, an "
                        "Agent name (opens its latest Session if it has one), or a Project name. "
                        "Omit it to open a view."
                    ),
                    "view": _text(
                        "Without a target, the view to open. With a target, the kind of thing "
                        "it names: chat (a Session, or an Agent's latest Session: use this when "
                        "the user wants to see an Agent or its chat), terminals (a Terminal or "
                        "group), agents (an Agent's settings page, only when the user asks for "
                        "that page or its settings), projects (a Project's page).",
                        enum=list(LIVE_VIEWS),
                    ),
                }
            ),
        },
        {
            "name": TOOL_MANAGE_TERMINALS,
            "description": (
                "Arrange Terminals and their groups, close a Terminal, or press a key in Codex "
                "or Claude Code."
            ),
            "parameters": _object(
                {
                    "action": _text(
                        "maximize shows one Terminal alone; restore returns to the group layout. "
                        "close stops and removes the Terminal; use it only when the user asks "
                        "to close it. Group actions manage the user's own groups; delete_group "
                        "keeps their Terminals.",
                        enum=list(LIVE_TERMINAL_ACTIONS),
                    ),
                    "target": _text(
                        "For maximize, key and close: the Terminal ref (such as t1). For "
                        "rename_group and delete_group: the group name. For reorder, omit it "
                        "to use the listed Terminals' group."
                    ),
                    "key": _text(
                        "Required for key: the key to press.",
                        enum=list(LIVE_KEYS),
                    ),
                    "name": _text(
                        "The new group name for create_group or rename_group.",
                        maxLength=MAX_LIVE_NAME_CHARS,
                    ),
                    "order": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "For reorder: every Terminal ref of the group, in the new order."
                        ),
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": (
                            "For close: true only after the user agreed to close a Terminal "
                            "that is still working. Omit it otherwise."
                        ),
                    },
                },
                required=["action"],
            ),
        },
        {
            "name": TOOL_END_CALL,
            "description": (
                "End this voice call when the user says goodbye, asks to hang up, or tells you "
                "to go to sleep or be quiet. Running Sessions and Terminals continue."
            ),
            "parameters": _object({}),
        },
    ]


def _object(properties: JsonObject, *, required: list[str] | None = None) -> JsonObject:
    schema: JsonObject = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def _text(description: str, **schema: Any) -> JsonObject:
    return {"type": "string", "description": description, **schema}


def _count(description: str) -> JsonObject:
    return {
        "type": "integer",
        "description": description,
        "minimum": 1,
        "maximum": MAX_LIVE_COUNT,
        "default": 1,
    }

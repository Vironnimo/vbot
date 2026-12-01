"""The ``subagent`` Tool: its definition, the call shapes it accepts, and its display.

Other harness dialects, action synonyms, placeholder fields and copied result
fields reach exactly the Agent and task the call meant. Calls that list, check
or stop Sub-Agents run as ``background_tasks``, which does that now. Calls whose
meaning is unclear, or that ask for something vBot cannot do, are refused
before any work starts, with the corrected call.
"""

from __future__ import annotations

import copy

import pytest

from core.subagents._constants import (
    SUBAGENT_BACKGROUND_IGNORED_NOTE,
    SUBAGENT_STARTED_NOTE,
)
from core.subagents.links import link_session
from core.tools.availability import MESSAGE_PARENT_TOOL_NAME
from core.tools.subagent import (
    MESSAGE_PARENT_TOOL_DESCRIPTION,
    SUBAGENT_TOOL_DESCRIPTION,
    SUBAGENT_TOOL_NAME,
    SUBAGENT_TOOL_PARAMETERS,
)
from tests.core.subagents.subagents_test_support import (
    JsonObject,
    SubAgentHarness,
)
from tests.core.subagents.subagents_test_support import (
    harness as harness,
)

pytestmark = pytest.mark.asyncio

BRIEF = 'Read-only review of src/a.py. Preserve literal {"action":"CANCEL"}.\nReference R-17.'


async def test_tool_definitions_are_flat_open_contracts(harness: SubAgentHarness) -> None:
    subagent = harness.registry.get(SUBAGENT_TOOL_NAME)
    assert subagent.description == SUBAGENT_TOOL_DESCRIPTION
    assert subagent.parameters == SUBAGENT_TOOL_PARAMETERS
    assert "additionalProperties" not in subagent.parameters
    assert subagent.parameters["required"] == []
    properties = subagent.parameters["properties"]
    assert list(properties) == [
        "action",
        "content",
        "description",
        "agent_id",
        "id",
        "model",
        "thinking_effort",
        "secrets",
    ]
    assert all(schema.get("description") for schema in properties.values())
    assert properties["action"]["enum"] == ["run", "send"]

    message_parent = harness.registry.get(MESSAGE_PARENT_TOOL_NAME)
    assert message_parent.description == MESSAGE_PARENT_TOOL_DESCRIPTION
    assert message_parent.parameters["required"] == ["content"]
    # Offered only through the grant of a Sub-Agent Session, never from the catalog.
    assert message_parent.catalog_visible is False
    assert message_parent.session_scoped is True


@pytest.mark.parametrize(
    ("arguments", "target", "title"),
    [
        ({"content": BRIEF, "description": "Review source"}, "parent", "Review source"),
        (
            {"action": "run", "agent_id": "worker", "content": BRIEF, "description": "Review"},
            "worker",
            "Review",
        ),
        # Wrapped and aliased payloads.
        (
            {"arguments": {"Agent-ID": "worker", "content": BRIEF, "title": "Review"}},
            "worker",
            "Review",
        ),
        (
            {"request": {"operation": "RUN", "content": BRIEF, "label": "Review"}},
            "parent",
            "Review",
        ),
        # Claude Code / opencode Task
        (
            {"description": "Review imports", "prompt": BRIEF, "subagent_type": "worker"},
            "worker",
            "Review imports",
        ),
        (
            {"description": "Review imports", "prompt": BRIEF, "run_in_background": True},
            "parent",
            "Review imports",
        ),
        # pi, OpenClaw, Hermes
        (
            {"task": BRIEF, "label": "Review imports", "agentId": "worker"},
            "worker",
            "Review imports",
        ),
        ({"instructions": BRIEF, "title": "Review imports"}, "parent", "Review imports"),
        # Action synonyms
        ({"action": "spawn", "message": BRIEF, "summary": "Review"}, "parent", "Review"),
        (
            {"action": "Delegate", "content": BRIEF, "target": "worker", "title": "Review"},
            "worker",
            "Review",
        ),
    ],
)
async def test_call_shapes_reach_the_exact_agent_and_task(
    harness: SubAgentHarness, arguments: JsonObject, target: str, title: str
) -> None:
    before = copy.deepcopy(arguments)

    result = await harness.call(arguments)

    assert result["ok"], result
    assert arguments == before
    assert result["data"]["agent_id"] == target
    assert [turn.content for turn in harness.loop.turns] == [BRIEF]
    assert harness.sessions.list_summaries(target)[0]["auto_title"] == title
    assert result["data"]["note"] == SUBAGENT_STARTED_NOTE


async def test_requested_foreground_run_is_named_as_ignored(harness: SubAgentHarness) -> None:
    result = await harness.call(
        {"content": BRIEF, "description": "Review", "run_in_background": False}
    )

    assert result["ok"], result
    assert result["data"]["note"] == f"{SUBAGENT_BACKGROUND_IGNORED_NOTE} {SUBAGENT_STARTED_NOTE}"


@pytest.mark.parametrize(
    ("arguments", "task"),
    [
        (
            {"goal": "Fix the failing test.", "context": "The repository uses Python 3.12."},
            "Fix the failing test.\n\nContext:\nThe repository uses Python 3.12.",
        ),
        ({"context": BRIEF}, BRIEF),
    ],
)
async def test_hermes_context_travels_with_its_goal(
    harness: SubAgentHarness, arguments: JsonObject, task: str
) -> None:
    result = await harness.call({**arguments, "title": "Fix test"})

    assert result["ok"], result
    assert [turn.content for turn in harness.loop.turns] == [task]


@pytest.mark.parametrize(
    ("arguments", "target"),
    [
        (
            {
                "action": "run",
                "agent_id": "worker",
                "content": BRIEF,
                "id": "unused",
                "model": "",
                "session_id": "invalid-placeholder",
                "thinking_effort": "",
            },
            "worker",
        ),
        ({"content": BRIEF, "id": ".", "session_id": ".", "agent_id": "."}, "parent"),
        (
            {
                "content": BRIEF,
                "id": "placeholder",
                "model": "default",
                "thinking_effort": "inherit",
            },
            "parent",
        ),
        ({"content": BRIEF, "agent_id": "", "action": ""}, "parent"),
        ({"content": BRIEF, "agent_id": None, "action": None}, "parent"),
        ({"content": BRIEF, "agent_id": "worker", "session_id": "new"}, "worker"),
    ],
)
async def test_placeholder_fields_count_as_omitted(
    harness: SubAgentHarness, arguments: JsonObject, target: str
) -> None:
    result = await harness.call({**arguments, "description": "Audit"})

    assert result["ok"], result
    assert result["data"]["agent_id"] == target
    assert [turn.content for turn in harness.loop.turns] == [BRIEF]
    child = harness.subagent_session(result["data"]["id"])
    assert harness.sessions.metadata_value(child, "agent_overrides") == {
        "model": "fixture/model",
        "permission_profile": "full_access",
        "thinking_effort_default": True,
    }
    assert result["data"]["note"] == SUBAGENT_STARTED_NOTE


@pytest.mark.parametrize(
    ("arguments", "fields"),
    [
        ({}, ("content",)),
        ({"description": "Review source"}, ("content",)),
        ({"content": " "}, ("content",)),
        ({"id": "sub_abcdefghijkl", "agent_id": "worker"}, ("action", "content")),
        ({"goal": "Check links."}, ("description",)),
        ({"content": BRIEF, "action": "rn"}, ("action", "rn", "run", "send")),
        ({"id": "sub_abcdefghijkl", "content": "?", "action": "?"}, ("action", "?", "run", "send")),
        ({"action": "wait", "id": "sub_abcdefghijkl"}, ("wait", "run", "send")),
        ({"action": "cancel", "content": "stop it"}, ("id",)),
        (
            {"content": BRIEF, "description": "Audit", "thinking_effort": "extreme"},
            ("thinking_effort", "extreme", "high"),
        ),
        (
            {"content": BRIEF, "agent_id": "worker", "Agent-ID": "parent"},
            ("agent_id", "Agent-ID", "worker", "parent"),
        ),
        ({"content": BRIEF, "background": True, "blocking": True}, ("background", "blocking")),
        ({"content": BRIEF, "isolation": "worktree"}, ("isolation",)),
        ({"content": BRIEF, "run_id": "private-run"}, ("run_id", "id")),
        ({"goal": BRIEF, "toolsets": ["terminal", "web"]}, ("toolsets", "content")),
        ({"tasks": [{"goal": BRIEF}, {"goal": "Second task."}]}, ("tasks", "content")),
        ({"action": "resume", "content": "Go on."}, ("id", "run", "content")),
        (
            {"operation": "status", "request": {"action": "run", "content": BRIEF}},
            ("action", "status", "run"),
        ),
        (
            {"action": "send", "id": "sub_x", "content": BRIEF, "background_tasks_action": "list"},
            ("action", "background_tasks_action"),
        ),
    ],
)
async def test_unclear_or_unsupported_calls_are_refused_before_any_work(
    harness: SubAgentHarness, arguments: JsonObject, fields: tuple[str, ...]
) -> None:
    before = copy.deepcopy(arguments)

    result = await harness.call(arguments)

    assert result["error"]["code"] == "invalid_arguments"
    message = result["error"]["message"]
    assert all(field in message for field in fields)
    # Recovery must not replace a missing choice or the task with sendable filler.
    assert all(value not in message for value in ("<message>", "<id>", "<the same task>"))
    assert arguments == before
    assert harness.loop.turns == []
    assert harness.sessions.list("worker") == []


_RAN_AS_LIST = (
    "This call ran as background_tasks {call}, which lists, checks and stops Sub-Agents and "
    "background commands."
)
_RAN_AS_STOP = "This call ran as background_tasks {call}."


@pytest.mark.parametrize("action", ["run", "send", "status", "fetch", "read", "cancel"])
@pytest.mark.parametrize("unknown_id", [False, True], ids=["different-child", "unknown-id"])
async def test_conflicting_selectors_leave_both_subagents_untouched(
    harness: SubAgentHarness, action: str, unknown_id: bool
) -> None:
    first_gate = harness.loop.hold("first")
    second_gate = harness.loop.hold("second")
    first = await harness.spawn("first")
    second = await harness.spawn("second")
    before = list(harness.manager.active_runs())

    result = await harness.call(
        {
            "action": action,
            "id": "sub_unknown123" if unknown_id else first["id"],
            "session_id": second["session_id"],
            "content": "more work",
        }
    )

    assert result["error"]["code"] == "invalid_arguments", result
    assert harness.manager.active_runs() == before
    assert all(not run.cancel_requested for run in before)
    assert [turn.content for turn in harness.loop.turns] == ["first", "second"]
    for child in (first, second):
        address = harness.subagent_session(child["id"])
        assert not harness.manager.list_queued(
            address.agent_id, address.session_id, project_id=address.project_id
        )
    first_gate.set()
    second_gate.set()
    await harness.settle()


@pytest.mark.parametrize("action", ["run", "send", "status", "cancel"])
@pytest.mark.parametrize("with_id", [False, True])
async def test_a_shared_session_id_never_picks_the_first_subagent(
    harness: SubAgentHarness, action: str, with_id: bool
) -> None:
    for index, agent_id in enumerate(("parent", "worker")):
        child = harness.sessions.create(agent_id, "ses_shared")
        link_session(
            harness.sessions,
            child.address,
            subagent_id=f"sub_child{index}",
            parent=harness.parent,
            run_id="origin",
            tool_call_id=None,
            tool_call_index=None,
        )
    arguments = {"action": action, "session_id": "ses_shared", "content": "more work"}
    if with_id:
        arguments["id"] = "sub_child1"

    result = await harness.call(arguments)

    if with_id:
        assert result["ok"], result
        assert result["data"]["id"] == "sub_child1"
        if action in {"run", "send"}:
            await harness.settle()
            assert [turn.run.agent_id for turn in harness.loop.turns if turn.run] == ["worker"]
    else:
        assert result["error"]["code"] == "invalid_arguments", result
        assert harness.loop.turns == []
        assert harness.manager.active_runs() == []


@pytest.mark.parametrize(
    ("arguments", "ran", "status"),
    [
        ({"action": "list"}, _RAN_AS_LIST.format(call='{"action": "list"}'), None),
        (
            {"action": "status", "content": "spawn", "id": ""},
            _RAN_AS_LIST.format(call='{"action": "list"}'),
            None,
        ),
        (
            {"action": "check", "id": "{id}"},
            _RAN_AS_LIST.format(call='{"action": "status", "id": "{id}"}'),
            "working",
        ),
        (
            {"operation": "STATUS", "action": "status", "id": "{id}", "session_id": "{session_id}"},
            _RAN_AS_LIST.format(call='{"action": "status", "id": "{id}"}'),
            "working",
        ),
        (
            {"action": "fetch", "id": "{session_id}", "session_id": "{session_id}"},
            _RAN_AS_LIST.format(call='{"action": "status", "id": "{session_id}"}'),
            "working",
        ),
        (
            {"action": "status", "id": "{id}", "session_id": "{id}"},
            _RAN_AS_LIST.format(call='{"action": "status", "id": "{id}"}'),
            "working",
        ),
        # Fields echoed from a result are ignored; the id names the Sub-Agent.
        (
            {
                "action": "Kill",
                "id": "{id}",
                "agent_id": "worker",
                "content": "stop the audit",
                "session_id": "{session_id}",
            },
            _RAN_AS_STOP.format(call='{"action": "stop", "id": "{id}"}'),
            "stopped",
        ),
        (
            {"operation": "cancel", "session_id": "{session_id}"},
            _RAN_AS_STOP.format(call='{"action": "stop", "id": "{session_id}"}'),
            "stopped",
        ),
    ],
    ids=[
        "list",
        "list-word",
        "check",
        "same-child",
        "same-session",
        "same-public-id",
        "kill",
        "cancel-session",
    ],
)
async def test_calls_that_list_check_or_stop_run_as_background_tasks(
    harness: SubAgentHarness, arguments: JsonObject, ran: str, status: str | None
) -> None:
    harness.loop.hold(BRIEF)
    child = await harness.spawn(BRIEF, agent_id="worker")

    def filled(text: str) -> str:
        return text.replace("{id}", child["id"]).replace("{session_id}", child["session_id"])

    result = await harness.call(
        {
            key: filled(value) if isinstance(value, str) else value
            for key, value in arguments.items()
        }
    )

    assert result["ok"], result
    assert result["data"]["notes"][0] == filled(ran)
    if status is None:
        assert [row["id"] for row in result["data"]["tasks"]] == [child["id"]]
    else:
        assert (result["data"]["id"], result["data"]["status"]) == (child["id"], status)
    await harness.settle()


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "list"},
        {},
        {"id": "sub_abcdefghijkl"},
        {"action": "kill", "id": "cmd_abcdefghijkl"},
    ],
    ids=["list", "missing-task", "id-without-action", "command-id"],
)
async def test_refusals_name_background_tasks_only_while_it_is_callable(
    harness: SubAgentHarness, arguments: JsonObject
) -> None:
    with_tasks = await harness.registry.dispatch(
        harness.context(), arguments, [SUBAGENT_TOOL_NAME, "background_tasks"]
    )
    without = await harness.registry.dispatch(harness.context(), arguments, [SUBAGENT_TOOL_NAME])

    if arguments == {"action": "list"}:
        # A list word runs as background_tasks, and is an unknown action without it.
        assert with_tasks["ok"] is True
        assert without["error"]["message"] == (
            'subagent was not run: "action" must be one of "run", "send"; received "list".'
        )
    elif arguments.get("action") == "kill":
        # A command is never run through subagent, so Extension hooks on
        # background_tasks see every call that stops one.
        assert with_tasks["error"] == {
            "code": "not_a_subagent",
            "message": "subagent was not run: cmd_abcdefghijkl is a background command, not a "
            'Sub-Agent. Call background_tasks {"action": "stop", "id": "cmd_abcdefghijkl"} '
            "instead.",
        }
    else:
        assert "background_tasks" in with_tasks["error"]["message"]
    assert without["error"]["code"] == "invalid_arguments"
    assert "background_tasks" not in without["error"]["message"]
    assert harness.loop.turns == []


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (
            {"description": "Review imports", "prompt": BRIEF, "subagent_type": "worker"},
            [("description", "Review imports"), ("identifier", "worker")],
        ),
        (
            {"action": "run", "content": "Inspect the Tool contract.", "agent_id": "reviewer"},
            [("text", "Inspect the Tool contract."), ("identifier", "reviewer")],
        ),
        (
            {"action": "message", "id": "sub_abcdefghijkl", "content": "More."},
            [("text", "send"), ("identifier", "sub_abcdefghijkl")],
        ),
        (
            {"id": "sub_abcdefghijkl", "content": "?"},
            [("text", "send"), ("identifier", "sub_abcdefghijkl")],
        ),
        (
            {"action": "cancel", "work_id": "sub_abcdefghijkl"},
            [("text", "stop"), ("identifier", "sub_abcdefghijkl")],
        ),
        (
            {"action": "check", "id": "sub_abcdefghijkl"},
            [("text", "status"), ("identifier", "sub_abcdefghijkl")],
        ),
        ({"action": "status"}, [("text", "list")]),
        ({"request": {"operation": "status"}}, [("text", "list")]),
    ],
)
async def test_display_labels_what_the_call_meant(
    harness: SubAgentHarness, arguments: JsonObject, expected: list[tuple[str, str]]
) -> None:
    display = harness.registry.get(SUBAGENT_TOOL_NAME).display.to_payload(arguments)

    assert [(part.get("kind", "text"), part["value"]) for part in display["primary"]] == expected


async def test_details_show_the_task_the_message_and_what_background_tasks_did(
    harness: SubAgentHarness,
) -> None:
    display = harness.registry.get(SUBAGENT_TOOL_NAME).display

    def details(arguments: JsonObject, data: JsonObject) -> list[JsonObject]:
        result: JsonObject = {"ok": True, "error": None, "data": data, "artifacts": []}
        shown: list[JsonObject] = display.to_payload(arguments, result=result)["details"]
        return shown

    assert details(
        {"task": "Check links", "title": "Links"}, {"id": "sub_a", "status": "running"}
    ) == [{"type": "text", "label": "task", "text": "Check links"}]
    assert details(
        {"id": "sub_a", "content": "Also docs."},
        {"id": "sub_a", "status": "steered"},
    ) == [
        {"type": "text", "label": "content", "text": "Also docs."},
        {
            "type": "notice",
            "level": "info",
            "text": "The sub-agent receives the message at its next step.",
        },
    ]
    assert details(
        {"action": "list"},
        {
            "tasks": [
                {
                    "id": "sub_a",
                    "type": "subagent",
                    "title": "Check links",
                    "agent_id": "worker",
                    "status": "working",
                    "last_tool": "bash",
                }
            ]
        },
    ) == [
        {"type": "results", "items": [{"title": "Check links", "meta": "sub_a · working · bash"}]}
    ]
    assert details(
        {"action": "cancel", "id": "sub_a"},
        {"id": "sub_a", "type": "subagent", "agent_id": "worker", "status": "stopped"},
    ) == [{"type": "notice", "level": "info", "text": "The Sub-Agent was stopped."}]
    # Persisted rows from before background_tasks keep the subagent result they got.
    former_list = {"subagents": [{"id": "sub_a", "title": "Check links", "state": "idle"}]}
    assert details({"action": "list"}, former_list) == [
        {"type": "results", "items": [{"title": "Check links", "meta": "idle"}]}
    ]
    assert details({"action": "cancel", "id": "sub_a"}, {"id": "sub_a", "status": "cancelled"}) == [
        {"type": "notice", "level": "info", "text": "The sub-agent was stopped."}
    ]

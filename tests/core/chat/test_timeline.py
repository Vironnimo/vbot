"""Durable conversation projection agrees with the live semantic Run view."""

from __future__ import annotations

import json
from typing import Any

import pytest

from core.chat.timeline import history_timeline, history_tool_call
from core.runs import RunTimeline

JsonObject = dict[str, Any]


def message(message_id: str, role: str, **fields: Any) -> JsonObject:
    return {
        "id": message_id,
        "role": role,
        "history_run_id": "run",
        "timestamp": "2026-10-15T10:00:00Z",
        **fields,
    }


def run_block(items: list[JsonObject]) -> JsonObject:
    return next(item for item in items if item["type"] == "assistant_run")


def project_live(messages: list[JsonObject]) -> list[JsonObject]:
    """Use the actual public event shapes for persisted execution boundaries."""
    timeline = RunTimeline("run")
    for sequence, item in enumerate(messages, 1):
        role = item["role"]
        payload: JsonObject = {"message": item}
        kind = {
            "user": "user_message_persisted",
            "assistant": "assistant_output",
            "tool": "tool_call_result",
            "error": "error_message_persisted",
            "compaction_checkpoint": "compaction_completed",
            "run_summary": f"run_{item.get('status')}",
        }[role]
        if role == "tool":
            payload.update(
                tool_call={"id": item["tool_call_id"], "name": item["name"]},
                result=item["content"],
                display=item.get("tool_display"),
                timing=item.get("timing"),
            )
        elif role == "run_summary":
            payload = item
        timeline.apply(
            {
                "type": kind,
                "run_id": "run",
                "sequence": sequence,
                "timestamp": item["timestamp"],
                "payload": payload,
            }
        )
    return timeline.snapshot()


def visible_contract(items: list[JsonObject]) -> list[JsonObject]:
    """Compare visible identity and facts, excluding source/transport records."""
    fields = (
        "id",
        "type",
        "content",
        "status",
        "interrupted",
        "finalAnswer",
        "reasoningSummary",
        "durationMs",
        "timing",
        "toolCallId",
        "parentToolCallId",
        "programmatic",
        "arguments",
        "result",
        "display",
        "contextTokensBefore",
        "contextTokensAfter",
    )
    rows: list[JsonObject] = []
    for item in items:
        row = {key: item[key] for key in fields if key in item}
        if item.get("message"):
            row["message"] = item["message"]
        if item["type"] == "assistant_run":
            row["items"] = visible_contract(item["items"])
        rows.append(row)
    return rows


def test_history_and_live_keep_ordered_phases_steering_tools_and_terminal_identity() -> None:
    call = {"id": "call", "name": "read", "arguments": {"path": "README.md"}}
    messages = [
        message("u", "user", content="Original"),
        message(
            "a",
            "assistant",
            content="Before",
            reasoning="Plan",
            reasoning_summary=["Plan"],
            reasoning_timing={
                "started_at": "2026-10-15T10:00:00Z",
                "completed_at": "2026-10-15T10:00:00.120Z",
                "duration_ms": 120,
            },
            model="provider/model",
            thinking_effort="high",
            tool_calls=[call],
        ),
        message(
            "tool",
            "tool",
            tool_call_id="call",
            name="read",
            content='{"ok":true}',
            tool_display={"summary": "Read README"},
            timing={"duration_ms": 250},
        ),
        message("steer", "user", content="Correction"),
        message("after", "assistant", content="After"),
        message(
            "summary",
            "run_summary",
            run_id="run",
            status="completed",
            iteration_count=2,
            timing={"duration_ms": 500},
        ),
    ]
    live, history = project_live(messages), history_timeline(messages)
    assert visible_contract(history) == visible_contract(live)
    assert run_block(live)["source"] == "live"
    assert run_block(history)["source"] == "history"
    assert run_block(history)["items"][0]["timing"] == messages[1]["reasoning_timing"]
    assert [item["type"] for item in run_block(history)["items"]] == [
        "reasoning",
        "assistant_output",
        "tool_call",
        "user_message",
        "assistant_output",
    ]
    assert run_block(history)["iterationCount"] == 2
    assert [
        item["finalAnswer"]
        for item in run_block(history)["items"]
        if item["type"] == "assistant_output"
    ] == [False, True]
    output = next(
        item for item in run_block(history)["items"] if item["type"] == "assistant_output"
    )
    assert output["messages"][0]["thinking_effort"] == "high"
    assert output["messages"][0]["model"] == "provider/model"
    assert history[0]["message"]["content"] == "Original"

    # Distinct persisted entries may carry the same public id, including
    # inside one Run. Keep the input, Steer and both Model steps addressable.
    repeated = [
        {**item, "id": "reused"} if item["role"] in {"user", "assistant"} else item
        for item in messages
    ]
    rows = history_timeline([*repeated, {**messages[0], "id": "reused", "history_run_id": "later"}])
    assert visible_contract(history_timeline(repeated)) == visible_contract(project_live(repeated))
    assert len({row["id"] for row in rows}) == len(rows)
    assert [(item["type"], item.get("content")) for item in run_block(rows)["items"]] == [
        (item["type"], item.get("content")) for item in run_block(history)["items"]
    ]


def test_first_user_input_during_automatic_run_is_steering_in_chronological_place() -> None:
    messages = [
        message("first", "assistant", content="Automatic work"),
        message("steer", "user", content="Please adjust"),
        message("last", "assistant", content="Adjusted"),
    ]
    for items in (project_live(messages), history_timeline(messages)):
        assert len(items) == 1
        children = run_block(items)["items"]
        assert [item["type"] for item in children] == [
            "assistant_output",
            "user_message",
            "assistant_output",
        ]
        assert children[1]["message"]["content"] == "Please adjust"


def test_history_keeps_reused_tool_ids_separate_and_matches_live_child_ids() -> None:
    messages: list[JsonObject] = []
    for step in ("one", "two"):
        messages.extend(
            [
                message(
                    f"assistant-{step}",
                    "assistant",
                    tool_calls=[{"id": "reused", "name": "read", "arguments": {"path": step}}],
                ),
                message(f"result-{step}", "tool", tool_call_id="reused", name="read", content=step),
            ]
        )
    history = run_block(history_timeline(messages))
    live = run_block(project_live(messages))
    assert [item["result"] for item in history["items"]] == ["one", "two"]
    assert [item["id"] for item in history["items"]] == [item["id"] for item in live["items"]]
    assert len({item["id"] for item in history["items"]}) == 2
    # The whole call of each row reads back by its row id.
    assert [history_tool_call(messages, "run", item["id"]) for item in history["items"]] == [
        {"name": "read", "arguments": {"path": step}, "result": step} for step in ("one", "two")
    ]
    assert history_tool_call(messages, "run", "unknown") is None


def test_history_keeps_the_latest_occurrence_when_an_older_declaration_reappears() -> None:
    records = [
        message(
            assistant_id,
            "assistant",
            tool_calls=[{"id": "shared", "name": "read", "arguments": {"path": path}}],
        )
        for assistant_id, path in (("earlier", "a"), ("later", "b"), ("earlier", "c"))
    ]
    records.append(message("tool", "tool", tool_call_id="shared", name="read", content="result"))
    children = run_block(history_timeline(records))["items"]
    assert [history_tool_call(records, "run", child["id"]) for child in children] == [
        {"name": "read", "arguments": {"path": "c"}, "result": None},
        {"name": "read", "arguments": {"path": "b"}, "result": "result"},
    ]
    assert [(child["arguments"], child["result"]) for child in children] == [
        ({"path": "c"}, None),
        ({"path": "b"}, "result"),
    ]


def test_literal_none_tool_id_is_not_an_absent_provisional_alias() -> None:
    calls = [
        {"id": "None", "name": "read", "arguments": {"path": "a"}},
        {"id": "call", "name": "read", "arguments": {"path": "b"}},
    ]
    records = [
        message("assistant", "assistant", tool_calls=calls),
        message("first", "tool", tool_call_id="None", name="read", content="first"),
        message("second", "tool", tool_call_id="call", name="read", content="second"),
    ]
    for projection in (history_timeline, project_live):
        children = run_block(projection(records))["items"]
        assert [(row["toolCallId"], row["result"]) for row in children] == [
            ("None", "first"),
            ("call", "second"),
        ]
    assert [history_tool_call(records, "run", child["id"]) for child in children] == [
        {"name": "read", "arguments": {"path": "a"}, "result": "first"},
        {"name": "read", "arguments": {"path": "b"}, "result": "second"},
    ]
    # A result can survive before its declaration in one visible Run segment.
    orphan_first = [records[1], records[0], records[2]]
    assert run_block(history_timeline(orphan_first))["items"][0]["arguments"] == {"path": "a"}


@pytest.mark.parametrize("parent_first", [False, True])
def test_programmatic_calls_keep_parent_grouping_and_identity_after_reload(
    parent_first: bool,
) -> None:
    timeline = RunTimeline("run")
    records: list[JsonObject] = []
    for step in ("one", "two"):
        # Providers may reuse their ids in a later step. Programmatic ids are
        # generated per call, and its declaration can persist before either
        # the parent declaration or its sibling's result.
        parent_call = {"id": "parent", "name": "execute_code", "arguments": {"code": step}}
        sibling_call = {"id": "sibling", "name": "read", "arguments": {"path": step}}
        child_call = {"id": f"pcall-{step}", "name": "read", "arguments": {"path": step}}
        parent = message(
            f"parent-{step}",
            "assistant",
            content=f"Inspecting {step}",
            tool_calls=[parent_call, sibling_call],
        )
        nested = [
            message(
                f"child-{step}",
                "assistant",
                programmatic=True,
                parent_tool_call_id="parent",
                tool_calls=[child_call],
            ),
            message(
                f"child-result-{step}",
                "tool",
                programmatic=True,
                parent_tool_call_id="parent",
                tool_call_id=child_call["id"],
                name="read",
                content={"ok": True, "data": {"content": step}},
            ),
        ]
        results = [
            message(
                f"parent-result-{step}",
                "tool",
                tool_call_id="parent",
                name="execute_code",
                content={"ok": True},
            ),
            message(
                f"sibling-result-{step}",
                "tool",
                tool_call_id="sibling",
                name="read",
                content={"ok": True},
            ),
        ]
        timeline.apply(
            {"type": "assistant_output_delta", "payload": {"content_delta": parent["content"]}}
        )
        for call in (parent_call, sibling_call):
            timeline.apply(
                {
                    "type": "tool_call_started",
                    "payload": {"assistant_message_id": parent["id"], "tool_call": call},
                }
            )
        for item in nested:
            kind = "assistant_output" if item["role"] == "assistant" else "tool_call_result"
            payload: JsonObject = {"message": item}
            if item["role"] == "tool":
                payload["tool_call"] = child_call
            timeline.apply({"type": kind, "payload": payload})
        # Internal declarations do not finalize the Model's streamed output.
        assert run_block(timeline.snapshot())["items"][-4]["content"] == parent["content"]
        timeline.apply({"type": "assistant_output", "payload": {"message": parent}})
        for result, call in zip(results, (parent_call, sibling_call), strict=True):
            timeline.apply(
                {"type": "tool_call_result", "payload": {"message": result, "tool_call": call}}
            )
        records.extend([parent, *nested, *results] if parent_first else [*nested, parent, *results])
        if step == "one":
            # A later streaming retry recounts normal row slots without
            # treating a generated programmatic call id as an ordinal.
            timeline.apply({"type": "stream_attempt_restarted", "payload": {}})
    terminal = message("summary", "run_summary", status="completed")
    records.append(terminal)
    timeline.apply({"type": "run_completed", "payload": terminal})
    history = history_timeline(records)
    assert visible_contract(history) == visible_contract(timeline.snapshot())
    children = run_block(history)["items"]
    assert [item.get("toolCallId") for item in children] == [
        None,
        "parent",
        "pcall-one",
        "sibling",
        None,
        "parent",
        "pcall-two",
        "sibling",
    ]
    for child in children:
        if child.get("programmatic"):
            assert child["parentToolCallId"] == "parent"
            raw = history_tool_call(records, "run", child["id"])
            assert raw is not None and raw["arguments"] == child["arguments"]


def test_a_proxied_call_shows_one_row_for_its_target_or_the_proxy_when_refused() -> None:
    outer = [
        {"id": "reached", "name": "call_tool", "arguments": {"name": "code_mode"}},
        {"id": "sibling", "name": "bash", "arguments": {"command": "pwd"}},
        {"id": "refused", "name": "call_tool", "arguments": {"name": "read"}},
    ]
    program = {
        "id": "program",
        "name": "code_mode",
        "arguments": {"code": "tools.cron(action='list')"},
    }
    cron = {"id": "nested", "name": "cron", "arguments": {"action": "list"}}
    timeline = RunTimeline("run")
    for call in outer:
        timeline.apply(
            {
                "type": "tool_call_started",
                "payload": {"assistant_message_id": "assistant", "tool_call": call},
            }
        )
    records = [message("assistant", "assistant", tool_calls=outer)]
    for parent, target in (("reached", program), ("program", cron)):
        link = {"programmatic": True, "parent_tool_call_id": parent}
        timeline.apply({"type": "tool_call_started", "payload": {**link, "tool_call": target}})
        records.append(message(f"child-of-{parent}", "assistant", tool_calls=[target], **link))

    for projection in (timeline.snapshot(), history_timeline(records)):
        children = run_block(projection)["items"]
        assert [(item["name"], item.get("proxied", False)) for item in children] == [
            ("code_mode", True),
            ("cron", False),
            ("bash", False),
            ("call_tool", False),
        ]
        assert children[1]["parentToolCallId"] == children[0]["toolCallId"]


def test_cancelled_history_keeps_programmatic_calls_without_parent_declaration() -> None:
    records = [
        message(
            "child",
            "assistant",
            programmatic=True,
            parent_tool_call_id="absent",
            tool_calls=[{"id": "pcall", "name": "read", "arguments": {"path": "file"}}],
        ),
        message("summary", "run_summary", status="cancelled"),
    ]
    run = run_block(history_timeline(records))
    assert len(run["items"]) == 1
    assert run["items"][0]["type"] == "tool_call"
    assert run["items"][0]["parentToolCallId"] == "absent"
    assert run["items"][0]["status"] == "cancelled"


@pytest.mark.parametrize(
    "status,unfinished",
    [
        (None, "interrupted"),
        ("completed", "interrupted"),
        ("interrupted", "interrupted"),
        ("failed", "interrupted"),
        ("cancelled", "cancelled"),
    ],
)
def test_history_settles_pending_calls_without_changing_completed_results(
    status: str | None, unfinished: str
) -> None:
    messages = [
        message(
            "a",
            "assistant",
            tool_calls=[
                {"id": "read", "name": "read", "arguments": {}},
                {"id": "child", "name": "subagent", "arguments": {}},
            ],
        ),
        message("read-result", "tool", tool_call_id="read", name="read", content='{"ok":true}'),
    ]
    if status is not None:
        messages.append(
            message("summary", "run_summary", run_id="run", status=status, iteration_count=3)
        )
    block = run_block(history_timeline(messages))
    assert block["status"] == (status or "interrupted")
    assert block["iterationCount"] == (3 if status else None)
    assert [(item["toolCallId"], item["status"]) for item in block["items"]] == [
        ("read", "success"),
        ("child", unfinished),
    ]


@pytest.mark.parametrize(
    "name,result,display,expected",
    [
        ("bash", {"ok": False, "error": {"code": "cancelled_by_user"}}, None, "cancelled"),
        ("bash", {"ok": True, "data": {"status": "stopped"}}, None, "cancelled"),
        ("code_mode", {"ok": True, "data": {"status": "stopped"}}, None, "cancelled"),
        ("execute_code", {"ok": True, "data": {"status": "stopped"}}, None, "cancelled"),
        ("terminal", {"ok": True, "data": {"status": "stopped"}}, None, "success"),
        ("code_mode", {"ok": True, "data": {"status": "completed"}}, None, "success"),
        ("code_mode", {"ok": True, "data": {"status": "failed"}}, None, "failed"),
        ("code_mode", {"ok": True, "data": {"status": "timed_out"}}, None, "failed"),
        ("execute_code", {"ok": True, "data": {"status": "timed_out"}}, None, "failed"),
        ("read", {"ok": False, "error": {"code": "missing"}}, None, "failed"),
        ("read", {"ok": False, "error": {"code": "permission_denied"}}, None, "refused"),
        (
            "apply_patch",
            {"ok": True, "data": {}},
            {"details": [{"type": "notice", "level": "error", "text": "Second edit failed"}]},
            "partial",
        ),
    ],
)
def test_tool_outcomes_survive_reload_without_failing_completed_run(
    name: str, result: JsonObject, display: JsonObject | None, expected: str
) -> None:
    messages = [
        message("a", "assistant", tool_calls=[{"id": "call", "name": name, "arguments": {}}]),
        message(
            "tool",
            "tool",
            tool_call_id="call",
            name=name,
            content=json.dumps(result),
            tool_display=display,
        ),
        message("summary", "run_summary", run_id="run", status="completed"),
    ]
    for projection in (history_timeline(messages), project_live(messages)):
        block = run_block(projection)
        assert block["status"] == "completed"
        assert block["items"][0]["status"] == expected


def test_takeover_boundary_and_hidden_records_preserve_distinct_runs() -> None:
    history = [
        message("first", "assistant", content="Before", history_run_id="one"),
        message("note", "note", content="Internal", history_run_id="one"),
        message("system", "system", content="Internal", history_run_id="one"),
        message("edit", "history_edit", history_run_id="one"),
        {"id": "takeover", "role": "agent_takeover", "content": '{"from":"a","to":"b"}'},
        message("next-user", "user", content="Continue", history_run_id="two"),
        message("next-output", "assistant", content="After", history_run_id="two"),
    ]
    items = history_timeline(history)
    assert [item["type"] for item in items] == [
        "assistant_run",
        "takeover_separator",
        "message",
        "assistant_run",
    ]
    assert [items[0]["runId"], items[-1]["runId"]] == ["one", "two"]
    assert items[1]["message"]["content"] == '{"from":"a","to":"b"}'
    assert [item["content"] for item in items[0]["items"]] == ["Before"]


def test_consecutive_automatic_runs_are_not_joined_without_user_anchors() -> None:
    messages = [
        message("first", "assistant", content="Automatic one", history_run_id="one"),
        message(
            "summary-one", "run_summary", run_id="one", history_run_id="one", status="completed"
        ),
        message("second", "assistant", content="Automatic two", history_run_id="two"),
        message(
            "summary-two", "run_summary", run_id="two", history_run_id="two", status="completed"
        ),
    ]
    items = history_timeline(messages)
    assert [item["runId"] for item in items] == ["one", "two"]
    assert [item["items"][0]["content"] for item in items] == ["Automatic one", "Automatic two"]


@pytest.mark.parametrize(
    "status,visible",
    [("completed", False), ("failed", True), ("interrupted", True), ("cancelled", True)],
)
def test_anchorless_summary_only_shows_a_run_when_its_outcome_needs_attention(
    status: str, visible: bool
) -> None:
    items = history_timeline([message("summary", "run_summary", run_id="run", status=status)])
    assert bool(items) is visible
    if visible:
        assert items[0]["status"] == status


def test_canonical_error_and_partial_output_remain_once_with_cancelled_summary() -> None:
    messages = [
        message("partial", "assistant", reasoning="Half", content="Partial", interrupted=True),
        message("error", "error", content="Connection lost"),
        message("pause", "goal_event", history_run_id=None, event="paused", reason="stop"),
        message(
            "summary", "run_summary", run_id="run", status="cancelled", error="Connection lost"
        ),
    ]
    items = history_timeline(messages)
    block = run_block(items)
    assert block["status"] == "cancelled"
    assert all(item["interrupted"] for item in block["items"])
    assert [item["message"]["id"] for item in items if item["type"] == "message"] == ["error"]
    assert [item["type"] for item in items] == ["assistant_run", "message", "goal_event"]
    assert items[-1]["message"] == messages[2]
    assert items[-1]["run_id"] == "run"


def test_checkpoint_and_fallback_stay_between_their_surrounding_phases() -> None:
    checkpoint = message(
        "checkpoint",
        "compaction_checkpoint",
        usage={
            "context_tokens_before": 120000,
            "context_tokens_after": 30000,
            "compaction_duration_ms": 2000,
        },
    )
    messages = [
        message("before", "assistant", content="Before"),
        checkpoint,
        message(
            "fallback",
            "model_fallback",
            from_model="first/model",
            to_model="second/model",
            retry_at="2026-10-19T12:15:00.000000Z",
        ),
        message("after", "assistant", content="After"),
        message("summary", "run_summary", run_id="run", status="completed"),
    ]
    items = run_block(history_timeline(messages))["items"]
    assert [item["type"] for item in items] == [
        "assistant_output",
        "compaction_separator",
        "model_fallback",
        "assistant_output",
    ]
    assert (
        items[1]["contextTokensBefore"],
        items[1]["contextTokensAfter"],
        items[1]["durationMs"],
    ) == (120000, 30000, 2000)
    assert (items[2]["from_model"], items[2]["to_model"], items[2]["retry_at"]) == (
        "first/model",
        "second/model",
        "2026-10-19T12:15:00.000000Z",
    )


def test_subagent_message_rows_sit_where_the_message_arrived() -> None:
    # A message read inside a Run is one of its items; one stored without a Run
    # is its own row.
    entry = {"subagent_id": "sub_a", "title": "Worker", "content": "Found it"}
    messages = [
        message("ask", "user", content="Fix it"),
        message("before", "assistant", content="Working"),
        message("in-run", "subagent_message", messages=[entry]),
        message("after", "assistant", content="Done"),
        message("summary", "run_summary", status="completed"),
        message("idle", "subagent_message", history_run_id=None, messages=[entry]),
    ]
    items = history_timeline(messages)
    assert [item["type"] for item in items] == ["message", "assistant_run", "subagent_message"]
    assert items[2]["message"]["messages"] == [entry]
    children = run_block(items)["items"]
    assert [child["type"] for child in children] == [
        "assistant_output",
        "subagent_message",
        "assistant_output",
    ]
    assert children[1]["messages"] == [entry]


def test_goal_rows_stay_in_order_without_splitting_a_run() -> None:
    # A Run's goal row is one of its items; a change outside any Run is its own row.
    messages = [
        message("set", "goal_event", event="set", objective="Ship it", max_turns=30),
        message("ask", "user", content="/goal Ship it"),
        message("before", "assistant", content="Working"),
        # Older clients saw standalone changes even while this Run worked.
        message("pause", "goal_event", history_run_id=None, event="paused", reason="user"),
        message("resume", "goal_event", history_run_id=None, event="resumed"),
        message("after", "assistant", content="Done"),
        message("summary", "run_summary", status="completed"),
        message("cleared", "goal_event", history_run_id=None, event="cleared"),
    ]
    items = history_timeline(messages)
    # The user's command stays the Run's input message, ahead of its goal row.
    assert [item["type"] for item in items] == [
        "message",
        "assistant_run",
        "goal_event",
    ]
    assert items[0]["message"]["content"] == "/goal Ship it"
    assert items[2]["message"]["event"] == "cleared"
    children = run_block(items)["items"]
    assert [child.get("event", child.get("content")) for child in children] == [
        "set",
        "Working",
        "paused",
        "resumed",
        "Done",
    ]
    assert {key: children[0][key] for key in ("event", "objective", "max_turns")} == {
        "event": "set",
        "objective": "Ship it",
        "max_turns": 30,
    }


def test_display_rows_do_not_cross_a_run_boundary_without_a_summary() -> None:
    items = history_timeline(
        [
            message("before", "assistant", content="Working"),
            message("during", "goal_event", history_run_id=None, event="cleared"),
            message("after", "assistant", history_run_id="next", content="Done"),
            message("last", "goal_event", history_run_id=None, event="paused"),
        ]
    )
    assert [row["type"] for row in items] == [
        "assistant_run",
        "goal_event",
        "assistant_run",
        "goal_event",
    ]


def test_widget_values_show_in_the_run_they_were_sent_with() -> None:
    # The note is stored before the user's message, which stays the Run's input.
    widgets = [{"widget_id": "res_a", "title": "Spacing", "state": {"line_height": 1.6}}]
    messages = [
        message("values", "widget_state", widgets=widgets),
        message("ask", "user", content="Take it like this"),
        message("reply", "assistant", content="Done"),
        message("summary", "run_summary", status="completed"),
    ]
    items = history_timeline(messages)
    assert [item["type"] for item in items] == ["message", "assistant_run"]
    assert items[0]["message"]["content"] == "Take it like this"
    children = run_block(items)["items"]
    assert [child["type"] for child in children] == ["widget_state", "assistant_output"]
    assert children[0]["widgets"] == widgets


@pytest.mark.parametrize("abandoned", ["tool", "compaction", "answer", "reasoning"])
def test_abandoned_provisional_rows_do_not_change_successor_identity_after_reload(
    abandoned: str,
) -> None:
    timeline = RunTimeline("run")
    preliminary: list[tuple[str, JsonObject]]
    if abandoned == "tool":
        preliminary = [
            ("tool_call_delta", {"tool_call_id": "abandoned", "name_delta": "read"}),
            ("stream_attempt_restarted", {}),
        ]
        messages = [
            message("a", "assistant", tool_calls=[{"id": "call", "name": "read", "arguments": {}}]),
            message("tool", "tool", tool_call_id="call", name="read", content='{"ok":true}'),
        ]
    elif abandoned == "compaction":
        preliminary = [
            ("compaction_started", {}),
            ("compaction_aborted", {"reason": "stale_context"}),
        ]
        messages = [message("checkpoint", "compaction_checkpoint")]
    else:
        if abandoned == "answer":
            preliminary = [("assistant_output_delta", {"content_delta": "<think>Plan</think>"})]
            canonical = {"reasoning": "Plan"}
        else:
            preliminary = [("reasoning_delta", {"reasoning_delta": "draft"})]
            canonical = {"content": "Looking up"}
        call = {"id": "call", "name": "read", "arguments": {}}
        messages = [
            message("a", "assistant", tool_calls=[call], **canonical),
            message("tool", "tool", tool_call_id="call", name="read", content='{"ok":true}'),
            message("b", "assistant", reasoning="Next", content="Answer"),
        ]
    for kind, payload in preliminary:
        timeline.apply({"type": kind, "payload": payload})
    for item in messages:
        if item["role"] == "assistant":
            kind, payload = "assistant_output", {"message": item}
        elif item["role"] == "tool":
            kind, payload = (
                "tool_call_result",
                {
                    "tool_call": {"id": item["tool_call_id"], "name": item["name"]},
                    "message": item,
                    "result": item["content"],
                },
            )
        else:
            kind, payload = "compaction_completed", {"message": item}
        timeline.apply({"type": kind, "payload": payload})
    assert [item["id"] for item in run_block(timeline.snapshot())["items"]] == [
        item["id"] for item in run_block(history_timeline(messages))["items"]
    ]


def test_external_activity_is_distinct_and_keeps_raw_data_out_of_timeline():
    original = message(
        "imported",
        "assistant",
        content="old result",
        external_history={"source": "codex", "kind": "tool_activity", "raw": {"opaque": "hidden"}},
    )
    items = history_timeline([original])
    assert items[0]["type"] == "external_history"
    assert items[0]["message"]["external_history"] == {"source": "codex", "kind": "tool_activity"}
    assert original["external_history"]["raw"] == {"opaque": "hidden"}

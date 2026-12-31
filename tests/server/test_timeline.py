"""Shared conversation transport: retention, patches, artifacts and cleanup."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import aclosing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from starlette.requests import ClientDisconnect

from core.chat import ChatMessage
from core.chat.events import _emit_message_event, _emit_streaming_assistant_events
from core.chat.messages import COMPACTION_SUMMARY_END_MARKER
from core.chat.output_files import AssistantFileReference
from core.compaction._overflow import OVERFLOW_SUMMARY_NOTICE
from core.compaction.compaction import (
    COMPACTION_CONTINUATION_REFERENCE_PREFIX,
    COMPACTION_REFERENCE_PREFIX,
)
from core.runs import Run, RunTimeline
from core.sessions import SessionAddress, SessionMessagePage
from core.tools import tool_success
from server import timeline
from server.file_delivery import FileDelivery
from server.timeline import (
    TimelineStreamingResponse,
    project_timeline_history,
    sse_timeline,
    timeline_children,
    timeline_snapshot,
    window_timeline_update,
)


@pytest.mark.parametrize("child_limit", [0, 1])
def test_history_usage_survives_windowing_and_absent_incremental_assistants(
    child_limit: int,
) -> None:
    usage = {"input_tokens": 120, "output_tokens": 15}
    response = project_timeline_history(
        {
            "messages": [
                {"id": "u1", "role": "user", "content": "Question", "editable": True},
                {"id": "a1", "role": "assistant", "content": "Answer", "usage": usage},
                {"id": "a2", "role": "assistant", "content": "Later text without usage"},
            ],
            "incremental": False,
        },
        child_limit=child_limit,
    )
    assert response["last_usage"] == usage
    assert response["messages"] == [
        {"id": "u1", "role": "user", "content": "Question", "editable": True}
    ]
    for incremental in (False, True):
        empty = project_timeline_history(
            {"messages": [], "incremental": incremental}, child_limit=child_limit
        )
        if incremental:
            assert "last_usage" not in empty
        else:
            assert empty["last_usage"] is None


def test_live_overlay_keeps_each_stored_message_at_its_own_position() -> None:
    active = run()
    user = replace(ChatMessage.user("new question"), id="shared").to_dict()
    error = replace(ChatMessage.error("provider", "later error"), id="shared").to_dict()
    active.emit("user_message_persisted", {"message": user})
    active.emit("error_message_persisted", {"message": error})
    messages = [
        {**user, "content": "old question", "history_run_id": "prior", "history_sequence": 0},
        {**user, "history_run_id": active.id, "history_sequence": 1, "editable": True},
        {**error, "history_run_id": active.id, "history_sequence": 2},
    ]
    response = project_timeline_history(
        {"messages": messages}, timeline.capture_run_timeline(active)
    )
    assert [item["message"] for item in response["items"] if item["type"] == "message"] == messages

    # Two committed occurrences can be byte-identical. Redelivering the same
    # occurrence, or publishing its Reasoning and answer, still adds it once.
    repeated = replace(
        ChatMessage.assistant(model="test", content="same", reasoning="think"), id="shared"
    )
    for _ in range(2):
        active.emit("assistant_output_delta", {"content_delta": "sa"})
        _emit_streaming_assistant_events(active, repeated)
    error_message = ChatMessage.from_dict(error)
    _emit_message_event(active, "error_message_persisted", error_message)
    last = active.events[-1]
    active.emit(last.type, last.payload)
    messages.extend(
        {**m.to_dict(), "history_run_id": active.id, "history_sequence": i}
        for i, m in enumerate([repeated, repeated, error_message], 3)
    )
    overlay = project_timeline_history(
        {"messages": messages}, timeline.capture_run_timeline(active)
    )
    durable = project_timeline_history({"messages": messages})
    for result in (overlay, durable):
        assert [item["message"] for item in result["items"] if item["type"] == "message"] == [
            messages[0],
            messages[1],
            messages[2],
            messages[-1],
        ]
        children = next(
            item["items"] for item in result["items"] if item["type"] == "assistant_run"
        )
        assert [(item["type"], item["content"]) for item in children] == [
            ("reasoning", "think"),
            ("assistant_output", "same"),
            ("reasoning", "think"),
            ("assistant_output", "same"),
        ]

    # Only the last of two identical Steers is editable. Windowing keeps
    # the same Run-local occurrence and must not mutate the live snapshot.
    steer = {**user, "id": "repeated-steer", "content": "updated request"}
    for sequence in (6, 7):
        active.emit("user_message_persisted", {"message": steer, "queue_item_id": str(sequence)})
        messages.append({**steer, "history_run_id": active.id, "history_sequence": sequence})
    messages[-1]["editable"] = True
    snapshot = timeline.capture_run_timeline(active)
    assert snapshot is not None
    for limit in (1, 2):
        result = project_timeline_history({"messages": messages}, snapshot, child_limit=limit)
        row = next(item for item in result["items"] if item["type"] == "assistant_run")
        assert [child["message"] for child in row["items"][1:]] == messages[-limit:]
    assert "history_sequence" not in json.dumps(snapshot)


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, True])
async def test_windowed_run_stream_and_child_pages_preserve_positions_and_generation(
    live: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = run()
    original = tmp_path / "answer.txt"
    original.write_text("original answer", encoding="utf-8")
    marker = "file:answer.txt"
    messages = [
        ChatMessage.assistant(
            model="test/model",
            content=f"step {i}\n{marker}",
            output_files=[AssistantFileReference(1, str(original), 0, len(marker))],
        )
        for i in range(30)
    ]
    for _ in range(5):
        active.record_tool_call("code_mode")
    active.record_tool_call("read", programmatic=True)
    speed = {"output_tokens_per_second": 50, "first_token_ms": 900, "basis": "streaming"}
    latency = {"first_token_ms": 20, "duration_ms": 25}
    messages[0] = replace(messages[0], usage={"speed": speed})
    messages[-1] = replace(messages[-1], usage={"speed": latency})
    for message in messages:
        active.emit("assistant_output", {"message": message.to_dict()})

    class Session:
        generation_id = "generation"

        async def load_run_page_async(self, run_id: str, **_window: Any) -> SessionMessagePage:
            return SessionMessagePage(
                messages=tuple(messages),
                has_more=False,
                record_sequences=tuple(range(100, 100 + len(messages))),
                record_run_ids=(run_id,) * len(messages),
            )

    class Sessions:
        async def get_async(self, address: SessionAddress) -> Session:
            assert address == SessionAddress(None, "coder", "session-one")
            return Session()

    delivery = FileDelivery()
    mint = delivery._mint_token
    signings: list[Path] = []

    def track_mint(path: Path, status: os.stat_result | None) -> str:
        signings.append(path)
        return mint(path, status)

    monkeypatch.setattr(delivery, "_mint_token", track_mint)
    state = SimpleNamespace(
        file_delivery=delivery,
        runtime=SimpleNamespace(chat_sessions=Sessions()),
        chat_runs=SimpleNamespace(active_run=lambda **_kwargs: active if live else None),
    )
    if not live:
        active.mark_completed(None)
    async with aclosing(
        sse_timeline(state, active, child_limit=3, batch_interval_seconds=0)
    ) as stream:
        initial = data(await anext(stream))
        assert initial["items"][0]["toolCallCount"] == 5
        assert initial["state"]["output_speed"] == {
            **speed,
            "model": "test/model",
            "message_id": messages[0].id,
        }
        assert initial["state"]["output_latency"] == {
            **latency,
            "model": "test/model",
            "message_id": messages[-1].id,
        }
        children = initial["items"][0]["items"]
        gap = children[0]
        assert gap["type"] == "history_gap"
        assert [child["position"] for child in children[1:]] == [27, 28, 29]
        assert signings == [original] * 3
        assert children[-1]["content"].startswith("step 29\n[answer.txt](/api/files/")
        signings.clear()
        page = await timeline_children(
            state,
            SessionAddress(None, "coder", "session-one"),
            active.id,
            gap["before"],
            4,
            "generation",
        )
        assert [child["position"] for child in page["items"][1:]] == [23, 24, 25, 26]
        if not live:
            assert children[-1]["messages"][0]["history_sequence"] == 129
            assert page["items"][-1]["messages"][0]["history_sequence"] == 126
        assert signings == [original] * 4
        assert page["items"][-1]["content"].startswith("step 26\n[answer.txt](/api/files/")
        assert (
            len(
                {
                    child["id"]
                    for child in children + page["items"]
                    if child["type"] != "history_gap"
                }
            )
            == 7
        )
        with pytest.raises(ValueError):
            await timeline_children(
                state,
                SessionAddress(None, "coder", "session-one"),
                active.id,
                gap["before"],
                4,
                "other-generation",
            )
        if live:
            active.record_tool_call("call_tool")
            active.record_tool_call("cron", programmatic=True)
            active.emit(
                "assistant_output",
                {"message": ChatMessage.assistant(model="test/model", content="latest").to_dict()},
            )
            patch = data(await anext(stream))
            assert patch["windowed"] is True
            assert patch["run"]["toolCallCount"] == 6
            assert "order" not in patch
            assert len(patch["children"]) == 1
            assert patch["children"][0]["position"] == 30


def run() -> Run:
    return Run(
        run_id="run-one", agent_id="coder", session_id="session-one", event_retention_limit=4
    )


def data(frame: str) -> dict[str, Any]:
    return cast(
        dict[str, Any],
        json.loads(next(line[6:] for line in frame.splitlines() if line.startswith("data: "))),
    )


def test_windowed_patch_updates_unloaded_children_and_moves_delivered_text() -> None:
    text = {"id": "text", "type": "assistant_output", "content": "Hello"}
    tool = {"id": "tool", "type": "tool_call", "status": "running"}

    def frame(sequence: int, children: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "run_id": "one",
            "sequence": sequence,
            "state": {},
            "terminal": False,
            "items": [{"id": "one", "type": "assistant_run", "items": children}],
        }

    known = {"text"}
    patch = window_timeline_update(
        frame(1, [text, tool]),
        frame(2, [{**tool, "status": "success"}, {**text, "content": "Hello world"}]),
        known,
    )
    assert patch["children"] == [{**tool, "status": "success", "position": 0}]
    assert patch["child_updates"] == [
        {"id": "text", "type": "assistant_output", "append": {"content": " world"}}
    ]
    assert patch["positions"] == {"text": 1}
    assert known == {"text", "tool"}


@pytest.mark.asyncio
@pytest.mark.parametrize("child_limit", [0, 3])
async def test_snapshot_survives_replay_eviction_and_patches_only_new_text(
    child_limit: int,
) -> None:
    active = run()
    state = SimpleNamespace(file_delivery=FileDelivery())
    active.emit("run_started")
    for _ in range(20):
        active.emit("assistant_output_delta", {"content_delta": "x" * 1000})
    assert len(active.events) == 4
    projection = active.timeline
    async with aclosing(
        sse_timeline(state, active, batch_interval_seconds=0, child_limit=child_limit)
    ) as stream:
        initial = data(await anext(stream))
        [row] = initial["items"]
        [child] = row["items"]
        assert child["content"] == "x" * 20_000
        assert "events" not in child
        active.emit("assistant_output_delta", {"content_delta": "tail"})
        frame = await anext(stream)
        patch = data(frame)
        assert patch["base_sequence"] == initial["sequence"]
        assert {"children", "state", "terminal", "positions", "remove_children"}.isdisjoint(patch)
        assert patch["child_updates"] == [
            {
                "id": child["id"],
                "type": "assistant_output",
                "append": {"content": "tail"},
            }
        ]
        assert len(frame) < 1800

        # A reconnect can materialize pending chunks between frames. Both
        # readers must still see a later canonical replacement, even when
        # it diverges after the last full snapshot the first reader used.
        async with aclosing(sse_timeline(state, active, batch_interval_seconds=0)) as other:
            reconnected = data(await anext(other))
            assert reconnected["items"][0]["items"][0]["content"] == child["content"] + "tail"
        active.emit("assistant_output", {"message": {"content": child["content"] + "final"}})
        settled = data(await anext(stream))
        update = settled["child_updates"][0]
        assert settled["base_sequence"] == patch["sequence"]
        assert update["set"]["content"] == child["content"] + "final"
        active.mark_completed(None)
        assert active.timeline is None
        terminal = data(await anext(stream))
        assert terminal["terminal"] is True
        assert terminal["run"]["status"] == "completed"
        assert projection is not None
        assert projection.snapshot()[0]["items"][0]["content"].endswith("final")
        with pytest.raises(StopAsyncIteration):
            await anext(stream)


@pytest.mark.asyncio
async def test_timeline_reports_settled_run_after_terminal_projection_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = run()

    class EmptySession:
        async def load_run_page_async(self, run_id: str, **_window: Any) -> SessionMessagePage:
            return SessionMessagePage(messages=(), has_more=False)

    async def get_session(address: SessionAddress) -> EmptySession:
        return EmptySession()

    state = SimpleNamespace(
        file_delivery=None,
        runtime=SimpleNamespace(chat_sessions=SimpleNamespace(get_async=get_session)),
    )
    async with aclosing(sse_timeline(state, active, batch_interval_seconds=0)) as stream:
        initial = data(await anext(stream))
        assert initial["terminal"] is False

        def unavailable(*args: Any) -> None:
            raise ValueError("test-owned terminal projection failure")

        monkeypatch.setattr(timeline.RunTimeline, "apply", unavailable)
        active.mark_completed(None)
        terminal = data(await anext(stream))
        assert terminal["sequence"] == active.last_sequence
        assert terminal["terminal"] and terminal["run"]["status"] == "completed"
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    async with aclosing(sse_timeline(state, active)) as reconnected:
        snapshot = data(await anext(reconnected))
        assert snapshot["terminal"] and snapshot["items"][0]["status"] == "completed"
        with pytest.raises(StopAsyncIteration):
            await anext(reconnected)

    # A reconnect racing shutdown must end before trying to reload durable History.
    shutdown = asyncio.Event()
    shutdown.set()
    state.runtime.chat_sessions = None
    async with aclosing(sse_timeline(state, active, shutdown_event=shutdown)) as stopping:
        with pytest.raises(StopAsyncIteration):
            await anext(stopping)


@pytest.mark.asyncio
async def test_timeline_preserves_tool_data_resembling_an_assistant_node(tmp_path: Path) -> None:
    active = run()
    state = SimpleNamespace(file_delivery=FileDelivery())
    arguments = {"type": "assistant_output", "messages": ["from a document"]}
    result = tool_success({"widget_reference": {"id": "data", "title": "Result JSON"}})
    image = tmp_path / "private" / "report.png"
    display = {"media_files": [{"kind": "image", "path": str(image)}]}
    async with aclosing(sse_timeline(state, active, batch_interval_seconds=0)) as stream:
        await anext(stream)
        active.emit(
            "tool_call_started",
            {
                "tool_call": {
                    "id": "call",
                    "name": "inspect",
                    "arguments": arguments,
                }
            },
        )
        patch = data(await anext(stream))
        assert patch["children"][0]["arguments"] == arguments
        active.emit(
            "tool_call_result",
            {
                "tool_call": {"id": "call", "name": "inspect"},
                "result": result,
                "display": display,
            },
        )
        update = data(await anext(stream))["child_updates"][0]["set"]
        assert update["result"] == result
        assert update["display"]["media"][0]["url"].startswith("/api/files/")
        assert "media_files" not in update["display"]
        assert json.dumps(str(image)) not in json.dumps(update)
    async with aclosing(sse_timeline(state, active)) as reconnected:
        snapshot = data(await anext(reconnected))
        child = snapshot["items"][0]["items"][0]
        assert child["arguments"] == arguments
        assert child["result"] == result
        assert child["display"] == update["display"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reasoning_summary", [False, True])
async def test_timeline_delivers_after_idle_and_batches_a_burst(
    monkeypatch, reasoning_summary: bool
) -> None:
    active = run()
    now = 0.0
    waits = []

    def emit(text: str, section: int = 0) -> None:
        if reasoning_summary:
            active.emit(
                "reasoning_delta",
                {"reasoning_delta": text, "summary_index": section, "summary_text": text},
            )
        else:
            active.emit("assistant_output_delta", {"content_delta": text})

    async def batch(_run: Run, delay: float) -> None:
        nonlocal now
        waits.append(delay)
        emit("c", section=1)
        now += delay

    monkeypatch.setattr(timeline, "monotonic", lambda: now)
    monkeypatch.setattr(timeline, "_wait_for_batch", batch)
    async with aclosing(sse_timeline(SimpleNamespace(file_delivery=None), active)) as stream:
        initial = data(await anext(stream))
        now = 0.120
        emit("a")
        first = data(await anext(stream))
        assert first["base_sequence"] == initial["sequence"]
        assert first["children"][0]["content"] == "a"
        assert waits == []

        now += 0.010
        emit("b")
        burst = data(await anext(stream))
        assert waits == pytest.approx([0.040])
        assert burst["base_sequence"] == first["sequence"]
        assert burst["child_updates"][0]["append"]["content"] == "bc"
        if reasoning_summary:
            assert burst["child_updates"][0]["set"]["reasoningSummary"] == ["ab", "c"]


@pytest.mark.asyncio
@pytest.mark.parametrize("child_limit", [0, 3])
async def test_reasoning_and_tool_stream_shortcuts_preserve_full_diff_frames(
    child_limit: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    active = run()
    delivery = FileDelivery()
    state = SimpleNamespace(file_delivery=delivery)
    widget = delivery.widget_url("payload")
    active.emit("user_message_persisted", {"message": ChatMessage.user("Request").to_dict()})
    second = 0
    clock = SimpleNamespace(now=lambda zone: datetime(2026, 1, 1, 0, 0, second, tzinfo=zone))
    monkeypatch.setattr("core.runs.run.datetime", clock)
    active.emit("reasoning_delta", {"reasoning_delta": "Plan"})
    args: dict[str, Any] = {
        "batch_interval_seconds": 0,
        "child_limit": child_limit,
        "file_actor": "device",
    }
    update = timeline._StreamSnapshot.update
    direct_sequences: list[int] = []

    def observe_update(cursor: timeline._StreamSnapshot, run: Run, projection: RunTimeline):
        result = update(cursor, run, projection)
        if result is not None:
            direct_sequences.append(result[0]["sequence"])
        return result

    monkeypatch.setattr(timeline._StreamSnapshot, "update", observe_update)
    async with (
        aclosing(sse_timeline(state, active, **args)) as direct,
        aclosing(sse_timeline(state, active, **args)) as full_diff,
    ):
        assert await anext(direct) == await anext(full_diff)

        async def frames_match() -> dict[str, Any]:
            frame = await anext(direct)
            with monkeypatch.context() as patch:
                patch.setattr(timeline._StreamSnapshot, "update", lambda *_args: None)
                assert frame == await anext(full_diff)
            return data(frame)

        second = 12
        # Publication can be delayed by batching. Keep the measured time.
        active.emit("reasoning_delta", {"reasoning_delta": " complete", "duration_ms": 11975})
        thought = await frames_match()
        assert thought["sequence"] in direct_sequences
        assert thought["child_updates"][0]["set"]["durationEstimateMs"] == 11975

        # A late Tool preview cannot extend the estimate. Its argument
        # stream can use the narrow path independently of Reasoning.
        second = 17
        active.emit(
            "tool_call_delta",
            {"tool_call_id": "draft", "name_delta": "write", "arguments_delta": '{"content":"'},
        )
        preview_frame = await frames_match()
        assert preview_frame["children"][0]["status"] == "preparing"
        assert "child_updates" not in preview_frame
        for fragment in ("x" * 36_000, "y" * 12_000):
            active.emit("tool_call_delta", {"tool_call_id": "draft", "arguments_delta": fragment})
        append = await frames_match()
        assert append["sequence"] in direct_sequences
        assert append["child_updates"][0]["append"]["partialArgumentsText"] == (
            "x" * 36_000 + "y" * 12_000
        )
        active.emit(
            "tool_call_delta",
            {
                "tool_call_id": "draft",
                "arguments_delta": f'","reasoning_scope":"private","url":"{widget}"}}',
                "preview_arguments": {
                    "content": "x" * 200 + "…",
                    "reasoning_scope": "private",
                    "url": widget,
                },
            },
        )
        argument_patch = await frames_match()
        assert argument_patch["sequence"] in direct_sequences
        preview = argument_patch["child_updates"][0]["set"]["previewArguments"]
        assert "reasoning_scope" not in preview
        claims = delivery.access_claims(preview["url"])
        assert claims is not None and claims["actor"] == "device"
        active.emit("tool_call_delta", {"tool_call_id": "call", "previous_tool_call_id": "draft"})
        await frames_match()
        call = {"id": "call", "name": "write", "arguments": {"content": "complete"}}
        active.emit("tool_call_started", {"tool_call": call})
        await frames_match()
        for text in ("fresh", "fresh", "last"):
            active.emit(
                "tool_call_output",
                {"tool_call_id": "call", "command_id": "command", "output": text},
            )
            frame = await frames_match()
            assert frame["sequence"] in direct_sequences
            if text == "last":
                assert frame["child_updates"][0]["set"] == {"output": "last"}
        active.emit("tool_call_result", {"tool_call": call, "result": {"ok": True}})
        await frames_match()
        active.emit(
            "tool_call_output", {"tool_call_id": "call", "command_id": "command", "output": "late"}
        )
        assert "child_updates" not in await frames_match()
        active.request_cancel(reason="user")
        active.mark_cancelled()
        assert (await frames_match())["terminal"] is True


@pytest.mark.asyncio
async def test_outer_row_placement_and_controls_have_explicit_patches() -> None:
    active = run()
    async with aclosing(
        sse_timeline(SimpleNamespace(file_delivery=None), active, batch_interval_seconds=0)
    ) as stream:
        initial = data(await anext(stream))
        user = ChatMessage.user("hello").to_dict()
        active.emit("user_message_persisted", {"message": user})
        patch = data(await anext(stream))
        assert patch["item_order"] == [patch["upsert"][0]["id"], initial["items"][0]["id"]]
        assert patch["upsert"][0]["message"] == user
        assert patch["upsert"][0]["run_id"] == active.id
        active.model_reference = "openai/gpt::subscription:work"
        active.emit(
            "model_step_usage", {"iteration_count": 1, "context_usage": {"input_tokens": 123}}
        )
        patch = data(await anext(stream))
        assert patch["state"]["context_usage"] == {"input_tokens": 123}
        assert patch["state"]["model_reference"] == active.model_reference
        assert patch["run"]["iterationCount"] == 1
        active.set_compaction_state("idle")
        idle = data(await anext(stream))
        active.set_compaction_state("pending")
        active.set_compaction_state("idle")
        controls_update = data(await anext(stream))
        assert controls_update["state"]["controls"] == idle["state"]["controls"]
        assert controls_update["state"]["controls_sequence"] == active.last_sequence
        active.emit(
            "error_message_persisted",
            {"message": ChatMessage.error("provider", "failure").to_dict()},
        )
        error = data(await anext(stream))
        for _ in range(2):
            active.emit("goal_event_recorded", {"id": "change", "event": "resumed"})
        follow_up = data(await anext(stream))
        [goal] = follow_up["upsert"]
        assert follow_up["item_order"] == [*error["item_order"], goal["id"]]
        assert goal["run_id"] == active.id
        assert goal["message"]["event"] == "resumed"
        assert goal["type"] == goal["message"]["role"] == "goal_event"


@pytest.mark.asyncio
async def test_compaction_separator_shows_only_generated_text_live_and_from_history() -> None:
    active = run()
    summary = f"    Indented text\n\n{COMPACTION_SUMMARY_END_MARKER}\nQuoted above."
    framed = (
        f"{COMPACTION_CONTINUATION_REFERENCE_PREFIX}\n{summary}\n{COMPACTION_SUMMARY_END_MARKER}"
    )
    checkpoint = ChatMessage.compaction_checkpoint(
        summary=framed, projection=[], compacted_token_count=100
    ).to_dict()
    active.emit("compaction_started")
    async with aclosing(
        sse_timeline(SimpleNamespace(file_delivery=None), active, batch_interval_seconds=0)
    ) as stream:
        await anext(stream)
        active.emit("compaction_completed", {"message": checkpoint})
        patch = data(await anext(stream))
        assert patch["child_updates"][0]["set"]["message"]["content"] == summary

    history = project_timeline_history(
        {
            "messages": [
                {**checkpoint, "history_run_id": active.id},
                {
                    **checkpoint,
                    "id": "standalone",
                    "content": (
                        f"{COMPACTION_REFERENCE_PREFIX}\n{OVERFLOW_SUMMARY_NOTICE}\n\n"
                        f"{summary}\n{COMPACTION_SUMMARY_END_MARKER}"
                    ),
                },
                {**checkpoint, "id": "unframed", "content": summary},
            ]
        }
    )
    saved_run, standalone, unframed = history["items"]
    assert saved_run["items"][0]["message"]["content"] == summary
    assert standalone["message"]["content"] == summary
    assert unframed["message"]["content"] == summary
    assert history["messages"][0]["content"] == checkpoint["content"] == framed


@pytest.mark.asyncio
async def test_live_and_reconnected_artifacts_use_same_public_content(tmp_path: Path) -> None:
    artifact = tmp_path / "report.txt"
    artifact.write_text("report", encoding="utf-8")
    content = f"file:{artifact.as_posix()}"
    message = ChatMessage.assistant(
        model="test/model",
        content=content,
        output_files=[
            AssistantFileReference(
                path=str(artifact), line_index=0, start_index=0, end_index=len(content)
            )
        ],
    )
    active = run()
    state = SimpleNamespace(file_delivery=FileDelivery())
    async with aclosing(sse_timeline(state, active, batch_interval_seconds=0)) as stream:
        await anext(stream)
        active.emit("assistant_output_delta", {"content_delta": content})
        await anext(stream)
        active.emit("assistant_output", {"message": message.to_dict()})
        patch = data(await anext(stream))
        final = patch["child_updates"][0]
        assert "/api/files/" in final["set"]["content"]
        assert "content" not in final.get("append", {})
        assert final["set"]["messages"] == [
            {
                "id": message.id,
                "role": "assistant",
                "model": "test/model",
                "timestamp": message.timestamp,
            }
        ]
    active.mark_completed(None)
    summary = ChatMessage.run_summary(
        run_id=active.id,
        status="completed",
        iteration_count=1,
        timing={
            "started_at": active.created_at,
            "completed_at": active.updated_at,
            "duration_ms": 1,
        },
    )

    class Session:
        async def load_run_page_async(self, run_id: str, **_window: Any) -> SessionMessagePage:
            return SessionMessagePage(
                messages=(message, summary),
                has_more=False,
                record_sequences=(0, 1),
                record_run_ids=(run_id, run_id),
            )

    class Sessions:
        async def get_async(self, _address: Any) -> Session:
            return Session()

    state.runtime = SimpleNamespace(chat_sessions=Sessions())
    reconnected = await timeline_snapshot(state, active)
    [row] = reconnected["items"]
    assert "/api/files/" in row["items"][0]["content"]
    assert row["items"][0]["file_links"] == final["set"]["file_links"]
    assert row["items"][0]["copy_content"] == final["set"]["copy_content"] == "report.txt"
    assert "file_links" not in row["items"][0]["messages"][0]
    assert "content" not in row["items"][0]["messages"][0]
    assert "output_files" not in json.dumps(reconnected)
    assert reconnected["terminal"] is True


@pytest.mark.asyncio
async def test_response_closes_pending_projection_wait_on_socket_failure() -> None:
    active = run()
    initial_tasks = asyncio.all_tasks()
    stream = sse_timeline(SimpleNamespace(file_delivery=None), active, heartbeat_interval_seconds=0)
    response = TimelineStreamingResponse(stream, media_type="text/event-stream")
    bodies = 0

    async def send(message: dict[str, Any]) -> None:
        nonlocal bodies
        if message["type"] == "http.response.body":
            bodies += 1
            if bodies == 2:
                raise OSError("socket closed")

    async def receive() -> dict[str, Any]:
        await asyncio.Future()
        raise AssertionError("unreachable")

    with pytest.raises(ClientDisconnect):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    assert not [task for task in asyncio.all_tasks() - initial_tasks if not task.done()]

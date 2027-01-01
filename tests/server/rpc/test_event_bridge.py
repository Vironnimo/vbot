"""Tests for bridging core lifecycle events into server event-bus payloads."""

from __future__ import annotations

import asyncio
import gc
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from weakref import WeakValueDictionary, ref

import pytest

from core.activity import IDLE, FinishedWork, SessionActivityState, WaitingFor
from core.runs import (
    ASSISTANT_OUTPUT_EVENT,
    COMPACTION_ABORTED_EVENT,
    COMPACTION_COMPLETED_EVENT,
    COMPACTION_STARTED_EVENT,
    MODEL_STEP_USAGE_EVENT,
    PROVIDER_REQUEST_STATUS_EVENT,
    REASONING_EVENT,
    RUN_COMPLETED_EVENT,
    RUN_FAILED_EVENT,
    RUN_INTERRUPTED_EVENT,
    RUN_STARTED_EVENT,
    STREAM_ATTEMPT_RESTARTED_EVENT,
    TOOL_CALL_OUTPUT_EVENT,
    TOOL_CALL_RESULT_EVENT,
    TOOL_CALL_STARTED_EVENT,
    USER_MESSAGE_EVENT,
    Run,
    RunEvent,
    RunKind,
)
from core.sessions import SessionAddress
from core.subagents import SUBAGENT_SESSION_STARTED_EVENT, SUBAGENT_STATUS_CHANGED_EVENT
from server._app_lifecycle import _unregister_session_activity_bridge
from server.events import (
    ALLOWED_SERVER_EVENT_TYPES,
    SESSION_ACTIVITY_CHANGED_EVENT,
    ServerEventBus,
)
from server.file_delivery import FileDelivery
from server.rpc import event_bridge
from server.rpc.event_bridge import (
    RUN_DELTA_EVENT_TYPES,
    RUN_OUTPUT_EVENT_TYPES,
    RUN_SOURCE_SESSION_FIELD,
    SERVER_EVENT_TYPES,
    QueuedRunItem,
    _bridge_queued_item_to_event_bus,
    _publish_run_events,
    _server_event_from_run_event,
    bridge_run_to_event_bus,
    publish_resource_changed,
    publish_session_activity_changed,
)

JsonObject = dict[str, Any]

_TIMING = {
    "started_at": "2026-05-03T14:30:01+00:00",
    "completed_at": "2026-05-03T14:30:02+00:00",
    "duration_ms": 1000,
}


def _event(event_type: str, payload: JsonObject) -> RunEvent:
    return RunEvent(
        sequence=9,
        run_id="run-1",
        agent_id="builder",
        session_id="sess-uuid",
        type=event_type,
        payload=payload,
    )


def _fail_start(future: asyncio.Future[Run]) -> None:
    future.set_exception(RuntimeError("queued start boom"))


def _cancel_start(future: asyncio.Future[Run]) -> None:
    future.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settle", "logged"),
    [
        pytest.param(_fail_start, True, id="failed-start"),
        pytest.param(_cancel_start, False, id="cancelled"),
    ],
)
async def test_queued_item_bridge_logs_only_a_failed_run_start(
    caplog: pytest.LogCaptureFixture,
    settle: Callable[[asyncio.Future[Run]], None],
    logged: bool,
) -> None:
    future: asyncio.Future[Run] = asyncio.get_running_loop().create_future()
    _bridge_queued_item_to_event_bus(
        SimpleNamespace(event_bus=None), cast(QueuedRunItem, SimpleNamespace(future=future))
    )

    caplog.set_level(logging.WARNING, logger="vbot.server.rpc.event_bridge")
    settle(future)
    await asyncio.sleep(0)

    records = [record for record in caplog.records if record.name == "vbot.server.rpc.event_bridge"]
    # A failed start is never swallowed silently; cancellation stays silent.
    assert [record.exc_info is not None for record in records] == ([True] if logged else [])


@pytest.mark.parametrize(
    ("run_fields", "source_session_id", "attribution"),
    [
        pytest.param({}, "", {"project_id": None, "run_kind": "user"}, id="identity-run"),
        # The project rides beside the bare agent id so the client can rebuild the
        # ``agent@project`` address it keys a project Session by.
        pytest.param(
            {"project_id": "vbot"}, "", {"project_id": "vbot", "run_kind": "user"}, id="project-run"
        ),
        pytest.param(
            {"run_kind": RunKind.MEMORY_REFLECTION, "contributes_to_agent_activity": False},
            "source-uuid",
            {
                "project_id": None,
                "run_kind": "memory_reflection",
                "contributes_to_agent_activity": False,
                RUN_SOURCE_SESSION_FIELD: "source-uuid",
            },
            id="review-fork",
        ),
    ],
)
@pytest.mark.asyncio
async def test_run_started_event_carries_the_run_address_and_attribution(
    run_fields: JsonObject, source_session_id: str, attribution: JsonObject
) -> None:
    event = RunEvent(
        sequence=1,
        run_id="run-1",
        agent_id="builder",
        session_id="sess-uuid",
        type=RUN_STARTED_EVENT,
        payload={"status": "running", "queue_item_id": "qi-abc-123"},
        **run_fields,
    )

    summary = await _server_event_from_run_event(event, source_session_id=source_session_id)

    assert summary == {
        "type": "run_started",
        "payload": {
            "run_id": "run-1",
            "agent_id": "builder",
            "session_id": "sess-uuid",
            "run_event_type": RUN_STARTED_EVENT,
            "run_event_sequence": 1,
            "run_event_timestamp": event.timestamp,
            # The queue item id lets the client drop the item it queued.
            "output": {"status": "running", "queue_item_id": "qi-abc-123"},
            **attribution,
        },
    }


_SESSION_USAGE = {"input_tokens": 1200, "cache_read_tokens": 900}
_CONTEXT_USAGE = {"tokens": 1245, "estimated": False}
_CHANGE_STATS = {
    "files": 1,
    "added": 2,
    "removed": 0,
    "paths": ["/repo/a.py"],
    "file_stats": [{"path": "/repo/a.py", "added": 2, "removed": 0}],
}


@pytest.mark.parametrize(
    ("event_type", "event_payload", "projected", "withheld"),
    [
        pytest.param(
            RUN_COMPLETED_EVENT,
            {
                "status": "completed",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "estimated": True,
                    "reasoning_meta": {"secret": "opaque"},
                },
                "session_usage": _SESSION_USAGE,
                "context_usage": _CONTEXT_USAGE,
                "timing": _TIMING,
                "change_stats": _CHANGE_STATS,
                "iteration_count": 3,
            },
            {
                "status": "completed",
                "usage": {"input_tokens": 100, "output_tokens": 50, "estimated": True},
                "session_usage": _SESSION_USAGE,
                "context_usage": _CONTEXT_USAGE,
                "timing": _TIMING,
                "change_stats": _CHANGE_STATS,
                "iteration_count": 3,
            },
            (),
            id="completed-with-usage",
        ),
        pytest.param(
            RUN_COMPLETED_EVENT,
            {"status": "completed"},
            {"status": "completed"},
            (
                "usage",
                "session_usage",
                "context_usage",
                "timing",
                "change_stats",
                "completion_read",
            ),
            id="completed-without-usage",
        ),
        # Only a completed Run reports usage; internal continuation state stays hidden.
        pytest.param(
            RUN_FAILED_EVENT,
            {
                "status": "failed",
                "error": "Provider request failed",
                "usage": {"input_tokens": 10},
                "timing": _TIMING,
                "continuation": {"checkpoint_id": "checkpoint-one", "cause": "network"},
            },
            {"status": "failed", "error": "Provider request failed", "timing": _TIMING},
            ("usage", "continuation"),
            id="failed",
        ),
        pytest.param(
            RUN_INTERRUPTED_EVENT,
            {
                "status": "interrupted",
                "cause": "network",
                "change_stats": _CHANGE_STATS,
                "completion_read": True,
            },
            {
                "status": "interrupted",
                "cause": "network",
                "change_stats": _CHANGE_STATS,
                "completion_read": True,
            },
            ("error",),
            id="interrupted",
        ),
    ],
)
@pytest.mark.asyncio
async def test_terminal_events_project_only_their_completion_facts(
    event_type: str, event_payload: JsonObject, projected: JsonObject, withheld: tuple[str, ...]
) -> None:
    summary = await _server_event_from_run_event(_event(event_type, event_payload))

    assert summary["type"] == event_type
    assert {key: summary["payload"][key] for key in projected} == projected
    assert set(withheld).isdisjoint(summary["payload"])


@pytest.mark.parametrize(
    ("event_type", "payload"),
    [
        pytest.param(
            MODEL_STEP_USAGE_EVENT,
            {
                "usage": {"input_tokens": 1200, "output_tokens": 45},
                "session_usage": {"input_tokens": 4200},
            },
            id="model-step-usage",
        ),
        pytest.param(
            COMPACTION_STARTED_EVENT, {"context_tokens_before": 250_000}, id="compaction-started"
        ),
        pytest.param(
            COMPACTION_COMPLETED_EVENT,
            {
                "message": {"id": "message-one", "role": "compaction_checkpoint"},
                "checkpoint": {"id": "checkpoint-one", "summary": "Earlier work"},
                "checkpoint_id": "checkpoint-one",
            },
            id="compaction-completed",
        ),
        pytest.param(COMPACTION_ABORTED_EVENT, {"reason": "failed"}, id="compaction-aborted"),
        pytest.param(
            "speech_playback",
            {"tool_call_id": "call-speech", "url": "/api/speech/playback/speech-one"},
            id="speech-playback",
        ),
        # Provider retry progress reaches observers without becoming a failure.
        pytest.param(
            PROVIDER_REQUEST_STATUS_EVENT,
            {
                "state": "retrying",
                "model": "fixture/model",
                "attempt": 2,
                "max_attempts": 4,
                "error_kind": "timeout",
                "delay_seconds": 1.0,
            },
            id="provider-retry",
        ),
    ],
)
@pytest.mark.asyncio
async def test_progress_events_bridge_as_run_output(event_type: str, payload: JsonObject) -> None:
    summary = await _server_event_from_run_event(_event(event_type, payload))

    assert summary["type"] == "run_output"
    assert summary["payload"]["run_event_type"] == event_type
    assert summary["payload"]["output"] == payload
    assert "error" not in summary["payload"]


@pytest.mark.asyncio
async def test_shared_bus_only_projects_queue_and_tool_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event_bus = ServerEventBus()
    run = Run(run_id="run-one", agent_id="agent-1", session_id="session-1")
    message = {"role": "assistant", "content": "answer", "output_files": [{"path": "file"}]}
    call = {"id": "call-one", "name": "bash"}
    display = {"media_files": [{"path": "file", "kind": "image"}]}
    run.emit(USER_MESSAGE_EVENT, {"message": {"role": "user", "content": "original"}})
    run.emit(ASSISTANT_OUTPUT_EVENT, {"message": message})
    run.emit(REASONING_EVENT, {"message": {**message, "reasoning": "reasoning"}})
    run.emit(
        USER_MESSAGE_EVENT,
        {"queue_item_id": "queued-one", "message": {"role": "user", "content": "steer"}},
    )
    run.emit(
        TOOL_CALL_STARTED_EVENT,
        {"tool_call": {**call, "arguments": {"command": "output"}}, "display": display},
    )
    run.emit(
        TOOL_CALL_RESULT_EVENT,
        {"tool_call": call, "result": {"ok": True, "data": {"text": "output"}}, "display": display},
    )
    run.emit(RUN_COMPLETED_EVENT, {"status": "completed"})
    delivery = FileDelivery()

    def unexpected_file_projection(_record: JsonObject) -> JsonObject:
        pytest.fail("The shared bus projected transcript files")

    monkeypatch.setattr(delivery, "project_message", unexpected_file_projection)
    await _publish_run_events(event_bus, run, file_delivery=delivery)
    assert [
        (event["payload"]["run_event_type"], event["payload"]["output"])
        for event in event_bus.events
        if event["type"] == "run_output"
    ] == [
        (USER_MESSAGE_EVENT, {"queue_item_id": "queued-one"}),
        (TOOL_CALL_STARTED_EVENT, {"tool_call": call}),
        (TOOL_CALL_RESULT_EVENT, {"tool_call": call, "status": "success"}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "result", "display", "status"),
    [
        ("bash", {"ok": True, "data": {"status": "stopped"}}, {}, "cancelled"),
        ("code_mode", {"ok": True, "data": {"status": "timed_out"}}, {}, "failed"),
        ("execute_code", {"ok": True, "data": {"status": "timed_out"}}, {}, "failed"),
        (
            "read",
            {"ok": True, "data": {}},
            {"details": [{"type": "notice", "level": "error", "text": "partial result"}]},
            "partial",
        ),
        ("test", "unstructured output", {}, None),
    ],
)
async def test_shared_bus_summarizes_tool_outcomes(
    name: str, result: Any, display: JsonObject, status: str | None
) -> None:
    call = {"id": "call-one", "name": name}
    summary = await _server_event_from_run_event(
        _event(TOOL_CALL_RESULT_EVENT, {"tool_call": call, "result": result, "display": display})
    )
    expected: JsonObject = {"tool_call": call}
    if status is not None:
        expected["status"] = status
    assert summary["payload"]["output"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("autoplay", [True, False, None], ids=["autoplay", "manual", "failed"])
async def test_speech_result_keeps_playback_facts(autoplay: bool | None) -> None:
    call = {"id": "call-speech", "name": "generate_speech"}
    artifact: JsonObject = {"kind": "speech", "url": "/api/speech/artifacts/aud-one"}
    result = (
        {
            "ok": True,
            "data": {"artifact": {"path": "/local/audio"}},
            "artifacts": [{**artifact, "autoplay": autoplay}],
        }
        if autoplay is not None
        else {"ok": False, "error": {"message": "failed"}}
    )
    summary = await _server_event_from_run_event(
        _event(TOOL_CALL_RESULT_EVENT, {"tool_call": call, "result": result})
    )
    expected: JsonObject = {
        "tool_call": call,
        "status": "failed" if autoplay is None else "success",
    }
    if autoplay is not None:
        if not autoplay:
            artifact["autoplay"] = False
        expected["result"] = {"ok": True, "data": {"artifact": artifact}}
    assert summary["payload"]["output"] == expected


@pytest.mark.parametrize(
    ("kind", "scope", "payload"),
    [
        # No data beyond the kind: the client re-fetches through its normal RPC.
        pytest.param("models", None, {"kind": "models"}, id="kind-only"),
        pytest.param(
            "queue",
            {"session_id": "s-1"},
            {"kind": "queue", "scope": {"session_id": "s-1"}},
            id="scoped",
        ),
    ],
)
def test_publish_resource_changed_signals_the_kind_and_its_scope(
    kind: str, scope: JsonObject | None, payload: JsonObject
) -> None:
    state = SimpleNamespace(event_bus=ServerEventBus())

    publish_resource_changed(state, kind, scope=scope)

    assert [(event["type"], event["payload"]) for event in state.event_bus.events] == [
        ("resource_changed", payload)
    ]


def test_publish_resource_changed_rejects_unknown_kind() -> None:
    state = SimpleNamespace(event_bus=ServerEventBus())

    with pytest.raises(ValueError):
        publish_resource_changed(state, "bogus")

    assert state.event_bus.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_fields", "terminal_type", "lifecycle_fields"),
    [
        pytest.param({}, RUN_COMPLETED_EVENT, {"project_id": None}, id="identity-run"),
        pytest.param({"schedule_id": "job-1"}, RUN_FAILED_EVENT, {}, id="schedule"),
        pytest.param({"history_edit": True}, RUN_COMPLETED_EVENT, {}, id="edited-history"),
        pytest.param(
            {"project_id": "vbot"}, RUN_FAILED_EVENT, {"project_id": "vbot"}, id="project-run"
        ),
        # A review fork is excluded from Agent activity yet still invalidates; its
        # source Session comes from the Run itself, without a Session read.
        pytest.param(
            {
                "run_kind": RunKind.MEMORY_REFLECTION,
                "contributes_to_agent_activity": False,
                "source_session_id": "source-uuid",
            },
            RUN_COMPLETED_EVENT,
            {"contributes_to_agent_activity": False, RUN_SOURCE_SESSION_FIELD: "source-uuid"},
            id="review-fork",
        ),
    ],
)
async def test_run_timeline_bridges_lifecycle_events_and_invalidates_its_exact_session(
    run_fields: JsonObject, terminal_type: str, lifecycle_fields: JsonObject
) -> None:
    event_bus = ServerEventBus()
    run = Run(run_id="run-one", agent_id="agent-1", session_id="session-1", **run_fields)
    run.emit(RUN_STARTED_EVENT, {"status": "running"})
    if run.history_edit:
        run.emit(USER_MESSAGE_EVENT, {"message": {"role": "user", "content": "replacement"}})
    run.emit(TOOL_CALL_OUTPUT_EVENT, {"tool_call_id": "call-1", "text": "streamed"})
    run.emit(ASSISTANT_OUTPUT_EVENT, {"message": {"content": "Only on the timeline"}})
    run.emit(terminal_type, {"status": terminal_type.removeprefix("run_")})

    await _publish_run_events(event_bus, run, file_delivery=FileDelivery())

    lifecycle = [
        event["payload"] for event in event_bus.events if event["type"] != "resource_changed"
    ]
    if run.history_edit:
        replacement = lifecycle.pop(1)
        assert replacement["run_event_type"] == USER_MESSAGE_EVENT
        assert replacement["history"] == "replaced"
        assert "output" not in replacement
    # Process output deltas stream over SSE only.
    assert [payload["run_event_type"] for payload in lifecycle] == [
        RUN_STARTED_EVENT,
        terminal_type,
    ]
    assert all(payload.items() >= lifecycle_fields.items() for payload in lifecycle)
    assert lifecycle[0].get("schedule_id") == lifecycle[-1].get("schedule_id") == run.schedule_id
    assert "history" not in lifecycle[-1]
    assert [event["payload"] for event in event_bus.events[-2:]] == [
        {"kind": "debug_traces"},
        {
            "kind": "sessions",
            "scope": {
                "project_id": run_fields.get("project_id"),
                "agent_id": "agent-1",
                "session_id": "session-1",
                "run_id": "run-one",
            },
        },
    ]


def test_streaming_deltas_are_sse_only_and_subagent_lifecycle_reaches_websocket() -> None:
    """Deltas, including process output and stream restarts, stream over SSE only;
    subagent lifecycle events bridge to WebSocket as run output."""
    assert {
        TOOL_CALL_OUTPUT_EVENT,
        STREAM_ATTEMPT_RESTARTED_EVENT,
    } <= RUN_DELTA_EVENT_TYPES
    assert RUN_DELTA_EVENT_TYPES.isdisjoint(RUN_OUTPUT_EVENT_TYPES)
    assert RUN_DELTA_EVENT_TYPES.isdisjoint(SERVER_EVENT_TYPES)
    assert RUN_DELTA_EVENT_TYPES.isdisjoint(ALLOWED_SERVER_EVENT_TYPES)
    assert {SUBAGENT_SESSION_STARTED_EVENT, SUBAGENT_STATUS_CHANGED_EVENT} <= RUN_OUTPUT_EVENT_TYPES


@pytest.mark.asyncio
async def test_run_event_bridge_observes_publish_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailingEventBus:
        def publish(self, _event_type: str, _payload: dict[str, Any]) -> None:
            raise RuntimeError("publish failed")

    run = Run(run_id="run-one", agent_id="agent-1", session_id="session-1")
    run.emit(RUN_STARTED_EVENT, {"status": "running"})
    warnings: list[tuple[str, bool]] = []

    def record_warning(message: str, *args: Any, **kwargs: Any) -> None:
        warnings.append((message, kwargs.get("exc_info") is True))

    monkeypatch.setattr(event_bridge._LOGGER, "warning", record_warning)
    event_bridge._bridge_run_to_event_bus(
        SimpleNamespace(
            event_bus=FailingEventBus(),
            bridged_runs=WeakValueDictionary(),
            file_delivery=FileDelivery(),
        ),
        run,
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert len(warnings) == 1
    assert warnings[0][1] is True


@pytest.mark.asyncio
async def test_run_event_bridge_closes_its_subscription_when_projection_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Run(run_id="run-one", agent_id="agent-1", session_id="session-1")
    projecting = asyncio.Event()

    async def paused_projection(value: Any, **kwargs: Any) -> Any:
        projecting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(event_bridge, "remove_opaque_provider_metadata_async", paused_projection)
    bridge = asyncio.create_task(_publish_run_events(ServerEventBus(), run))
    try:
        # Subscribe before emitting: replayed events precede queue registration.
        await asyncio.sleep(0)
        run.emit(RUN_STARTED_EVENT, {"status": "running"})
        await projecting.wait()
        assert run.subscriber_count == 1
    finally:
        bridge.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bridge
    assert run.subscriber_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["replay", "live"])
@pytest.mark.parametrize("complete_during_projection", [False, True])
async def test_run_bridge_recovers_lag_during_projection(
    phase: str, complete_during_projection: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(
        run_id="run-one",
        agent_id="agent-one",
        session_id="session-one",
        subscriber_queue_limit=2,
        event_retention_limit=3,
    )
    event_bus = ServerEventBus()
    projecting = asyncio.Event()
    release_projection = asyncio.Event()
    resumed = asyncio.Event()

    async def paused_projection(value: Any, **kwargs: Any) -> Any:
        if value.get("status") == "running":
            projecting.set()
            await release_projection.wait()
        else:
            resumed.set()
        return value

    monkeypatch.setattr(event_bridge, "remove_opaque_provider_metadata_async", paused_projection)
    if phase == "replay":
        run.emit(RUN_STARTED_EVENT, {"status": "running"})
    bridge = asyncio.create_task(_publish_run_events(event_bus, run))
    try:
        if phase == "live":
            await asyncio.sleep(0)
            assert run.subscriber_count == 1
            run.emit(RUN_STARTED_EVENT, {"status": "running"})
        await asyncio.wait_for(projecting.wait(), timeout=1)
        # Discard deltas at live fan-out, even while the bridge is busy; a
        # historical reader instead resumes after those events leave retention.
        for index in range(4):
            run.emit(TOOL_CALL_OUTPUT_EVENT, {"text": str(index)})
        if phase == "live":
            assert run.subscriber_count == 1
        run.emit(MODEL_STEP_USAGE_EVENT, {"usage": {"output_tokens": 1}})
        if complete_during_projection:
            # Completion also compacts retained events before replay can catch up.
            run.mark_completed("done")
        release_projection.set()
        if not complete_during_projection:
            await asyncio.wait_for(resumed.wait(), timeout=1)
            run.mark_completed("done")
        await asyncio.wait_for(bridge, timeout=1)
    finally:
        if not bridge.done():
            bridge.cancel()
            with pytest.raises(asyncio.CancelledError):
                await bridge

    assert [event["type"] for event in event_bus.events] == [
        "run_started",
        "run_output",
        "run_completed",
        "resource_changed",
        "resource_changed",
    ]
    assert [event["payload"]["run_event_sequence"] for event in event_bus.events[:3]] == [
        1,
        6,
        7,
    ]
    assert [event["payload"]["kind"] for event in event_bus.events[-2:]] == [
        "debug_traces",
        "sessions",
    ]
    assert run.subscriber_count == 0


@pytest.mark.asyncio
async def test_run_event_bridge_deduplicates_active_and_retained_runs() -> None:
    state = SimpleNamespace(
        event_bus=ServerEventBus(),
        bridged_runs=WeakValueDictionary(),
        file_delivery=None,
        run_event_bridges={},
    )
    run = Run(run_id="long", agent_id="agent", session_id="one")
    run.emit(RUN_STARTED_EVENT)
    bridge_run_to_event_bus(state, run)
    await asyncio.sleep(0)
    bridge_run_to_event_bus(state, run)
    await asyncio.sleep(0)
    assert run.subscriber_count == 1

    run.mark_completed("done")
    address = SessionAddress(None, "agent", "one")
    await state.run_event_bridges[address][run.id][1]
    # A retry can also return a finished Run after its bridge has exited.
    bridge_run_to_event_bus(state, run)
    await asyncio.sleep(0)
    assert [event["type"] for event in state.event_bus.events] == [
        "run_started",
        "run_completed",
        "resource_changed",
        "resource_changed",
    ]
    # The bridge cannot keep a Run alive after its final owner lets it go.
    released = ref(run)
    del run
    gc.collect()
    assert released() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
async def test_session_activity_changes_follow_the_terminal_events_of_their_session(
    monkeypatch: pytest.MonkeyPatch,
    shutdown: bool,
) -> None:
    """An accessor that sees a Session go idle has already seen its Run end;
    changes of one Session keep their order, other Sessions do not wait."""
    state = SimpleNamespace(
        event_bus=ServerEventBus(),
        bridged_runs=WeakValueDictionary(),
        file_delivery=FileDelivery(),
        run_event_bridges={},
        session_activity_publications={},
    )
    projecting = asyncio.Event()
    release = asyncio.Event()

    async def paused_projection(value: Any, **kwargs: Any) -> Any:
        projecting.set()
        await release.wait()
        return value

    # The Run ends while its bridge still projects its start.
    monkeypatch.setattr(event_bridge, "remove_opaque_provider_metadata_async", paused_projection)
    run = Run(run_id="run-one", agent_id="agent-1", session_id="session-1", project_id="vbot")
    run.emit(RUN_STARTED_EVENT, {"status": "running"})
    bridge_run_to_event_bus(state, run)
    await asyncio.wait_for(projecting.wait(), timeout=1)
    run.mark_completed("done")

    address = SessionAddress("vbot", "agent-1", "session-1")
    started = datetime(2026, 10, 21, 9, 0, 0, 250_000, tzinfo=UTC)
    waiting = SessionActivityState(
        "waiting", started, WaitingFor(subagents=2, commands=1), work_span_id="span_a"
    )
    finished = FinishedWork(started, started + timedelta(seconds=90), 90_000, "span_a")
    publish_session_activity_changed(state, address, waiting)
    publish_session_activity_changed(state, address, IDLE, finished)
    excluded = SessionActivityState("working", started, contributes_to_agent_activity=False)
    publish_session_activity_changed(state, SessionAddress(None, "agent-2", "session-2"), excluded)
    publications = tuple(state.session_activity_publications[address])
    bridge = state.run_event_bridges[address][run.id][1]
    if shutdown:
        _unregister_session_activity_bridge(state)
    release.set()
    async with asyncio.timeout(1):
        await bridge
        await asyncio.gather(*publications, return_exceptions=True)
    assert not state.session_activity_publications
    expected = [
        SESSION_ACTIVITY_CHANGED_EVENT,
        "run_started",
        "run_completed",
        "resource_changed",
        "resource_changed",
    ]
    if not shutdown:
        expected.extend([SESSION_ACTIVITY_CHANGED_EVENT, SESSION_ACTIVITY_CHANGED_EVENT])
    assert [event["type"] for event in state.event_bus.events] == expected
    if shutdown:
        assert all(task.cancelled() for task in publications)
        return

    activity = [
        event["payload"]
        for event in state.event_bus.events
        if event["type"] == SESSION_ACTIVITY_CHANGED_EVENT
    ]
    assert activity == [
        {
            "project_id": None,
            "agent_id": "agent-2",
            "session_id": "session-2",
            "state": "working",
            "work_started_at": "2026-10-21T09:00:00.250000Z",
            "waiting_for": {"subagents": 0, "commands": 0, "results": 0},
            "contributes_to_agent_activity": False,
        },
        {
            "project_id": "vbot",
            "agent_id": "agent-1",
            "session_id": "session-1",
            "state": "waiting",
            "work_span_id": "span_a",
            "work_started_at": "2026-10-21T09:00:00.250000Z",
            "waiting_for": {"subagents": 2, "commands": 1, "results": 0},
        },
        {
            "project_id": "vbot",
            "agent_id": "agent-1",
            "session_id": "session-1",
            "state": "idle",
            "work_started_at": None,
            "waiting_for": {"subagents": 0, "commands": 0, "results": 0},
            "finished_work": {
                "work_span_id": "span_a",
                "started_at": "2026-10-21T09:00:00.250000Z",
                "finished_at": "2026-10-21T09:01:30.250000Z",
                "duration_ms": 90_000,
            },
        },
    ]

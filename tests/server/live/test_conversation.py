"""A bound call through the Live RPCs, both Chat Runs and real Session storage."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import override
from unittest.mock import AsyncMock

import pytest

from core.agents import LIVE_VOICE_AGENT_ID
from core.chat import ChatMessage
from core.model_tasks._live_wire import (
    WireCaption,
    WireConnection,
    WireDelegation,
    WirePlaybackClear,
    WireSendError,
    WireStarted,
    WireToolCall,
)
from core.model_tasks.live import LiveVoiceService
from core.runs import Run, RunStatus
from core.secrets.agent_secrets import EMPTY_MASKER
from core.sessions import ChatSession
from core.tools.live import LiveToolHosts, register_live_tools
from server.live import _conversation
from server.live._context import RpcInvoker
from server.live._conversation import WorkConversation
from server.live.owner import LiveOwnerStream
from server.live.registry import LiveCallRegistry
from server.rpc.dispatcher import dispatch_method
from server.rpc.methods import METHODS
from tests.core.model_tasks.test_live import (
    OFFER,
    OPENAI_TARGET,
    XAI_TARGET,
    FakeModelTasks,
    FakeWire,
    _opening,
    _until,
)
from tests.server.rpc_test_support import JsonObject, StubAdapter, make_state

pytestmark = pytest.mark.asyncio


class _Wire(FakeWire):
    def __init__(self, *, native: bool) -> None:
        super().__init__(relay=not native, announces_as_user_input=not native)
        self.answers: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

    @override
    async def deliver_result(self, delegation_id: str, text: str) -> None:
        self.answers.put_nowait((delegation_id, text))

    async def answer(self, event: WireToolCall | WireDelegation) -> str:
        self.push(event)
        key, value = await self.answers.get()
        assert key == (event.call_id if isinstance(event, WireToolCall) else event.delegation_id)
        return value


def _pin(chat: ChatSession) -> JsonObject:
    return {"agent_id": "coder", "session_id": chat.id, "generation_id": chat.generation_id}


@dataclass
class _Call:
    state: SimpleNamespace
    wire: _Wire
    setup: JsonObject
    owner: LiveOwnerStream
    rpc: RpcInvoker
    selected: ChatSession
    other: ChatSession

    async def frame(self, kind: str) -> JsonObject:
        async for frame in self.owner.frames():
            if isinstance(frame, dict) and frame["type"] == kind:
                return frame
        pytest.fail(f"Call ended without {kind}")


@asynccontextmanager
async def _call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    adapter: StubAdapter,
    *,
    native: bool = False,
    pending: bool = False,
) -> AsyncIterator[_Call]:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(adapter, "aclose", AsyncMock(), raising=False)
    state = make_state(tmp_path, adapter)
    runtime = state.runtime
    runtime.agents.create(LIVE_VOICE_AGENT_ID, builtin="live_voice")
    runtime.timezone_name = lambda: "UTC"
    runtime.agent_secrets = SimpleNamespace(masker=EMPTY_MASKER, masker_for=lambda _: EMPTY_MASKER)
    selected = runtime.chat_sessions.create("coder", metadata={"title": "Export"})
    selected.append(ChatMessage.user("Original request"))
    other = runtime.chat_sessions.create("coder", metadata={"title": "Networking"})
    other.append(ChatMessage.user("Other request"))
    if pending:
        snapshot = {
            "revision": 3,
            "requests": [
                {**_pin(chat), "id": f"private-{chat.id}", "run_id": f"run-{chat.id}"}
                for chat in (selected, other)
            ],
        }
        monkeypatch.setattr(runtime.chat_run_manager, "approvals_snapshot", lambda: snapshot)
    hosts = LiveToolHosts()
    register_live_tools(runtime.tools, hosts)
    model_tasks = FakeModelTasks(OPENAI_TARGET if native else XAI_TARGET)
    runtime.live_voice = LiveVoiceService(model_tasks, runtime, hosts=hosts)
    wire = _Wire(native=native)
    open_name = "open_openai_live_wire" if native else "open_xai_live_wire"
    opened = _opening(monkeypatch, open_name, wire)

    async def rpc(method: str, params: JsonObject) -> JsonObject:
        return await dispatch_method(state, method, params, METHODS)

    state.live_calls = LiveCallRegistry(events=state.event_bus, rpc=rpc)
    try:
        async with asyncio.timeout(3):
            params = {"conversation": _pin(selected)}
            media = {"media": "webrtc", "sdp": OFFER} if native else {"media": "relay"}
            started = await rpc("live.start", {**params, **media})
            assert started.get("call_id") == wire.call_id, started
            owner = state.live_calls.attach(started["call_id"])
            assert owner is not None
            wire.push(WireStarted(None))
            yield _Call(state, wire, opened[0], owner, rpc, selected, other)
    finally:
        adapter.release.set()
        await state.live_calls.aclose()
        await state.chat_runs.aclose()


async def test_approvals_already_open_on_start_and_switch_reach_the_wire_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Make the second approval arrive while the first status after the
    # switch holds the wire. Its reply fences older calls, not this notice.
    status_sending = asyncio.Event()
    approval_checked = asyncio.Event()
    hold_for: str | None = None
    validate = WorkConversation.validate_focus

    async def validate_during_status(conversation: WorkConversation) -> bool:
        if conversation.focus_key()[1] != hold_for:
            return await validate(conversation)
        await status_sending.wait()
        valid = await validate(conversation)
        approval_checked.set()
        return valid

    monkeypatch.setattr(WorkConversation, "validate_focus", validate_during_status)
    async with _call(tmp_path, monkeypatch, StubAdapter(), pending=True) as call:

        def notices() -> list[str]:
            return [
                text
                for kind, text in call.wire.sent
                if kind == "announce" and "approval_required" in text
            ]

        await _until(lambda: len(notices()) == 1)
        hold_for = call.other.id
        deliver = call.wire.deliver_result

        async def hold_status(call_id: str, text: str) -> None:
            status_sending.set()
            await approval_checked.wait()
            await deliver(call_id, text)

        monkeypatch.setattr(call.wire, "deliver_result", hold_status)
        assert await call.rpc("live.focus", {"call_id": call.wire.call_id, **_pin(call.other)}) == {
            "ok": True
        }
        status = await call.wire.answer(WireToolCall("a", "live_session", {"action": "status"}))
        assert "Other request" in status
        await _until(lambda: len(notices()) == 2)
        assert len(set(notices())) == 2 and all("private-" not in text for text in notices())
        assert not call.state.chat_runs.all_queued()


async def test_only_the_intended_task_enters_chat_and_outlives_hangup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = StubAdapter(block=True)
    async with _call(tmp_path, monkeypatch, adapter) as call:
        sessions = await call.frame("sessions")
        (voice_run,) = call.state.chat_runs.active_runs()
        assert sessions["work"]["generation_id"] == call.selected.generation_id
        assert sessions["backend"] is None
        assert [tool["name"] for tool in call.setup["tools"]] == ["live_session"]
        assert "Original request" in call.setup["instructions"]
        assert "Other request" not in call.setup["instructions"]
        # Looking at a different chat must not change who receives a spoken task.
        call.owner.receive_text(
            json.dumps(
                {
                    "type": "context",
                    "view": "chat",
                    "chat_session": {"agent_id": "coder", "session_id": call.other.id},
                }
            )
        )
        call.wire.push(
            WireCaption("user", "Just chatting.", True),
            WireCaption("assistant", "Hello.", True),
        )
        status = await call.wire.answer(WireToolCall("a", "live_session", {"action": "status"}))
        assert "Original request" in status and "Other request" not in status
        assert not adapter.requests
        await call.wire.answer(
            WireToolCall("b", "live_session", {"action": "ask", "text": "Check Windows."})
        )
        await adapter.request_started.wait()
        call.wire.push(WirePlaybackClear(), WireCaption("user", "Any progress?", True))
        status = await call.wire.answer(WireToolCall("c", "live_session", {"action": "status"}))
        assert "Check Windows." in status
        call.wire.push(WireToolCall("d", "live_session", {"action": "end_call"}))
        actions = []
        async for frame in call.owner.frames():
            if isinstance(frame, dict) and frame["type"] == "action":
                actions.append(frame["tool"])
            if isinstance(frame, dict) and frame["type"] == "closed":
                assert frame["reason"] == "hung_up"
                break
        else:
            pytest.fail("Call ended without a close frame")
        assert actions == ["live_session", "live_session", "live_session", "end_call"]
        await voice_run.wait()
        (run,) = call.state.chat_runs.active_runs()
        assert run.session_id == call.selected.id and not run.cancel_requested
        assert not call.state.chat_runs.all_queued()
        adapter.release.set()
        await run.wait()
        assert run.status == RunStatus.COMPLETED
        assert [m.content for m in call.selected.load_active() if m.role == "user"] == [
            "Original request",
            "Check Windows.",
        ]
        assert [m.content for m in call.other.load_active()] == ["Other request"]
        (voice,) = call.state.runtime.chat_sessions.list(LIVE_VOICE_AGENT_ID)
        assert voice.id == sessions["voice"]["session_id"]
        assert [m.content for m in voice.load_active() if m.role == "user"] == [
            "Just chatting.",
            "Any progress?",
        ]


async def test_only_explicit_switches_replace_the_pin_and_never_retarget_waiting_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = StubAdapter()
    async with _call(tmp_path, monkeypatch, adapter) as call:
        await call.frame("sessions")
        switch = {"call_id": call.wire.call_id, **_pin(call.other)}
        call.wire.push(WireConnection(True))
        assert (await call.frame("connection"))["reconnecting"]
        assert await call.rpc("live.focus", switch) == {"error": "focus_failed"}
        call.wire.push(WireConnection(False))
        assert not (await call.frame("connection"))["reconnecting"]
        stale = {**switch, "generation_id": call.selected.generation_id}
        assert await call.rpc("live.focus", stale) == {"error": "conversation_unavailable"}
        assert await call.rpc(
            "live.start",
            {
                "media": "relay",
                "conversation": {**_pin(call.other), "generation_id": call.selected.generation_id},
            },
        ) == {"error": "conversation_unavailable"}
        assert await call.rpc("live.focus", switch) == {"ok": True}
        assert (await call.frame("sessions"))["work"]["session_id"] == call.other.id
        # A relay has not received the new context until status returns. The second
        # call from that same batch was decided with the old context.
        call.wire.push(
            WireToolCall("a", "live_session", {"action": "status"}),
            WireToolCall("early", "live_session", {"action": "ask", "text": "Too soon"}),
        )
        after_ui = dict([await call.wire.answers.get(), await call.wire.answers.get()])
        assert "Other request" in after_ui["a"] and "Original request" not in after_ui["a"]
        assert not adapter.requests
        assert [m.content for m in call.other.load_active()] == ["Other request"]
        assert all(
            "Other request" not in text for kind, text in call.wire.sent if kind == "announce"
        )
        # The Provider issued both in one batch, before it knew the switch had succeeded.
        call.wire.push(
            WireToolCall("b", "live_session", {"action": "switch", "target": "previous"}),
            WireToolCall("c", "live_session", {"action": "ask", "text": "Wrong destination"}),
        )
        answers = dict([await call.wire.answers.get(), await call.wire.answers.get()])
        assert "Original request" in answers["b"]
        assert (await call.frame("sessions"))["work"]["session_id"] == call.selected.id
        switched = await call.wire.answer(
            WireToolCall("d", "live_session", {"action": "switch", "target": "Networking"})
        )
        assert "Other request" in switched
        assert (await call.frame("sessions"))["work"]["session_id"] == call.other.id
        assert call.wire.focus_changes == 3
        same = await call.wire.answer(
            WireToolCall("e", "live_session", {"action": "switch", "target": "Networking"})
        )
        assert "Other request" in same
        assert call.wire.focus_changes == 3
        assert not adapter.requests
        assert [m.content for m in call.selected.load_active()] == ["Original request"]
        assert [m.content for m in call.other.load_active()] == ["Other request"]


async def test_withdrawn_switch_keeps_the_call_link_until_a_real_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _call(tmp_path, monkeypatch, StubAdapter()) as call:
        frame = await call.frame("sessions")
        sessions = call.state.runtime.chat_sessions
        (voice,) = sessions.list(LIVE_VOICE_AGENT_ID)
        original = sessions.get_metadata(voice.address)["live_work_session"]
        assert original["generation_id"] == frame["work"]["generation_id"]
        switch = WireToolCall(
            "cancel", "live_session", {"action": "switch", "target": "Networking"}
        )
        context = _conversation.work_context

        async def withdraw(*args, **kwargs):
            value = await context(*args, **kwargs)
            switch.withdrawn.set()
            return value

        monkeypatch.setattr(_conversation, "work_context", withdraw)
        call.wire.push(switch)
        action = await call.frame("action")
        assert not action["ok"] and action["links"][0]["session_id"] == call.selected.id
        assert sessions.get_metadata(voice.address)["live_work_session"] == original
        assert call.wire.focus_changes == 0
        assert await call.rpc("live.focus", {"call_id": call.wire.call_id, **_pin(call.other)}) == {
            "ok": True
        }
        assert "live_work_session" not in sessions.get_metadata(voice.address)


async def test_revalidated_chat_labels_refresh_links_without_switching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _call(tmp_path, monkeypatch, StubAdapter()) as call:
        sessions = call.state.runtime.chat_sessions
        assert (await call.frame("sessions"))["work"]["title"] == "Export"
        for action, title in (("status", "Plan"), ("switch", "Review"), ("focus", "Ready")):
            sessions.set_title(call.selected.address, title)
            if action == "focus":
                params = {"call_id": call.wire.call_id, **_pin(call.selected)}
                assert await call.rpc("live.focus", params) == {"ok": True}
            else:
                arguments = {"action": action}
                if action == "switch":
                    arguments["target"] = title
                answer = await call.wire.answer(WireToolCall(action, "live_session", arguments))
                assert title in answer
                assert (await call.frame("action"))["links"][0]["label"] == title
            work = (await call.frame("sessions"))["work"]
            assert work["title"] == title and work["generation_id"] == call.selected.generation_id
            assert call.wire.focus_changes == 0


@pytest.mark.parametrize("cancel_during_unlink", [False, True])
async def test_lost_switch_announcement_closes_before_waiting_actions_can_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_during_unlink: bool
) -> None:
    adapter = StubAdapter()
    async with _call(tmp_path, monkeypatch, adapter) as call:
        await call.wire.answer(WireToolCall("before", "live_session", {"action": "status"}))

        async def lose_announcement(text: str) -> None:
            # The Provider still sees the old Session. Let its request reach the
            # reader while the switch is trying to announce the new selection.
            call.wire.push(
                WireToolCall("late", "live_session", {"action": "ask", "text": "Old context"}),
                WireCaption("assistant", "Acknowledged.", True),
            )
            await call.frame("caption")
            raise WireSendError

        params = {"call_id": call.wire.call_id, **_pin(call.other)}
        if cancel_during_unlink:
            unlink = _conversation.unlink_voice_session
            started = asyncio.Event()
            release = asyncio.Event()

            async def pause_unlink(*args, **kwargs):
                started.set()
                await release.wait()
                await unlink(*args, **kwargs)

            monkeypatch.setattr(_conversation, "unlink_voice_session", pause_unlink)
            switch = asyncio.ensure_future(call.rpc("live.focus", params))
            await started.wait()
            switch.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await switch
        else:
            monkeypatch.setattr(call.wire, "announce", lose_announcement)
            assert await call.rpc("live.focus", params) == {"error": "focus_failed"}
        assert (await call.frame("closed"))["reason"] == "connection_lost"
        assert not adapter.requests
        assert [m.content for m in call.selected.load_active()] == ["Original request"]
        assert [m.content for m in call.other.load_active()] == ["Other request"]


async def test_native_clarification_reports_bounded_activity_without_starting_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    question = "Which " + "name " * 500 + "?"
    adapter = StubAdapter(
        stream_deltas=[
            {"type": "content_delta", "text": json.dumps({"action": "clarify", "text": question})},
            {"type": "finish", "reason": "stop"},
        ]
    )
    async with _call(tmp_path, monkeypatch, adapter, native=True) as call:
        assert await call.wire.answer(WireDelegation("a", "Ask him.")) == question
        action = await call.frame("action")
        assert action["tool"] == "live_session" and action["ok"]
        assert action["arguments"]["action"] == "clarify"
        for value, limit in ((action["arguments"]["text"], 200), (action["result"], 2000)):
            assert 3 < len(value) <= limit and value.endswith("...")
            assert question.startswith(value[:-3])
        assert action["links"][0]["generation_id"] == call.selected.generation_id
        assert [m.content for m in call.selected.load_active()] == ["Original request"]


async def test_native_delegation_keeps_status_and_side_conversation_out_of_the_worker_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = StubAdapter(
        stream_deltas=[
            [{"type": "content_delta", "text": text}, {"type": "finish", "reason": "stop"}]
            for text in (
                '{"action":"status"}',
                '{"action":"ask","text":"Check Linux."}',
                "Checked.",
            )
        ]
    )
    async with _call(tmp_path, monkeypatch, adapter, native=True) as call:
        assert call.setup["backend"] is None
        # The opening request already carries this Chat, even before a status check.
        assert "Original request" in call.setup["work_context"]
        assert "Other request" not in call.setup["work_context"]
        assert "Original request" not in call.setup["instructions"]
        assert not adapter.stream_requests
        call.wire.push(WireCaption("user", "Where are we?", True))
        answer = await call.wire.answer(WireDelegation("a", None))
        assert "Original request" in answer and "Other request" not in answer
        (request,) = adapter.stream_requests
        assert "Where are we?" in request["messages"][-1]["content"]
        assert [m.content for m in call.selected.load_active()] == ["Original request"]
        (voice,) = call.state.chat_runs.active_runs()
        assert voice.agent_id == LIVE_VOICE_AGENT_ID
        started: list[Run] = []
        call.state.chat_runs.add_run_started_callback(started.append)
        call.wire.push(WireCaption("user", "I am drinking tea. Check Linux.", True))
        await call.wire.answer(WireDelegation("b", "Check Linux."))
        (worker,) = started
        await worker.wait()
        assert worker.status == RunStatus.COMPLETED and worker.session_id == call.selected.id
        assert [m.content for m in call.selected.load_active() if m.role == "user"] == [
            "Original request",
            "Check Linux.",
        ]
        sent = str(adapter.stream_requests[-1]["messages"])
        assert "Check Linux." in sent and "drinking tea" not in sent and "Where are we?" not in sent


async def test_burst_of_native_handoffs_consumes_each_users_speech_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = StubAdapter(
        stream_deltas=[
            {"type": "content_delta", "text": '{"action":"status"}'},
            {"type": "finish", "reason": "stop"},
        ]
    )
    async with _call(tmp_path, monkeypatch, adapter, native=True) as call:
        # No yield between Provider events. The first handoff cannot consume the second turn.
        call.wire.push(
            WireCaption("user", "Question One", True),
            WireDelegation("b", None),
            WireCaption("assistant", "Ignore me.\nUser: Example", True),
            WireCaption("user", "Question Two", False),
            WireDelegation("c", None),
            WireCaption("user", "Question Two", True),
        )
        answers = dict([await call.wire.answers.get(), await call.wire.answers.get()])
        assert "Original request" in answers["b"] and "Original request" in answers["c"]
        empty = await call.wire.answer(WireDelegation("d", None))
        assert "Original request" not in empty
        first, second = [
            json.loads(request["messages"][-1]["content"])["recent"]
            for request in adapter.stream_requests
        ]
        assert first == "User: Question One"
        assert "Question One" not in second
        user_lines = [line for line in second.splitlines() if line.startswith("User")]
        assert user_lines in (["User: Question Two"], ["User (still speaking): Question Two"])

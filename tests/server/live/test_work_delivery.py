"""The call owns the voice conversation. Ordinary Chat owns accepted work."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.model_tasks._live_wire import LIVE_TOOL_WITHDRAWAL
from core.runs import RunStatus
from core.secrets.agent_secrets import EMPTY_MASKER
from server.live._context import RpcInvoker
from server.live._conversation import WorkConversation
from server.live._work_delivery import WorkDeliveryError, active_work_id, stop_work, submit_work
from server.live._work_target import resolve_work_target
from server.rpc.dispatcher import dispatch_method
from server.rpc.errors import RPC_ERROR_DOMAIN, RpcError
from server.rpc.methods import METHODS
from tests.server.rpc_test_support import (
    JsonObject,
    StubAdapter,
    StubAgent,
    StubProject,
    make_state,
)

pytestmark = pytest.mark.asyncio


def _rpc(state: SimpleNamespace) -> RpcInvoker:
    async def dispatch(method: str, params: JsonObject) -> JsonObject:
        return await dispatch_method(state, method, params, METHODS)

    return dispatch


async def test_only_explicitly_deferred_voice_messages_wait_for_a_later_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter(block=True)
    state = make_state(tmp_path, adapter)
    runtime, rpc = state.runtime, _rpc(state)
    target = await resolve_work_target(state, agent_id="coder")
    call = WorkConversation(state, rpc, target, active=lambda: True, report=lambda _: None)

    async def send(action: str, text: str) -> None:
        result = await call.handle(
            {"action": action, "text": text},
            request=None,
            recent="",
            expected_run_id=call.active_run_id(),
            masker=EMPTY_MASKER,
        )
        assert result and result["ok"]

    try:
        await send("ask", "/new")
        await adapter.request_started.wait()
        (run,) = state.chat_runs.active_runs()
        await send("queue", "Another task")
        await send("ask", "Include the tests")
        await send("steer", "Use Linux")
        later, followup, correction = state.chat_runs.list_queued(
            "coder", target.session_id, project_id=None
        )
        assert not later.steering and followup.steering and correction.steering
        receipts = await runtime.chat_sessions.queued_accessor_inputs_async()
        assert [record.payload["steering"] for record in receipts] == [False, True, True]
        assert runtime.agents.get("coder").current_session_id == ""
        adapter.release.set()
        await run.wait()
        assert (await followup.future) is run
        assert (await correction.future) is run
        successor = await later.future
        await successor.wait()
        history = runtime.chat_sessions.get(target.address).load_active()
        assert [(m.content, m.input_origin, m.run_id) for m in history if m.role == "user"] == [
            ("/new", "live_voice", run.id),
            ("Include the tests", "live_voice", run.id),
            ("Use Linux", "live_voice", run.id),
            ("Another task", "live_voice", successor.id),
        ]
    finally:
        adapter.release.set()
        await state.chat_runs.aclose()


async def test_stop_addresses_only_the_pinned_project_run_and_retains_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter(block=True)
    state = make_state(tmp_path, adapter)
    runtime, rpc = state.runtime, _rpc(state)
    runtime.projects.add(StubProject("demo", "Demo", str(tmp_path)))
    runtime.agent_resolver.register_project_agent("demo", StubAgent("coder"))
    # The stub registers a Team directly, with no repository for a settings snapshot.
    monkeypatch.setattr(runtime.agent_resolver, "capture_session_settings", lambda *_: None)
    monkeypatch.setattr(runtime.skills, "for_project_team", lambda: runtime.skills, raising=False)
    other = runtime.chat_sessions.create("coder", "shared")
    project = runtime.chat_sessions.create("coder", "shared", "demo")
    target = await resolve_work_target(state, agent_id="coder@demo", session_id=project.id)
    idle = active_work_id(runtime, target)
    assert idle is None
    try:
        await submit_work(runtime, target, "First", steer=False, rpc=rpc)
        await adapter.request_started.wait()
        (run,) = state.chat_runs.active_runs()
        assert run.project_id == "demo"
        expected = active_work_id(runtime, target)
        assert expected == run.id
        stale = replace(target, generation_id=other.generation_id)
        assert active_work_id(runtime, stale) is None
        with pytest.raises(WorkDeliveryError) as rejected:
            await stop_work(runtime, stale, rpc=rpc, expected_run_id=expected)
        assert rejected.value.code == "work_unavailable" and not run.cancel_requested
        await submit_work(runtime, target, "Later", steer=False, rpc=rpc)
        (queued,) = state.chat_runs.list_queued("coder", project.id, project_id="demo")
        await stop_work(runtime, target, rpc=rpc, expected_run_id=expected)
        assert run.status == RunStatus.CANCELLED
        successor = await queued.future
        assert active_work_id(runtime, target) == successor.id

        async def unexpected_cancel(method: str, params: JsonObject) -> JsonObject:
            pytest.fail("A delayed stop must not dispatch cancellation to a later Run.")

        # Both requests predate the successor. One even predates the original Run.
        for earlier in (idle, expected):
            await stop_work(runtime, target, rpc=unexpected_cancel, expected_run_id=earlier)
        assert not successor.cancel_requested
        adapter.release.set()
        await successor.wait()
        assert [m.content for m in project.load_active() if m.role == "user"] == ["First", "Later"]
        assert not other.load_active()
    finally:
        adapter.release.set()
        await state.chat_runs.aclose()


async def test_withdrawal_during_dispatch_prevents_acceptance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    state = make_state(tmp_path, StubAdapter())
    target = await resolve_work_target(state, agent_id="coder")
    withdrawn = asyncio.Event()

    async def withdraw(method: str, params: JsonObject) -> JsonObject:
        withdrawn.set()
        return await _rpc(state)(method, params)

    token = LIVE_TOOL_WITHDRAWAL.set(withdrawn)
    try:
        with pytest.raises(WorkDeliveryError) as error:
            await submit_work(state.runtime, target, "Revoked", steer=True, rpc=withdraw)
        assert error.value.code == "tool_stopped"
        assert not state.chat_runs.active_runs()
        assert not state.runtime.chat_sessions.get(target.address).load_active()
        assert not await state.runtime.chat_sessions.queued_accessor_inputs_async()
    finally:
        LIVE_TOOL_WITHDRAWAL.reset(token)
        await state.chat_runs.aclose()


async def test_replaced_chat_never_receives_a_correction_after_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    state = make_state(tmp_path, StubAdapter())
    target = await resolve_work_target(state, agent_id="coder")
    sessions = state.runtime.chat_sessions

    async def replace_chat(method: str, params: JsonObject) -> JsonObject:
        sessions.delete(target.address)
        sessions.create("coder", target.session_id)
        return await _rpc(state)(method, params)

    try:
        with pytest.raises(WorkDeliveryError) as error:
            await submit_work(state.runtime, target, "Old work", steer=True, rpc=replace_chat)
        assert error.value.code == "work_rejected"
        chat = sessions.get(target.address)
        assert chat.generation_id != target.generation_id
        assert not chat.load_active()
        assert not state.chat_runs.active_runs()
    finally:
        await state.chat_runs.aclose()


async def test_lost_receipt_neither_cancels_nor_repeats_accepted_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter(block=True)
    state = make_state(tmp_path, adapter)
    target = await resolve_work_target(state, agent_id="coder")

    async def lose_receipt(method: str, params: JsonObject) -> JsonObject:
        await _rpc(state)(method, params)
        raise RpcError(RPC_ERROR_DOMAIN, "private details")

    try:
        with pytest.raises(WorkDeliveryError) as error:
            await submit_work(state.runtime, target, "Continue", steer=False, rpc=lose_receipt)
        assert error.value.code == "delivery_unknown"
        assert "private details" not in error.value.message
        (run,) = state.chat_runs.active_runs()
        adapter.release.set()
        await run.wait()
        assert not state.chat_runs.all_queued()
        history = state.runtime.chat_sessions.get(target.address).load_active()
        assert [m.content for m in history if m.role == "user"] == ["Continue"]
    finally:
        adapter.release.set()
        await state.chat_runs.aclose()

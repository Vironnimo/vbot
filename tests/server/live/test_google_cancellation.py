"""Google withdrawal before the Live call or operator can start an action."""

from __future__ import annotations

import asyncio
from typing import Any, override

import pytest

from core.model_tasks._live_call import MAX_CONCURRENT_DELEGATIONS
from core.model_tasks._live_google_session import GoogleSession
from server.live._tools import LiveToolExecutor
from tests.core.model_tasks.test_live import FakeHost, FakeWire, _call, _until
from tests.server.live.tools_test_support import CALL_START, FakeApp


@pytest.mark.asyncio
async def test_withdrawal_skips_waiting_actions_and_settles_already_admitted_work() -> None:
    release = asyncio.Event()
    opened: list[str] = []

    async def ui(action: str, args: dict[str, Any]) -> dict[str, Any]:
        assert action == "open"
        await release.wait()
        opened.append(args["view"])
        return {"applied": True}

    operator = LiveToolExecutor(
        rpc=FakeApp(),
        ui=ui,
        app_context=lambda: None,
        is_active=lambda: True,
        started_at=CALL_START,
        end_call=lambda: None,
    )

    class Host(FakeHost):
        @override
        async def run_live_tool(self, name: str, arguments: Any) -> dict[str, Any]:
            return await operator.run(name, arguments)

    session = GoogleSession(model_id="gemini-3.8-live", instructions="", voice=None, tools=[])
    wire = FakeWire(relay=True)
    call, voice = _call(wire, Host())
    try:
        wire.push(*session.start())
        # The first action owns the operator lock. Others fill the call slots.
        views = [
            "chat",
            "logs",
            *(["agents"] * (MAX_CONCURRENT_DELEGATIONS - 2)),
            "calendar",
            "settings",
        ]
        functions = [
            {"id": str(i), "name": "open", "args": {"view": view}} for i, view in enumerate(views)
        ]
        wire.push(*session.receive({"toolCall": {"functionCalls": functions}}).events)
        await _until(lambda: len(voice.calls) == MAX_CONCURRENT_DELEGATIONS)
        # Withdraw the admitted action, one waiting on the operator and one on a slot.
        cancelled = ["0", "1", str(MAX_CONCURRENT_DELEGATIONS)]
        wire.push(*session.receive({"toolCallCancellation": {"ids": cancelled}}).events)
        release.set()
        await _until(lambda: str(len(views) - 1) in wire.results())
        assert opened == [view for view in views if view not in {"logs", "calendar"}]
        assert str(MAX_CONCURRENT_DELEGATIONS) not in {id_ for id_, _, _ in voice.calls}
        assert set(wire.results()) == {item["id"] for item in functions} - set(cancelled)
    finally:
        release.set()
        await call.close()

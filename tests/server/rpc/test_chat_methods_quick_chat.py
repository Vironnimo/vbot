"""Quick Chat captures keep per-image source data through ordinary Chat admission."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from core.sessions import SessionAddress
from server.access import bound_principal
from server.access._principal import HOST
from tests.server.rpc.chat_methods_test_support import _RecordingLoop, call, chat_state
from tests.server.rpc_test_support import StubAdapter, make_state


def _capture(name: str) -> dict[str, Any]:
    return {
        "type": "media",
        "attachment_id": f"att_{name}",
        "filename": "screenshot.png",
        "media_type": "image/png",
        "quick_chat": {
            "computer": "workstation",
            "app": "Editor",
            "title": f"{name} - Editor",
            "process": "editor.exe",
            "captured_at": "2026-12-17T08:30:45.123456Z",
            "computer_id": "pc_123",
            "receipt": f"proof_{name}",
        },
    }


@pytest.mark.asyncio
async def test_window_metadata_follows_each_capture_through_submission_retry_and_steer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    adapter = StubAdapter(block=True)
    state = make_state(tmp_path, adapter)
    first, second = _capture("first"), _capture("second")
    sessions = state.runtime.chat_sessions
    try:
        with bound_principal(HOST):
            started = await call(
                state,
                "chat.stream",
                agent_id="coder",
                new_session={"ephemeral": True},
                content=[first],
            )
            run = state.chat_runs.get(started["result"]["run_id"])
            await asyncio.wait_for(adapter.request_started.wait(), 3)
            address = {"agent_id": "coder", "session_id": run.session_id}
            request = dict(address, content=[second], input_id="quick-chat-retry")
            queued = await call(state, "chat.stream", **request)
            retry = await call(state, "chat.stream", **request)
            item = queued["result"]["item"]
            assert item["id"] == retry["result"]["item"]["id"]
            assert item["editable"] is False
            assert "proof_" not in str(item)
            queued_record = await sessions.lookup_accessor_input_async("quick-chat-retry")
            assert queued_record.payload["message"]["content"] == [second]
            selected = await call(state, "chat.queue_steer", **address, item_id=item["id"])
            assert selected["result"]["item"]["steering"]
            adapter.release.set()
            await run.wait()
            history = await call(state, "chat.history", **address)
            timeline = await call(state, "chat.timeline", **address)

        records = sessions.get(SessionAddress(None, "coder", run.session_id)).load()
        user_blocks = [m.to_dict()["content"][0] for m in records if m.role == "user"]
        assert user_blocks == [dict(first, image_reference=1), dict(second, image_reference=2)]
        for projection in (history["result"], timeline["result"], adapter.requests[-1]["messages"]):
            assert "first - Editor" in str(projection)
            assert "second - Editor" in str(projection)
            assert "proof_" not in str(projection)
    finally:
        adapter.release.set()
        await state.chat_runs.aclose()
        sessions.close()


@pytest.mark.asyncio
async def test_quick_chat_metadata_is_bounded_operator_input_without_tool_fields() -> None:
    loop = _RecordingLoop()
    state = chat_state(loop)
    block = _capture("one")
    params = {"agent_id": "coder", "new_session": {}}
    with bound_principal(HOST, agent_cli=True):
        response = await call(state, "chat.stream", **params, content=[block])
        assert response["error"]["code"] == "access_denied"
    with bound_principal(HOST):
        for content in (
            [dict(block, media_type="audio/ogg")],
            [dict(block, preserve_pixels=True, screenshot_id="shot_a")],
            [block] * 9,
            *[
                [dict(block, quick_chat={**block["quick_chat"], **extra})]
                for extra in (
                    {"title": "a" * 1025},
                    {"computer_id": "workstation"},
                    {"captured_at": "not a timestamp"},
                    {"receipt": "b" * 4097},
                    {"window_id": "win_a"},
                )
            ],
        ):
            response = await call(state, "chat.stream", **params, content=content)
            assert response["error"]["code"] == "invalid_request"
    assert not loop.submission_calls

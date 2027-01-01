"""Chat Run phases are measured on the Session's performance track."""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, override

import pytest
import pytest_asyncio

from core.debug import DebugContext
from core.performance import PerformanceService, _slow_requests
from core.performance.performance import reset_for_tests
from core.providers.errors import ProviderRateLimitError
from core.tools import ToolRegistry, tool_success
from core.utils.retry import request_payload_dispatched
from tests.core.chat.chat_loop_support import (
    StubAdapter,
    StubAgent,
    StubRuntime,
    build_chat_loop,
)

SESSION_TRACK = "coder/session-one"


@pytest_asyncio.fixture
async def performance(tmp_path: Path) -> AsyncIterator[PerformanceService]:
    reset_for_tests()
    service = PerformanceService(tmp_path / "performance")
    yield service
    await service.aclose()
    reset_for_tests()


def _spans_by_track(result: dict[str, Any]) -> dict[str, Counter[str]]:
    events = json.loads(Path(result["trace_path"]).read_text("utf-8"))["traceEvents"]
    tracks = {e["pid"]: e["args"]["name"] for e in events if e["name"] == "process_name"}
    spans: dict[str, Counter[str]] = {}
    for event in events:
        if event["ph"] == "X":
            spans.setdefault(tracks[event["pid"]], Counter())[event["name"]] += 1
    return spans


def _registry() -> ToolRegistry:
    tools = ToolRegistry()
    tools.register(
        "probe",
        "Return a fixed value.",
        {"type": "object"},
        lambda _context, _arguments: tool_success({"value": 1}),
    )
    return tools


@pytest.mark.asyncio
async def test_run_phases_are_measured_on_the_session_track(
    tmp_path: Path, performance: PerformanceService
) -> None:
    agent = StubAgent(id="coder", model="openai/gpt-5.2", allowed_tools=["probe"])
    adapter = StubAdapter(
        [],
        stream_responses=[
            [
                {"type": "heartbeat"},
                {"type": "tool_call_delta", "id": "call_1", "name_delta": "probe"},
                {"type": "tool_call_delta", "id": "call_1", "arguments_delta": "{}"},
                {"type": "tool_call_delta", "id": "call_2", "name_delta": "invented_tool"},
                {"type": "tool_call_delta", "id": "call_2", "arguments_delta": "{}"},
                {"type": "finish", "reason": "tool_calls"},
            ],
            [
                {"type": "content_delta", "text": "done"},
                {"type": "finish", "reason": "stop"},
            ],
        ],
    )
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter, tools=_registry())

    performance.start()
    performance.start_recording()
    await build_chat_loop(runtime).send("coder", "measure me", session_id="session-one")
    result = await performance.stop_recording()
    await performance.aclose()

    spans = _spans_by_track(result)[SESSION_TRACK]
    assert spans["run"] == 1
    assert spans["request build"] == 2
    assert spans["provider response"] == 2
    assert spans["first token"] == 2
    assert spans["persist assistant"] == 2
    assert spans["tool round"] == 1
    assert spans["persist tool results"] == 1
    assert spans["probe"] == 1
    metrics = result["summary"]["metrics"]
    for metric in (
        "chat.run",
        "chat.request_build",
        "provider.response",
        "provider.first_token",
        "chat.persist",
        "chat.tool_round",
        "tool.probe",
    ):
        assert metric in metrics, metric
    (history_file,) = (tmp_path / "performance" / "history").glob("*.jsonl")
    sources = json.loads(history_file.read_text("utf-8"))["sources"]
    for metric in ("provider.response", "provider.first_token"):
        assert {name: row["count"] for name, row in sources[metric].items()} == {
            "openai/gpt-5.2": 2
        }
    # A Tool name the Model invented never becomes a metric.
    assert not any(name.startswith("tool.invented") for name in metrics)


class DispatchingAdapter(StubAdapter):
    """Reports each request like the HTTP transport, 10 ms per transport phase."""

    def __init__(self, stream_responses: list[Any]) -> None:
        super().__init__([], stream_responses=stream_responses)
        self.kept: list[DebugContext] = []

    @override
    async def stream(self, messages: list[Any], *, model_id: str, **kwargs: Any) -> Any:
        observe = request_payload_dispatched(
            transport="http", encoding="identity", json_bytes=9, payload_bytes=9
        )
        assert observe is not None
        now = time.perf_counter()
        observe("http_upload", now, now + 0.01)
        observe("http_wait_headers", now + 0.01, now + 0.02)
        time.sleep(0.03)  # The phases above are over when the first output arrives.
        async for delta in super().stream(messages, model_id=model_id, **kwargs):
            yield delta

    @override
    def keep_slow_debug_traces(self, ctx: DebugContext, waited_ms: int) -> list[str]:
        self.kept.append(ctx)
        return ["trace-one"]


@pytest.mark.asyncio
async def test_a_slow_first_output_is_kept_with_its_phases_and_debug_traces(
    tmp_path: Path,
    performance: PerformanceService,
    monkeypatch: pytest.MonkeyPatch,
    recovery_waits: list[float],
) -> None:
    monkeypatch.setattr(_slow_requests, "MIN_SLOW_MS", 0.0)
    usage = {"input_tokens": 50, "output_tokens": 5, "cache_read_tokens": 40}
    adapter = DispatchingAdapter(
        [
            ProviderRateLimitError("busy"),
            [
                {"type": "content_delta", "text": "private answer"},
                {"type": "usage", **usage},
                {"type": "finish", "reason": "stop"},
            ],
        ]
    )
    agent = StubAgent(id="coder", model="openai/gpt-5.2")
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter)

    performance.start()
    await build_chat_loop(runtime).send("coder", "private question", session_id="session-one")
    await performance.aclose()

    (history_file,) = (tmp_path / "performance" / "history").glob("*.jsonl")
    (slow,) = json.loads(history_file.read_text("utf-8"))["slow_requests"]
    assert (slow["model"], slow["session"], slow["iteration"]) == (
        "openai/gpt-5.2",
        SESSION_TRACK,
        1,
    )
    assert (slow["answered"], slow["attempts"], slow["trace_ids"]) == (True, 2, ["trace-one"])
    assert (slow["transport"], slow["input_tokens"]) == ("http", 50)
    phases = [slow[name] for name in ("prepare_ms", "retry_ms", "send_ms", "reply_ms", "output_ms")]
    assert sum(phases) == pytest.approx(slow["waited_ms"], abs=1)
    # The failed attempt belongs to the retries; the last one is split by its transport.
    assert phases[1] >= 30 and phases[2] >= 10
    assert phases[3] == pytest.approx(10, abs=0.2)
    assert [context.run_id for context in adapter.kept] == [slow["run_id"]]
    assert "private" not in json.dumps(slow)

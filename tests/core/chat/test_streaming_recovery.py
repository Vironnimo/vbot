"""Stream stall guards, recovery decisions and local-provider detection."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from core.chat import streaming as streaming_module
from core.chat.streaming import (
    StreamingChunkTimeoutError,
    StreamingProgressTimeoutError,
    StreamRecoveryAction,
    decide_stream_recovery,
    iter_with_chunk_timeout,
)
from core.providers.adapter import is_local_provider_base_url
from core.providers.errors import (
    NetworkError,
    ProviderRateLimitError,
    ProviderStreamingUnsupportedError,
)
from core.utils.errors import ProviderError

JsonObject = dict[str, Any]

_CHUNKS: list[JsonObject] = [
    {"type": "heartbeat"},
    {"type": "content_delta", "text": "still working"},
    {"type": "finish", "reason": "stop"},
]


def _fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    clock = [0.0]
    monkeypatch.setattr(streaming_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    return clock


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("timeout_seconds", "progress_timeout_seconds"),
    [(1.0, 1.0), (None, None)],
    ids=["guarded", "guards-disabled"],
)
async def test_iter_with_chunk_timeout_passes_every_chunk_through(
    timeout_seconds: float | None,
    progress_timeout_seconds: float | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _fake_clock(monkeypatch)

    async def source() -> AsyncIterator[JsonObject]:
        for chunk in _CHUNKS:
            yield chunk

    chunks = []
    async for chunk in iter_with_chunk_timeout(
        source(), timeout_seconds=timeout_seconds, progress_timeout_seconds=progress_timeout_seconds
    ):
        chunks.append(chunk)
        clock[0] += 10.0  # Slow consumer processing between reads is outside the stall windows.

    assert chunks == _CHUNKS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deadline", "delay", "backoff_wait"),
    [(None, 60.0, 61.0), (8.0, 60.0, 8.0), (None, None, 1.0), (None, float("inf"), 1.0)],
)
async def test_provider_retry_extends_the_stall_windows_only_during_backoff(
    monkeypatch: pytest.MonkeyPatch,
    deadline: float | None,
    delay: float | None,
    backoff_wait: float,
) -> None:
    _fake_clock(monkeypatch)
    waits = []

    async def read(_timer: Any, source: AsyncIterator[JsonObject], timeout: float) -> JsonObject:
        waits.append(timeout)
        return await anext(source)

    monkeypatch.setattr(streaming_module._StreamReadTimer, "read", read)

    async def source() -> AsyncIterator[JsonObject]:
        yield {"type": "provider_retry", "delay_seconds": delay}
        yield {"type": "content_delta", "text": "recovered"}

    received = [
        chunk
        async for chunk in iter_with_chunk_timeout(
            source(), timeout_seconds=1.0, progress_timeout_seconds=2.0, deadline=deadline
        )
    ]

    assert [chunk["type"] for chunk in received] == ["provider_retry", "content_delta"]
    assert ("delay_seconds" in received[0]) == (backoff_wait > 1.0)
    assert waits == [1.0, backoff_wait, 1.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "close_error", [None, ProviderError("cleanup broke", retryable=False), asyncio.CancelledError()]
)
async def test_iter_with_chunk_timeout_fails_on_stalled_delta_and_closes_the_source(
    close_error: BaseException | None,
) -> None:
    closed = False

    async def source() -> AsyncGenerator[JsonObject]:
        nonlocal closed
        try:
            yield {"type": "content_delta", "text": "first"}
            await asyncio.Event().wait()
        finally:
            closed = True

    class ClosingSource:
        def __init__(self) -> None:
            self.source = source()

        def __aiter__(self) -> ClosingSource:
            return self

        async def __anext__(self) -> JsonObject:
            return await anext(self.source)

        async def aclose(self) -> None:
            await self.source.aclose()
            if close_error is not None:
                raise close_error

    iterator = iter_with_chunk_timeout(ClosingSource(), timeout_seconds=0.01)

    assert await anext(iterator) == {"type": "content_delta", "text": "first"}
    # An idle reader can outlive its transport timer. The next read may even
    # belong to a different task; only that read can be interrupted.
    await asyncio.sleep(0.02)
    with pytest.raises(StreamingChunkTimeoutError):
        await asyncio.ensure_future(anext(iterator))
    assert closed is True


@pytest.mark.asyncio
async def test_model_deltas_including_tool_call_fragments_reset_the_progress_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _fake_clock(monkeypatch)
    chunks: list[JsonObject] = [
        {"type": "heartbeat"},
        {"type": "model_progress"},
        {"type": "model_progress"},
        {"type": "tool_call_delta", "id": "call-write", "arguments_delta": '{"content":"'},
        {"type": "tool_call_delta", "id": "call-write", "arguments_delta": 'large plan"}'},
        {"type": "content_delta", "text": "still working"},
        {"type": "heartbeat"},
    ]

    async def source() -> AsyncIterator[JsonObject]:
        for chunk in chunks:
            yield chunk
            clock[0] += 0.03

    received = [
        chunk
        async for chunk in iter_with_chunk_timeout(
            source(), timeout_seconds=1.0, progress_timeout_seconds=0.05
        )
    ]

    assert received == chunks


@pytest.mark.asyncio
async def test_heartbeats_keep_the_transport_alive_but_not_model_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _fake_clock(monkeypatch)
    closed = False

    async def source() -> AsyncIterator[JsonObject]:
        nonlocal closed
        try:
            while True:
                clock[0] += 0.03
                yield {"type": "heartbeat"}
        finally:
            closed = True

    iterator = iter_with_chunk_timeout(source(), timeout_seconds=1.0, progress_timeout_seconds=0.08)

    assert await anext(iterator) == {"type": "heartbeat"}
    assert await anext(iterator) == {"type": "heartbeat"}
    with pytest.raises(StreamingProgressTimeoutError, match="produced no Model delta"):
        while True:
            await anext(iterator)
    assert closed is True


@pytest.mark.asyncio
async def test_recovery_deadline_stops_fresh_deltas_and_closes_the_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _fake_clock(monkeypatch)
    closed = asyncio.Event()

    async def progressing() -> AsyncIterator[JsonObject]:
        try:
            yield {"type": "content_delta", "text": "first"}
            yield {"type": "content_delta", "text": "buffered"}
        finally:
            closed.set()

    deltas = []
    with pytest.raises(StreamingProgressTimeoutError, match="recovery time budget"):
        async for delta in iter_with_chunk_timeout(
            progressing(),
            timeout_seconds=None,
            progress_timeout_seconds=None,
            deadline=10.0,
        ):
            deltas.append(delta)
            # The local stream must let other tasks run between buffered
            # deltas even during recovery, when only the deadline is active.
            asyncio.get_running_loop().call_soon(clock.__setitem__, 0, 10.0)
    assert deltas == [{"type": "content_delta", "text": "first"}]
    assert closed.is_set()


_ACCEPT = StreamRecoveryAction.ACCEPT_COMPLETE
_RESTART = StreamRecoveryAction.RESTART
_FALLBACK = StreamRecoveryAction.FALLBACK
_PRESERVE = StreamRecoveryAction.PRESERVE_PARTIAL
_INTERRUPT = StreamRecoveryAction.INTERRUPT
_FAIL = StreamRecoveryAction.FAIL


@pytest.mark.parametrize(
    ("error", "state", "action"),
    [
        (NetworkError("no terminator"), {"finish_received": True}, _ACCEPT),
        (
            ProviderError("explicit failure", retryable=False),
            {"finish_received": True, "has_partial_content": True},
            _FAIL,
        ),
        (
            ProviderError("explicit overload", retryable=True),
            {"finish_received": True, "has_partial_content": True},
            _PRESERVE,
        ),
        (ProviderStreamingUnsupportedError("no streaming"), {}, _FALLBACK),
        (NetworkError("dropped"), {}, _RESTART),
        (StreamingChunkTimeoutError("stalled"), {}, _RESTART),
        (ProviderError("overloaded", retryable=True), {}, _RESTART),
        (NetworkError("dropped"), {"can_restart": False}, _INTERRUPT),
        (ProviderError("overloaded", retryable=True), {"can_restart": False}, _FAIL),
        (ProviderRateLimitError("quota"), {"fallback_follows": True}, _FAIL),
        (ProviderError("fatal", retryable=False), {}, _FAIL),
        (NetworkError("dropped"), {"has_partial_content": True}, _PRESERVE),
        (ProviderStreamingUnsupportedError("no"), {"has_partial_content": True}, _PRESERVE),
        (ProviderError("fatal", retryable=False), {"has_partial_content": True}, _FAIL),
    ],
    ids=[
        "finished-stream",
        "fatal-after-finish",
        "retryable-after-finish",
        "unsupported-before-text",
        "drop-before-text",
        "stall-before-text",
        "retryable-before-text",
        "drop-restarts-exhausted",
        "retryable-restarts-exhausted",
        "rate-limit-with-chain",
        "fatal-before-text",
        "drop-after-text",
        "unsupported-after-text",
        "fatal-after-text",
    ],
)
def test_decide_stream_recovery(
    error: Exception, state: dict[str, bool], action: StreamRecoveryAction
) -> None:
    arguments = {"can_restart": True, "has_partial_content": False, **state}

    assert decide_stream_recovery(error, **arguments) is action


@pytest.mark.parametrize(
    ("base_url", "local"),
    [
        ("http://localhost:11434/v1", True),
        ("http://127.0.0.1:8080", True),
        ("http://[::1]:8080", True),
        ("http://ollama.local:11434", True),
        ("http://box.localhost/v1", True),
        ("http://10.0.0.5:1234", True),
        ("http://192.168.1.50:11434", True),
        ("http://169.254.10.10:1234", True),
        ("https://api.openai.com/v1", False),
        ("http://8.8.8.8:443", False),
        (None, False),
        ("", False),
        ("not a url", False),
    ],
)
def test_local_provider_base_url_detects_loopback_local_names_and_private_ips(
    base_url: str | None, local: bool
) -> None:
    assert is_local_provider_base_url(base_url) is local

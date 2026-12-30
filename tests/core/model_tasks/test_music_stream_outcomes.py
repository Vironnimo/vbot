"""Music stream completion and response ownership regressions."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override
from unittest.mock import patch

import httpx
import pytest
import respx

from core.model_tasks.model_tasks import TaskModelBinding, parse_task_model_target_id
from core.model_tasks.music import MusicConfigurationError, MusicService
from core.model_tasks.music_providers import ProviderMusicClient
from core.model_tasks.task_execution import TaskBindingResolver, TaskUsage
from core.providers.errors import (
    ProviderError,
    ProviderOutcomeUnknownError,
)
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig
from core.tools import ToolRegistry
from core.tools.media_generation import GENERATE_MUSIC_TOOL_NAME, register_generate_music_tool
from core.usage import UsageRecorder
from tests.core.model_tasks.model_tasks_test_support import _model, configured_task_target
from tests.core.tools.image_test_support import make_context
from tests.core.usage.usage_test_support import read_ledger


@pytest.fixture
def client(recorder: UsageRecorder) -> ProviderMusicClient:
    return ProviderMusicClient(
        provider=ProviderConfig(
            id="openrouter",
            name="OpenRouter",
            adapter="openrouter",
            base_url="https://openrouter.ai/api/v1",
            connections=[],
        ),
        connection=ConnectionConfig(
            id="api-key",
            type="api_key",
            label="API Key",
            auth=AuthConfig(header="Authorization", prefix="Bearer ", credential_key="TEST_KEY"),
        ),
        credential="test-key",
        model_id="google/lyria-3-pro-preview",
        usage_observer=TaskUsage(
            recorder,
            "music_generation",
            parse_task_model_target_id("openrouter/google/lyria-3-pro-preview::api-key"),
        ),
    )


def _event(choice: dict) -> bytes:
    return f"data: {json.dumps({'choices': [choice]})}\n\n".encode()


class _Stream(httpx.AsyncByteStream):
    def __init__(self, body: bytes, failure: BaseException | None = None) -> None:
        self.body = body
        self.failure = failure
        self.closed = False

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.body
        if self.failure is not None:
            raise self.failure

    @override
    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("finish_reason", "native_finish_reason"),
    [
        # Any finish other than "stop" is unsuccessful, whatever its type.
        pytest.param("length", None, id="length"),
        pytest.param([], None, id="non-string-reason"),
        # A native failure cannot be overridden by "stop".
        pytest.param("stop", "network_error", id="native-network-error"),
        pytest.param("stop", "server_error", id="native-server-error"),
    ],
)
@respx.mock
async def test_unsuccessful_finish_rejects_partial_audio(
    client: ProviderMusicClient, finish_reason: object, native_finish_reason: str | None
) -> None:
    stream = _Stream(
        _event({"delta": {"audio": {"data": "YWJj"}}})
        + _event({"finish_reason": finish_reason, "native_finish_reason": native_finish_reason})
        + b"data: [DONE]\n\n"
    )
    route = respx.post("https://openrouter.ai/api/v1/chat/completions").respond(200, stream=stream)

    with pytest.raises(ProviderOutcomeUnknownError) as exc:
        await client.generate("Music", options={})

    if native_finish_reason:
        assert native_finish_reason in str(exc.value)
    assert not exc.value.retryable
    assert stream.closed
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_repeated_stop_frames_preserve_audio_and_transcript(
    client: ProviderMusicClient,
) -> None:
    stream = _Stream(
        _event(
            {
                "index": 1,
                "delta": {"content": "other", "audio": {"data": "YWJj", "transcript": "other"}},
            }
        )
        + _event({"index": 0, "delta": {"audio": {"data": "YW", "transcript": "A "}}})
        + _event(
            {
                "index": 0,
                "delta": {"content": "title", "audio": {"data": "Jj", "transcript": "song"}},
                "finish_reason": "stop",
            }
        )
        + _event({"index": 1, "finish_reason": "length"})
        + _event({"delta": {}, "finish_reason": "stop"})
        + b"data: [DONE]\n\n"
    )
    respx.post("https://openrouter.ai/api/v1/chat/completions").respond(200, stream=stream)

    result = await client.generate("Music", options={"extra_options": {"n": 1}})

    assert result.data == b"abc"
    assert result.transcript == "A song"
    assert result.text == "title"
    assert stream.closed


@pytest.mark.asyncio
@respx.mock
async def test_multiple_music_choices_are_rejected_before_sending(
    client: ProviderMusicClient, tmp_path: Path
) -> None:
    route = respx.post("https://openrouter.ai/api/v1/chat/completions")
    backup = TaskModelBinding("music_generation", "openrouter/backup::key", {})
    primary = TaskModelBinding(
        "music_generation", "openrouter/primary::key", {"extra_options": {"n": 2}}, (backup,)
    )
    model_tasks = SimpleNamespace(
        binding_for=lambda task_type: primary,
        validate_execution_target=configured_task_target,
        options_with_defaults=lambda binding: binding.options,
        model_for_target=lambda target: _model(target.model_id, ("music_generation",)),
    )
    registry = ToolRegistry()
    register_generate_music_tool(registry, MusicService(model_tasks, cast(Any, None)))
    with patch.object(ProviderMusicClient, "from_runtime", return_value=client):
        result = await registry.dispatch(
            make_context(tmp_path, GENERATE_MUSIC_TOOL_NAME), {"prompt": "Music"}
        )
    assert result["error"]["code"] == "music_error"
    assert result["error"]["retryable"] is False
    assert "attempts_made" not in result["error"]
    assert route.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [206, 307])
@respx.mock
async def test_redirect_or_partial_response_with_a_complete_music_stream_is_not_a_track(
    client: ProviderMusicClient,
    status: int,
) -> None:
    stream = _Stream(
        _event({"delta": {"audio": {"data": "YWJj"}}, "finish_reason": "stop"})
        + b"data: [DONE]\n\n"
    )
    route = respx.post("https://openrouter.ai/api/v1/chat/completions").respond(
        status, headers={"Location": "/other"}, stream=stream
    )
    with pytest.raises(ProviderError) as exc:
        await client.generate("Music", options={})
    assert not exc.value.retryable
    if status == 206:
        assert isinstance(exc.value, ProviderOutcomeUnknownError)
    else:
        assert exc.value.status_code == status
    assert stream.closed and route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_stop_without_done_cannot_return_audio(client: ProviderMusicClient) -> None:
    stream = _Stream(_event({"delta": {"audio": {"data": "YWJj"}}, "finish_reason": "stop"}))
    route = respx.post("https://openrouter.ai/api/v1/chat/completions").respond(200, stream=stream)

    # The accepted request may have produced a billed track.
    with pytest.raises(ProviderOutcomeUnknownError):
        await client.generate("Music", options={})

    assert stream.closed
    assert route.call_count == 1


@pytest.mark.asyncio
# A non-string fragment and an undecodable one fail on different checks.
@pytest.mark.parametrize("data", [123, "!invalid!"])
@respx.mock
async def test_malformed_audio_fragment_cannot_be_silently_dropped(
    client: ProviderMusicClient, data: object, recorder: UsageRecorder
) -> None:
    stream = _Stream(
        _event({"delta": {"audio": {"data": "YWJj"}}})
        + b'data: {"usage": {"cost": 0.04}}\n\n'
        + _event({"delta": {"audio": {"data": data}}})
        + b"data: [DONE]\n\n"
    )
    route = respx.post("https://openrouter.ai/api/v1/chat/completions").respond(200, stream=stream)

    with pytest.raises(ProviderError) as exc:
        await client.generate("Music", options={})

    assert not exc.value.retryable
    assert stream.closed
    assert route.call_count == 1

    _, records = read_ledger(recorder)
    assert len(records) == 1
    assert records[0].status == "failed"
    assert records[0].usage["reported_cost_usd"] == 0.04


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 400])
@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.DecodingError, asyncio.CancelledError])
@respx.mock
async def test_failed_or_cancelled_body_read_closes_response(
    client: ProviderMusicClient, status: int, error: type[BaseException]
) -> None:
    stream = _Stream(b"", error("interrupted read"))
    route = respx.post("https://openrouter.ai/api/v1/chat/completions").respond(
        status, stream=stream
    )

    # A failed body read has no complete response proving safe replay.
    with pytest.raises(
        asyncio.CancelledError if error is asyncio.CancelledError else ProviderOutcomeUnknownError
    ):
        await client.generate("Music", options={})

    assert stream.closed
    assert route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["read-timeout", "write-error", "http-500", "http-503"])
@respx.mock
async def test_ambiguous_music_start_never_replays_across_fallbacks(
    client: ProviderMusicClient, failure: str, recorder: UsageRecorder
) -> None:
    route = respx.post("https://openrouter.ai/api/v1/chat/completions")
    has_response = failure.startswith("http-")
    if has_response:
        route.respond(
            int(failure[5:]),
            json={"error": {"message": "upstream failed"}, "usage": {"cost": 0.04}},
        )
    else:
        route.mock(
            side_effect=(
                httpx.ReadTimeout("no response headers")
                if failure == "read-timeout"
                else httpx.WriteError("request interrupted")
            )
        )
    backup = TaskModelBinding("music_generation", "openrouter/backup::key", {})
    primary = TaskModelBinding("music_generation", "openrouter/primary::key", {}, (backup,))
    model_tasks = SimpleNamespace(
        binding_for=lambda task_type: primary,
        validate_execution_target=configured_task_target,
        options_with_defaults=lambda binding: {},
    )
    resolver = TaskBindingResolver(model_tasks, configuration_error=MusicConfigurationError)
    with pytest.raises(ProviderOutcomeUnknownError):
        await resolver.execute(
            "music_generation", lambda attempt: client.generate("Music", options={})
        )
    assert route.call_count == 1
    _, (record,) = read_ledger(recorder)
    assert record.status == "failed"
    assert record.usage.get("reported_cost_usd") == (0.04 if has_response else None)

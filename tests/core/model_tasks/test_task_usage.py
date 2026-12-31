"""Task consumption is recorded at execution, independently of result retention."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import shutil
import threading
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from core.chat.messages import ChatMessage
from core.database import DatabaseUnavailableError, write_bootstrap_marker
from core.model_tasks._live_wire import TurnUsage
from core.model_tasks.decision_pricing import price_decision_usage, pricing_for_decision
from core.model_tasks.decision_profile import decision_profile
from core.model_tasks.decisions import DecisionService
from core.model_tasks.embeddings import EmbeddingExecutionError, EmbeddingService
from core.model_tasks.embeddings_providers import EmbeddingUsage
from core.model_tasks.image import ImageService
from core.model_tasks.image_profile import build_image_profile
from core.model_tasks.model_tasks import TaskModelService, parse_task_model_target_id
from core.model_tasks.music import MusicService
from core.model_tasks.speech import SpeechService
from core.model_tasks.task_execution import TaskUsage, TaskUsageContext, task_usage
from core.model_tasks.video import VideoOutcomeUnknownError, VideoService
from core.model_tasks.video_providers import ProviderVideoClient
from core.model_tasks.video_recovery import VideoDelivery, VideoRecovery
from core.models.models import ModelRegistry
from core.models.pricing import TokenPricing, TokenRates
from core.providers.errors import ProviderError
from core.providers.providers import AuthConfig, ConnectionConfig, ProviderConfig
from core.providers.token_getter import StaticTokenGetter
from core.providers.wire_profile import DecisionWire
from core.sessions import ChatSessionManager
from core.usage import UsageRecorder
from tests.core.model_tasks.image_providers_test_support import PNG
from tests.core.model_tasks.model_tasks_test_support import (
    configured_task_target,
    sample_mp4,
    task_http_transport,
)
from tests.core.usage.usage_test_support import read_ledger

MP4 = sample_mp4()
BASE = "https://provider.example/api/v1"
TASKS = (
    "text_embedding",
    "image_generation",
    "video_generation",
    "music_generation",
    "speech_to_text",
    "text_to_speech",
    "decision",
)
SCOPE = TaskUsageContext(
    agent_id="agent",
    project_id="project",
    session_id="session",
    run_id="run",
    owner_name="extension",
    group_id="group",
)


def _runtime() -> Any:
    connection = ConnectionConfig(
        id="api-key",
        type="api_key",
        label="API Key",
        auth=AuthConfig(header="Authorization", prefix="Bearer ", credential_key="TEST_KEY"),
    )
    provider = ProviderConfig(
        id="openrouter",
        name="OpenRouter",
        adapter="openrouter",
        base_url=BASE,
        connections=[connection],
    )
    return SimpleNamespace(
        providers=SimpleNamespace(get=lambda _identifier: provider),
        prepare_provider_http=lambda connection: (
            StaticTokenGetter("test-token"),
            task_http_transport(connection),
        ),
        provider_debug_recorder=lambda **_: None,
    )


class _Bindings:
    def binding_for(self, task_type: str) -> Any:
        return SimpleNamespace(
            task_type=task_type, target="openrouter/test/model::api-key", options={}
        )

    def binding_is_usable(self, _kind: str) -> bool:
        return True

    validate_execution_target = staticmethod(configured_task_target)

    def options_with_defaults(self, _binding: Any) -> dict[str, Any]:
        return {}

    def model_for_target(self, _target: Any) -> Any:
        return SimpleNamespace(
            context_window_for=lambda _connection: None,
            capabilities=SimpleNamespace(
                task_types=TASKS,
                task_options={
                    "video_generation": {
                        "parameters": {"duration": {"type": "enum", "values": ["5"]}}
                    }
                },
                input_modalities=("text",),
            ),
        )

    def image_profile(self, target: Any) -> Any:
        return build_image_profile(self.model_for_target(target), "openrouter")

    def decision_profile(self, target: Any) -> Any:
        return decision_profile(
            self.model_for_target(target),
            DecisionWire(protocol="system_one", endpoint="/api/alpha/decisions"),
            target.connection_id,
        )


def _audio() -> bytes:
    stream = io.BytesIO()
    with wave.open(stream, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(b"\0\0" * 160)
    return stream.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", TASKS)
@respx.mock
async def test_task_services_record_consumption_before_artifacts_or_experiment_history(
    kind: str,
    recorder: UsageRecorder,
    tmp_path: Path,
) -> None:
    usage = {"input_tokens": 3, "output_tokens": 2, "cost": 0.04}
    tasks, runtime = _Bindings(), _runtime()
    kwargs: dict[str, Any] = {"usage_recorder": recorder}
    if kind == "text_embedding":
        respx.post(BASE + "/embeddings").respond(
            200,
            json={
                "data": [{"index": 0, "embedding": [0.1]}],
                "usage": {"prompt_tokens": 3, "cost": 0.04},
            },
        )
        await EmbeddingService(tasks, runtime, **kwargs).embed(["text"])
    elif kind == "image_generation":
        image_usage = {"prompt_tokens": 3, "completion_tokens": 2, "cost": 0.04}
        respx.post(BASE + "/images").respond(
            200,
            json={
                "data": [{"b64_json": base64.b64encode(PNG).decode()}],
                "usage": {**image_usage, "cache_read_tokens": 4, "reasoning_tokens": 3},
            },
        )
        result = await ImageService(tasks, runtime, **kwargs).generate("image", usage_context=SCOPE)
        assert result.usage == image_usage
    elif kind == "video_generation":
        respx.post(BASE + "/videos").respond(
            200, json={"id": "job", "status": "completed", "usage": usage}
        )
        respx.get(BASE + "/videos/job/content?index=0").respond(200, content=MP4)
        await VideoService(tasks, runtime, **kwargs).generate("video", usage_context=SCOPE)
    elif kind == "music_generation":
        body = (
            "data: "
            + json.dumps(
                {
                    "choices": [{"delta": {"audio": {"data": "YWJj"}}}],
                    "usage": usage,
                }
            )
            + "\n\ndata: [DONE]\n\n"
        )
        respx.post(BASE + "/chat/completions").respond(200, content=body.encode())
        await MusicService(tasks, runtime, **kwargs).generate("music", usage_context=SCOPE)
    elif kind in {"speech_to_text", "text_to_speech"}:
        service = SpeechService(tasks, runtime, tmp_path, **kwargs)
        try:
            if kind == "speech_to_text":
                respx.post(BASE + "/audio/transcriptions").respond(
                    200, json={"text": "hello", "usage": usage}
                )
                await service.transcribe(_audio())
            else:
                respx.post(BASE + "/audio/speech").respond(200, content=b"audio")
                await service.synthesize("hello", usage_context=SCOPE)
        finally:
            await service.aclose()
    else:
        decisions = DecisionService(cast(TaskModelService, tasks), runtime, **kwargs)
        respx.post("https://provider.example/api/alpha/decisions").respond(
            200,
            json={
                "model": "test/model",
                "answers": {"q": {"type": "noul", "noul": 0.5}},
                "usage": usage,
            },
        )
        await decisions.classify(
            ["state"], [{"id": "q", "type": "noul", "instructions": "Judge"}], usage_context=SCOPE
        )

    _, records = read_ledger(recorder)
    assert len(records) == 1
    record = records[0]
    assert (record.model, record.kind, record.status) == (
        "openrouter/test/model",
        kind,
        "completed",
    )
    if kind not in {"text_embedding", "speech_to_text"}:
        assert (record.agent_id, record.project_id, record.session_id, record.run_id) == (
            "agent",
            "project",
            "session",
            "run",
        )
        assert (record.owner_name, record.group_id) == ("extension", "group")
    if kind == "text_to_speech":
        assert "input_tokens" not in record.usage and "reported_cost_usd" not in record.usage
    else:
        assert record.usage["input_tokens"] == 3
        assert record.usage["reported_cost_usd"] == 0.04
    if kind == "text_embedding":
        assert record.usage["output_tokens"] == 0
    if kind == "image_generation":
        assert "cache_read_tokens" not in record.usage and "reasoning_tokens" not in record.usage


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("final_vector", "total_tokens"),
    [([0.1], 6), ([True], 6), ([0.1], 0), ([True], 0)],
    ids=["valid", "non-numeric", "inconsistent-usage", "non-numeric-and-inconsistent-usage"],
)
async def test_embedding_retry_and_rejected_vectors_keep_separate_usage_records(
    recorder: UsageRecorder,
    monkeypatch: pytest.MonkeyPatch,
    final_vector: list[float | bool],
    total_tokens: int,
) -> None:
    decode = httpx.Response.json
    loop_thread = threading.get_ident()
    decodes: list[tuple[int, bool]] = []

    def observe_decode(response: httpx.Response, **kwargs: Any) -> Any:
        decodes.append((response.status_code, threading.get_ident() == loop_thread))
        return decode(response, **kwargs)

    monkeypatch.setattr(httpx.Response, "json", observe_decode)
    route = respx.post(BASE + "/embeddings").mock(
        side_effect=[
            httpx.Response(503, json={"usage": {"input_tokens": 2, "cost": "0.003"}}),
            httpx.Response(200, json={"data": [], "usage": {"total_tokens": 4}}),
            httpx.Response(
                200,
                json={
                    "data": [{"embedding": final_vector}],
                    "usage": {"input_tokens": 6, "total_tokens": total_tokens, "cost": "0.02"},
                    "metadata": "x" * (64 * 1024),
                },
            ),
        ]
    )

    service = EmbeddingService(
        cast(TaskModelService, _Bindings()), _runtime(), usage_recorder=recorder
    )
    invalid = final_vector == [True]
    if invalid:
        with pytest.raises(EmbeddingExecutionError):
            await service.embed(["text"])
    else:
        assert (await service.embed(["text"])).vectors == ([0.1],)
    assert route.call_count == 3
    assert decodes == [(503, True), (200, True), (200, False)]
    _, records = read_ledger(recorder)
    expected_input = 6 if total_tokens == 6 else None
    assert [
        (record.status, record.usage.get("input_tokens"), record.failure_class, record.http_status)
        for record in records
    ] == [
        ("failed", 2, "server", 503),
        ("failed", None, "provider", None),
        ("failed", expected_input, "provider", None)
        if invalid
        else ("completed", expected_input, None, None),
    ]
    assert [record.usage.get("output_tokens") for record in records] == [
        0,
        0,
        0 if expected_input is not None else None,
    ]
    assert records[0].usage["reported_cost_usd"] == 0.003
    assert records[-1].usage["reported_cost_usd"] == 0.02
    assert all(record.duration_ms is not None for record in records)


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    "late_failure", [None, "decode", "settlement"], ids=["ok", "decode", "save"]
)
async def test_cancelled_embedding_settles_usage_from_its_buffered_response(
    recorder: UsageRecorder,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    late_failure: str | None,
) -> None:
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    decode_started = asyncio.Event()
    release_decode = threading.Event()
    settlement_started = asyncio.Event()
    release_settlement = asyncio.Event()
    decode = httpx.Response.json
    settle = recorder.finish
    decode_threads: list[int] = []

    def blocked_decode(response: httpx.Response, **kwargs: Any) -> Any:
        decode_threads.append(threading.get_ident())
        loop.call_soon_threadsafe(decode_started.set)
        assert threading.get_ident() != loop_thread
        assert release_decode.wait(timeout=5)
        if late_failure == "decode":
            raise RuntimeError("test response decode failed")
        return decode(response, **kwargs)

    async def blocked_settlement(*args: Any, **kwargs: Any) -> dict[str, Any]:
        settlement_started.set()
        await release_settlement.wait()
        result = await settle(*args, **kwargs)
        if late_failure == "settlement":
            raise RuntimeError("test response settlement failed")
        return result

    monkeypatch.setattr(httpx.Response, "json", blocked_decode)
    monkeypatch.setattr(recorder, "finish", blocked_settlement)
    route = respx.post(BASE + "/embeddings").respond(
        200,
        json={
            "data": [{"embedding": [0.125] * 20_000}],
            "usage": {"prompt_tokens": 17, "cost": 0.012},
        },
    )
    service = EmbeddingService(
        cast(TaskModelService, _Bindings()), _runtime(), usage_recorder=recorder
    )
    pending = asyncio.create_task(service.embed(["text"]))
    try:
        await asyncio.wait_for(decode_started.wait(), timeout=5)
        pending.cancel("first interruption")
        await asyncio.sleep(0)
        pending.cancel("while decoding")
        await asyncio.sleep(0)
        assert not pending.done()
        release_decode.set()
        await asyncio.wait_for(settlement_started.wait(), timeout=5)
        pending.cancel("while settling")
        await asyncio.sleep(0)
        assert not pending.done()
    finally:
        release_decode.set()
        release_settlement.set()
        if pending.cancelling() == 0:
            pending.cancel()
        with pytest.raises(asyncio.CancelledError) as raised:
            await pending

    assert raised.value.args == ("first interruption",)
    assert len(decode_threads) == route.call_count == 1
    _, records = read_ledger(recorder)
    [record] = records
    assert record.status == "cancelled"
    if late_failure == "decode":
        assert "input_tokens" not in record.usage and "reported_cost_usd" not in record.usage
    else:
        assert record.usage["input_tokens"] == 17
        assert record.usage["reported_cost_usd"] == 0.012
    late_errors = [
        entry
        for entry in caplog.records
        if entry.name == "vbot.utils.workers" and entry.levelno == logging.ERROR
    ]
    assert len(late_errors) == int(late_failure is not None)


@pytest.mark.asyncio
@respx.mock
async def test_video_poll_updates_create_usage_before_download_failure(
    recorder: UsageRecorder,
) -> None:
    target = parse_task_model_target_id("openrouter/test/model::api-key")
    client = ProviderVideoClient.from_runtime(
        _runtime(), target, usage_observer=TaskUsage(recorder, "video_generation", target)
    )
    respx.post(BASE + "/videos").respond(200, json={"id": "job", "status": "pending"})
    respx.get(BASE + "/videos/job").respond(
        200, json={"status": "completed", "usage": {"cost": 0.4}}
    )
    respx.get(BASE + "/videos/job/content?index=0").respond(404)
    with pytest.raises(ProviderError):
        await client.generate("video", options={}, poll_interval=0)
    _, records = read_ledger(recorder)
    assert len(records) == 1
    assert records[0].usage["reported_cost_usd"] == 0.4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["delivered", "download-failed", "ledger-unavailable", "failed"]
)
@respx.mock
async def test_recovered_video_enriches_only_the_accepted_post_after_restart(
    tmp_path: Path,
    current_session_store_template: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    data = tmp_path / "data"
    output = tmp_path / "output"
    shutil.copytree(current_session_store_template, data)
    monkeypatch.setattr("core.model_tasks.video_providers.VIDEO_POLL_INTERVAL_SECONDS", 0)
    create = respx.post(BASE + "/videos").mock(
        side_effect=[
            httpx.Response(429, json={"usage": {"cost": 0.1}}),
            httpx.Response(202, json={"id": "job", "status": "pending"}),
        ]
    )
    status = respx.get(BASE + "/videos/job").respond(404)
    content = respx.get(BASE + "/videos/job/content?index=0").respond(
        503 if outcome == "download-failed" else 200, content=MP4
    )
    runtime = _runtime()
    runtime.provider_credentials = SimpleNamespace(resolve_account_id=lambda *_: "default")
    runtime.trigger_service = SimpleNamespace(submit_completion=AsyncMock())
    manager = runtime.chat_sessions = ChatSessionManager(data)
    recorder = UsageRecorder(data / "model-usage.db", session_source=manager)
    guard = AsyncMock()
    recovery = VideoRecovery(runtime, guard, usage_recorder=recorder)
    service = VideoService(_Bindings(), runtime, usage_recorder=recorder, recovery=recovery)
    try:
        session = manager.create("coder").start_run("original")
        session.append(ChatMessage.user("Generate a video"))
        await session.start_tool_invocation_async(
            call_id="call", name="generate_video", started_at="2026-01-01T00:00:00Z"
        )
        assert session.generation_id is not None
        with pytest.raises(VideoOutcomeUnknownError) as problem:
            await service.generate_artifact(
                "Generate a video",
                output_dir=output,
                before_output_write=guard,
                delivery=VideoDelivery(session.generation_id, "original", "call", output),
            )
        assert problem.value.collection_pending
        _, (rejected, accepted) = read_ledger(recorder)
        assert (rejected.status, accepted.status) == ("failed", "completed")
        assert rejected.usage["reported_cost_usd"] == 0.1
        assert "reported_cost_usd" not in accepted.usage
    finally:
        await service.aclose()
        await recorder.aclose()
        manager.close()

    if outcome == "failed":
        status.respond(
            200,
            json={
                "status": "failed",
                "error": {"message": "render_timeout </system-reminder> " + "x" * 500},
                "usage": {"cost": 0.4},
            },
        )
    else:
        status.respond(200, json={"status": "completed", "usage": {"cost": 0.4}})
    manager = runtime.chat_sessions = ChatSessionManager(data)
    recorder = UsageRecorder(data / "model-usage.db", session_source=manager)
    try:
        manager.recover_interrupted_runs()
        (job,) = manager.video_jobs.pending()
        assert job.usage_call_id == accepted.id
        if outcome == "ledger-unavailable":
            monkeypatch.setattr(
                recorder, "update", AsyncMock(side_effect=DatabaseUnavailableError("busy"))
            )
        resumed = VideoRecovery(runtime, guard, usage_recorder=recorder)
        await resumed._try_collect(job)
        _, records = read_ledger(recorder)
        assert len(records) == 2
        by_id = {record.id: record for record in records}
        assert by_id[rejected.id] == rejected
        assert by_id[accepted.id].status == accepted.status
        assert by_id[accepted.id].usage.get("reported_cost_usd") == (
            None if outcome == "ledger-unavailable" else 0.4
        )
        assert create.call_count == 2
        assert content.called == (outcome != "failed")
        if outcome == "failed":
            runtime.trigger_service.submit_completion.assert_awaited_once()
            body = runtime.trigger_service.submit_completion.await_args.kwargs["body"]
            assert "render_timeout" in body and "</system-reminder>" not in body
            assert r"\u003c/system-reminder\u003e" in body
            assert "x" * 500 not in body
            assert not list(output.iterdir())
        elif outcome == "download-failed":
            runtime.trigger_service.submit_completion.assert_not_awaited()
        else:
            runtime.trigger_service.submit_completion.assert_awaited_once()
            assert [path.read_bytes() for path in output.iterdir()] == [MP4]
    finally:
        await recorder.aclose()
        manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    ["job-finishes", "shutdown-first", "shutdown-before-follower-starts", "shutdown-interrupted"],
)
@respx.mock
async def test_cancelled_video_generation_follows_its_paid_job(
    outcome: str,
    recorder: UsageRecorder,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The provider cannot cancel a job: its cost is recorded, else its id is logged."""

    monkeypatch.setattr("core.model_tasks.video_providers.VIDEO_POLL_INTERVAL_SECONDS", 0)
    polled, release, poll_ended = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def status(_request: httpx.Request) -> httpx.Response:
        polled.set()
        try:
            await release.wait()
            return httpx.Response(200, json={"status": "completed", "usage": {"cost": 0.4}})
        finally:
            poll_ended.set()

    respx.post(BASE + "/videos").respond(200, json={"id": "job-7", "status": "pending"})
    respx.get(BASE + "/videos/job-7").mock(side_effect=status)
    content = respx.get(BASE + "/videos/job-7/content?index=0").respond(200, content=b"v")
    recovery = AsyncMock(spec=VideoRecovery) if outcome == "shutdown-interrupted" else None
    service = VideoService(_Bindings(), _runtime(), usage_recorder=recorder, recovery=recovery)

    async def generate() -> None:
        try:
            await service.generate("video")
        finally:
            if outcome == "shutdown-before-follower-starts":
                await service.aclose()

    generation = asyncio.create_task(generate())
    await polled.wait()
    generation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await generation

    finishes = outcome == "job-finishes"
    if finishes:
        release.set()
        followers = [t for t in asyncio.all_tasks() if t.get_name() == "video-job-cost"]
        await asyncio.wait_for(asyncio.gather(*followers), timeout=1)
    if recovery is not None:
        closing, release_recovery = asyncio.Event(), asyncio.Event()

        async def hold_recovery() -> None:
            closing.set()
            await release_recovery.wait()

        recovery.close.side_effect = hold_recovery
        shutdown = asyncio.create_task(service.aclose())
        await closing.wait()
        shutdown.cancel()
        release_recovery.set()
        with pytest.raises(asyncio.CancelledError):
            await shutdown
    else:
        await service.aclose()
    assert poll_ended.is_set()

    _, records = read_ledger(recorder)
    assert len(records) == 1
    assert records[0].usage.get("reported_cost_usd") == (0.4 if finishes else None)
    assert not content.called
    logged_job = [r for r in caplog.records if r.levelname == "WARNING" and "job-7" in r.message]
    assert bool(logged_job) is not finishes


def test_task_usage_only_reconciles_subsets_of_the_same_request() -> None:
    reported = {
        "input_tokens": 2,
        "output_tokens": 2,
        "cache_read_tokens": 3,
        "reasoning_tokens": 3,
    }
    assert task_usage(reported) == {"input_tokens": 2, "output_tokens": 2}
    assert task_usage(TurnUsage(reported)) == reported
    assert task_usage({**reported, "last_request_usage": {}}) == reported
    assert task_usage(
        {
            "prompt_tokens": 2,
            "completion_tokens": 2,
            "cache_read_tokens": 3,
            "cache_write_tokens": 2,
            "reasoning_tokens": 2,
            "cost": 0.04,
        }
    ) == {
        "input_tokens": 2,
        "output_tokens": 2,
        "cache_write_tokens": 2,
        "reasoning_tokens": 2,
        "reported_cost_usd": 0.04,
    }


@pytest.mark.asyncio
async def test_task_usage_reconciles_the_final_measurements_across_wire_and_result(
    recorder: UsageRecorder,
) -> None:
    observer = TaskUsage(recorder, "text_to_speech", parse_task_model_target_id("local/tts"))
    await observer.finish(
        await observer.start(),
        usage={"prompt_tokens": 4, "cache_read_tokens": 4, "reasoning_tokens": 2},
        result={"usage": {"input_tokens": 3, "output_tokens": 2}},
    )
    _, records = read_ledger(recorder)
    assert "cache_read_tokens" not in records[0].usage
    assert records[0].usage["reasoning_tokens"] == 2


@pytest.mark.asyncio
async def test_local_cancelled_attempt_stays_unknown_and_cost_projection_keeps_snapshot(
    recorder: UsageRecorder,
) -> None:
    observer = TaskUsage(recorder, "text_to_speech", parse_task_model_target_id("local/tts"))
    with pytest.raises(asyncio.CancelledError):
        async with observer.attempt():
            raise asyncio.CancelledError
    _, records = read_ledger(recorder)
    assert len(records) == 1
    assert records[0].model == "local/tts" and records[0].status == "cancelled"
    assert "input_tokens" not in records[0].usage
    assert task_usage({"cost": {"total_usd": 1}})["cost"] == {"total_usd": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("usage", "with_task_price", "expected_amount", "expected_source"),
    [
        ({"input_tokens": 1000, "output_tokens": 7}, True, 0.0001, "catalog"),
        ({"input_tokens": 272001, "output_tokens": 0}, True, 0.0544002, "catalog"),
        (
            {
                "input_tokens": 1000,
                "output_tokens": 0,
                "input_tokens_details": {"cached_tokens": 200, "cache_write_tokens": 300},
            },
            True,
            0.0000895,
            "catalog",
        ),
        ({"input_tokens": 1000, "output_tokens": 0, "cost": 0.3}, True, 0.3, "provider"),
        ({"input_tokens": 1_000_000_001, "output_tokens": 0}, True, None, "unknown"),
        ({"input_tokens": 10**400, "output_tokens": 0, "cost": 0.3}, True, 0.3, "provider"),
        ({"input_tokens": 1000, "output_tokens": 0}, False, None, "unknown"),
        (
            {
                "input_tokens": 1,
                "output_tokens": 0,
                "cost": 0,
                "opencode": {"billing_source": "go", "list_cost": 0.07, "allowance": 0},
            },
            True,
            0,
            "provider",
        ),
        (
            {
                "input_tokens": 1,
                "output_tokens": 0,
                "opencode": {"billing_source": "byok", "list_cost": 0.07},
            },
            True,
            None,
            "unknown",
        ),
    ],
    ids=[
        "short",
        "long-context",
        "cache-buckets",
        "provider-charge",
        "oversized-input",
        "provider-charge-with-oversized-input",
        "no-task-price",
        "go-allowance",
        "unknown-byok",
    ],
)
async def test_decision_consumption_values_the_task_without_falling_back_to_chat_prices(
    tmp_path: Path,
    usage: dict[str, Any],
    with_task_price: bool,
    expected_amount: float | None,
    expected_source: str,
) -> None:
    models = ModelRegistry.load(Path(__file__).resolve().parents[3] / "resources")
    model = models.get("openai", "gpt-6-luna")
    pricing = pricing_for_decision(model) if with_task_price else None
    assert model.pricing is not None and model.pricing.rates.output != 0
    write_bootstrap_marker(tmp_path)
    recorder = UsageRecorder(
        tmp_path / "model-usage.db",
        pricing_lookup=lambda _: TokenPricing("chat-fixture", TokenRates(input=50, output=90)),
    )
    try:
        observer = TaskUsage(
            recorder, "decision", parse_task_model_target_id("openai/gpt-6-luna::api-key")
        )
        call_id = await observer.start()
        measured = dict(usage)
        valued = price_decision_usage(measured, pricing)
        assert measured == usage
        if usage.get("input_tokens", 0) > 1_000_000_000:
            assert "input_tokens" not in valued
            assert valued["cost"]["source"] == expected_source
        await observer.finish(call_id, usage=valued)
        _, records = read_ledger(recorder)
        assert len(records) == 1
        cost = records[0].usage["cost"]
        assert cost["source"] == expected_source
        if expected_amount is None:
            assert cost["amount_usd"] is None
        else:
            assert cost["amount_usd"] == pytest.approx(expected_amount)
        if "opencode" in usage:
            assert cost["billing_source"] == usage["opencode"]["billing_source"]
            assert cost["list_cost_usd"] == 0.07
            if "allowance" in usage["opencode"]:
                assert cost["allowance_usd"] == 0
        if expected_source == "catalog":
            assert cost["pricing"]["source"] == "openai:decisions/gpt-6-luna"
            assert "reported_cost_usd" not in records[0].usage
        if "input_tokens_details" in usage:
            assert records[0].usage["cache_read_tokens"] == 200
            assert records[0].usage["cache_write_tokens"] == 300
        await observer.update(call_id, {"output_tokens": 8})
        _, updated = read_ledger(recorder)
        assert updated[0].usage["cost"] == cost
    finally:
        recorder.close()


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (EmbeddingUsage(requests=1), {}),
        (
            EmbeddingUsage(requests=1, token_reports=1, input_token_reports=1),
            {"input_tokens": 0, "output_tokens": 0},
        ),
        (
            EmbeddingUsage(
                requests=1, token_reports=1, input_tokens=7, total_tokens=7, input_token_reports=1
            ),
            {"input_tokens": 7, "output_tokens": 0},
        ),
        (EmbeddingUsage(requests=1, token_reports=1, total_tokens=7), {"output_tokens": 0}),
        (EmbeddingUsage(requests=1, cost_reports=1, cost=0.25), {"reported_cost_usd": 0.25}),
        (EmbeddingUsage(requests=1, cost_reports=1), {"reported_cost_usd": 0.0}),
    ],
)
def test_embedding_usage_preserves_report_provenance(
    usage: EmbeddingUsage,
    expected: dict[str, Any],
) -> None:
    assert task_usage(usage) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_usage",
    [
        None,
        {"cost": 0.2, "opencode": {"billing_source": "byok", "estimated": True, "list_cost": 0.2}},
    ],
)
async def test_embedding_result_preserves_normalized_cost(
    recorder: UsageRecorder,
    raw_usage: dict[str, Any] | None,
) -> None:
    observer = TaskUsage(
        recorder, "text_embedding", parse_task_model_target_id("openrouter/test/model::api-key")
    )
    call_id = await observer.start()
    await observer.finish(
        call_id,
        usage=raw_usage,
        result=SimpleNamespace(
            usage=EmbeddingUsage(
                requests=1,
                token_reports=1,
                cost_reports=1,
                input_tokens=9,
                total_tokens=9,
                cost=0.2,
                input_token_reports=1,
            )
        ),
    )
    _, records = read_ledger(recorder)
    assert len(records) == 1
    assert records[0].usage["input_tokens"] == 9
    assert records[0].usage["output_tokens"] == 0
    assert records[0].usage["reported_cost_usd"] == 0.2
    if raw_usage:
        assert records[0].usage["cost"] == {
            "amount_usd": 0.2,
            "source": "provider",
            "list_cost_usd": 0.2,
            "billing_source": "byok",
            "estimated": True,
        }

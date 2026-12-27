"""Local upload admission at the Chat request boundary, before Provider I/O."""

import asyncio
from contextlib import aclosing
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from core.chat.output_files import OutputFileScope
from core.chat.recovery import RECOVERY_TIMEOUT_SECONDS, RecoveryBudget
from core.chat.request_runner import WireRequestRunner
from core.permissions import PermissionBoundary
from core.providers._responses_wire import ResponsesStreamState, normalize_responses_stream_event
from core.providers.errors import NetworkError, ProviderAuthError
from core.runs import PROVIDER_REQUEST_STATUS_EVENT, Run, RunInterruptedError
from core.secrets.agent_secrets import EMPTY_MASKER
from core.utils.retry import stream_packet_received
from tests.core.chat.chat_loop_streaming_test_support import answer
from tests.core.chat.chat_loop_support import StubAgent
from tests.core.providers.openai_test_support import platform_adapter

_LARGE = 4 * 1024 * 1024


def _provider_states(run: Run) -> list[str]:
    return [
        event.payload["state"]
        for event in run.events
        if event.type == PROVIDER_REQUEST_STATUS_EVENT
    ]


@pytest_asyncio.fixture
async def start_request(monkeypatch):
    dependencies: Any = SimpleNamespace(
        usage_recorder=None, secret_masker_for=lambda *args, **kwargs: EMPTY_MASKER
    )
    runner = WireRequestRunner(dependencies=dependencies)
    adapter = platform_adapter()
    requests: dict[str, Any] = {}

    async def stream(messages, **kwargs):
        request = requests[messages[0]["content"]]
        state = ResponsesStreamState()
        # A packet carrying only metadata can still precede rejection and a resend.
        stream_packet_received()
        normalize_responses_stream_event("response.metadata", {"type": "response.metadata"}, state)
        request.started.set()
        await request.respond.wait()
        if request.failure:
            raise request.failure
        for event in ("response.created", "response.in_progress"):
            stream_packet_received()
            normalize_responses_stream_event(event, {"type": event, "response": {"id": "r"}}, state)
        await request.finish.wait()
        for delta in answer():
            yield delta

    monkeypatch.setattr(adapter, "stream", stream)

    async def finish_response(message, *args):
        return message

    def start(*, resumed=True, iteration=0, size=_LARGE, model="gpt-5.6-terra", recovery=None):
        name = f"session-{len(requests)}"
        run = Run(
            run_id=name,
            agent_id="coder",
            session_id=name,
            auto_resume_of="old" if resumed else None,
        )
        run.iteration_count = iteration
        request = requests[name] = SimpleNamespace(
            run=run,
            before=AsyncMock(return_value=True),
            started=asyncio.Event(),
            respond=asyncio.Event(),
            finish=asyncio.Event(),
            failure=None,
        )
        agent = StubAgent(id="coder", model=f"openai/{model}")
        request.task = asyncio.create_task(
            runner.send_assistant_request(
                agent,
                adapter,
                model,
                agent.model,
                [{"role": "user", "content": name}],
                [],
                run,
                prompt_cache_affinity_id=name,
                output_scope=OutputFileScope(None, PermissionBoundary.UNRESTRICTED),
                finish_response=finish_response,
                passed_only=False,
                fast_mode=False,
                public_model=agent.model,
                request_context_usage={},
                recovery=recovery,
                before_request=request.before,
                image_base64_bytes=size,
            ),
            eager_start=True,
        )
        return request

    async with aclosing(adapter):
        try:
            yield start
        finally:
            tasks = [request.task for request in requests.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_only_large_first_responses_uploads_wait_until_acceptance(start_request):
    async with asyncio.timeout(5):
        active = [start_request() for _ in range(4)]
        await asyncio.gather(*(request.started.wait() for request in active))
        waiting, next_up = start_request(), start_request()
        assert waiting.run.waiting_for_resume_upload
        assert next_up.run.waiting_for_resume_upload
        bypass = [
            start_request(resumed=False),
            start_request(iteration=1),
            start_request(size=_LARGE - 1),
            start_request(model="gpt-4o"),
        ]
        await asyncio.gather(*(request.started.wait() for request in bypass))
        assert not waiting.started.is_set()
        assert "waiting" not in _provider_states(waiting.run)

        active[0].respond.set()
        await waiting.started.wait()
        assert not waiting.run.waiting_for_resume_upload
        assert _provider_states(waiting.run) == ["waiting"]
        assert not active[0].task.done()
        # More packets and final completion must not release the same slot twice.
        active[0].finish.set()
        await active[0].task
        assert next_up.run.waiting_for_resume_upload


@pytest.mark.asyncio
async def test_resume_upload_rechecks_steering_and_releases_on_stop_and_failure(start_request):
    async with asyncio.timeout(5):
        active = [start_request() for _ in range(4)]
        await asyncio.gather(*(request.started.wait() for request in active))
        cancelled, stale, waiting, next_up = (start_request() for _ in range(4))
        cancelled.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled.task
        assert not cancelled.run.waiting_for_resume_upload
        stale.before.assert_not_awaited()
        stale.before.return_value = False

        active[0].task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active[0].task
        assert await stale.task is None
        assert not stale.started.is_set()
        assert not stale.run.waiting_for_resume_upload
        await waiting.started.wait()
        assert next_up.run.waiting_for_resume_upload

        active[1].failure = ProviderAuthError("rejected")
        active[1].respond.set()
        with pytest.raises(ProviderAuthError):
            await active[1].task
        await next_up.started.wait()


@pytest.mark.asyncio
async def test_backoff_frees_capacity_and_local_wait_respects_the_recovery_deadline(
    start_request, monkeypatch
):
    now = 0.0
    retry_ready = asyncio.Event()

    async def backoff(delay):
        await replacement.started.wait()
        retry_ready.set()

    monkeypatch.setattr("core.chat.recovery._sleep", backoff)
    async with asyncio.timeout(5):
        retry = start_request(recovery=RecoveryBudget(clock=lambda: now))
        active = [start_request() for _ in range(3)]
        await asyncio.gather(*(request.started.wait() for request in [retry, *active]))
        replacement = start_request()
        retry.failure = NetworkError("disconnected")
        retry.respond.set()
        await retry_ready.wait()
        assert retry.run.waiting_for_resume_upload
        assert _provider_states(retry.run).count("waiting") == 1
        assert _provider_states(retry.run)[-1] == "finished"

        now = RECOVERY_TIMEOUT_SECONDS
        replacement.respond.set()
        with pytest.raises(RunInterruptedError, match="network"):
            await retry.task
        assert not retry.run.waiting_for_resume_upload
        retry.before.assert_awaited_once()

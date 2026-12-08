"""Native request files and bounded, reconstructible process admission."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override

import claude_agent_sdk as sdk
import pytest

from core.providers import _claude_agent_sessions as sessions_module
from core.providers._claude_agent_sdk import PendingTools, options
from core.providers._claude_agent_sessions import ClaudeAgentSessions, NativeSession
from core.providers._claude_agent_wire import Restore
from core.providers._native_agent_wire import Conversation
from core.providers.errors import ClaudeAgentLoginRequiredError, ProviderAuthError, ProviderError
from core.storage import TemporaryFileManager
from tests.core.providers.claude_agent_test_support import (
    MESSAGES,
    TOOLS,
    FakeNative,
    adapter,
    collect,
)
from tests.core.providers.claude_agent_test_support import (
    native_registry as native_registry,
)


@pytest.mark.asyncio
async def test_same_conversation_waiter_keeps_its_process_after_a_cancelled_turn(
    native_registry: ClaudeAgentSessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = asyncio.Event()
    monkeypatch.setattr(sessions_module, "MAX_SESSIONS", 1)

    class HoldingNative(FakeNative):
        @override
        async def send(self, blocks: list[dict], *, priority: bool = False) -> None:
            if self is FakeNative.instances[0]:
                entered.set()
                await asyncio.Event().wait()
            await super().send(blocks, priority=priority)

    sessions = ClaudeAgentSessions(native_factory=HoldingNative)  # type: ignore[arg-type]

    interrupted = MESSAGES + [
        {"role": "assistant", "tool_calls": [{"id": "tool-1", "name": "echo", "arguments": {}}]},
        {"role": "tool", "tool_call_id": "tool-1", "content": "masked result"},
    ]

    async def turn(session_id: str) -> list[dict]:
        conversation = Conversation(None, "a", session_id, None, "subscription")
        return [
            chunk
            async for chunk in sessions.stream(
                conversation=conversation,
                messages=interrupted,
                system="",
                model="opus",
                tools=[],
                controls={},
            )
        ]

    first = asyncio.create_task(turn("s"))
    try:
        await entered.wait()
        # Run to the first await: the existing conversation's admission lock.
        following = asyncio.create_task(turn("s"), eager_start=True)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert (await following)[-1]["type"] == "finish"
        assert (await turn("another"))[-1]["type"] == "finish"
        assert len(FakeNative.instances) == 3 and FakeNative.instances[1].closed
    finally:
        await sessions.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("probe", ["catalog", "usage"])
async def test_probe_cleanup_failure_releases_its_process_slot(
    native_registry: ClaudeAgentSessions, monkeypatch: pytest.MonkeyPatch, probe: str
) -> None:
    monkeypatch.setattr(sessions_module, "MAX_SESSIONS", 1)
    stop = FakeNative.stop

    async def failed_cleanup(native: FakeNative) -> None:
        await stop(native)
        raise OSError("Native cleanup failed")

    with monkeypatch.context() as failure:
        failure.setattr(FakeNative, "stop", failed_cleanup)
        if probe == "catalog":
            assert (await native_registry.probe())["status"] == "unavailable"
        else:
            await native_registry.probe_usage()
    assert (await native_registry.probe())["connected"]


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", ["loaded", "not_loaded", "crash", "rejected"])
async def test_native_request_files_avoid_argv_limits_and_obey_private_lifetimes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, startup: str
) -> None:
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    prompt = "Synthetic private prompt. " * 3000
    owner: list[Any] = []
    loaded: dict[Path, str] = {}
    config = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    restored = Restore(
        [
            {"role": "user", "content": [{"type": "text", "text": "Work"}]},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "tool-1", "name": "mcp__vbot__echo", "input": {}}
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tool-1", "is_error": False}],
            },
        ],
        [],
    )

    class Client:
        def __init__(self, options: Any) -> None:
            self.options = options

        async def connect(self) -> None:
            owner.append(asyncio.current_task())
            # Claude Code reads its transcript at startup.
            transcript = (Path(self.options.cwd) / self.options.resume).resolve()
            manager.sweep()
            loaded[transcript] = transcript.read_text(encoding="utf-8")
            if startup == "rejected":
                raise sdk.ResultError("Synthetic private transcript diagnostic", exit_code=1)
            if startup == "crash":
                raise sdk.ProcessError("Synthetic startup crash", exit_code=1)

        async def get_server_info(self) -> dict:
            return {
                "claude_code_version": "2.1.302",
                "account": {"subscriptionType": "pro"},
                "models": [],
            }

        async def get_context_usage(self) -> dict:
            tokens = 0 if startup == "not_loaded" else 120
            return {"categories": [{"name": "Messages", "tokens": tokens, "color": "blue"}]}

        async def receive_messages(self) -> Any:
            queue: asyncio.Queue[Any] = asyncio.Queue()
            while True:
                yield await queue.get()

        async def disconnect(self) -> None:
            assert asyncio.current_task() is owner[0]

    manager = TemporaryFileManager(tmp_path / "temporary &!%^")
    project = (
        config / "projects" / sdk.project_key_for_directory(manager.root / "providers" / "claude")
    )
    project.mkdir(parents=True)
    existing = project / "user-owned.jsonl"
    existing.write_text("unrelated Claude history", encoding="utf-8")
    native = NativeSession(
        options(sdk, "not-launched", system=prompt, model="opus"),
        PendingTools([]),
        SimpleNamespace(
            ClaudeSDKClient=Client,
            ProcessError=sdk.ProcessError,
            ResultError=sdk.ResultError,
        ),
        temporary_files=manager,
        restore=restored,
    )
    assert native.turn_done.is_set()
    try:
        if startup == "loaded":
            await native.start()
        else:
            with pytest.raises(ProviderError) as error:
                await native.start()
            assert error.value.retryable is (startup == "crash")
            assert "private transcript diagnostic" not in str(error.value)
        configured = native.client.options
        assert configured.system_prompt["type"] == "file"
        prompt_file = Path(configured.system_prompt["path"])
        command = SubprocessCLITransport(prompt="", options=configured)._build_command()
        assert "--system-prompt-file" in command and "--system-prompt" not in command
        assert not any(prompt in argument for argument in command)
        assert len(" ".join(command)) < 32_767
        assert configured.env["DISABLE_AUTOUPDATER"] == "1"
        assert configured.env["CLAUDE_CODE_RESUME_INTERRUPTED_TURN"] == "0"
        assert "CLAUDE_CONFIG_DIR" not in configured.env and configured.session_store is None
        [(transcript, text)] = loaded.items()
        assert transcript.parent == manager.root / "providers"
        assert transcript.suffix == ".jsonl" and f"--resume={configured.resume}" in command
        if sys.platform == "win32":
            assert configured.resume == f"../{transcript.name}"
        else:
            assert configured.resume == str(transcript)
        entries = [json.loads(line) for line in text.splitlines()]
        assert [entry["message"] for entry in entries][0] == restored.transcript[0]
        assert [entry["message"]["content"] for entry in entries] == [
            message["content"] for message in restored.transcript
        ]
        assert entries[1]["message"]["stop_reason"] == "tool_use"
        assert entries[1]["message"]["model"] == "opus"
        assert [entry["parentUuid"] for entry in entries] == [
            None,
            entries[0]["uuid"],
            entries[1]["uuid"],
        ]
        assert len({entry["sessionId"] for entry in entries}) == 1
        if startup == "loaded":
            assert not transcript.exists()
            assert prompt_file.read_text(encoding="utf-8") == prompt
            manager.sweep()
            assert prompt_file.is_file()
            cwd = Path(configured.cwd)
            assert cwd.is_relative_to(manager.root) and not any(cwd.iterdir())
    finally:
        await native.stop()
    assert not prompt_file.exists()
    assert not transcript.exists()
    assert list(project.iterdir()) == [existing]
    assert existing.read_text(encoding="utf-8") == "unrelated Claude history"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "visible_carrier", [None, "block_start", "assistant", "prior_step", "native_error"]
)
async def test_native_process_crashes_retry_only_before_current_step_output(
    tmp_path: Path, visible_carrier: str | None
) -> None:
    class Client:
        def __init__(self, options: Any) -> None:
            pass

        async def connect(self) -> None:
            pass

        async def get_server_info(self) -> dict:
            return {
                "claude_code_version": "2.1.302",
                "account": {"subscriptionType": "pro"},
                "models": [],
            }

        async def receive_messages(self) -> Any:
            if visible_carrier == "block_start":
                yield {
                    "type": "stream_event",
                    "event": {
                        "type": "content_block_start",
                        "content_block": {"type": "text", "text": "Visible text"},
                    },
                }
            elif visible_carrier == "assistant":
                yield {"type": "assistant", "message": {"content": [{"type": "text", "text": "X"}]}}
            elif visible_carrier == "native_error":
                yield {"type": "assistant", "error": "rate_limit", "content": []}
            raise sdk.ProcessError("Synthetic private diagnostic", exit_code=1)

        async def disconnect(self) -> None:
            pass

    native = NativeSession(
        options(sdk, "not-launched"),
        PendingTools([]),
        SimpleNamespace(ClaudeSDKClient=Client, ProcessError=sdk.ProcessError),
        temporary_files=TemporaryFileManager(tmp_path),
    )
    if visible_carrier == "prior_step":
        native._visible_output = True
        native._native_failure = True
        native.begin_step()
    try:
        await native.start()
        while True:
            event = await native.events.get()
            if isinstance(event, ProviderError):
                assert event.retryable is (visible_carrier in {None, "prior_step"})
                assert "private diagnostic" not in str(event)
                break
    finally:
        await native.stop()


@pytest.mark.asyncio
async def test_parked_process_is_evictable_and_reconstructs_from_completed_canonical_tools(
    native_registry: ClaudeAgentSessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions_module, "MAX_SESSIONS", 1)
    registry = native_registry
    client = adapter(registry)
    first = client.request_context_kwargs(agent_id="a", session_id="first")
    second = client.request_context_kwargs(agent_id="a", session_id="second")
    try:
        await collect(client, MESSAGES, tools=TOOLS, **first)
        parked = FakeNative.instances[0]
        await collect(client, MESSAGES, **second)
        assert parked.closed and not parked.result_received.is_set()
        continued = MESSAGES + [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "tool-1", "name": "echo", "arguments": {"count": "2"}}],
            },
            {"role": "tool", "tool_call_id": "tool-1", "content": "masked result"},
        ]
        parts = await collect(client, continued, tools=TOOLS, **first)
        assert parts[-1] == {"type": "finish", "reason": "stop"}
        rebuilt = FakeNative.instances[-1]
        assert rebuilt is not parked
        # Claude continues its Run from the native Tool Result instead of a new prompt.
        assert rebuilt.restore is not None
        assert rebuilt.sent == [([], False)]
        assert rebuilt.restore.transcript[1:] == [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool-1",
                        "name": "mcp__vbot__echo",
                        "input": {"count": "2"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tool-1",
                        "is_error": False,
                        "content": [{"type": "text", "text": "masked result"}],
                    }
                ],
            },
        ]
    finally:
        await registry.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("local_status", "expected"),
    [
        ("logged_in", ProviderAuthError),
        ("logged_out", ClaudeAgentLoginRequiredError),
        ("expired", ClaudeAgentLoginRequiredError),
    ],
)
async def test_sdk_signout_checks_whether_a_local_oauth_login_is_still_available(
    native_registry: ClaudeAgentSessions,
    monkeypatch: pytest.MonkeyPatch,
    local_status: str,
    expected: type[ProviderAuthError],
) -> None:
    class LoggedOutNative(FakeNative):
        @override
        async def start(self) -> dict:
            self.info["subscription"] = False
            raise ClaudeAgentLoginRequiredError()

    observations = []

    async def probe(_owner: ClaudeAgentSessions, path: str) -> dict[str, Any]:
        observations.append(path)
        return {"status": local_status, "subscription_source": None}

    monkeypatch.setattr(ClaudeAgentSessions, "_refresh_login_status", probe)
    sessions = ClaudeAgentSessions(native_factory=LoggedOutNative)  # type: ignore[arg-type]
    try:
        with pytest.raises(expected) as raised:
            await collect(adapter(sessions), MESSAGES)
        assert type(raised.value) is expected
        [native] = FakeNative.instances
        assert observations and native.closed and not native.sent
    finally:
        await sessions.aclose()


@pytest.mark.asyncio
async def test_login_checks_share_a_fresh_run_only_for_the_same_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_first, finish_first = asyncio.Event(), asyncio.Event()
    calls: list[str] = []
    executable_path = "first"

    async def inline(function: Callable[..., Any], *args: Any) -> Any:
        return function(*args)

    async def auth_status(_reader: Callable[..., Any], path: str) -> dict[str, Any]:
        calls.append(path)
        if len(calls) == 1:
            start_first.set()
            await finish_first.wait()
            return {"status": "logged_in"}
        return {"status": "logged_out"}

    monkeypatch.setattr(sessions_module, "SDK_POOL", SimpleNamespace(run=inline))
    monkeypatch.setattr(sessions_module, "AUTH_STATUS_POOL", SimpleNamespace(run=auth_status))
    monkeypatch.setattr(sessions_module, "executable", lambda path: path)
    sessions = ClaudeAgentSessions(executable_path=lambda: executable_path)
    contenders = [asyncio.create_task(sessions.probe_login(), eager_start=True)]
    try:
        await start_first.wait()
        contenders.extend(
            asyncio.create_task(sessions.probe_login(), eager_start=True) for _ in range(2)
        )
        executable_path = "second"
        async with asyncio.timeout(1):
            assert (await sessions.probe_login())["status"] == "logged_out"
        finish_first.set()
        results = await asyncio.gather(*contenders)
        assert [result["status"] for result in results] == [
            "logged_in",
            "logged_out",
            "logged_out",
        ]
        assert calls == ["first", "second", "first"]

        executable_path = "first"
        await sessions.probe_login()
        assert calls == ["first", "second", "first", "first"]
    finally:
        finish_first.set()
        await asyncio.gather(*contenders, return_exceptions=True)
        await sessions.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("parked", [False, True])
async def test_live_process_rechecks_subscription_before_sending_or_releasing_results(
    native_registry: ClaudeAgentSessions, parked: bool
) -> None:
    subscription = True

    class ChangingLoginNative(FakeNative):
        @override
        async def start(self) -> dict:
            self.info["subscription"] = subscription
            return self.info

        @override
        async def has_current_subscription(
            self, _probe_login: Callable[[str], Awaitable[dict[str, Any]]]
        ) -> bool:
            return subscription

    registry = ClaudeAgentSessions(native_factory=ChangingLoginNative)  # type: ignore[arg-type]
    client = adapter(registry)
    context = client.request_context_kwargs(agent_id="a", session_id="s")
    tools = TOOLS if parked else []
    try:
        await collect(client, MESSAGES, tools=tools, **context)
        [original] = FakeNative.instances
        parked_results = list(original.pending.waiting.values())
        if parked:
            assistant = {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "tool-1", "name": "echo", "arguments": {"count": "2"}}],
            }
            result = {"role": "tool", "tool_call_id": "tool-1", "content": "masked result"}
            continued = [*MESSAGES, assistant, result]
        else:
            continued = [*MESSAGES, {"role": "assistant", "content": "Done"}]
        continued.append({"role": "user", "content": "New instructions"})
        subscription = False
        with pytest.raises(ProviderAuthError):
            await collect(client, continued, tools=tools, **context)
        assert original.closed and len(original.sent) == 1
        assert all(future.cancelled() for future in parked_results)
        assert len(FakeNative.instances) == 2 and not FakeNative.instances[-1].sent
        subscription = True
        parts = await collect(client, continued, tools=tools, **context)
        assert parts[-1] == {"type": "finish", "reason": "stop"}
        assert FakeNative.instances[-1].sent == [
            ([{"type": "text", "text": "New instructions"}], False)
        ]
    finally:
        await registry.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", ["release", "cancel", "timeout"])
async def test_full_active_pool_waits_cancellably_and_wakes_when_a_request_completes(
    native_registry: ClaudeAgentSessions, monkeypatch: pytest.MonkeyPatch, resolution: str
) -> None:
    monkeypatch.setattr(sessions_module, "MAX_SESSIONS", 1)
    entered, release_first, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class HoldingNative(FakeNative):
        @override
        async def send(self, blocks: list[dict], *, priority: bool = False) -> None:
            if self is FakeNative.instances[0]:
                entered.set()
                await release_first.wait()
            await super().send(blocks, priority=priority)

    registry = ClaudeAgentSessions(native_factory=HoldingNative)  # type: ignore[arg-type]
    client = adapter(registry)
    first = asyncio.create_task(
        collect(client, MESSAGES, **client.request_context_kwargs(agent_id="a", session_id="first"))
    )
    original_wait = registry._capacity_changed.wait

    async def wait() -> bool:
        waiting.set()
        return await original_wait()

    monkeypatch.setattr(registry._capacity_changed, "wait", wait)
    second: asyncio.Task[Any] | None = None
    try:
        await entered.wait()
        if resolution == "timeout":
            monkeypatch.setattr(sessions_module, "CAPACITY_WAIT_SECONDS", 0)
        second = asyncio.create_task(
            collect(
                client, MESSAGES, **client.request_context_kwargs(agent_id="a", session_id="second")
            )
        )
        await waiting.wait()
        assert len(FakeNative.instances) == 1
        if resolution == "release":
            assert (await registry.probe())["status"] == "busy"
        if resolution == "cancel":
            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second
        elif resolution == "timeout":
            with pytest.raises(sessions_module.ClaudeAgentBusyError) as error:
                await second
            assert error.value.retryable
        release_first.set()
        await first
        if resolution == "release":
            await second
            assert len(FakeNative.instances) == 2 and FakeNative.instances[0].closed
        else:
            assert len(FakeNative.instances) == 1
    finally:
        release_first.set()
        first.cancel()
        if second is not None:
            second.cancel()
        await asyncio.gather(
            first, *([second] if second is not None else []), return_exceptions=True
        )
        await registry.aclose()

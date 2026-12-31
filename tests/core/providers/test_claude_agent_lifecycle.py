"""Native request files and bounded, reconstructible process admission."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override
from uuid import uuid4

import claude_agent_sdk as sdk
import pytest

from core.providers import _claude_agent_sessions as sessions_module
from core.providers._claude_agent_sdk import PendingTools, options
from core.providers._claude_agent_sessions import ClaudeAgentSessions, NativeSession
from core.providers._claude_agent_wire import Restore
from core.providers._native_agent_wire import Conversation
from core.providers.adapter import request_body_recovery
from core.providers.errors import ProviderError
from core.sessions import SessionAddress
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
from tests.directory_links import link_directory


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "restart"),
    [
        ("retry", "mode=resume reason=interrupted"),
        ("direct", "mode=resume reason=interrupted"),
        ("edit", "mode=reconstruction reason=history_changed"),
        ("controls", "mode=reconstruction reason=controls_changed"),
        ("missing", "mode=reconstruction reason=resume_unavailable"),
        ("changed", "mode=reconstruction reason=resume_unavailable"),
        ("rejected", "mode=reconstruction reason=resume_rejected"),
        ("parked", "mode=resume reason=parked"),
        ("summary", "mode=summary_fork reason=matching_prefix"),
        ("summary_rejected", "mode=reconstruction reason=resume_rejected"),
        ("expire", None),
    ],
)
async def test_native_cache_only_resumes_the_confirmed_vbot_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
    restart: str | None,
) -> None:
    caplog.set_level(logging.INFO, logger="vbot.providers.claude_agent")
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.delenv("CLAUDE_CODE_PROJECT_DIR_NAME", raising=False)
    monkeypatch.setattr(sessions_module, "executable", lambda: "synthetic")
    starts: list[Any] = []
    prompts: list[list[dict]] = []
    first, assistant, steer = str(uuid4()), str(uuid4()), str(uuid4())
    closed = asyncio.Event()
    stopping, release_stop = asyncio.Event(), asyncio.Event()

    class Client:
        def __init__(self, options: Any) -> None:
            self.options = options
            self.queue: asyncio.Queue[dict] = asyncio.Queue()

        async def connect(self) -> None:
            starts.append(self.options)
            if case in ("rejected", "summary_rejected") and len(starts) == 2:
                raise sdk.ResultError("Invalid checkpoint", exit_code=1)

        async def get_server_info(self) -> dict:
            return {"claude_code_version": "2.1.336", "account": {"subscriptionType": "pro"}}

        async def disconnect(self) -> None:
            pass

        async def receive_messages(self) -> Any:
            while True:
                yield await self.queue.get()

        async def interrupt(self) -> None:
            if case == "parked":
                stopping.set()
                await release_stop.wait()
            await self.queue.put({"type": "result", "subtype": "success"})

        async def query(self, messages: Any) -> None:
            [incoming] = [message async for message in messages]
            prompts.append(incoming["message"]["content"])
            if len(starts) > 1:
                await self.queue.put({"type": "result", "subtype": "success"})
                return
            project = config / "projects" / sdk.project_key_for_directory(self.options.cwd)
            session_id = self.options.session_id
            tool = {"type": "tool_use", "name": "mcp__vbot__echo", "id": "call", "input": {}}
            block = {"type": "text", "text": "ok"} if case == "direct" else tool
            answer = {"role": "assistant", "content": [block]}
            request = {"type": "api-request", "querySource": "sdk"}
            rows: list[dict[str, Any]] = []
            parent: str | None = None

            def append(kind: str, uid: str, **fields: Any) -> None:
                nonlocal parent
                rows.append({"type": kind, "uuid": uid, "parentUuid": parent, **fields})
                parent = uid

            append("user", first, message={"role": "user", "content": prompts[0]})
            rows.append(request)
            append("assistant", assistant, message=answer)
            if len(prompts) == 1:
                await self.queue.put({"type": "assistant", "uuid": assistant, "message": answer})
                if case == "direct":
                    await self.queue.put({"type": "result", "subtype": "success"})
                else:
                    for event in [
                        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
                        {"type": "message_stop"},
                    ]:
                        await self.queue.put({"type": "stream_event", "event": event})
            else:
                if case == "direct":
                    append("user", str(uuid4()), message=incoming["message"])
                else:
                    append(
                        "user",
                        str(uuid4()),
                        message={
                            "role": "user",
                            "content": [{"type": "tool_result", "tool_use_id": "call"}],
                        },
                    )
                    append(
                        "attachment",
                        steer,
                        attachment={"type": "queued_command", "source_uuid": incoming["uuid"]},
                    )
                rows.append(request)
                if case.startswith("summary"):
                    uid = str(uuid4())
                    tail = {"role": "assistant", "content": [{"type": "text", "text": "tail"}]}
                    append("assistant", uid, message=tail)
                    await self.queue.put({"type": "assistant", "uuid": uid, "message": tail})
                    await self.queue.put({"type": "result", "subtype": "success"})
                else:
                    append("user", str(uuid4()), message={"role": "user", "content": "interrupted"})
                    await self.queue.put({"type": "stream_event", "event": {"type": "ping"}})
            (project / f"{session_id}.jsonl").write_text(
                "".join(
                    json.dumps(dict(row, sessionId=session_id, isSidechain=False)) + "\n"
                    for row in rows
                ),
                encoding="utf-8",
            )

    monkeypatch.setattr(sdk, "ClaudeSDKClient", Client)
    sessions = ClaudeAgentSessions(temporary_files=TemporaryFileManager(tmp_path))
    client = adapter(sessions)
    context = client.request_context_kwargs(project_id="p", agent_id="a", session_id="s")
    kwargs = dict(context, tools=TOOLS)
    image = {"type": "media", "media_type": "image/jpeg", "base64": "aW1hZ2U="}
    history = [MESSAGES[0], {"role": "user", "content": [image]}]
    uploads: list[tuple[int, tuple[int, ...]]] = []
    check = client.image_upload_check("opus", 5, lambda n, sizes: uploads.append((n, sizes)))
    if case == "expire":
        monkeypatch.setattr(sessions_module, "CACHE_SECONDS", 0)
        close = sessions_module.NativeCache.close

        def observe_close(cache: sessions_module.NativeCache) -> None:
            close(cache)
            loop.call_soon_threadsafe(closed.set)

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(sessions_module.NativeCache, "close", observe_close)
    try:
        await collect(client, history, **kwargs)
        if case == "parked":
            retiring = asyncio.create_task(client.aclose())
            try:
                await stopping.wait()
                # A cancelled lock waiter cannot orphan the retiring process's cache.
                waiter = asyncio.create_task(
                    collect(adapter(sessions), history, **kwargs), eager_start=True
                )
                waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiter
            finally:
                release_stop.set()
                await retiring
        if case == "direct":
            history += [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "next"}]
        else:
            history += [
                {
                    "role": "assistant",
                    "tool_calls": [{"id": "call", "name": "echo", "arguments": {}}],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call",
                    "content": "done",
                    "tool_result_content": [{**image, "base64": "cGljdHVyZQ=="}],
                },
                {"role": "user", "content": "steer"},
            ]
        if case.startswith("summary"):
            await collect(client, history, **kwargs)
            summary = client.request_context_kwargs(
                project_id="p", agent_id="a", session_id="s", request_kind="compaction"
            )
            request = [*history, {"role": "user", "content": "summarize"}]
            await collect(client, request, tools=TOOLS, **summary)
            assert starts[1].resume == starts[0].session_id and starts[1].fork_session
            assert starts[1].resume_session_at == steer
            assert "no-session-persistence" in starts[1].extra_args
            assert restart and restart in caplog.text and "kind=compaction" in caplog.text
            assert len(prompts) == 3  # Rejected startup must never double-send.
            if case == "summary":
                assert prompts[-1] == [{"type": "text", "text": "summarize"}]
            else:
                assert len(starts) == 3 and starts[-1].resume != starts[0].session_id
                assert [b["text"] for b in prompts[-1]] == ["steer", "summarize"]

            # A different Secret projection or changed settings forbid borrowing.
            await collect(client, request, tools=TOOLS, max_tokens=2048, **summary)
            assert starts[-1].resume != starts[0].session_id
            masked = [*request[:3], {**request[3], "content": "masked"}, *request[4:]]
            await collect(client, masked, tools=TOOLS, **summary)
            assert starts[-1].resume != starts[0].session_id
            count = len(starts)
            await collect(
                client,
                [
                    *history,
                    {"role": "assistant", "content": "tail"},
                    {"role": "user", "content": "next"},
                ],
                **kwargs,
            )
            assert len(starts) == count  # The original process still owns Chat.
            return
        if case != "parked":
            stream = client.stream(history, model_id="opus", **kwargs)
            with request_body_recovery("opus", None, upload=check):
                assert await anext(stream) == {"type": "heartbeat"}
            assert not uploads  # A live continuation must not trigger a replay.
            await stream.aclose()
        if case == "expire":
            async with asyncio.timeout(1):
                await closed.wait()
            assert not list((config / "projects").iterdir())
            return
        [file] = (config / "projects").glob("*/*.jsonl")
        if case == "edit":
            history[-1] = {"role": "user", "content": "edited"}
        if case == "controls":
            kwargs["max_tokens"] = 2048
        if case == "missing":
            file.unlink()
        if case == "changed":
            file.write_bytes(b"modified after retirement")
        with request_body_recovery("opus", None, upload=check):
            await collect(client, history, **kwargs)
        # Only an exact retry of the interrupted MCP handoff bypasses preflight.
        expected_sizes = (8,) if case == "direct" else (8, 12)
        assert uploads == ([] if case == "retry" else [(sum(expected_sizes), expected_sizes)])
        # Count only successful starts, never live continuations or refused launches.
        initial, resumed = [
            record.getMessage()
            for record in caplog.records
            if record.name == "vbot.providers.claude_agent" and record.levelno == logging.INFO
        ]
        assert "project=p agent=a session=s model=opus" in initial
        assert "mode=cold reason=no_session images=1 image_base64_bytes=8" in initial
        assert restart is not None and restart in resumed
        assert f"images={len(expected_sizes)} image_base64_bytes={sum(expected_sizes)}" in resumed
        assert image["base64"] not in caplog.text and starts[0].session_id not in caplog.text
        assert len(prompts) == (2 if case == "parked" else 3)
        if case in ("edit", "controls", "missing", "changed"):
            assert starts[1].resume != starts[0].session_id and not file.exists()
        else:
            assert starts[1].resume == starts[0].session_id and starts[1].fork_session
            assert starts[1].resume_session_at == (
                assistant if case in ("direct", "parked") else steer
            )
        if case == "rejected":
            assert (
                len(starts) == 3 and starts[2].resume != starts[0].session_id and not file.exists()
            )
        if case == "parked":
            assert [block["type"] for block in prompts[-1]] == ["tool_result", "text"]
            assert prompts[-1][0]["tool_use_id"] == "call" and prompts[-1][1]["text"] == "steer"
        elif case == "retry":
            assert prompts[-1] == [{"type": "text", "text": ""}]
        else:
            assert prompts[-1] == [{"type": "text", "text": history[-1]["content"]}]
    finally:
        await sessions.aclose()
    assert not list((config / "projects").iterdir())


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
@pytest.mark.parametrize("startup", ["loaded", "crash", "rejected"])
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
        (),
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
            pytest.fail("A restore must not upload its history for a separate token count")

        async def receive_messages(self) -> Any:
            queue: asyncio.Queue[Any] = asyncio.Queue()
            while True:
                yield await queue.get()

        async def disconnect(self) -> None:
            assert asyncio.current_task() is owner[0]

    data = tmp_path / "temporary &!%^"
    data.mkdir()
    link_directory(tmp_path / "alias", data)
    monkeypatch.chdir(tmp_path)
    manager = TemporaryFileManager("alias")
    providers = data / "artifacts" / "temp" / "providers"
    project = config / "projects" / sdk.project_key_for_directory(providers / "claude")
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
        assert prompt_file.parent == providers
        command = SubprocessCLITransport(prompt="", options=configured)._build_command()
        assert f"--system-prompt-file={prompt_file}" in command
        assert not any(
            arg == "--system-prompt" or arg.startswith("--system-prompt=") for arg in command
        )
        assert not any(prompt in argument for argument in command)
        assert len(" ".join(command)) < 32_767
        assert configured.env["DISABLE_AUTOUPDATER"] == "1"
        assert configured.env["CLAUDE_CODE_RESUME_INTERRUPTED_TURN"] == "0"
        assert "CLAUDE_CONFIG_DIR" not in configured.env and configured.session_store is None
        [(transcript, text)] = loaded.items()
        assert transcript.parent == providers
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
        assert f"--resume-session-at={entries[-1]['uuid']}" in command
        if startup == "loaded":
            assert not transcript.exists()
            assert prompt_file.read_text(encoding="utf-8") == prompt
            manager.sweep()
            assert prompt_file.is_file()
            cwd = Path(configured.cwd)
            assert cwd == providers / "claude" and not any(cwd.iterdir())
    finally:
        await native.stop()
    assert not prompt_file.exists()
    assert not transcript.exists()
    assert list(project.iterdir()) == [existing]
    assert existing.read_text(encoding="utf-8") == "unrelated Claude history"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "visible_carrier", [None, "block_start", "assistant", "prior_step", "native_error", "query"]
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

        async def query(self, messages: Any) -> None:
            raise sdk.ProcessError("Synthetic private diagnostic", exit_code=1)

        async def interrupt(self) -> None:
            raise sdk.ProcessError("Already stopped", exit_code=1)

        async def receive_messages(self) -> Any:
            if visible_carrier == "query":
                await asyncio.Future()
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
        if visible_carrier == "query":
            with pytest.raises(ProviderError) as failure:
                await native.send([{"type": "text", "text": "start"}])
            assert failure.value.retryable
            assert "private diagnostic" not in str(failure.value)
            assert failure.value.__context__ is None
            return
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
                        "content": [{"type": "text", "text": "masked result"}],
                    }
                ],
            },
        ]
    finally:
        await registry.aclose()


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
@pytest.mark.parametrize("resolution", ["release", "cancel", "timeout", "close"])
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
        elif resolution == "close":
            async with asyncio.timeout(1):
                await registry.close_sessions({SessionAddress(None, "a", "second")})
            with pytest.raises(ProviderError) as closed:
                await second
            assert not closed.value.retryable
            assert not FakeNative.instances[0].closed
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

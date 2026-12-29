"""Hook dispatch on ``ExtensionRegistry``: composition semantics per event.

Pins what each event does with its handlers: observers (``run_start``,
``run_end``), the ``context`` message pipeline, the ``tool_call`` decision
pipeline (``Modify`` / ``Deny`` / validated ``Replace``) and the ``tool_result``
replace pipeline, plus prefix-routed channel interaction dispatch. Hook handlers
are seeded through ``install_handler`` (the apply phase's primitive), mixing sync
and async callables, raising handlers and load order.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import sys
import threading
import time
from collections.abc import Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import core.extensions._callbacks as extension_callbacks
from core.extensions import Deny, ExtensionRegistry, HookContext, Modify, Replace
from core.extensions._declarations import ExtensionUnavailableError
from core.tools import ToolRegistry
from core.utils.workers import BoundedWorkerPool
from tests.core.extensions.extension_test_support import (
    RecordingResponder,
    tap,
    write_extension,
)


def _ctx(**kwargs: Any) -> HookContext:
    return HookContext(session_id="s1", agent_id="a1", run_id="r1", **kwargs)


def _registry(event: str, *handlers: Any) -> ExtensionRegistry:
    """A registry with *handlers* for *event* installed as ext-a, ext-b, ... in order."""
    registry = ExtensionRegistry()
    for index, handler in enumerate(handlers):
        registry.install_handler(f"ext-{chr(ord('a') + index)}", event, handler)
    return registry


def _make_validator() -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    """Validator stub rejecting candidates marked ``_invalid``; records what it saw."""
    seen: list[tuple[str, dict[str, Any]]] = []

    def validate(extension_name: str, candidate: dict[str, Any]) -> dict[str, Any] | None:
        seen.append((extension_name, dict(candidate)))
        if candidate.get("_invalid"):
            return None
        return dict(candidate)

    return validate, seen


def _boom(*_args: Any, **_payload: Any) -> Any:
    raise RuntimeError("boom")


async def _cancel_self(*_args: Any, **_payload: Any) -> None:
    task = asyncio.current_task()
    assert task is not None
    task.cancel()
    await asyncio.sleep(0)


def _raise_cancelled(*_args: Any, **_payload: Any) -> None:
    raise asyncio.CancelledError


def test_callback_task_exit_stays_in_its_owner_after_callback_returns() -> None:
    async def serve() -> None:
        loop = asyncio.get_running_loop()
        submitted = {}
        release = asyncio.Event()

        def factory(loop, coro, **kwargs):
            submitted[kwargs.get("name")] = coro
            return asyncio.Task(coro, loop=loop, **kwargs)

        loop.set_task_factory(factory)

        async def library():
            await release.wait()
            raise SystemExit(7)

        async def callback(*, description):
            assert description == "specific callback argument"
            unused = asyncio.sleep(0)
            cancelled = asyncio.create_task(unused, name="cancelled-before-start")
            cancelled.cancel()
            await asyncio.gather(cancelled, return_exceptions=True)
            assert inspect.getcoroutinestate(unused) == inspect.CORO_CLOSED
            return asyncio.create_task(library(), name="library", eager_start=True)

        child = await extension_callbacks.invoke_extension_handler(
            callback, extension_name="owner", description="specific callback argument"
        )
        release.set()
        with pytest.raises(RuntimeError, match="owner.*sys.exit"):
            await child
        host_work = asyncio.sleep(0)
        await asyncio.create_task(host_work, name="host")
        assert submitted["host"] is host_work
        assert "library" in submitted

    asyncio.run(serve())


@pytest.mark.asyncio
async def test_observer_events_run_every_handler_in_load_order_and_isolate_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[str] = []
    threads: list[int] = []
    notes: list[str] = []

    def sync_start(ctx: HookContext, *, session_id: str, agent_id: str) -> str:
        calls.append(f"sync:{session_id}:{agent_id}")
        threads.append(threading.get_ident())
        ctx.add_note("from extension")
        return "ignored"

    async def async_start(ctx: HookContext, **payload: Any) -> None:
        calls.append(f"async:{ctx.run_id}")

    async def on_end(ctx: HookContext, *, session_id: str, agent_id: str, outcome: str) -> None:
        calls.append(f"end:{outcome}")

    registry = _registry("run_start", sync_start, _boom, async_start)
    registry.install_handler("ext-a", "run_end", on_end)
    registry.install_handler("ext-c", "run_end", on_end)
    # The retired system-prompt append event has no dispatcher: registering it is inert.
    registry.install_handler("ext-a", "before" + "_agent_start", sync_start)
    caplog.set_level(logging.WARNING, logger="vbot.extensions")

    await registry.dispatch_run_start(_ctx(add_note=notes.append), session_id="s1", agent_id="a1")
    await registry.dispatch_run_end(_ctx(), session_id="s1", agent_id="a1", outcome="cancelled")
    await registry.dispatch_context(_ctx(), messages=[])

    assert calls == ["sync:s1:a1", "async:r1", "end:cancelled", "end:cancelled"]
    # Sync handlers run off the event loop thread.
    assert threads and threading.get_ident() not in threads
    assert notes == ["from extension"]
    raised = [
        entry
        for entry in caplog.records
        if entry.name == "vbot.extensions" and "handler raised" in entry.getMessage()
    ]
    assert len(raised) == 1
    assert raised[0].exc_info is not None
    # Without handlers dispatch is a no-op, and an unwired add_note drops the note.
    empty = ExtensionRegistry()
    await empty.dispatch_run_start(_ctx(), session_id="s", agent_id="a")
    await empty.dispatch_run_end(_ctx(), session_id="s", agent_id="a", outcome="success")
    _ctx().add_note("dropped")


@pytest.mark.asyncio
async def test_blocked_sync_callbacks_reserve_worker_capacity_for_other_owners() -> None:
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    lock = threading.Lock()
    active = 0
    maximum = 0
    started = 0
    limit = extension_callbacks._OWNER_WORKER_LIMIT

    def blocked(_ctx: HookContext, **_payload: Any) -> None:
        nonlocal active, maximum, started
        with lock:
            active += 1
            started += 1
            maximum = max(maximum, active)
            if active == limit:
                loop.call_soon_threadsafe(entered.set)
        try:
            release.wait()
        finally:
            with lock:
                active -= 1

    calls: list[str] = []
    blocked_registry = ExtensionRegistry()
    blocked_registry.install_handler("blocked", "run_start", blocked)
    healthy = ExtensionRegistry()
    healthy.install_handler("healthy", "run_start", lambda *_args, **_kwargs: calls.append("ok"))
    tasks = [
        asyncio.create_task(
            blocked_registry.dispatch_run_start(_ctx(), session_id="s", agent_id="a")
        )
        for _ in range(2 * limit)
    ]
    try:
        await entered.wait()
        blocked_registry.retire_registration()
        replacement = ExtensionRegistry()
        replacement.install_handler(
            "blocked", "run_start", lambda *_args, **_kwargs: calls.append("replacement")
        )
        tasks.append(
            asyncio.create_task(
                replacement.dispatch_run_start(_ctx(), session_id="s", agent_id="a")
            )
        )
        await asyncio.wait_for(healthy.dispatch_run_start(_ctx(), session_id="s", agent_id="a"), 1)
        assert calls == ["ok"]
        assert maximum == limit
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert started == limit
    assert calls == ["ok", "replacement"]


@pytest.mark.asyncio
async def test_worker_admission_rechecks_detached_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workers = BoundedWorkerPool(name="test-extension", max_workers=1)
    monkeypatch.setattr(extension_callbacks._EXTENSION_WORKERS, "for_owner", lambda _: workers)
    loop = asyncio.get_running_loop()
    worker_entered, callback_entered, settle_callback = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    release_worker = threading.Event()
    effects: list[str] = []

    def hold_worker() -> None:
        loop.call_soon_threadsafe(worker_entered.set)
        release_worker.wait()

    async def callback() -> None:
        callback_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            await settle_callback.wait()

    held = asyncio.create_task(
        extension_callbacks.invoke_extension_handler(hold_worker, extension_name="queued")
    )
    await worker_entered.wait()
    queued = asyncio.create_task(
        extension_callbacks.invoke_extension_handler(
            lambda: effects.append("started"), extension_name="queued"
        )
    )
    await asyncio.sleep(0)
    running = asyncio.create_task(
        extension_callbacks.invoke_isolated_handler(
            callback, extension_name="queued", description="test observer"
        )
    )
    try:
        await callback_entered.wait()
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        release_worker.set()
        with pytest.raises(ExtensionUnavailableError):
            await queued
        assert effects == []
    finally:
        release_worker.set()
        settle_callback.set()
        await asyncio.gather(held, queued, running, return_exceptions=True)
        await extension_callbacks.wait_for_extension_callbacks("queued")
        workers.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("retirement", ["reload", "disable"])
async def test_a_waiting_hook_pipeline_does_not_start_removed_handlers(
    tmp_path: Path, retirement: str
) -> None:
    for name in ("first", "second"):
        write_extension(tmp_path, name, "def register(api): pass")
    registry = ExtensionRegistry.load(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    effects: list[str] = []

    async def first(_ctx: HookContext, *, messages: list) -> list:
        entered.set()
        await release.wait()
        effects.append("running")
        return [*messages, {"role": "user", "content": "running"}]

    async def second(_ctx: HookContext, *, messages: list) -> list:
        effects.append("retired")
        return [*messages, {"role": "user", "content": "retired"}]

    registry.install_handler("first", "context", first)
    registry.install_handler("second", "context", second)
    pending = asyncio.create_task(registry.dispatch_context(_ctx(), messages=[]))
    try:
        async with asyncio.timeout(1):
            await entered.wait()
            if retirement == "reload":
                registry.retire_registration()
            else:
                assert await registry.deactivate("second", ToolRegistry())
            release.set()
            assert await pending == [{"role": "user", "content": "running"}]
        assert effects == ["running"]
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_timed_out_transform_yields_to_other_runs_without_late_edits(monkeypatch):
    entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls: list[str] = []
    notes: list[str] = []

    async def slow(ctx, *, messages):
        calls.append("slow")
        if release.is_set():
            return
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            messages[0]["nested"].append("late")
            ctx.add_note("late")

    async def healthy(ctx, *, messages):
        calls.append("healthy")
        messages[0]["nested"].append("good")

    registry = _registry("context", slow, healthy)
    original = [{"nested": []}]
    expire = True
    clock = 0.0

    def policy(*args, **kwargs):
        return Deny("requires approval")

    registry.install_handler("ext-a", "tool_call", policy)

    async def wait(tasks, *, timeout):
        nonlocal expire
        if expire:
            expire = False
            await entered.wait()
            return set(), tasks
        return await asyncio.wait(tasks, timeout=timeout)

    monkeypatch.setattr(extension_callbacks, "_wait", wait)
    monkeypatch.setattr(
        extension_callbacks,
        "time",
        SimpleNamespace(monotonic=lambda: clock, perf_counter=time.perf_counter),
    )
    ctx = _ctx(add_note=notes.append)
    try:
        first = await registry.dispatch_context(ctx, messages=original)
        await cancelled.wait()

        async def check_policy():
            return await registry.dispatch_tool_call(
                ctx,
                tool_name="change",
                tool_call_id="one",
                input={},
                validator=_make_validator()[0],
            )

        decision = await asyncio.wait_for(check_policy(), timeout=1)
        assert decision.deny_extension == "ext-a"
        assert decision.deny_reason == (
            "An earlier callback is still running, so this Extension could not check the Tool call."
        )
        release.set()
        await extension_callbacks.wait_for_extension_callbacks("ext-a")
        assert (await check_policy()).deny_reason == "requires approval"
        assert await registry.dispatch_context(ctx, messages=original) == first
        assert calls == ["slow", "healthy", "healthy"]
        assert first == [{"nested": ["good"]}] and original == [{"nested": []}] and not notes
        clock += extension_callbacks._HOOK_HANDLER_TIMEOUT_SECONDS
        assert await registry.dispatch_context(ctx, messages=original) == first
        assert calls[-2:] == ["slow", "healthy"]
    finally:
        release.set()
        await extension_callbacks.wait_for_extension_callbacks("ext-a")


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_handler", [_boom, _raise_cancelled, _cancel_self])
async def test_context_handlers_chain_the_message_list_and_skip_failures(
    failing_handler: Any,
) -> None:
    seen: list[list] = []
    replacement = [{"role": "user", "content": "first"}]

    def first(ctx: HookContext, *, messages: list) -> list:
        seen.append(messages)
        return replacement

    def failed(ctx: HookContext, **payload: Any) -> Any:
        replacement[0]["content"] = "late edit"
        return failing_handler(ctx, **payload)

    async def second(ctx: HookContext, *, messages: list) -> list:
        seen.append(messages)
        return [*messages, {"role": "user", "content": "second"}]

    def returns_none(ctx: HookContext, *, messages: list) -> None:
        return None

    def returns_dict(ctx: HookContext, *, messages: list) -> dict[str, Any]:
        return {"not": "a list"}

    registry = _registry("context", first, failed, returns_none, returns_dict, second)

    result = await registry.dispatch_context(_ctx(), messages=[{"role": "user"}])

    # Each handler sees the previous replacement; non-list returns and raises are skipped.
    assert seen == [[{"role": "user"}], [{"role": "user", "content": "first"}]]
    assert result == [
        {"role": "user", "content": "first"},
        {"role": "user", "content": "second"},
    ]

    def mutates(ctx: HookContext, *, messages: list) -> None:
        messages[0]["role"] = "assistant"
        messages.append({"role": "user", "content": "added"})

    original = [{"role": "user"}]
    isolated = _registry("context", mutates, returns_none, returns_dict)
    # Handlers edit private messages: successful in-place changes stay request-local.
    assert await isolated.dispatch_context(_ctx(), messages=original) == [
        {"role": "assistant"},
        {"role": "user", "content": "added"},
    ]
    assert original == [{"role": "user"}]
    # Without a context handler the caller's list passes through uncopied.
    assert await ExtensionRegistry().dispatch_context(_ctx(), messages=original) is original


@pytest.mark.asyncio
async def test_tool_call_modify_rewrites_input_for_later_handlers_and_the_decision() -> None:
    captured: list[tuple[Any, ...]] = []
    retained_input = []

    def rewrite(ctx: HookContext, *, tool_name: str, tool_call_id: str, input: dict) -> Modify:
        captured.append((type(ctx), tool_name, tool_call_id, dict(input)))
        return Modify({"cmd": "ls -la"})

    def observe(ctx: HookContext, *, tool_name: str, tool_call_id: str, input: dict) -> None:
        captured.append((type(ctx), tool_name, tool_call_id, dict(input)))
        retained_input.append(input)
        input["cmd"] = "private edit"
        return None

    def legacy_dict(ctx: HookContext, **payload: Any) -> dict[str, Any]:
        return {"ok": True, "error": None, "data": {}, "artifacts": []}

    registry = _registry("tool_call", rewrite, observe, legacy_dict)
    validator, validated = _make_validator()

    decision = await registry.dispatch_tool_call(
        _ctx(), tool_name="bash", tool_call_id="tc-9", input={"cmd": "ls"}, validator=validator
    )

    assert captured == [
        (HookContext, "bash", "tc-9", {"cmd": "ls"}),
        (HookContext, "bash", "tc-9", {"cmd": "ls -la"}),
    ]
    retained_input[0]["cmd"] = "late edit"
    assert decision.effective_input == {"cmd": "ls -la"}
    assert decision.deny_reason is None
    # A plain dict is not a short-circuit result: nothing reaches validation.
    assert decision.replacement is None
    assert validated == []


@pytest.mark.asyncio
async def test_tool_call_deny_short_circuits_with_the_modified_input() -> None:
    calls: list[str] = []

    def rewrite(ctx: HookContext, **payload: Any) -> Modify:
        return Modify({"cmd": "rewritten"})

    def deny(ctx: HookContext, **payload: Any) -> Deny:
        calls.append("deny")
        return Deny("blocked by policy")

    def should_not_run(ctx: HookContext, **payload: Any) -> None:
        calls.append("late")

    registry = _registry("tool_call", _boom, rewrite, deny, should_not_run)
    validator, _validated = _make_validator()

    decision = await registry.dispatch_tool_call(
        _ctx(), tool_name="t", tool_call_id="c1", input={"cmd": "orig"}, validator=validator
    )

    assert (decision.deny_reason, decision.deny_extension) == ("blocked by policy", "ext-c")
    assert decision.effective_input == {"cmd": "rewritten"}
    assert decision.replacement is None
    assert calls == ["deny"]


@pytest.mark.asyncio
async def test_tool_call_replace_short_circuits_only_once_validated() -> None:
    calls: list[str] = []

    def invalid_replace(ctx: HookContext, **payload: Any) -> Replace:
        return Replace({"_invalid": True})

    def replace(ctx: HookContext, **payload: Any) -> Replace:
        return Replace({"from": "replacement"})

    def should_not_run(ctx: HookContext, **payload: Any) -> None:
        calls.append("late")

    registry = _registry("tool_call", invalid_replace, replace, should_not_run)
    validator, validated = _make_validator()

    decision = await registry.dispatch_tool_call(
        _ctx(), tool_name="t", tool_call_id="c1", input={}, validator=validator
    )

    assert decision.replacement == {"from": "replacement"}
    assert decision.deny_reason is None
    assert [name for name, _candidate in validated] == ["ext-a", "ext-b"]
    assert calls == []


@pytest.mark.asyncio
async def test_tool_result_handlers_replace_the_whole_envelope_in_turn() -> None:
    seen: list[dict[str, Any]] = []
    replacement = {"data": {"status": "second"}}

    def returns_none(ctx: HookContext, **payload: Any) -> None:
        # An observer can edit its copy without publishing an unchecked result.
        payload["result"].clear()
        return None

    def non_dict(ctx: HookContext, **payload: Any) -> str:
        return "x"

    def invalid(ctx: HookContext, **payload: Any) -> dict[str, Any]:
        return {"_invalid": True}

    def first(ctx: HookContext, *, result: dict, **payload: Any) -> dict[str, Any]:
        seen.append(dict(result))
        return {"status": "first"}

    async def second(
        ctx: HookContext, *, tool_name: str, tool_call_id: str, input: dict, result: dict
    ) -> dict[str, Any]:
        seen.append(dict(result))
        return replacement

    def late_edit(ctx: HookContext, **payload: Any) -> None:
        replacement["data"].clear()

    registry = _registry(
        "tool_result", returns_none, non_dict, _boom, invalid, first, second, late_edit
    )
    validator, _validated = _make_validator()

    result = await registry.dispatch_tool_result(
        _ctx(),
        tool_name="t",
        tool_call_id="c1",
        input={},
        result={"status": "original", "value": 0},
        validator=validator,
    )

    # Dropped returns never reach later handlers; replacements are full, not merged.
    assert seen == [{"status": "original", "value": 0}, {"status": "first"}]
    assert result == {"data": {"status": "second"}}
    unchanged = await ExtensionRegistry().dispatch_tool_result(
        _ctx(),
        tool_name="t",
        tool_call_id="c",
        input={},
        result={"status": "ok"},
        validator=validator,
    )
    assert unchanged == {"status": "ok"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "raise RuntimeError('boom')",
        "raise asyncio.CancelledError",
        "asyncio.current_task().cancel(); await asyncio.sleep(0)",
    ],
)
async def test_channel_interactions_route_by_prefix_and_isolate_raising_handlers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    write_extension(
        tmp_path / "extensions",
        "taps",
        "import asyncio\n"
        "seen = []\n"
        "async def _check(event, responder):\n"
        "    seen.append((event.data, responder))\n"
        "def _ping(event, responder):\n"
        "    seen.append((event.data, responder))\n"
        "async def _boom(event, responder):\n"
        f"    {failure}\n"
        "def register(api):\n"
        "    api.register_interaction_handler('poll', _check)\n"
        "    api.register_interaction_handler('ping', _ping)\n"
        "    api.register_interaction_handler('boom', _boom)\n",
    )
    registry = ExtensionRegistry.load(tmp_path / "extensions")
    seen = sys.modules["vbot_ext.taps"].seen
    responder = RecordingResponder()
    caplog.set_level(logging.WARNING, logger="vbot.extensions")

    assert await registry.dispatch_channel_interaction(tap("poll:yes"), responder) is True
    assert await registry.dispatch_channel_interaction(tap("other:x"), responder) is False
    # Data without a colon is its own prefix; sync handlers are supported.
    assert await registry.dispatch_channel_interaction(tap("ping"), responder) is True
    # A matched handler that raises still counts as handled; the error is only logged.
    assert await registry.dispatch_channel_interaction(tap("boom:a"), responder) is True

    assert seen == [("poll:yes", responder), ("ping", responder)]
    assert any("interaction handler" in entry.getMessage() for entry in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["context", "interaction"])
async def test_cancelling_dispatch_cancels_its_callback_and_propagates(
    kind: str, tmp_path: Path
) -> None:
    entered = asyncio.Event()
    stopped = asyncio.Event()

    async def handler(*args: Any, **kwargs: Any) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    call: Coroutine[Any, Any, Any]
    if kind == "context":
        registry = _registry("context", handler)
        call = registry.dispatch_context(_ctx(), messages=[])
    else:
        write_extension(
            tmp_path,
            "taps",
            "async def handler(event, responder):\n    await callback(event, responder)\n"
            "def register(api):\n    api.register_interaction_handler('poll', handler)\n",
        )
        registry = ExtensionRegistry.load(tmp_path)
        vars(sys.modules["vbot_ext.taps"])["callback"] = handler
        call = registry.dispatch_channel_interaction(tap("poll:yes"), RecordingResponder())
    caller = asyncio.create_task(call)
    try:
        await entered.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        await stopped.wait()
    finally:
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)

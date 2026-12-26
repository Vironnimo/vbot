"""Live Extension deactivation: disable applied without a restart.

Covers ``ExtensionRegistry.deactivate``: a loaded Extension's hooks, Tools,
Commands and interaction prefixes stop working, its shutdown handlers fire once
and its record reads as disabled, while a name that is unknown or already
disabled is a clean no-op. Session owners are quiesced before capabilities go,
and a retired registration cannot hand out stale Session work.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

import core.extensions._callbacks as extension_callbacks
from core.chat import CommandDispatcher
from core.extensions import ExtensionRegistry, PreparedSessionDelivery
from core.extensions.extensions import SessionCapabilityExpiredError, SessionRequestContext
from core.extensions.operations import ExtensionHost
from core.runs import ChatRunManager, RunExecutionOwner
from core.sessions import SessionAddress, TemporarySessionBinding
from core.tools import ToolRegistry
from core.tools.tools import ToolNotFoundError
from tests.core.extensions.extension_test_support import (
    RecordingResponder,
    fire_run_start,
    marker_lines,
    record,
    tap,
    tool_context,
    write_extension,
)

# A Session owner whose callbacks wait on module-level gates.
_SESSION_OWNER_SOURCE = (
    "import asyncio\n"
    "entered = asyncio.Event()\n"
    "release = asyncio.Event()\n"
    "passed = asyncio.Event()\n"
    "async def _gate(*_args, **_kwargs):\n"
    "    entered.set()\n"
    "    await release.wait()\n"
    "    passed.set()\n"
    "async def _before_request(*_args):\n"
    "    from core.extensions.extensions import PreparedSessionDelivery\n"
    "    await _gate()\n"
    "    return PreparedSessionDelivery('receipt', 'hash', ('entry',), '1')\n"
    "def register(api):\n"
    "    api.register_session_tool('owned_tool', 'test-sentinel', {'type': 'object'},"
    " lambda *_: {})\n"
    "    api.register_session_runtime(\n"
    "        before_request=_before_request,\n"
    "        before_tool_call=_gate,\n"
    "        before_model_request=_gate,\n"
    "        acknowledge_delivery=_gate,\n"
    "        reconcile_tool_batch=_gate,\n"
    "        run_finished=_gate,\n"
    "        input_policy=_gate,\n"
    "        quiesce=_gate,\n"
    "    )\n"
)


def _live_extension_source(marker: Path) -> str:
    """Extension using every live effect deactivation must stop."""
    return (
        "import pathlib\n"
        "from core.chat import CommandOutcome\n"
        "from core.tools import tool_success\n"
        f"_MARKER = pathlib.Path({str(marker)!r})\n"
        "def _write(tag):\n"
        "    with _MARKER.open('a', encoding='utf-8') as fh:\n"
        "        fh.write(tag + '\\n')\n"
        "def _tool(context, arguments):\n"
        "    return tool_success({})\n"
        "async def _tap(event, responder):\n"
        "    await responder.answer('live')\n"
        "def register(api):\n"
        "    api.on('run_start', lambda ctx, **payload: _write('fired'))\n"
        "    api.register_tool('ext_echo', 'desc', {'type': 'object'}, _tool)\n"
        # A built-in already owns "read": this copy is skipped and must stay unowned.
        "    api.register_tool('read', 'shadow', {'type': 'object'}, _tool)\n"
        "    api.register_command('workflow', 'desc', lambda context, argument: "
        "CommandOutcome(command='workflow'))\n"
        "    api.register_interaction_handler('poll', _tap)\n"
        "    api.on_shutdown(lambda: _write('shutdown'))\n"
    )


def test_deactivate_stops_every_live_effect_exactly_once(tmp_path: Path) -> None:
    root = tmp_path / "extensions"
    marker = tmp_path / "live.txt"
    write_extension(root, "live", _live_extension_source(marker))
    write_extension(root, "dormant", _live_extension_source(tmp_path / "dormant.txt"))
    registry = ExtensionRegistry.load(root, disabled={"dormant"})
    tools = ToolRegistry()

    # Sharing the callable does not give the skipped declaration ownership.
    builtin_read = sys.modules["vbot_ext.live"]._tool
    tools.register("read", "builtin read", {"type": "object"}, builtin_read)
    registry.apply_tools(tools)
    dispatcher = CommandDispatcher(ChatRunManager())
    registry.apply_commands(dispatcher)
    before = RecordingResponder()
    fire_run_start(registry)
    assert asyncio.run(registry.dispatch_channel_interaction(tap("poll:yes"), before)) is True
    assert before.answers == ["live"]
    assert tools.provider_definitions(["ext_echo"]) != []
    assert dispatcher.prepare("/workflow") is not None

    assert asyncio.run(registry.deactivate("live", tools, dispatcher)) is True

    fire_run_start(registry)
    after = RecordingResponder()
    assert asyncio.run(registry.dispatch_channel_interaction(tap("poll:yes"), after)) is False
    assert after.answers == []
    assert [tool.name for tool in tools.list_tools()] == ["read"]
    assert tools.get("read").handler is builtin_read
    assert tools.provider_definitions(["ext_echo"]) == []
    # A run still referencing the removed Tool hits the normal unknown-Tool path.
    with pytest.raises(ToolNotFoundError):
        asyncio.run(tools.dispatch(tool_context("ext_echo", tmp_path), {}))
    assert dispatcher.prepare("/workflow") is None
    live = record(registry, "live")
    assert live.status == "disabled"
    assert (live.declarations.tools, live.declarations.hooks) == ([], {})
    assert "live" not in registry.loaded_extension_names()
    # Deactivating again, an unknown name or a boot-disabled one changes nothing.
    assert asyncio.run(registry.deactivate("live", tools)) is False
    assert asyncio.run(registry.deactivate("does_not_exist", tools)) is False
    assert asyncio.run(registry.deactivate("dormant", tools)) is False
    assert record(registry, "dormant").status == "disabled"
    assert marker_lines(marker) == ["fired", "shutdown"]


@pytest.mark.asyncio
@pytest.mark.parametrize("drain", ["settles", "exceeds_deadline", "fails", "cancels"])
async def test_deactivate_quiesces_before_removing_capabilities_and_retires_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    drain: str,
) -> None:
    if drain == "exceeds_deadline":
        monkeypatch.setattr(extension_callbacks, "_LIFECYCLE_HANDLER_TIMEOUT_SECONDS", 0.05)
    source = _SESSION_OWNER_SOURCE
    if drain in {"fails", "cancels"}:
        failure = "RuntimeError('drain failed')" if drain == "fails" else "asyncio.CancelledError"
        source = source.replace("    passed.set()", f"    passed.set()\n    raise {failure}")
    write_extension(tmp_path / "extensions", "owned", source)
    registry = ExtensionRegistry.load(tmp_path / "extensions")
    tools = ToolRegistry()
    registry.apply_tools(tools)
    gates = sys.modules["vbot_ext.owned"]

    async def sample(*_args: object) -> dict[str, object]:
        return {}

    def host(**owner: Any) -> ExtensionHost:
        return ExtensionHost(
            data_dir=tmp_path,
            sample=sample,
            resolve_agent=lambda *_: None,
            resolve_tool_agent=lambda context: None,
            store_attachment=lambda *_: None,
            resolve_credential=lambda _: "",
            set_credential=lambda *_: None,
            **owner,
        )

    registry.bind_host(host(for_owner=lambda identity: host()))
    identity = registry.registration_identity("owned")
    registry.host_for(identity)

    deactivation = asyncio.create_task(registry.deactivate("owned", tools))
    await gates.entered.wait()
    assert tools.get("owned_tool").name == "owned_tool"

    if drain != "exceeds_deadline":
        gates.release.set()
        assert await deactivation is True
        if drain != "settles":
            assert "quiesce failed" in caplog.text
    else:
        # A drain past its deadline no longer holds deactivation. It keeps running:
        # cancelling it could stop it before it cancels the owner's Runs.
        assert await deactivation is True
        assert not gates.passed.is_set()
        assert "quiesce timed out" in caplog.text
        gates.release.set()
    await asyncio.wait_for(gates.passed.wait(), 1)
    with pytest.raises(ValueError, match="no longer current"):
        registry.host_for(identity)
    assert registry._owner_hosts == {}  # noqa: SLF001 - the cached owner host must be dropped
    with pytest.raises(ToolNotFoundError):
        tools.get("owned_tool")


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["owner", "caller"])
async def test_required_session_callback_isolates_local_cancellation_and_settles_on_stop(
    tmp_path, source
):
    code = _SESSION_OWNER_SOURCE.replace(
        "    await _gate()\n    return",
        "    entered.set()\n"
        "    try:\n"
        + (
            "        raise asyncio.CancelledError\n"
            if source == "owner"
            else "        await asyncio.Future()\n"
        )
        + "    finally:\n        passed.set()\n        await release.wait()\n"
        "    return",
    )
    write_extension(tmp_path / "extensions", "owned", code)
    registry = ExtensionRegistry.load(tmp_path / "extensions")
    tools = ToolRegistry()
    registry.apply_tools(tools)
    gates = sys.modules["vbot_ext.owned"]
    binding = type(
        "Binding", (), {"owner_name": "owned", "config": {"tool_access": {"mode": "all"}}}
    )()
    context = SessionRequestContext(binding, "run", "agent", "session")
    caller = asyncio.create_task(registry.dispatch_session_before_request(binding, tools, context))
    try:
        await gates.entered.wait()
        if source == "caller":
            caller.cancel()
        await gates.passed.wait()
        assert not caller.done()
        gates.release.set()
        if source == "owner":
            with pytest.raises(RuntimeError, match="cancelled itself"):
                await caller
        else:
            with pytest.raises(asyncio.CancelledError):
                await caller
    finally:
        gates.release.set()
        await asyncio.gather(caller, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary", ["request", "model", "tool", "acknowledge", "batch", "finished", "input"]
)
async def test_session_callbacks_reject_retirement_during_and_before_dispatch(
    tmp_path: Path,
    boundary: str,
) -> None:
    write_extension(tmp_path / "extensions", "owned", _SESSION_OWNER_SOURCE)
    registry = ExtensionRegistry.load(tmp_path / "extensions")
    tools = ToolRegistry()
    registry.apply_tools(tools)
    gates = sys.modules["vbot_ext.owned"]
    binding = TemporarySessionBinding(
        SessionAddress(None, "agent", "session"),
        "generation",
        "owned",
        "group",
        "participant",
        {"tool_access": {"mode": "all"}},
    )
    context = SessionRequestContext(binding, "run", "agent", "session")
    owner = RunExecutionOwner("owned", "group", "participant", "generation", "epoch")
    policy = registry.session_input_policy(registry.registration_identity("owned"), tools)
    assert policy is not None

    async def dispatch() -> None:
        if boundary == "request":
            await registry.dispatch_session_before_request(binding, tools, context)
        elif boundary == "model":
            await registry.dispatch_session_before_model_request(binding, tools, context)
        elif boundary == "tool":
            await registry.dispatch_session_before_tool_call(
                binding, tools, context, tool_name="owned_tool", tool_call_id="call"
            )
        elif boundary == "acknowledge":
            delivery = PreparedSessionDelivery("receipt", "hash", ("entry",), "1")
            await registry.acknowledge_session_delivery(binding, tools, context, delivery)
        elif boundary == "batch":
            await registry.reconcile_session_tool_batch(binding, tools, context, (), (), True)
        elif boundary == "finished":
            await registry.dispatch_session_run_finished(binding, tools, context, "success")
        else:
            assert boundary == "input"
            await policy(binding, owner, "check", "input", None)

    pending = asyncio.create_task(dispatch())
    await gates.entered.wait()
    registry.retire_registration()
    gates.release.set()

    with pytest.raises(SessionCapabilityExpiredError):
        await pending
    gates.entered.clear()
    with pytest.raises(SessionCapabilityExpiredError):
        await dispatch()
    assert not gates.entered.is_set()

"""WhatsApp: the self-chat adapter over its private Node bridge pipe."""

from __future__ import annotations

import asyncio
import gc
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from core.attachments import AttachmentStore, AttachmentTooLargeError
from core.channels.adapter import FileData, ReplyPlanFacts
from core.channels.config import ChannelError, ExpiredMediaError

from .channels_test_support import wait_until
from .engine_test_support import FakeTransport, connect, make_completed_run, settle_replies
from .network_test_support import FakeBridge, make_adapter

pytestmark = pytest.mark.usefixtures("channel_data_directory")


async def start_bridge(
    adapter: Any, bridge: FakeBridge, monkeypatch: pytest.MonkeyPatch
) -> asyncio.Task[None]:
    """Run the adapter's connection loop on ``bridge`` until it reports connected."""
    monkeypatch.setattr("core.channels.whatsapp.bridge_ready", lambda _: True)
    monkeypatch.setattr("core.channels.whatsapp.node_executable", lambda: "node")
    monkeypatch.setattr(
        "core.channels.whatsapp.asyncio.create_subprocess_exec", AsyncMock(return_value=bridge)
    )
    listener = asyncio.create_task(adapter.start())
    await wait_until(
        lambda: (
            listener.done() or adapter.pairing_status()["state"] in {"connected", "account_choice"}
        ),
        timeout=5,
    )
    return listener


async def stop_bridge(adapter: Any, listener: asyncio.Task[None], *pending: Any) -> None:
    for task in (listener, *pending):
        task.cancel()
    await asyncio.gather(listener, *pending, return_exceptions=True)
    await adapter.stop()


@pytest.mark.asyncio
async def test_start_requires_installed_support_and_stops_cleanly(tmp_path: Path) -> None:
    adapter = make_adapter(tmp_path, "whatsapp", connected=False).adapter

    with pytest.raises(ChannelError, match="Install WhatsApp support") as error:
        await adapter.start()

    assert not error.value.retryable
    await adapter.stop()
    assert adapter.pairing_status() == {"state": "starting", "qr_image": None}


@pytest.mark.asyncio
async def test_sends_only_to_the_self_chat_with_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = make_adapter(
        tmp_path,
        "whatsapp",
        connected=False,
        attachment_store=AttachmentStore(tmp_path, max_size_bytes=4),
    ).adapter
    bridge = FakeBridge()
    listener = await start_bridge(adapter, bridge, monkeypatch)
    try:
        with pytest.raises(ChannelError):
            await adapter.send("hello", "123@s.whatsapp.net")
        valid = FileData("note.txt", "text/plain", b"test")
        oversized = FileData("large.txt", "text/plain", b"large")
        with pytest.raises(ChannelError) as error:
            await adapter.send("hello", "self", files=[valid, oversized])
        assert not error.value.possibly_delivered and not error.value.retryable
        assert bridge.requests == []
        # Another outbound message must not separate the caption from its file.
        await asyncio.gather(
            adapter.send("hello", "self", files=[valid]),
            adapter.send("later", "self"),
        )
        assert bridge.requests == [
            {
                "action": "send",
                "target": "self",
                "text": "hello",
                "id": "1",
                "account": bridge.account,
            },
            {
                "action": "send",
                "target": "self",
                "file": {"name": "note.txt", "mimetype": "text/plain", "data": "dGVzdA=="},
                "id": "2",
                "account": bridge.account,
            },
            {
                "action": "send",
                "target": "self",
                "text": "later",
                "id": "3",
                "account": bridge.account,
            },
        ]
    finally:
        await stop_bridge(adapter, listener)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["disconnect_after_commit", "activation_pipe"])
async def test_committed_account_transfer_resumes_after_a_connection_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    adapter = make_adapter(tmp_path, "whatsapp", connected=False).adapter
    channel, old_account = adapter._config.id, "1" * 64
    accounts = adapter._state.whatsapp
    route = accounts.connect(channel, old_account).route
    bridge = FakeBridge()
    listener = await start_bridge(adapter, bridge, monkeypatch)
    try:
        status = adapter.pairing_status()
        assert status["state"] == "account_choice"
        assert not bridge.activations
        with pytest.raises(ChannelError):
            await adapter.select_account(choice="transfer", confirmation="stale")
        if failure == "disconnect_after_commit":
            run = adapter._state.run_async

            async def disconnect_after(*args: Any, **kwargs: Any) -> Any:
                result = await run(*args, **kwargs)
                bridge.emit({"event": "closed"})
                await wait_until(listener.done)
                return result

            monkeypatch.setattr(adapter._state, "run_async", disconnect_after)
        else:
            monkeypatch.setattr(bridge.stdin, "write", Mock(side_effect=BrokenPipeError))
            monkeypatch.setattr(bridge, "kill", bridge.stdout.feed_eof, raising=False)
        await adapter.select_account(choice="transfer", confirmation=status["confirmation"])
        assert adapter.pairing_status() == {"state": "disconnected", "qr_image": None}
        assert accounts.connect(channel, bridge.account).route == route
        assert accounts.connect(channel, old_account).route is None
    finally:
        await stop_bridge(adapter, listener)


@pytest.mark.asyncio
async def test_self_chat_keeps_embedded_quotes_separate_from_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = make_adapter(tmp_path, "whatsapp", connected=False)
    bridge = FakeBridge()
    listener = await start_bridge(h.adapter, bridge, monkeypatch)
    try:
        location = {"latitude": 0, "longitude": -2.5, "name": "Cafe", "address": "West, 6"}
        document = {"filename": "plan.pdf", "caption": "Final"}
        secret = {"filename": "plan.pdf", "caption": "Key\nghp_" + ("AbCdEf0123456789" * 3)[:36]}
        for i, quote in enumerate((None, "Monday", "Friday", location, document, secret)):
            await h.adapter.handle_event(
                {"account": bridge.account, "id": str(i), "text": "This", "quote": quote}
            )
            await h.drain(h.adapter.reply_target)
        await h.adapter.handle_event({"account": bridge.account, "id": "pin", "location": location})
        await h.drain(h.adapter.reply_target)
        bodies = [call.args[1] for call in h.trigger.await_args_list]
        assert bodies[0] == bodies[5] == "This"
        assert '"Monday"' in bodies[1] and '"Friday"' in bodies[2]
        assert all(body.startswith("This") for body in bodies[:-1])
        assert json.loads(bodies[3].split("[quoted-message] ")[1]) == location
        assert json.loads(bodies[4].split("[quoted-message] ")[1]) == document
        assert json.loads(bodies[6].removeprefix("[location] ")) == location
    finally:
        await stop_bridge(h.adapter, listener)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("media_expired", ExpiredMediaError),
        ("media_too_large", AttachmentTooLargeError),
        ("operation_failed", ChannelError),
    ],
)
async def test_bridge_download_failure_preserves_the_media_category(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, expected: type[Exception]
) -> None:
    adapter = make_adapter(tmp_path, "whatsapp", connected=False).adapter
    bridge = FakeBridge(answer=False)
    listener = await start_bridge(adapter, bridge, monkeypatch)
    pending = asyncio.create_task(adapter.download({"id": "photo"}))
    try:
        await bridge.written.wait()
        bridge.emit({"id": bridge.requests[0]["id"], "ok": False, "error": code})
        with pytest.raises(expected) as error:
            await pending
        assert type(error.value) is expected
        assert not getattr(error.value, "retryable", False)
    finally:
        await stop_bridge(adapter, listener, pending)


@pytest.mark.asyncio
async def test_reader_resolves_worker_requests_and_propagates_worker_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = make_adapter(tmp_path, "whatsapp", connected=False).adapter
    bridge = FakeBridge()

    async def handle(event: dict[str, Any]) -> None:
        # The ingress worker waits on a bridge reply the reader must still deliver.
        assert (await adapter.call_bridge({"action": "send"}))["ok"]
        raise ChannelError("worker failed")

    adapter.handle_event = handle
    listener = await start_bridge(adapter, bridge, monkeypatch)
    try:
        bridge.emit({"event": "message", "id": "first", "account": bridge.account})
        with pytest.raises(ChannelError, match="worker failed"):
            await asyncio.wait_for(listener, timeout=2)
        assert adapter._pending == {}
    finally:
        await stop_bridge(adapter, listener)


@pytest.mark.asyncio
@pytest.mark.parametrize("possibly_delivered", [False, True])
async def test_bridge_failures_preserve_delivery_uncertainty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, possibly_delivered: bool
) -> None:
    adapter = make_adapter(tmp_path, "whatsapp", connected=False).adapter
    bridge = FakeBridge(answer=False)
    listener = await start_bridge(adapter, bridge, monkeypatch)
    sending = asyncio.create_task(adapter.send("hello", "self"))
    try:
        async with asyncio.timeout(2):
            await bridge.written.wait()
            bridge.emit(
                {
                    "id": bridge.requests[0]["id"],
                    "ok": False,
                    "possibly_delivered": possibly_delivered,
                }
            )
            with pytest.raises(ChannelError) as error:
                await sending
        assert error.value.possibly_delivered is possibly_delivered
        assert not error.value.retryable
        assert len(bridge.requests) == 1
        assert adapter._pending == {}
    finally:
        await stop_bridge(adapter, listener, sending)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["send_queue", "write_queue", "draining", "response", "partial"])
async def test_bridge_timeout_only_retries_a_wholly_unsent_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    adapter = make_adapter(tmp_path, "whatsapp", connected=False).adapter
    bridge = FakeBridge(answer=stage != "response")
    monkeypatch.setattr(bridge, "kill", bridge.stdout.feed_eof, raising=False)
    listener = await start_bridge(adapter, bridge, monkeypatch)
    if stage == "send_queue":
        monkeypatch.setattr(adapter._send_lock, "acquire", AsyncMock(side_effect=TimeoutError))
    elif stage == "draining":
        bridge.stdin.drain = AsyncMock(side_effect=TimeoutError)
    elif stage == "response":
        monkeypatch.setattr("core.channels.whatsapp._BRIDGE_TIMEOUT", 0)
    else:
        failures = [None, TimeoutError] if stage == "partial" else [TimeoutError]
        monkeypatch.setattr(adapter._write_lock, "acquire", AsyncMock(side_effect=failures))
        monkeypatch.setattr(adapter._write_lock, "release", Mock())
    try:
        with pytest.raises(ChannelError) as error:
            await adapter.send("hello", "self", files=[FileData("test.txt", "text/plain", b"x")])
        unsent = stage in {"send_queue", "write_queue"}
        assert error.value.retryable is unsent
        assert error.value.possibly_delivered is not unsent
        assert len(bridge.requests) == (0 if unsent else 1)
        assert adapter._pending == {}
        if stage in {"draining", "response"}:
            # The old write remains uncertain. The serial bridge must restart so
            # the next send cannot queue behind the hung command indefinitely.
            with pytest.raises(ChannelError) as disconnected:
                await asyncio.wait_for(listener, timeout=2)
            assert disconnected.value.retryable
            assert not adapter.connection_status()["connected"]
        else:
            assert adapter.connection_status()["connected"]
    finally:
        await stop_bridge(adapter, listener)


@pytest.mark.asyncio
async def test_logout_fails_pending_calls_without_leaving_pairing_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = make_adapter(tmp_path, "whatsapp", connected=False).adapter
    bridge = FakeBridge(answer=False)
    listener = await start_bridge(adapter, bridge, monkeypatch)
    route = adapter.reply_target
    sending = asyncio.create_task(adapter.call_bridge({"action": "send"}))
    try:
        async with asyncio.timeout(2):
            await bridge.written.wait()
            bridge.emit({"event": "closed", "reason": "logged_out"})
            done, _ = await asyncio.wait((sending,), timeout=0.1)
            assert sending in done
            with pytest.raises(ChannelError) as error:
                await sending
            assert not error.value.retryable
            assert adapter._pending == {}
            assert adapter.pairing_status()["state"] == "logged_out"
            # Revoked credentials cannot recover by restarting; the loop stays idle.
            assert not listener.done()

        # A Run finishing during logout waits for its own account to reconnect.
        send_on_old_connection = AsyncMock(wraps=adapter.send_text)
        monkeypatch.setattr(adapter, "send_text", send_on_old_connection)
        engine = adapter._engine
        await engine.relay_run(
            make_completed_run(output_text="answer"), ReplyPlanFacts("test-whatsapp", route)
        )
        await asyncio.sleep(0)  # let the scheduled delivery select its transport
        next_transport = FakeTransport()
        wrong_account = FakeTransport()
        monkeypatch.setattr(wrong_account, "reply_target", "another-route", raising=False)
        connect(engine, wrong_account)
        await asyncio.sleep(0)
        assert not wrong_account.sent
        monkeypatch.setattr(next_transport, "reply_target", route, raising=False)
        connect(engine, next_transport)
        await settle_replies(engine)
        send_on_old_connection.assert_not_awaited()
        assert next_transport.sent == [(route, "answer")]
    finally:
        await stop_bridge(adapter, listener, sending)


@pytest.mark.asyncio
async def test_drain_failure_retrieves_pending_disconnect_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = make_adapter(tmp_path, "whatsapp", connected=False).adapter
    bridge = FakeBridge(answer=False)
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    unhandled: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _, context: unhandled.append(context))

    disconnect = asyncio.Event()

    async def disconnect_during_drain() -> None:
        # The first send has left. The second still waits for the write lock.
        await disconnect.wait()
        bridge.emit({"event": "closed"})
        await wait_until(lambda: adapter.pairing_status()["state"] == "disconnected")
        raise BrokenPipeError

    listener = await start_bridge(adapter, bridge, monkeypatch)
    bridge.stdin.drain = disconnect_during_drain
    written = asyncio.create_task(adapter.call_bridge({"action": "send"}))
    await bridge.written.wait()
    queued = asyncio.create_task(adapter.call_bridge({"action": "send"}))
    disconnect.set()
    try:
        with pytest.raises(ChannelError) as first:
            await written
        with pytest.raises(ChannelError) as second:
            await queued
        assert first.value.possibly_delivered
        assert not second.value.possibly_delivered
        assert second.value.retryable
        assert len(bridge.requests) == 1
        gc.collect()
        assert unhandled == []
    finally:
        loop.set_exception_handler(previous_handler)
        await stop_bridge(adapter, listener, written, queued)


def test_bridge_gate_real_javascript(tmp_path: Path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the WhatsApp bridge tests")
    script = Path(__file__).with_name("whatsapp_gate.test.mjs")
    completed = subprocess.run(
        [node, "--test", str(script)], capture_output=True, text=True, timeout=30
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    bridge = Path(__file__).parents[3] / "core/channels/whatsapp_bridge/bridge.js"
    # Run the real entry point with closed stdin and a socket that publishes
    # credentials while disconnecting. No WhatsApp installation is needed.
    for source in bridge.parent.glob("*.js"):
        shutil.copyfile(source, tmp_path / source.name)
    (tmp_path / "package.json").write_text('{"type":"module"}')
    for package in ("pino", "qrcode", "@whiskeysockets/baileys"):
        module = tmp_path / "node_modules" / package
        module.mkdir(parents=True)
        (module / "package.json").write_text('{"type":"module","main":"index.js"}')
        (module / "index.js").write_text("export default () => ({});")
    (tmp_path / "node_modules/@whiskeysockets/baileys/index.js").write_text("""
        import { EventEmitter } from 'node:events';
        import { appendFile } from 'node:fs/promises';
        export const DisconnectReason = {}, downloadMediaMessage = null,
            normalizeMessageContent = null, generateMessageIDV2 = null;
        export const useMultiFileAuthState = () => ({
            state: {}, saveCreds: () => appendFile('saved', 'x')
        });
        export function makeWASocket() {
            const ev = new EventEmitter();
            return { ev, end() {
                ev.emit('creds.update');
                ev.emit('connection.update', {connection: 'close'});
                ev.emit('creds.update');
            }};
        }
    """)
    stopped = subprocess.run(
        [node, "bridge.js", "state", "1024"],
        cwd=tmp_path,
        input="",
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert stopped.returncode == 0, stopped.stderr
    assert (tmp_path / "saved").read_text() == "xx"

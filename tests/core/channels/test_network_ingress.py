"""Slack and Mattermost: connection handshakes and inbound message admission."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from core.attachments import AttachmentStore, AttachmentTooLargeError
from core.channels._websocket import ChannelConnection
from core.channels.config import ChannelError
from core.chat.content_blocks import TextBlock
from core.database import DatabaseUnavailableError
from core.runs import WaitingWorkLimitError
from core.sessions import SessionAddress

from .engine_test_support import channel_state
from .network_test_support import event, make_adapter

pytestmark = pytest.mark.usefixtures("channel_data_directory")


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("/another-path", "wss://socket.example.com/another-path"),
        ("wss://socket.example.com:443/another-path", "wss://socket.example.com:443/another-path"),
        ("wss://socket.example.net/another-path", None),
        ("wss://socket.example.com:8443/another-path", None),
        ("ws://socket.example.com/another-path", None),
    ],
)
def test_channel_socket_redirects_keep_the_selected_origin(
    location: str, expected: str | None
) -> None:
    connection = ChannelConnection("wss://socket.example.com/connect")
    response = Response(307, "Temporary Redirect", Headers({"Location": location}))

    result = connection.process_redirect(InvalidStatus(response))

    if expected is None:
        assert isinstance(result, Exception)
    else:
        assert result == expected


class Socket:
    """WebSocket double that yields the given events, then closes."""

    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.events = iter(events)
        self.send = AsyncMock()
        self.close = AsyncMock()

    async def __aenter__(self) -> Socket:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    def __aiter__(self) -> Socket:
        return self

    async def __anext__(self) -> str:
        try:
            return json.dumps(next(self.events))
        except StopIteration:
            raise StopAsyncIteration from None

    async def recv(self) -> str:
        return await self.__anext__()


@pytest.mark.asyncio
async def test_slack_acknowledges_only_handled_events_and_clears_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slack(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/auth.test"):
            return httpx.Response(200, json={"ok": True, "user_id": "BOT"})
        assert request.headers["authorization"] == "Bearer secret-APP"
        return httpx.Response(200, json={"ok": True, "url": "wss://wss.slack.com/link"})

    h = make_adapter(tmp_path, "slack", http=slack, connected=False)
    adapter = h.adapter
    socket = Socket(
        [
            {"type": "events_api", "envelope_id": key, "payload": {"event": {"text": key}}}
            for key in ("e1", "e2")
        ]
    )
    monkeypatch.setattr("core.channels.slack.ChannelConnection", lambda *a, **kw: socket)

    async def handle(event: dict[str, Any]) -> None:
        assert adapter.connection_status() == {"connected": True}
        if event["text"] == "e1":
            socket.send.assert_not_awaited()
        else:
            raise OSError("cannot record receipt")

    adapter.handle_event = AsyncMock(side_effect=handle)
    try:
        with pytest.raises(ChannelError):
            await adapter.start()
        assert adapter.handle_event.await_count == 2
        socket.send.assert_awaited_once()
        assert socket.send.await_args is not None
        assert json.loads(socket.send.await_args.args[0]) == {"envelope_id": "e1"}
        assert adapter.connection_status() == {"connected": False}
        assert [request.url.path for request in h.requests] == [
            "/api/auth.test",
            "/api/apps.connections.open",
        ]
    finally:
        await adapter.stop()


@pytest.mark.asyncio
async def test_slack_thread_broadcast_and_repeated_message_share_receipt(tmp_path: Path) -> None:
    h = make_adapter(tmp_path, "slack")
    message = event("slack", direct=False, text="<@BOT> time?") | {"thread_ts": "122.0"}
    try:
        await h.adapter.handle_event({**message, "subtype": "message_changed"})
        h.reserve_waiting_work.assert_not_called()
        await h.adapter.handle_event({**message, "subtype": "thread_broadcast"})
        await h.drain()
        h.trigger.assert_awaited_once()
        await h.adapter.handle_event(message)
        h.reserve_waiting_work.assert_called_once()
        assert json.loads(h.requests[-1].content)["thread_ts"] == "122.0"
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["OK", "FAIL"])
async def test_mattermost_requires_websocket_authentication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    def mattermost(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v4/users/me"
        return httpx.Response(200, json={"id": "BOT", "username": "vbot"})

    adapter = make_adapter(tmp_path, "mattermost", http=mattermost, connected=False).adapter
    socket = Socket([{"seq_reply": 1, "status": status}, {"event": "posted", "data": {}}])
    monkeypatch.setattr("core.channels.mattermost.ChannelConnection", lambda *a, **kw: socket)
    adapter.handle_event = AsyncMock()
    try:
        with pytest.raises(ChannelError):
            await adapter.start()
        assert adapter.handle_event.await_count == (1 if status == "OK" else 0)
        assert socket.send.await_args is not None
        assert json.loads(socket.send.await_args.args[0])["data"] == {"token": "secret-BOT"}
        assert not adapter.connection_status()["connected"]
    finally:
        await adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["slack", "mattermost"])
@pytest.mark.parametrize("media", [False, True], ids=["text", "media"])
@pytest.mark.parametrize("observe", [False, True], ids=["reply", "observe"])
async def test_inbound_uses_real_engine_and_persists_dedup(
    tmp_path: Path, platform: str, media: bool, observe: bool
) -> None:
    h = make_adapter(tmp_path, platform)
    h.adapter._config.observe_unaddressed = observe
    incoming = event(platform, direct=not observe)
    if media:
        h.adapter.build_media_blocks = AsyncMock(return_value=[TextBlock(type="text", text="file")])
    if platform == "slack":
        incoming["files"] = [None, {"id": "F1"}] if media else None
    else:
        post = json.loads(incoming["post"])
        post["props"] = None
        post["file_ids"] = [None, "F1"] if media else None
        incoming["post"] = json.dumps(post)
        incoming["mentions"] = "null"
    try:
        h.reserve_waiting_work.side_effect = WaitingWorkLimitError("full")
        await h.adapter.handle_event(incoming)
        h.trigger.assert_not_awaited()
        if media:
            h.adapter.build_media_blocks.assert_not_awaited()
        h.reserve_waiting_work.side_effect = None
        database = channel_state(tmp_path, f"test-{platform}").database
        database.write(
            lambda db: db.execute(
                "CREATE TRIGGER reject_receipt BEFORE INSERT ON channel_received "
                "BEGIN SELECT RAISE(ABORT, 'receipt failed'); END"
            )
        )
        with pytest.raises(sqlite3.IntegrityError, match="receipt failed"):
            await h.adapter.handle_event(incoming)
        await h.drain()
        h.trigger.assert_not_awaited()
        with database.read() as connection:
            for table in (
                "channel_received",
                "channel_pending_replies",
                "channel_observation_inbox",
            ):
                assert not connection.execute(f"SELECT 1 FROM {table}").fetchone()
        database.write(lambda db: db.execute("DROP TRIGGER reject_receipt"))
        await h.adapter.handle_event(incoming)
        await h.drain()
        if observe:
            h.trigger.assert_not_awaited()
            if media:
                h.adapter.build_media_blocks.assert_not_awaited()
        else:
            h.trigger.assert_awaited_once()
            if media:
                h.adapter.build_media_blocks.assert_awaited_once()
            assert h.posted_texts()[-1] == "reply"
        reservations = h.reserve_waiting_work.call_count
        await h.adapter.handle_event(incoming)
        assert h.reserve_waiting_work.call_count == reservations
    finally:
        await h.adapter.stop()
    # A restarted adapter still recognizes the redelivered event.
    restarted = make_adapter(tmp_path, platform)
    try:
        await restarted.adapter.handle_event(incoming)
        restarted.reserve_waiting_work.assert_not_called()
    finally:
        await restarted.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["slack", "mattermost"])
async def test_receipt_read_retries_before_admission_and_never_guesses(
    tmp_path: Path, platform: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = make_adapter(tmp_path, platform)
    database = channel_state(tmp_path, f"test-{platform}").database
    check = database.read_async
    now = 0.0
    faults: list[tuple[float, Exception]] = []
    budgets: list[float] = []

    async def read(*args: Any, **kwargs: Any) -> Any:
        nonlocal now
        if "patience_s" in kwargs:
            budgets.append(kwargs["patience_s"])
            if faults:
                elapsed, fault = faults.pop(0)
                now += elapsed
                raise fault
        return await check(*args, **kwargs)

    monkeypatch.setattr("core.channels._network_adapter.monotonic", lambda: now)
    monkeypatch.setattr(database, "read_async", read)
    try:
        message = event(platform)
        faults.append((20.0, DatabaseUnavailableError("contention exhausted")))
        with pytest.raises(ChannelError) as error:
            await h.adapter.handle_event(message)
        assert error.value.retryable and budgets == [20.0]
        budgets.clear()
        faults.extend([(12.0, OSError("temporary")), (0.0, sqlite3.OperationalError("busy"))])
        with pytest.raises(ChannelError) as error:
            await h.adapter.handle_event(message)
        assert budgets == [20.0, 8.0]
        assert error.value.retryable and not faults
        h.reserve_waiting_work.assert_not_called()
        for failure in (sqlite3.OperationalError("busy"), OSError("temporary")):
            faults.append((0.0, failure))
            await h.adapter.handle_event(message)
            await h.drain()
            assert not faults
            h.trigger.assert_awaited_once()
            h.reserve_waiting_work.assert_called_once()
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["slack", "mattermost"])
async def test_own_unaddressed_and_denied_messages_are_not_admitted(
    tmp_path: Path, platform: str
) -> None:
    h = make_adapter(tmp_path, platform)
    try:
        await h.adapter.handle_event(event(platform, user="BOT"))
        await h.adapter.handle_event(event(platform, direct=False))
        assert h.adapter.denied_chats() == []
        await h.adapter.handle_event(event(platform, chat="C2"))
        assert [entry.chat_id for entry in h.adapter.denied_chats()] == ["C2"]
        h.reserve_waiting_work.assert_not_called()
        h.trigger.assert_not_awaited()
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", [False, True], ids=["event", "files-info"])
async def test_failed_attachment_preserves_caption_and_other_file(
    tmp_path: Path, lookup: bool
) -> None:
    metadata = {
        file_id: {
            "id": file_id,
            "name": f"{file_id.lower()}.txt",
            "title": f"Title {file_id}",
            "size": size,
            "url_private_download": f"https://files.slack.com/{file_id.lower()}",
        }
        for file_id, size in (("BIG", 99999999999), ("SMALL", 15))
    }

    reads: list[str] = []

    def files(request: httpx.Request) -> httpx.Response | None:
        if request.url.path == "/api/files.info":
            assert request.method == "GET"
            file_id = request.url.params["file"]
            reads.append(file_id)
            if file_id == "SMALL" and reads.count(file_id) == 1:
                return httpx.Response(503)
            return httpx.Response(200, json={"ok": True, "file": metadata[file_id]})
        if request.url.host == "files.slack.com":
            reads.append(request.url.path)
            if reads.count(request.url.path) == 1:
                return httpx.Response(503)
            return httpx.Response(200, content=b"small text file")
        return None

    h = make_adapter(tmp_path, "slack", http=files)
    incoming = event("slack", text="keep this caption")
    # An event with an invalid size must use files.info even if it has a URL.
    incoming["files"] = (
        [{"id": "BIG"}, {**metadata["SMALL"], "title": None, "size": -1}]
        if lookup
        else list(metadata.values())
    )
    try:
        await h.adapter.handle_event(incoming)
        await h.drain()
        h.trigger.assert_awaited_once()
        assert h.trigger.await_args is not None
        content = h.trigger.await_args.args[1]
        assert content[0] == TextBlock(type="text", text="keep this caption")
        assert len(content) == 4
        assert isinstance(content[1], TextBlock) and '"Title SMALL"' in content[1].text
        assert content[2].filename == "small.txt"
        assert isinstance(content[3], TextBlock) and "1" in content[3].text
        # Refuse the oversized file before download. Retry only the current read.
        assert reads == (["BIG", "SMALL", "SMALL"] if lookup else []) + ["/small", "/small"]
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["slack", "mattermost"])
@pytest.mark.parametrize("recover", [True, False])
async def test_file_reads_retry_invalid_metadata_and_require_the_whole_file(
    tmp_path: Path, platform: str, recover: bool
) -> None:
    reads: list[str] = []

    def files(request: httpx.Request) -> httpx.Response | None:
        path = request.url.path
        if path.endswith(("/files.info", "/F1/info")):
            reads.append("info")
            # Slack's event already announced four bytes. The second
            # source cannot lower or erase that minimum.
            size = 4 if platform == "mattermost" else (None if recover else 2)
            info = (
                []
                if len(reads) == 1
                else {
                    "id": "F2" if len(reads) == 2 else "F1",
                    "name": "order.txt",
                    "url_private": "https://files.slack.com/F1",
                    "size": "4" if len(reads) == 3 else size,
                }
            )
            if platform == "slack":
                return httpx.Response(200, json={"ok": True, "file": info})
            return httpx.Response(200, json=info)
        if path.endswith("/F1"):
            assert "range" not in request.headers
            reads.append("download")
            if reads.count("download") == 1:
                return httpx.Response(200, content=b"000")
            complete = recover and reads.count("download") > 2
            return httpx.Response(
                206,
                headers={"Content-Range": "bytes 0-3/4" if complete else "bytes 1-3/4"},
                content=b"1000" if complete else b"000",
            )
        return None

    h = make_adapter(tmp_path, platform, http=files)
    incoming = event(platform)
    if platform == "slack":
        incoming["files"] = [{"id": "F1", "size": 4}]
    else:
        incoming["post"] = {**json.loads(incoming["post"]), "file_ids": ["F1"]}
    try:
        await h.adapter.handle_event(incoming)
        await h.drain()
        await h.adapter.handle_event(incoming)
        h.trigger.assert_awaited_once()
        assert h.trigger.await_args is not None
        caption, item = h.trigger.await_args.args[1]
        assert caption == TextBlock(type="text", text="hello")
        assert reads == ["info"] * 4 + ["download"] * (3 if recover else 4)
        if recover:
            assert item.filename == "order.txt"
            assert (
                Path(h.adapter._attachment_store.get(item.attachment_id).file_path).read_bytes()
                == b"1000"
            )
        else:
            assert isinstance(item, TextBlock) and "1" in item.text
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
async def test_slack_download_cannot_leak_token_and_is_bounded(tmp_path: Path) -> None:
    h = make_adapter(
        tmp_path,
        "slack",
        http=lambda _request: httpx.Response(200, content=b"1234"),
        attachment_store=AttachmentStore(tmp_path, max_size_bytes=3),
    )
    try:
        with pytest.raises(ChannelError):
            await h.adapter.download({"url": "https://evil.test/private"})
        assert h.requests == []
        with pytest.raises(AttachmentTooLargeError):
            await h.adapter.download({"url": "https://files.slack.com/private"})
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["slack", "mattermost"])
@pytest.mark.parametrize("observe", [False, True], ids=["reply", "observe"])
async def test_lost_admission_commit_acknowledgement_still_releases_one_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, observe: bool
) -> None:
    h = make_adapter(tmp_path, platform)
    h.adapter._config.observe_unaddressed = observe
    incoming = event(platform, direct=not observe, text="arrival sentinel")
    database = channel_state(tmp_path, f"test-{platform}").database
    original = database.write
    lost = False

    def lose_confirmation(*args: Any, **kwargs: Any) -> Any:
        nonlocal lost
        result = original(*args, **kwargs)
        if not lost:
            with database.read() as db:
                if db.execute("SELECT 1 FROM channel_received").fetchone():
                    lost = True
                    raise OSError("lost commit acknowledgement")
        return result

    monkeypatch.setattr(database, "write", lose_confirmation)
    try:
        await h.adapter.handle_event(incoming)
        await h.adapter.handle_event(incoming)
        await h.drain()
        assert lost
        if observe:
            h.trigger.assert_not_awaited()
            address = SessionAddress(
                project_id=None, agent_id="assistant", session_id=f"ch-test-{platform}-C1"
            )
            history = h.adapter._engine._replies._chat_sessions.get(address).load()
            assert (
                sum(m.role == "note" and "arrival sentinel" in str(m.content) for m in history) == 1
            )
            with database.read() as db:
                assert not db.execute("SELECT 1 FROM channel_observation_inbox").fetchone()
        else:
            h.trigger.assert_awaited_once()
            assert h.posted_texts() == ["reply"]
    finally:
        await h.adapter.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("write_started", [False, True], ids=["queued", "running"])
async def test_cancelled_ingress_drains_receipt_write_before_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write_started: bool
) -> None:
    h = make_adapter(tmp_path, "slack")
    state = channel_state(tmp_path, "test-slack")
    database = state.database
    entered = asyncio.Event()
    release = threading.Event()
    worker_slot = asyncio.Event()
    loop = asyncio.get_running_loop()
    original_write = database.write
    run_async = state.run_async

    def blocked_write(*args: Any, **kwargs: Any) -> Any:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return original_write(*args, **kwargs)

    async def queue_write(*args: Any, **kwargs: Any) -> Any:
        if args[0] != state.owe_reply:
            return await run_async(*args, **kwargs)
        entered.set()
        await worker_slot.wait()
        # The first write fails while the adapter is stopping. Its retry
        # must still persist the receipt before a replacement can start.
        monkeypatch.setattr(state, "run_async", run_async)
        raise DatabaseUnavailableError("receipt write unavailable")

    if write_started:
        monkeypatch.setattr(database, "write", blocked_write)
    else:
        monkeypatch.setattr(state, "run_async", queue_write)
    receiving = asyncio.create_task(h.adapter.handle_event(event("slack")))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        receiving.cancel()
        done, _ = await asyncio.wait((receiving,), timeout=0.02)
        assert not done
        receiving.cancel()
        done, _ = await asyncio.wait((receiving,), timeout=0.02)
        assert not done
    finally:
        release.set()
        worker_slot.set()
        await asyncio.gather(receiving, return_exceptions=True)
        await h.adapter.stop()
    assert receiving.cancelled()
    restarted = make_adapter(tmp_path, "slack")
    try:
        await restarted.adapter.handle_event(event("slack"))
        restarted.reserve_waiting_work.assert_not_called()
    finally:
        await restarted.adapter.stop()

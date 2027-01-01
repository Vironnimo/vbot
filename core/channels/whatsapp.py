"""Self-chat-only WhatsApp adapter over a private Node child-process pipe."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, override

from core.attachments import AttachmentStore, AttachmentTooLargeError
from core.channels._network_adapter import NetworkChannelAdapter
from core.channels._whatsapp_setup import (
    BRIDGE_WORKERS,
    bridge_directory,
    bridge_ready,
    child_options,
    node_executable,
)
from core.channels.adapter import (
    ConversationFacts,
    DeliveryProgress,
    FileData,
    RouteFacts,
    bound_whatsapp_target,
)
from core.channels.config import ChannelConfig, ChannelConfigError, ChannelError, ExpiredMediaError
from core.channels.engine import ChannelConversationEngine
from core.channels.state import ChannelStateStore
from core.utils.ids import new_id

_BRIDGE_TIMEOUT = 90


class WhatsAppChannelAdapter(NetworkChannelAdapter):
    platform = "whatsapp"
    platform_display_name = "WhatsApp"

    def __init__(
        self,
        config: ChannelConfig,
        engine: ChannelConversationEngine,
        credential_resolver: Callable[[str], str],
        attachment_store: AttachmentStore | None = None,
        *,
        received_messages: ChannelStateStore,
        state_dir: Path,
    ) -> None:
        super().__init__(
            config,
            engine,
            credential_resolver,
            attachment_store,
            received_messages=received_messages,
            state_dir=state_dir,
        )
        self._state = received_messages
        self._process: asyncio.subprocess.Process | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._write_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._sequence = 0
        self._qr: str | None = None
        self._qr_deadline = 0.0
        self._pairing_state = "starting"
        self._account: str | None = None
        self._route: str | None = None
        self._source: str | None = None
        self._confirmation: str | None = None
        self._legacy = False
        self._closing = False

    @property
    def reply_target(self) -> str | None:
        return self._route if self._connected else None

    def configured_reply_target(self, offline_route: str | None) -> str | None:
        """Resolve a new destination while an established or freshly seen account is offline."""
        if self._account is None:
            return offline_route
        if self._route is None:
            raise ChannelConfigError(
                "Choose a WhatsApp account in Channel settings before linking a destination"
            )
        return self._route

    @override
    async def _listen(self) -> None:
        directory_worker = BRIDGE_WORKERS.for_owner(self._state_dir)
        if not await directory_worker.run(bridge_ready, self._state_dir):
            raise ChannelError("Install WhatsApp support from Channel settings before connecting")
        limit = self._attachment_store.max_size_bytes if self._attachment_store else 20_971_520
        self._process = await asyncio.create_subprocess_exec(
            await directory_worker.run(node_executable),
            str(bridge_directory(self._state_dir) / "bridge.js"),
            str(self._state_dir / "whatsapp"),
            str(limit),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=limit * 2 + 8192,
            **child_options(),
        )
        assert self._process.stdout is not None
        # The reader must keep resolving download/send replies while the ingress
        # worker waits for media or immediate Command delivery.
        inbound: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)

        async def consume() -> None:
            while True:
                await self.handle_event(await inbound.get())

        worker = asyncio.create_task(consume(), name=f"channel:{self._config.id}:whatsapp-ingress")

        async def read_events() -> None:
            assert self._process is not None and self._process.stdout is not None
            while line := await self._process.stdout.readline():
                event = json.loads(line)
                if "ok" in event:
                    future = self._pending.get(event.get("id"))
                    if future is not None and not future.done():
                        future.set_result(event)
                elif (
                    event.get("event") == "message"
                    and self._connected
                    and event.get("account") == self._account
                ):
                    try:
                        inbound.put_nowait(event)
                    except asyncio.QueueFull:
                        raise ChannelError("WhatsApp inbound buffer is full") from None
                elif event.get("event") == "qr" and self._account is None:
                    self._qr = event["image"]
                    self._qr_deadline = time.monotonic() + 45
                    self._pairing_state = "pairing"
                elif event.get("event") == "account" and not self._closing:
                    await self._observe_account(event)
                elif event.get("event") == "connected":
                    if self._route is None or event.get("account") != self._account:
                        raise ChannelError("WhatsApp account was not confirmed")
                    self._connected = True
                    self._pairing_state = "connected"
                    self._qr = None
                    self._report_connected()
                elif event.get("event") in {"closed", "failed"}:
                    self._disconnect(event.get("reason", "disconnected"))
                    if self._pairing_state in {"logged_out", "account_unavailable"}:
                        # Wait for re-pairing when the linked identity is revoked or unproven.
                        await asyncio.Future()
                    raise ChannelError("WhatsApp bridge disconnected", retryable=True)
            raise ChannelError("WhatsApp bridge disconnected", retryable=True)

        reader = asyncio.create_task(
            read_events(), name=f"channel:{self._config.id}:whatsapp-reader"
        )
        try:
            done, _ = await asyncio.wait((reader, worker), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            reader.cancel()
            worker.cancel()
            await asyncio.gather(reader, worker, return_exceptions=True)
            self._disconnect()

    async def _observe_account(self, event: dict[str, Any]) -> None:
        account = event.get("account")
        if (
            self._account is not None
            or not isinstance(account, str)
            or not re.fullmatch(r"[a-f0-9]{64}", account)
            or not isinstance(event.get("legacy_delivery"), bool)
        ):
            raise ChannelError("WhatsApp did not confirm its account identity")
        self._account = account
        self._qr = None
        binding = await self._state.run_async(
            self._state.whatsapp.connect,
            self._config.id,
            account,
            legacy_state=event["legacy_delivery"],
        )
        if self._account != account:
            return
        if binding.route is not None:
            await self._activate(account, binding.route)
        else:
            self._source = binding.source
            self._legacy = binding.legacy
            self._confirmation = new_id("wa")
            self._pairing_state = "account_choice"

    async def select_account(self, *, choice: str, confirmation: str) -> None:
        account, source = self._account, self._source
        if account is None or source is None or self._confirmation != confirmation:
            raise ChannelConfigError("Refresh WhatsApp status before choosing an account")
        binding = await self._state.run_async(
            self._state.whatsapp.choose,
            self._config.id,
            account,
            source,
            choice,
        )
        if self._account != account or self._confirmation != confirmation:
            # The choice is durable. Its account will activate the route on reconnect.
            return
        assert binding.route is not None
        await self._activate(account, binding.route)

    async def _activate(self, account: str, route: str) -> None:
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None:
            self._disconnect("disconnected")
            return
        self._confirmation = None
        self._source = None
        self._route = route
        self._pairing_state = "starting"
        frame = {"action": "activate", "account": account, "legacy": route == "self"}
        try:
            async with asyncio.timeout(5):
                process.stdin.write((json.dumps(frame) + "\n").encode())
                await process.stdin.drain()
        except OSError, TimeoutError:
            self._abort_bridge(process)

    def _abort_bridge(self, process: asyncio.subprocess.Process) -> None:
        self._disconnect("disconnected")
        # A stalled command blocks every later command in the serial Node bridge.
        # End this connection so the supervisor can resume the committed route.
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()

    def _disconnect(self, reason: str | None = None) -> None:
        if reason is not None:
            self._pairing_state = reason
        elif self._account is not None or self._qr is not None:
            self._pairing_state = "disconnected"
        self._qr = None
        self._connected = False
        self._account = self._route = self._confirmation = self._source = None
        self._engine.set_connected(False)
        for future in self._pending.values():
            if not future.done():
                future.set_exception(
                    ChannelError("WhatsApp connection closed", possibly_delivered=True)
                )

    @override
    async def stop(self) -> None:
        self._closing = True
        self._disconnect()
        process = self._process
        if process is not None:
            if process.stdin:
                process.stdin.close()
            try:
                async with asyncio.timeout(5):
                    await process.wait()
            except TimeoutError:
                process.kill()
                await process.wait()
            self._process = None
        await super().stop()

    def pairing_status(self) -> dict[str, Any]:
        return {
            "state": self._pairing_state,
            "qr_image": self._qr if time.monotonic() < self._qr_deadline else None,
            **(
                {"error": "WhatsApp could not verify the linked account. Pair again."}
                if self._pairing_state == "account_unavailable"
                else {}
            ),
            **(
                {"confirmation": self._confirmation, "legacy": self._legacy}
                if self._confirmation
                else {}
            ),
        }

    async def call_bridge(self, payload: dict[str, Any]) -> dict[str, Any]:
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None:
            raise ChannelError("WhatsApp is not connected", retryable=True)
        self._sequence += 1
        request_id = str(self._sequence)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(_BRIDGE_TIMEOUT):
                async with self._write_lock:
                    if not self._connected:
                        raise ChannelError("WhatsApp is not connected", retryable=True)
                    self._pending[request_id] = future
                    process.stdin.write(
                        (
                            json.dumps({**payload, "account": self._account, "id": request_id})
                            + "\n"
                        ).encode()
                    )
                    await process.stdin.drain()
                response = await future
            if not response.get("ok"):
                if payload["action"] == "download":
                    if response.get("error") == "media_expired":
                        raise ExpiredMediaError("WhatsApp media expired. Please resend the file.")
                    if response.get("error") == "media_too_large":
                        raise AttachmentTooLargeError(
                            "WhatsApp download exceeds the attachment limit"
                        )
                raise ChannelError(
                    "WhatsApp operation failed; check connection and attachment size",
                    possibly_delivered=response.get("possibly_delivered") is True,
                )
            return response
        except TimeoutError, OSError:
            # Only a timeout waiting for the write lock is known unsent.
            started = request_id in self._pending
            if started and self._connected:
                self._abort_bridge(process)
            raise ChannelError(
                "WhatsApp operation could not be confirmed",
                retryable=not started,
                possibly_delivered=started,
            ) from None
        finally:
            self._pending.pop(request_id, None)
            # Disconnect can fail the response while stdin.drain is still
            # pending. Consume that failure even if the pipe or caller cancels
            # before this coroutine reaches the response await.
            if future.done() and not future.cancelled():
                future.exception()
            else:
                future.cancel()

    def self_facts(self, message_id: str | None = None) -> ConversationFacts:
        route = self.reply_target
        if route is None:
            raise ChannelError("WhatsApp is not connected", retryable=True)
        return ConversationFacts(
            platform=self.platform,
            channel_id=self._config.id,
            chat_id=route,
            user_id=route,
            message_id=message_id,
        )

    async def handle_event(self, event: dict[str, Any]) -> None:
        from core.chat.wire_shaping import quote_external_value

        if (
            self._connected
            and event.get("account") == self._account
            and isinstance(event.get("id"), str)
        ):
            rendered = None
            if location := event.get("location"):
                card = f"[location] {quote_external_value(location)}"
                if event.get("text"):
                    rendered = f"{event['text']}\n{card}"
                else:
                    event = {**event, "text": card}
            quote = event.get("quote")
            # Check the original caption, name and address before JSON escaping
            # can hide a secret Command or a key at a line boundary.
            if isinstance(quote, dict) or (isinstance(quote, str) and quote.strip()):
                fields = quote.values() if isinstance(quote, dict) else (quote,)
                if not any(
                    self._engine.is_sensitive_input_text(v) for v in fields if isinstance(v, str)
                ):
                    current = rendered or event.get("text") or ""
                    rendered = f"{current}\n[quoted-message] {quote_external_value(quote)}"
            await self.receive(
                self.self_facts(event["id"]), event, allowed_chat_id="self", rendered_text=rendered
            )

    @override
    async def ensure_outbound_session(
        self, platform_target: str, *, thread_id: str | None = None
    ) -> RouteFacts:
        route = self._send_target(platform_target, thread_id)
        return await super().ensure_outbound_session(route)

    @override
    async def download(self, file: dict[str, Any]) -> bytes:
        response = await self.call_bridge({"action": "download", "message_id": file["id"]})
        return base64.b64decode(response["data"], validate=True)

    @override
    async def send_text(
        self,
        platform_target: str,
        text: str,
        *,
        reply_to_message_id: str | None = None,
        thread_id: str | None = None,
        buttons: Any = None,
    ) -> None:
        if platform_target != self.reply_target:
            raise ChannelError("WhatsApp reply belongs to a different account", retryable=True)
        await self.send(text, platform_target, thread_id=thread_id, buttons=buttons)

    def _send_target(self, target: str, thread_id: str | None) -> str:
        route = self.reply_target
        if route is None:
            raise ChannelError("WhatsApp is not connected", retryable=True)
        if thread_id is not None:
            raise ChannelError("WhatsApp supports only the self chat, without threads")
        if target not in {"self", bound_whatsapp_target(route)}:
            raise ChannelError(
                "Connect the WhatsApp account for this conversation in Channel settings"
            )
        return route

    @override
    async def send(
        self,
        message: str | None,
        platform_target: str,
        *,
        files: list[FileData] | None = None,
        thread_id: str | None = None,
        buttons: Any = None,
    ) -> None:
        self.check_send(message, files, buttons)
        self._send_target(platform_target, thread_id)
        if self._attachment_store is not None:
            # Refuse an oversized batch before even its caption reaches the bridge.
            for file in files or []:
                try:
                    self._attachment_store.ensure_within_limit(len(file.data))
                except AttachmentTooLargeError as error:
                    raise ChannelError(str(error)) from error
        # Keep each caption and its files together on the one self chat. Media
        # downloads still share only the per-frame write lock with these sends.
        try:
            async with asyncio.timeout(_BRIDGE_TIMEOUT):
                await self._send_lock.acquire()
        except TimeoutError:
            raise ChannelError(
                "WhatsApp operation could not be confirmed", retryable=True
            ) from None
        try:
            self.remember(self.self_facts())
            with DeliveryProgress() as progress:
                for chunk in self.message_chunks(message):
                    await self.call_bridge({"action": "send", "target": "self", "text": chunk})
                    progress.delivered()
                for file in files or []:
                    await self.call_bridge(
                        {
                            "action": "send",
                            "target": "self",
                            "file": {
                                "name": file.filename,
                                "mimetype": file.media_type,
                                "data": base64.b64encode(file.data).decode(),
                            },
                        }
                    )
                    progress.delivered()
        finally:
            self._send_lock.release()

"""Mattermost bot transport using its official REST and WebSocket APIs."""

from __future__ import annotations

import asyncio
import json
from typing import Any, override
from urllib.parse import quote, urlsplit, urlunsplit

from core.channels._network_adapter import NetworkChannelAdapter
from core.channels._websocket import ChannelConnection
from core.channels.adapter import ConversationFacts, DeliveryProgress, FileData, retry_send_part
from core.channels.config import ChannelError
from core.utils.tls import shared_ssl_context


class MattermostChannelAdapter(NetworkChannelAdapter):
    platform = "mattermost"
    platform_display_name = "Mattermost"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._token = self.credential(self._config.token_env_var)
        self._base = self._config.server_url.rstrip("/") + "/api/v4"
        self._headers = {"Authorization": f"Bearer {self._token}"}

    async def api(self, method: str, path: str, **kwargs: Any) -> Any:
        return await self.request(method, self._base + path, headers=self._headers, **kwargs)

    def _receipt_id(self, receipt: object) -> str:
        identifier = receipt.get("id") if isinstance(receipt, dict) else None
        if not isinstance(identifier, str) or not identifier.strip():
            raise self.invalid_response(write=True)
        return identifier

    @override
    async def _listen(self) -> None:
        identity = await self.api("GET", "/users/me")
        self._bot_id = identity["id"]
        parts = urlsplit(self._base + "/websocket")
        url = urlunsplit(
            ("wss" if parts.scheme == "https" else "ws", parts.netloc, parts.path, "", "")
        )
        async with ChannelConnection(
            url,
            max_size=2_097_152,
            ping_interval=20,
            proxy=None,
            ssl=shared_ssl_context() if url.startswith("wss://") else None,
        ) as socket:
            self._socket = socket
            await socket.send(
                json.dumps(
                    {"seq": 1, "action": "authentication_challenge", "data": {"token": self._token}}
                )
            )
            try:
                async with asyncio.timeout(15):
                    while True:
                        event = json.loads(await socket.recv())
                        if event.get("seq_reply") == 1:
                            if event.get("status") != "OK":
                                raise ChannelError("Mattermost WebSocket authentication failed")
                            break
                self._connected = True
                self._report_connected()
                async for encoded in socket:
                    event = json.loads(encoded)
                    if event.get("event") == "posted":
                        await self.handle_event(event.get("data", {}))
            finally:
                self._connected = False

    async def target_facts(self, target: str) -> ConversationFacts:
        if not target.isalnum():
            raise ChannelError("Mattermost target must be a channel id")
        channel = await self.api("GET", f"/channels/{quote(target, safe='')}")
        if (
            not isinstance(channel, dict)
            or channel.get("id", target) != target
            or channel.get("type") not in ("D", "G", "O", "P")
        ):
            raise self.invalid_response(write=False)
        peer = target
        if channel["type"] == "D":
            name = channel.get("name")
            members = name.split("__") if isinstance(name, str) else []
            if len(members) != 2 or self._bot_id not in members or not all(members):
                raise self.invalid_response(write=False)
            peer = members[1] if members[0] == self._bot_id else members[0]
        return ConversationFacts(
            platform=self.platform,
            channel_id=self._config.id,
            chat_id=target,
            user_id=peer,
            kind="direct" if channel["type"] == "D" else "group",
            access_scope_id=target,
        )

    async def handle_event(self, data: dict[str, Any]) -> None:
        post = data.get("post", {})
        if isinstance(post, str):
            post = json.loads(post)
        if (
            post.get("type")
            or not post.get("user_id")
            or post["user_id"] == self._bot_id
            or (post.get("props") or {}).get("from_bot")
        ):
            return
        chat = post.get("channel_id")
        if not isinstance(chat, str) or not isinstance(post.get("id"), str):
            return
        text = post.get("message") or ""
        mentions = data.get("mentions", [])
        if isinstance(mentions, str):
            mentions = json.loads(mentions)
        facts = ConversationFacts(
            platform=self.platform,
            channel_id=self._config.id,
            chat_id=chat,
            user_id=post["user_id"],
            user_display_name=data.get("sender_name") or post["user_id"],
            kind="direct" if data.get("channel_type") == "D" else "group",
            access_scope_id=chat,
            message_id=post["id"],
            thread_id=post.get("root_id") or None,
            mentioned_bot=isinstance(mentions, list) and self._bot_id in mentions,
        )
        await self.receive(
            facts,
            {
                "text": text,
                "display_name": data.get("channel_display_name"),
                "quoted": bool(post.get("root_id")),
                "files": [
                    {"id": file_id}
                    for file_id in post.get("file_ids") or []
                    if isinstance(file_id, str) and file_id
                ],
            },
        )

    @override
    async def _resolve_file(self, file: dict[str, Any]) -> dict[str, Any]:
        info = await self.api("GET", f"/files/{quote(file['id'], safe='')}/info")
        if (
            not isinstance(info, dict)
            or info.get("id", file["id"]) != file["id"]
            or not self.valid_file_size(info.get("size"))
        ):
            raise self.invalid_response(write=False)
        return {"id": file["id"], "name": info.get("name"), "size": info.get("size")}

    @override
    async def download(self, file: dict[str, Any]) -> bytes:
        return await self.read_download(
            f"{self._base}/files/{quote(file['id'], safe='')}", self._headers, file.get("size")
        )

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
        await self.send(
            text, platform_target, thread_id=thread_id or reply_to_message_id, buttons=buttons
        )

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
        self.remember(await retry_send_part(self.target_facts, platform_target))
        file_ids: list[str] = []
        for file in files or []:
            with DeliveryProgress.staging():
                upload = await retry_send_part(
                    self.api,
                    "POST",
                    "/files",
                    data={"channel_id": platform_target},
                    files={"files": (file.filename, file.data, file.media_type)},
                )
                infos = upload.get("file_infos") if isinstance(upload, dict) else None
                if not isinstance(infos, list) or len(infos) != 1:
                    raise self.invalid_response(write=True)
                file_id = self._receipt_id(infos[0])
                if file_id in file_ids:
                    raise self.invalid_response(write=True)
                file_ids.append(file_id)
        chunks = self.message_chunks(message) or [""]
        with DeliveryProgress() as progress:
            for index, chunk in enumerate(chunks):
                payload: dict[str, Any] = {"channel_id": platform_target, "message": chunk}
                if thread_id:
                    payload["root_id"] = thread_id
                if index == 0 and file_ids:
                    payload["file_ids"] = file_ids
                post = await retry_send_part(self.api, "POST", "/posts", json=payload)
                self._receipt_id(post)
                if post.get("channel_id", platform_target) != platform_target:
                    raise self.mismatched_destination(index, "chat")
                if "root_id" in post and (post["root_id"] or None) != (thread_id or None):
                    raise self.mismatched_destination(index, "thread")
                if index == 0 and file_ids and "file_ids" in post:
                    confirmed = post["file_ids"]
                    if not isinstance(confirmed, list) or not all(
                        file_id in confirmed for file_id in file_ids
                    ):
                        raise ChannelError(
                            "Mattermost did not confirm all attachments", possibly_delivered=True
                        )
                progress.delivered()

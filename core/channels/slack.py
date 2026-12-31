"""Slack Socket Mode transport. No public webhook or Slack-specific SDK required."""

from __future__ import annotations

import json
from typing import Any, override
from urllib.parse import urlsplit

import httpx

from core.channels._network_adapter import NetworkChannelAdapter
from core.channels._websocket import ChannelConnection
from core.channels.adapter import ConversationFacts, DeliveryProgress, FileData, retry_send_part
from core.channels.config import ChannelError
from core.utils.tls import shared_ssl_context

_GET_METHODS = frozenset({"conversations.info", "files.info"})
_READ_METHODS = _GET_METHODS | {"auth.test", "apps.connections.open"}


def _unconfirmed_attachment(index: int, *, text_sent: bool) -> ChannelError:
    cause = f"Slack did not confirm attachment {index + 1}."
    if index:
        cause += f" Confirmed earlier attachments: {index}."
    if text_sent:
        cause += " The message text was sent."
    return ChannelError(cause, possibly_delivered=True)


class SlackChannelAdapter(NetworkChannelAdapter):
    platform = "slack"
    platform_display_name = "Slack"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._token = self.credential(self._config.token_env_var)
        self._app_token = self.credential(self._config.app_token_env_var)

    async def api(
        self, method: str, payload: dict[str, Any], *, app_token: bool = False
    ) -> dict[str, Any]:
        write = method not in _READ_METHODS
        # Slack ignores JSON arguments on the lookup and upload allocation endpoints.
        if method in _GET_METHODS:
            arguments = {"params": payload}
        elif method == "files.getUploadURLExternal":
            arguments = {"data": payload}
        else:
            arguments = {"json": payload}
        result = await self.request(
            "GET" if method in _GET_METHODS else "POST",
            f"https://slack.com/api/{method}",
            write=write,
            headers={"Authorization": f"Bearer {self._app_token if app_token else self._token}"},
            **arguments,
        )
        if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
            raise self.invalid_response(write=write)
        if not result["ok"]:
            code = result.get("error", "invalid_response")
            # Error codes are protocol values; never echo arbitrary upstream content.
            safe_code = (
                code
                if isinstance(code, str) and code.replace("_", "").isalnum() and len(code) < 80
                else "invalid_response"
            )
            raise ChannelError(
                f"Slack request failed: {safe_code}",
                retryable=safe_code == "ratelimited",
            )
        return result

    @override
    async def _listen(self) -> None:
        identity = await self.api("auth.test", {})
        self._bot_id = identity["user_id"]
        connection = await self.api("apps.connections.open", {}, app_token=True)
        url = connection["url"]
        parts = urlsplit(url)
        if parts.scheme != "wss" or not (parts.hostname or "").endswith(".slack.com"):
            raise ChannelError("Slack returned an invalid Socket Mode address")
        async with ChannelConnection(
            url,
            max_size=2_097_152,
            ping_interval=20,
            proxy=None,
            ssl=shared_ssl_context(),
        ) as socket:
            self._socket = socket
            self._connected = True
            self._report_connected()
            try:
                async for encoded in socket:
                    event = json.loads(encoded)
                    if event.get("type") == "events_api":
                        # A failed admission or receipt write must leave Slack free to retry.
                        await self.handle_event(event.get("payload", {}).get("event", {}))
                    if event.get("envelope_id"):
                        await socket.send(json.dumps({"envelope_id": event["envelope_id"]}))
                    if event.get("type") == "disconnect":
                        break
            finally:
                self._connected = False

    async def target_facts(self, target: str) -> ConversationFacts:
        if not target.isalnum():
            raise ChannelError("Slack target must be a channel or DM id")
        info = (await self.api("conversations.info", {"channel": target})).get("channel")
        if (
            not isinstance(info, dict)
            or info.get("id", target) != target
            or not isinstance(info.get("is_im"), bool)
        ):
            raise self.invalid_response(write=False)
        peer = info.get("user") if info["is_im"] else target
        if not isinstance(peer, str) or not peer.strip():
            raise self.invalid_response(write=False)
        return ConversationFacts(
            platform=self.platform,
            channel_id=self._config.id,
            chat_id=target,
            user_id=peer,
            kind="direct" if info["is_im"] else "group",
            access_scope_id=target,
        )

    async def handle_event(self, event: dict[str, Any]) -> None:
        if event.get("type") != "message" or event.get("subtype") not in (
            None,
            "file_share",
            "thread_broadcast",
        ):
            return
        if event.get("bot_id") or not event.get("user") or event["user"] == self._bot_id:
            return
        chat = event.get("channel")
        if not isinstance(chat, str) or not isinstance(event.get("ts"), str):
            return
        text = event.get("text") or ""
        direct = event.get("channel_type") == "im"
        facts = ConversationFacts(
            platform=self.platform,
            channel_id=self._config.id,
            chat_id=chat,
            user_id=event["user"],
            user_display_name=event["user"],
            kind="direct" if direct else "group",
            access_scope_id=chat,
            message_id=event["ts"],
            thread_id=event.get("thread_ts"),
            mentioned_bot=f"<@{self._bot_id}>" in text,
        )
        await self.receive(
            facts,
            {
                "text": text,
                "quoted": bool(event.get("thread_ts")),
                "files": [
                    self._event_file(f) for f in event.get("files") or [] if isinstance(f, dict)
                ],
            },
        )

    def _event_file(self, file: dict[str, Any]) -> dict[str, Any]:
        item = {"id": file.get("id"), "name": file.get("name"), "title": file.get("title")}
        # An invalid size requires a fresh lookup, even with a download URL.
        if self.valid_file_size(file.get("size")):
            item["size"] = file.get("size")
            item["url"] = file.get("url_private_download") or file.get("url_private")
        return item

    @override
    async def _resolve_file(self, file: dict[str, Any]) -> dict[str, Any]:
        if file.get("url") or not file.get("id"):
            return file
        info = (await self.api("files.info", {"file": file["id"]})).get("file")
        if (
            not isinstance(info, dict)
            or info.get("id", file["id"]) != file["id"]
            or not self.valid_file_size(info.get("size"))
        ):
            raise self.invalid_response(write=False)
        url = info.get("url_private_download") or info.get("url_private")
        if not isinstance(url, str) or not url.strip():
            raise self.invalid_response(write=False)
        size = info.get("size")
        advertised = file.get("size")
        if advertised is not None and (size is None or advertised > size):
            size = advertised
        return {
            **file,
            "url": url,
            "name": info.get("name") or file.get("name"),
            "title": info.get("title") or file.get("title"),
            "size": size,
        }

    @override
    async def download(self, file: dict[str, Any]) -> bytes:
        url = file.get("url")
        parts = urlsplit(url or "")
        if (
            parts.scheme != "https"
            or parts.hostname != "files.slack.com"
            or parts.username
            or parts.password
        ):
            raise ChannelError("Slack attachment has an invalid download address")
        return await self.read_download(
            str(url), {"Authorization": f"Bearer {self._token}"}, file.get("size")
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
        known = self._conversations.get(platform_target)
        # A received message carries its sender and thread. Only the earlier
        # outbound lookup describes the destination independently of either.
        if known is None or known.message_id is not None:
            known = await retry_send_part(self.target_facts, platform_target)
        self.remember(known)
        with DeliveryProgress() as progress:
            chunks = self.message_chunks(message)
            post_ids: set[str] = set()
            for index, chunk in enumerate(chunks):
                payload: dict[str, Any] = {
                    "channel": platform_target,
                    "text": chunk,
                    "unfurl_links": False,
                    "unfurl_media": False,
                }
                if thread_id:
                    payload["thread_ts"] = thread_id
                post = await retry_send_part(self.api, "chat.postMessage", payload)
                if post.get("channel", platform_target) != platform_target:
                    raise self.mismatched_destination(index, "chat")
                posted_message = post.get("message")
                if isinstance(posted_message, dict) and "thread_ts" in posted_message:
                    confirmed_thread = posted_message["thread_ts"] or None
                    if confirmed_thread != (thread_id or None):
                        raise self.mismatched_destination(index, "thread")
                # Optional timestamps identify individual posts, even in one thread.
                timestamps = {
                    obj["ts"]
                    for obj in (post, posted_message)
                    if isinstance(obj, dict)
                    and isinstance(obj.get("ts"), str)
                    and obj["ts"].strip()
                }
                if len(timestamps) > 1 or post_ids.intersection(timestamps):
                    raise ChannelError(
                        f"Slack returned conflicting message ids for part {index + 1}. "
                        f"Earlier parts confirmed: {index}.",
                        possibly_delivered=True,
                    )
                post_ids.update(timestamps)
                progress.delivered()
            completed: set[str] = set()
            for index, file in enumerate(files or []):
                # Slack retired files.upload; use the external upload flow.
                with progress.staging():
                    upload = await retry_send_part(
                        self.api,
                        "files.getUploadURLExternal",
                        {"filename": file.filename, "length": len(file.data)},
                    )
                # Until we have both fields, no file can have reached the chat.
                file_id = upload.get("file_id")
                upload_url = upload.get("upload_url")
                if (
                    not isinstance(file_id, str)
                    or not file_id.strip()
                    or not isinstance(upload_url, str)
                ):
                    raise self.invalid_response(write=False)
                if file_id in completed:
                    # Never write new bytes to an already published attachment.
                    raise _unconfirmed_attachment(index, text_sent=bool(chunks))
                try:
                    url = httpx.URL(upload_url)
                except httpx.InvalidURL:
                    raise ChannelError("Slack returned an invalid upload address") from None
                if url.scheme != "https" or url.host != "files.slack.com":
                    raise ChannelError("Slack returned an invalid upload address")
                with progress.staging():
                    await retry_send_part(self._upload_bytes, upload_url, file.data)
                complete: dict[str, Any] = {
                    "files": [{"id": file_id, "title": file.filename}],
                    "channel_id": platform_target,
                }
                if thread_id:
                    complete["thread_ts"] = thread_id
                result = await retry_send_part(self.api, "files.completeUploadExternal", complete)
                confirmed = result.get("files")
                if "files" in result and not (
                    isinstance(confirmed, list)
                    and any(
                        isinstance(item, dict) and item.get("id") == file_id for item in confirmed
                    )
                ):
                    raise _unconfirmed_attachment(index, text_sent=bool(chunks))
                completed.add(file_id)
                progress.delivered()

    async def _upload_bytes(self, url: str, data: bytes) -> None:
        await self._request_response("POST", url, write=True, content=data)

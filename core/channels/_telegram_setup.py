"""Short-lived Telegram onboarding, shared by Settings, Chat and the CLI.

Only an operator can supply a token or confirm an observed account. The
adapter owns Telegram updates. A bot without a Channel only peeks at them.
"""

from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from core.utils.ids import new_id
from core.utils.logging import get_logger

from ._telegram_accounts import TelegramAccounts, bot_details, chat_details, fingerprint
from ._telegram_setup_api import TelegramBotInfo, TelegramContact, TelegramSetupApi
from .config import ChannelConfig, ChannelConfigError, ChannelError

if TYPE_CHECKING:
    from core.database import Database

    from .adapter import ChannelAdapter
    from .storage import ChannelStorage

_LOGGER = get_logger("channels.telegram")
_LIFETIME = 15 * 60
_TERMINAL = {"cancelled", "done", "expired"}
type _Commit = Callable[[str, str, str, str, str], Awaitable[None]]


@dataclass(slots=True, repr=False)
class _Request:
    setup_id: str
    mode: str
    channel_id: str
    agent_id: str
    session: str
    agents: list[dict[str, Any]]
    phase: str = "token"
    expires_at: str = ""
    timer: asyncio.TimerHandle | None = None
    busy: bool = False
    task: asyncio.Task[None] | None = None
    bot: TelegramBotInfo | None = None
    contact: TelegramContact | None = None
    basis: str = ""
    token: str = ""
    credential: bytes = b""
    manager_id: str = ""
    manager_username: str = ""
    creator: str = ""
    payload: str = ""
    link: str = ""
    confirmation: str = ""
    result: str = ""
    error: str = ""
    original: tuple[str, str, str] = field(init=False)

    def __post_init__(self) -> None:
        self.original = self.mode, self.channel_id, self.agent_id

    def stop_waiting(self) -> None:
        if self.task and self.task is not asyncio.current_task():
            self.task.cancel()
        self.task = None
        self.link = ""

    def finish(self, phase: str, result: str = "") -> None:
        self.stop_waiting()
        self.token = self.payload = self.confirmation = ""
        self.phase, self.result = phase, result

    def review(self, contact: TelegramContact | None) -> None:
        self.stop_waiting()
        self.contact = contact
        self.phase = "confirm" if contact else "rotate"
        self.confirmation = secrets.token_urlsafe(24)


class TelegramSetup:
    """Event-loop owner of pending requests. Only committed changes reach Channel storage."""

    def __init__(
        self,
        storage: ChannelStorage,
        adapter: Callable[[str], ChannelAdapter | None],
        credentials: Callable[[str], str],
        update: Callable[..., Awaitable[None]],
        identity: Callable[[str], str | None],
        database: Database,
    ) -> None:
        self._accounts = TelegramAccounts(storage, adapter, credentials)
        self._update = update
        self._identity = identity
        self._db = database
        self._requests: dict[str, _Request] = {}
        self.tasks: set[asyncio.Task[None]] = set()
        # A newly started adapter sees the same still-unacknowledged /start.
        # Keep a one-shot digest only, so it can issue the ordinary Agent greeting.
        self._greetings: dict[str, tuple[bytes, str, bytes]] = {}

    def stop(self) -> None:
        for req in self._requests.values():
            if req.timer:
                req.timer.cancel()
            req.finish("cancelled")
        self._requests.clear()
        self._greetings.clear()
        for task in self.tasks:
            task.cancel()

    def username(self, channel_id: str) -> str:
        bot = self._accounts.live_bot(channel_id)
        return bot.username if bot else ""

    async def directory(self, channel_id: str) -> dict[str, Any]:
        return await self._accounts.directory(channel_id)

    async def revoke(
        self, channel_id: str, chat_id: str, *, access_review_basis: str | None = None
    ) -> dict[str, Any]:
        config = self._accounts.config(channel_id)
        removed = chat_id in config.allowed_chat_ids
        if removed:
            await self._update(
                config.id,
                allowed_chat_ids=[item for item in config.allowed_chat_ids if item != chat_id],
                telegram_grants_basis=config.telegram_grants_basis,
                access_review_basis=access_review_basis,
            )
        return {"id": config.id, "chat_id": chat_id, "removed": removed}

    def pending(self, session: str) -> str | None:
        for req in self._requests.values():
            if session and req.session == session and req.phase not in _TERMINAL | {"failed"}:
                return req.setup_id
        return None

    def _expire(self, req: _Request) -> None:
        if req.busy:
            req.timer = asyncio.get_running_loop().call_later(1, self._expire, req)
            return
        if req.phase not in _TERMINAL:
            req.finish("expired")
        if req.result == "connected":
            self._greetings.pop(req.channel_id, None)
        req.timer = asyncio.get_running_loop().call_later(
            60, self._requests.pop, req.setup_id, None
        )

    def _lookup(self, setup_id: str, session: str) -> _Request:
        req = self._requests.get(setup_id)
        if not req or (session and req.session != session):
            raise ChannelConfigError("Telegram setup is unavailable. Start a new setup.")
        return req

    def status(
        self,
        setup_id: str,
        *,
        public: bool = False,
        session: str = "",
        agents: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        req = self._lookup(setup_id, session)
        if agents is not None and req.mode == "connect" and req.phase == "confirm" and not req.busy:
            # A re-created Agent must be reviewed again even when its ID is reused.
            previous = {a["id"]: a.get("created_at") for a in req.agents}
            if previous != {a["id"]: a.get("created_at") for a in agents}:
                req.confirmation = secrets.token_urlsafe(24)
            req.agents = agents
        result: dict[str, Any] = {
            "setup_id": req.setup_id,
            "mode": req.mode,
            "phase": req.phase,
            "channel_id": req.channel_id,
            "agent_id": req.agent_id,
            "agents": [
                {key: value for key, value in agent.items() if key != "created_at"}
                for agent in req.agents
            ],
            "managers": self._accounts.managers() if req.mode == "connect" else [],
            "expires_at": req.expires_at,
            "result": req.result,
            "error": req.error,
            "bot": bot_details(req.bot) if req.bot else None,
            "contact": chat_details(req.contact) if req.contact else None,
        }
        if not public and not session:
            result["confirmation"] = req.confirmation
            if req.link:
                result["link"] = req.link
        return result

    async def begin(
        self,
        *,
        mode: str = "connect",
        channel_id: str = "",
        agent_id: str = "",
        session: str = "",
        agents: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if existing := self.pending(session):
            current = self._requests[existing]
            if current.original[:2] != (mode, channel_id) or (
                agent_id and agent_id != current.original[2]
            ):
                raise ChannelConfigError(
                    "Finish or cancel the pending Telegram setup in this Session first."
                )
            return self.status(existing, public=True)
        if len(self._requests) >= 128:
            raise ChannelConfigError("Too many Telegram setup requests. Try again later.")
        if mode == "connect":
            if (
                channel_id
                or not agents
                or (agent_id and not any(a["id"] == agent_id for a in agents))
            ):
                raise ChannelConfigError("Choose one of your Agents for a new Telegram bot.")
            chats = [a["id"] for a in agents if a["kind"] == "chat"]
            if not agent_id and len(chats) == 1:
                agent_id = chats[0]
        elif mode in ("invite", "group", "rotate") and not agent_id:
            agent_id = self._accounts.config(channel_id).agent_id
        else:
            raise ChannelConfigError("Choose a Telegram setup operation and its Channel.")
        setup_id = new_id("tgs", claim=lambda key: key not in self._requests)
        req = _Request(setup_id, mode, channel_id, agent_id, session, agents)
        self._prepare(req)
        self._requests[setup_id] = req
        req.expires_at = (datetime.now(UTC) + timedelta(seconds=_LIFETIME)).isoformat()
        req.timer = asyncio.get_running_loop().call_later(_LIFETIME, self._expire, req)
        return self.status(setup_id, public=True)

    def _prepare(self, req: _Request) -> None:
        if req.mode == "connect":
            return
        config = self._accounts.config(req.channel_id)
        req.agent_id = config.agent_id
        req.basis = config.access_review_basis
        req.credential = fingerprint(self._accounts.token(config))
        bot = self._accounts.live_bot(config.id)
        req.bot = bot
        if req.mode in ("invite", "group"):
            if not bot or not config.enabled:
                raise ChannelConfigError("Connect this Telegram bot before inviting a chat.")
            self._pair(req, bot)

    def _pair(self, req: _Request, bot: TelegramBotInfo) -> None:
        req.bot = bot
        req.phase = "pair"
        req.payload = "vbot_" + secrets.token_urlsafe(24)
        action = "startgroup" if req.mode == "group" else "start"
        req.link = f"https://t.me/{quote(bot.username, safe='')}?{action}={req.payload}"

    async def step(
        self,
        setup_id: str,
        action: str,
        *,
        token: str = "",
        manager_id: str = "",
        name: str = "",
        username: str = "",
        enable_management: bool = False,
        agent_id: str = "",
        confirmation: str = "",
        session: str = "",
        commit: _Commit | None = None,
    ) -> dict[str, Any]:
        req = self._lookup(setup_id, session)
        if session and action != "cancel":
            raise ChannelConfigError("Complete Telegram setup in vBot.")
        if req.busy:
            raise ChannelConfigError("Telegram setup is busy. Check its status.")
        if req.phase in _TERMINAL:
            return self.status(setup_id, session=session)
        req.busy = True
        try:
            if action == "cancel":
                req.finish("cancelled")
            elif action == "reset":
                if req.phase == "failed" and self.pending(req.session):
                    raise ChannelConfigError(
                        "Finish or cancel the newer Telegram setup in this Session first."
                    )
                replacement = _Request(setup_id, *req.original, req.session, req.agents)
                self._prepare(replacement)
                req.finish("cancelled")
                if req.timer:
                    remaining = max(0.0, req.timer.when() - asyncio.get_running_loop().time())
                    req.timer.cancel()
                    replacement.timer = asyncio.get_running_loop().call_later(
                        remaining, self._expire, replacement
                    )
                replacement.expires_at = req.expires_at
                self._requests[setup_id] = replacement
            elif action == "token" and req.phase == "token":
                token = token.strip()
                bot = await TelegramSetupApi(token).inspect_bot()
                if req.phase == "token":
                    self._accept_token(req, bot, token)
            elif action == "manage" and req.mode == "connect" and req.phase == "token":
                await self._manage(req, manager_id, name, username, enable_management)
            elif action in {"confirm", "relink"} and req.phase in {"confirm", "rotate"}:
                if not confirmation or req.confirmation != confirmation:
                    raise ChannelConfigError("The selection changed. Review it again.")
                if action == "relink":
                    if req.mode != "connect" or not req.bot or not req.token:
                        raise ChannelConfigError("Start a new Telegram setup.")
                    req.contact = None
                    req.confirmation = ""
                    self._pair(req, req.bot)
                    self._watch(req, lambda: self._wait(req))
                else:
                    await self._confirm(req, agent_id, commit)
            else:
                raise ChannelConfigError("Check the current Telegram setup step before continuing.")
            return self.status(setup_id, session=session)
        finally:
            req.busy = False

    def _checked(self, req: _Request) -> ChannelConfig:
        config = self._accounts.config(req.manager_id or req.channel_id)
        if (
            config.access_review_basis != req.basis
            or fingerprint(self._accounts.token(config)) != req.credential
        ):
            raise ChannelConfigError("The Telegram Channel changed. Start setup again.")
        return config

    def _accept_token(self, req: _Request, bot: TelegramBotInfo, token: str) -> None:
        if bot.webhook:
            raise ChannelConfigError("This bot has a webhook. Disconnect the other service first.")
        matches = self._accounts.registered(bot.id)
        if len(matches) > 1:
            raise ChannelConfigError(
                "This bot is configured on several Channels. Check their tokens."
            )
        if req.mode == "rotate":
            self._checked(req)
            if not matches or matches[0].id != req.channel_id:
                raise ChannelConfigError(
                    "This token belongs to a different bot. Add it separately."
                )
        if matches:
            if req.manager_id:
                raise ChannelConfigError("This bot is already connected.")
            current = matches[0]
            active = self._accounts.live_bot(current.id)
            previous = self._accounts.token(current)
            if (active and active.id != bot.id) or (
                previous and not previous.startswith(bot.id + ":")
            ):
                raise ChannelConfigError(
                    "This bot's saved token and connection disagree. Check its credentials first."
                )
            req.channel_id, req.agent_id = current.id, current.agent_id
            req.bot = bot
            if previous == token:
                req.finish("done", "already_connected")
                return
            req.mode, req.token = "rotate", token
            req.basis = current.access_review_basis
            req.credential = fingerprint(previous)
            req.review(None)
            return
        if any(
            other is not req
            and other.bot
            and other.bot.id == bot.id
            and other.mode == "connect"
            and other.phase in {"pair", "confirm"}
            for other in self._requests.values()
        ):
            raise ChannelConfigError("This bot is already being connected. Finish its open setup.")
        req.token = token
        self._pair(req, bot)
        self._watch(req, lambda: self._wait(req))

    async def _wait(self, req: _Request) -> None:
        api = TelegramSetupApi(req.token)
        contact = await api.wait_for_start(req.payload)
        if req.phase != "pair":
            return
        if contact.kind != "direct" or (req.creator and req.creator != contact.chat_id):
            raise ChannelConfigError("Open the bot from the Telegram account that created it.")
        req.review(contact)

    async def _manage(
        self, req: _Request, manager_id: str, name: str, username: str, enable: bool
    ) -> None:
        name, username = name.strip(), username.strip().removeprefix("@")
        if not (
            1 <= len(name) <= 64 and re.fullmatch(r"[a-z0-9_]{2,29}bot", username, re.I | re.ASCII)
        ):
            raise ChannelConfigError("Choose a name and a 5–32 character username ending in bot.")
        config = self._accounts.config(manager_id)
        active = self._accounts.live_bot(manager_id)
        if (
            not active
            or not config.enabled
            or not any(c.isdecimal() for c in config.allowed_chat_ids)
        ):
            raise ChannelConfigError("Choose a connected bot with an approved private chat.")
        req.manager_id = manager_id
        req.basis = config.access_review_basis
        token = self._accounts.token(config)
        req.credential = fingerprint(token)
        try:
            api = TelegramSetupApi(token)
            info = await api.inspect_bot()
            self._checked(req)
            if info.id != active.id or info.webhook:
                raise ChannelConfigError("Reconnect the manager bot before continuing.")
            if req.phase == "cancelled":
                return
            self._accounts.set_management_enabled(manager_id, info.id, info.can_manage_bots)
            if not info.can_manage_bots:
                if not enable:
                    raise ChannelConfigError("Allow this bot to manage new bots first.")
                await api.enable_management()
                self._accounts.set_management_enabled(manager_id, info.id, True)
                _LOGGER.info("Telegram bot management enabled (channel=%s)", manager_id)
            self._checked(req)
            if req.phase == "cancelled":
                return
            if any(
                other.manager_id == manager_id
                and other.manager_username == username.lower()
                and other.phase == "managed"
                for other in self._requests.values()
            ):
                raise ChannelConfigError("Finish the pending setup for this username first.")
            req.manager_username = username.lower()
            manager = quote(info.username, safe="")
            req.link = f"https://t.me/newbot/{manager}/{username}?name={quote(name, safe='')}"
            req.phase = "managed"
        finally:
            if req.phase != "managed":
                req.manager_id = ""

    def receive_managed(
        self, channel_id: str, token: str, creator: str, bot_id: str, username: str
    ) -> None:
        for req in self._requests.values():
            if (
                req.phase == "managed"
                and req.manager_id == channel_id
                and not req.task
                and req.credential == fingerprint(token)
                and req.manager_username == username.lower()
            ):
                try:
                    config = self._checked(req)
                except ChannelError:
                    continue
                if creator in config.allowed_chat_ids and creator.isdecimal():
                    req.creator = creator
                    self._watch(req, partial(self._fetch_managed, req, token, bot_id))
                    return

    async def _fetch_managed(self, req: _Request, manager_token: str, bot_id: str) -> None:
        token = await TelegramSetupApi(manager_token).managed_token(bot_id)
        bot = await TelegramSetupApi(token).inspect_bot()
        self._checked(req)
        if bot.id != bot_id or bot.username.lower() != req.manager_username:
            raise ChannelConfigError("Telegram returned a different bot. Start setup again.")
        if req.phase == "managed":
            self._accept_token(req, bot, token)

    def greeting_pending(self, channel_id: str, token: str, chat_id: str) -> bool:
        greeting = self._greetings.get(channel_id)
        return greeting is not None and greeting[:2] == (fingerprint(token), chat_id)

    def receive_start(
        self, channel_id: str, token: str, payload: str, contact: TelegramContact
    ) -> bool:
        """Return True only for the already approved new bot's private greeting."""
        digest = fingerprint(token)
        if self._greetings.get(channel_id) == (digest, contact.chat_id, fingerprint(payload)):
            del self._greetings[channel_id]
            return True
        for req in self._requests.values():
            if (
                req.phase == "pair"
                and req.channel_id == channel_id
                and req.mode in {"invite", "group"}
                and req.credential == digest
                and req.payload == payload
                and contact.kind == ("group" if req.mode == "group" else "direct")
            ):
                req.review(contact)
                break
        return False

    def _watch(self, req: _Request, operation: Callable[[], Coroutine[Any, Any, None]]) -> None:
        async def watch() -> None:
            try:
                await operation()
            except ChannelError as error:
                req.finish("failed")
                req.error = error.user_message
                _LOGGER.warning("Telegram setup failed (reason=%s)", type(error).__name__)
            except Exception:
                req.finish("failed")
                req.error = "Unable to complete Telegram setup. Try again."
                _LOGGER.exception("Telegram setup failed")

        task = asyncio.create_task(watch(), name=f"telegram-setup:{req.setup_id}")
        req.task = task
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _confirm(self, req: _Request, agent_id: str, commit: _Commit | None) -> None:
        if req.mode != "connect" and agent_id:
            raise ChannelConfigError("Change the Agent separately in Channel settings.")
        selected = agent_id or req.agent_id
        agent = next((a for a in req.agents if a["id"] == selected), None)
        if not agent:
            raise ChannelConfigError("Choose the Agent that will answer.")
        assert req.bot is not None
        if req.mode in {"connect", "rotate"}:
            # The operator may have spent several minutes in Telegram since verification.
            verified = await TelegramSetupApi(req.token).inspect_bot()
            if verified.webhook:
                raise ChannelConfigError(
                    "This bot has a webhook. Disconnect the other service first."
                )
            if verified.id != req.bot.id or verified.username != req.bot.username:
                raise ChannelConfigError("This bot changed. Start Telegram setup again.")
        if "created_at" in agent and agent["created_at"] != await self._db.run_async(
            self._identity, selected
        ):
            raise ChannelConfigError("The Agent changed. Start Telegram setup again.")
        if req.phase == "cancelled":
            return
        if req.mode == "rotate":
            assert commit is not None
            self._checked(req)
            await commit("rotate", req.channel_id, selected, req.token, "")
            req.finish("done", "rotated")
            return

        contact = req.contact
        assert contact is not None
        if req.mode == "connect":
            assert commit is not None
            if req.manager_id:
                self._checked(req)
            if self._accounts.registered(req.bot.id):
                raise ChannelConfigError("The bot was connected elsewhere. Check your Channels.")
            channel_id = new_id("tg")
            self._greetings[channel_id] = (
                fingerprint(req.token),
                contact.chat_id,
                fingerprint(req.payload),
            )
            try:
                await commit("connect", channel_id, selected, req.token, contact.chat_id)
            except BaseException:
                self._greetings.pop(channel_id, None)
                raise
            self._accounts.remember(req.token, contact)
            req.channel_id, req.agent_id = channel_id, selected
            req.finish("done", "connected")
            return

        config = self._checked(req)
        if not config.enabled:
            raise ChannelConfigError("Enable the Telegram Channel before inviting a chat.")
        token = self._accounts.token(config)
        if contact.chat_id not in config.allowed_chat_ids:
            await self._update(
                config.id,
                allowed_chat_ids=[*config.allowed_chat_ids, contact.chat_id],
                access_review_basis=req.basis,
            )
        self._accounts.remember(token, contact)
        req.finish("done", "allowed")

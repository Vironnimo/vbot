"""Channel Session anchors, active continuation pointers and metadata.

A conversation's derived anchor Session id is stable. ``/new``, origin-bound
Run taps and platform chat-id migrations move the conversation to another
Session by storing a pointer in the Channel state (the "Wegweiser"); without a
pointer the anchor itself is the active Session. ``/new`` points at a fresh
Session id that the conversation's next message creates. Session metadata carries only
the Channel context of each Session.

The async entry points take one worker hop per database: pointer work runs on
the Channel state's own pool (``ConversationPointerStore.run_async``), Session
work on the Session database's pool (``ChatSessionManager.run_async``).
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable
from dataclasses import replace
from types import EllipsisType
from typing import TYPE_CHECKING, Any, Literal

from core.channels.adapter import (
    ConversationFacts,
    ConversationPointerStore,
    ReplyPlanFacts,
    RouteFacts,
    main_conversation_id,
)
from core.sessions import SessionAddress, SessionNotFoundError, new_session_id
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.channels.config import ChannelConfig
    from core.sessions import ChatSession, ChatSessionManager

_LOGGER = get_logger("channels.routing")

_PLAIN_PLATFORM_ID = re.compile(r"[A-Za-z0-9-]+")
# SESSION_ID_PATTERN's length bound.
_SESSION_ID_MAX_LENGTH = 128


class _ForeignAnchorError(Exception):
    """The derived anchor id names another Channel's own conversation Session."""


def _conversation_anchor(channel_id: str, chat_id: str) -> str:
    return _anchor(channel_id, _anchor_part(chat_id))


def _anchor(channel_id: str, part: str) -> str:
    """Return ``ch-<channel>-<part>``, or a digest form where that exceeds a Session id."""
    anchor = f"ch-{channel_id}-{part}"
    if len(anchor) <= _SESSION_ID_MAX_LENGTH:
        return anchor
    return f"ch-{channel_id}-h{hashlib.sha256(part.encode('utf-8')).hexdigest()}"


def _anchor_session_id(conversation_key: str) -> str:
    """Keep the durable pointer key even when a long Channel id exceeds the Session limit."""
    if len(conversation_key) <= _SESSION_ID_MAX_LENGTH:
        return conversation_key
    return "ch-h" + hashlib.sha256(conversation_key.encode("utf-8")).hexdigest()


def _anchor_part(platform_id: object) -> str:
    """Encode a platform id for a Session id, which allows only ``[A-Za-z0-9_-]``.

    Ids of ``[A-Za-z0-9-]`` only (every Telegram, Discord, Slack, Mattermost and
    WhatsApp id) stay unchanged, so their anchors keep their stable form. In any
    other id, such as an email address, every byte of a character outside that
    set, ``_`` included, becomes ``_`` and two lowercase hex digits.
    """
    text = str(platform_id)
    if _PLAIN_PLATFORM_ID.fullmatch(text):
        return text
    return "".join(
        character
        if _PLAIN_PLATFORM_ID.fullmatch(character)
        else "".join(f"_{byte:02x}" for byte in character.encode("utf-8"))
        for character in text
    )


def _session_address(agent_id: str, session_id: str) -> SessionAddress:
    """Address one Channel Session (channels always run on Identity Agents)."""
    return SessionAddress(project_id=None, agent_id=agent_id, session_id=session_id)


def _owns_anchor(owner: str, session_id: str, metadata: dict[str, Any]) -> bool:
    """Distinguish another Channel's anchor from a deliberate pointer to this Session."""
    platform = metadata.get("platform")
    target = metadata.get("last_reply_target")
    chat_id = metadata.get("platform_conv_id")
    if platform == "whatsapp" and isinstance(target, dict):
        chat_id = target.get("platform_target")
    if session_id in {
        _anchor_session_id(_conversation_anchor(owner, str(chat_id))),
        _anchor_session_id(main_conversation_id(owner)),
    }:
        return True
    # Sessions store the chat id but no user id. Recognize both peer
    # scopes by their stable prefix, including platforms where chat != user.
    for prefix in (f"ch-{owner}-u", f"ch-{owner}-{_anchor_part(chat_id)}-u"):
        if session_id.startswith(prefix):
            user = session_id[len(prefix) :]
            if user and (platform != "telegram" or user.isdecimal()):
                return True
    # A Telegram group upgrade changes the chat id in metadata, but the
    # original negative numeric anchor still belongs to this Channel.
    prefix = f"ch-{owner}--"
    return (
        platform == "telegram"
        and str(chat_id).startswith("-")
        and session_id.startswith(prefix)
        and session_id[len(prefix) :].isdecimal()
    )


class ChannelSessionRouting:
    """Own Channel conversation anchors, active Session pointers and metadata."""

    def __init__(
        self,
        config: ChannelConfig,
        chat_sessions: ChatSessionManager,
        pointers: ConversationPointerStore,
        *,
        telegram_agent_identity: Callable[[str], str | None] | None = None,
    ) -> None:
        self._config = config
        self._chat_sessions = chat_sessions
        self._pointers = pointers
        self._telegram_agent_identity = telegram_agent_identity
        # A migration may arrive while earlier work is still in the old chat's
        # FIFO. Only that engine needs the redirect. Serialize publishing it
        # with navigation on the pointer workers, never on the Event Loop.
        self._navigation_lock = threading.Lock()
        self._migrated_groups: dict[str, str] = {}

    async def _prepare_inbound_route_async(
        self,
        conversation: ConversationFacts,
    ) -> tuple[RouteFacts, ReplyPlanFacts]:
        """Ensure the routed Session exists and refresh its channel metadata.

        A known conversation whose channel context is unchanged costs only reads;
        creation and a changed context commit together in one write.
        """
        reply_plan = self._reply_plan_for(conversation)
        route = await self._route_async(conversation, reply_plan)
        return route, reply_plan

    def _reply_plan_for(self, conversation: ConversationFacts) -> ReplyPlanFacts:
        """Build a reply target without creating or changing a Session."""
        return ReplyPlanFacts(
            channel_id=self._config.id,
            platform_target=conversation.chat_id,
            # Group replies reference the triggering message so it is clear which
            # message the bot answers; DM replies stay plain.
            reply_to_message_id=(conversation.message_id if conversation.kind == "group" else None),
            # Replies follow the message into its thread/topic where the platform
            # models topics inside one chat (Telegram forum topics).
            thread_id=conversation.thread_id,
        )

    async def ensure_channel_session(self, conversation: ConversationFacts) -> RouteFacts:
        """Ensure the Session mirroring a conversation exists with channel context."""
        # Proactive (outbound-only) Sessions get the same channel metadata as inbound
        # ones, so a channel_send-created session is recognizable as a channel session and has
        # a last_reply_target before any inbound message arrives.
        return await self._route_async(
            conversation,
            ReplyPlanFacts(
                channel_id=self._config.id,
                platform_target=conversation.chat_id,
                thread_id=conversation.thread_id,
            ),
        )

    async def live_origin(self, route: RouteFacts) -> RouteFacts | None:
        """Resolve only the existing incarnation at the exact stored address."""
        if not await self.origin_agent_matches(route):
            return None
        try:
            session = await self._chat_sessions.get_async(
                _session_address(route.agent_id, route.session_id)
            )
        except SessionNotFoundError:
            return None
        if route.generation_id not in (None, session.generation_id):
            return None
        return replace(route, generation_id=session.generation_id)

    async def origin_agent_matches(self, route: RouteFacts) -> bool:
        """Check a captured Agent incarnation without stamping an existing origin."""
        if route.agent_identity is None:
            return True
        return await self._pointers.run_async(self.origin_agent_matches_now, route)

    def origin_agent_matches_now(self, route: RouteFacts) -> bool:
        """Read the current Agent on the calling worker before writing a route."""
        if route.agent_identity is None:
            return True
        read_identity = self._telegram_agent_identity
        return read_identity is not None and read_identity(route.agent_id) == route.agent_identity

    async def _route_async(
        self, conversation: ConversationFacts, reply_plan: ReplyPlanFacts
    ) -> RouteFacts:
        """Route to the conversation's active Session, creating it with channel context."""
        route, anchored = await self._pointers.run_async(self._route_facts, conversation)
        try:
            await self._chat_sessions.run_async(
                self._update_session_metadata,
                route,
                conversation,
                reply_plan,
                create_missing=True,
                own_anchor=anchored,
            )
        except _ForeignAnchorError:
            # Another Channel of this Agent derives the same anchor id for one of its own
            # conversations (channel tg with chat -100, channel tg- with chat 100). That
            # Channel keeps the Session; this conversation moves to its own one.
            session_id = await self._pointers.run_async(self._leave_foreign_anchor, conversation)
            route = RouteFacts(agent_id=self._config.agent_id, session_id=session_id)
            await self._chat_sessions.run_async(
                self._update_session_metadata,
                route,
                conversation,
                reply_plan,
                create_missing=True,
            )
            _LOGGER.info(
                "Channel %s conversation moved to Session %s: its anchor Session belongs "
                "to another Channel",
                self._config.id,
                session_id,
            )
        return route

    def _route_facts(self, conversation: ConversationFacts) -> tuple[RouteFacts, bool]:
        """Return the active route and whether it is the conversation's own anchor."""
        # _derive_session_id yields the stable conversation anchor. The active
        # session may have been moved off that anchor by /new (the "Wegweiser"
        # pointer), so route through the pointer instead of straight to the anchor.
        conversation_key = self._derive_session_id(conversation)
        active = self._pointers.active_session_id(self._config.id, conversation_key)
        route = RouteFacts(
            agent_id=self._config.agent_id,
            session_id=active or _anchor_session_id(conversation_key),
        )
        return route, active is None

    async def existing_session(self, route: RouteFacts, *, anchored: bool) -> ChatSession | None:
        """Only an explicit pointer may lead to another Channel's existing Session."""
        try:
            session, metadata = await self._chat_sessions.get_with_metadata_async(
                _session_address(route.agent_id, route.session_id)
            )
        except SessionNotFoundError:
            return None
        if anchored and metadata.get("source_channel_id") != self._config.id:
            return None
        return session

    def _leave_foreign_anchor(self, conversation: ConversationFacts) -> str:
        """Point the conversation at a Session of its own, unless it already moved."""
        session_id = new_session_id()
        previous = self._point_conversation_at_session(
            conversation, session_id, expected_previous=None
        )
        return previous or session_id

    async def migrate_group_conversation(self, old_chat_id: str, new_chat_id: str) -> bool:
        """Repoint a group conversation anchor after a platform chat-id migration.

        Some platforms change a group's chat id in place (Telegram: group →
        supergroup upgrade). The old anchor's active session keeps the full
        history; the new chat id's anchor points at it (single hop), the
        session's channel metadata moves to the new chat id (so proactive sends
        target the live chat), and a note tells the model.
        Returns False when the old conversation has no session to bridge.
        """
        conversation = ConversationFacts(
            platform=self._config.platform,
            channel_id=self._config.id,
            chat_id=old_chat_id,
            user_id=old_chat_id,
            access_scope_id=old_chat_id,
            kind="group",
        )
        while True:
            route, anchored = await self._pointers.run_async(self._route_facts, conversation)
            address = _session_address(route.agent_id, route.session_id)
            async with self._chat_sessions.write_lock(address):
                session = await self.existing_session(route, anchored=anchored)
                result = await self._pointers.run_async(
                    self._bridge_group,
                    conversation,
                    new_chat_id,
                    route,
                    anchored,
                    session is not None,
                )
                if result == "retry":
                    continue
                if result == "skipped" or session is None:
                    return False
                await self._chat_sessions.run_async(
                    self._update_session_metadata,
                    route,
                    replace(conversation, chat_id=new_chat_id),
                    ReplyPlanFacts(channel_id=self._config.id, platform_target=new_chat_id),
                )
                await session.add_note_async(
                    f"This group chat was migrated by the platform to a new chat id "
                    f"(old: {old_chat_id}, new: {new_chat_id}). The conversation continues here.",
                )
                return True

    def _bridge_group(
        self,
        conversation: ConversationFacts,
        new_chat_id: str,
        route: RouteFacts,
        anchored: bool,
        existing: bool,
    ) -> Literal["retry", "skipped", "bridged"]:
        """Publish the new target only while the locked Session is still current."""
        with self._navigation_lock:
            if conversation.chat_id in self._migrated_groups:
                return "skipped"
            if self._route_facts(conversation) != (route, anchored):
                # Navigation won while we waited for the Session write lock.
                return "retry"
            bridged = False
            # /new points at an as-yet uncreated Session. Carry that selection
            # too, but never claim an absent anchor or another Channel's DM.
            if existing or not anchored:
                previous = self._pointers.point_conversation(
                    self._config.id,
                    self._group_conversation_key(new_chat_id),
                    "group",
                    route.session_id,
                    expected_previous=None,
                )
                bridged = previous is None or previous == route.session_id
            self._migrated_groups[conversation.chat_id] = new_chat_id
            return "bridged" if bridged else "skipped"

    def _derive_session_id(self, conversation: ConversationFacts) -> str:
        # Group conversations share one session keyed by chat id and ignore dm_scope.
        if conversation.kind == "group":
            return self._group_conversation_key(
                self._migrated_groups.get(conversation.chat_id, conversation.chat_id)
            )

        # WhatsApp self chats belong to the paired account, even in main DM scope.
        # The original 'self' route keeps its anchor for installations that adopt it.
        if self._config.platform == "whatsapp" and conversation.chat_id != "self":
            return _conversation_anchor(self._config.id, conversation.chat_id)
        scope = self._config.dm_scope
        if scope == "main":
            return main_conversation_id(self._config.id)
        if scope == "per_peer":
            return _anchor(self._config.id, f"u{_anchor_part(conversation.user_id)}")
        if scope == "per_account_channel_peer":
            return _anchor(
                self._config.id,
                f"{_anchor_part(conversation.chat_id)}-u{_anchor_part(conversation.user_id)}",
            )
        return _conversation_anchor(self._config.id, conversation.chat_id)

    def _group_conversation_key(self, chat_id: str) -> str:
        return _conversation_anchor(self._config.id, chat_id)

    def _update_session_metadata(
        self,
        route: RouteFacts,
        conversation: ConversationFacts,
        reply_plan: ReplyPlanFacts,
        *,
        create_missing: bool = False,
        own_anchor: bool = False,
    ) -> None:
        """Re-assert the channel context; unchanged context is not rewritten.

        With *own_anchor*, raise ``_ForeignAnchorError`` instead when the Session is
        another Channel's anchor for one of its chats: the derived id
        ``ch-<channel>-<chat>`` does not show where the channel id ends.
        """
        address = _session_address(route.agent_id, route.session_id)
        if conversation.kind == "group":
            migrated = self._migrated_groups.get(conversation.chat_id)
            if migrated is not None:
                conversation = replace(conversation, chat_id=migrated)
                reply_plan = replace(reply_plan, platform_target=migrated)
        last_reply_target: dict[str, Any] = {
            "channel_id": reply_plan.channel_id,
            "platform_target": reply_plan.platform_target,
        }
        # The thread key is present only while the conversation lives in a topic; a
        # later non-topic message rewrites the dict without it (last-target semantics).
        if reply_plan.thread_id is not None:
            last_reply_target["thread_id"] = reply_plan.thread_id

        def update(metadata: dict[str, Any]) -> None:
            owner = metadata.get("source_channel_id")
            if (
                own_anchor
                and isinstance(owner, str)
                and owner != self._config.id
                and _owns_anchor(owner, route.session_id, metadata)
            ):
                raise _ForeignAnchorError(route.session_id)
            metadata.update(
                {
                    "source_channel_id": self._config.id,
                    "platform": conversation.platform,
                    "platform_conv_id": "self"
                    if conversation.platform == "whatsapp"
                    else conversation.chat_id,
                    "last_reply_target": last_reply_target,
                }
            )

        if route.generation_id is not None:
            # An exact origin (the Session that sent the replied-to message, from the
            # WebUI or another Channel's conversation) keeps what it is; only its
            # reply target follows this chat, for its later answers and Tools.
            def retarget(metadata: dict[str, Any]) -> None:
                metadata["last_reply_target"] = {
                    **last_reply_target,
                    "platform": conversation.platform,
                }

            self._chat_sessions.mutate_metadata(
                address, retarget, expected_generation_id=route.generation_id
            )
        else:
            self._chat_sessions.ensure_metadata(address, update, create_missing=create_missing)

    async def _apply_continuation_navigation_async(
        self,
        route: RouteFacts,
        conversation: ConversationFacts,
        reply_plan: ReplyPlanFacts,
    ) -> None:
        await self._chat_sessions.run_async(
            self._update_session_metadata, route, conversation, reply_plan
        )
        await self._pointers.run_async(
            self._point_conversation_at_session, conversation, route.session_id
        )

    async def _move_to_new_session_async(self, conversation: ConversationFacts) -> None:
        """Point the conversation at a Session that does not exist yet.

        Routing creates it with its channel context on the conversation's next message.
        """
        await self._pointers.run_async(
            self._point_conversation_at_session, conversation, new_session_id()
        )

    def _point_conversation_at_session(
        self,
        conversation: ConversationFacts,
        session_id: str,
        *,
        expected_previous: str | None | EllipsisType = ...,
    ) -> str | None:
        """Persist a new active Session and return the pointer it replaced."""
        with self._navigation_lock:
            return self._pointers.point_conversation(
                self._config.id,
                self._derive_session_id(conversation),
                conversation.kind,
                session_id,
                expected_previous=expected_previous,
            )

    def _restore_conversation_pointer(
        self,
        conversation: ConversationFacts,
        previous_session_id: str | None,
        *,
        expected_session_id: str,
    ) -> None:
        """Undo only this tap's pointer, preserving later navigation."""
        self._pointers.restore_conversation_pointer(
            self._config.id,
            self._derive_session_id(conversation),
            previous_session_id,
            expected_session_id=expected_session_id,
        )

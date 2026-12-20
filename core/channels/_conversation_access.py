"""Channel response eligibility and group sender authority."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from core.channels._member_tools import DEFAULT_MEMBER_TOOLS, member_tool_names
from core.channels.adapter import (
    ChannelAccessRegistry,
    ConversationFacts,
)
from core.chat.messages import MessageSender
from core.tools.model_names import model_tool_name
from core.utils.logging import get_logger

if TYPE_CHECKING:
    import regex

    from core.channels.config import ChannelConfig

_LOGGER = get_logger("channels")
_MENTION_MATCH_SECONDS = 0.05


class ChannelAccessPolicy:
    """Resolve response eligibility and group sender authority at admission/dispatch."""

    def __init__(
        self,
        config: ChannelConfig,
        access_registry: ChannelAccessRegistry | None,
        tool_catalog: Callable[[], Sequence[Any]] = tuple,
    ) -> None:
        self._config = config
        self._access_registry = access_registry
        self._tool_catalog = tool_catalog
        self._mention_patterns: tuple[regex.Pattern[str], ...] = ()
        if config.mention_patterns:
            import regex

            self._mention_patterns = tuple(
                regex.compile(pattern, regex.IGNORECASE | regex.VERSION0)
                for pattern in config.mention_patterns
            )

    def should_respond(
        self,
        conversation: ConversationFacts,
        gating_texts: Sequence[str | None] = (),
    ) -> bool:
        """Decide whether one inbound non-command message may trigger a Run.

        Direct conversations always respond. Group conversations respond in
        ``response_mode: "all"``, or in ``"mention"`` mode when the message is addressed:
        platform bot mention, reply to a bot message, or a ``mention_patterns`` wake-word
        match against the supplied texts (message text or media captions).
        """
        if conversation.kind != "group":
            return True
        if self._config.response_mode == "all":
            return True
        if conversation.mentioned_bot or conversation.is_reply_to_bot:
            return True
        return self._matches_mention_patterns(gating_texts)

    def _matches_mention_patterns(self, gating_texts: Sequence[str | None]) -> bool:
        if not self._mention_patterns:
            return False
        deadline = time.monotonic() + _MENTION_MATCH_SECONDS
        for text in gating_texts:
            if not isinstance(text, str):
                continue
            for pattern in self._mention_patterns:
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    if pattern.search(text, timeout=remaining):
                        return True
                except TimeoutError:
                    _LOGGER.debug(
                        "Channel mention matching timed out (channel=%s)", self._config.id
                    )
                    return False
        return False

    def _command_sender_authorized(self, conversation: ConversationFacts) -> bool:
        # DM commands retain their existing behavior. Group Commands use the same
        # immutable ingress role snapshot as messages and reserved Run buttons.
        if conversation.kind != "group":
            return True
        return conversation.sender_role == "admin"

    def origin_sender_authorized(self, conversation: ConversationFacts) -> bool:
        """An exact foreign route requires the original and current group admin role."""
        if conversation.kind != "group":
            return True
        if not self._command_sender_authorized(conversation):
            return False
        registry = self._access_registry
        return (
            registry is None
            or registry.role_for(
                self._config.id,
                conversation.access_scope_id or conversation.chat_id,
                conversation.user_id,
            )
            == "admin"
        )

    def _sender_for(self, conversation: ConversationFacts) -> MessageSender | None:
        # Sender identity is group-only in v1; DM turns stay unattributed.
        if conversation.kind != "group":
            return None
        return MessageSender(
            id=conversation.user_id,
            display_name=conversation.user_display_name or conversation.user_id,
            role=conversation.sender_role or "member",
        )

    async def _snapshot_group_sender(self, conversation: ConversationFacts) -> ConversationFacts:
        """Persist and freeze one group sender's role at Channel ingress."""
        if conversation.kind != "group" or conversation.sender_role is not None:
            return conversation
        access_scope_id = conversation.access_scope_id or conversation.chat_id
        registry = self._access_registry
        role, policy = (
            await registry.snapshot_participant_access(
                self._config.id,
                access_scope_id,
                conversation.user_id,
                conversation.user_display_name or conversation.user_id,
            )
            if registry is not None
            else ("member", DEFAULT_MEMBER_TOOLS)
        )
        return replace(
            conversation,
            access_scope_id=access_scope_id,
            sender_role=role,
            member_tools=policy,
        )

    def _tool_access_for(
        self,
        conversation: ConversationFacts,
    ) -> tuple[Sequence[str] | None, Callable[[str], str | None] | None]:
        """Return the admission ceiling and live pre-dispatch denial resolver."""
        if conversation.kind != "group":
            return None, None
        admitted_role = conversation.sender_role or "member"
        access_scope_id = conversation.access_scope_id or conversation.chat_id
        user_id = conversation.user_id
        registry = self._access_registry

        admitted_policy = conversation.member_tools or DEFAULT_MEMBER_TOOLS
        catalog = self._tool_catalog()
        admitted_names = (
            member_tool_names(admitted_policy, catalog) if admitted_role == "member" else None
        )
        admitted = None if admitted_names is None else frozenset(admitted_names)
        # Discovery checks the same graph once per action and source. Reuse
        # only the expansion of an unchanged selection on an immutable catalog.
        cached = (catalog, admitted_policy if admitted_role == "member" else None, admitted)

        def denial_resolver(tool_name: str) -> str | None:
            nonlocal cached
            current_role = (
                registry.role_for(self._config.id, access_scope_id, user_id)
                if registry is not None
                else admitted_role
            )
            current_policy = (
                registry.member_tools_for(self._config.id, access_scope_id)
                if registry is not None
                else admitted_policy
            )
            live = self._tool_catalog()
            current = None
            if current_role == "member" and current_policy.mode != "all":
                source, previous, current = cached
                if live is not source or not isinstance(live, tuple) or current_policy != previous:
                    current = frozenset(member_tool_names(current_policy, live) or ())
                    cached = (live, current_policy, current)
            if (admitted is None or tool_name in admitted) and (
                current is None or tool_name in current
            ):
                return None
            # Suggest the app once, without its hidden actions or stale names.
            visible = (
                tool.name
                for tool in live
                if getattr(tool, "catalog_visible", True)
                and not getattr(tool, "deferred", False)
                and (admitted is None or tool.name in admitted)
                and (current is None or tool.name in current)
            )
            choices = ", ".join(model_tool_name(name) for name in sorted(visible))
            return "Tool access denied for this group request. " + (
                f"Allowed by group access: {choices}."
                if choices
                else "No Tools are allowed by group access."
            )

        return admitted_names, denial_resolver

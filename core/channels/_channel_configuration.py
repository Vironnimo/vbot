"""Channel config transactions, ownership changes and rollback."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.channels._connections import ChannelConnections, _get_running_loop_or_none
from core.channels._conversation_routing import (
    ConversationOwner,
    ConversationSwitch,
    channel_session_choices,
    legacy_channel_selections,
)
from core.channels._whatsapp_operations import WhatsAppSetup
from core.channels.adapter import ChannelAdapter
from core.channels.config import (
    _MUTABLE_FIELDS,
    ChannelConfig,
    ChannelConfigError,
    ChannelError,
    ChannelMailboxGrantConflictError,
    ChannelNotFoundError,
    ChannelPlatformUnavailableError,
    ChannelTelegramGrantsConflictError,
    EmailSettings,
    _normalize_channel_id,
    with_migrated_telegram_chat,
)
from core.channels.platforms import ChannelPlatforms
from core.channels.state import ChannelStateStore
from core.channels.storage import ChannelStorage
from core.utils.ids import is_reserved_name, reserved_name_message
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.agents.agents import AgentStore
    from core.sessions import ChatSessionManager

_LOGGER = get_logger("channels")
_ACCOUNT_SCOPED = frozenset({"slack", "mattermost"})


class _ChannelConfiguration(ABC):
    """Configuration transactions shared by the live Channel service and startup recovery."""

    _connections: ChannelConnections
    _platforms: ChannelPlatforms

    def __init__(
        self,
        chat_sessions: ChatSessionManager,
        agent_store: AgentStore,
        credential_resolver: Callable[[str], str],
        data_root: str | Path,
    ) -> None:
        self._chat_sessions = chat_sessions
        self._agent_store = agent_store
        self._credential_resolver = credential_resolver
        self._storage = ChannelStorage(Path(data_root))
        self._channel_root = Path(data_root) / "channels"
        # channels.db holds the durable state of every configured Channel. A
        # Channel whose config exists is registered, including after its state
        # database came back from an older data snapshot. State recorded for
        # another platform than the config names (a platform change that did
        # not reach channels.db, or a hand-edited config) is reset here.
        self._state = ChannelStateStore.open(Path(data_root))
        try:
            platforms = self._storage.platforms()
            configs = self._storage.snapshot()
            for reset_id in self._state.adopt(
                platforms, agents={config.id: config.agent_id for config in configs}
            ):
                _LOGGER.info("Channel state reset for a new platform (channel=%s)", reset_id)
            for config in configs:
                self._reconcile_conversations(config)
        except BaseException:
            self._state.close()
            raise
        self._whatsapp = WhatsAppSetup(self._channel_root)
        # Channel ids whose config change (create, update, enable, disable,
        # delete, or the config read of a restart) is in flight off the Event
        # Loop; every other change of such a Channel is refused meanwhile.
        self._pending_config_changes: set[str] = set()
        # Public changes own the lease across their off-loop read/write steps.
        # Telegram migration handlers take the same lease on their worker, so
        # neither can save a full config based on the other's stale snapshot.
        self._config_leases: dict[str, threading.Lock] = {}
        self._held_config_leases: set[str] = set()
        # A group id changed by a draining Telegram handler also belongs in
        # the previous config if the Agent or platform change rolls back.
        self._rollback_chat_migrations: dict[str, list[tuple[str, str, str | None]]] = {}
        self._tool_registration_lock = asyncio.Lock()
        self._notify_tool_registration_changed_hook: Callable[[frozenset[str]], None] | None = None

    @abstractmethod
    def _create_adapter(self, config: ChannelConfig, *, validation: bool = False) -> ChannelAdapter:
        """Preflight with an isolated engine before changing a live adapter."""

    def stop_channel(self, channel_id: str) -> None:
        self._connections.stop_channel(channel_id)

    def list_channels(self) -> list[ChannelConfig]:
        """Return all persisted channels, enabled and disabled.

        Reads the owner's published configuration snapshot without disk I/O.
        ``list_channels_async`` refreshes that snapshot from current files.
        """
        return self._storage.snapshot()

    async def list_channels_async(self) -> list[ChannelConfig]:
        """Return all persisted channels, read on the state database's worker pool.

        Like ``list_channels``, a config that fails to load is skipped with a
        logged warning.
        """
        return await self._state.database.run_async(self._storage.load_all)

    async def get_channel(self, channel_id: str) -> ChannelConfig:
        """Read one ``channel.json`` on the state database's worker pool.

        Raises ``ChannelNotFoundError`` when the Channel has no config and
        ``ChannelConfigError`` when its id is invalid or its config fails to
        load, which a listing skips instead.
        """
        return await self._state.database.run_async(self._storage.get, channel_id)

    async def _get_start_config(
        self, channel_id: str, override: ChannelConfig | None
    ) -> ChannelConfig:
        def prepare() -> ChannelConfig:
            if override is None:
                config = self._storage.get(channel_id)
            else:
                config = replace(override)
                config.validate()
            if config.enabled:
                self._validate_agent_exists(config.agent_id)
            return config

        config = await self._state.database.run_async(prepare)
        if config.enabled and await self._state.run_async(self._owner_change, config) is not None:
            # Supervised and deferred starts can observe a new account even
            # when channel.json still refers to the same credential slot.
            async with self._config_change(channel_id):
                if self._storage.cached(channel_id) != config:
                    raise ChannelError("Channel changed while preparing a restart")
                config = await self._refresh_conversation_owner(config)
        return config

    async def create_channel(self, config: ChannelConfig) -> None:
        """Validate and persist one channel config, then start it when enabled.

        Writing ``channel.json`` and registering the Channel in ``channels.db``
        run as one unit on the state database's worker pool, off the Event Loop.
        A failure of either write, of the adapter start, or a cancellation after
        the unit ran removes both again. Other changes of this Channel id are
        refused until the create settles.
        """
        if not isinstance(config, ChannelConfig):
            raise ChannelConfigError("config must be a ChannelConfig instance")
        config.validate()
        self._platforms.validate(config)
        # The id names the Channel's directory; existing Channels keep theirs.
        if is_reserved_name(config.id):
            raise ChannelConfigError(reserved_name_message("Channel id", config.id))
        self._require_idle(config.id)

        async with self._config_change(config.id):
            await self._state.database.run_async(self._validate_config_agents, config)
            try:
                await self.get_channel(config.id)
            except ChannelNotFoundError:
                pass
            else:
                raise ChannelConfigError(f"Channel already exists: {config.id}")

            self._preflight_adapter_start(config)
            persisted: str | None = None

            def persist() -> None:
                nonlocal persisted
                persisted = self._persist_created_channel(config)

            try:
                await self._state.database.run_async(persist)
                if config.enabled:
                    await self._start_saved_channel(config)
            except BaseException:
                if persisted is not None:
                    await _settle(
                        self._state.database.run_async(
                            self._rollback_created_channel, config.id, persisted
                        ),
                        "Rollback failed while removing newly created channel "
                        f"(channel={config.id})",
                    )
                raise

    async def update_channel(
        self,
        channel_id: str,
        *,
        mailbox_grant_basis: str | None = None,
        access_review_basis: str | None = None,
        require_no_mailbox_access: bool = False,
        telegram_grants_basis: str | None = None,
        **fields: Any,
    ) -> None:
        """Update mutable fields, persist them, and rebuild the adapter to match.

        ``channel.json`` is read and written on the state database's worker
        pool, off the Event Loop; ordering and rollback follow
        ``_change_config``. Other changes of this Channel are refused until the
        update settles.
        """
        normalized_id = _normalize_channel_id(channel_id)
        self._require_idle(normalized_id)
        async with self._config_change(normalized_id):
            config = await self.get_channel(normalized_id)
            _check_access_review(config, access_review_basis)
            unknown_fields = sorted(set(fields) - _MUTABLE_FIELDS)
            if unknown_fields:
                joined = ", ".join(unknown_fields)
                raise ChannelConfigError(f"Unsupported channel fields: {joined}")
            if telegram_grants_basis is not None and telegram_grants_basis != (
                config.telegram_grants_basis or ""
            ):
                raise ChannelTelegramGrantsConflictError(
                    "The Telegram Channel changed. Reload the Channel and review its chat grants."
                )
            email_patch = fields.get("email")
            grant_requested = (
                email_patch.mailbox_access is True
                if isinstance(email_patch, EmailSettings)
                else isinstance(email_patch, Mapping) and email_patch.get("mailbox_access") is True
            )
            if mailbox_grant_basis is not None:
                if not grant_requested:
                    raise ChannelConfigError("A mailbox grant basis requires an explicit grant")
                if mailbox_grant_basis != config.mailbox_grant_basis:
                    raise ChannelMailboxGrantConflictError(
                        "The email Channel's Agent or account changed. Reload the Channel "
                        "and review its mailbox access before granting it again."
                    )
            if not fields:
                return
            if fields.get("platform", "email") != "email" and "email" not in fields:
                # The mail account belongs to the email platform only.
                fields = {**fields, "email": None}
            elif isinstance(fields.get("email"), Mapping) and config.email is not None:
                # An email update changes only the account fields it names.
                fields = {**fields, "email": config.email.updated(fields["email"])}
            updated = replace(config, **fields)
            if "telegram_grants" not in fields and config.telegram_grants:
                updated.telegram_grants = _retained_telegram_grants(config, updated)
            updated.validate()
            if (
                updated.telegram_grants
                and updated.platform != config.platform
                and "allowed_chat_ids" not in fields
            ):
                raise ChannelConfigError(
                    "Set allowed_chat_ids for Telegram before granting access on a platform change"
                )
            if (
                updated.email is not None
                and updated.email.mailbox_access
                and not grant_requested
                and config.mailbox_grant_basis != updated.mailbox_grant_basis
            ):
                updated.email = replace(updated.email, mailbox_access=False)
            if require_no_mailbox_access:
                if updated.enabled and fields.get("enabled") is True:
                    _refuse_unreviewed_activation(updated)
                if updated.platform == "telegram" and (
                    updated.platform != config.platform
                    or updated.agent_id != config.agent_id
                    or updated.token_env_var != config.token_env_var
                    or updated.allowed_chat_ids != config.allowed_chat_ids
                ):
                    raise ChannelTelegramGrantsConflictError(
                        "This change now affects Telegram access. "
                        "Run the command again to request approval."
                    )
            self._platforms.validate(
                updated, available=updated.enabled or updated.platform != config.platform
            )
            await self._state.database.run_async(self._validate_config_agents, updated)
            self._preflight_adapter_start(updated)
            await self._change_config(config, updated)

    async def delete_channel(self, channel_id: str) -> None:
        """Delete one channel config and state, and stop any active adapter task.

        The adapter stops on the Event Loop; removing the Channel directory with
        its ``channel.json`` and then unregistering the Channel, which drops every
        ``channels.db`` row it owns, run as one unit on the state database's
        worker pool. Other changes of this Channel id are refused until the
        delete settles.
        """
        normalized_id = _normalize_channel_id(channel_id)
        self._require_idle(normalized_id)
        config_removed = False
        resume_if_retained = False

        def remove() -> None:
            nonlocal config_removed
            self._storage.delete(normalized_id)
            config_removed = True
            # Late saves of the stopping adapter are refused once unregistered.
            self._state.unregister(normalized_id)

        try:
            async with self._config_change(normalized_id):
                config = await self.get_channel(normalized_id)
                if config.platform in {"whatsapp", "slack", "mattermost"} and (
                    self._connections.is_running(normalized_id)
                    or self._connections.is_stopping(normalized_id)
                ):
                    raise ChannelError(
                        "Disable the Channel and wait for shutdown or setup "
                        "to finish before removing it"
                    )
                resume_if_retained = config.enabled and self._connections.supervises(normalized_id)
                self.stop_channel(normalized_id)
                self._connections.cancel_pending_start(normalized_id)
                self._release_config_lease(normalized_id)
                stopping = self._connections.stopping(normalized_id)
                if stopping is not None:
                    await asyncio.shield(stopping)
                await self._state.database.run_async(remove)
        finally:
            # The worker settles before a cancellation arrives here, so a
            # completed removal is always followed through.
            if config_removed:
                self._whatsapp.forget(normalized_id)
            elif resume_if_retained:
                self._connections.resume_after_failed_change(normalized_id)

    async def enable_channel(
        self,
        channel_id: str,
        *,
        require_no_mailbox_access: bool = False,
        access_review_basis: str | None = None,
    ) -> None:
        """Enable one channel and start its adapter task."""
        normalized_id = _normalize_channel_id(channel_id)
        self._require_idle(normalized_id)
        await self._enable_channel(
            normalized_id,
            require_no_mailbox_access=require_no_mailbox_access,
            access_review_basis=access_review_basis,
        )

    async def _enable_channel(
        self,
        channel_id: str,
        *,
        require_no_mailbox_access: bool = False,
        access_review_basis: str | None = None,
    ) -> None:
        """Apply enable after public exclusion checks or inside the pairing owner."""
        async with self._config_change(channel_id):
            config = await self.get_channel(channel_id)
            _check_access_review(config, access_review_basis)
            if require_no_mailbox_access:
                _refuse_unreviewed_activation(config)
            await self._state.database.run_async(self._validate_config_agents, config)
            if config.enabled:
                # Nothing to persist; (re)start a stopped or failed adapter.
                config = await self._refresh_conversation_owner(config)
                self._connections.start_validated_channel(config)
                return
            self._platforms.validate(config)
            await self._change_config(config, replace(config, enabled=True))

    async def disable_channel(self, channel_id: str) -> None:
        """Disable one channel and stop its adapter task."""
        normalized_id = _normalize_channel_id(channel_id)
        self._require_idle(normalized_id)
        async with self._config_change(normalized_id):
            config = await self.get_channel(normalized_id)
            if not config.enabled:
                self.stop_channel(normalized_id)
                return
            await self._change_config(config, replace(config, enabled=False))

    def _telegram_migration_account_is_current(self, previous: ChannelConfig, token: str) -> bool:
        current = self._storage.cached(previous.id)
        # A platform switch drains the previous bot before resetting its state.
        # Its verified migrations remain eligible if that switch rolls back.
        source = current if current.platform == "telegram" else previous
        return self._credential_resolver(source.token_env_var) == token

    def record_chat_id_migration(
        self,
        channel_id: str,
        old_chat_id: str,
        new_chat_id: str,
        *,
        expected_token: str | None = None,
    ) -> bool:
        """Persist a platform-side chat-id migration into allowlist and group access.

        Moves the group's admins and participants to the new chat id, swaps the old
        chat id for the new one in ``allowed_chat_ids`` and saves the config without
        restarting the adapter. Returns whether the saved config of this bot
        reflects the migration so the adapter can publish the id change to its
        running configuration. Blocking; the adapter calls it from a worker thread.
        """
        normalized_id = _normalize_channel_id(channel_id)
        with self._config_lease(normalized_id):
            config = self._storage.get(normalized_id)
            # A platform change persists before draining the old Telegram
            # handler. Its ids must not change the replacement's config/state.
            rollback = self._rollback_chat_migrations.get(normalized_id)
            if rollback is not None:
                rollback.append((old_chat_id, new_chat_id, expected_token))
            if config.platform != "telegram":
                return False
            if (
                expected_token is not None
                and self._credential_resolver(config.token_env_var) != expected_token
            ):
                return False
            self._state.migrate_group_access(normalized_id, old_chat_id, new_chat_id)
            if old_chat_id not in config.allowed_chat_ids:
                return new_chat_id in config.allowed_chat_ids
            self._storage.save(with_migrated_telegram_chat(config, old_chat_id, new_chat_id))
        # Both chat ids are Telegram-owned; the allowlist itself shows them.
        _LOGGER.info("Channel allowlist migrated (channel=%s)", normalized_id)
        return True

    def has_enabled_channels(self) -> bool:
        """Return whether a valid Agent owns an enabled Channel."""
        return bool(self.enabled_channel_platforms())

    def enabled_channel_platforms(self) -> frozenset[str]:
        """Return the enabled platforms whose Channels have valid Identity Agents."""
        platforms: set[str] = set()
        for config in self._storage.snapshot():
            if not config.enabled or config.platform in platforms:
                continue
            try:
                self._validate_agent_exists(config.agent_id)
            except ChannelConfigError:
                continue
            platforms.add(config.platform)
        return frozenset(platforms)

    async def refresh_tool_registration(self) -> None:
        """Publish the enabled Channel platforms in scan order."""
        hook = self._notify_tool_registration_changed_hook
        if hook is not None:
            async with self._tool_registration_lock:
                try:
                    platforms = await self._state.database.run_async(self.enabled_channel_platforms)
                    hook(platforms)
                except Exception:
                    _LOGGER.exception("Channel tool-registration hook failed")

    def _agent_identity(self, agent_id: str) -> str | None:
        agent = self._agent_store.find(agent_id)
        return agent.incarnation if agent is not None else None

    def _conversation_owner(self, config: ChannelConfig) -> ConversationOwner:
        # Telegram and Discord ids are global, and WhatsApp already includes
        # the paired account in its conversation keys. Other platforms must
        # establish an account boundary before resuming a saved selection.
        account: str | None
        if config.platform in {"telegram", "discord", "whatsapp"}:
            account = config.platform
        elif config.platform == "email":
            account = replace(config, agent_id="").mailbox_grant_basis
        elif config.platform in _ACCOUNT_SCOPED:
            token = self._credential_resolver(config.token_env_var) if config.token_env_var else ""
            account = (
                hashlib.sha256(
                    json.dumps(
                        [config.platform, config.server_url, config.settings, token], sort_keys=True
                    ).encode()
                ).hexdigest()
                if token
                else None
            )
        else:
            # A contributed platform has no verified account contract.
            account = None
        return ConversationOwner(config.agent_id, self._agent_identity(config.agent_id), account)

    def _owner_change(
        self, config: ChannelConfig
    ) -> tuple[ConversationOwner, ConversationOwner] | None:
        """A credential or Agent can change in place without any change to channel.json."""
        previous = self._state.conversation_owner(config.id)
        if previous is None:
            self._state.claim_conversations(config.id, self._conversation_owner(config))
            return None
        current = self._conversation_owner(config)
        if current == previous or (
            current.identity is None and self._agent_store.find(config.agent_id) is None
        ):
            # An interrupted Agent rename may not have retargeted the config yet.
            return None
        return previous, current

    async def _refresh_conversation_owner(self, config: ChannelConfig) -> ChannelConfig:
        """Recheck ownership and return the config to use after draining the adapter."""
        change = await self._state.run_async(self._owner_change, config)
        if change is None:
            return config
        # A deferred restart runs inside the final phase of the stop task.
        # Its engine already drained and its pending request must stay live.
        if self._connections.stopping(config.id) is not asyncio.current_task():
            self.stop_channel(config.id)
            self._release_config_lease(config.id)
            stopping = self._connections.stopping(config.id)
            if stopping is not None:
                await asyncio.shield(stopping)
                if config.platform == "telegram":
                    # Draining handlers publish migrated chat ids and grants
                    # after the lease is released, before this stop finishes.
                    config = self._storage.cached(config.id)
        if await self._state.run_async(
            self._state.bind_platform, config.id, config.platform, config.agent_id
        ):
            await self._state.run_async(self._state.claim_conversations, config.id, change[1])
            return config
        switch = await self._chat_sessions.run_async(
            channel_session_choices, self._chat_sessions, *change
        )
        await self._state.run_async(
            self._state.clear_agent_routes,
            config.id,
            (config.agent_id, *config.telegram_grants),
            switch=switch,
        )
        return config

    def _reconcile_conversations(self, config: ChannelConfig) -> None:
        """Recover a switch interrupted between channel.json and channels.db."""
        if self._state.needs_conversation_adoption(config.id):
            owner = self._state.conversation_owner(config.id) or self._conversation_owner(config)
            self._state.claim_conversations(
                config.id,
                owner,
                legacy=legacy_channel_selections(self._chat_sessions, config, owner.agent_id),
            )
        change = self._owner_change(config)
        if change is None:
            return
        self._state.clear_agent_routes(
            config.id,
            (config.agent_id, *config.telegram_grants),
            switch=channel_session_choices(self._chat_sessions, *change),
        )

    def _require_idle(self, channel_id: str) -> None:
        """Refuse a change while a config change or WhatsApp operation of it is in flight."""
        self._require_no_config_change(channel_id)
        self._whatsapp.require_idle(channel_id)

    def _require_no_config_change(self, channel_id: str) -> None:
        if channel_id in self._pending_config_changes:
            raise ChannelError("Wait for the current change of this Channel to finish")

    @asynccontextmanager
    async def _config_change(self, channel_id: str) -> AsyncIterator[None]:
        """Mark a config change of ``channel_id`` in flight; refuse overlapping ones."""
        self._require_no_config_change(channel_id)
        if not self._config_lease(channel_id).acquire(blocking=False):
            raise ChannelError("Wait for the current change of this Channel to finish")
        self._held_config_leases.add(channel_id)
        self._pending_config_changes.add(channel_id)
        try:
            yield
        finally:
            self._release_config_lease(channel_id)
            self._pending_config_changes.discard(channel_id)
            if self._notify_tool_registration_changed_hook is not None:
                await settle_before_cancelling(self.refresh_tool_registration())

    def _config_lease(self, channel_id: str) -> threading.Lock:
        return self._config_leases.setdefault(channel_id, threading.Lock())

    def _release_config_lease(self, channel_id: str) -> None:
        if channel_id in self._held_config_leases:
            self._held_config_leases.remove(channel_id)
            self._config_lease(channel_id).release()

    async def _change_config(
        self, previous: ChannelConfig, updated: ChannelConfig, *, agent_renamed: bool = False
    ) -> None:
        """Persist ``updated``, then bring the adapter in line with it.

        The caller holds this Channel's config-change mark. ``channel.json`` is
        written on the state database's worker pool before a healthy adapter is
        disturbed, so a failed write leaves config and connection untouched.
        The adapter then stops and starts on the Event Loop. A platform change
        waits for the old adapter to finish stopping, so its last state writes
        land first, and then resets the Channel state for the new platform
        (``ChannelStateStore.bind_platform``) before the new adapter starts. A
        failed adapter start, or a cancellation once the write ran, restores
        ``previous`` and the adapter it ran.
        """
        channel_id = updated.id
        platform_changed = updated.platform != previous.platform
        agent_changed = updated.agent_id != previous.agent_id and not agent_renamed
        account_changed = (
            previous.platform not in {"telegram", "discord", "whatsapp"}
            and not platform_changed
            and not agent_renamed
            and (previous.token_env_var, previous.server_url, previous.settings, previous.email)
            != (updated.token_env_var, updated.server_url, updated.settings, updated.email)
        )
        previous_owner: ConversationOwner | None = None
        persisted = False
        was_supervised = False
        restore_pointers: Callable[[], None] | None = None

        def persist() -> None:
            nonlocal persisted, previous_owner, account_changed
            if not agent_renamed and not platform_changed and updated.enabled:
                # An external credential update or a previously missing Agent
                # can change ownership without touching a field in channel.json.
                account_changed |= self._owner_change(previous) is not None
            if agent_changed or account_changed:
                previous_owner = self._state.conversation_owner(channel_id)
                if previous_owner is None:
                    previous_owner = self._conversation_owner(previous)
                    self._state.claim_conversations(channel_id, previous_owner)
            self._storage.save(updated)
            persisted = True

        def clear_routes(switch: ConversationSwitch | None) -> None:
            # Keep the compensation even if cancellation arrives while the
            # worker commits. Platform changes retain their own reset policy.
            nonlocal restore_pointers
            if switch is not None and switch.previous == switch.current:
                return
            undo = self._state.clear_agent_routes(
                channel_id, (updated.agent_id, *updated.telegram_grants), switch=switch
            )
            if not platform_changed:
                restore_pointers = undo

        try:
            await self._state.database.run_async(persist)
            was_supervised = self._connections.supervises(channel_id)
            if (
                platform_changed or agent_changed or account_changed
            ) and previous.platform == "telegram":
                self._rollback_chat_migrations[channel_id] = []
            if (
                was_supervised
                or not updated.enabled
                or platform_changed
                or agent_changed
                or account_changed
            ):
                self.stop_channel(channel_id)
            if platform_changed or agent_changed or account_changed:
                # Drained Telegram handlers may be waiting for this lease.
                # They leave the replacement platform alone while retaining id
                # rewrites for rollback. Release before waiting for shutdown.
                self._release_config_lease(channel_id)
                stopping = self._connections.stopping(channel_id)
                if stopping is not None:
                    await asyncio.shield(stopping)
                if platform_changed and await self._state.database.run_async(
                    self._state.bind_platform, channel_id, updated.platform, updated.agent_id
                ):
                    _LOGGER.info("Channel state reset for a new platform (channel=%s)", channel_id)
                if agent_changed or account_changed:
                    # A drained Telegram handler may have migrated its chat id
                    # after persistence. The replacement needs that allowlist.
                    updated = await self.get_channel(channel_id)
                    switch = None
                    if previous_owner is not None and not platform_changed:
                        current_owner = await self._state.database.run_async(
                            self._conversation_owner, updated
                        )
                        switch = await self._chat_sessions.run_async(
                            channel_session_choices,
                            self._chat_sessions,
                            previous_owner,
                            current_owner,
                        )
                    await self._state.database.run_async(clear_routes, switch)
                if platform_changed:
                    updated = await self._refresh_conversation_owner(updated)
            if updated.enabled:
                try:
                    await self._start_saved_channel(updated)
                except Exception as error:
                    if not agent_renamed:
                        raise
                    # The Agent and its Sessions already moved. Missing platform
                    # credentials cannot undo that identity change: retain the
                    # new config and expose/retry the adapter failure normally.
                    self._connections.mark_failed(channel_id, str(error) or type(error).__name__)
                    if not isinstance(error, ChannelPlatformUnavailableError):
                        self._connections.schedule_restart(channel_id)
                    _LOGGER.error(
                        "Cannot restart channel adapter after Agent rename (channel=%s): %s",
                        channel_id,
                        error,
                        exc_info=(type(error), error, error.__traceback__),
                    )
        except BaseException:
            if persisted:
                await self._restore_config(
                    previous,
                    restart_adapter=was_supervised,
                    rebind_state=platform_changed,
                    restore_pointers=restore_pointers,
                )
            raise
        finally:
            self._rollback_chat_migrations.pop(channel_id, None)

    async def _start_saved_channel(self, config: ChannelConfig) -> None:
        await self._state.database.run_async(self._validate_agent_exists, config.agent_id)
        self._connections.start_validated_channel(config)

    def _preflight_adapter_start(self, config: ChannelConfig) -> None:
        if not config.enabled:
            return
        if _get_running_loop_or_none() is None:
            return
        self._create_adapter(config, validation=True)

    def _validate_agent_exists(self, agent_id: str) -> None:
        """Require one of the user's Agents; a built-in Agent never serves a Channel."""
        try:
            agent = self._agent_store.get(agent_id)
        except Exception as error:
            raise ChannelConfigError(f"Unknown agent_id: {agent_id}") from error
        if agent.builtin is not None:
            raise ChannelConfigError(
                f"agent_id {agent_id} is vBot's built-in {agent.name}; choose one of your Agents"
            )

    def _validate_config_agents(self, config: ChannelConfig) -> None:
        self._validate_agent_exists(config.agent_id)
        for agent_id in config.telegram_grants:
            self._validate_agent_exists(agent_id)

    def _persist_created_channel(self, config: ChannelConfig) -> str:
        """Write ``channel.json``, then register the Channel with empty state; all or nothing.

        Blocking; runs on the state database's worker pool.
        """
        document = self._storage.create(config)
        try:
            # A new Channel never inherits state rows left behind under its id.
            self._state.reset(config.id, config.platform)
            self._state.claim_conversations(config.id, self._conversation_owner(config))
        except BaseException:
            self._rollback_created_channel(config.id, document)
            raise
        return document

    def _rollback_created_channel(self, channel_id: str, document: str) -> None:
        """Remove a created Channel's config and registration, logging failures. Blocking."""
        try:
            self._storage.rollback_create(channel_id, document)
        except Exception as error:
            _LOGGER.error(
                "Rollback failed while deleting newly created channel config (channel=%s): %s",
                channel_id,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )
        try:
            self._state.unregister(channel_id)
        except Exception as error:
            _LOGGER.error(
                "Rollback failed while removing newly created channel state (channel=%s): %s",
                channel_id,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )

    async def _restore_config(
        self,
        previous: ChannelConfig,
        *,
        restart_adapter: bool,
        rebind_state: bool = False,
        restore_pointers: Callable[[], None] | None = None,
    ) -> None:
        """Undo a persisted config change; failures are logged, not raised.

        With ``rebind_state`` the Channel state is first bound back to the
        previous platform, which resets it again when the change already reset
        it; this runs to its end even when cancelled meanwhile, so the previous
        adapter never writes into state of the abandoned platform. Restoring
        ``channel.json`` runs to its end before requesting the previous adapter,
        so a deferred start can safely reload the persisted configuration.
        """
        channel_id = previous.id
        self._connections.cancel_pending_start(channel_id)
        cancelled = False
        if rebind_state:
            try:
                await _settle(
                    self._state.database.run_async(
                        self._state.bind_platform, channel_id, previous.platform
                    ),
                    "Rollback failed while restoring the previous platform of channel state "
                    f"(channel={channel_id})",
                )
            except asyncio.CancelledError:
                cancelled = True

        holds_lease = channel_id in self._held_config_leases
        restored = previous

        def restore() -> None:
            nonlocal restored
            with nullcontext() if holds_lease else self._config_lease(channel_id):
                for old_chat_id, new_chat_id, token in self._rollback_chat_migrations.get(
                    channel_id, ()
                ):
                    if (
                        token is not None
                        and self._credential_resolver(restored.token_env_var) != token
                    ):
                        continue
                    # Cancellation can restore Telegram before the first
                    # platform reset, so its existing group access still needs
                    # the migration. After a reset this is an empty-state no-op.
                    self._state.migrate_group_access(channel_id, old_chat_id, new_chat_id)
                    restored = with_migrated_telegram_chat(restored, old_chat_id, new_chat_id)
                self._storage.save(restored)
                if rebind_state:
                    self._state.claim_conversations(channel_id, self._conversation_owner(restored))
                if restore_pointers is not None:
                    restore_pointers()

        try:
            await _settle(
                self._state.database.run_async(restore),
                f"Rollback failed while restoring previous channel config (channel={channel_id})",
            )
        except asyncio.CancelledError:
            cancelled = True
        if restart_adapter and previous.enabled and self._connections.started:
            try:
                await self._start_saved_channel(restored)
            except Exception as error:
                self._connections.mark_failed(channel_id, str(error) or type(error).__name__)
                if not isinstance(error, ChannelPlatformUnavailableError):
                    self._connections.resume_after_failed_change(channel_id)
                _LOGGER.error(
                    "Rollback failed while restarting previous channel adapter (channel=%s): %s",
                    channel_id,
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )
        if cancelled:
            raise asyncio.CancelledError


def _check_access_review(config: ChannelConfig, basis: str | None) -> None:
    if basis is not None and config.access_review_basis != basis:
        raise ChannelConfigError(
            "Channel access changed. Run the command again to request approval."
        )


def _refuse_unreviewed_activation(config: ChannelConfig) -> None:
    if config.email is not None and config.email.mailbox_access:
        raise ChannelMailboxGrantConflictError(
            "The Channel now has a mailbox access grant. Run the command again to request approval."
        )
    if config.telegram_grants:
        raise ChannelTelegramGrantsConflictError(
            "The Channel now has Telegram chat grants. Run the command again to request approval."
        )


def _retained_telegram_grants(
    previous: ChannelConfig, updated: ChannelConfig
) -> dict[str, list[str]]:
    if updated.platform != "telegram" or str(updated.agent_id).strip() != previous.agent_id:
        return {}
    if not isinstance(updated.allowed_chat_ids, list):
        return previous.telegram_grants  # Validation reports the malformed allowlist.
    allowed_chat_ids = {str(chat_id).strip() for chat_id in updated.allowed_chat_ids}
    grants = {}
    for agent_id, chat_ids in previous.telegram_grants.items():
        remaining = [chat_id for chat_id in chat_ids if chat_id in allowed_chat_ids]
        if remaining:
            grants[agent_id] = remaining
    return grants


async def _settle(work: Awaitable[object], failure_message: str) -> None:
    """Finish compensation before cancellation, logging its failure without replacing the cause."""
    task = asyncio.ensure_future(work)
    if task.cancelled():
        return

    async def compensate() -> None:
        try:
            await task
        except Exception as error:
            _LOGGER.error(
                "%s: %s",
                failure_message,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )

    await settle_before_cancelling(compensate())

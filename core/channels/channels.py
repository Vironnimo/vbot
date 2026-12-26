"""Channel configuration, state, and lifecycle management."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

from core.attachments import AttachmentStore
from core.channels import _delivery
from core.channels._adapters import create_adapter
from core.channels._channel_configuration import _ChannelConfiguration
from core.channels._choices import ALLOWED_CHANNEL_PLATFORMS
from core.channels._connections import ChannelConnections, _get_running_loop_or_none
from core.channels._observations import ChannelObservationInbox
from core.channels._telegram_setup import TelegramSetup
from core.channels.adapter import (
    ChannelAdapter,
    DeniedChatFacts,
    FileData,
    RouteFacts,
)
from core.channels.config import (
    ChannelConfig,
    ChannelConfigError,
    ChannelError,
    ChannelNotFoundError,
    _normalize_channel_id,
)
from core.channels.engine import ChannelConversationEngine
from core.channels.mail import InboundMailSink
from core.channels.platforms import (
    ChannelAdapterContext,
    ChannelAdapterFactory,
    ChannelPlatforms,
)
from core.channels.state import RETENTION_BATCH_SIZE
from core.chat.messages import ReplySurface
from core.config_validation import JsonObject
from core.database import DatabaseError
from core.extensions import InteractionButton, InteractionEvent, InteractionResponder
from core.runs import RunAdmissionBlockedError
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.agents.agents import AgentStore
    from core.automation.automation import TriggerService
    from core.channels._conversation_replies import ChannelRetry
    from core.channels._telegram_actions import TelegramAction, TelegramReceipt
    from core.chat.commands import CommandDispatcher
    from core.database import Database
    from core.runs import Run
    from core.sessions import ChatSessionManager, SessionAddress

_LOGGER = get_logger("channels")
_RETENTION_SWEEP_SECONDS = 60 * 60
_sleep = asyncio.sleep


class ChannelService(_ChannelConfiguration):
    """Manage channel config CRUD and adapter task lifecycle."""

    def __init__(
        self,
        trigger_service: TriggerService,
        chat_sessions: ChatSessionManager,
        *,
        agent_store: AgentStore,
        data_root: str | Path,
        credential_resolver: Callable[[str], str],
        attachment_store: AttachmentStore | None = None,
        tool_catalog: Callable[[], Sequence[Any]] = tuple,
        command_dispatcher: CommandDispatcher,
        interaction_dispatcher: (
            Callable[[InteractionEvent, InteractionResponder], Awaitable[bool]] | None
        ) = None,
    ) -> None:
        self._trigger_service = trigger_service
        self._attachment_store = attachment_store
        self._tool_catalog = tool_catalog
        self._command_dispatcher = command_dispatcher
        self._interaction_dispatcher = interaction_dispatcher
        self._platforms = ChannelPlatforms()
        self._builtin_platform_owner = object()
        for platform in sorted(ALLOWED_CHANNEL_PLATFORMS):
            self._platforms.register(
                self._builtin_platform_owner,
                platform,
                {"mattermost": "Mattermost", "whatsapp": "WhatsApp"}.get(
                    platform, platform.title()
                ),
                lambda config, context: self._create_builtin_adapter(config, context),
                settings_schema={"type": "object", "additionalProperties": False},
            )
        super().__init__(chat_sessions, agent_store, credential_resolver, data_root)
        self._observations = ChannelObservationInbox(self._state, chat_sessions, self._storage.get)
        self._observation_tasks: set[asyncio.Task[None]] = set()
        # Owed Run replies and their Session histories move together during an Agent rename.
        self.owed_reply_route_lock = asyncio.Lock()
        self._retention_tasks: set[asyncio.Task[None]] = set()
        self._retention_conditions = LoggedConditions()
        self._connections = ChannelConnections(
            self._storage,
            get_start_config=self._get_start_config,
            validate_agent=self._validate_agent_exists,
            validate_config=self._platforms.validate,
            defer_start=self._platforms.pending,
            new_engine=self._new_engine,
            create_adapter=lambda config: self._create_adapter(config),
            recover_observations=self._recover_observations,
        )
        self.telegram_setup = TelegramSetup(
            self._storage,
            self._connections.adapter,
            self._credential_resolver,
            self.update_channel,
            self._agent_identity,
            self._state.database,
        )
        self._mail_sink: InboundMailSink | None = None

    def register_platform(
        self,
        owner: object,
        platform_id: str,
        label: str,
        factory: ChannelAdapterFactory,
        *,
        settings_schema: Mapping[str, Any] | None = None,
        is_current: Callable[[], bool] = lambda: True,
    ) -> None:
        """Register one platform without replacing another owner or a built-in."""
        self._platforms.register(
            owner,
            platform_id,
            label,
            factory,
            settings_schema=settings_schema,
            is_current=is_current,
        )

    def platform_catalog(self) -> list[dict[str, Any]]:
        """The available platform ids, labels and configuration schemas."""
        return self._platforms.catalog()

    async def release_platforms(self, owner: object) -> None:
        """Withdraw admission before draining the owner's running Channels."""
        platforms = self._platforms.release(owner)
        stops = []
        for config in self._storage.snapshot():
            if config.platform in platforms:
                self.stop_channel(config.id)
                stopping = self._connections.stopping(config.id)
                if stopping is not None:
                    stops.append(stopping)
                if config.enabled:
                    self._connections.mark_failed(
                        config.id, f"Channel platform '{config.platform}' is unavailable"
                    )
        if stops:
            await settle_before_cancelling(asyncio.gather(*stops))

    def resume_platforms(self, owner: object) -> None:
        """Resume retained enabled Channels after the owner's registrations publish."""
        self._connections.resume_platforms(self._platforms.owner_platforms(owner))

    def set_mail_sink(self, sink: InboundMailSink | None) -> None:
        """Bind where email Channels hand the mails no conversation takes (Cron)."""
        self._mail_sink = sink

    def start(self) -> None:
        self._connections.start()
        loop = _get_running_loop_or_none()
        if loop is not None and not any(
            not task.done() and not task.cancelling() for task in self._retention_tasks
        ):
            task = loop.create_task(self._prune_expired_state(), name="channel-retention")
            self._retention_tasks.add(task)
            task.add_done_callback(self._retention_tasks.discard)

    async def _prune_expired_state(self) -> None:
        """Prune at start and hourly, yielding between bounded database batches."""
        while True:
            for label, prune in (
                ("Run-button", self._state.prune_run_button_bindings),
                ("Replaced Telegram bot inbox", self._state.prune_replaced_telegram_inputs),
            ):
                try:
                    while await self._state.run_async(prune) == RETENTION_BATCH_SIZE:
                        pass
                except Exception as error:
                    if self._retention_conditions.started(label, type(error).__name__):
                        expected = isinstance(error, (DatabaseError, OSError))
                        _LOGGER.log(
                            logging.WARNING if expected else logging.ERROR,
                            "%s cleanup deferred (error_type=%s)",
                            label,
                            type(error).__name__,
                            exc_info=not expected,
                        )
                else:
                    if self._retention_conditions.ended(label):
                        _LOGGER.info("%s cleanup recovered", label)
            await _sleep(_RETENTION_SWEEP_SECONDS)

    def stop(self) -> None:
        """Stop the adapters and observation recovery without awaiting them.

        Recovery is durable and resumes at the next start; cancelling it here
        keeps it from outliving the state database when no ``aclose`` follows,
        as after a failed Runtime start.
        """
        self._stop_adapters()
        for task in self._retention_tasks:
            task.cancel()
        for task in self._observation_tasks:
            task.cancel()

    def _stop_adapters(self) -> None:
        self.telegram_setup.stop()
        for setup_task in self._whatsapp.tasks.values():
            setup_task.cancel()
        self._connections.stop()

    def start_channel(
        self,
        channel_id: str,
        *,
        reset_backoff: bool = True,
        config_override: ChannelConfig | None = None,
    ) -> None:
        self._connections.start_channel(
            channel_id, reset_backoff=reset_backoff, config_override=config_override
        )

    def has_active_channels(self) -> bool:
        return self._connections.has_active_channels()

    def is_running(self, channel_id: str) -> bool:
        return self._connections.is_running(_normalize_channel_id(channel_id))

    def is_failed(self, channel_id: str) -> bool:
        return self._connections.is_failed(channel_id)

    def failure_reason(self, channel_id: str) -> str | None:
        return self._connections.failure_reason(channel_id)

    def denied_chats(self, channel_id: str) -> list[DeniedChatFacts]:
        """Read the adapter's local snapshot synchronously."""
        adapter = self._connections.adapter(_normalize_channel_id(channel_id))
        return adapter.denied_chats() if adapter is not None else []

    async def denied_chats_async(self, channel_id: str) -> list[DeniedChatFacts]:
        """Read a status snapshot without waiting on a blocked platform on the Event Loop."""
        return await self._connections.denied_chats(channel_id)

    @property
    def database(self) -> Database:
        """The canonical Channel state database, for data snapshots and status."""
        return self._state.database

    def close(self) -> None:
        """Close the Channel state database after the adapters stopped. Idempotent."""
        self.telegram_setup.stop()
        for task in self._retention_tasks:
            task.cancel()
        self._state.close()

    async def aclose(self) -> None:
        """Stop all channel tasks and await their cancellation/shutdown paths."""
        tasks = self._connections.pending_tasks()
        tasks.extend(self._retention_tasks)
        tasks.extend(self._whatsapp.tasks.values())
        tasks.extend(self.telegram_setup.tasks)
        self._stop_adapters()
        for task in self._retention_tasks:
            task.cancel()
        tasks.extend(self._connections.pending_tasks())

        pending_tasks = _unique_pending_tasks(tasks)
        if pending_tasks:
            await self._connections.finish_extension_stops()
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        # Runs still own their Session leases until Runtime stops Chat next.
        # The inbox is durable; never wait for those leases during shutdown.
        observations = tuple(self._observation_tasks)
        for task in observations:
            task.cancel()
        if observations:
            await asyncio.gather(*observations, return_exceptions=True)
        self._observation_tasks.clear()

    async def restart_channel(self, channel_id: str) -> bool:
        """Rebuild one enabled channel adapter from its current config and credentials.

        Returns whether the channel is enabled and therefore received a start
        request. Disabled channels keep the updated credential for their next
        normal enable without creating an adapter. ``channel.json`` is read on
        the state database's worker pool; other changes of this Channel are
        refused until that read settles.
        """
        normalized_id = _normalize_channel_id(channel_id)
        self._require_idle(normalized_id)
        async with self._config_change(normalized_id):
            config = await self.get_channel(normalized_id)
            await self._state.database.run_async(self._validate_agent_exists, config.agent_id)
            self._preflight_adapter_start(config)

            config = await self._refresh_conversation_owner(config)
            if not config.enabled:
                return False

            self.stop_channel(normalized_id)
            self._connections.start_validated_channel(config)
            return True

    async def telegram_action(
        self,
        channel_id: str,
        action: TelegramAction,
        *,
        agent_id: str,
        origin: RouteFacts | None,
        expected_basis: str | None = None,
    ) -> TelegramReceipt:
        """Perform a Telegram Tool action under the sending Agent's live grant."""
        return await _delivery.telegram_action(
            self,
            channel_id,
            action,
            agent_id=agent_id,
            origin=origin,
            expected_basis=expected_basis,
        )

    async def send(
        self,
        channel_id: str,
        message: str | None,
        platform_target: str,
        *,
        files: list[FileData] | None = None,
        thread_id: str | None = None,
        buttons: list[list[InteractionButton]] | None = None,
        run_origin: RouteFacts | None = None,
        expected_agent_id: str | None = None,
        expected_platform: str | None = None,
    ) -> str | None:
        """Send and return the account-specific WhatsApp destination for recording context."""
        return await _delivery.send(
            self,
            channel_id,
            message,
            platform_target,
            files=files,
            thread_id=thread_id,
            buttons=buttons,
            run_origin=run_origin,
            expected_agent_id=expected_agent_id,
            expected_platform=expected_platform,
        )

    async def whatsapp_reply_target(self, channel_id: str) -> str:
        """Resolve a self destination on a confirmed connection or a routine outage."""
        from core.channels.whatsapp import WhatsAppChannelAdapter

        route = await self._state.run_async(self._state.whatsapp.active_route, channel_id)
        adapter = self._connections.adapter(channel_id)
        if isinstance(adapter, WhatsAppChannelAdapter):
            route = adapter.configured_reply_target(route)
        if route is None:
            raise ChannelConfigError(
                "Choose a WhatsApp account in Channel settings before linking a destination"
            )
        return route

    def _retry_target(
        self, address: SessionAddress, run_id: str, reply_surface: ReplySurface | None
    ) -> ChannelRetry | None:
        if reply_surface is None or not reply_surface.channel_id:
            return None
        engine = self._current_engine(reply_surface.channel_id)
        if engine is None:
            return None
        target = engine.retry_target(address, run_id)
        return target if target is not None and target.surface == reply_surface else None

    def can_retry_run(
        self, address: SessionAddress, run_id: str, reply_surface: ReplySurface | None
    ) -> bool:
        """Only live, uniquely bound Channel turns can supplement a durable retry."""
        return self._retry_target(address, run_id, reply_surface) is not None

    async def retry_run(
        self,
        address: SessionAddress,
        *,
        generation_id: str,
        run_id: str,
        message: str,
        reply_surface: ReplySurface,
    ) -> Run:
        """Continue with the original turn's delivery plan and Tool ceiling."""
        target = self._retry_target(address, run_id, reply_surface)
        if target is None or target.generation_id != generation_id:
            raise RunAdmissionBlockedError("The Channel's original route is no longer available")

        def guard() -> None:
            if self._retry_target(address, run_id, reply_surface) is not target:
                raise RunAdmissionBlockedError(
                    "The Channel's original route is no longer available"
                )

        return await target.replies.retry_run(
            target, run_id=run_id, message=message, start_guard=guard
        )

    async def relay_completion_run(self, run: Run, reply_surface: ReplySurface) -> None:
        """Relay a background completion Run to its Session's latest Channel target."""
        await _delivery.relay_completion_run(self, run, reply_surface)

    async def relay_run_to_chat(
        self,
        run: Run,
        channel_id: str,
        platform_target: str,
        *,
        thread_id: str | None = None,
    ) -> None:
        """Relay one Run's answer to a chat of its Agent's Channel, owed durably first.

        Returns once the Run ended and its answer is owed; the answer reaches the
        chat once the Channel is connected. Raises ``ChannelNotFoundError`` for a
        Channel that is missing or not started and ``ChannelConfigError`` for a
        Channel of another Agent, an invalid target, or a Project Session's Run.
        """
        await _delivery.relay_run_to_chat(
            self, run, channel_id, platform_target, thread_id=thread_id
        )

    async def record_outbound_note(
        self,
        channel_id: str,
        platform_target: str,
        note: str,
        *,
        thread_id: str | None = None,
        skip_session_id: str | None = None,
        expected_agent_id: str | None = None,
        expected_platform: str | None = None,
        telegram_bot_id: int | None = None,
        telegram_basis: str | None = None,
    ) -> bool:
        """Add a Note about a message sent to one chat to the Session mirroring that chat.

        The adapter must be running. A shared Telegram send only annotates an
        existing conversation. Other sends create it when missing. Returns
        False if there is no such Session or it is the sending Session.
        """
        return await _delivery.record_outbound_note(
            self,
            channel_id,
            platform_target,
            note,
            thread_id=thread_id,
            skip_session_id=skip_session_id,
            telegram_bot_id=telegram_bot_id,
            telegram_basis=telegram_basis,
            expected_agent_id=expected_agent_id,
            expected_platform=expected_platform,
        )

    async def ensure_outbound_session(
        self, channel_id: str, platform_target: str, *, thread_id: str | None = None
    ) -> RouteFacts:
        """Ensure the Session mirroring an outbound target chat exists and return its route.

        The adapter resolves the conversation on the Event Loop; its pointer read
        runs on the Channel state's pool and the Session work on the Session
        database's pool.
        """
        normalized_id = _normalize_channel_id(channel_id)
        if not isinstance(platform_target, str) or not platform_target:
            raise ChannelConfigError("platform_target must be a non-empty string")
        adapter = self._connections.active_adapter(normalized_id)
        return await _delivery.outbound_route(adapter, platform_target, thread_id=thread_id)

    async def channel_access(self, channel_id: str) -> JsonObject:
        """Return one Channel's durable identity and per-group access state."""
        return await self._state.access_state(channel_id)

    async def set_channel_member_tools(
        self, channel_id: str, policy: Any, access_scope_id: str | None = None
    ) -> JsonObject:
        """Replace one member Tool ceiling without disturbing the connection."""
        result = await self._state.set_member_tools(channel_id, policy, access_scope_id)
        _LOGGER.info(
            "Channel member Tools updated (channel=%s scope=%s)",
            channel_id,
            "channel" if access_scope_id is None else "group",
        )
        return result

    async def set_channel_self_user_id(self, channel_id: str, user_id: str) -> JsonObject:
        """Set and return one Channel account's own platform identity."""
        return await self._state.set_self_user_id(channel_id, user_id)

    async def grant_channel_group_admin(
        self,
        channel_id: str,
        access_scope_id: str,
        user_id: str,
    ) -> JsonObject:
        """Grant one user admin access in one group and return saved state."""
        return await self._state.grant_group_admin(channel_id, access_scope_id, user_id)

    async def revoke_channel_group_admin(
        self,
        channel_id: str,
        access_scope_id: str,
        user_id: str,
    ) -> JsonObject:
        """Revoke one additional group admin and return saved state."""
        return await self._state.revoke_group_admin(channel_id, access_scope_id, user_id)

    async def owed_reply_keys_moving_with_agent(self, agent_id: str) -> tuple[tuple[str, str], ...]:
        """Identify replies to this Agent's own Sessions for the rename journal."""
        candidates = await self._state.owed_run_reply_keys(agent_id)
        if not candidates:
            return ()
        owned_runs = await self._chat_sessions.runs_moving_with_identity_agent(
            agent_id, list({(session_id, run_id) for _, _, session_id, run_id in candidates})
        )
        return tuple(
            (channel_id, reply_id)
            for channel_id, reply_id, session_id, run_id in candidates
            if (session_id, run_id) in owned_runs
        )

    def retarget_agent_routes(
        self, agent_id: str, new_agent_id: str, keys: Sequence[tuple[str, str]]
    ) -> None:
        """Move journaled replies and the renamed Agent's own Telegram origins."""
        if keys:
            self._state.retarget_owed_run_replies(agent_id, new_agent_id, keys)
        identity, _, _ = self._agent_store.current_session_selection(new_agent_id)
        if identity is not None:
            self._state.retarget_agent_origins(agent_id, new_agent_id, identity)

    async def retarget_agent_routes_async(
        self, agent_id: str, new_agent_id: str, keys: Sequence[tuple[str, str]]
    ) -> None:
        await self._state.run_async(self.retarget_agent_routes, agent_id, new_agent_id, keys)

    def retarget_agent(self, agent_id: str, new_agent_id: str) -> tuple[str, ...]:
        """Move every primary Channel binding or Telegram grant to the new Agent id.

        One step of an Identity Agent rename while this service is not started,
        such as one that completes during startup: only ``channel.json`` changes
        and no adapter starts. Blocking. Once the service runs, adapters hold
        their config, so :meth:`retarget_agent_async` uses the live config
        transaction. Returns the ids of the changed Channels.
        """
        if self._connections.started:
            raise ChannelError("Retarget running Channels through update_channel")
        changed: list[str] = []
        for config in self._storage.load_all():
            if not config.references_agent(agent_id):
                continue
            self._storage.save(_with_retargeted_agent(config, agent_id, new_agent_id))
            changed.append(config.id)
            _LOGGER.debug(
                "Channel retargeted (channel=%s agent=%s new_agent=%s)",
                config.id,
                agent_id,
                new_agent_id,
            )
        return tuple(changed)

    async def retarget_agent_async(self, agent_id: str, new_agent_id: str) -> tuple[str, ...]:
        """Move every primary binding or Telegram grant to the new Agent id from the Event Loop.

        While this service is not started, only ``channel.json`` changes, on the
        state database's worker pool, and no adapter starts (:meth:`retarget_agent`).
        A started service applies each change through the live config transaction,
        including a rebuild of the running adapter. Returns the ids of the changed
        Channels.
        """
        if not self._connections.started:
            return await self._state.database.run_async(self.retarget_agent, agent_id, new_agent_id)
        changed: list[str] = []
        for config in await self.list_channels_async():
            if config.references_agent(agent_id):
                self._require_idle(config.id)
                async with self._config_change(config.id):
                    current = await self.get_channel(config.id)
                    if not current.references_agent(agent_id):
                        continue
                    updated = _with_retargeted_agent(current, agent_id, new_agent_id)
                    await self._state.database.run_async(self._validate_agent_exists, new_agent_id)
                    await self._change_config(current, updated, agent_renamed=True)
                changed.append(config.id)
        return tuple(changed)

    def _new_engine(self, config: ChannelConfig) -> ChannelConversationEngine:
        return ChannelConversationEngine(
            config,
            self._trigger_service,
            self._chat_sessions,
            command_dispatcher=self._command_dispatcher,
            conversation_pointers=self._state,
            pending_replies=self._state,
            owed_reply_route_lock=self.owed_reply_route_lock,
            observation_inbox=self._observations,
            attachment_store=self._attachment_store,
            previous_observations=tuple(self._observation_tasks),
            run_button_binding_registry=self._state if config.platform == "telegram" else None,
            access_registry=self._state,
            tool_catalog=self._tool_catalog,
            telegram_agent_identity=(
                self._agent_identity if config.platform == "telegram" else None
            ),
            current_engine=partial(self._current_engine, config.id),
            current_config=partial(self._storage.cached, config.id),
        )

    def _current_engine(self, channel_id: str) -> ChannelConversationEngine | None:
        try:
            return self._connections.active_engine(channel_id)
        except ChannelNotFoundError:
            return None

    @override
    def _create_adapter(self, config: ChannelConfig, *, validation: bool = False) -> ChannelAdapter:
        return self._platforms.create(
            config,
            ChannelAdapterContext(
                # Constructors can attach their transport before discovering a
                # missing credential. A preflight must never detach live replies.
                engine=self._new_engine(config)
                if validation
                else self._connections.engine_for(config),
                credential_resolver=self._credential_resolver,
                attachment_store=self._attachment_store,
                state_dir=self._channel_root / config.id,
            ),
        )

    def _create_builtin_adapter(
        self, config: ChannelConfig, context: ChannelAdapterContext
    ) -> ChannelAdapter:
        return create_adapter(
            config,
            engine_for=lambda _config: context.engine,
            credential_resolver=self._credential_resolver,
            attachment_store=self._attachment_store,
            state=self._state,
            capture_agent_identity=self._agent_store.capture_creation_identity,
            channel_root=self._channel_root,
            chat_migration_persister=self.record_chat_id_migration,
            migration_account_is_current=self._telegram_migration_account_is_current,
            telegram_setup=self.telegram_setup,
            interaction_dispatcher=self._interaction_dispatcher,
            mail_sink=lambda: self._mail_sink,
        )

    def connection_status(self, channel_id: str) -> dict[str, Any]:
        from core.channels._network_adapter import NetworkChannelAdapter
        from core.channels.email import EmailChannelAdapter

        adapter = self._connections.adapter(_normalize_channel_id(channel_id))
        if isinstance(adapter, (NetworkChannelAdapter, EmailChannelAdapter)):
            return adapter.connection_status()
        return {}

    async def whatsapp_status(self, channel_id: str) -> dict[str, Any]:
        from core.channels._whatsapp_setup import BRIDGE_WORKERS, bridge_ready
        from core.channels.whatsapp import WhatsAppChannelAdapter

        config = await self.get_channel(channel_id)
        if config.platform != "whatsapp":
            raise ChannelConfigError("This operation requires a WhatsApp Channel")
        state_dir = self._channel_root / config.id
        installed = await BRIDGE_WORKERS.for_owner(state_dir).run(bridge_ready, state_dir)
        # Configuration or the adapter can change during the filesystem check.
        config = self._storage.cached(config.id)
        if config.platform != "whatsapp":
            raise ChannelConfigError("This operation requires a WhatsApp Channel")
        adapter = self._connections.adapter(config.id) if config.enabled else None
        return {
            "id": config.id,
            "installed": installed,
            **self._whatsapp.status(config.id),
            **(
                adapter.pairing_status()
                if isinstance(adapter, WhatsAppChannelAdapter)
                else {"state": "disconnected", "qr_image": None}
            ),
        }

    def setup_activities(self) -> list[dict[str, Any]]:
        """Each WhatsApp support installation of this process, from memory only.

        ``{channel_id, state: running}``, ``{channel_id, state: completed}``
        or ``{channel_id, state: failed, error: "setup_failed", message}``; a
        cancelled installation reports nothing.
        """
        return self._whatsapp.activities()

    async def setup_whatsapp(self, channel_id: str) -> dict[str, Any]:
        channel_id = _normalize_channel_id(channel_id)
        operation = self._whatsapp.lock(channel_id)
        async with operation:
            self._require_no_config_change(channel_id)
            status = await self.whatsapp_status(channel_id)
            if self._whatsapp.installing(channel_id):
                return status
            if (
                (await self.get_channel(channel_id)).enabled
                or self._connections.is_running(channel_id)
                or self._connections.is_stopping(channel_id)
            ):
                raise ChannelConfigError("Disable this WhatsApp Channel before installing support")
            self._whatsapp.start(channel_id)
            return await self.whatsapp_status(channel_id)

    async def pair_whatsapp(self, channel_id: str, *, reset: bool = False) -> dict[str, Any]:
        channel_id = _normalize_channel_id(channel_id)
        operation = self._whatsapp.lock(channel_id)
        async with operation:
            self._require_no_config_change(channel_id)
            status = await self.whatsapp_status(channel_id)
            if not status["installed"]:
                raise ChannelConfigError("Install WhatsApp support first")
            if status.get("setup") == "installing":
                raise ChannelConfigError("Wait for WhatsApp support installation to finish")
            if reset or status["state"] == "logged_out":
                from core.channels._whatsapp_setup import BRIDGE_WORKERS, reset_pairing

                self.stop_channel(channel_id)
                stopping = self._connections.stopping(channel_id)
                if stopping is not None:
                    await asyncio.shield(stopping)
                state_dir = self._channel_root / channel_id
                await BRIDGE_WORKERS.for_owner(state_dir).run(reset_pairing, state_dir)
            await self._enable_channel(channel_id)
            _LOGGER.info("WhatsApp pairing requested (channel=%s reset=%s)", channel_id, reset)
            return await self.whatsapp_status(channel_id)

    async def select_whatsapp_account(
        self, channel_id: str, *, choice: str, confirmation: str
    ) -> dict[str, Any]:
        """Apply the operator's choice to the pairing that presented it."""
        from core.channels.whatsapp import WhatsAppChannelAdapter

        if choice not in {"separate", "transfer"} or not confirmation:
            raise ChannelConfigError("Choose separate or transfer using the current confirmation.")
        channel_id = _normalize_channel_id(channel_id)
        operation = self._whatsapp.lock(channel_id)
        async with operation:
            self._require_no_config_change(channel_id)
            config = await self.get_channel(channel_id)
            if config.platform != "whatsapp":
                raise ChannelConfigError("This operation requires a WhatsApp Channel")
            adapter = self._connections.adapter(channel_id) if config.enabled else None
            if not isinstance(adapter, WhatsAppChannelAdapter):
                raise ChannelConfigError("No WhatsApp account choice is pending. Check its status.")
            await settle_before_cancelling(
                adapter.select_account(choice=choice, confirmation=confirmation)
            )
            _LOGGER.info(
                "WhatsApp account choice applied (channel=%s choice=%s)", channel_id, choice
            )
            return await self.whatsapp_status(channel_id)

    def _recover_observations(self, engine: ChannelConversationEngine | None = None) -> None:
        loop = _get_running_loop_or_none()
        if loop is None:
            return
        task = loop.create_task(
            self._observations.recover(exclude_owners=self._connections.observation_owners)
            if engine is None
            else engine.recover_observations(),
            name="channels:observed-context",
        )
        self._observation_tasks.add(task)
        task.add_done_callback(self._observation_tasks.discard)


def _with_retargeted_agent(config: ChannelConfig, source: str, target: str) -> ChannelConfig:
    if config.agent_id == source:
        return replace(config, agent_id=target)
    if target in config.telegram_grants or target == config.agent_id:
        raise ChannelConfigError("The rename target already has access to this Telegram Channel")
    grants = {
        target if agent_id == source else agent_id: chat_ids
        for agent_id, chat_ids in config.telegram_grants.items()
    }
    return replace(config, telegram_grants=grants)


def _unique_pending_tasks(tasks: list[asyncio.Task[None]]) -> list[asyncio.Task[None]]:
    seen: set[asyncio.Task[None]] = set()
    pending_tasks: list[asyncio.Task[None]] = []
    for task in tasks:
        if task.done() or task in seen:
            continue
        seen.add(task)
        pending_tasks.append(task)
    return pending_tasks


__all__ = [
    "ChannelService",
]

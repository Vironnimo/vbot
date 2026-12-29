"""Extension hooks registry and loader for local Python extensions.

Loading is two-phase: ``register(api)`` only *collects declarations* into a
per-extension :class:`ExtensionRecord`; the loader applies hook declarations to
the dispatch table after **all** extensions have finished registering (async
``register()`` coroutines are awaited deterministically first). Extensions never
touch the live dispatch table directly.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager, nullcontext
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from core.extensions import _session_capabilities as session_access
from core.extensions._api import (
    ExtensionAPI,
)
from core.extensions._callbacks import (
    ExtensionHandlerTimeoutError,
    invoke_config_change,
    invoke_extension_handler,
    invoke_lifecycle_fail_open,
    invoke_lifecycle_handler,
)
from core.extensions._capabilities import (
    ExtensionCapabilityInstaller,
    install_interaction_handlers,
    validate_capability_identifiers,
)
from core.extensions._declarations import (
    API_VERSION,
    CommandDeclaration,
    CommandHandler,
    Deny,
    ExtensionDeclarations,
    ExtensionDocumentation,
    ExtensionManifest,
    ExtensionRecord,
    ExtensionRegistrationIdentity,
    ExtensionStatus,
    ExtensionUnavailableError,
    HookContext,
    HookHandler,
    LifecycleHandler,
    Modify,
    PageDeclaration,
    PreparedSessionDelivery,
    PromptBlockDeclaration,
    RecallBackendDeclaration,
    RegisteredHandler,
    Replace,
    SessionCapability,
    SessionCapabilityExpiredError,
    SessionPromptBlockDeclaration,
    SessionRequestContext,
    SessionRuntimeDeclaration,
    ToolBatchDecision,
    ToolCallDecision,
    ToolDeclaration,
    ToolFamilyDeclaration,
    ToolResultValidator,
)
from core.extensions._hook_dispatch import HookDispatch
from core.extensions._loading import (
    _await_pending_registers,
    _await_pending_registers_async,
    _discover_extension_paths,
    _overridden_record,
    _register_extension,
    _run_coroutine_to_completion,
    purge_extension_modules,
    refresh_page_availability,
    resolve_pages,
)
from core.extensions.app_chats import AppChatDeclaration
from core.extensions.contributions import ContributionDeclaration
from core.extensions.notifications import MAX_PAGE_BADGE
from core.extensions.operations import ExtensionHost, ExtensionOperations
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool

if TYPE_CHECKING:
    from core.agents.temporary_execution import InputPolicy
    from core.channels import ChannelService
    from core.chat.commands import CommandDispatcher
    from core.providers import ProviderRegistry
    from core.recall.recall import RecallBackendRegistry
    from core.tools.availability import ToolAccess
    from core.tools.tools import ToolContext, ToolRegistry

_LOGGER = get_logger("extensions")
_LOAD_WORKERS = BoundedWorkerPool(name="extension-load", max_workers=1)


class ExtensionRegistry(HookDispatch):
    def __init__(self) -> None:
        super().__init__()
        self._records: list[ExtensionRecord] = []
        # Set by a scan that read every root; only then does a missing name
        # prove that its Extension is not installed.
        self._discovery_complete = False
        self._capabilities = ExtensionCapabilityInstaller(self._records)
        self._host: ExtensionHost | None = None
        self._owner_hosts: dict[ExtensionRegistrationIdentity, ExtensionHost] = {}
        self._quiesced: set[str] = set()
        self._closing_inputs: set[str] = set()
        self._epoch = uuid.uuid4().hex
        self._registration_retired = False
        self._retired_service_owners: set[str] = set()
        self._integration_owners: dict[str, ExtensionRegistrationIdentity] = {}
        self._integrations_ready = False
        # Pages resolved once per registration, keyed by (Extension, page id).
        # Replaced as a whole, never mutated: worker threads iterate it.
        self._pages: dict[tuple[str, str], tuple[ExtensionRecord, PageDeclaration, Path]] = {}
        self._page_badges: dict[tuple[str, str], int] = {}
        self._page_badge_revision = 0

    def registration_identity(self, name: str) -> ExtensionRegistrationIdentity:
        """Return the current loaded identity for an Extension declaration owner."""
        if not self.is_registration_current(ExtensionRegistrationIdentity(name, self._epoch)):
            raise ValueError(f"Extension is not available: {name}")
        return ExtensionRegistrationIdentity(name, self._epoch)

    def is_registration_current(self, identity: ExtensionRegistrationIdentity) -> bool:
        """Whether an owner identity belongs to this live registry epoch."""
        return (
            isinstance(identity, ExtensionRegistrationIdentity)
            and identity.epoch == self._epoch
            and not self._registration_retired
            and any(
                record.name == identity.name and record.status == "loaded"
                for record in self._records
            )
        )

    def is_service_registration_current(self, identity: ExtensionRegistrationIdentity) -> bool:
        """Whether this owner still admits incoming exported Service calls.

        Shutdown keeps owner-host cleanup capabilities until resource release,
        but stops accepting external operations before shutdown handlers run.
        """
        return (
            self.is_registration_current(identity)
            and identity.name not in self._retired_service_owners
        )

    def current_app_chat_profile(
        self,
        identity: ExtensionRegistrationIdentity,
        profile_id: str,
    ) -> AppChatDeclaration | None:
        """Return the operator chat profile from this live registration only."""
        if not self.is_registration_current(identity):
            return None
        return next(
            (
                record.declarations.app_chat_profiles.get(profile_id)
                for record in self._records
                if record.name == identity.name and record.status == "loaded"
            ),
            None,
        )

    def current_page(
        self, identity: ExtensionRegistrationIdentity, page_id: str
    ) -> tuple[PageDeclaration, Path] | None:
        """Return one current registration's declared page and its resolved entry.

        Reads only memory, so page-scoped requests validate on the Event Loop.
        ``None`` for another or retired epoch, an Extension that is no longer
        loaded, or a page it did not declare. Whether the entry file exists is an
        asset fact that :meth:`page_declarations` and asset delivery check.
        """
        page = self._pages.get((identity.name, page_id))
        if page is None or not self.is_registration_current(identity):
            return None
        _record, declaration, entry = page
        return declaration, entry

    def current_contribution(
        self, identity: ExtensionRegistrationIdentity, contribution_id: str
    ) -> ContributionDeclaration | None:
        """Read a declared contribution only from its exact active owner."""
        if not self.is_registration_current(identity):
            return None
        for record in self._records:
            if record.name == identity.name:
                return next(
                    (
                        item
                        for item in record.declarations.contributions
                        if item.id == contribution_id
                    ),
                    None,
                )
        return None

    def contribution_declarations(
        self,
    ) -> list[tuple[ExtensionRegistrationIdentity, ContributionDeclaration]]:
        """Snapshot current presentation declarations in deterministic load order."""
        if self._registration_retired:
            return []
        return [
            (ExtensionRegistrationIdentity(record.name, self._epoch), item)
            for record in self._records
            if record.status == "loaded"
            for item in record.declarations.contributions
        ]

    def page_declarations(
        self,
    ) -> list[tuple[ExtensionRegistrationIdentity, PageDeclaration, Path]]:
        """Return current pages whose entry file exists, in load order.

        Checks every entry on disk, so callers run it off the Event Loop.
        """
        pages: list[tuple[ExtensionRegistrationIdentity, PageDeclaration, Path]] = []
        if self._registration_retired:
            return pages
        for record, declaration, entry in self._pages.values():
            if record.status != "loaded":
                continue
            if not refresh_page_availability(record, declaration, entry):
                continue
            pages.append(
                (ExtensionRegistrationIdentity(record.name, self._epoch), declaration, entry)
            )
        return pages

    def page_badge(self, identity: ExtensionRegistrationIdentity, page_id: str) -> int:
        return (
            self._page_badges.get((identity.name, page_id), 0)
            if self.current_page(identity, page_id)
            else 0
        )

    def set_page_badge(
        self, identity: ExtensionRegistrationIdentity, page_id: str, count: int
    ) -> int | None:
        """Set one current declared page's count; return a revision only on change."""
        if self.current_page(identity, page_id) is None:
            raise ValueError("Extension page is unavailable")
        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or not 0 <= count <= MAX_PAGE_BADGE
        ):
            raise ValueError(f"Page badge must be an integer from 0 to {MAX_PAGE_BADGE}")
        key = (identity.name, page_id)
        if self._page_badges.get(key, 0) == count:
            return None
        self._page_badges = {**self._page_badges, key: count}
        self._page_badge_revision += 1
        return self._page_badge_revision

    def retire_registration(self) -> None:
        """Invalidate owner capabilities before their declarations are removed.

        A retired registry is about to be replaced: owner hosts, page and
        management operations, Session capabilities, Hooks and interaction
        handlers stop reaching its Extensions immediately, so work arriving while
        the replacement loads fails cleanly or proceeds without Extension hooks
        instead of calling Extensions that are shutting down.
        """
        self._registration_retired = True
        self._clear_handlers()
        self._owner_hosts.clear()
        # Callers may already hold an operations object. Close its admission
        # here, before Channel drain, and detach its Tools with the other Tools.
        for record in self._records:
            operations = record.declarations.operations
            if record.status == "loaded" and operations is not None:
                operations._close_admission()

    @classmethod
    def load(
        cls,
        extensions_dir: Path,
        extra_dirs: list[Path] | None = None,
        *,
        disabled: set[str] | None = None,
        config: dict[str, dict[str, Any]] | None = None,
        bundled_dir: Path | None = None,
        config_provider: Callable[[str], dict[str, Any]] | None = None,
        credential_resolver: Callable[[str], str] | None = None,
    ) -> ExtensionRegistry:
        """Discover, import, register, and apply extensions in two phases.

        Blocking variant for callers without a running event loop (tests,
        synchronous bootstrap): async ``register()`` coroutines run on private
        worker loops behind a deadline-bounded join. On the serving loop use
        :meth:`aload`, which drives the same coroutines without freezing it.
        """
        pending: list[tuple[ExtensionRecord, Any]] = []
        registry = cls._scan_and_collect(
            extensions_dir,
            extra_dirs,
            pending=pending,
            disabled=disabled,
            config=config,
            bundled_dir=bundled_dir,
            config_provider=config_provider,
            credential_resolver=credential_resolver,
        )
        _await_pending_registers(pending)
        registry._apply_declarations()
        registry._interaction_handlers = install_interaction_handlers(registry._records)
        registry._pages = resolve_pages(registry._records)
        return registry

    @classmethod
    async def aload(
        cls,
        extensions_dir: Path,
        extra_dirs: list[Path] | None = None,
        *,
        disabled: set[str] | None = None,
        config: dict[str, dict[str, Any]] | None = None,
        bundled_dir: Path | None = None,
        config_provider: Callable[[str], dict[str, Any]] | None = None,
        credential_resolver: Callable[[str], str] | None = None,
    ) -> ExtensionRegistry:
        """Async :meth:`load` variant for the serving event loop.

        Discovery, imports and synchronous registration run on a bounded loader
        worker. Async registration stays on this loop under its per-registration
        deadline; only after it settles are page paths resolved on the worker and
        declarations applied on this loop. Cancelling an admitted scan waits for
        it and closes the coroutine registrations it collected without starting them.
        """
        pending: list[tuple[ExtensionRecord, Any]] = []
        try:
            registry = await _LOAD_WORKERS.run(
                cls._scan_and_collect,
                extensions_dir,
                extra_dirs,
                pending=pending,
                disabled=disabled,
                config=config,
                bundled_dir=bundled_dir,
                config_provider=config_provider,
                credential_resolver=credential_resolver,
            )
        except BaseException:
            # The worker settles before cancellation reaches here. No collected
            # coroutine has started yet, and no worker can append another one.
            for _, coroutine in pending:
                coroutine.close()
            raise
        await _await_pending_registers_async(pending)
        pages = await _LOAD_WORKERS.run(resolve_pages, registry._records)
        registry._apply_declarations()
        registry._interaction_handlers = install_interaction_handlers(registry._records)
        registry._pages = pages
        return registry

    @classmethod
    def _scan_and_collect(
        cls,
        extensions_dir: Path,
        extra_dirs: list[Path] | None = None,
        *,
        pending: list[tuple[ExtensionRecord, Any]],
        disabled: set[str] | None = None,
        config: dict[str, dict[str, Any]] | None = None,
        bundled_dir: Path | None = None,
        config_provider: Callable[[str], dict[str, Any]] | None = None,
        credential_resolver: Callable[[str], str] | None = None,
    ) -> ExtensionRegistry:
        """Discovery + registration phase shared by :meth:`load` and :meth:`aload`.

        Scans immediate children of each root in this order: the data-dir
        ``extensions_dir`` first, then the user's *extra_dirs*, then the fixed
        *bundled_dir* (the install tree's shipped extensions) **last**. A ``None``
        *bundled_dir* is skipped. Identity is the filesystem name: the
        first root containing a name claims it. Multiple entries claiming the name
        in that root suspend registration. Every copy in a later root becomes an
        ``overridden`` record pointing at the earlier record. A ``disabled`` name
        still **claims** its identity in the earlier root, so disabling a name can
        never silently activate a different copy of it in a later root.

        Extensions named in *disabled* are recorded as ``disabled`` and never
        imported. *config* maps extension name → its ``api.config`` snapshot.
        Async ``register()`` coroutines land in the caller-owned ``pending`` list
        for its awaiter; declarations are applied only after it drains. Keeping
        the list outside the worker lets a cancelled caller close every unstarted
        coroutine after the scan settles, even though its return value is discarded.
        """
        registry = cls()
        disabled_names = set(disabled or ())
        config_map = dict(config or {})
        scan_roots = [extensions_dir, *(extra_dirs or []), bundled_dir]
        claimed: dict[str, ExtensionRecord] = {}
        registry._discovery_complete = True
        for root in scan_roots:
            if root is None:
                continue
            found = _discover_extension_paths(root)
            if found is None:
                registry._discovery_complete = False
                continue
            for name, copies in found.items():
                winner = claimed.get(name)
                if winner is not None:
                    registry._records.extend(_overridden_record(copy, winner) for copy in copies)
                    continue
                record = _register_extension(
                    copies,
                    disabled_names,
                    config_map,
                    pending,
                    config_provider=config_provider,
                    credential_resolver=credential_resolver,
                )
                registry._records.append(record)
                claimed[name] = record
        return registry

    def _apply_declarations(self) -> None:
        """Validate capability keys and install Hooks from each loaded record."""
        for record in self._records:
            if record.status != "loaded":
                continue
            validate_capability_identifiers(record)
            for event, handlers in record.declarations.hooks.items():
                for handler in handlers:
                    self.install_handler(record.name, event, handler)

    def bind_host(self, host: ExtensionHost) -> None:
        self._host = host
        self._owner_hosts.clear()

    def host_for(self, identity: ExtensionRegistrationIdentity) -> ExtensionHost:
        """Return the cached host for one current loaded registration."""
        if not self.is_registration_current(identity):
            raise ValueError("Extension registration is no longer current")
        cached = self._owner_hosts.get(identity)
        if cached is not None:
            return cached
        if self._host is None:
            raise ExtensionUnavailableError("Extension host is not bound")
        owner_host = (
            self._host.for_owner(identity) if self._host.for_owner is not None else self._host
        )
        self._owner_hosts[identity] = owner_host
        return owner_host

    def management(self, name: str) -> ExtensionOperations:
        if self._registration_retired:
            raise ValueError(f"Extension is not available: {name}")
        record = next((item for item in self._records if item.name == name), None)
        if record is None or record.status != "loaded" or record.declarations.operations is None:
            raise ValueError(f"Extension is not available: {name}")
        return record.declarations.operations

    def apply_tools(self, tool_registry: ToolRegistry) -> None:
        self._capabilities.apply_tools(tool_registry)

    def apply_commands(self, command_dispatcher: CommandDispatcher) -> None:
        self._capabilities.apply_commands(command_dispatcher)

    def apply_providers(self, providers: ProviderRegistry) -> None:
        """Install Provider declarations at the per-Runtime Provider registry."""
        from core.extensions._integrations import apply_providers

        apply_providers(self, providers)

    def apply_channels(self, channels: ChannelService) -> None:
        """Install Channel platform factories before their Channels start."""
        from core.extensions._integrations import apply_channels

        apply_channels(self, channels)

    async def release_integrations(
        self,
        providers: ProviderRegistry | None,
        channels: ChannelService | None,
        names: set[str] | None = None,
        *,
        publication: Callable[[], AbstractAsyncContextManager[None]] = nullcontext,
        retire: bool = False,
    ) -> None:
        """Drain owned Channels and withdraw only this registration's Providers."""
        from core.extensions._integrations import release_integrations

        await release_integrations(
            self, providers, channels, names, publication=publication, retire=retire
        )

    def resume_channels(self, channels: ChannelService, *, start: bool = True) -> None:
        """Resume enabled Channels after a fresh Extension registration is ready."""
        from core.extensions._integrations import resume_channels

        resume_channels(self, channels, start=start)

    def prompt_block_declarations(self) -> list[Any]:
        return self._capabilities.prompt_block_declarations()

    def apply_recall_backends(self, recall_registry: RecallBackendRegistry) -> None:
        self._capabilities.apply_recall_backends(recall_registry)

    def secret_sources(self) -> list[Any]:
        """Secret Sources the loaded Extensions declared (``core.secrets.sources``)."""
        return self._capabilities.secret_sources()

    def session_capability(
        self,
        binding: Any,
        tool_registry: ToolRegistry,
    ) -> SessionCapability | None:
        """Return an all-or-nothing private capability set for *binding*.

        A declaration only becomes a grant after its exact Tool registration survived
        collision handling in the live registry.  Bindings identify their owner by
        name, so a Session can never borrow similarly named declarations from a
        different Extension or a retired registry epoch.
        """
        if self._registration_retired:
            return None
        owner_name = getattr(binding, "owner_name", None)
        if not isinstance(owner_name, str):
            return None
        record = next(
            (item for item in self._records if item.name == owner_name and item.status == "loaded"),
            None,
        )
        if record is None:
            return None
        return session_access.resolve_capability(self, binding, record, tool_registry)

    def preview_session_tools(
        self,
        identity: ExtensionRegistrationIdentity,
        tools: ToolRegistry,
        access: ToolAccess,
        required: tuple[str, ...],
    ) -> tuple[str, ...]:
        """Resolve the same grants before a prospective Session has a binding."""
        if not self.is_registration_current(identity):
            raise ValueError("Extension registration is no longer current")
        record = next(
            item for item in self._records if item.name == identity.name and item.status == "loaded"
        )
        return session_access.session_tools(self, record, tools, access, required)

    def session_input_policy(
        self, identity: ExtensionRegistrationIdentity, tools: ToolRegistry
    ) -> InputPolicy | None:
        """Bind human input to this registration's exact root participant."""
        return session_access.session_input_policy(self, identity, tools)

    async def resolve_session_draft(
        self,
        identity: ExtensionRegistrationIdentity,
        page_id: str,
        target: str,
        draft_key: str,
        request_id: str,
    ) -> dict[str, str]:
        """Prepare an owner target without passing any user content to the page."""
        return await session_access.resolve_session_draft(
            self, identity, page_id, target, draft_key, request_id
        )

    async def dispatch_session_before_request(
        self,
        binding: Any,
        tool_registry: ToolRegistry,
        context: SessionRequestContext,
    ) -> PreparedSessionDelivery | None:
        """Ask the current owner for one durable pre-request delivery batch."""
        capability, invoke = session_access.bind_session_callback(self, binding, tool_registry)
        if capability.runtime is None:
            return None
        result = await invoke(capability.runtime.before_request, context)
        if result is None:
            return None
        if not isinstance(result, PreparedSessionDelivery):
            raise TypeError("Session before_request must return PreparedSessionDelivery or None")
        if (
            not result.delivery_id
            or not result.content_hash
            or not result.settings_revision
            or not result.entries
            or not all(isinstance(entry, str) and entry for entry in result.entries)
        ):
            raise ValueError("Session delivery batch is invalid")
        return result

    async def dispatch_session_before_model_request(
        self, binding: Any, tool_registry: ToolRegistry, context: SessionRequestContext
    ) -> None:
        """Required owner admission immediately before each physical Chat request."""
        capability, invoke = session_access.bind_session_callback(self, binding, tool_registry)
        runtime = capability.runtime
        if runtime is None or runtime.before_model_request is None:
            return
        result = await invoke(runtime.before_model_request, context)
        if result is not None:
            raise TypeError("Session before_model_request must return None")

    async def dispatch_session_before_tool_call(
        self,
        binding: Any,
        tool_registry: ToolRegistry,
        context: SessionRequestContext,
        *,
        tool_name: str,
        tool_call_id: str,
    ) -> str | None:
        """A required owner admission check before any Tool handler or hook."""
        capability, invoke = session_access.bind_session_callback(self, binding, tool_registry)
        runtime = capability.runtime
        if runtime is None or runtime.before_tool_call is None:
            return None
        result = await invoke(
            runtime.before_tool_call,
            context,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
        )
        if result is not None and (not isinstance(result, str) or not result):
            raise TypeError("Session before_tool_call must return a non-empty reason or None")
        return result

    async def acknowledge_session_delivery(
        self,
        binding: Any,
        tool_registry: ToolRegistry,
        context: SessionRequestContext,
        delivery: PreparedSessionDelivery,
    ) -> None:
        capability, invoke = session_access.bind_session_callback(self, binding, tool_registry)
        runtime = capability.runtime
        if runtime is not None and runtime.acknowledge_delivery is not None:
            await invoke(runtime.acknowledge_delivery, context, delivery)

    async def reconcile_session_tool_batch(
        self,
        binding: Any,
        tool_registry: ToolRegistry,
        context: SessionRequestContext,
        receipts: tuple[tuple[str, str, str, str], ...],
        persisted_call_ids: tuple[str, ...],
        turn_end_requested: bool,
    ) -> ToolBatchDecision:
        capability, invoke = session_access.bind_session_callback(self, binding, tool_registry)
        runtime = capability.runtime
        if runtime is None or runtime.reconcile_tool_batch is None:
            return ToolBatchDecision(end=turn_end_requested)
        result = await invoke(
            runtime.reconcile_tool_batch,
            context,
            receipts=receipts,
            persisted_call_ids=persisted_call_ids,
            turn_end_requested=turn_end_requested,
        )
        if not isinstance(result, ToolBatchDecision):
            raise TypeError("Session tool-batch reconciliation must return ToolBatchDecision")
        return result

    async def dispatch_session_run_finished(
        self,
        binding: Any,
        tool_registry: ToolRegistry,
        context: SessionRequestContext,
        outcome: str,
    ) -> None:
        capability, invoke = session_access.bind_session_callback(self, binding, tool_registry)
        if capability.runtime is None:
            return
        await invoke(capability.runtime.run_finished, context, outcome=outcome)

    def loaded_extension_names(self) -> set[str]:
        """Return the set of loaded extension names (gate 2's ``extension:<name>``).

        The prompt manager's owner-active gate checks ``extension:<name>`` presence
        against this set, so a block whose extension failed/disabled/unloaded never
        renders. Rebuilt and re-handed on every extension (re)load.
        """
        return {record.name for record in self._records if record.status == "loaded"}

    async def deactivate(
        self,
        name: str,
        tool_registry: ToolRegistry,
        command_dispatcher: CommandDispatcher | None = None,
    ) -> bool:
        """Stop a currently-loaded extension's effects live, without a restart.

        The disable half of "values live, structure restart-bound": on disable we
        mark the extension inactive and immediately stop all its effects, but keep
        its code loaded (dormant) — reclaiming the code and *loading* code that was
        disabled at boot both still need a restart (the enable case). Concretely,
        for a currently ``loaded`` record this:

        1. removes its hook handlers from the dispatch table (all five events stop
           firing),
        2. unregisters its applied tools from *tool_registry* — only the tools this
           extension actually registered (matched by Tool identity, so a
           collision-skipped name owned by a built-in / another extension is left
           alone),
        3. unregisters its applied Commands from the canonical dispatcher,
        4. fires its shutdown handlers (fail-open, resource cleanup), then closes
           the databases it opened through its owner host, and
        5. flips the record to ``disabled`` and clears its declarations, so every
           status surface reports it exactly like a boot-disabled extension (no
           schema, no capabilities, no pending restart) and the prompt/recall
           refreshers (which key on ``loaded``) drop it on the next rebuild.

        Persisted permissions and config are untouched — re-enabling later (a
        restart) restores them. Returns ``True`` when it deactivated a live record;
        a name that is unknown, already ``disabled``, ``failed``, or ``overridden``
        is a clean no-op returning ``False`` (no crash, no double shutdown).
        """
        record = next((item for item in self._records if item.name == name), None)
        if record is None or record.status != "loaded":
            return False

        await self.quiesce(name)
        declarations = record.declarations
        self._retire_operations(record)
        self._remove_handlers(name)
        self._remove_interaction_handlers(name)
        self._capabilities._unregister_extension_tools(tool_registry, declarations.tools)
        self._capabilities._unregister_extension_tool_families(
            tool_registry, name, declarations.tool_families
        )
        if command_dispatcher is not None:
            command_dispatcher.unregister_extension_commands(name)
        for handler in declarations.shutdown:
            await invoke_lifecycle_fail_open("shutdown", name, handler)
        await self._release_owner(name)

        record.status = "disabled"
        record.declarations = ExtensionDeclarations()
        self._pages = {key: page for key, page in self._pages.items() if key[0] != name}
        self._page_badges = {
            key: count for key, count in self._page_badges.items() if key[0] != name
        }
        self._retire_owner_host(name)
        _LOGGER.info("Deactivated Extension live (extension=%s)", name)
        return True

    async def quiesce(self, name: str) -> bool:
        """Drain one current owner before removing any of its capabilities.

        The wait is bounded by the lifecycle deadline. A drain that exceeds it
        is logged and left running, never cancelled: cancelling could stop it
        before it cancels the owner's Runs. The owner then counts as quiesced,
        so removal proceeds while its last Runs finish; the retired
        registration refuses their late Session work.
        """
        record = next((item for item in self._records if item.name == name), None)
        if record is None or record.status != "loaded":
            return False
        if name in self._quiesced:
            return True
        self._closing_inputs.add(name)
        runtime = record.declarations.session_runtime
        if runtime is not None:
            try:
                await invoke_lifecycle_handler(
                    runtime.quiesce,
                    extension_name=name,
                    description="quiesce",
                    cancel_on_timeout=False,
                )
            except ExtensionHandlerTimeoutError as exc:
                _LOGGER.error(
                    "Extension %r quiesce %s; continuing while its drain finishes",
                    name,
                    exc,
                )
            except Exception:
                _LOGGER.error(
                    "Extension %r quiesce failed; proceeding with retirement", name, exc_info=True
                )
        self._quiesced.add(name)
        return True

    async def quiesce_all(self) -> None:
        """Drain every loaded owner before this registry is replaced."""
        for record in self._records:
            if record.status == "loaded":
                await self.quiesce(record.name)

    async def _release_owner(self, name: str) -> None:
        """Close owner-bound host resources, such as databases, after shutdown handlers.

        Shutdown handlers still use the Extension's databases; release follows
        them, and the released registration can never open again.
        """
        host = self._host
        if host is None or host.release_owner is None:
            return
        try:
            await host.release_owner(ExtensionRegistrationIdentity(name, self._epoch))
        except Exception as exc:
            _LOGGER.error(
                "Extension %r owner resources could not be released: %s",
                name,
                exc,
                exc_info=True,
            )

    def _retire_owner_host(self, name: str) -> None:
        """Forget cached owner hosts once their registration cannot be used."""
        self._owner_hosts = {
            identity: host for identity, host in self._owner_hosts.items() if identity.name != name
        }

    def _retire_operations(self, record: ExtensionRecord) -> None:
        """Stop incoming operations while retaining capabilities needed by cleanup."""
        self._retired_service_owners.add(record.name)
        if record.declarations.operations is not None:
            record.declarations.operations.retire()

    def remove_applied_tools(self, tool_registry: ToolRegistry) -> None:
        """Unregister every loaded extension's applied tools from *tool_registry*.

        The teardown counterpart to :meth:`apply_tools`, used by
        ``Runtime.reload_extensions`` to detach the old layer's tools before the
        fresh registry re-applies. For each ``loaded`` record it runs the same
        Tool identity check as live disable (:meth:`_unregister_extension_tools`),
        so a name skipped on a collision — owned by a built-in or another
        extension — is never yanked from its real owner. Record statuses are left
        untouched: the whole registry object is discarded right after the swap.
        """
        for record in self._records:
            if record.status != "loaded":
                continue
            self._retire_operations(record)
            self._capabilities._unregister_extension_tools(tool_registry, record.declarations.tools)
            self._capabilities._unregister_extension_tool_families(
                tool_registry, record.name, record.declarations.tool_families
            )
            self._retire_owner_host(record.name)

    def remove_applied_commands(self, command_dispatcher: CommandDispatcher) -> None:
        """Remove every loaded Extension's commands from the live dispatcher."""
        for record in self._records:
            if record.status == "loaded":
                command_dispatcher.unregister_extension_commands(record.name)

    def installed_names(self) -> frozenset[str] | None:
        """Names of every discovered Extension, whatever its status.

        ``None`` unless this registry scanned every Extension root: then a
        name's absence does not prove that its Extension was removed.
        """
        if not self._discovery_complete:
            return None
        return frozenset(record.name for record in self._records)

    def records(self) -> list[ExtensionRecord]:
        """Return every discovered extension record in load order."""
        return list(self._records)

    def diagnostics(self) -> list[ExtensionRecord]:
        """Return only the records that failed to load (mirrors skills diagnostics)."""
        return [record for record in self._records if record.status == "failed"]

    async def fire_config_change(
        self, name: str, previous: dict[str, Any], current: dict[str, Any]
    ) -> None:
        """Deliver live values only to this exact, still-installed owner."""
        from core.settings import settings_values_equal

        if settings_values_equal(previous, current):
            return
        if not self.is_registration_current(ExtensionRegistrationIdentity(name, self._epoch)):
            return
        identity = self.registration_identity(name)
        record = next(record for record in self._records if record.name == name)
        handlers = tuple(record.declarations.config_change)
        for handler in handlers:

            def available(callback: Any = handler) -> bool:
                return self.is_registration_current(identity) and any(
                    candidate is callback for candidate in record.declarations.config_change
                )

            await invoke_config_change(name, handler, previous, current, available)

    async def fire_startup(self) -> None:
        """Fire every loaded extension's startup handlers in load order, fail-open."""
        for record in self._records:
            if record.status != "loaded":
                continue
            operations = record.declarations.operations
            if operations is not None and operations.startup:
                if self._host is None:
                    raise RuntimeError("Managed Extension requires a bound host")
                identity = self.registration_identity(record.name)
                try:
                    owner_host = self.host_for(identity)
                except Exception:
                    _LOGGER.error(
                        "Extension %r could not prepare its startup host",
                        record.name,
                        exc_info=True,
                    )
                else:
                    for start in operations.startup:
                        await invoke_lifecycle_fail_open(
                            "startup", record.name, partial(start, owner_host)
                        )
            for handler in record.declarations.startup:
                await invoke_lifecycle_fail_open("startup", record.name, handler)

    async def fire_shutdown(self) -> None:
        """Fire every loaded extension's shutdown handlers in load order, fail-open."""
        for record in self._records:
            if record.status != "loaded":
                continue
            await self.quiesce(record.name)
            self._retire_operations(record)
            self._retire_owner_host(record.name)
            for handler in record.declarations.shutdown:
                await invoke_lifecycle_fail_open("shutdown", record.name, handler)
            await self._release_owner(record.name)
        self.retire_registration()

    def fire_shutdown_blocking(self) -> None:
        """Run :meth:`fire_shutdown` to completion from synchronous shutdown paths."""
        _run_coroutine_to_completion(self.fire_shutdown())

    async def review_shell(
        self,
        context: ToolContext,
        arguments: dict[str, Any],
        *,
        command: str,
        shell: str,
        cwd: Path | PurePosixPath,
        environment: Mapping[str, str],
    ) -> bool:
        """Review one final prepared invocation before Secrets or execution."""
        from core.extensions._shell_review import review_shell

        return await review_shell(
            self, context, arguments, command=command, shell=shell, cwd=cwd, environment=environment
        )


__all__ = [
    "API_VERSION",
    "CommandDeclaration",
    "ExtensionRegistrationIdentity",
    "Deny",
    "ExtensionAPI",
    "ExtensionDocumentation",
    "ExtensionManifest",
    "ExtensionRecord",
    "ExtensionRegistry",
    "HookContext",
    "Modify",
    "PromptBlockDeclaration",
    "PageDeclaration",
    "Replace",
    "ToolCallDecision",
    "ToolFamilyDeclaration",
    "ToolResultValidator",
    "purge_extension_modules",
    "HookHandler",
    "LifecycleHandler",
    "CommandHandler",
    "RegisteredHandler",
    "ExtensionStatus",
    "ToolDeclaration",
    "SessionPromptBlockDeclaration",
    "SessionRuntimeDeclaration",
    "SessionCapability",
    "SessionCapabilityExpiredError",
    "ExtensionUnavailableError",
    "SessionRequestContext",
    "PreparedSessionDelivery",
    "ToolBatchDecision",
    "RecallBackendDeclaration",
    "ExtensionDeclarations",
    "invoke_extension_handler",
]

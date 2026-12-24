"""Extension-owned live rebuild and deactivation sequencing."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import AbstractAsyncContextManager, AsyncExitStack, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.extensions.extensions import (
    ExtensionRegistry,
    ExtensionUnavailableError,
    purge_extension_modules,
)
from core.extensions.operations import ExtensionHost
from core.storage import StorageManager
from core.utils.workers import BoundedWorkerPool, settle_before_cancelling

_SETTINGS_WORKERS = BoundedWorkerPool(name="extension-settings", max_workers=2)

if TYPE_CHECKING:
    from core.channels import ChannelService
    from core.providers import ProviderRegistry


class ExtensionRuntime:
    """Serialize and apply the complete mutable Extension layer."""

    def __init__(
        self,
        *,
        storage: StorageManager,
        resources_path: Path,
        tools: Any,
        get_registry: Callable[[], ExtensionRegistry | None],
        set_registry: Callable[[ExtensionRegistry], None],
        get_command_dispatcher: Callable[[], Any | None],
        extra_directories: Callable[[dict[str, object]], list[Path]],
        load_options: Callable[
            [dict[str, object]],
            tuple[set[str], dict[str, dict[str, object]]],
        ],
        live_config: Callable[[str], dict[str, Any]],
        resolve_credential: Callable[[str], str],
        reload_recall: Callable[[dict[str, Any]], None],
        refresh_prompts: Callable[[], None],
        reload_skills: Callable[[], Awaitable[None]],
        recover_recall: Callable[[set[str], dict[str, Any]], None],
        logger: Any,
        make_host: Callable[[], ExtensionHost] | None = None,
        archive_uninstalled_groups: Callable[[frozenset[str]], Awaitable[None]] | None = None,
        refresh_secret_sources: Callable[[], Awaitable[None]] | None = None,
        providers: ProviderRegistry | None = None,
        get_channels: Callable[[], ChannelService | None] = lambda: None,
        integrations_changed: Callable[[], None] = lambda: None,
        resume_integrations: Callable[[], bool] = lambda: True,
        provider_publication: Callable[[], AbstractAsyncContextManager[None]] = nullcontext,
    ) -> None:
        self._storage = storage
        self._resources_path = resources_path
        self._tools = tools
        self._get_registry = get_registry
        self._set_registry = set_registry
        self._get_command_dispatcher = get_command_dispatcher
        self._extra_directories = extra_directories
        self._load_options = load_options
        self._live_config = live_config
        self._resolve_credential = resolve_credential
        self._reload_recall = reload_recall
        self._refresh_prompts = refresh_prompts
        self._reload_skills = reload_skills
        self._recover_recall = recover_recall
        self._logger = logger
        self._make_host = make_host
        self._archive_uninstalled_groups = archive_uninstalled_groups
        self._refresh_secret_sources = refresh_secret_sources
        self._providers = providers
        self._get_channels = get_channels
        self._integrations_changed = integrations_changed
        self._resume_integrations = resume_integrations
        self._provider_publication = provider_publication
        self._mutation_lock = asyncio.Lock()
        self._closing = False

    async def reload(self) -> None:
        """Rebuild the layer from current disk and Settings, restart-equivalently."""
        async with self._mutation_lock:
            if self._closing:
                raise ExtensionUnavailableError("Extension runtime is closing")
            await self._finish_mutation(self._reload(), name="reload")

    async def _reload(self) -> None:
        settings = await _SETTINGS_WORKERS.run(self._storage.load_settings)
        extension_dirs = self._extra_directories(settings)
        disabled, config = self._load_options(settings)
        dispatcher = self._get_command_dispatcher()

        old_registry = self._get_registry()
        if old_registry is not None:
            await old_registry.quiesce_all()
            # The old layer stays installed until the replacement finished loading
            # (async registrations may take seconds); retire it now so nothing
            # dispatches to Extensions that are about to shut down.
            await old_registry.release_integrations(
                self._providers,
                self._get_channels(),
                publication=self._provider_publication,
                retire=True,
            )
            old_registry.remove_applied_tools(self._tools)
            if dispatcher is not None:
                old_registry.remove_applied_commands(dispatcher)
            await old_registry.fire_shutdown()

        purge_extension_modules()
        new_registry = await ExtensionRegistry.aload(
            self._storage.data_dir / "extensions",
            extra_dirs=extension_dirs,
            disabled=disabled,
            config=config,
            bundled_dir=self._resources_path / "extensions",
            config_provider=self._live_config,
            credential_resolver=self._resolve_credential,
        )
        failed_count = len(new_registry.diagnostics())
        if failed_count > 0:
            self._logger.warning(
                "Reloaded extensions with %s failed extensions; "
                "see vbot.extensions errors for details",
                failed_count,
            )

        self._set_registry(new_registry)
        if self._providers is not None:
            async with self._provider_publication():
                new_registry.apply_providers(self._providers)
        channels = self._get_channels()
        if channels is not None:
            new_registry.apply_channels(channels)
        new_registry.apply_tools(self._tools)
        if dispatcher is not None:
            new_registry.apply_commands(dispatcher)
        try:
            await self._refresh_contributions(settings)
        finally:
            # The replacement has already been published. Each independent
            # contribution can fail without stranding all Channels and callbacks.
            await self._start(new_registry)
            self._integrations_changed()

        records = new_registry.records()
        self._logger.info(
            "Reloaded Extension layer (loaded=%d failed=%d disabled=%d overridden=%d)",
            sum(1 for record in records if record.status == "loaded"),
            sum(1 for record in records if record.status == "failed"),
            sum(1 for record in records if record.status == "disabled"),
            sum(1 for record in records if record.status == "overridden"),
        )

    async def apply_disabled_change(self, newly_disabled: set[str]) -> None:
        """Deactivate newly disabled Extensions and rebuild their live projections."""
        if not newly_disabled:
            return
        async with self._mutation_lock:
            if self._closing:
                raise ExtensionUnavailableError("Extension runtime is closing")
            await self._finish_mutation(self._apply_disabled_change(newly_disabled), name="disable")

    async def _apply_disabled_change(self, newly_disabled: set[str]) -> None:
        registry = self._get_registry()
        if registry is None:
            return
        removed_backends = self._recall_backend_names(registry, newly_disabled)
        dispatcher = self._get_command_dispatcher()
        for name in newly_disabled:
            await registry.quiesce(name)
            await registry.release_integrations(
                self._providers,
                self._get_channels(),
                {name},
                publication=self._provider_publication,
            )
            await registry.deactivate(name, self._tools, dispatcher)
        self._integrations_changed()
        try:
            await self._refresh_contributions()
        finally:
            settings = await _SETTINGS_WORKERS.run(self._storage.load_settings)
            self._recover_recall(removed_backends, settings)

    async def _refresh_contributions(self, settings: dict[str, Any] | None = None) -> None:
        """Refresh every independent projection even if an earlier one fails."""
        async with AsyncExitStack() as refresh:
            refresh.push_async_callback(self._reload_skills)
            if self._refresh_secret_sources is not None:
                refresh.push_async_callback(self._refresh_secret_sources)
            refresh.callback(self._refresh_prompts)
            if settings is not None:
                self._reload_recall(settings)

    async def startup(self) -> None:
        """Keep initial startup ordered with reload, disable, and shutdown."""
        async with self._mutation_lock:
            if self._closing:
                return
            registry = self._get_registry()
            if registry is not None:
                await self._finish_mutation(self._start(registry), name="startup")

    async def _start(self, registry: ExtensionRegistry) -> None:
        await self._release_uninstalled_owners(registry)
        if self._make_host is not None:
            registry.bind_host(self._make_host())
        await registry.fire_startup()
        channels = self._get_channels()
        if channels is not None:
            registry.resume_channels(channels, start=self._resume_integrations())

    async def _release_uninstalled_owners(self, registry: ExtensionRegistry) -> None:
        """Archive owner-managed Sessions whose Extension is no longer installed.

        While an Extension is installed, even disabled or failed, only it may
        manage its Sessions. Once it is gone nothing else could, so they leave
        into the archive. A failure never blocks the Extension layer.
        """
        if self._archive_uninstalled_groups is None:
            return
        installed = registry.installed_names()
        if installed is None:
            self._logger.info(
                "Owner-managed Sessions kept: an Extension directory is missing or unreadable"
            )
            return
        try:
            await self._archive_uninstalled_groups(installed)
        except Exception:
            self._logger.error(
                "Archiving owner-managed Sessions of removed Extensions failed", exc_info=True
            )

    async def quiesce(self) -> None:
        """Stop mutations and owned work, keeping registrations live for draining Runs."""
        self._closing = True
        async with self._mutation_lock:
            registry = self._get_registry()
            if registry is not None:
                await self._finish_mutation(registry.quiesce_all(), name="quiesce")

    async def aclose(self) -> None:
        """Reject new mutations and drain the admitted one before shutdown."""
        self._closing = True
        async with self._mutation_lock:
            registry = self._get_registry()
            if registry is not None:
                await self._finish_mutation(self._shutdown(registry), name="shutdown")

    async def _shutdown(self, registry: ExtensionRegistry) -> None:
        await registry.release_integrations(
            self._providers, self._get_channels(), publication=self._provider_publication
        )
        await registry.fire_shutdown()

    async def _finish_mutation(self, operation: Coroutine[Any, Any, None], *, name: str) -> None:
        """Keep the mutation lock until an admitted operation has settled."""

        def report(error: BaseException) -> None:
            self._logger.error(
                "Cancelled Extension mutation failed (operation=%s)", name, exc_info=error
            )

        await settle_before_cancelling(operation, on_late_failure=report)

    @staticmethod
    def _recall_backend_names(
        registry: ExtensionRegistry,
        names: set[str],
    ) -> set[str]:
        backend_names: set[str] = set()
        for record in registry.records():
            if record.name in names and record.status == "loaded":
                backend_names.update(
                    declaration.name for declaration in record.declarations.recall_backends
                )
        return backend_names

"""Live Settings coordination within the Runtime owner."""

from __future__ import annotations

import asyncio
import inspect
import os
from collections.abc import Callable, Collection, Iterator, Mapping
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from threading import Lock
from typing import TYPE_CHECKING, Any, cast

from core.debug import SpeechDebugStore
from core.model_tasks.constants import TASK_SPEECH_TO_TEXT, TASK_TEXT_TO_SPEECH
from core.prompts import SkillPromptRegistry
from core.runtime._configuration import _extension_load_options, _resolve_resources_path
from core.runtime._recall import text_embedding_binding
from core.runtime._setup import observe_setup
from core.runtime._workers import _RUNTIME_WORKERS
from core.settings import settings_values_equal
from core.settings.normalizers import extra_extension_directories, normalize_debug_settings
from core.settings.settings import effective_timezone_name
from core.skills._global_scanning import PreparedGlobalSkills
from core.tools import register_skill_manage_tool, register_skill_tool
from core.utils.errors import ConfigError
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool, SharedRefresh, settle_before_cancelling

if TYPE_CHECKING:
    from core.providers.providers import ProviderRegistry
    from core.runtime.runtime import Runtime
    from core.storage.storage import StorageManager

_LOGGER = get_logger("runtime.settings")
_SPEECH_TASKS = (TASK_SPEECH_TO_TEXT, TASK_TEXT_TO_SPEECH)
# The Secret Store's process lock can stall independently of Runtime reloads.
_CREDENTIAL_WRITES = BoundedWorkerPool(name="extension-credentials", max_workers=1)


@dataclass(frozen=True)
class SettingsChangeEffects:
    """Which operator-visible catalogs a live Settings change may have changed.

    ``commands_changed``: the Extension layer was rebuilt or narrowed, so its
    Commands and page registrations may differ. ``skills_changed``: the Skill
    layer was rescanned (Skill directories, or Extension Skill folders), so the
    Skill inventory may differ. ``agents_changed``: the shared Agent defaults
    (``defaults.agent``, the default Permission Rules included) changed, so
    every Agent's effective configuration may differ. ``model_favorites_changed``:
    the favorite Models changed, so open Model pickers may differ.
    ``setup_changed``: saved Agent defaults changed shared first-setup progress. The error
    carries the first failed live effect so the caller can report it after
    publishing the successful invalidations.
    """

    commands_changed: bool = False
    skills_changed: bool = False
    agents_changed: bool = False
    model_favorites_changed: bool = False
    setup_changed: bool = False
    error: Exception | None = None


async def apply_settings_change(
    runtime: Runtime,
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
    *,
    refresh_sections: Collection[str] = (),
) -> SettingsChangeEffects:
    """Refresh live consumers after persistence; return the catalogs to invalidate."""
    startup_id = runtime._startup_id
    progress: tuple[str | None, set[str]] | None = getattr(
        runtime, "_pending_settings_effects", None
    )
    if progress is None or progress[0] != startup_id:
        progress = runtime._pending_settings_effects = (startup_id, set())
    pending = progress[1]
    errors: list[Exception] = []

    def still_current() -> bool:
        return runtime._started and runtime._startup_id == startup_id

    def retrying(name: str, setting: str | None = None) -> bool:
        path = setting or name
        return name in pending and (
            not refresh_sections
            or any(
                path == requested
                or path.startswith(requested + ".")
                or requested.startswith(path + ".")
                for requested in refresh_sections
            )
        )

    async def apply_effect(
        name: str, needed: bool, action: Callable[[], object], *, setting: str | None = None
    ) -> bool:
        if not still_current() or not (needed or retrying(name, setting)):
            return False
        try:
            result = action()
            if inspect.isawaitable(result):
                await result
        except Exception as error:
            pending.add(name)
            if errors:
                _LOGGER.warning("Settings effect %s failed (%s)", name, type(error).__name__)
            errors.append(error)
            return False
        pending.discard(name)
        return True

    old_disabled, old_configs = _extension_load_options(previous)
    new_disabled, new_configs = _extension_load_options(current)
    newly_enabled = old_disabled - new_disabled
    newly_disabled = new_disabled - old_disabled
    # An interrupted Extension transition is repaired from the persisted set.
    # A full rebuild also refreshes Recall, Prompts and Skills.
    rebuild_extensions = (
        retrying("extensions", "extensions.disabled")
        or retrying("extensions", "extensions.directories")
        or bool(newly_enabled)
        or extra_extension_directories(previous) != extra_extension_directories(current)
    )
    refresh_extension_layer = rebuild_extensions or bool(newly_disabled)
    previous_registry = runtime.extensions
    # Live disable changes records in place. A full rebuild swaps the registry.
    disabling = []
    if newly_disabled and not rebuild_extensions and previous_registry is not None:
        disabling = [
            record
            for record in previous_registry.records()
            if record.name in newly_disabled and record.status == "loaded"
        ]
    extension_layer_refreshed = await apply_effect(
        "extensions",
        refresh_extension_layer,
        lambda: (
            runtime.reload_extensions()
            if rebuild_extensions
            else runtime.apply_extension_disabled_change(newly_disabled)
        ),
        setting="extensions.disabled",
    )
    if extension_layer_refreshed:
        pending.discard("skills")
        if rebuild_extensions:
            pending.discard("recall")
    if not still_current():
        return SettingsChangeEffects()

    # The catalogs can already be live when a later contribution fails.
    # Invalidate them without clearing the failed effect's retry.
    extension_catalog_changed = (
        extension_layer_refreshed
        or runtime.extensions is not previous_registry
        or any(record.status == "disabled" for record in disabling)
    )

    old_providers = previous.get("providers") or {}
    new_providers = current.get("providers") or {}
    old_claude = old_providers.get("claude_agent") or {}
    new_claude = new_providers.get("claude_agent") or {}
    old_path = old_claude.get("executable_path", "")
    new_path = new_claude.get("executable_path", "")
    await apply_effect(
        "providers.claude_agent",
        old_path != new_path,
        lambda: runtime._provider_operations().apply_claude_configuration(new_path),
    )

    skills_changed = False
    if not extension_layer_refreshed:
        skills_changed = await apply_effect(
            "skills",
            "skills" in refresh_sections
            or previous.get("skill_directories") != current.get("skill_directories"),
            lambda: runtime.reload_skills_async(),
        )

    # A scan or provider restart can settle after Runtime shutdown or restart.
    # All remaining effects stay on the same Runtime incarnation.
    if not still_current():
        return SettingsChangeEffects()

    # Reload startup observes the final values. Extension callbacks isolate their
    # own failures and wake an unchanged owner on a live config edit.
    registry = runtime.extensions
    if not rebuild_extensions and registry is not None:
        for name in sorted(old_configs.keys() | new_configs.keys()):
            if settings_values_equal(old_configs.get(name, {}), new_configs.get(name, {})):
                continue
            await registry.fire_config_change(
                name, old_configs.get(name, {}), new_configs.get(name, {})
            )
            if not still_current():
                return SettingsChangeEffects()

    if not (rebuild_extensions and extension_layer_refreshed):
        await apply_effect(
            "recall",
            "recall" in refresh_sections or previous.get("recall") != current.get("recall"),
            lambda: runtime.reload_recall_backend(current),
        )
    await apply_effect(
        "model_tasks.text_embedding",
        not settings_values_equal(
            text_embedding_binding(previous), text_embedding_binding(current)
        ),
        lambda: runtime.recall.embedding_binding_changed(),
    )
    await apply_effect(
        "archive",
        previous.get("archive") != current.get("archive"),
        lambda: runtime.archive.retention_changed(),
    )
    await apply_effect(
        "server.keep_awake",
        previous.get("keep_awake") != current.get("keep_awake"),
        lambda: runtime.reload_keep_awake(current),
    )
    await apply_effect(
        "server.timezone",
        previous.get("timezone") != current.get("timezone"),
        lambda: runtime.reload_timezone(current),
    )
    changed_speech = [
        task_type
        for task_type in _SPEECH_TASKS
        if not settings_values_equal(_binding(previous, task_type), _binding(current, task_type))
    ]
    await apply_effect(
        "speech_transcription",
        TASK_SPEECH_TO_TEXT in changed_speech,
        lambda: runtime.speech.transcription_binding_changed(),
        setting=f"model_tasks.{TASK_SPEECH_TO_TEXT}",
    )
    speech_to_preload = [
        task_type
        for task_type in _SPEECH_TASKS
        if task_type in changed_speech or retrying(task_type, f"model_tasks.{task_type}")
    ]
    if speech_to_preload:
        if await apply_effect(
            "speech_preload", True, lambda: runtime.speech.preload_configured(speech_to_preload)
        ):
            pending.difference_update(speech_to_preload)
        else:
            pending.update(speech_to_preload)

    debug_enabled = _debug_enabled(current)
    await apply_effect(
        "debug.speech_recording_limit",
        normalize_debug_settings(previous.get("debug"))["speech_recording_limit"]
        != normalize_debug_settings(current.get("debug"))["speech_recording_limit"],
        lambda: SpeechDebugStore(
            runtime.storage.data_dir, runtime.storage.load_debug_settings
        ).prune_async(),
    )
    if not still_current():
        return SettingsChangeEffects()
    if _debug_enabled(previous) != debug_enabled:
        # Provider traffic capture is a privacy-relevant mode an operator must see.
        _LOGGER.info("Debug Mode %s", "enabled" if debug_enabled else "disabled")

    setup_changed = False

    async def observe_defaults() -> None:
        nonlocal setup_changed
        setup_changed = await runtime.chat_sessions.run_async(
            observe_setup, runtime, actor="settings"
        )

    agents_changed = await apply_effect(
        "defaults.agent",
        _agent_defaults(previous) != _agent_defaults(current),
        observe_defaults,
    )
    if not still_current():
        return SettingsChangeEffects()
    return SettingsChangeEffects(
        commands_changed=extension_catalog_changed,
        skills_changed=extension_catalog_changed or skills_changed,
        agents_changed=agents_changed,
        model_favorites_changed=previous.get("model_favorites") != current.get("model_favorites"),
        setup_changed=setup_changed,
        error=errors[0] if errors else None,
    )


def _agent_defaults(settings: Mapping[str, Any]) -> Any:
    defaults = settings.get("defaults")
    return defaults.get("agent") if isinstance(defaults, dict) else None


def _debug_enabled(settings: Mapping[str, Any]) -> bool:
    return bool(normalize_debug_settings(settings.get("debug"))["enabled"])


def _binding(settings: Mapping[str, Any], task_type: str) -> Any:
    model_tasks = settings.get("model_tasks")
    return model_tasks.get(task_type) if isinstance(model_tasks, dict) else None


def reload_skills(runtime: Runtime) -> None:
    """Reload the runtime skill registry from current persisted settings."""
    owner = runtime._skill_operations()
    runtime._skill_reload_required = True
    generation = runtime._skill_reload_generation = object()
    publish_skills(runtime, owner.load_global_registry(), generation=generation)


async def reload_skills_async(runtime: Runtime, *, only_if_changed: bool = False) -> None:
    """Read Skills off the loop; an editor refresh can preserve unchanged scopes.

    Concurrent callers share rescans: each waits for one that started after its
    call, so it sees every change made before it asked (``SharedRefresh``).
    """
    runtime._skill_operations()  # Fails fast while Skills are unavailable.
    runtime._skill_reload_required |= not only_if_changed
    reloads = runtime._skill_reloads
    if reloads is None:
        reloads = runtime._skill_reloads = SharedRefresh(
            partial(_rescan_skills, runtime, runtime._startup_id), name="skill-reload"
        )
    await reloads.run()


async def _rescan_skills(runtime: Runtime, startup_id: str | None) -> None:
    # A follow-up scan can still be queued behind a worker from a previous start.
    if not runtime._started or runtime._startup_id != startup_id:
        return
    owner = runtime._skill_operations()
    generation = runtime._skill_reload_generation = object()
    credential_snapshot = runtime._fallback_environment
    prepared = await _RUNTIME_WORKERS.run(owner.load_global_registry)
    if not runtime._started or generation is not runtime._skill_reload_generation:
        return
    skills = prepared.registry
    if credential_snapshot is not runtime._fallback_environment:
        # A credential reload updates held registries while the scan runs.
        # Rebase its environment without discarding newly scanned packages.
        environment = dict(runtime._fallback_environment)
        environment.update(os.environ)
        skills.reload_environment(environment)
    # A later editor refresh inherits any explicit reload it superseded:
    # unchanged global metadata must not swallow that cache invalidation.
    if (
        not runtime._skill_reload_required
        and runtime._skills is not None
        and runtime._skills.same_catalog(skills)
        and owner.docs_path == prepared.docs_path
    ):
        return
    publish_skills(runtime, prepared, generation=generation)


def publish_skills(runtime: Runtime, prepared: PreparedGlobalSkills, *, generation: object) -> None:
    """Install a fully built Skill registry and refresh its loop-owned consumers."""
    if not runtime._started or generation is not runtime._skill_reload_generation:
        return
    runtime._skill_reload_required = False
    runtime._skills = prepared.registry
    runtime._skill_operations().replace_registry(prepared)
    invalid_skill_count = len(runtime._skills.invalid_diagnostics())
    if runtime.logger is not None:
        # Routine cache maintenance (fires on every project open), not an event.
        runtime.logger.debug("Reloaded skill registry")
        if invalid_skill_count > 0:
            runtime.logger.warning(
                "Reloaded skills with %s invalid skill directories; "
                "see vbot.skills warnings for details",
                invalid_skill_count,
            )
    if runtime._tools is not None:
        runtime._tools.unregister("skill")
        register_skill_tool(
            runtime._tools,
            runtime.skills_for,
            runtime.reload_skills_async,
            runtime.archived_skill,
            runtime.background_skill_protection,
        )
        if runtime._skill_authoring is not None:
            runtime._tools.unregister("skill_manage")
            register_skill_manage_tool(
                runtime._tools,
                runtime._skill_authoring,
                runtime.agent_skills_dir,
                runtime.invalidate_agent_skills,
                runtime._resolve_shared_skills_dir,
                runtime._resolve_external_skill_scope,
                lifecycle_guard=runtime.agents.lifecycle_guard,
                resolve_subject_created_at=runtime.agents.capture_creation_identity,
                on_changed=runtime._notify_skills_changed,
                run_started_at=runtime.run_started_at,
                follow_merge=runtime.follow_skill_merge,
                resolve_global_skills_dir=lambda: runtime.global_skills_dir,
                publish_skill=runtime._publish_agent_skill,
                refresh_global_skills=runtime.reload_skills_async,
                resolve_registry=runtime.skills_for,
            )
    if runtime._system_prompts is not None:
        runtime._system_prompts.update_skill_registry(cast(SkillPromptRegistry, runtime._skills))
        runtime._refresh_prompt_block_definitions()


def _store_extension_credential(
    storage: StorageManager, key: str, value: str, expected: str | None = None
) -> bool:
    if expected is not None:
        return storage.compare_and_set_data_dir_credential(key, expected, value)
    if value:
        storage.set_data_dir_credential(key, value)
    else:
        storage.remove_data_dir_credential(key)
    return True


def set_extension_credential(runtime: Runtime, key: str, value: str) -> None:
    storage = runtime.storage
    _store_extension_credential(storage, key, value)
    if runtime._started and runtime._storage is storage:
        runtime.reload_environment_credentials()


async def set_extension_credential_async(
    runtime: Runtime, key: str, value: str, *, expected: str | None = None
) -> bool:
    storage = runtime.storage

    async def write_and_reload() -> bool:
        if not await _CREDENTIAL_WRITES.run(
            _store_extension_credential, storage, key, value, expected
        ):
            return False
        if runtime._started and runtime._storage is storage:
            await runtime.reload_environment_credentials_async()
        return True

    return await settle_before_cancelling(write_and_reload())


class CredentialReloads:
    """Coordinate synchronous and async reloads for one Runtime incarnation.

    Only bookkeeping holds the lock. Reads can overlap and a new read can
    supersede an active publication, but publications cannot interleave.
    Concurrent Futures wake each waiter on its own Event Loop.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._current: Future[None] | None = None
        self._publishing: Future[None] | None = None
        self._closed = False

    async def wait_for_publication(self) -> bool:
        """Return False if the latest read finished without publishing."""
        with self._lock:
            pending = self._current
        while pending is not None:
            await asyncio.shield(asyncio.wrap_future(pending))
            with self._lock:
                if self._current is pending:
                    return False
                pending = self._current
        return True

    @staticmethod
    def _wake(generation: Future[None] | None) -> None:
        if generation is not None and not generation.done():
            generation.set_result(None)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._wake(self._current)
            self._wake(self._publishing)
            self._current = None

    @contextmanager
    def reading(self) -> Iterator[Future[None]]:
        generation: Future[None] = Future()
        with self._lock:
            if self._closed:
                raise RuntimeError("Runtime is closed")
            if self._current is not self._publishing:
                self._wake(self._current)
            self._current = generation
        try:
            yield generation
        finally:
            with self._lock:
                if self._publishing is generation:
                    self._publishing = None
                self._wake(generation)

    @staticmethod
    def _changed_accounts(
        registry: ProviderRegistry, keys: set[str]
    ) -> Iterator[tuple[str, str, str]]:
        from core.providers.accounts import account_id_from_credential_key

        for provider_id in registry.list_ids():
            try:
                provider = registry.get(provider_id)
            except KeyError, ConfigError:
                # A Custom Provider or Extension can retire after a worker
                # listed it. The remaining Accounts still need their updates.
                continue
            for connection in provider.connections:
                for key in keys:
                    if account := account_id_from_credential_key(
                        connection.auth.credential_key, key
                    ):
                        yield provider_id, connection.id, account

    def publish(
        self, runtime: Runtime, generation: Future[None], credentials: Mapping[str, str]
    ) -> Future[None] | None:
        """Publish the winning snapshot or return the publication to wait for first."""
        with self._lock:
            if generation is not self._current or not runtime._started:
                return None
            if self._publishing is not None:
                return self._publishing
            self._publishing = generation
            # Capture only references. A synchronous reload may outlive these
            # services while it looks up the affected Accounts on a worker.
            registry = runtime.providers
            resolver = runtime.provider_credentials
            providers = runtime._provider_runtime
            skills = runtime._skill_runtime
            secrets = runtime.agent_secrets
            previous = runtime._fallback_environment
            notify = (
                runtime._account_credential_notifier() if runtime._chat_loop is not None else None
            )
        assert providers is not None and skills is not None
        changed_keys = {
            key
            for key in credentials.keys() | previous.keys()
            if credentials.get(key) != previous.get(key)
        }
        if changed_keys and notify is not None:
            for account in self._changed_accounts(registry, changed_keys):
                with self._lock:
                    if self._current is not generation or not runtime._started:
                        return None
                notify(*account)
        snapshot = dict(credentials)
        with self._lock:
            if self._current is not generation or not runtime._started:
                return None
            runtime._fallback_environment = snapshot
        resolver.reload_fallback_credentials(credentials)
        providers.retire_http_transports()
        secrets.set_system_values(credentials)
        skills.reload_environment(dict(credentials))
        if refreshed_keys := changed_keys & credentials.keys():
            providers.start_account_catalog_refresh(changed_keys=refreshed_keys)
        with self._lock:
            if self._current is generation:
                self._current = None
        return None


def reload_environment_credentials(runtime: Runtime) -> None:
    """Reload shared credential fallback values from the Secret Store."""
    runtime._ensure_started()
    reloads = runtime._credential_reloads
    with reloads.reading() as generation:
        credentials = runtime.storage.load_environment()
        while active := reloads.publish(runtime, generation, credentials):
            active.result()


async def reload_environment_credentials_async(runtime: Runtime) -> None:
    """Wait for a published snapshot at least as recent as this request."""
    runtime._ensure_started()
    storage = runtime.storage
    reloads = runtime._credential_reloads
    while runtime._started and runtime._storage is storage:
        with reloads.reading() as generation:
            credentials = await _RUNTIME_WORKERS.run(storage.load_environment)
            while active := reloads.publish(runtime, generation, credentials):
                await asyncio.shield(asyncio.wrap_future(active))
        # A newer read may have superseded ours. Mutations need its published
        # state before replying or invalidating consumers. Retry on its failure.
        if await reloads.wait_for_publication():
            return


def reload_custom_providers(runtime: Runtime) -> None:
    """Reload Settings-owned Provider, Model and wire profile overlays in place."""

    runtime._ensure_started()
    provider_runtime = runtime._provider_operations()
    storage, providers, models = runtime.storage, runtime.providers, runtime.models
    with provider_runtime.model_configuration_publication():
        if not runtime._started or provider_runtime is not runtime._provider_runtime:
            return
        generation = runtime._provider_reload_generation = object()
        resources_path = _resolve_resources_path(runtime.config)
        custom_providers = storage.load_custom_providers_settings()
        if not runtime._started or generation is not runtime._provider_reload_generation:
            return
        providers.reload(
            resources_path,
            custom_providers=custom_providers,
            tolerate_invalid=True,
        )
        if not runtime._started or generation is not runtime._provider_reload_generation:
            return
        models.reload(
            resources_path,
            runtime_models_dir=storage.layout.models,
            custom_providers=custom_providers,
        )
        if runtime._started and generation is runtime._provider_reload_generation:
            provider_runtime.reload_custom_wire_profiles(custom_providers)


async def reload_custom_providers_async(runtime: Runtime) -> None:
    """Read persisted Provider overlays off-loop and publish registries on the caller."""
    runtime._ensure_started()
    storage, providers, models = runtime.storage, runtime.providers, runtime.models
    provider_runtime = runtime._provider_operations()
    resources_path = _resolve_resources_path(runtime.config)
    async with provider_runtime.model_configuration_publication_async():
        # A cancelled waiter must not supersede a publication already in progress.
        if not runtime._started or provider_runtime is not runtime._provider_runtime:
            return
        generation = runtime._provider_reload_generation = object()
        custom = await _RUNTIME_WORKERS.run(storage.load_custom_providers_settings)

        async def publish() -> None:
            if not runtime._started or generation is not runtime._provider_reload_generation:
                return
            await providers.reload_async(
                resources_path, custom_providers=custom, tolerate_invalid=True
            )
            if not runtime._started or generation is not runtime._provider_reload_generation:
                return
            await models.reload_async(
                resources_path, runtime_models_dir=storage.layout.models, custom_providers=custom
            )
            if runtime._started and generation is runtime._provider_reload_generation:
                provider_runtime.reload_custom_wire_profiles(custom)

        await settle_before_cancelling(publish())


def reload_keep_awake(runtime: Runtime, settings: Mapping[str, Any] | None = None) -> None:
    """Apply the persisted ``keep_awake`` setting to the running process."""

    runtime._ensure_started()
    if runtime._storage is None or runtime._keep_awake is None:
        return
    if settings is None:
        settings = runtime._storage.load_settings()
    runtime._keep_awake.set_enabled(settings.get("keep_awake") is True)


def reload_timezone(runtime: Runtime, settings: Mapping[str, Any] | None = None) -> None:
    """Apply the persisted timezone to all live wall-clock services."""
    runtime._ensure_started()
    timezone_name = (
        runtime.timezone_name() if settings is None else effective_timezone_name(dict(settings))
    )
    if runtime._cron_service is not None:
        runtime._cron_service.set_timezone(timezone_name)
    if runtime._calendar_service is not None:
        runtime._calendar_service.set_timezone(timezone_name)

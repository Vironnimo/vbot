"""Storage manager for vBot data directories, settings, and prompt fragments.

``StorageManager`` owns the data-directory lifecycle, the data-directory
credentials (kept encrypted by its Secret Store, ``core.secrets``), and serialized
read-modify-write transactions over ``settings.json``. Section
normalization is delegated to :mod:`core.settings.normalizers` (the settings domain
owns the section schemas) and prompt fragments to
:class:`core.storage.prompt_fragments.PromptFragmentStore`.
"""

from __future__ import annotations

import copy
import json
import os
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from threading import Lock, RLock
from typing import TYPE_CHECKING, Any, Protocol, cast
from weakref import WeakValueDictionary

from core.json_documents import (
    FORMAT_VERSION_FIELD,
    JsonDocumentWriteError,
    check_json_document_writable,
    document_change,
    prepare_json_document,
    render_json_document,
    strip_unknown_fields,
    write_json_document,
)
from core.secrets import (
    CREDENTIAL_NAME_PATTERN,
    CREDENTIALS,
    SecretStore,
    SecretTransaction,
    credential_name_key,
    fold_credential_names,
)
from core.settings import (
    SETTINGS_FORMAT,
    SettingsValidationError,
    load_runtime_settings_json,
    load_validated_settings_json,
    unusable_settings_fallback,
)
from core.settings import updates as settings_updates
from core.settings.normalizers import (
    SUPPORTED_APPEARANCE_LANGUAGES,
    custom_provider_revision,
    normalize_appearance_settings,
    normalize_archive_settings,
    normalize_compaction_settings,
    normalize_custom_provider_id,
    normalize_custom_provider_settings,
    normalize_debug_settings,
    normalize_defaults_settings,
    normalize_extensions_settings,
    normalize_librarian_settings,
    normalize_local_models_settings,
    normalize_model_favorites,
    normalize_model_task_settings,
    normalize_notification_settings,
    normalize_providers_settings,
    normalize_recall_settings,
    normalize_reflection_settings,
    normalize_session_title_settings,
    normalize_skill_directories,
    normalize_speech_settings,
    normalize_subagent_integer,
    normalize_web_fetch_settings,
    normalize_web_search_settings,
)
from core.settings.paths import (
    SUBAGENT_SETTING_DEFAULTS,
    SettingsPatchOperation,
    apply_settings_patch,
)
from core.settings.settings import SETTINGS_UPDATE_SECTIONS
from core.settings.setup_state import SetupStateStore
from core.settings.validation import decode_runtime_settings_json
from core.storage.errors import SettingsConflictError, StorageError
from core.storage.layout import DataDirectoryLayout, initialize_data_directory
from core.storage.prompt_blocks import PromptBlockStore
from core.storage.prompt_fragments import PromptFragmentStore
from core.storage.temp_files import TemporaryFileManager
from core.utils.atomic import AtomicWriteSyncError
from core.utils.config import build_environment_snapshot
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Sequence

    from core.prompts import LayoutEntry

# A settings file modified this recently may change again within the same
# filesystem timestamp tick, so its stat stamp cannot prove it unchanged yet.
_SETTINGS_RACY_WINDOW_NS = 3_000_000_000
_SETTINGS_LOCKS: WeakValueDictionary[str, RLock] = WeakValueDictionary()
_SETTINGS_LOCKS_GUARD = Lock()
_LOGGER = get_logger("storage")

DEFAULT_DATA_DIR = Path.home() / ".vbot"
ENV_KEY_PATTERN = CREDENTIAL_NAME_PATTERN

type _Settings = dict[str, Any]
type _BeforeSettingsWrite = Callable[[_Settings, _Settings], None]
type _PrepareSettings[Result] = Callable[[_Settings, _Settings], tuple[_Settings, Result]]


class ConfigProtocol(Protocol):
    """Minimal config interface used to resolve the data directory."""

    def get(self, key: str, default: Any = None) -> Any:
        """Return a config value."""


@contextmanager
def permission_profile_assignment(
    data_dir: Path,
    names: Iterable[str | None],
    *,
    resolve: Callable[[str], object] | None = None,
) -> Iterator[None]:
    """Validate live names and order their durable assignment against profile deletion.

    Enter on the writer's worker before its database transaction. Built-in profiles
    always exist and introducing no custom name needs no coordination.
    """
    from core.database.marker import operation_lock, require_no_maintenance
    from core.permissions import BUILTIN_PERMISSION_PROFILES, resolve_permission_profile

    custom = {
        name for name in names if name is not None and name not in BUILTIN_PERMISSION_PROFILES
    }
    if not custom:
        yield
        return
    path = DataDirectoryLayout(data_dir).settings_file
    with operation_lock(data_dir):
        require_no_maintenance(data_dir)
        if resolve is None:
            profiles = load_validated_settings_json(path).get("permission_profiles", {})
            for name in custom:
                resolve_permission_profile(name, profiles)
        else:
            for name in custom:
                resolve(name)
        yield


@dataclass(frozen=True)
class _SettingsVersion:
    encoded: str

    @cached_property
    def values(self) -> dict[str, Any]:
        """Parse once for section reads without exposing these containers."""
        return cast(dict[str, Any], json.loads(self.encoded))


class StorageManager:
    """Owns data-directory setup, settings JSON, and prompt fragments."""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        *,
        config: ConfigProtocol | None = None,
        resources_dir: str | Path | None = None,
        secrets: SecretStore | None = None,
    ) -> None:
        self.data_dir = self._resolve_data_dir(data_dir, config).expanduser()
        self.resources_dir = self._resolve_resources_dir(resources_dir)
        self.layout = DataDirectoryLayout(self.data_dir)
        self._directory_conditions = LoggedConditions()
        #: The data directory's Secret Store; one instance per data directory and process.
        self.secrets = secrets if secrets is not None else SecretStore(self.data_dir)
        self._settings_lock = _settings_lock(self.layout.settings_file)
        self._settings_diagnostic_signature: tuple[str, ...] | None = None
        # The stat stamp qualifies the last loaded version for unchanged-file reuse.
        self._settings_cache_stamp: tuple[int, int, int] | None = None
        # Keep a private parsed view alongside the exact encoded snapshot.
        self._settings_last_loaded: _SettingsVersion | None = None
        self._settings_revision = 0
        self.setup = SetupStateStore(self.data_dir)
        self.temporary_files = TemporaryFileManager(self.data_dir)
        self._prompt_fragments = PromptFragmentStore(
            data_dir=self.data_dir,
            resources_dir=self.resources_dir,
            ensure_directories=self.ensure_directories,
        )
        self._prompt_blocks = PromptBlockStore(
            data_dir=self.data_dir,
            ensure_directories=self.ensure_directories,
        )

    @property
    def settings_path(self) -> Path:
        """Path to the instance settings JSON file."""

        return self.layout.settings_file

    @property
    def settings_revision(self) -> int:
        """A process-local number that changes when the served Settings may have.

        It advances after every save (successful or not) and when a load serves
        a file version whose Settings differ from the last loaded ones. An
        external edit is therefore noticed by the next load, not by this value
        alone. Read it before the Settings it validates.
        """
        return self._settings_revision

    @property
    def prompts_dir(self) -> Path:
        """Path to user-copy prompt fragments in the data directory."""

        return self.layout.prompts

    @property
    def resource_prompts_dir(self) -> Path:
        """Path to bundled default prompt fragments."""

        return self.resources_dir / "prompts"

    def ensure_directories(self) -> None:
        """Prepare each service's directories independently in a running instance."""

        result = initialize_data_directory(self.data_dir, allow_unavailable_directories=True)
        paths = tuple(
            path.relative_to(self.data_dir).as_posix() for path in result.unavailable_directories
        )
        if paths:
            if self._directory_conditions.started("unavailable", paths):
                _LOGGER.warning("Data directories unavailable (directories=%s)", ",".join(paths))
        elif self._directory_conditions.ended("unavailable"):
            _LOGGER.info("Data directories available again")

    def load_environment(self) -> dict[str, str]:
        """Return a read-only snapshot of the data-directory credentials.

        The credentials come from the Secret Store; while it is unavailable the
        snapshot is empty. The mapping is suitable for later merging with the
        live process environment, but this method never mutates ``os.environ``.
        """

        return self.load_data_dir_credentials()

    def load_data_dir_credentials(self) -> dict[str, str]:
        """Every data-directory credential that decrypts, by environment-variable name.

        On Windows, where names ignore case, stored names that differ only in
        case are one credential, resolved the same way on every call
        (``core.secrets.fold_credential_names``).
        """

        return fold_credential_names(self.secrets.entries(CREDENTIALS))

    def set_data_dir_credential(self, key: str, value: str) -> bool:
        """Write or replace one data-directory credential in the Secret Store.

        On Windows the write replaces every stored spelling of the name.
        Returns whether the store changed.
        """

        if not value:
            raise StorageError("Credential value must not be empty")
        return self._change_data_dir_credential(key, value)

    def remove_data_dir_credential(self, key: str) -> bool:
        """Remove one data-directory credential, on Windows every spelling of it.

        Returns whether a matching entry existed. Process-environment values
        are never touched; removing a key that is also set in the process
        environment leaves that credential resolvable.
        """

        return self._change_data_dir_credential(key, "")

    def compare_and_set_data_dir_credential(self, key: str, expected: str, value: str) -> bool:
        """Return whether the precondition matched and the write was accepted.

        Empty expected requires an unoccupied name, including in the process
        environment. Otherwise every stored spelling must still hold the
        expected value. Empty value removes the stored credential.
        """

        return self._change_data_dir_credential(key, value, expected=expected)

    def _change_data_dir_credential(
        self, key: str, value: str, *, expected: str | None = None
    ) -> bool:
        if not ENV_KEY_PATTERN.fullmatch(key):
            raise StorageError(f"Invalid environment key: {key}")
        if "\n" in value or "\r" in value:
            raise StorageError("Credential value must be a single line")
        if value:
            self.ensure_directories()

        def change(transaction: SecretTransaction) -> bool:
            names = _spellings(transaction, key)
            if expected == "":
                if names or key in os.environ:
                    return False
            elif expected is not None and (
                not names or any(transaction.get(CREDENTIALS, name) != expected for name in names)
            ):
                return False
            for name in names:
                if not value or name != key:
                    transaction.remove(CREDENTIALS, name)
            if value:
                transaction.set(CREDENTIALS, key, value)
            return expected is not None or transaction.changed

        return self.secrets.update(change)

    def build_environment_snapshot(self) -> dict[str, str]:
        """Return process-env-over-data-dir merged credentials without mutation."""

        return build_environment_snapshot(
            process_env=os.environ,
            fallback_env=self.load_data_dir_credentials(),
        )

    def load_settings(self) -> dict[str, Any]:
        """Load usable Settings, isolating invalid keys or falling back to defaults.

        Read paths must not make one malformed global setting fatal to the app.
        Valid siblings remain live when a schema error can be isolated. The
        original file stays untouched and write transactions still use the strict
        loader so a later save can never overwrite invalid user data. Falling
        back to defaults never drops default Permission Rules silently: see
        ``unusable_settings_fallback``.

        An unchanged file version is served from memory: its stat stamp (taken
        before reading) matches and the file is older than the racy window.
        A file that cannot be read, such as one another program holds open, is
        no file version: the last loaded or committed Settings stay in use
        and the next call reads again. Every call returns an
        independent copy.
        """

        loaded = self._read_settings()
        return (
            loaded if isinstance(loaded, dict) else cast(dict[str, Any], json.loads(loaded.encoded))
        )

    def _settings_section(self, name: str) -> Any:
        loaded = self._read_settings()
        if isinstance(loaded, dict):
            return loaded.get(name)
        # A section normalizer must never receive the cached mutable containers.
        return copy.deepcopy(loaded.values.get(name))

    def _read_settings(self) -> dict[str, Any] | _SettingsVersion:
        with self._settings_lock:
            stamp = self._settings_stamp()
            last = self._settings_last_loaded
            if stamp is not None and stamp == self._settings_cache_stamp and last is not None:
                return last
            settings = self._load_usable_settings()
            if settings is None:
                if last is not None:
                    return last
                # Nothing was loaded yet, so default Permission Rules may be unknown.
                return unusable_settings_fallback(self.settings_path)
            encoded = json.dumps(settings)
            if last is None or encoded != last.encoded:
                self._settings_revision += 1
            self._settings_last_loaded = _SettingsVersion(encoded)
            self._settings_cache_stamp = None
            if stamp is not None and time.time_ns() - stamp[0] >= _SETTINGS_RACY_WINDOW_NS:
                self._settings_cache_stamp = stamp
            return settings

    def _settings_stamp(self) -> tuple[int, int, int] | None:
        try:
            stat = self.settings_path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size, stat.st_ino)

    def _load_usable_settings(self) -> dict[str, Any] | None:
        """Read and validate ``settings.json``, logging each new degradation once.

        Returns ``None`` when the file exists but cannot be read.
        """
        try:
            settings, ignored = load_runtime_settings_json(self.settings_path)
        except SettingsValidationError as exc:
            if isinstance(exc.__cause__, OSError):
                self._warn_settings_degradation(
                    (str(exc),),
                    "Cannot read settings file %s; keeping the last known Settings: %s",
                    exc,
                )
                return None
            fallback = unusable_settings_fallback(self.settings_path)
            self._warn_settings_degradation(
                (str(exc),),
                "Ignoring invalid settings file %s and using defaults"
                + (
                    "; Agents that inherit default Permission Rules do not run until it is repaired"
                    if fallback
                    else ""
                )
                + ": %s",
                exc,
            )
            return fallback
        if ignored:
            details = "; ".join(
                f"{diagnostic.path}: {diagnostic.message}" for diagnostic in ignored
            )
            self._warn_settings_degradation(
                tuple(f"{diagnostic.path}: {diagnostic.message}" for diagnostic in ignored),
                "Ignoring invalid Settings keys in %s while keeping valid siblings: %s",
                details,
            )
        else:
            self._settings_diagnostic_signature = None
        return settings

    def _warn_settings_degradation(
        self,
        signature: tuple[str, ...],
        message: str,
        details: Any,
    ) -> None:
        """Log a persisted Settings problem once until its diagnostics change."""
        if signature == self._settings_diagnostic_signature:
            return
        self._settings_diagnostic_signature = signature
        _LOGGER.warning(message, self.settings_path, details)

    def _load_settings_for_update(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Check writability before calling a mutator. Keep raw fields for patch pruning."""
        try:
            document = check_json_document_writable(self.settings_path, SETTINGS_FORMAT) or {}
        except JsonDocumentWriteError as exc:
            raise StorageError(str(exc)) from exc
        fields = cast("dict[str, Any]", strip_unknown_fields(document, SETTINGS_FORMAT.shape))
        fields.pop(FORMAT_VERSION_FIELD, None)
        return fields, document

    def update_settings[SettingsUpdateResult](
        self,
        mutator: Callable[[dict[str, Any]], SettingsUpdateResult],
    ) -> SettingsUpdateResult:
        """Apply one read-modify-write transaction to ``settings.json``."""

        if not callable(mutator):
            raise StorageError("Settings mutator must be callable")

        with document_change(self.settings_path), self._settings_lock:
            merged_settings, _ = self._load_settings_for_update()
            result = mutator(merged_settings)
            self.save_settings(merged_settings)
            return result

    def _preview_settings_change(
        self, prepare: _PrepareSettings[Any]
    ) -> tuple[_Settings, _Settings]:
        """Build a checked preview from one snapshot, leaving its unknown fields in Storage."""
        with self._settings_lock:
            previous, document = self._load_settings_for_update()
        candidate, _ = prepare(previous, document)
        self._check_settings_encoding(candidate, document)
        return previous, candidate

    def _check_settings_encoding(self, candidate: _Settings, document: _Settings) -> None:
        # Keep the encoder at the same call depth as save_settings -> write_json_document.
        # Even a single extra frame can prevent re-encoding a deeply nested unknown field.
        try:
            prepare_json_document(self.settings_path, candidate, SETTINGS_FORMAT, previous=document)
        except JsonDocumentWriteError as exc:
            raise StorageError(str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise StorageError(
                f"Settings contain a value that cannot be serialized: {exc}"
            ) from exc

    def _write_settings_change[Result](
        self,
        prepare: _PrepareSettings[Result],
        before_write: _BeforeSettingsWrite | None,
    ) -> tuple[_Settings, _Settings, Result]:
        """Check the full change before a side effect, then repeat it on the latest file."""
        if before_write is not None:
            previous, candidate = self._preview_settings_change(prepare)
            # Resolving inherited access can itself need Settings and other store locks.
            before_write(previous, candidate)

        with document_change(self.settings_path), self._settings_lock:
            previous, document = self._load_settings_for_update()
            candidate, result = prepare(previous, document)
            self.save_settings(candidate)
            return previous, candidate, result

    def patch_settings(
        self,
        operations: list[SettingsPatchOperation],
        *,
        validate_candidate: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
        before_write: _BeforeSettingsWrite | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], tuple[str, ...]]:
        """Patch known Settings while pruning against a strict raw snapshot.

        The runtime validator sees only known fields. With ``before_write`` it
        runs on both the preview and the final candidate. The hook runs once
        outside the lock. Unknown fields stay within the persistence boundary
        and prevent a leaf reset from pruning their parent object.
        """

        def prepare(previous: _Settings, document: _Settings) -> tuple[_Settings, tuple[str, ...]]:
            candidate, changed_paths = apply_settings_patch(
                previous, operations, preservation_source=document
            )
            if validate_candidate is not None:
                validate_candidate(previous, candidate)
            return candidate, changed_paths

        return self._write_settings_change(prepare, before_write)

    def update_settings_sections(
        self,
        settings_update: Mapping[str, Any],
        *,
        base: Mapping[str, Any] | None = None,
        before_write: _BeforeSettingsWrite | None = None,
    ) -> dict[str, Any]:
        """Persist a parsed public Settings update in one settings transaction.

        With ``base`` (the caller's view of the edited sections, in the update's
        shape), the write is refused with :class:`SettingsConflictError` when it
        would change a value that no longer matches that view. ``before_write``
        receives a checked preview outside the lock before the write transaction.
        """

        if not isinstance(settings_update, Mapping):
            raise StorageError("Settings update must be a mapping")

        unsupported_sections = sorted(set(settings_update) - SETTINGS_UPDATE_SECTIONS)
        if unsupported_sections:
            raise StorageError(f"Unsupported settings sections: {', '.join(unsupported_sections)}")

        def prepare(settings: _Settings, _document: _Settings) -> tuple[_Settings, _Settings]:
            if base is not None:
                stale_paths = settings_updates.stale_setting_paths(settings, settings_update, base)
                if stale_paths:
                    # An expected outcome: the writer re-reads and reapplies its change.
                    _LOGGER.debug("Stale settings update refused (paths=%s)", ",".join(stale_paths))
                    raise SettingsConflictError(stale_paths)
            candidate = copy.deepcopy(settings)
            return candidate, settings_updates.apply_settings_update(candidate, settings_update)

        return self._write_settings_change(prepare, before_write)[2]

    def update_permission_profiles(
        self,
        changes: Mapping[str, Any],
        *,
        base: Mapping[str, Any] | None = None,
        before_delete: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Set or delete named profiles atomically, preserving other profiles and Settings.

        A null entry deletes the profile. A base entry guards the whole edited
        definition; a missing base entry leaves that profile unguarded.
        """

        def apply(settings: dict[str, Any]) -> dict[str, Any]:
            profiles, stale = settings_updates.updated_permission_profiles(
                settings.get("permission_profiles", {}), changes, base
            )
            if stale:
                raise SettingsConflictError(stale)
            if profiles:
                settings["permission_profiles"] = profiles
            else:
                settings.pop("permission_profiles", None)
            return profiles

        deleted = [name for name, value in changes.items() if value is None]
        if not deleted:
            return self.update_settings(apply)

        from core.database.marker import operation_lock, require_no_maintenance

        # Snapshot and restore take this lock before the Settings freeze. Reference
        # scans may take time, so keep the ordinary Settings reader lock free.
        with operation_lock(self.data_dir):
            require_no_maintenance(self.data_dir)
            if before_delete:
                for name in deleted:
                    before_delete(name)
            return self.update_settings(apply)

    def supported_appearance_languages(self) -> list[str]:
        """Return language codes supported by the persisted Settings surface."""

        return sorted(SUPPORTED_APPEARANCE_LANGUAGES)

    def load_appearance_settings(self) -> dict[str, Any]:
        """Return normalized persisted Appearance settings."""

        return normalize_appearance_settings(self._settings_section("appearance"))

    def load_speech_settings(self) -> dict[str, Any]:
        """Return live Provider-facing transcription audio settings."""

        return normalize_speech_settings(self._settings_section("speech"))

    def load_skill_directory_settings(self) -> list[str]:
        """Return normalized extra skill directory settings."""

        return normalize_skill_directories(self._settings_section("skill_directories"))

    def load_model_favorites(self) -> list[str]:
        """Return the user's favorite Model ids."""

        return normalize_model_favorites(self._settings_section("model_favorites"))

    def set_model_favorite(self, model: str, favorite: bool) -> tuple[list[str], bool]:
        """Return the resulting favorite ids and whether the selection changed."""

        with document_change(self.settings_path), self._settings_lock:
            settings, _ = self._load_settings_for_update()
            favorites = normalize_model_favorites(settings.get("model_favorites"))
            if (model in favorites) == favorite:
                return favorites, False
            if favorite:
                favorites.append(model)
            else:
                favorites.remove(model)
            if favorites:
                settings["model_favorites"] = favorites
            else:
                settings.pop("model_favorites", None)
            self.save_settings(settings)
            return favorites, True

    def load_subagent_settings(self) -> dict[str, int]:
        """Return normalized persisted Sub-Agent settings."""

        loaded = self._read_settings()
        settings = loaded if isinstance(loaded, dict) else loaded.values
        return {
            key: normalize_subagent_integer(key, settings.get(key), default)
            for key, default in SUBAGENT_SETTING_DEFAULTS.items()
        }

    def load_compaction_settings(self) -> dict[str, Any]:
        """Return normalized persisted compaction settings."""

        return normalize_compaction_settings(self._settings_section("compaction"), stored=True)

    def load_defaults(self) -> dict[str, Any]:
        """Return normalized persisted defaults settings."""

        return normalize_defaults_settings(self._settings_section("defaults"))

    def load_session_title_settings(self) -> dict[str, Any]:
        """Return live automatic Session-title settings."""
        return normalize_session_title_settings(self._settings_section("session_titles"))

    def load_recall_settings(self) -> dict[str, str]:
        """Return normalized persisted recall backend settings."""

        return normalize_recall_settings(self._settings_section("recall"))

    def load_local_models_settings(self) -> dict[str, Any]:
        """Return normalized persisted local-models settings.

        Shape: ``{"context_windows": {"<provider>/<model_id>": positive int}}``.
        Read live at call time (no reload hook) by the effective-context-window
        resolution and the Ollama adapter's ``num_ctx`` enforcement.
        """

        return normalize_local_models_settings(self._settings_section("local_models"))

    def load_providers_settings(self) -> dict[str, Any]:
        """Return normalized persisted providers settings.

        This established Connection-facing surface remains intentionally narrow;
        OpenRouter request policy and Custom Provider definitions have their own
        loaders below.
        """

        normalized = normalize_providers_settings(self._settings_section("providers"))
        return {"connections": normalized["connections"]}

    def load_custom_providers_settings(self) -> dict[str, dict[str, Any]]:
        """Return normalized, secret-free Custom Provider definitions."""

        normalized = normalize_providers_settings(self._settings_section("providers"))
        return {
            provider_id: dict(provider) for provider_id, provider in normalized["custom"].items()
        }

    def save_custom_provider_settings(
        self,
        provider_id: str,
        provider: Mapping[str, Any],
        *,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        """Create or replace one Custom Provider in a Settings transaction.

        With ``expected_revision`` (the ``custom_provider_revision()`` of the
        record the caller read), the write is refused with
        :class:`SettingsConflictError` when the stored record has changed or
        is gone. The reserved revision "absent" creates only if the id is still free.
        """

        normalized_id = normalize_custom_provider_id(provider_id)
        normalized_provider = normalize_custom_provider_settings(normalized_id, provider)

        def _mutate(settings: dict[str, Any]) -> dict[str, Any]:
            current = normalize_providers_settings(settings.get("providers"))
            custom = dict(current["custom"])
            if expected_revision is not None:
                stored = custom.get(normalized_id)
                revision = "absent" if stored is None else custom_provider_revision(stored)
                if revision != expected_revision:
                    raise SettingsConflictError((f"providers.custom.{normalized_id}",))
            custom[normalized_id] = normalized_provider
            connections = dict(current["connections"])
            connections.setdefault(f"{normalized_id}:default", True)
            settings["providers"] = normalize_providers_settings(
                {
                    "connections": connections,
                    "custom": custom,
                    "openrouter": current["openrouter"],
                    "claude_agent": current["claude_agent"],
                }
            )
            return dict(settings["providers"]["custom"][normalized_id])

        return self.update_settings(_mutate)

    def update_custom_provider_settings(
        self,
        provider_id: str,
        update: Callable[[dict[str, Any]], Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Replace one existing Custom Provider with ``update(current)`` atomically.

        ``update`` receives a copy of the normalized record and returns the new
        record; it runs inside the Settings transaction, so a concurrent write
        to another Settings field is not lost. Raises :class:`StorageError`
        when the Provider does not exist or the new record is invalid.
        """

        normalized_id = normalize_custom_provider_id(provider_id)

        def _mutate(settings: dict[str, Any]) -> dict[str, Any]:
            current = normalize_providers_settings(settings.get("providers"))
            custom = dict(current["custom"])
            existing = custom.get(normalized_id)
            if existing is None:
                raise StorageError(f"Custom Provider '{normalized_id}' does not exist")
            custom[normalized_id] = normalize_custom_provider_settings(
                normalized_id, update(copy.deepcopy(dict(existing)))
            )
            settings["providers"] = normalize_providers_settings(
                {
                    "connections": current["connections"],
                    "custom": custom,
                    "openrouter": current["openrouter"],
                    "claude_agent": current["claude_agent"],
                }
            )
            return dict(settings["providers"]["custom"][normalized_id])

        return self.update_settings(_mutate)

    def delete_custom_provider_settings(self, provider_id: str) -> dict[str, Any] | None:
        """Delete one Custom Provider and its Connection override atomically."""

        normalized_id = normalize_custom_provider_id(provider_id)

        def _mutate(settings: dict[str, Any]) -> dict[str, Any] | None:
            current = normalize_providers_settings(settings.get("providers"))
            custom = dict(current["custom"])
            removed = custom.pop(normalized_id, None)
            if removed is None:
                return None
            connections = dict(current["connections"])
            connections.pop(f"{normalized_id}:default", None)
            settings["providers"] = normalize_providers_settings(
                {
                    "connections": connections,
                    "custom": custom,
                    "openrouter": current["openrouter"],
                    "claude_agent": current["claude_agent"],
                }
            )
            return dict(removed)

        return self.update_settings(_mutate)

    def load_openrouter_routing_settings(self) -> dict[str, Any]:
        """Return the normalized OpenRouter default and per-Model routing policy."""

        normalized = normalize_providers_settings(self._settings_section("providers"))
        return dict(normalized["openrouter"]["routing"])

    def set_provider_connection_enabled(self, connection_key: str, enabled: bool) -> None:
        """Persist one connection's enabled override in a settings transaction.

        *connection_key* is the public ``<provider>:<connection>`` id. The value
        is stored explicitly (not as a delta against the type default) so a later
        change of a connection's shipped default never flips a user's choice.
        """

        if not isinstance(connection_key, str) or ":" not in connection_key:
            raise StorageError("Provider connection key must be a '<provider>:<connection>' string")
        if not isinstance(enabled, bool):
            raise StorageError("Provider connection enabled value must be a boolean")

        def _mutate(settings: dict[str, Any]) -> None:
            connections = dict(
                normalize_providers_settings(settings.get("providers"))["connections"]
            )
            connections[connection_key] = enabled
            current = normalize_providers_settings(settings.get("providers"))
            settings["providers"] = normalize_providers_settings(
                {
                    "connections": connections,
                    "custom": current["custom"],
                    "openrouter": current["openrouter"],
                    "claude_agent": current["claude_agent"],
                }
            )

        self.update_settings(_mutate)

    def load_debug_settings(self) -> dict[str, Any]:
        """Return normalized persisted debug settings."""

        return normalize_debug_settings(self._settings_section("debug"))

    def load_archive_settings(self, *, strict: bool = False) -> dict[str, Any]:
        """Return normalized persisted archive settings.

        Like every section, the default read falls back to the defaults when
        ``settings.json`` is degraded. A ``strict`` read never does, because a
        default retention period could delete entries the user meant to keep
        longer; retention reads this way. A file that cannot be read (invalid
        JSON, another format version) or an invalid ``archive`` section then
        raises :class:`StorageError`, while a missing file or section reads as
        the defaults and an invalid other section does not matter.
        """

        if not strict:
            return normalize_archive_settings(self._settings_section("archive"))
        try:
            settings, ignored = load_runtime_settings_json(self.settings_path)
        except SettingsValidationError as exc:
            raise StorageError(str(exc)) from exc
        problems = [
            f"{diagnostic.path}: {diagnostic.message}"
            for diagnostic in ignored
            if diagnostic.path == "$.archive" or diagnostic.path.startswith("$.archive.")
        ]
        if problems:
            raise StorageError(f"{self.settings_path}: {'; '.join(problems)}")
        return normalize_archive_settings(settings.get("archive"))

    def load_reflection_settings(self) -> dict[str, Any]:
        """Return normalized persisted background-reflection settings."""

        return normalize_reflection_settings(self._settings_section("reflection"))

    def load_librarian_settings(self) -> dict[str, Any]:
        """Return normalized persisted Librarian settings."""

        return normalize_librarian_settings(self._settings_section("librarian"))

    def load_notification_settings(self) -> dict[str, bool]:
        """Return all persisted desktop-notification switches."""

        return normalize_notification_settings(self._settings_section("notifications"))

    def load_web_fetch_settings(self) -> dict[str, Any]:
        return normalize_web_fetch_settings(self._settings_section("web_fetch"))

    def load_web_search_settings(self) -> dict[str, Any]:
        """Return normalized persisted web search provider settings."""

        return normalize_web_search_settings(self._settings_section("web_search"))

    def load_model_task_settings(self) -> dict[str, dict[str, Any]]:
        """Return normalized persisted task-model bindings."""

        return normalize_model_task_settings(self._settings_section("model_tasks"))

    def load_extensions_settings(self) -> dict[str, Any]:
        """Return the normalized persisted ``extensions`` section.

        Shape ``{"disabled": [...], "config": {<name>: {...}}}``. Restart-applied
        — the runtime reads it at ``Runtime.start()``; this accessor exists so the
        ``extensions.list`` RPC can surface persisted config alongside records.
        """

        return normalize_extensions_settings(self._settings_section("extensions"))

    def update_model_task_settings(
        self,
        model_tasks: Mapping[str, Any],
        *,
        base: Mapping[str, Any] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Persist sparse task-model binding updates and return the full section.

        ``base`` is the caller's view of the bindings it writes; like
        :meth:`update_settings_sections`, the write is refused with
        :class:`SettingsConflictError` when it would change a value that no
        longer matches that view.
        """

        if not isinstance(model_tasks, Mapping):
            raise StorageError("Model task settings must be a mapping")

        updated = self.update_settings_sections(
            {"model_tasks": model_tasks},
            base=None if base is None else {"model_tasks": base},
        )
        return cast("dict[str, dict[str, Any]]", updated["model_tasks"])

    def save_settings(self, settings: Mapping[str, Any]) -> None:
        """Atomically write ``settings.json``, keeping the unknown fields on disk.

        Refuses to overwrite a file that fails to load (see
        :func:`core.json_documents.write_json_document`).
        """

        if not isinstance(settings, Mapping):
            raise StorageError("Settings must be a mapping")

        # Wait for a snapshot before taking the lock that loop-side readers use.
        with document_change(self.settings_path), self._settings_lock:
            self.ensure_directories()
            self._settings_cache_stamp = None
            try:
                committed = write_json_document(
                    self.settings_path, settings, SETTINGS_FORMAT, data_dir=self.data_dir
                )
            except JsonDocumentWriteError as exc:
                raise StorageError(str(exc)) from exc
            except (TypeError, ValueError) as exc:
                raise StorageError(
                    f"Settings contain a value that cannot be serialized: {exc}"
                ) from exc
            except AtomicWriteSyncError as exc:
                # The new entry is visible even if it is temporarily unreadable.
                # Unknown fields merged by the writer do not enter the runtime view.
                self._remember_saved_settings(
                    render_json_document(settings, version=SETTINGS_FORMAT.version, sort_keys=True)
                )
                raise StorageError(
                    f"Settings were saved to {self.settings_path}, but vBot could not confirm "
                    f"that the change will survive a system crash: {exc}"
                ) from exc
            except OSError as exc:
                raise StorageError(f"Cannot write {self.settings_path}: {exc}") from exc
            else:
                self._remember_saved_settings(committed)
            finally:
                self._settings_revision += 1

    def _remember_saved_settings(self, committed: str) -> None:
        """Keep the published Settings available while the new file cannot be read."""
        try:
            usable, _ignored = decode_runtime_settings_json(committed, self.settings_path)
        except SettingsValidationError:
            # A subsequent readable load can report any degraded file.
            self._settings_last_loaded = None
        else:
            self._settings_last_loaded = _SettingsVersion(json.dumps(usable))

    def copy_agent_prompt_fragments(self, agent_id: str, *, overwrite: bool = False) -> list[Path]:
        """Seed an Agent prompt scope from the currently effective default fragments."""

        return self._prompt_fragments.copy_agent_prompt_fragments(agent_id, overwrite=overwrite)

    def agent_prompts_dir(self, agent_id: str) -> Path:
        """Return the prompt-fragment directory for one Agent."""

        return self._prompt_fragments.agent_prompts_dir(agent_id)

    def read_agent_prompt_fragment(self, agent_id: str, fragment_name: str) -> str:
        """Read an Agent prompt fragment, returning an empty string when absent."""

        return self._prompt_fragments.read_agent_prompt_fragment(agent_id, fragment_name)

    def read_prompt_fragment(self, fragment_name: str) -> str:
        """Read a prompt fragment from the data directory, falling back to resources."""

        return self._prompt_fragments.read_prompt_fragment(fragment_name)

    def read_block_layout(self, scope: str | None) -> list[LayoutEntry]:
        """Read a scope's ordered block layout, or ``[]`` when none is written yet."""

        return self._prompt_blocks.read_layout(scope)

    def write_block_layout(
        self,
        scope: str | None,
        entries: Sequence[LayoutEntry],
        *,
        reset: bool = False,
    ) -> Path:
        """Atomically write a scope's ordered block layout.

        ``reset`` replaces a layout file that fails to load instead of refusing.
        """

        return self._prompt_blocks.write_layout(scope, entries, reset=reset)

    def prune_block_layout(
        self,
        scope: str | None,
        entries: Sequence[LayoutEntry],
        known_ids: frozenset[str] | set[str],
    ) -> Path:
        """Write a scope's block layout keeping only entries with a live definition."""

        return self._prompt_blocks.prune_layout(scope, entries, known_ids)

    def seed_agent_block_layout(
        self,
        agent_id: str,
        default_layout: Sequence[LayoutEntry],
        *,
        overwrite: bool = False,
    ) -> Path | None:
        """Seed an agent scope's block layout from the current default layout."""

        return self._prompt_blocks.seed_agent_layout(agent_id, default_layout, overwrite=overwrite)

    def read_block_override(self, scope: str | None, block_id: str) -> str | None:
        """Read a block's text override in a scope, or ``None`` when absent."""

        return self._prompt_blocks.read_block_override(scope, block_id)

    def write_block_override(self, scope: str | None, block_id: str, content: str) -> Path:
        """Atomically write a block's text override in a scope."""

        return self._prompt_blocks.write_block_override(scope, block_id, content)

    def remove_block_override(self, scope: str | None, block_id: str) -> bool:
        """Remove a block's text override in a scope, returning whether one existed."""

        return self._prompt_blocks.remove_block_override(scope, block_id)

    @staticmethod
    def _resolve_data_dir(data_dir: str | Path | None, config: ConfigProtocol | None) -> Path:
        if data_dir is not None:
            return Path(data_dir)

        if config is not None and hasattr(config, "data_dir"):
            return Path(config.data_dir)

        if config is not None:
            configured = config.get("DATA_DIR") or config.get("VBOT_DATA_DIR")
            if configured:
                return Path(configured)

        return DEFAULT_DATA_DIR

    @staticmethod
    def _resolve_resources_dir(resources_dir: str | Path | None) -> Path:
        if resources_dir is not None:
            return Path(resources_dir)
        return Path(__file__).resolve().parents[2] / "resources"


def _settings_lock(path: Path) -> RLock:
    # Resolve directory aliases only: a save replaces the file's own entry.
    key = os.path.normcase(os.path.join(os.path.realpath(path.parent), path.name))
    with _SETTINGS_LOCKS_GUARD:
        lock = _SETTINGS_LOCKS.get(key)
        if lock is None:
            lock = RLock()
            _SETTINGS_LOCKS[key] = lock
        return lock


def _spellings(transaction: SecretTransaction, key: str) -> tuple[str, ...]:
    """Every stored credential name that is ``key`` on this system, damaged ones included."""

    wanted = credential_name_key(key)
    return tuple(
        name for name in transaction.names(CREDENTIALS) if credential_name_key(name) == wanted
    )

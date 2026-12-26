"""Resolve wire profiles for (Provider, Connection, Model id).

``WireProfiles`` owns the bundled wire profile files, Custom Provider wire
blocks and the optional observation source, and resolves one immutable
:class:`~core.providers.wire_profile.WireProfile` per target. See the module
docstring of :mod:`core.providers.wire_profile` for the layer order.
"""

from __future__ import annotations

import functools
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from weakref import ReferenceType, ref

from core.providers._wire_binding import WireBinding
from core.providers._wire_profile_files import (
    WireIssueReport,
    WireProfileFile,
    load_wire_profile_files,
    parse_wire_profile_block,
)
from core.providers._wire_resolution import (
    LAYER_CATALOG,
    LAYER_CATALOG_HINT,
    LAYER_FAMILY_DEFAULT,
    LAYER_FILE_CONNECTION,
    LAYER_FILE_DEFAULTS,
    LAYER_FILE_PROTOCOL,
    LAYER_MODEL,
    LAYER_MODEL_CONNECTION,
    LAYER_OBSERVED,
    LAYER_PROTOCOL,
    LAYER_RULE,
)
from core.providers._wire_resolution import Resolution as _Resolution
from core.providers.wire_observations import (
    ObservedFacts,
    WireObservations,
)
from core.providers.wire_profile import (
    PROTOCOLS,
    ProfileStatus,
    Protocol,
    Verification,
    WireProfile,
)
from core.utils.config import VBOT_ROOT
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.models.models import Model

_LOGGER = get_logger("providers.wire_profiles")
_MAX_UNLISTED_PROFILES = 512

ModelResolver = Callable[[str, str], "Model | None"]
"""``(provider_id, model_id) -> Model | None`` from the live Model DB."""

ProtocolSupport = Callable[[str], Sequence[Protocol] | None]
"""``provider_id -> protocols its Adapter speaks`` (first = default), or ``None``."""

type _ProfileKey = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    model: ReferenceType[Model] | None
    protocols: tuple[Protocol, ...] | None
    observed: ObservedFacts | None
    profile: WireProfile


class _ProfileCache:
    def __init__(self) -> None:
        self.catalog: dict[_ProfileKey, _CacheEntry] = {}
        self.unlisted: OrderedDict[_ProfileKey, _CacheEntry] = OrderedDict()


class WireProfiles:
    """Resolve and cache wire profiles for every Provider of one Runtime."""

    def __init__(
        self,
        *,
        files: Mapping[str, WireProfileFile],
        protocol_support: ProtocolSupport,
        model_resolver: ModelResolver,
        report: WireIssueReport,
        observations: WireObservations | None = None,
    ) -> None:
        self._files: Mapping[str, WireProfileFile] = MappingProxyType(dict(files))
        self._protocol_support = protocol_support
        self._model_resolver = model_resolver
        self._report = report
        self._observations = observations
        self._cache = _ProfileCache()
        self._lock = threading.RLock()

    def replace_files(self, files: Mapping[str, WireProfileFile]) -> None:
        """Swap the profile data (bundled files plus Custom Provider blocks)."""

        with self._lock:
            self._files = MappingProxyType(dict(files))
            self._cache = _ProfileCache()

    def set_observations(self, observations: WireObservations | None) -> None:
        with self._lock:
            self._observations = observations
            self._cache = _ProfileCache()

    @property
    def files(self) -> Mapping[str, WireProfileFile]:
        """The current profile data by Provider id (bundled files plus Custom Provider blocks)."""
        return self._files

    def resolve(self, provider_id: str, connection_id: str, model_id: str) -> WireProfile:
        """Return the wire profile for one Model id on one local Connection id.

        ``model_id`` may carry a ``::`` suffix; it is resolved by its bare wire id.
        """

        bare_id = model_id.split("::", 1)[0]
        model = self._model_resolver(provider_id, bare_id)
        supported = self._protocol_support(provider_id)
        protocols = tuple(supported) if supported is not None else None
        key = (provider_id, connection_id, bare_id)
        with self._lock:
            file = self._files.get(provider_id)
            observations = self._observations
            cache = self._cache
            entries = cache.unlisted if model is None else cache.catalog
            cached = entries.get(key)
            if model is None and cached is not None:
                cache.unlisted.move_to_end(key)
        observed = (
            observations.facts_for(provider_id, connection_id, bare_id)
            if observations is not None
            else None
        )
        if (
            cached is not None
            and (cached.model() if cached.model is not None else None) is model
            and cached.protocols == protocols
            and cached.observed is observed
        ):
            return cached.profile
        profile = _Resolution(
            provider_id=provider_id,
            connection_id=connection_id,
            model_id=bare_id,
            model=model,
            file=file,
            protocols=protocols,
            observed=observed,
            report=self._report,
        ).resolve()
        with self._lock:
            # Keep a replacement cache or another resolution's entry published while we worked.
            if self._cache is cache and entries.get(key) is cached:
                model_ref = self._catalog_model_ref(key, model) if model is not None else None
                if model is not None and model_ref is None:
                    return profile
                entries[key] = _CacheEntry(model_ref, protocols, observed, profile)
                if len(cache.unlisted) > _MAX_UNLISTED_PROFILES:
                    cache.unlisted.popitem(last=False)
        return profile

    def _catalog_model_ref(self, key: _ProfileKey, model: Model) -> ReferenceType[Model] | None:
        """Release profiles when their catalog Model leaves use."""

        owner_ref = ref(self)

        def discard(model_ref: ReferenceType[Model]) -> None:
            owner = owner_ref()
            if owner is None:
                return
            with owner._lock:
                current = owner._cache.catalog.get(key)
                if current is not None and current.model is model_ref:
                    del owner._cache.catalog[key]

        try:
            return ref(model, discard)
        except TypeError:
            # Standalone resolvers may return structurally compatible Model records.
            return None

    def status(
        self, provider_id: str, connection_id: str, model_id: str
    ) -> tuple[ProfileStatus, Verification | None]:
        """Return ``(status, verification)`` of one target without resolving its profile.

        Equals the ``status`` and ``verification`` of :meth:`resolve`: they
        depend only on the Model entry and the matching rules, never on learned
        observations, so a listing of every catalog Model stays cheap.
        """

        bare_id = model_id.split("::", 1)[0]
        file = self._files.get(provider_id)
        resolution = _Resolution(
            provider_id=provider_id,
            connection_id=connection_id,
            model_id=bare_id,
            model=self._model_resolver(provider_id, bare_id),
            file=file,
            protocols=None,
            observed=None,
            report=self._report,
        )
        return resolution.status()

    def bind(self, provider_id: str, connection_id: str) -> WireBinding:
        """Return the profile and observation view of one Connection (for Adapters)."""

        return WireBinding(
            provider_id=provider_id,
            connection_id=connection_id,
            profiles=self,
            observations=self._observations,
        )


_reported_issues: set[str] = set()


def log_wire_profile_issue(message: str) -> None:
    """Log a wire profile data issue once per process."""

    if message in _reported_issues:
        return
    _reported_issues.add(message)
    _LOGGER.warning("Wire profile data issue: %s", message)


@functools.cache
def bundled_wire_profile_files(resources_dir: Path | None = None) -> Mapping[str, WireProfileFile]:
    """The wire profile files shipped in ``<resources>/wire`` (each directory loaded once).

    ``resources_dir`` defaults to this installation's ``resources`` directory.
    """

    return _load_bundled_files((resources_dir or VBOT_ROOT / "resources").resolve())


@functools.cache
def _load_bundled_files(resources_dir: Path) -> Mapping[str, WireProfileFile]:
    return MappingProxyType(load_wire_profile_files(resources_dir, report=log_wire_profile_issue))


def custom_provider_wire_file(
    provider_id: str,
    provider: Mapping[str, Any],
    *,
    report: WireIssueReport,
    source: str | None = None,
) -> WireProfileFile | None:
    """Parse the ``wire`` block of one Custom Provider Settings record.

    The block is that Provider's wire profile file: the body of a bundled file
    without ``format_version``. It may only name the Provider's one Connection
    and the protocols its Adapter speaks. ``None`` when the record has no block
    or the block is not an object (reported); every other invalid entry is
    reported and omitted on its own.
    """

    raw = provider.get("wire")
    if raw is None:
        return None
    # Imported here: Adapters import this module, and Settings import Providers lazily.
    from core.providers.adapter_types import ADAPTER_TYPES
    from core.settings.normalizers import CUSTOM_PROVIDER_CONNECTION_ID

    adapter_class = ADAPTER_TYPES.get(str(provider.get("adapter")))
    return parse_wire_profile_block(
        provider_id,
        raw,
        source=source or f"settings.json:providers.custom.{provider_id}.wire",
        report=report,
        connection_ids=(CUSTOM_PROVIDER_CONNECTION_ID,),
        protocols=adapter_class.WIRE_PROTOCOLS if adapter_class is not None else None,
    )


def wire_profile_files(
    custom_providers: Mapping[str, Mapping[str, Any]] | None = None,
    resources_dir: Path | None = None,
) -> Mapping[str, WireProfileFile]:
    """The bundled files (of ``resources_dir``) plus every Custom Provider's wire block.

    A Custom Provider's block is its only file; without a block it resolves
    from the protocol defaults and its catalog.
    """

    files = dict(bundled_wire_profile_files(resources_dir))
    for provider_id, provider in (custom_providers or {}).items():
        files.pop(provider_id, None)
        parsed = custom_provider_wire_file(provider_id, provider, report=log_wire_profile_issue)
        if parsed is not None:
            files[provider_id] = parsed
    return MappingProxyType(files)


def standalone_wire_binding(
    *,
    provider_id: str,
    connection_id: str,
    protocols: Sequence[Protocol],
    model_lookup: Callable[[str], Model | None] | None,
    files: Mapping[str, WireProfileFile] | None = None,
) -> WireBinding:
    """Profile lookup for an Adapter built outside a Runtime (tools, tests).

    Uses ``files`` (the bundled files when omitted) and the Adapter's own Model
    lookup. Learned facts live in memory for the Adapter's lifetime only.
    """

    def resolve_model(_provider_id: str, model_id: str) -> Model | None:
        return model_lookup(model_id) if model_lookup is not None else None

    profiles = WireProfiles(
        files=bundled_wire_profile_files() if files is None else files,
        protocol_support=lambda _provider_id: protocols,
        model_resolver=resolve_model,
        report=log_wire_profile_issue,
        observations=WireObservations(None, save_delay=None),
    )
    return profiles.bind(provider_id, connection_id)


__all__ = [
    "bundled_wire_profile_files",
    "custom_provider_wire_file",
    "log_wire_profile_issue",
    "standalone_wire_binding",
    "wire_profile_files",
    "LAYER_CATALOG",
    "LAYER_CATALOG_HINT",
    "LAYER_FILE_CONNECTION",
    "LAYER_FILE_DEFAULTS",
    "LAYER_FAMILY_DEFAULT",
    "LAYER_FILE_PROTOCOL",
    "LAYER_MODEL",
    "LAYER_MODEL_CONNECTION",
    "LAYER_OBSERVED",
    "LAYER_PROTOCOL",
    "LAYER_RULE",
    "PROTOCOLS",
    "ModelResolver",
    "WireBinding",
    "ProtocolSupport",
    "WireProfiles",
]

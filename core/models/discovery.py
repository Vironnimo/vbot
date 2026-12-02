"""Dynamic model discovery pipeline.

The discovery pipeline fetches provider model metadata, normalizes it into the
same JSON shape consumed by :class:`ModelRegistry`, and writes the resulting
provider model file.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx

from core.models._discovery_http import (
    DiscoveryRequest as DiscoveryRequest,
)
from core.models._discovery_http import (
    _append_query_params,
    _fetch_json_payload,
    _fetch_raw_models,
    _get_supplementary_params,
    _join_url,
    _post_json_payload,
    _require_discovery_target,
)
from core.models._discovery_http import (
    build_discovery_request as build_discovery_request,
)
from core.models._discovery_projection import (
    _admitted_models,
    _merge_models_by_connection,
    _model_to_data,
    _models_for_connection_enrichment,
    _project_provider_models,
    _read_existing_provider_models,
    _tag_fresh_models,
)
from core.models.assembly import load_canonical_layer
from core.models.database import MODEL_DB_WORKERS, provider_catalog_filename
from core.models.models import (
    Model,
    ModelRegistry,
)
from core.models.models_dev import (
    ModelsDevCatalog,
)
from core.providers._wire_profile_files import WireProfileFile
from core.providers.adapter import ProviderAdapter
from core.providers.adapter_types import discovery_adapter_type
from core.providers.errors import CatalogEntrySkipped, NetworkError
from core.providers.providers import ConnectionConfig, ProviderConfig
from core.providers.token_getter import OAuthRequestRecovery, StaticTokenGetter, TokenGetter
from core.utils.atomic import atomic_write_text
from core.utils.errors import ProviderError, VBotError
from core.utils.logging import get_logger

_LOGGER = get_logger("models.discovery")
_HeaderSource = dict[str, str] | Callable[[], Awaitable[dict[str, str]]]
_CATALOG_IDENTITY_FIELDS = frozenset(
    {"id", "object", "created", "owned_by", "root", "parent", "permission", "name"}
)


class ModelDiscoveryError(VBotError):
    """Expected model discovery failure safe to return through RPC."""


class RawModelFilter(Protocol):
    """Pre-normalization filter for provider-native model dictionaries."""

    def accepts(self, raw_model: Mapping[str, Any]) -> bool:
        """Return whether ``raw_model`` should continue through discovery."""


class PassthroughRawFilter:
    """Raw model filter that accepts every model."""

    def accepts(self, raw_model: Mapping[str, Any]) -> bool:
        return True


class ModelFilter(Protocol):
    """Post-normalization filter for vBot Model instances."""

    def accepts(self, model: Model) -> bool:
        """Return whether ``model`` should be written to the registry file."""


class PassthroughModelFilter:
    """Normalized model filter that accepts every model."""

    def accepts(self, model: Model) -> bool:
        return True


async def fetch_account_model_ids(
    provider: ProviderConfig, connection: ConnectionConfig, credential: str | TokenGetter
) -> tuple[str, frozenset[str]]:
    """Read private membership without projecting it into the shared Model DB."""
    request = await build_discovery_request(provider, connection)
    getter = StaticTokenGetter(credential) if isinstance(credential, str) else credential
    last_token = ""

    async def headers() -> dict[str, str]:
        nonlocal last_token
        last_token = await getter()
        if not last_token:
            raise ModelDiscoveryError("Account catalog requires a credential")
        return request.headers(last_token)

    recovery = OAuthRequestRecovery(getter, connection.auth) if connection.type == "oauth" else None
    rows = await _fetch_raw_models(request.url, headers, auth_recovery=recovery)
    ids: set[str] = set()
    for row in rows:
        model_id = row.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            raise ModelDiscoveryError("Account catalog contains a Model without an id")
        ids.add(model_id)
    return last_token, frozenset(ids)


class PreparedModelCatalog(Protocol):
    """Provider discovery results ready to merge into the current local Model DB."""

    def write(self, resources_dir: Path) -> dict[str, Any]:
        """Write the projection and report its Provider, final Model count and fetch time."""
        ...


@contextmanager
def _discovery_errors(provider_id: str) -> Iterator[None]:
    try:
        yield
    except (httpx.HTTPError, ProviderError, NetworkError, OSError, ValueError) as exc:
        # The caller reports a failed Connection or a reachability transition.
        raise ModelDiscoveryError(
            f"Model discovery failed for provider '{provider_id}': {exc}"
        ) from exc


def published_catalog_summary(resources_dir: Path, provider_id: str) -> dict[str, Any]:
    """Report the effective staged catalog when another refresh already published it."""
    path = resources_dir / "models" / provider_catalog_filename(provider_id)
    with _discovery_errors(provider_id):
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
            raise ValueError("Expected a Provider catalog with a models object")
        summary = {"provider_id": provider_id, "model_count": len(data["models"])}
        if isinstance(fetched_at := data.get("fetched_at"), str):
            summary["fetched_at"] = fetched_at
        return summary


@dataclass(frozen=True, slots=True)
class _FetchedModelCatalog:
    provider: ProviderConfig
    connection: ConnectionConfig | None
    models: Mapping[str, Model]
    sparse_models: Mapping[str, Model]
    models_dev_catalog: ModelsDevCatalog | None
    wire_files: Mapping[str, WireProfileFile] | None
    fetched_at: str

    def write(self, resources_dir: Path) -> dict[str, Any]:
        with _discovery_errors(self.provider.id):
            count = _persist_projection(
                resources_dir,
                self.provider,
                self.connection,
                self.models,
                self.sparse_models,
                self.models_dev_catalog,
                self.wire_files,
                self.fetched_at,
            )
        return {
            "provider_id": self.provider.id,
            "model_count": count,
            "fetched_at": self.fetched_at,
        }


async def refresh_models(
    provider_config: ProviderConfig,
    credential_value: str | TokenGetter,
    resources_dir: Path,
    raw_filter: RawModelFilter | None = None,
    model_filter: ModelFilter | None = None,
    credential_connection: ConnectionConfig | None = None,
    models_dev_catalog: ModelsDevCatalog | None = None,
    wire_files: Mapping[str, WireProfileFile] | None = None,
    raw_models: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fetch one Provider catalog and persist its projection on the Model DB worker."""
    prepared = await fetch_model_catalog(
        provider_config,
        credential_value,
        raw_filter=raw_filter,
        model_filter=model_filter,
        credential_connection=credential_connection,
        models_dev_catalog=models_dev_catalog,
        wire_files=wire_files,
        raw_models=raw_models,
    )
    return await MODEL_DB_WORKERS.run(prepared.write, resources_dir)


async def fetch_model_catalog(
    provider_config: ProviderConfig,
    credential_value: str | TokenGetter,
    raw_filter: RawModelFilter | None = None,
    model_filter: ModelFilter | None = None,
    credential_connection: ConnectionConfig | None = None,
    models_dev_catalog: ModelsDevCatalog | None = None,
    wire_files: Mapping[str, WireProfileFile] | None = None,
    raw_models: Sequence[Mapping[str, Any]] | None = None,
) -> PreparedModelCatalog:
    """Fetch and normalize one Provider catalog without touching the local Model DB.

    Fetch the selected Connection's catalog and adapter-declared supplementary
    facts using its endpoint and credentials. The result retains normalized
    Models and the inputs for wire admission and models.dev enrichment. Its
    synchronous write merges this Connection into the latest local catalog.

    Args:
        models_dev_catalog: An optional pre-fetched models.dev catalog used to
            enrich each model with a canonical pointer / deviating ladder. When
            ``None``, enrichment is skipped and the pure wire-fact projection is
            written (the join is enrichment, not a dependency). Fetching the
            catalog ONCE per refresh is the caller's job (the RPC refresh path
            and the regen script) so it is not re-fetched per provider.
        raw_models: Optional primary catalog already fetched by a native Provider.
            It replaces the primary HTTP request while preserving normalization,
            admission, Connection merging, and projection persistence.
        wire_files: The wire profile data whose admission decides which Models
            are written; the bundled files when ``None``. A Runtime passes its
            own, so a Custom Provider's Settings ``wire`` block applies.
    """

    if raw_models is None:
        _require_discovery_target(provider_config, credential_connection)

    raw_filter = raw_filter or PassthroughRawFilter()
    model_filter = model_filter or PassthroughModelFilter()

    fetched_at = datetime.now(UTC).isoformat()
    with _discovery_errors(provider_config.id):
        request = (
            await build_discovery_request(provider_config, credential_connection)
            if raw_models is None
            else None
        )
        adapter_class: Any = (
            request.adapter_class if request else discovery_adapter_type(provider_config)
        )
        if adapter_class is None:
            raise ValueError("Provider has no catalog normalizer")
        base_url = request.base_url if request else provider_config.base_url
        url = request.url if request else ""
        token_getter = (
            StaticTokenGetter(credential_value)
            if isinstance(credential_value, str)
            else credential_value
        )

        async def build_headers() -> dict[str, str]:
            return request.headers(await token_getter()) if request else {}

        connection = credential_connection or next(iter(provider_config.connections), None)

        def request_auth_recovery() -> OAuthRequestRecovery | None:
            return (
                OAuthRequestRecovery(token_getter, connection.auth)
                if connection is not None and connection.type == "oauth"
                else None
            )

        raw_models = (
            await _fetch_raw_models(
                request.url, build_headers, auth_recovery=request_auth_recovery()
            )
            if request
            else list(raw_models or [])
        )

        # Some providers (e.g. OpenRouter) require supplementary API calls
        # with different query parameters to discover dedicated task models
        # (STT, TTS, image/audio/video generation) excluded from the default
        # model listing.
        supplementary_params = _get_supplementary_params(adapter_class) if request else []
        if supplementary_params:
            seen_ids = {m.get("id") for m in raw_models if isinstance(m.get("id"), str)}
            for params in supplementary_params:
                supplementary_url = _append_query_params(url, params)
                try:
                    supplementary_models = await _fetch_raw_models(
                        supplementary_url, build_headers, auth_recovery=request_auth_recovery()
                    )
                except (httpx.HTTPError, ProviderError, NetworkError, ValueError) as exc:
                    _LOGGER.warning(
                        "Supplementary model fetch failed for provider '%s' with params %s: %s",
                        provider_config.id,
                        params,
                        exc,
                    )
                    continue
                for supplementary_model in supplementary_models:
                    model_id = supplementary_model.get("id")
                    if isinstance(model_id, str) and model_id not in seen_ids:
                        raw_models.append(supplementary_model)
                        seen_ids.add(model_id)

        normalized_models: dict[str, Model] = {}
        sparse_models: dict[str, Model] = {}
        for raw_model in raw_models:
            if not raw_filter.accepts(raw_model):
                continue
            connection_catalog_filter = getattr(
                adapter_class,
                "accepts_discovered_model",
                None,
            )
            if callable(connection_catalog_filter) and not connection_catalog_filter(
                raw_model,
                credential_connection,
            ):
                continue
            try:
                model = adapter_class.normalize_catalog_entry(raw_model, provider_config.defaults)
                if isinstance(adapter_class, type) and issubclass(adapter_class, ProviderAdapter):
                    model = adapter_class.finalize_discovered_model(
                        model,
                        credential_connection,
                    )
            except CatalogEntrySkipped as exc:
                _LOGGER.debug(
                    "Skipping model during discovery for provider '%s': %s",
                    provider_config.id,
                    exc,
                )
                continue
            if model.model_id in provider_config.catalog_exclusions:
                _LOGGER.debug(
                    "Excluded unusable catalog model (provider=%s model=%s)",
                    provider_config.id,
                    model.model_id,
                )
                continue
            if model_filter.accepts(model):
                normalized_models[model.model_id] = model
                if (
                    set(raw_model) <= _CATALOG_IDENTITY_FIELDS
                    and "chat" in model.capabilities.task_types
                ):
                    sparse_models[model.model_id] = model

        # A provider may need per-model detail calls to fill capabilities the
        # listing endpoint omits (e.g. Ollama's POST /api/show for tool/vision/
        # thinking support and the context window). The adapter owns the
        # endpoints and the projection; discovery supplies POST plumbing with
        # the same retry semantics as the catalog GET. A failure degrades to
        # the un-enriched catalog, never a failed refresh.
        enrich_discovered_models = getattr(adapter_class, "enrich_discovered_models", None)
        if callable(enrich_discovered_models):

            async def _post_enrichment_json(endpoint: str, payload: dict[str, Any]) -> Any:
                return await _post_json_payload(
                    _join_url(base_url, endpoint),
                    build_headers,
                    payload,
                    auth_recovery=request_auth_recovery(),
                )

            try:
                enriched_models = await enrich_discovered_models(
                    normalized_models, _post_enrichment_json
                )
            except (httpx.HTTPError, ProviderError, NetworkError, ValueError) as exc:
                _LOGGER.warning(
                    "Model enrichment fetch failed for provider '%s': %s",
                    provider_config.id,
                    exc,
                )
            else:
                normalized_models.update(enriched_models)

        # A provider may expose dedicated task-capability catalogs (e.g. the
        # OpenRouter image API) whose typed per-model option schemas the
        # default models endpoint omits. The adapter owns those endpoints and
        # their projection into ``capabilities.task_options``; discovery only
        # supplies the fetch plumbing. A failure degrades to a catalog without
        # task options, never a failed refresh.
        discover_task_models = getattr(adapter_class, "discover_task_models", None)
        if callable(discover_task_models):

            async def _fetch_task_json(endpoint: str) -> Any:
                return await _fetch_json_payload(
                    _join_url(base_url, endpoint),
                    build_headers,
                    auth_recovery=request_auth_recovery(),
                )

            try:
                task_models = await discover_task_models(normalized_models, _fetch_task_json)
            except (httpx.HTTPError, ProviderError, NetworkError, ValueError) as exc:
                _LOGGER.warning(
                    "Task-model catalog fetch failed for provider '%s': %s",
                    provider_config.id,
                    exc,
                )
            else:
                normalized_models.update(task_models)

    return _FetchedModelCatalog(
        provider_config,
        credential_connection,
        normalized_models,
        sparse_models,
        models_dev_catalog,
        wire_files,
        fetched_at,
    )


def _persist_projection(
    resources_dir: Path,
    provider_config: ProviderConfig,
    credential_connection: ConnectionConfig | None,
    normalized_models: Mapping[str, Model],
    sparse_models: Mapping[str, Model],
    catalog: ModelsDevCatalog | None,
    wire_files: Mapping[str, WireProfileFile] | None,
    fetched_at: str,
) -> int:
    """Merge a Connection's catalog with the current file on the Model DB worker."""
    models_dir = resources_dir / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    # Refresh writes the PURE provider projection — NO override baking (that
    # cross-file merge moved to LOAD in Phase 2). Each model is serialized to
    # data and enriched with a models.dev canonical pointer / deviating ladder.
    output_path = models_dir / provider_catalog_filename(provider_config.id)
    existing_models = _read_existing_provider_models(output_path)
    projected_models = _project_provider_models(
        normalized_models,
        provider_config,
        catalog,
        _models_for_connection_enrichment(
            existing_models,
            credential_connection.id if credential_connection is not None else None,
        ),
        identity_only={
            model_id
            for model_id, sparse in sparse_models.items()
            if normalized_models.get(model_id) is sparse
        },
        previous_canonical=(
            load_canonical_layer(models_dir / "models.json", models_dir / "models.overrides.json")
            if catalog is None
            else {}
        ),
    )
    projected_models = _admitted_models(
        projected_models,
        normalized_models,
        provider_config,
        credential_connection,
        wire_files,
    )
    connection_id = credential_connection.id if credential_connection is not None else None
    tagged_fresh = _tag_fresh_models(projected_models, connection_id)
    final_models = _merge_models_by_connection(
        existing_models,
        tagged_fresh,
        connection_id,
        provider_connection_ids=tuple(connection.id for connection in provider_config.connections),
        capability_defaults={
            model_id: _model_to_data(model)["capabilities"]
            for model_id, model in sparse_models.items()
            # OpenCode's identity-only fallback was restored before projecting
            # its wire capabilities. Reapplying stale fields here could undo that.
            if provider_config.adapter not in ("opencode_go", "opencode_zen")
            and normalized_models.get(model_id) is model
        },
    )
    output_data = {
        "provider_id": provider_config.id,
        "source": "discovery",
        "fetched_at": fetched_at,
        "models": final_models,
    }
    atomic_write_text(output_path, json.dumps(output_data, indent=2, sort_keys=True) + "\n")
    ModelRegistry.invalidate(resources_dir)
    return len(final_models)

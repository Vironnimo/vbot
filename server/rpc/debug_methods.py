"""Debug-mode RPC method handlers.

Provides handlers for ``debug.status``, ``debug.trace_list``,
``debug.trace_get``, ``debug.trace_clear``, and ``debug.model_probe``.

Access gating:
  - ``debug.status`` — always available.
  - ``debug.trace_*`` (except ``trace_clear``) and ``debug.model_probe`` —
    reject when ``debug.enabled`` is ``false``.
  - ``debug.trace_clear`` — always allowed.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx

from core.debug import (
    DebugTraceStore,
    InvalidTraceIdError,
    SpeechDebugDisabledError,
    SpeechDebugStore,
)
from core.debug.redaction import redact_headers, redact_url
from core.models.discovery import build_discovery_request
from core.providers.http import transport_error_cause, transport_error_detail
from core.utils.tls import shared_ssl_context
from core.utils.workers import BoundedWorkerPool
from server.events import RESOURCE_KIND_DEBUG_TRACES
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_DOMAIN, RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.event_bridge import publish_resource_changed
from server.rpc.provider_access import (
    _connection_models_endpoint,
    _provider_connection,
)
from server.rpc.validation import _reject_unsupported, _required_string, rpc_request_fields

JsonObject = dict[str, Any]
_logger = logging.getLogger("vbot.server.rpc.debug_methods")
_DEBUG_WORKERS = BoundedWorkerPool(name="debug-rpc", max_workers=2)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


async def _ensure_debug_enabled(runtime: Any) -> None:
    """Raise :exc:`RpcError` when ``debug.enabled`` is ``false``."""
    debug_settings = await _DEBUG_WORKERS.run(runtime.storage.load_debug_settings)
    if not debug_settings.get("enabled", False):
        raise RpcError(RPC_ERROR_DOMAIN, "debug mode is not enabled")


def _make_debug_store(runtime: Any) -> DebugTraceStore:
    """Create a :class:`DebugTraceStore` from current runtime settings."""
    return DebugTraceStore(
        runtime.storage.data_dir,
        trace_limit=lambda: runtime.storage.load_debug_settings().get("trace_limit", 50),
    )


def _make_speech_store(runtime: Any) -> SpeechDebugStore:
    """Read the same server-owned diagnostic store that SpeechService writes."""
    return SpeechDebugStore(runtime.storage.data_dir, runtime.storage.load_debug_settings)


async def _debug_speech_list(state: Any, params: JsonObject) -> JsonObject:
    if params:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "debug.speech_list does not accept params")
    try:
        listing = await _make_speech_store(state.runtime).list_async()
        return {
            "recordings": [
                {**record, "audio_url": f"/api/debug/speech/{record['recording_id']}/audio"}
                for record in listing.recordings
            ],
            "unreadable_count": listing.unreadable_count,
        }
    except SpeechDebugDisabledError as exc:
        raise RpcError(RPC_ERROR_DOMAIN, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _debug_speech_clear(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("debug.speech_clear"), "debug.speech_clear")
    try:
        await _make_speech_store(state.runtime).clear_async()
        publish_resource_changed(state, RESOURCE_KIND_DEBUG_TRACES)
        return {"cleared": True}
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _save_model_probe_trace(
    runtime: Any,
    trace_id: str,
    url: str,
    headers: dict[str, str],
    status_code: int,
    response_headers: dict[str, str],
    raw_body: str,
    duration_ms: int,
    provider_id: str,
) -> bool:
    """Persist a model-probe trace via :class:`DebugTraceStore`.

    Trace persistence failures are logged but never raised — the caller
    still returns the probe result to the client.
    """
    try:
        store = _make_debug_store(runtime)
        await store.save_trace_async(
            trace_id,
            {
                "trace_id": trace_id,
                "type": "model_probe",
                "timestamp": datetime.now(UTC).isoformat(),
                "duration_ms": duration_ms,
                "provider_id": provider_id,
                "model_id": "",
                "request": {
                    "method": "GET",
                    "url": redact_url(url),
                    "headers": redact_headers(headers),
                    "body": None,
                },
                "response": {
                    "status_code": status_code,
                    "headers": redact_headers(response_headers),
                    "body": raw_body,
                },
            },
        )
    except Exception:
        _logger.warning("Failed to persist model probe trace", exc_info=True)
        return False
    return True


def _build_model_preview(raw_body: str, status_code: int, adapter: str) -> JsonObject:
    """Extract a lightweight model preview from a raw JSON response.

    Returns a dict with ``model_count`` and a ``models`` list of the
    first 10 models (``id`` and ``name`` only). An unsuccessful HTTP response
    or a body without a readable catalog returns an ``error`` key.
    """
    if status_code != 200:
        return {"error": f"HTTP {status_code}", "models": []}
    try:
        payload = json.loads(raw_body)
    except ValueError, RecursionError:
        return {"error": "response is not valid JSON", "models": []}

    models = _extract_model_list(payload)
    if models is None:
        return {"error": "response contains no Model list", "models": []}

    preview: list[dict[str, str]] = []
    max_preview = 10
    for raw_model in models:
        if len(preview) == max_preview:
            break
        if adapter in {"ollama", "ollama_cloud"}:
            from core.providers.ollama import catalog_model_id

            if isinstance(raw_model, dict) and (tag := catalog_model_id(raw_model)):
                preview.append({"id": tag, "name": tag})
        elif isinstance(raw_model, dict):
            model_id = raw_model.get("id", "")
            model_name = raw_model.get("name", "")
            if adapter == "google" and isinstance(model_name, str) and model_name:
                from core.providers.google import catalog_identity

                model_id, model_name = catalog_identity(raw_model)
            preview.append(
                {
                    "id": str(model_id),
                    "name": str(model_name) if model_name else str(model_id),
                }
            )
        else:
            preview.append({"id": str(raw_model), "name": str(raw_model)})

    return {"model_count": len(models), "models": preview}


def _extract_model_list(payload: Any) -> list[Any] | None:
    """Extract the model array from a provider models-endpoint response.

    Handles common response shapes (top-level ``data`` list, ``models``
    list, or bare top-level list).
    """
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return None
    if "data" in payload and isinstance(payload["data"], list):
        return payload["data"]
    if "models" in payload and isinstance(payload["models"], list):
        return payload["models"]
    return None


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


async def _debug_status(state: Any, params: JsonObject) -> JsonObject:
    """Return current debug-mode state.

    Always available — does not gate on ``debug.enabled`` so the
    frontend can discover the current state.
    """
    _reject_unsupported(params, rpc_request_fields("debug.status"), "debug.status")
    try:
        runtime = state.runtime
        debug_settings = await _DEBUG_WORKERS.run(runtime.storage.load_debug_settings)
        enabled = debug_settings.get("enabled", False)
        trace_limit = debug_settings.get("trace_limit", 50)
        store = _make_debug_store(runtime)
        trace_count = await store.count_traces_async()
        return {
            "enabled": enabled,
            "trace_limit": trace_limit,
            "trace_count": trace_count,
            "data_directory": str(store.get_data_dir()),
        }
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _debug_trace_list(state: Any, params: JsonObject) -> JsonObject:
    """Return metadata for all stored debug traces (newest first).

    Requires ``debug.enabled`` to be ``true``.
    """
    _reject_unsupported(params, rpc_request_fields("debug.trace_list"), "debug.trace_list")
    try:
        runtime = state.runtime
        await _ensure_debug_enabled(runtime)
        store = _make_debug_store(runtime)
        traces = await store.get_traces_async()
        return {"traces": traces}
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _debug_trace_get(state: Any, params: JsonObject) -> JsonObject:
    """Return the full sanitized trace for *trace_id*.

    Requires ``debug.enabled`` to be ``true``.
    """
    trace_id = _required_string(params, "trace_id")
    _reject_unsupported(params, rpc_request_fields("debug.trace_get"), "debug.trace_get")
    try:
        runtime = state.runtime
        await _ensure_debug_enabled(runtime)
        store = _make_debug_store(runtime)
        trace = await store.get_trace_async(trace_id)
        return {"trace": trace}
    except InvalidTraceIdError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except FileNotFoundError as exc:
        raise RpcError(RPC_ERROR_DOMAIN, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _debug_trace_clear(state: Any, params: JsonObject) -> JsonObject:
    """Delete all debug trace files and the metadata index.

    **Always allowed** — does not gate on ``debug.enabled``.
    """
    _reject_unsupported(params, rpc_request_fields("debug.trace_clear"), "debug.trace_clear")
    try:
        runtime = state.runtime
        store = _make_debug_store(runtime)
        await store.clear_all_async()
        publish_resource_changed(state, RESOURCE_KIND_DEBUG_TRACES)
        return {"cleared": True}
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _debug_model_probe(state: Any, params: JsonObject) -> JsonObject:
    """Fetch a Connection's catalog endpoint and return raw + normalized preview.

    Requires ``debug.enabled`` to be ``true``.  Sends the primary catalog
    request exactly as Model discovery would (effective Connection endpoint,
    Adapter discovery parameters/headers, discovery credential) but does
    **not** write ``resources/models/*.json`` or reload the model registry.

    Stores the probe result as a ``model_probe`` type trace.
    """
    provider_id = _required_string(params, "provider_id")
    connection_id = _required_string(params, "connection_id")
    _reject_unsupported(params, rpc_request_fields("debug.model_probe"), "debug.model_probe")

    runtime = state.runtime
    await _ensure_debug_enabled(runtime)

    try:
        provider = runtime.providers.get(provider_id)
    except KeyError as exc:
        raise RpcError(RPC_ERROR_DOMAIN, f"unknown provider: {provider_id}") from exc

    try:
        connection = _provider_connection(runtime, provider_id, connection_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    if not _connection_models_endpoint(connection, provider):
        raise RpcError(
            RPC_ERROR_DOMAIN,
            f"provider connection '{connection_id}' does not support model probing",
        )

    try:
        async with runtime.provider_discovery_credential(
            provider_id, connection_id, connection
        ) as (
            discovery_connection,
            credential,
        ):
            discovery_request = await build_discovery_request(provider, discovery_connection)
            credential_value = credential if isinstance(credential, str) else await credential()
            headers = discovery_request.headers(credential_value)
    except ValueError as exc:
        raise RpcError(RPC_ERROR_DOMAIN, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    url = discovery_request.url

    trace_id = uuid4().hex
    start_time = time.monotonic()

    try:
        async with httpx.AsyncClient(timeout=60.0, verify=shared_ssl_context()) as client:
            response = await client.get(url, headers=headers)
            duration_ms = int((time.monotonic() - start_time) * 1000)
            status_code = response.status_code
            raw_body = await _DEBUG_WORKERS.run(lambda: response.text)
    except httpx.HTTPError as exc:
        detail = transport_error_detail(exc)
        raise RpcError(
            RPC_ERROR_DOMAIN,
            f"failed to fetch models endpoint for provider '{provider_id}': {detail}",
        ) from transport_error_cause(exc)

    saved = await _save_model_probe_trace(
        runtime,
        trace_id,
        url,
        headers,
        status_code,
        dict(response.headers),
        raw_body,
        duration_ms,
        provider_id,
    )
    if saved:
        publish_resource_changed(state, RESOURCE_KIND_DEBUG_TRACES)

    model_preview = await _DEBUG_WORKERS.run(
        _build_model_preview, raw_body, status_code, provider.adapter
    )

    return {
        "trace_id": trace_id if saved else None,
        "status_code": status_code,
        "duration_ms": duration_ms,
        "raw_response": raw_body,
        "model_preview": model_preview,
    }


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return debug-mode RPC method handlers."""
    return {
        "debug.status": _debug_status,
        "debug.trace_list": _debug_trace_list,
        "debug.trace_get": _debug_trace_get,
        "debug.trace_clear": _debug_trace_clear,
        "debug.model_probe": _debug_model_probe,
        "debug.speech_list": _debug_speech_list,
        "debug.speech_clear": _debug_speech_clear,
    }

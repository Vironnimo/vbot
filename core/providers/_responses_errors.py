"""Classify Responses errors from SSE and WebSocket frames."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, tzinfo
from typing import Any

import httpx

from core.providers._responses_values import _is_integer, _non_empty_string_or_none
from core.providers.errors import (
    ProviderError,
    RejectionClassifier,
    classify_in_band_error_type,
    exhausted_quota_code,
    in_band_error_text,
    usage_limit_error,
)
from core.providers.http import HttpErrorStatusHandler, classify_http_status
from core.utils.http_status import parse_rate_limit_retry_after, parse_retry_after


def _responses_error_message(event_data: Mapping[str, Any]) -> str:
    payload = _responses_error_payload(event_data)
    error = payload.get("error")
    if isinstance(error, Mapping):
        message = error.get("message")
        if isinstance(message, str) and message:
            return message
    message = payload.get("message")
    if isinstance(message, str) and message:
        return message
    return "Responses request failed"


def classify_responses_error(
    event_data: Mapping[str, Any],
    *,
    on_error_status: HttpErrorStatusHandler | None = None,
    classify_rejection: RejectionClassifier | None = None,
    lenient_unknown: bool = False,
    rejected_requests_fatal: bool = False,
    display_timezone: tzinfo = UTC,
) -> ProviderError:
    """Map exact Responses error facts into vBot's shared recovery taxonomy.

    A WebSocket error frame carries the HTTP ``status`` and ``headers`` its
    request would have received; the status classifies like a numeric code and
    the headers report the wait like HTTP response headers. A reached usage
    limit classifies by its reported reset (:func:`usage_limit_error`); an
    exhausted quota stays fatal whatever its status. The raised message embeds
    the error facts as trailing JSON, so code and status survive into persisted
    Run failures.
    """

    payload = _responses_error_payload(event_data)
    error = payload.get("error")
    error_mapping = error if isinstance(error, Mapping) else {}
    facts = _responses_error_facts(payload, error_mapping)
    # A gateway may put the HTTP status outside the failed response object.
    statuses = {
        status
        for source in (event_data, payload)
        for status in (source.get("status"), source.get("status_code"))
        if isinstance(status, int) and 400 <= status <= 599
    }
    if len(statuses) > 1:
        facts["conflicting_status_codes"] = sorted(statuses)
        return ProviderError(
            in_band_error_text(_responses_error_message(event_data), facts), retryable=False
        )
    status = next(iter(statuses), None)
    if status is not None and status not in (facts.get("status"), facts.get("status_code")):
        facts["status_code"] = status
    detail = in_band_error_text(None, facts)
    if status is not None and on_error_status is not None:
        headers = _frame_headers(event_data.get("headers"))
        headers.update(_frame_headers(error_mapping.get("headers")))
        on_error_status(status, detail, httpx.Headers(headers, encoding="utf-8"))
    if status == 413:
        # A gateway can deliver the request-size rejection after the upgrade.
        classify_http_status(status, idempotent=False, detail=detail)
    reported_wait = _reported_wait(event_data, error_mapping, status)
    usage_limit = usage_limit_error(
        error_mapping,
        detail,
        reported_wait=reported_wait,
        display_timezone=display_timezone,
    )
    if usage_limit is not None:
        if status is not None:
            usage_limit.status_code = status
        return usage_limit
    error_type = _first_non_empty_string(
        payload.get("error_type"),
        error_mapping.get("error_type"),
        _metadata_error_type(error_mapping),
        _metadata_error_type(payload),
    )
    code: Any = error_mapping.get("code")
    if code is None:
        code = payload.get("code")
    classifier = (
        exhausted_quota_code(error_mapping)
        or error_type
        or (_non_empty_string_or_none(code) if isinstance(code, str) else None)
    )
    numeric_code = code if _is_integer(code) else status
    availability = error_mapping.get("availability", payload.get("availability"))
    rejected_request = (
        rejected_requests_fatal
        and status is not None
        and 400 <= status < 500
        and status not in _WAIT_CLIENT_STATUSES
    )
    classified = classify_in_band_error_type(
        in_band_error_text(_responses_error_message(event_data), facts),
        classifier=classifier,
        numeric_code=numeric_code,
        availability=availability if isinstance(availability, Mapping) else None,
        lenient_unknown=lenient_unknown and not rejected_request,
        classify_rejection=classify_rejection,
    )
    if classified.retryable and classified.retry_after is None:
        classified.retry_after = reported_wait
    if status is not None:
        classified.status_code = status
    return classified


def _reported_wait(
    event_data: Mapping[str, Any], error_mapping: Mapping[str, Any], status: int | None
) -> float | None:
    """The wait an error frame's headers report, read like HTTP response headers.

    OpenAI's Codex client reads ``error.headers`` before the frame's top-level
    ``headers`` (``codex-api/src/endpoint/responses_websocket.rs``, read
    2026-10-19).
    """

    for container in (error_mapping, event_data):
        headers = _frame_headers(container.get("headers"))
        if not headers:
            continue
        wait = (
            parse_rate_limit_retry_after(headers) if status == 429 else parse_retry_after(headers)
        )
        if wait is not None:
            return wait
    return None


def _frame_headers(raw: Any) -> dict[str, str]:
    """Lowercase-keyed header strings from a frame's JSON ``headers`` object."""

    if not isinstance(raw, Mapping):
        return {}
    headers: dict[str, str] = {}
    for name, value in raw.items():
        if not isinstance(name, str):
            continue
        if isinstance(value, bool):
            headers[name.lower()] = "true" if value else "false"
        elif isinstance(value, (str, int, float)):
            headers[name.lower()] = str(value)
    return headers


# Client-error statuses that ask the caller to wait rather than reject the request.
_WAIT_CLIENT_STATUSES = frozenset({408, 429})

# Envelope fields that describe the error itself. A failed response's
# instructions, output and Usage, or a WebSocket frame's headers (top-level or
# under ``error``), stay out of the persisted error text.
_ERROR_FACT_FIELDS = (
    "type",
    "status",
    "status_code",
    "code",
    "message",
    "param",
    "error_type",
    "metadata",
    "availability",
)


def _responses_error_facts(
    payload: Mapping[str, Any], error_mapping: Mapping[str, Any]
) -> dict[str, Any]:
    facts = {name: payload[name] for name in _ERROR_FACT_FIELDS if name in payload}
    if error_mapping:
        facts["error"] = {name: value for name, value in error_mapping.items() if name != "headers"}
    return facts


def _metadata_error_type(container: Mapping[str, Any]) -> Any:
    metadata = container.get("metadata")
    return metadata.get("error_type") if isinstance(metadata, Mapping) else None


def _first_non_empty_string(*values: Any) -> str | None:
    for value in values:
        text = _non_empty_string_or_none(value)
        if text is not None:
            return text
    return None


def _responses_error_payload(event_data: Mapping[str, Any]) -> Mapping[str, Any]:
    response = event_data.get("response")
    return response if isinstance(response, Mapping) else event_data

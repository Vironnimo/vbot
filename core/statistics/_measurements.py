"""Pure normalization of Statistics usage, timing, envelope and count measurements."""

from __future__ import annotations

import json
import math
from typing import Any

from core.chat.model_resolution import parse_bare_model
from core.statistics.report import JsonObject
from core.tools import is_tool_result_envelope
from core.usage import bounded_usage_count, historical_output_window, request_token_count

UNKNOWN_MODEL_KEY = "unknown"


def _provider_model_key(model: str | None) -> str:
    """Return the bare ``<provider>/<model-id>`` key, ``unknown`` when absent."""
    if not model:
        return UNKNOWN_MODEL_KEY
    return parse_bare_model(model)


def _provider_of(model_key: str) -> str:
    """Return the Provider part of a bare Model key, the key itself without one."""
    return model_key.split("/", 1)[0] if "/" in model_key else model_key


def _parse_envelope(content: Any) -> JsonObject | None:
    """Parse a tool result envelope; return ``None`` when it is not one.

    Only ``ok`` and ``error.code`` are consumed — tool arguments and result data
    never enter the report.
    """
    if not isinstance(content, str):
        return None
    try:
        parsed = json.loads(content)
    except ValueError, TypeError:
        return None
    if not isinstance(parsed, dict) or not is_tool_result_envelope(parsed):
        return None
    return parsed


def _duration_ms(timing: JsonObject | None) -> int | None:
    if not isinstance(timing, dict):
        return None
    return bounded_usage_count(timing.get("duration_ms"))


def _timing_field(timing: JsonObject | None, key: str) -> str | None:
    if not isinstance(timing, dict):
        return None
    value = timing.get(key)
    return value if isinstance(value, str) else None


def _mean(values: list[int]) -> float | None:
    return sum(values) / len(values) if values else None


def _usage_nonnegative_int(usage: JsonObject | None, field_name: str) -> int | None:
    if not isinstance(usage, dict):
        return None
    return bounded_usage_count(usage.get(field_name))


def _speed_facts(
    usage: JsonObject,
    duration_ms: int | None,
    completed_chat: bool,
) -> tuple[int | None, int | None, bool, int | None, int | None, int | None, str | None]:
    """Keep streamed delivery, historical request throughput and native decode windows distinct."""
    if not completed_chat or usage.get("historical_response_incomplete"):
        return None, None, False, None, None, None, None
    speed = usage.get("speed")
    speed = speed if isinstance(speed, dict) else {}
    estimated = False
    basis = speed.get("basis")
    if basis in ("streaming", "effective"):
        tokens = request_token_count(speed.get("tokens"))
        window = bounded_usage_count(speed.get("window_ms"))
        estimated = speed.get("estimated") is True
    else:
        # Old Chat records measured the complete request in the ledger only.
        # Never substitute the last output arrival or a legacy stream window.
        basis = "effective"
        tokens, window = historical_output_window(usage, duration_ms) or (None, None)
    if not tokens or not window:
        tokens = window = None
        estimated = False
    native = speed if speed.get("basis") == "provider" else speed.get("provider")
    native_tokens = request_token_count(native.get("tokens")) if isinstance(native, dict) else None
    native_ms = _usage_nonnegative_int(native, "window_ms")
    if not native_tokens or not native_ms:
        native_tokens = native_ms = None
    return (
        tokens,
        window,
        estimated,
        _usage_nonnegative_int(speed, "first_token_ms"),
        native_tokens,
        native_ms,
        basis if window else None,
    )


def _nearest_rank_percentile(sorted_values: list[int], percentile: float) -> float | None:
    """Nearest-rank percentile of an ascending list (``None`` when empty).

    Rank = ``ceil(p/100 * n)`` (1-indexed), so P50 of ten values is the fifth,
    P90 the ninth, and P95 the tenth — easy to reason about and to test.
    """
    if not sorted_values:
        return None
    return float(sorted_values[_nearest_rank_index(len(sorted_values), percentile)])


def _nearest_rank_index(count: int, percentile: float) -> int:
    """Zero-based position of the nearest-rank percentile among ``count`` values."""
    rank = math.ceil((percentile / 100) * count)
    return min(max(rank - 1, 0), count - 1)

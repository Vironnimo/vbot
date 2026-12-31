"""Normalize measurements of individual Model requests."""

from collections.abc import Collection, Mapping
from typing import Any, overload

from core.models.pricing import TokenPricing, price_usage, provider_cost_evidence

MAX_REQUEST_TOKENS = 1_000_000_000
TOKEN_COUNTERS = (
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "unclassified_tokens",
)


def request_token_count(value: object) -> int | None:
    """A reported token counter for one physical request, including the upper bound."""
    count = bounded_usage_count(value)
    return count if count is not None and count <= MAX_REQUEST_TOKENS else None


def discard_inconsistent_token_subsets(
    usage: dict[str, Any], *, preferred: Collection[str] = ()
) -> None:
    """Keep a physical request's totals and discard details that cannot fit them.

    Missing totals do not invalidate measured subsets. When disjoint cache
    shares only conflict together, preserve a higher-priority source if known.
    """
    # Inline image results can still use the wire's names. An explicit
    # canonical zero takes precedence over a larger fallback.
    inputs = request_token_count(usage.get("input_tokens"))
    if inputs is None:
        inputs = request_token_count(usage.get("prompt_tokens"))
    outputs = request_token_count(usage.get("output_tokens"))
    if outputs is None:
        outputs = request_token_count(usage.get("completion_tokens"))
    for subset, limit in (
        ("cache_read_tokens", inputs),
        ("cache_write_tokens", inputs),
        ("reasoning_tokens", outputs),
    ):
        count = request_token_count(usage.get(subset))
        if count is not None and limit is not None and count > limit:
            del usage[subset]
    read = request_token_count(usage.get("cache_read_tokens"))
    write = request_token_count(usage.get("cache_write_tokens"))
    if inputs is not None and read is not None and write is not None and read + write > inputs:
        prefer_read = "cache_read_tokens" in preferred
        prefer_write = "cache_write_tokens" in preferred
        if prefer_write or not prefer_read:
            del usage["cache_read_tokens"]
        if prefer_read or not prefer_write:
            del usage["cache_write_tokens"]


def set_request_token_sum(target: dict[str, Any], field: str, parts: list[int]) -> None:
    """Record validated measurements or subtotals, keeping evidence only above the bound."""
    if not parts or any(request_token_count(part) is None for part in parts):
        raise ValueError("Expected measured token counts from individual requests")
    total = sum(parts)
    target[field] = total
    evidence = dict(target.get("request_token_parts") or {})
    if total > MAX_REQUEST_TOKENS:
        evidence[field] = list(parts)
    else:
        evidence.pop(field, None)
    if evidence:
        target["request_token_parts"] = evidence
    else:
        target.pop("request_token_parts", None)


def _oversized(value: object) -> bool:
    return isinstance(value, int | float) and value > MAX_REQUEST_TOKENS


def _proven_sum(value: object, parts: Any) -> bool:
    return (
        bounded_usage_count(value) is not None
        and isinstance(parts, list)
        and all(request_token_count(part) is not None for part in parts)
        and sum(parts) == value
    )


def _clean_anchor(anchor: Any, input_field: str, output_field: str) -> Any:
    if isinstance(anchor, Mapping):
        if _oversized(anchor.get(input_field)):
            return None
        if _oversized(anchor.get(output_field)):
            return {name: value for name, value in anchor.items() if name != output_field}
    return anchor


def _normalize_fields(usage: Mapping[str, Any], *, physical: bool = False) -> Mapping[str, Any]:
    evidence = usage.get("request_token_parts")
    parts = evidence if isinstance(evidence, Mapping) else {}
    verified = {}
    removed = []
    for name in TOKEN_COUNTERS:
        value = usage.get(name)
        if _oversized(value):
            if not physical and _proven_sum(value, parts.get(name)):
                verified[name] = parts[name]
            else:
                removed.append(name)
    speed = usage.get("speed")
    bad_speed = isinstance(speed, Mapping) and _oversized(speed.get("tokens"))
    context = usage.get("context_usage")
    clean_context = _clean_anchor(context, "provider_input_tokens", "provider_output_tokens")
    estimation = usage.get("context_estimation")
    anchor = estimation.get("anchor") if isinstance(estimation, Mapping) else None
    clean_anchor = _clean_anchor(anchor, "input_tokens", "output_tokens")
    if not (
        removed or bad_speed or clean_context is not context or clean_anchor is not anchor
    ) and (evidence is None or verified == evidence):
        return usage
    result = dict(usage)
    for name in removed:
        del result[name]
        result.pop(name + "_estimated", None)
    if verified:
        result["request_token_parts"] = verified
    else:
        result.pop("request_token_parts", None)
    if bad_speed and isinstance(speed, Mapping):
        result["speed"] = {
            key: value
            for key, value in speed.items()
            if key not in {"tokens", "output_tokens_per_second"}
        }
    if clean_context is not context:
        if clean_context is None:
            result.pop("context_usage")
        else:
            result["context_usage"] = clean_context
    if clean_anchor is not anchor and isinstance(estimation, Mapping):
        result["context_estimation"] = dict(estimation)
        if clean_anchor is None:
            result["context_estimation"].pop("anchor")
        else:
            result["context_estimation"]["anchor"] = clean_anchor
    if removed:
        if not (result.get("input_tokens_estimated") or result.get("output_tokens_estimated")):
            result.pop("estimated", None)
        cost = result.get("cost")
        if isinstance(cost, Mapping) and cost.get("source") in ("catalog", "unknown"):
            pricing = TokenPricing.from_dict(cost.get("pricing"))
            if cost.get("source") == "catalog" or (pricing and not provider_cost_evidence(cost)):
                corrected = price_usage(result, pricing)
                saved = {**cost, **corrected}
                if corrected["source"] != "unknown":
                    saved.pop("reason", None)
                if corrected["source"] != "catalog":
                    saved.pop("estimated_tokens", None)
                if corrected["source"] == "provider":
                    saved.pop("pricing", None)
                result["cost"] = saved
    return result


@overload
def normalize_request_usage(usage: dict[str, Any]) -> dict[str, Any]: ...


@overload
def normalize_request_usage(usage: Mapping[str, Any]) -> Mapping[str, Any]: ...


def normalize_request_usage(usage: Mapping[str, Any]) -> Mapping[str, Any]:
    """Drop oversized measurements and dependent estimates, preserving independent evidence."""
    result = _normalize_fields(usage)
    final = usage.get("last_request_usage")
    if (
        isinstance(final, Mapping)
        and (clean := _normalize_fields(final, physical=True)) is not final
    ):
        result = {**result, "last_request_usage": clean}
    return result


def bounded_usage_count(value: object) -> int | None:
    """Return a nonnegative whole counter representable in SQLite."""
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**63:
        return value
    return None


def historical_output_window(
    usage: Mapping[str, Any],
    duration_ms: int | None,
) -> tuple[int, int] | None:
    """Recover a completed Chat request's effective window from retained Session evidence."""
    speed = usage.get("speed")
    if usage.get("historical_response_incomplete") or (
        isinstance(speed, Mapping) and speed.get("basis") in ("effective", "streaming")
    ):
        return None
    tokens = request_token_count(usage.get("historical_request_output_tokens"))
    window = bounded_usage_count(duration_ms)
    if (
        tokens
        and window
        and tokens == request_token_count(usage.get("output_tokens"))
        and not usage.get("output_tokens_estimated")
    ):
        return tokens, window
    return None


def last_request_usage(usage: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """Use the final attempt when reported, including when its Usage is unknown.

    Legacy and ordinary requests have no separate attempt snapshot and use their
    top-level Usage. A malformed explicit snapshot is treated as unknown.
    """
    if usage is None:
        return {}
    if "last_request_usage" not in usage:
        return _normalize_fields(usage)
    final = usage["last_request_usage"]
    return _normalize_fields(final, physical=True) if isinstance(final, Mapping) else {}

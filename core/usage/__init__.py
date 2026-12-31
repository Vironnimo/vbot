"""Durable accounting for Model requests, independent of Session retention."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from core.usage._request_usage import (
    MAX_REQUEST_TOKENS,
    bounded_usage_count,
    discard_inconsistent_token_subsets,
    historical_output_window,
    last_request_usage,
    normalize_request_usage,
    request_token_count,
    set_request_token_sum,
)

if TYPE_CHECKING:
    from core.usage._cache_retention import CacheProbe
    from core.usage._chat_origin import (
        OWN_CHAT_ORIGINS,
        ChatOrigin,
        RetainedUsageAttribution,
        classify_chat_origin,
    )
    from core.usage.usage import UsagePage, UsageRecord, UsageRecorder, usage_database_spec


def __getattr__(name: str) -> Any:
    """Request normalization also serves Providers while their accounting owner loads."""
    if name in {"UsagePage", "UsageRecord", "UsageRecorder", "usage_database_spec"}:
        module = "core.usage.usage"
    elif name == "CacheProbe":
        module = "core.usage._cache_retention"
    elif name in {
        "OWN_CHAT_ORIGINS",
        "ChatOrigin",
        "RetainedUsageAttribution",
        "classify_chat_origin",
    }:
        module = "core.usage._chat_origin"
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


__all__ = [
    "CacheProbe",
    "UsagePage",
    "UsageRecord",
    "UsageRecorder",
    "ChatOrigin",
    "RetainedUsageAttribution",
    "OWN_CHAT_ORIGINS",
    "MAX_REQUEST_TOKENS",
    "discard_inconsistent_token_subsets",
    "normalize_request_usage",
    "request_token_count",
    "set_request_token_sum",
    "bounded_usage_count",
    "classify_chat_origin",
    "historical_output_window",
    "last_request_usage",
    "usage_database_spec",
]

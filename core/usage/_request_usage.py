"""Normalize measurements of individual Model requests."""

from collections.abc import Mapping
from typing import Any


def bounded_usage_count(value: object) -> int | None:
    """Return a nonnegative whole counter representable in SQLite."""
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**63:
        return value
    return None


def last_request_usage(usage: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """Use the final attempt when reported, including when its Usage is unknown.

    Legacy and ordinary requests have no separate attempt snapshot and use their
    top-level Usage. A malformed explicit snapshot is treated as unknown.
    """
    if usage is None:
        return {}
    if "last_request_usage" not in usage:
        return usage
    final = usage["last_request_usage"]
    return final if isinstance(final, Mapping) else {}

"""OpenCode Console billing extension shared by its native inference wires."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from core.models.pricing import billing_details, nonnegative_amount
from core.usage import request_token_count


def opencode_usage(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Read the namespaced extension; a bare cost has provider-specific semantics."""
    extension = raw.get("opencode")
    if not isinstance(extension, Mapping) or isinstance(raw.get("cost"), Mapping):
        return {}
    amount = nonnegative_amount(raw.get("cost"))
    details = billing_details(
        {
            "billing_source": extension.get("billing_source"),
            "list_cost_usd": extension.get("list_cost"),
            "allowance_usd": extension.get("allowance"),
            "estimated": extension.get("estimated"),
        }
    )
    if amount is None:
        return {"cost": {"amount_usd": None, "source": "unknown", **details}} if details else {}
    return {
        "reported_cost_usd": amount,
        "cost": {"amount_usd": amount, "source": "provider", **details},
    }


def merge_opencode_usage(previous: Any, current: Any) -> dict[str, Any]:
    """Keep measured cumulative Console counters across Messages snapshots."""
    merged: dict[str, Any] = {}
    tokens: dict[str, int] = {}
    for snapshot in (previous, current):
        if not isinstance(snapshot, Mapping):
            continue
        merged.update({key: value for key, value in snapshot.items() if value is not None})
        values = snapshot.get("tokens")
        if isinstance(values, Mapping):
            for key in (
                "input",
                "output",
                "reasoning",
                "cache_read",
                "cache_write_5m",
                "cache_write_1h",
            ):
                if (count := request_token_count(values.get(key))) is not None:
                    tokens[key] = count
    if tokens:
        merged["tokens"] = tokens
    return merged


def apply_opencode_tokens(
    normalized: dict[str, Any],
    raw: Mapping[str, Any],
    *,
    prompt_style: Literal["chat", "messages", "inclusive"] = "inclusive",
) -> None:
    """Supplement native measurements from Console's billed token breakdown.

    https://opencode.ai/docs/console/api/inference/#cost
    Output includes reasoning. Input excludes reads and both write lifetimes.
    Never add billed counts to an already complete native total.
    """
    extension = raw.get("opencode")
    tokens = extension.get("tokens") if isinstance(extension, Mapping) else None
    if not isinstance(tokens, Mapping):
        return

    output = request_token_count(tokens.get("output"))
    reasoning = request_token_count(tokens.get("reasoning"))
    if output is not None and normalized.get("reasoning_tokens", 0) <= output:
        normalized.setdefault("output_tokens", output)
    if (
        reasoning is not None
        and (output is None or output == normalized.get("output_tokens"))
        and reasoning <= normalized.get("output_tokens", reasoning)
    ):
        normalized.setdefault("reasoning_tokens", reasoning)

    uncached = request_token_count(tokens.get("input"))
    read = request_token_count(tokens.get("cache_read"))
    short = request_token_count(tokens.get("cache_write_5m"))
    long = request_token_count(tokens.get("cache_write_1h"))
    # One lifetime alone establishes a lower bound, never a complete write count.
    minimum_write = (short or 0) + (long or 0)
    write = request_token_count(minimum_write) if short is not None and long is not None else None
    # Individually valid Messages counters can still add up past the bound.
    prompt = request_token_count(normalized.get("input_tokens"))
    native_read = normalized.get("cache_read_tokens")
    native_write = normalized.get("cache_write_tokens")
    if native_read is not None and read is not None and native_read != read:
        return
    if native_write is not None and (
        native_write < minimum_write or (write is not None and native_write != write)
    ):
        return
    read = native_read if native_read is not None else read
    write = native_write if native_write is not None else write
    if uncached is not None and read is not None and write is not None:
        total = request_token_count(uncached + read + write)
        # Messages adds only the cache counters present on its own wire. In
        # Console's Chat example prompt_tokens is the uncached count itself
        # and both cache fields are absent. Other native totals are inclusive.
        if prompt is not None and prompt != total:
            messages = prompt_style == "messages" and raw.get("input_tokens") == uncached
            chat = (
                prompt_style == "chat"
                and prompt == uncached
                and native_read is None
                and native_write is None
            )
            if total is None or not (messages or chat):
                return
        if total is not None:
            normalized["input_tokens"] = total
    elif prompt is not None:
        # A partial breakdown cannot repair Messages' cache-exclusive prompt.
        known = (uncached or 0) + (read or 0) + (write if write is not None else minimum_write)
        if prompt_style == "messages" or known > prompt:
            return
    if read is not None:
        normalized.setdefault("cache_read_tokens", read)
    if write is not None:
        normalized.setdefault("cache_write_tokens", write)

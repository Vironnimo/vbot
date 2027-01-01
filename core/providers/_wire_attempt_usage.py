"""Combine Usage across repaired requests without merging the last attempt's Context."""

from __future__ import annotations

from typing import Any

from core.models.pricing import billing_details, nonnegative_amount
from core.usage import request_token_count, set_request_token_sum


def reports_generation(usage: dict[str, Any] | None) -> bool:
    """A measured output or Reasoning count rules out replay even without text."""
    return bool(usage and (usage.get("output_tokens") or usage.get("reasoning_tokens")))


class FailureUsageDelta(dict[str, Any]):
    """Usage immediately followed by an in-band error, before learning decides to retry."""


class RepairedResponse(dict[str, Any]):
    """Keep earlier Usage off the wire until the buffered response is normalized."""

    failed_usage: list[dict[str, Any]]


def buffered_usage(
    failed: list[dict[str, Any]], latest: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Combine measured attempts while keeping the final Context measurement separate."""
    if not failed:
        return latest
    total = _failed_attempt_usage([*failed, latest or {}]) or {}
    total.pop("type", None)
    result = {**(latest or {}), **total, "last_request_usage": latest or {}}
    if "reported_cost_usd" not in total:
        # An explicitly unknown aggregate must not inherit the last charge.
        result.pop("reported_cost_usd", None)
    return result


_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)
_USAGE_TOTAL_FIELDS = (*_TOKEN_FIELDS, "reported_cost_usd")


def _failed_attempt_usage(deltas: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Sum reported counters for rejected attempts, leaving absent measurements unknown."""
    total: dict[str, Any] = {"type": "usage"}
    for key in _TOKEN_FIELDS:
        parts = [
            part for delta in deltas if (part := request_token_count(delta.get(key))) is not None
        ]
        if parts:
            set_request_token_sum(total, key, parts)
    charges = [
        charge
        for delta in deltas
        if (charge := nonnegative_amount(delta.get("reported_cost_usd"))) is not None
    ]
    if charges:
        total["reported_cost_usd"] = sum(charges)
    _add_attempt_cost(total, deltas)
    return total if len(total) > 1 else None


def _add_attempt_cost(result: dict[str, Any], attempts: list[dict[str, Any]]) -> None:
    """Add per-request billing measures once; never add a list price to a charge."""
    details = [billing_details(attempt.get("cost")) for attempt in attempts]
    if not any(details):
        return
    if any((attempt.get("cost") or {}).get("source") == "unknown" for attempt in attempts):
        # The combined charge is unknown when an attempt explicitly has no price.
        result.pop("reported_cost_usd", None)
    amount = result.get("reported_cost_usd")
    cost = {"amount_usd": amount, "source": "provider" if amount is not None else "unknown"}
    for name in ("list_cost_usd", "allowance_usd"):
        amounts = [item[name] for item in details if name in item]
        if amounts:
            cost[name] = sum(amounts)
    sources = {item["billing_source"] for item in details if "billing_source" in item}
    if sources:
        cost["billing_source"] = sources.pop() if len(sources) == 1 else "mixed"
    if any(item.get("estimated") for item in details):
        cost["estimated"] = True
    result["cost"] = cost


def _include_failed_attempt_usage(
    delta: dict[str, Any], failed_attempts: list[dict[str, Any]], *, repaired: bool
) -> dict[str, Any]:
    """Add earlier attempts to this attempt's cumulative snapshots, never to speed."""
    if not repaired or delta.get("type") != "usage":
        return delta
    result = dict(delta)
    last = {key: delta[key] for key in (*_USAGE_TOTAL_FIELDS, "cost") if key in delta}
    if last:
        result["last_request_usage"] = last
    if not failed_attempts:
        return result
    total = _failed_attempt_usage([*failed_attempts, delta]) or {}
    for key in _USAGE_TOTAL_FIELDS:
        if key in delta and key in total:
            result[key] = total[key]
    parts = {
        key: counts for key, counts in total.get("request_token_parts", {}).items() if key in delta
    }
    if parts:
        result["request_token_parts"] = parts
    if ("cost" in delta or "reported_cost_usd" in delta) and (cost := total.get("cost")):
        result["cost"] = cost
        if "reported_cost_usd" not in total:
            result.pop("reported_cost_usd", None)
    return result

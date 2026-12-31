"""Record counters and billing evidence from new reports and retained Usage."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

from core.database import DatabaseError
from core.models.pricing import (
    TokenPricing,
    billing_details,
    nonnegative_amount,
    price_usage,
    project_cost,
    provider_cost_evidence,
)
from core.usage._request_usage import (
    TOKEN_COUNTERS,
    bounded_usage_count,
    request_token_count,
)

_FLAGS = ("input_tokens_estimated", "output_tokens_estimated", "estimated")


def _stored_usage(raw: str) -> dict[str, Any]:
    """Read one call without treating unrecognized accounting evidence as an empty report."""
    try:
        usage = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise DatabaseError("Stored Model Usage cannot be decoded") from error
    if not isinstance(usage, dict):
        raise DatabaseError("Stored Model Usage must be an object")
    return usage


def _encoded_usage(usage: dict[str, Any]) -> str:
    """Keep retained fields intact or fail the write as an accounting error."""
    try:
        encoded = json.dumps(usage, ensure_ascii=False, allow_nan=False)
        if not encoded.isascii():
            # Escaped lone surrogates decode as strings but cannot bind to SQLite.
            encoded.encode("utf-8")
        return encoded
    except (ValueError, RecursionError) as error:
        raise DatabaseError("Model Usage cannot be encoded for storage") from error


def _cost_snapshot(value: Any) -> dict[str, Any] | None:
    """Keep validated catalog rates even while counters cannot support an amount."""
    cost = project_cost(value)
    if (
        cost is not None
        and cost["source"] == "unknown"
        and isinstance(value, Mapping)
        and (pricing := TokenPricing.from_dict(value.get("pricing")))
    ):
        cost["pricing"] = pricing.to_dict()
    return cost


def _keep_billing_evidence(usage: dict[str, Any], previous_cost: Any) -> None:
    """Fill absent fields only from evidence for the same amount and payer."""
    cost = usage.get("cost")
    if not isinstance(cost, dict) or not isinstance(previous_cost, Mapping):
        return
    if (
        cost["source"] != previous_cost["source"]
        or cost["amount_usd"] != previous_cost["amount_usd"]
    ):
        return
    payer = cost.get("billing_source")
    previous_payer = previous_cost.get("billing_source")
    if payer is not None and previous_payer is not None and payer != previous_payer:
        return
    for key, value in billing_details(previous_cost).items():
        if key != "estimated":
            cost.setdefault(key, value)


def _keep_stored_cost_fields(
    usage: dict[str, Any], stored: Any, projected: dict[str, Any] | None
) -> None:
    """Enrich the known cost fields without erasing a newer writer's additions."""
    cost = usage.get("cost")
    if not isinstance(cost, dict) or not isinstance(stored, dict) or projected is None:
        return
    for key, value in stored.items():
        if key not in projected:
            cost.setdefault(key, value)
    # The original rate snapshot may carry additional fields inside rates or tiers.
    if "pricing" in projected and cost.get("pricing") == projected["pricing"]:
        cost["pricing"] = stored["pricing"]


def _has_provider_charge(usage: Mapping[str, Any], cost: Mapping[str, Any] | None) -> bool:
    """Identify a reported charge rather than a Provider's estimated cost."""
    scalar = usage.get("reported_cost_usd")
    if cost is not None and cost.get("source") == "provider":
        if cost.get("billing_source") == "subscription" and cost.get("amount_usd") == 0:
            return scalar is not None
        if cost.get("estimated") is not True:
            return True
        # A Provider can send the same explicitly estimated amount in both fields.
        return scalar is not None and scalar != cost.get("amount_usd")
    return scalar is not None


def _price_with_snapshot(usage: Mapping[str, Any], pricing: TokenPricing) -> dict[str, Any]:
    cost = price_usage(usage, pricing)
    # Unknown amounts can be temporary when cumulative counter fields arrive
    # separately. A future correction still belongs to this call's rates.
    cost.setdefault("pricing", pricing.to_dict())
    return cost


def _small_usage_payload(value: Mapping[str, Any]) -> bool:
    """Keep arbitrary provider evidence on a worker; ordinary responses are bounded."""
    budget = 96
    pending: list[Any] = [value]
    while pending:
        item = pending.pop()
        budget -= 1
        if budget < 0:
            return False
        kind = type(item)
        if kind is dict:
            if len(item) * 2 > budget or any(
                type(key) is not str or len(key) > 1024 for key in item
            ):
                return False
            budget -= len(item)
            pending.extend(item.values())
        elif kind is list or kind is tuple:
            if len(item) > budget:
                return False
            pending.extend(item)
        elif kind is str:
            if len(item) > 4096:
                return False
        elif kind is int:
            if item.bit_length() > 63:
                return False
        elif item is not None and kind is not bool and kind is not float:
            return False
    return True


def _usage_fields(value: Mapping[str, Any] | None) -> dict[str, Any]:
    """Only normalized accounting metadata crosses this persistence boundary."""
    source = value or {}
    result: dict[str, Any] = {
        key: count
        for key in TOKEN_COUNTERS
        if (count := bounded_usage_count(source.get(key))) is not None
    }
    # A missing or malformed counter cannot reclassify a previous measurement.
    # The combined estimate flag is derived after merging the accepted fields.
    for flag in _FLAGS[:2]:
        if flag.removesuffix("_estimated") in result and isinstance(source.get(flag), bool):
            result[flag] = source[flag]
    if source.get("request_token_parts"):
        result["request_token_parts"] = source["request_token_parts"]
    if source.get("incomplete_token_usage") is True:
        result["incomplete_token_usage"] = True
    reported = nonnegative_amount(source.get("reported_cost_usd"))
    if reported is not None:
        result["reported_cost_usd"] = reported
    cost = _cost_snapshot(source.get("cost"))
    if cost is not None:
        result["cost"] = cost
    speed = _speed_fields(source.get("speed"))
    if speed:
        result["speed"] = speed
    return result


_SPEED_COUNTS = ("first_token_ms", "first_answer_ms", "duration_ms", "tokens", "window_ms")
_SPEED_BASES = ("streaming", "effective", "output", "answer", "provider")


def _speed_fields(value: Any) -> dict[str, Any]:
    """Chat's measured output speed (``chat/usage.md`` -> Output speed), validated."""
    if not isinstance(value, Mapping):
        return {}
    speed: dict[str, Any] = {
        key: count
        for key in _SPEED_COUNTS
        if (count := bounded_usage_count(value.get(key))) is not None
    }
    if rate := nonnegative_amount(value.get("output_tokens_per_second")):
        speed["output_tokens_per_second"] = rate
    if value.get("basis") in _SPEED_BASES:
        speed["basis"] = value["basis"]
    if value.get("estimated") is True:
        speed["estimated"] = True
    provider = value.get("provider")
    if isinstance(provider, Mapping) and (
        rate := nonnegative_amount(provider.get("output_tokens_per_second"))
    ):
        native: dict[str, Any] = {"basis": "provider", "output_tokens_per_second": rate}
        tokens = request_token_count(provider.get("tokens"))
        window = bounded_usage_count(provider.get("window_ms"))
        if tokens and window:
            native.update(tokens=tokens, window_ms=window)
        speed["provider"] = native
    return speed


def _merge_token_parts(merged: dict[str, Any], observed: Mapping[str, Any], counter: str) -> None:
    """A corrected counter takes its own proof. Other fields retain their evidence."""
    if "request_token_parts" not in merged and "request_token_parts" not in observed:
        return
    previous = merged.get("request_token_parts")
    if previous is not None and not isinstance(previous, dict):
        raise DatabaseError("Stored Model Usage token parts must be an object")
    parts = dict(previous or {})
    proof = (observed.get("request_token_parts") or {}).get(counter)
    if proof is None:
        parts.pop(counter, None)
    else:
        parts[counter] = proof
    if parts:
        merged["request_token_parts"] = parts
    else:
        merged.pop("request_token_parts", None)


def _refresh_estimate(merged: dict[str, Any]) -> None:
    if any(merged.get(key) is True for key in _FLAGS[:2]):
        merged["estimated"] = True
    else:
        merged.pop("estimated", None)


def _import_usage(previous: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Import evidence without replacing known measurements with older snapshots."""
    merged = dict(previous)
    for counter in TOKEN_COUNTERS:
        flag = f"{counter}_estimated"
        if counter not in incoming or (
            counter in previous
            and not (previous.get(flag) is True and incoming.get(flag) is not True)
        ):
            continue
        merged[counter] = incoming[counter]
        if flag in _FLAGS:
            if flag in incoming:
                merged[flag] = incoming[flag]
            else:
                merged.pop(flag, None)
        _merge_token_parts(merged, incoming, counter)
    _refresh_estimate(merged)
    if "speed" not in merged and "speed" in incoming:
        merged["speed"] = incoming["speed"]

    old_cost = _cost_snapshot(previous.get("cost"))
    new_cost = _cost_snapshot(incoming.get("cost"))
    # Keep the ledger's bill at equal strength. An actual charge from either
    # source outranks a Provider estimate, including a duplicated scalar estimate.
    provider_report = None
    for report, cost in ((previous, old_cost), (incoming, new_cost)):
        if _has_provider_charge(report, cost):
            provider_report = report
            break
        if provider_report is None and cost is not None and cost["source"] == "provider":
            provider_report = report
    if provider_report is not None:
        if "reported_cost_usd" in provider_report:
            merged["reported_cost_usd"] = provider_report["reported_cost_usd"]
        else:
            merged.pop("reported_cost_usd", None)
        merged["cost"] = price_usage(provider_report, None)
    elif provider_cost_evidence(old_cost):
        merged["cost"] = old_cost
    elif provider_cost_evidence(new_cost):
        merged["cost"] = new_cost
    else:
        evidence = (*TOKEN_COUNTERS, *_FLAGS[:2])
        unchanged = all(merged.get(key) == previous.get(key) for key in evidence)
        pricing = TokenPricing.from_dict((old_cost or {}).get("pricing"))
        pricing = pricing or TokenPricing.from_dict((new_cost or {}).get("pricing"))
        if old_cost is not None and old_cost["source"] == "catalog" and unchanged:
            merged["cost"] = old_cost
        elif pricing is not None:
            merged["cost"] = _price_with_snapshot(merged, pricing)
        elif new_cost is not None and all(merged.get(key) == incoming.get(key) for key in evidence):
            merged["cost"] = new_cost
        elif old_cost is not None and not unchanged:
            merged["cost"] = price_usage(merged, None)
    _keep_billing_evidence(merged, old_cost)
    _keep_billing_evidence(merged, new_cost)
    _keep_stored_cost_fields(merged, previous.get("cost"), old_cost)
    return merged


def merge_request_usage(
    merged: dict[str, Any],
    incoming: dict[str, Any],
    *,
    call_id: str,
    model: str,
    kind: str,
    pricing_lookup: Callable[[str], TokenPricing | None] | None,
) -> dict[str, Any]:
    """Merge a cumulative report into a private copy of this call's stored Usage."""
    stored_cost = merged.get("cost")
    previous_cost = _cost_snapshot(stored_cost)
    observed = incoming
    if _has_provider_charge(merged, previous_cost) and not _has_provider_charge(
        incoming, incoming.get("cost")
    ):
        observed = {
            key: value
            for key, value in incoming.items()
            if key not in {"cost", "reported_cost_usd"}
        }
    for counter in ("input_tokens", "output_tokens"):
        if counter in observed and f"{counter}_estimated" not in observed:
            merged.pop(f"{counter}_estimated", None)
    for counter in TOKEN_COUNTERS:
        if counter in observed:
            _merge_token_parts(merged, observed, counter)
    merged.update({key: value for key, value in observed.items() if key != "request_token_parts"})
    merged["usage_call_id"] = call_id
    _refresh_estimate(merged)
    provider_cost = provider_cost_evidence(observed.get("cost"))
    if "reported_cost_usd" in observed:
        # Only the same report can qualify a scalar as an estimate.
        merged["cost"] = price_usage(observed, None)
    elif provider_cost:
        # A fresh provider cost supersedes the previous scalar report.
        merged.pop("reported_cost_usd", None)
    elif "reported_cost_usd" in merged:
        # A local valuation must not turn an earlier estimate into a charge.
        merged["cost"] = price_usage(
            {"reported_cost_usd": merged["reported_cost_usd"], "cost": previous_cost}, None
        )
    elif provider_cost_evidence(previous_cost):
        merged["cost"] = previous_cost
    elif observed and (pricing := TokenPricing.from_dict((previous_cost or {}).get("pricing"))):
        merged["cost"] = _price_with_snapshot(merged, pricing)
    elif observed or "cost" not in merged:
        supplied = observed.get("cost")
        # A producer can have priced a partial report before settlement.
        # Preserve its unknown amount and keep the rates for later counters.
        if supplied is None or (
            supplied["source"] == "unknown"
            and supplied["reason"] not in {"missing_billing", "missing_price"}
            and "pricing" not in supplied
        ):
            # A Decisions endpoint has its own prices, supplied by its producer.
            pricing = pricing_lookup(model) if pricing_lookup and kind != "decision" else None
            if supplied is None:
                merged["cost"] = (
                    _price_with_snapshot(merged, pricing)
                    if pricing is not None
                    else price_usage(merged, None)
                )
            elif pricing is not None:
                merged["cost"] = {**supplied, "pricing": pricing.to_dict()}
    _keep_billing_evidence(merged, previous_cost)
    _keep_stored_cost_fields(merged, stored_cost, previous_cost)
    return merged

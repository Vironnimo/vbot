"""Project canonical Session messages into typed Statistics index rows.

Only the facts that report sections aggregate enter the index: roles,
timestamps, Run ids, normalized Usage, output speed and cost accounting,
error kinds, Compaction measurements, Run terminal facts and Skill activation
names. Message text, Reasoning, Tool arguments and results, and Skill content
never do. Every derived value mirrors the normalization the report applies, so
SQL aggregation over these rows reproduces the canonical interpretation.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from core.chat.messages import ChatMessage, usage_token_is_estimated
from core.models.pricing import nonnegative_amount, price_usage, project_cost
from core.sessions import skill_context_note_name, skill_tool_activation_name
from core.statistics._measurements import (
    UNKNOWN_MODEL_KEY,
    _duration_ms,
    _provider_model_key,
    _speed_facts,
    _timing_field,
    _usage_nonnegative_int,
)
from core.usage import last_request_usage, request_token_count
from core.utils.timestamps import parse_canonical_timestamp

JsonObject = dict[str, Any]

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)
MICROSECONDS_PER_DAY = 86_400_000_000
MICROSECONDS_PER_HOUR = 3_600_000_000

CALL_KIND_CHAT = 0
CALL_KIND_COMPACTION = 1
CALL_KIND_AUXILIARY = 2

CALL_COLUMNS = (
    "session_key, seq, kind, instant, day, model_key, has_model, visible, has_usage, "
    "input_tokens, output_tokens, reasoning_tokens, cache_read_tokens, cache_write_tokens, "
    "input_estimated, output_estimated, has_cache, reasoning_present, cache_read_present, "
    "cache_write_present, price_estimated, reported_cost_usd, retrospective, priced, "
    "cost_usd, cost_source, cost_json, list_cost_usd, allowance_usd, "
    "purpose, speed_tokens, speed_window_ms, "
    "speed_estimated, first_token_ms, provider_speed_tokens, provider_speed_window_ms, speed_basis"
)
# The column definitions of every call table (Session calls and ledger calls),
# in ``CALL_COLUMNS`` order and keyed by ``(session_key, seq)``.
CALL_TABLE_DEFINITION = """(
    session_key INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    kind INTEGER NOT NULL,
    instant INTEGER NOT NULL,
    day INTEGER NOT NULL,
    model_key TEXT NOT NULL,
    has_model INTEGER NOT NULL,
    visible INTEGER NOT NULL,
    has_usage INTEGER NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    input_estimated INTEGER NOT NULL,
    output_estimated INTEGER NOT NULL,
    has_cache INTEGER NOT NULL,
    reasoning_present INTEGER NOT NULL,
    cache_read_present INTEGER NOT NULL,
    cache_write_present INTEGER NOT NULL,
    price_estimated INTEGER NOT NULL,
    reported_cost_usd REAL,
    retrospective INTEGER NOT NULL,
    priced INTEGER NOT NULL,
    cost_usd REAL,
    cost_source INTEGER NOT NULL,
    cost_json TEXT,
    list_cost_usd REAL,
    allowance_usd REAL,
    purpose TEXT NOT NULL,
    speed_tokens INTEGER,
    speed_window_ms INTEGER,
    speed_estimated INTEGER NOT NULL,
    first_token_ms INTEGER,
    provider_speed_tokens INTEGER,
    provider_speed_window_ms INTEGER,
    speed_basis TEXT,
    PRIMARY KEY (session_key, seq)
) WITHOUT ROWID"""

COST_UNPRICED = 0
COST_PROVIDER = 1
COST_CATALOG = 2
COST_PROVIDER_ESTIMATE = 3
COST_INCLUDED = 4
UNKNOWN_COST: JsonObject = {"amount_usd": None, "source": "unknown"}


def datetime_instant(value: datetime) -> int:
    """Return exact UTC microseconds since the epoch for an aware datetime."""
    return (value - _EPOCH) // _MICROSECOND


def hour_sql(instant: str) -> str:
    """Match Python's hour floor for a SQLite integer instant column."""
    # SQLite divides negative integers toward zero. Bias the negative side
    # before dividing so records before 1970 agree with the report bounds.
    return (
        f"(({instant} - ({instant} < 0) * {MICROSECONDS_PER_HOUR - 1}) / {MICROSECONDS_PER_HOUR})"
    )


def timestamp_instant(value: str) -> int:
    """Return the instant of a stored canonical Session timestamp.

    Sessions store every timestamp in the canonical form, so any other value is
    bad data and raises ``ValueError``.
    """
    return datetime_instant(parse_canonical_timestamp(value))


def latency_bucket(duration_ms: int | None) -> int | None:
    """Return ``floor(4 * log2(duration_ms + 1))`` exactly, in integers.

    ``(d + 1) ** 4`` has ``floor(log2((d + 1) ** 4)) + 1`` bits, so no float
    rounding can move a duration across a bucket edge.
    """
    if duration_ms is None:
        return None
    return ((duration_ms + 1) ** 4).bit_length() - 1


def cost_source_class(cost: JsonObject) -> tuple[int, float | None]:
    """Classify one projected call cost the way cost totals count it."""
    amount = nonnegative_amount(cost.get("amount_usd"))
    source = cost.get("source")
    if amount is None or source not in {"provider", "catalog"}:
        return COST_UNPRICED, None
    if source == "catalog":
        return COST_CATALOG, amount
    if cost.get("billing_source") == "subscription" and amount == 0 and not cost.get("estimated"):
        return COST_INCLUDED, amount
    return (COST_PROVIDER_ESTIMATE if cost.get("estimated") is True else COST_PROVIDER), amount


@dataclass(frozen=True)
class PricingInputs:
    """The Usage facts retrospective catalog pricing reads, in typed form."""

    reported_cost_usd: float | None
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_read_present: bool
    cache_write_tokens: int | None
    cache_write_present: bool
    reasoning_tokens: int | None
    reasoning_present: bool
    estimated: bool

    def usage(self) -> JsonObject:
        """Rebuild a Usage mapping that prices exactly like the canonical one.

        A present but invalid count becomes ``-1`` so pricing rejects it the same
        way; absent keys stay absent so their defaults still apply.
        """
        usage: JsonObject = {"estimated": self.estimated}
        if self.reported_cost_usd is not None:
            usage["reported_cost_usd"] = self.reported_cost_usd
        usage["input_tokens"] = _or_invalid(self.input_tokens)
        usage["output_tokens"] = _or_invalid(self.output_tokens)
        if self.cache_read_present:
            usage["cache_read_tokens"] = _or_invalid(self.cache_read_tokens)
        if self.cache_write_present:
            usage["cache_write_tokens"] = _or_invalid(self.cache_write_tokens)
        if self.reasoning_present:
            usage["reasoning_tokens"] = _or_invalid(self.reasoning_tokens)
        return usage

    def price(self, pricing: Any) -> JsonObject:
        """Return the projected retrospective cost under the current pricing."""
        return project_cost(price_usage(self.usage(), pricing)) or dict(UNKNOWN_COST)


def _or_invalid(value: int | None) -> int:
    return -1 if value is None else value


def _cache_evidence(message: ChatMessage) -> tuple[int | None, int | None, int | None]:
    """Measured input, cache read and cache footprint of the final physical Chat request."""
    if message.role != "assistant" or not message.usage:
        return None, None, None
    usage = last_request_usage(message.usage)
    measured_input = (
        None
        if usage_token_is_estimated(usage, "input_tokens")
        else request_token_count(usage.get("input_tokens"))
    )
    read = request_token_count(usage.get("cache_read_tokens"))
    write = request_token_count(usage.get("cache_write_tokens"))
    if read is None and write is None:
        return measured_input, None, None
    baseline = (read or 0) + (write or 0)
    if measured_input is not None:
        baseline = min(measured_input, baseline)
    return measured_input, read, baseline


@dataclass
class ProjectedRows:
    """Typed rows for one ingested batch, ready for ``executemany``."""

    session_key: int
    records: list[tuple[Any, ...]] = field(default_factory=list)
    calls: list[tuple[Any, ...]] = field(default_factory=list)
    errors: list[tuple[Any, ...]] = field(default_factory=list)
    checkpoints: list[tuple[Any, ...]] = field(default_factory=list)
    runs: list[tuple[Any, ...]] = field(default_factory=list)
    skills: list[tuple[Any, ...]] = field(default_factory=list)
    min_instant: int | None = None
    max_instant: int | None = None

    def add(self, seq: int, message: ChatMessage) -> None:
        """Project one canonical message at its Session sequence number."""
        if message.programmatic:
            return
        key = self.session_key
        instant = timestamp_instant(message.timestamp)
        day = instant // MICROSECONDS_PER_DAY
        self._observe_instant(instant)
        self.records.append(
            (
                key,
                seq,
                message.role,
                message.timestamp,
                instant,
                message.run_id,
                *_cache_evidence(message),
            )
        )
        role = message.role
        if role == "assistant":
            self._add_call(
                seq,
                CALL_KIND_CHAT,
                instant,
                day,
                message.model,
                message.usage,
                completed=not message.interrupted,
                visible=isinstance(message.content, str) and bool(message.content.strip()),
            )
        elif role == "tool":
            if activation := skill_tool_activation_name(message):
                self._add_skill(seq, activation, message)
        elif role == "note":
            skill_name = skill_context_note_name(message)
            if skill_name is not None:
                self._add_skill(seq, skill_name, message)
        elif role == "error":
            self.errors.append((key, seq, instant, day, message.error_kind or UNKNOWN_MODEL_KEY))
        elif role == "compaction_checkpoint":
            self._add_checkpoint(seq, instant, day, message)
        elif role == "run_summary":
            self._add_run(seq, instant, day, message)

    def _observe_instant(self, instant: int) -> None:
        if self.min_instant is None or instant < self.min_instant:
            self.min_instant = instant
        if self.max_instant is None or instant > self.max_instant:
            self.max_instant = instant

    def _add_skill(self, seq: int, name: str, message: ChatMessage) -> None:
        package = message.skill_package
        self.skills.append(
            (
                self.session_key,
                seq,
                name,
                package.source if package else None,
                package.name if package else None,
                package.location if package else None,
            )
        )

    def _add_checkpoint(self, seq: int, instant: int, day: int, message: ChatMessage) -> None:
        usage = message.usage or {}
        self.checkpoints.append(
            (
                self.session_key,
                seq,
                instant,
                message.compaction_strategy or "unknown",
                _usage_nonnegative_int(usage, "context_tokens_before"),
                _usage_nonnegative_int(usage, "context_tokens_after"),
                _usage_nonnegative_int(usage, "compaction_duration_ms"),
            )
        )
        call = usage.get("model_call")
        if isinstance(call, dict) and isinstance(call.get("usage"), dict):
            self._add_call(
                seq,
                CALL_KIND_COMPACTION,
                instant,
                day,
                call.get("model"),
                call["usage"],
                visible=False,
            )

    def _add_run(self, seq: int, instant: int, day: int, message: ChatMessage) -> None:
        timing_started = _timing_field(message.timing, "started_at")
        timing_completed = _timing_field(message.timing, "completed_at")
        self.runs.append(
            (
                self.session_key,
                seq,
                instant,
                day,
                message.run_id,
                message.status or "completed",
                _duration_ms(message.timing),
                timing_started,
                timing_completed,
                timestamp_instant(timing_started or message.timestamp),
                timestamp_instant(timing_completed or message.timestamp),
            )
        )

    def _add_call(
        self,
        seq: int,
        kind: int,
        instant: int,
        day: int,
        model: Any,
        usage: Any,
        *,
        visible: bool,
        purpose: str | None = None,
        duration_ms: int | None = None,
        completed: bool = True,
    ) -> None:
        model_key = _provider_model_key(model) if isinstance(model, str) else UNKNOWN_MODEL_KEY
        values: JsonObject = usage if isinstance(usage, dict) else {}
        input_estimated = usage_token_is_estimated(values, "input_tokens")
        output_estimated = usage_token_is_estimated(values, "output_tokens")
        # Older Claude SDK records used a scalar zero solely because the login
        # was a subscription. These calls have no evidence of what paid for them.
        reported = nonnegative_amount(values.get("reported_cost_usd"))
        cost = project_cost(values.get("cost"))
        if model_key.startswith("claude-agent/") and (
            (cost is None and reported in (None, 0))
            or (
                cost is not None
                and "billing_source" not in cost
                and (
                    cost["source"] in {"unknown", "catalog"}
                    or (
                        reported == 0
                        and cost["amount_usd"] == 0
                        and cost.get("estimated") is not True
                    )
                )
            )
        ):
            reported = None
            cost = {
                "amount_usd": None,
                "source": "unknown",
                "reason": "missing_billing",
                "billing_source": "subscription_unknown",
            }
        pricing = PricingInputs(
            reported_cost_usd=reported,
            input_tokens=_usage_nonnegative_int(values, "input_tokens"),
            output_tokens=_usage_nonnegative_int(values, "output_tokens"),
            cache_read_tokens=_usage_nonnegative_int(values, "cache_read_tokens"),
            cache_read_present="cache_read_tokens" in values,
            cache_write_tokens=_usage_nonnegative_int(values, "cache_write_tokens"),
            cache_write_present="cache_write_tokens" in values,
            reasoning_tokens=_usage_nonnegative_int(values, "reasoning_tokens"),
            reasoning_present="reasoning_tokens" in values,
            estimated=input_estimated or output_estimated,
        )
        # A validated snapshot is final; a call without one is priced later.
        retrospective = cost is None
        serialized_cost: str | None = None
        cost_class = COST_UNPRICED
        cost_amount: float | None = None
        if cost is not None:
            cost_class, cost_amount = cost_source_class(cost)
            serialized_cost = cost_json(cost)
        speed = _speed_facts(values, duration_ms, completed and kind == CALL_KIND_CHAT)
        self.calls.append(
            (
                self.session_key,
                seq,
                kind,
                instant,
                day,
                model_key,
                int(bool(model)),
                int(visible),
                int(usage is not None),
                pricing.input_tokens,
                pricing.output_tokens,
                pricing.reasoning_tokens,
                pricing.cache_read_tokens,
                pricing.cache_write_tokens,
                int(input_estimated),
                int(output_estimated),
                int(pricing.cache_read_present or pricing.cache_write_present),
                int(pricing.reasoning_present),
                int(pricing.cache_read_present),
                int(pricing.cache_write_present),
                int(pricing.estimated),
                pricing.reported_cost_usd,
                int(retrospective),
                int(not retrospective),
                cost_amount,
                cost_class,
                serialized_cost,
                cost.get("list_cost_usd") if cost is not None else None,
                cost.get("allowance_usd") if cost is not None else None,
                purpose or ("compaction" if kind == CALL_KIND_COMPACTION else "chat"),
                *speed,
            )
        )

    def add_usage_call(
        self,
        seq: int,
        *,
        timestamp: str,
        model: str,
        kind: str,
        usage: JsonObject,
        instant: int | None = None,
        duration_ms: int | None = None,
        completed: bool = True,
    ) -> None:
        """Project a durable request without creating a Session record.

        ``instant`` is the timestamp's instant when the caller already has it.
        """
        if instant is None:
            instant = timestamp_instant(timestamp)
        self._add_call(
            seq,
            {"chat": CALL_KIND_CHAT, "compaction": CALL_KIND_COMPACTION}.get(
                kind, CALL_KIND_AUXILIARY
            ),
            instant,
            instant // MICROSECONDS_PER_DAY,
            model,
            usage,
            visible=False,
            purpose=kind,
            duration_ms=duration_ms,
            completed=completed,
        )


def compact_json(value: JsonObject) -> str:
    """Serialize a small accounting object deterministically, for comparison."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def cost_json(cost: JsonObject) -> str:
    """Serialize one projected call cost, keeping its key order and exact amounts."""
    return json.dumps(cost, ensure_ascii=False, separators=(",", ":"))

"""One durable record per Model attempt, including work without a Session.

Callers start immediately before dispatch and finish before validating or
persisting the result. Cumulative reports replace counters; enrichment and
Session-history imports preserve call identity. Nothing follows Session
archive/deletion, and no prompts or generated content enter this database.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from core.database import Database, DatabaseError, DatabaseUnavailableError, open_database
from core.models.pricing import (
    TokenPricing,
    billing_details,
    nonnegative_amount,
    price_usage,
    project_cost,
    provider_cost_evidence,
)
from core.sessions import SessionAddress
from core.usage import _execution_totals
from core.usage._cache_retention import CacheProbe, LearnedProbe, PromptCacheRetention
from core.usage._calibration import InputEstimateCalibration, LearnedSample
from core.usage._chat_origin import ChatOrigin, RetainedUsageAttribution, classify_chat_origin
from core.usage._failures import classify_failure
from core.usage._repair import next_revision as _revision
from core.usage._request_usage import (
    TOKEN_COUNTERS,
    bounded_usage_count,
    last_request_usage,
    normalize_request_usage,
    request_token_count,
)
from core.usage._schema import HISTORY_IMPORT, usage_database_spec
from core.utils.errors import FailureClass
from core.utils.ids import new_id
from core.utils.logging import get_logger
from core.utils.timestamps import utc_now_timestamp

if TYPE_CHECKING:
    from core.sessions import ChatSessionManager

_COLUMNS = (
    "id,revision,timestamp,model,kind,status,usage_json,agent_id,project_id,"
    "session_id,run_id,connection_id,session_title,owner_name,group_id,session_generation_id,"
    "duration_ms,failure_class,http_status,chat_origin,session_owner_name"
)
_PLACEHOLDERS = ",".join("?" for _ in _COLUMNS.split(","))
_COUNTERS = TOKEN_COUNTERS
_FLAGS = ("input_tokens_estimated", "output_tokens_estimated", "estimated")
_ATTRIBUTION_IMPORT = "retained-request-attribution"
READ_PAGE_SIZE = 1000
_LOGGER = get_logger("usage")


class UsageHistorySource(Protocol):
    @property
    def database(self) -> Database: ...

    def usage_history(
        self, after_entry_key: int = 0, *, limit: int = 1000
    ) -> tuple[dict[str, Any], ...]: ...

    def retained_usage_attribution(
        self, requests: Sequence[tuple[str, str | None]]
    ) -> dict[tuple[str, str | None], RetainedUsageAttribution]: ...


class UsageSessionSource(Protocol):
    """Resolve a request's immutable Session generation at dispatch."""

    def list_history_versions(
        self, addresses: list[SessionAddress]
    ) -> dict[SessionAddress, tuple[str, int]]: ...

    def retained_usage_attribution(
        self, requests: Sequence[tuple[str, str | None]]
    ) -> dict[tuple[str, str | None], RetainedUsageAttribution]: ...

    async def run_async[Result](
        self, function: Callable[..., Result], *arguments: Any, **keyword_arguments: Any
    ) -> Result: ...


@dataclass(frozen=True)
class UsageRecord:
    id: str
    revision: int
    timestamp: str
    model: str
    kind: str
    status: str
    usage: dict[str, Any]
    agent_id: str | None = None
    project_id: str | None = None
    session_id: str | None = None
    run_id: str | None = None
    connection_id: str | None = None
    session_title: str | None = None
    owner_name: str | None = None
    group_id: str | None = None
    session_generation_id: str | None = None
    duration_ms: int | None = None
    failure_class: str | None = None
    http_status: int | None = None
    chat_origin: ChatOrigin | None = None
    # The retained Session binding when known: empty for an ordinary Agent.
    # An older record without this evidence keeps its original owner snapshot.
    session_owner_name: str | None = None


class _Settlement(NamedTuple):
    """What a settling ``finish`` measured besides Usage."""

    duration_ms: int | None
    failure_class: FailureClass | None
    http_status: int | None


class _DispatchTiming(NamedTuple):
    """Keep the first settlement duration until its write commits."""

    started_at: float
    duration_ms: int | None = None


class UsagePage(NamedTuple):
    """One bounded read of changed calls and the ledger's revision watermark at that read."""

    revision: int
    records: tuple[UsageRecord, ...]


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


def _import_cursor(
    connection: sqlite3.Connection,
    source_id: str,
    source_restore_id: str | None,
    cursor: int,
    *,
    name: str = HISTORY_IMPORT,
) -> None:
    connection.execute(
        "INSERT INTO usage_imports (name,source_id,source_restore_id,cursor) VALUES (?,?,?,?) "
        "ON CONFLICT (name) DO UPDATE SET source_id=excluded.source_id,"
        "source_restore_id=excluded.source_restore_id,cursor=excluded.cursor",
        (name, source_id, source_restore_id, cursor),
    )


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
        for key in _COUNTERS
        if (count := bounded_usage_count(source.get(key))) is not None
    }
    # A missing or malformed counter cannot reclassify a previous measurement.
    # The combined estimate flag is derived after merging the accepted fields.
    for flag in _FLAGS[:2]:
        if flag.removesuffix("_estimated") in result and isinstance(source.get(flag), bool):
            result[flag] = source[flag]
    if source.get("request_token_parts"):
        result["request_token_parts"] = source["request_token_parts"]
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


def _matches_session_receipt(existing: sqlite3.Row, record: dict[str, Any]) -> bool:
    """Edited history can carry an earlier call id in a different Run."""
    return (
        existing["kind"] == record["kind"]
        and existing["run_id"] in (None, record["run_id"])
        and existing["session_generation_id"] in (None, record["generation_id"])
    )


def _retain_historical_speed(
    merged: dict[str, Any],
    record: dict[str, Any],
    existing: sqlite3.Row | None,
) -> None:
    """Pair a retained single-response measurement with its ledger clock.

    Older ledgers kept the summed counters of wire repairs and dropped their
    final-attempt snapshot. The ledger's output total alone cannot attest that
    its duration and the retained response describe the same physical attempt.
    """
    if record["kind"] != "chat" or (
        existing is not None
        and (
            not _matches_session_receipt(existing, record)
            or existing["model"] != (record["model"] or "").split("::", 1)[0]
        )
    ):
        return
    # Edited history can carry a copy of the original usage_call_id. Only
    # the Assistant that supplied the verified receipt may revise it.
    if merged.get("historical_request_message_id") not in (None, record["message_id"]):
        return
    speed = merged.get("speed")
    if isinstance(speed, dict) and speed.get("basis") in ("effective", "streaming"):
        return
    if record.get("interrupted") or record.get("terminal_tool_failure"):
        # Some older incomplete answers were settled as completed and even
        # carried a native decode window. Keep the outcome evidence on replay.
        merged["historical_response_incomplete"] = True
    retained = record["usage"] or {}
    tokens = request_token_count(retained.get("output_tokens"))
    if (
        existing is not None
        and existing["status"] == "completed"
        and bounded_usage_count(existing["duration_ms"])
        and tokens
        and tokens == merged.get("output_tokens")
        and not merged.get("historical_response_incomplete")
        and not retained.get("output_tokens_estimated")
        and not merged.get("output_tokens_estimated")
        and "last_request_usage" not in retained
        and not retained.get("request_token_parts")
    ):
        merged["historical_request_output_tokens"] = tokens
        merged["historical_request_message_id"] = record["message_id"]
    else:
        merged.pop("historical_request_output_tokens", None)
        merged.pop("historical_request_message_id", None)


def _import_usage(previous: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Import evidence without replacing known measurements with older snapshots."""
    merged = dict(previous)
    for counter in _COUNTERS:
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
    if any(merged.get(key) is True for key in _FLAGS[:2]):
        merged["estimated"] = True
    else:
        merged.pop("estimated", None)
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
        evidence = (*_COUNTERS, *_FLAGS[:2])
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


class _OpenLedger(NamedTuple):
    database: Database
    calibration: InputEstimateCalibration
    cache_retention: PromptCacheRetention


class UsageRecorder:
    """Canonical accounting owner; the Statistics database remains disposable."""

    def __init__(
        self,
        path: Path,
        *,
        pricing_lookup: Callable[[str], TokenPricing | None] | None = None,
        session_source: UsageSessionSource | None = None,
        clock: Callable[[], float] = time.monotonic,
        allow_unavailable: bool = False,
    ) -> None:
        self._pricing_lookup = pricing_lookup
        self._session_source = session_source
        # Timings of calls not yet durably settled: only a call this process
        # started has a duration. Failed writes retain its first settlement.
        self._clock = clock
        self._dispatched: dict[str, _DispatchTiming] = {}
        self._import_lock = threading.Lock()
        self._protected_history: ChatSessionManager | None = None
        self._ledger: _OpenLedger | None = None
        try:
            database = open_database(usage_database_spec(path))
            try:
                with database.read() as connection:
                    unfinished = connection.execute(
                        "SELECT 1 FROM usage_calls WHERE status='started' LIMIT 1"
                    ).fetchone()
                if unfinished is not None:
                    database.write(self._interrupt_unfinished)
                self._ledger = _OpenLedger(
                    database,
                    InputEstimateCalibration(database),
                    PromptCacheRetention(database),
                )
            except BaseException:
                database.close()
                raise
        except (DatabaseError, OSError) as error:
            if not allow_unavailable:
                raise
            _LOGGER.warning(
                "Model Usage unavailable; Model requests paused until restart: %s", error
            )

    @property
    def opened_database(self) -> Database | None:
        """The handle to include when enumerating this Runtime's databases."""
        return self._ledger.database if self._ledger is not None else None

    @property
    def database(self) -> Database:
        return self._require_ledger().database

    def _require_ledger(self) -> _OpenLedger:
        if self._ledger is None:
            raise DatabaseUnavailableError(
                "Model Usage is unavailable; repair model-usage.db and restart vBot"
            )
        return self._ledger

    @property
    def ledger_id(self) -> str:
        """Opaque continuity token of this ledger for projections that follow it.

        Stable across restarts. A data snapshot restore keeps the database
        identity but can bring back older calls whose revisions new work then
        catches up with, so the token also names the ledger's latest restore
        (``Database.restore_id``): a projection that sees another token
        rebuilds instead of continuing from its revision.
        """
        return f"{self.database.database_id}:{self.database.restore_id or ''}"

    @staticmethod
    def _interrupt_unfinished(connection: sqlite3.Connection) -> None:
        pending = connection.execute("SELECT id FROM usage_calls WHERE status='started'").fetchall()
        for row in pending:
            connection.execute(
                "UPDATE usage_calls SET status='interrupted',revision=? WHERE id=?",
                (_revision(connection), row["id"]),
            )

    def close(self) -> None:
        if self._ledger is not None:
            self._ledger.database.close()

    async def aclose(self) -> None:
        self.close()

    async def start(
        self,
        *,
        model: str,
        kind: str,
        agent_id: str | None = None,
        project_id: str | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        connection_id: str | None = None,
        session_title: str | None = None,
        owner_name: str | None = None,
        group_id: str | None = None,
        session_generation_id: str | None = None,
        chat_origin: ChatOrigin | None = None,
        session_owner_name: str | None = None,
    ) -> str:
        """Durably record a call immediately before its dispatch; returns its id.

        ``session_generation_id`` is the Session generation the caller already
        knows it works in (a Run's admitted Session); without it, the generation
        live at the Session address is looked up. Chat supplies ``chat_origin``
        from its admitted Run and Session, for Model ranking.
        """
        if not model or not kind:
            raise ValueError("Usage requires a Model and request kind")
        generation_id = session_generation_id if agent_id and session_id else None
        if generation_id is None and self._session_source is not None and agent_id and session_id:
            address = SessionAddress(project_id, agent_id, session_id)
            versions = await self._session_source.run_async(
                self._session_source.list_history_versions, [address]
            )
            if version := versions.get(address):
                generation_id = version[0]
        if (
            owner_name
            and session_owner_name is None
            and generation_id
            and self._session_source is not None
        ):
            request = (generation_id, run_id)
            evidence = await self._session_source.run_async(
                self._session_source.retained_usage_attribution, [request]
            )
            if request in evidence:
                session_owner_name = evidence[request].session_owner_name
        identifier = new_id("use")
        stamp = utc_now_timestamp()
        dispatched = self._clock()

        def operation(connection: sqlite3.Connection) -> str:
            connection.execute(
                f"INSERT INTO usage_calls ({_COLUMNS}) VALUES ({_PLACEHOLDERS})",
                (
                    identifier,
                    _revision(connection),
                    stamp,
                    model.split("::", 1)[0],
                    kind,
                    "started",
                    "{}",
                    agent_id,
                    project_id,
                    session_id,
                    run_id,
                    connection_id,
                    session_title,
                    owner_name,
                    group_id,
                    generation_id,
                    None,
                    None,
                    None,
                    chat_origin,
                    session_owner_name,
                ),
            )
            return identifier

        # A cancel cannot stop an admitted insert; the call it recorded is
        # settled as cancelled instead of staying started until a restart.
        identifier, cancelled = await _settled(
            asyncio.create_task(self.database.write_async(operation))
        )
        self._dispatched[identifier] = _DispatchTiming(dispatched)
        if cancelled is not None:
            await self.finish(identifier, status="cancelled")
            raise cancelled
        return identifier

    def capture_duration_ms(self, call_id: str) -> int | None:
        """Freeze the request duration before local response preparation or settlement retries."""
        timing = self._dispatched.get(call_id)
        if timing is None:
            return None
        if timing.duration_ms is None:
            timing = timing._replace(
                duration_ms=max(0, round((self._clock() - timing.started_at) * 1000))
            )
            self._dispatched[call_id] = timing
        return timing.duration_ms

    async def finish(
        self,
        call_id: str,
        usage: Mapping[str, Any] | None = None,
        *,
        status: str = "completed",
        failure: BaseException | FailureClass | None = None,
        input_estimate: tuple[str, int] | None = None,
        cache_probe: CacheProbe | None = None,
    ) -> dict[str, Any]:
        """Settle a call with its outcome; a ``failed`` one with what failed it.

        ``failure`` is the error that ended the attempt, or its class where no
        error exists; only its class and HTTP status are kept. The duration ends
        at the first capture or settlement. With ``input_estimate``, measured
        input also teaches calibration in this write (see :meth:`update`). With
        ``cache_probe``, a completed call's reported cache read teaches the
        Provider's prompt-cache retention in this write.
        """
        duration_ms = self.capture_duration_ms(call_id)
        failure_class, http_status = (
            classify_failure(failure) if status == "failed" else (None, None)
        )
        return await self._settle_save(
            call_id,
            usage,
            status,
            _Settlement(duration_ms, failure_class, http_status),
            input_estimate,
            cache_probe,
        )

    async def update(
        self,
        call_id: str,
        usage: Mapping[str, Any] | None,
        *,
        input_estimate: tuple[str, int] | None = None,
    ) -> dict[str, Any]:
        """Enrich a call's Usage without changing its outcome.

        ``input_estimate`` is the request's Model and the uncorrected local
        estimate of exactly that request's input. When the call's Usage then
        holds a Provider-measured input, the pair teaches the input estimate
        calibration in the same transaction (see :meth:`record_input_estimate`).
        """
        return await self._settle_save(call_id, usage, None, None, input_estimate)

    def input_estimate_factor(self, model: str) -> float:
        """Correction for local input estimates of ``model``; 1.0 without evidence.

        Multiply an estimate of a request to ``model`` (``provider/model``, an
        optional ``::`` Connection scope is ignored) by it. Cheap and lock-free.
        """
        return self._ledger.calibration.factor(model) if self._ledger is not None else 1.0

    def prompt_cache_retention_seconds(self, provider: str) -> int | None:
        """Learned inactivity after which *provider*'s prompt cache is gone.

        ``None`` until cache probes show it. Cheap and lock-free.
        """
        return self._ledger.cache_retention.seconds(provider) if self._ledger is not None else None

    def record_input_estimate(self, model: str, *, measured: int, estimated: int) -> None:
        """Learn from one request: its Provider-measured input and local estimate.

        ``estimated`` must be the uncorrected local estimate of exactly the
        measured request. Tiny requests and implausible ratios are ignored.
        Blocking (one small database write): call it off the Event Loop.
        """
        self._require_ledger().calibration.record(model, measured, estimated)

    async def _settle_save(
        self,
        call_id: str,
        usage: Mapping[str, Any] | None,
        status: str | None,
        settlement: _Settlement | None,
        input_estimate: tuple[str, int] | None = None,
        cache_probe: CacheProbe | None = None,
    ) -> dict[str, Any]:
        # Once a response has supplied Usage, cancellation must not discard it
        # while its persistence is waiting for worker admission.
        result, cancelled = await _settled(
            asyncio.create_task(
                self._save(call_id, usage, status, settlement, input_estimate, cache_probe)
            )
        )
        if status is not None:
            self._dispatched.pop(call_id, None)
        if cancelled is not None:
            raise cancelled
        return result

    async def _save(
        self,
        call_id: str,
        usage: Mapping[str, Any] | None,
        status: str | None,
        settlement: _Settlement | None,
        input_estimate: tuple[str, int] | None,
        cache_probe: CacheProbe | None = None,
    ) -> dict[str, Any]:
        ledger = self._require_ledger()

        # Historical token parts and tiered pricing may need unbounded validation.
        # Release the general worker before admission to the serialized writer.
        def prepare(
            value: Mapping[str, Any] | None,
        ) -> tuple[Mapping[str, Any] | None, dict[str, Any]]:
            normalized = normalize_request_usage(value) if value is not None else None
            return normalized, _usage_fields(normalized)

        if usage is None or _small_usage_payload(usage):
            usage, incoming = prepare(usage)
        else:
            usage, incoming = await ledger.database.run_async(prepare, usage)

        def operation(
            connection: sqlite3.Connection,
        ) -> tuple[dict[str, Any], LearnedSample | None, LearnedProbe | None]:
            row = connection.execute(
                "SELECT model,kind,status,usage_json,duration_ms,failure_class,http_status,"
                "input_calibrated,cache_probed "
                "FROM usage_calls WHERE id=?",
                (call_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown Usage call: {call_id}")
            merged = _stored_usage(row["usage_json"])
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
            for counter in _COUNTERS:
                if counter in observed:
                    _merge_token_parts(merged, observed, counter)
            merged.update(
                {key: value for key, value in observed.items() if key != "request_token_parts"}
            )
            merged["usage_call_id"] = call_id
            if any(merged.get(key) is True for key in _FLAGS[:2]):
                merged["estimated"] = True
            else:
                merged.pop("estimated", None)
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
            elif observed and (
                pricing := TokenPricing.from_dict((previous_cost or {}).get("pricing"))
            ):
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
                    pricing = (
                        self._pricing_lookup(row["model"])
                        if self._pricing_lookup and row["kind"] != "decision"
                        else None
                    )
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
            encoded = _encoded_usage(merged)
            new_status = status or row["status"]
            stored = (row["duration_ms"], row["failure_class"], row["http_status"])
            outcome = stored
            if settlement is not None:
                # A repeated settlement keeps the first duration; the latest
                # outcome decides the failure fields.
                outcome = (
                    stored[0] if stored[0] is not None else settlement.duration_ms,
                    settlement.failure_class,
                    settlement.http_status,
                )
            learned = None
            measured_usage = (
                last_request_usage(usage)
                if usage is not None and "last_request_usage" in usage
                else merged
            )
            measured = request_token_count(measured_usage.get("input_tokens"))
            if (
                not row["input_calibrated"]
                and input_estimate is not None
                and measured is not None
                and measured_usage.get("input_tokens_estimated") is not True
            ):
                model, estimated = input_estimate
                learned = ledger.calibration.write(connection, model, measured, estimated)
            cache_read = request_token_count(measured_usage.get("cache_read_tokens"))
            probed = None
            if (
                not row["cache_probed"]
                and cache_probe is not None
                and new_status == "completed"
                and cache_read is not None
            ):
                probed = ledger.cache_retention.write(connection, cache_probe, cache_read)
            if (
                encoded != row["usage_json"]
                or new_status != row["status"]
                or outcome != stored
                or learned is not None
                or probed is not None
            ):
                connection.execute(
                    "UPDATE usage_calls SET revision=?,status=?,usage_json=?,"
                    "duration_ms=?,failure_class=?,http_status=?,input_calibrated=?,"
                    "cache_probed=? WHERE id=?",
                    (
                        _revision(connection),
                        new_status,
                        encoded,
                        *outcome,
                        int(learned is not None or row["input_calibrated"]),
                        int(probed is not None or row["cache_probed"]),
                        call_id,
                    ),
                )
            # The producer still owns its full Usage contract (for example
            # Chat's context_usage). Return its metadata unchanged without
            # persisting it in the accounting database.
            result = {
                key: value
                for key, value in (usage or {}).items()
                if key
                not in (
                    *_COUNTERS,
                    *_FLAGS,
                    "cost",
                    "reported_cost_usd",
                    "speed",
                    "usage_call_id",
                    "request_token_parts",
                )
            }
            return {**result, **merged}, learned, probed

        saved, learned, probed = await ledger.database.write_async(operation)
        ledger.calibration.adopt(learned)
        ledger.cache_retention.adopt(probed)
        return saved

    async def execution_totals(
        self, owner_name: str, group_id: str, run_ids: list[str] | None = None
    ) -> dict[str, Any]:
        """Settled request consumption at its recorded prices, for one owned group.

        In-flight requests have not reported their final counters yet. They do
        not masquerade as unpriced completed work; their eventual settlement,
        including failure or cancellation, enters the next read.
        """
        if (
            not owner_name
            or not group_id
            or (
                run_ids is not None
                and (
                    not isinstance(run_ids, list)
                    or not all(isinstance(item, str) and item for item in run_ids)
                )
            )
        ):
            raise ValueError("Supply an owner, group and optional list of Run ids")
        selected = json.dumps(run_ids) if run_ids is not None else None

        def read(connection: sqlite3.Connection) -> dict[str, Any]:
            if run_ids is None:
                return _execution_totals.summary(
                    connection.execute(
                        f"SELECT {', '.join(_execution_totals.FIELDS)} FROM usage_execution_totals "
                        "WHERE owner_name = ? AND group_id = ?",
                        (owner_name, group_id),
                    ).fetchone()
                )
            row = connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(json_extract(usage_json, '$.input_tokens')), 0), "
                "COALESCE(SUM(json_extract(usage_json, '$.output_tokens')), 0), "
                "COALESCE(SUM(json_extract(usage_json, '$.input_tokens') IS NULL OR "
                "json_extract(usage_json, '$.output_tokens') IS NULL), 0), "
                "COALESCE(SUM(json_extract(usage_json, '$.cost.amount_usd') IS NULL), 0), "
                "COALESCE(SUM(CAST(ROUND(json_extract(usage_json, '$.cost.amount_usd') * 1e9) "
                "AS INTEGER)), 0) "
                "FROM usage_calls WHERE owner_name = ? AND group_id = ? AND status != 'started' "
                "AND (? IS NULL OR run_id IN (SELECT value FROM json_each(?)))",
                (owner_name, group_id, selected, selected),
            ).fetchone()
            calls, inputs, outputs, unreported, unpriced, nano_usd = row
            return {
                "calls": calls,
                "input_tokens": inputs,
                "output_tokens": outputs,
                "unreported_calls": unreported,
                "unpriced_calls": unpriced,
                "cost_usd": nano_usd / 1e9 if not calls or unpriced < calls else None,
            }

        return await self.database.read_async(read)

    async def execution_changes(
        self,
        owner_name: str,
        after: int = 0,
        *,
        ledger_id: str | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """Current totals of changed groups; a restored ledger resets the cursor."""
        if (
            not owner_name
            or type(after) is not int
            or after < 0
            or type(limit) is not int
            or not 1 <= limit <= 1000
        ):
            raise ValueError("Supply an owner, a nonnegative revision and a limit from 1 to 1000")
        current = self.ledger_id
        result = await self.database.read_async(
            lambda connection: _execution_totals.read_changes(
                connection,
                owner_name,
                0 if ledger_id != current else after,
                limit,
            )
        )
        return {"ledger_id": current, **result}

    def read_since(
        self, revision: int = 0, *, page_size: int = READ_PAGE_SIZE
    ) -> Iterator[UsagePage]:
        """Current versions of the calls changed after ``revision``, in bounded pages.

        Each page is one short read transaction: at most ``page_size`` calls
        with the next higher revisions, plus the ledger's revision watermark at
        that read. The first page arrives even when nothing changed. A call
        that changes while pages are read reappears later with its newer
        revision, so once the iterator is exhausted the last page's watermark
        covers every change: reading after it continues exactly there.
        """
        if page_size < 1:
            raise ValueError("Usage pages need at least one call")
        position = revision
        while True:
            with self.database.read() as connection:
                high = connection.execute(
                    "SELECT COALESCE(MAX(revision),0) FROM usage_revision"
                ).fetchone()[0]
                rows = connection.execute(
                    f"SELECT {_COLUMNS} FROM usage_calls WHERE revision>? ORDER BY revision "
                    "LIMIT ?",
                    (position, page_size),
                ).fetchall()
            records = []
            for row in rows:
                fields = dict(row)
                fields["usage"] = _stored_usage(fields.pop("usage_json"))
                records.append(UsageRecord(**fields))
            yield UsagePage(int(high), tuple(records))
            if len(records) < page_size:
                return
            position = records[-1].revision

    def prepare_session_history(self, sessions: ChatSessionManager, *, strict: bool) -> None:
        """Catch up before admitting work, preserving the source if the startup import fails."""
        if self.opened_database is not None:
            try:
                self.import_session_history(sessions)
                return
            except (DatabaseError, OSError) as error:
                if strict:
                    raise
                _LOGGER.warning(
                    "Session deletion paused after a Model Usage import failure: %s", error
                )
        sessions.set_usage_history_protection(True)
        self._protected_history = sessions

    def import_session_history(self, sessions: UsageHistorySource) -> None:
        """Resumable named import of retained own-audit Usage, including archives.

        The cursor and imported records commit together, with the identity and
        latest restore of the Session database they were read from. Call ids
        embedded by current producers enrich live recording; older rows have
        deterministic ids scoped to their source database and entry identity.
        The import resumes from the cursor while that source is unchanged; a
        restored or another source replays history from the start, because a
        restore can rewind the entry keys the cursor counts.
        """
        with self._import_lock:
            self._import_history(sessions)
            self._import_request_attribution(sessions)
            if self._protected_history is sessions:
                self._protected_history.set_usage_history_protection(False)
                self._protected_history = None
                _LOGGER.info("Session deletion resumed after Model Usage import")

    def _import_history(self, sessions: UsageHistorySource) -> None:
        source = sessions.database
        source_id, source_restore_id = source.database_id, source.restore_id
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT source_id,source_restore_id,cursor FROM usage_imports WHERE name=?",
                (HISTORY_IMPORT,),
            ).fetchone()
        resumed = (
            row is not None
            and row["source_id"] == source_id
            and row["source_restore_id"] == source_restore_id
        )
        cursor = int(row["cursor"]) if resumed else 0
        while True:
            batch = sessions.usage_history(cursor, limit=1000)
            if not batch:
                break

            def operation(
                connection: sqlite3.Connection, batch: tuple[dict[str, Any], ...] = batch
            ) -> None:
                for record in batch:
                    usage = _usage_fields(normalize_request_usage(record["usage"] or {}))
                    existing_id = (record["usage"] or {}).get("usage_call_id")
                    if not (isinstance(existing_id, str) and existing_id) and not any(
                        key in usage for key in (*_COUNTERS, "cost", "reported_cost_usd")
                    ):
                        continue
                    identity = (
                        f"{source_id}/{record['generation_id']}/"
                        f"{record['entry_key']}/{record['message_id']}"
                    )
                    identifier = (
                        existing_id
                        if isinstance(existing_id, str) and existing_id
                        else ("legacy_" + hashlib.sha256(identity.encode()).hexdigest())
                    )
                    existing = connection.execute(
                        "SELECT status,usage_json,kind,run_id,owner_name,group_id,"
                        "session_generation_id,chat_origin,model,duration_ms,session_owner_name "
                        "FROM usage_calls WHERE id=?",
                        (identifier,),
                    ).fetchone()
                    origin = (
                        classify_chat_origin(
                            record["run_kind"],
                            subagent=record["is_subagent"],
                            owned=bool(record["owner_name"]),
                        )
                        if record["kind"] == "chat"
                        else None
                    )
                    status = "interrupted" if record.get("interrupted") else "completed"
                    previous = _stored_usage(existing["usage_json"]) if existing else {}
                    usage = _import_usage(previous, usage)
                    _retain_historical_speed(usage, record, existing)
                    usage["usage_call_id"] = identifier
                    encoded = _encoded_usage(usage)
                    if existing is not None:
                        if existing["status"] not in {"started", "interrupted"}:
                            status = existing["status"]
                        compatible = _matches_session_receipt(existing, record)
                        generation_id = existing["session_generation_id"]
                        if compatible and generation_id is None:
                            generation_id = record["generation_id"]
                        owner, group = existing["owner_name"], existing["group_id"]
                        session_owner = existing["session_owner_name"]
                        if (
                            owner is None
                            and group is None
                            and record["run_owner_name"]
                            and compatible
                            and existing["run_id"] == record["run_id"]
                        ):
                            owner, group = record["owner_name"], record["group_id"]
                            if session_owner is None:
                                session_owner = record["session_owner_name"] or ""
                        previous_origin = existing["chat_origin"]
                        if (
                            previous_origin is not None
                            or existing["kind"] != "chat"
                            or not compatible
                        ):
                            origin = previous_origin
                        elif existing["owner_name"]:
                            # An old ledger can already know the execution owner.
                            origin = "extension"
                        if (
                            encoded != existing["usage_json"]
                            or status != existing["status"]
                            or generation_id != existing["session_generation_id"]
                            or origin != previous_origin
                            or owner != existing["owner_name"]
                        ):
                            connection.execute(
                                "UPDATE usage_calls SET revision=?,status=?,usage_json=?,"
                                "session_generation_id=?,chat_origin=?,owner_name=?,group_id=?,"
                                "session_owner_name=? "
                                "WHERE id=?",
                                (
                                    _revision(connection),
                                    status,
                                    encoded,
                                    generation_id,
                                    origin,
                                    owner,
                                    group,
                                    session_owner,
                                    identifier,
                                ),
                            )
                        continue
                    connection.execute(
                        f"INSERT INTO usage_calls ({_COLUMNS}) VALUES ({_PLACEHOLDERS})",
                        (
                            identifier,
                            _revision(connection),
                            record["timestamp"],
                            (record["model"] or "unknown").split("::", 1)[0],
                            record["kind"],
                            status,
                            encoded,
                            record["agent_id"],
                            record["project_id"],
                            record["session_id"],
                            record["run_id"],
                            None,
                            record["session_title"],
                            record["owner_name"],
                            record["group_id"],
                            record["generation_id"],
                            None,
                            None,
                            None,
                            origin,
                            record["session_owner_name"] or "",
                        ),
                    )
                _import_cursor(connection, source_id, source_restore_id, batch[-1]["entry_key"])

            try:
                self.database.write(operation)
            except UnicodeEncodeError as error:
                # The receipt's call id binds to the lookup before its Usage
                # is encoded. Refuse an unreadable id without minting a new one.
                raise DatabaseError("Session Usage contains invalid text") from error
            cursor = batch[-1]["entry_key"]
        if not resumed and cursor == 0:
            # A new or restored source without billable history still records
            # its identity, so later imports resume instead of replaying.
            self.database.write(
                lambda connection: _import_cursor(connection, source_id, source_restore_id, 0)
            )

    def _import_request_attribution(self, sessions: UsageHistorySource) -> None:
        """Keep provable legacy provenance before retained Session evidence leaves."""
        source = sessions.database
        source_id, restore_id = source.database_id, source.restore_id
        with self.database.read() as connection:
            cursor_row = connection.execute(
                "SELECT cursor FROM usage_imports WHERE name=? "
                "AND source_id=? AND source_restore_id IS ?",
                (_ATTRIBUTION_IMPORT, source_id, restore_id),
            ).fetchone()
            cursor = int(cursor_row[0]) if cursor_row is not None else 0
            high = int(
                connection.execute(
                    "SELECT COALESCE(MAX(revision),0) FROM usage_revision"
                ).fetchone()[0]
            )
        while cursor < high:
            with self.database.read() as connection:
                rows = connection.execute(
                    "SELECT id,revision,session_generation_id,run_id,owner_name,kind,chat_origin,"
                    "session_owner_name FROM usage_calls WHERE revision>? AND revision<=? "
                    "AND session_generation_id IS NOT NULL "
                    "AND ((kind='chat' AND chat_origin IS NULL) "
                    "OR (owner_name IS NOT NULL AND session_owner_name IS NULL)) "
                    "ORDER BY revision LIMIT ?",
                    (cursor, high, READ_PAGE_SIZE),
                ).fetchall()
            if not rows and (cursor_row is not None or cursor > 0):
                # The partial index skips fully attributed calls even if the
                # watermark trails them. Only a new source needs an empty save.
                return
            requests = tuple(
                dict.fromkeys((row["session_generation_id"], row["run_id"]) for row in rows)
            )
            evidence = sessions.retained_usage_attribution(requests) if requests else {}
            cursor = int(rows[-1]["revision"]) if len(rows) == READ_PAGE_SIZE else high

            def save(
                connection: sqlite3.Connection,
                rows: list[sqlite3.Row] = rows,
                evidence: dict[tuple[str, str | None], RetainedUsageAttribution] = evidence,
                cursor: int = cursor,
            ) -> None:
                for row in rows:
                    facts = evidence.get((row["session_generation_id"], row["run_id"]))
                    origin = row["chat_origin"]
                    if origin is None and row["kind"] == "chat":
                        if row["owner_name"]:
                            origin = "extension"
                        elif facts is not None:
                            origin = facts.chat_origin
                    session_owner = row["session_owner_name"]
                    if session_owner is None and row["owner_name"] and facts is not None:
                        session_owner = facts.session_owner_name
                    if (origin, session_owner) != (row["chat_origin"], row["session_owner_name"]):
                        connection.execute(
                            "UPDATE usage_calls SET chat_origin=?,session_owner_name=?,revision=? "
                            "WHERE id=? AND session_generation_id=? AND run_id IS ? "
                            "AND owner_name IS ? AND chat_origin IS ? AND session_owner_name IS ?",
                            (
                                origin,
                                session_owner,
                                _revision(connection),
                                row["id"],
                                row["session_generation_id"],
                                row["run_id"],
                                row["owner_name"],
                                row["chat_origin"],
                                row["session_owner_name"],
                            ),
                        )
                _import_cursor(connection, source_id, restore_id, cursor, name=_ATTRIBUTION_IMPORT)

            self.database.write(save)


async def _settled[Result](
    pending: asyncio.Task[Result],
) -> tuple[Result, asyncio.CancelledError | None]:
    """Wait for *pending* through any cancellation; return its result and that cancellation."""
    cancelled = None
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError as error:
            cancelled = error
    return pending.result(), cancelled

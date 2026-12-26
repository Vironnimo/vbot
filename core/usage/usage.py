"""One durable record per Model attempt, including work without a Session.

Callers start immediately before dispatch and finish before validating or
persisting the result. Cumulative reports replace counters; enrichment and
Session-history imports preserve call identity. Nothing follows Session
archive/deletion, and no prompts or generated content enter this database.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from core.database import Database, DatabaseError, DatabaseUnavailableError, open_database
from core.models.pricing import TokenPricing
from core.sessions import SessionAddress
from core.usage import _execution_totals
from core.usage._cache_retention import CacheProbe, LearnedProbe, PromptCacheRetention
from core.usage._calibration import InputEstimateCalibration, LearnedSample
from core.usage._chat_origin import ChatOrigin, RetainedUsageAttribution
from core.usage._failures import classify_failure
from core.usage._history_import import (
    UsageHistorySource,
    import_history,
    import_request_attribution,
)
from core.usage._repair import next_revision as _revision
from core.usage._request_usage import (
    TOKEN_COUNTERS,
    last_request_usage,
    normalize_request_usage,
    request_token_count,
)
from core.usage._schema import _COLUMNS, _INSERT_USAGE, usage_database_spec
from core.usage._usage_values import (
    _FLAGS,
    _encoded_usage,
    _small_usage_payload,
    _stored_usage,
    _usage_fields,
    merge_request_usage,
)
from core.utils.errors import FailureClass
from core.utils.ids import new_id
from core.utils.logging import get_logger
from core.utils.timestamps import utc_now_timestamp

if TYPE_CHECKING:
    from core.sessions import ChatSessionManager

READ_PAGE_SIZE = 1000
_LOGGER = get_logger("usage")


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
                _INSERT_USAGE,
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
            merged = merge_request_usage(
                _stored_usage(row["usage_json"]),
                incoming,
                call_id=call_id,
                model=row["model"],
                kind=row["kind"],
                pricing_lookup=self._pricing_lookup,
            )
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
                    *TOKEN_COUNTERS,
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
            import_history(self.database, sessions)
            import_request_attribution(self.database, sessions, page_size=READ_PAGE_SIZE)
            if self._protected_history is sessions:
                self._protected_history.set_usage_history_protection(False)
                self._protected_history = None
                _LOGGER.info("Session deletion resumed after Model Usage import")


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

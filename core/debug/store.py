"""Debug trace storage for vBot.

Provides ``DebugTraceStore``, which persists provider wire traces as
individual JSON files under ``<data_dir>/artifacts/debug/traces/`` with a
metadata-only ``index.json`` for fast listing and retention pruning.

Every store operation in the process runs on one dedicated trace thread, in
submission order. A save fsyncs two files, which takes seconds on a busy disk,
so the Event Loop only hands work to that thread: captures without waiting,
RPC reads and clears through the ``*_async`` methods.
"""

from __future__ import annotations

import json
import re
import shutil
import stat
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from core.debug._privacy import PRIVATE_FILE_MODE, debug_directory_exists, ensure_debug_directory
from core.storage.layout import DataDirectoryLayout
from core.utils.atomic import atomic_write_text
from core.utils.file_status import is_link_status, stat_or_none
from core.utils.logging import get_logger
from core.utils.surrogates import replace_lone_surrogates, without_lone_surrogates
from core.utils.timestamps import parse_timestamp
from core.utils.workers import OrderedWorker

_logger = get_logger("debug")

_TRACES_DIR_NAME = "traces"
_INDEX_FILE_NAME = "index.json"
_TRACE_ID_PATTERN = re.compile(r"^[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}$")
# Captures waiting for the trace thread each hold a complete request and
# response body; beyond this backlog new captures are dropped, not queued.
MAX_PENDING_CAPTURES = 32
# Traces of slow requests kept beside the configured limit.
SLOW_TRACES_PER_DAY = 20
SLOW_TRACE_RETENTION_DAYS = 14

# Adapters hold separate stores for the same files. One ordered thread keeps
# publication and cleanup atomic (another capture never mistakes an in-flight
# file for an orphan), orders an operator clear after earlier captures, and lets
# a listing observe every capture handed off before it.
_TRACE_THREAD = OrderedWorker(name="debug-traces")
# Trace files and the index are written compactly: nothing reads their layout.
_COMPACT = (",", ":")


@dataclass
class _LoadedIndex:
    """An index file as the trace thread last read or wrote it."""

    # ``(mtime_ns, size, inode)`` of the file, ``None`` while it is missing.
    stamp: tuple[int, int, int] | None
    entries: list[dict[str, Any]]
    # Orphan captures of this catalog were removed since it was read.
    swept: bool


# Index files by path, shared by every store of the process and touched only on
# the trace thread. A changed stamp means another writer (an operator, an older
# process) replaced the file: it is read again and its orphans are swept again.
_LOADED_INDEXES: dict[Path, _LoadedIndex] = {}


def _metadata_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Ambiguous metadata must never decide which captures get deleted."""
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate field in debug metadata")
    return data


def _capture_time(entry: dict[str, Any]) -> datetime:
    """Order captures by instant across ISO offset and fraction spellings."""
    try:
        return parse_timestamp(entry.get("timestamp", ""))
    except ValueError:
        # A damaged field must not reach the worker's error log.
        raise ValueError("Invalid debug capture timestamp") from None


def _slowest_by_day(entries: list[dict[str, Any]]) -> set[str]:
    """Return the trace ids of each recent UTC day's slowest requests."""
    oldest = datetime.now(UTC) - timedelta(days=SLOW_TRACE_RETENTION_DAYS)
    slow = [
        (entry["slow_ms"], _capture_time(entry).astimezone(UTC), entry["trace_id"])
        for entry in entries
        if entry.get("slow_ms") is not None
    ]
    days: Counter[object] = Counter()
    kept: set[str] = set()
    for _waited, captured, trace_id in sorted(slow, reverse=True):
        if captured > oldest and days[captured.date()] < SLOW_TRACES_PER_DAY:
            days[captured.date()] += 1
            kept.add(trace_id)
    return kept


def _temporary_json_stem(path: Path) -> str | None:
    """Return the target stem of an interrupted adjacent atomic JSON write."""
    parts = path.name.split(".")
    if (
        len(parts) == 5
        and parts[0] == ""
        and parts[2] == "json"
        and parts[4] == "tmp"
        and _TRACE_ID_PATTERN.fullmatch(parts[3])
    ):
        return parts[1]
    return None


async def drain_debug_traces() -> None:
    """Wait until every trace operation handed off so far has finished.

    Runtime shutdown awaits this so no handed-off capture is lost.
    """
    await _TRACE_THREAD.drain()


class InvalidTraceIdError(ValueError):
    """Raised when a trace id is not a canonical UUID4 hex value."""


@dataclass
class _TraceIndexEntry:
    """Metadata-only trace entry stored in index.json."""

    trace_id: str
    type: str
    timestamp: str
    provider_id: str
    model_id: str
    method: str
    url: str
    status_code: int | None
    duration_ms: int | None
    # How long the request waited for its first output, for an unusually slow one.
    slow_ms: int | None = None

    def __post_init__(self) -> None:
        strings = (self.trace_id, self.type, self.provider_id, self.model_id, self.method, self.url)
        if (
            not all(isinstance(value, str) for value in strings)
            or _TRACE_ID_PATTERN.fullmatch(self.trace_id) is None
            or any(
                value is not None and (type(value) is not int or value < 0)
                for value in (self.status_code, self.duration_ms, self.slow_ms)
            )
        ):
            raise ValueError("Debug trace index has an invalid entry")


class DebugTraceStore:
    """Persists and retrieves provider wire traces on the local filesystem.

    Traces are stored as individual JSON files under
    ``<data_dir>/artifacts/debug/traces/<trace_id>.json``. A metadata-only
    ``index.json`` in ``<data_dir>/artifacts/debug/`` enables fast listing without
    reading every trace file.  Oldest traces are pruned automatically
    after each write so their count never exceeds the configured limit.
    The slowest requests of each of the last days stay beside that limit.

    Args:
        data_dir: Absolute path to the vBot data directory
                  (e.g. ``~/.vbot``).  Traces live under
                  ``<data_dir>/artifacts/debug/``.
        trace_limit: Maximum number of traces to retain, or a callback to read
                     the current limit on the trace thread. Traces
                     exceeding this limit are deleted (oldest first)
                     after every ``save_trace()`` call.
        directory: An independent capture directory for a standalone writer.
    """

    def __init__(
        self,
        data_dir: str | Path,
        trace_limit: int | Callable[[], int],
        *,
        directory: Path | None = None,
    ) -> None:
        self._debug_dir = directory or DataDirectoryLayout(data_dir).debug
        self._traces_dir = self._debug_dir / _TRACES_DIR_NAME
        self._index_path = self._debug_dir / _INDEX_FILE_NAME
        self._trace_limit = trace_limit

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_data_dir(self) -> Path:
        """Return the directory containing this store's index and traces."""
        return self._debug_dir

    def save_trace(self, trace_id: str, trace_data: dict[str, Any]) -> None:
        """Persist a full trace and update the metadata index (blocking).

        Writes the complete *trace_data* payload to
        ``<data_dir>/artifacts/debug/traces/<trace_id>.json``, inserts a
        metadata-only entry into ``index.json``, and prunes the oldest
        traces when the total count exceeds the configured limit. Async code
        uses :meth:`save_trace_async` or :meth:`save_trace_in_background`.

        Args:
            trace_id: Unique identifier for this trace.
            trace_data: Full trace payload following the canonical shape in
                ``.vorch/domain-maps/debug.md``. Metadata is extracted from the
                nested ``request`` / ``response`` objects for the index entry.
        """
        trace_path = self._trace_path(trace_id)
        _TRACE_THREAD.call(partial(self._save, trace_path, trace_id, trace_data))

    async def save_trace_async(self, trace_id: str, trace_data: dict[str, Any]) -> None:
        """Event-Loop-safe :meth:`save_trace`; returns once the trace is published."""
        trace_path = self._trace_path(trace_id)
        await _TRACE_THREAD.call_async(partial(self._save, trace_path, trace_id, trace_data))

    def save_trace_in_background(
        self, trace_id: str, build_trace: Callable[[], dict[str, Any]]
    ) -> bool:
        """Hand one capture to the trace thread without waiting for its write.

        *build_trace* runs on the trace thread, after every earlier store
        operation, and returns the payload for :meth:`save_trace`. Failures are
        logged there, never raised. Returns ``False`` without saving when
        ``MAX_PENDING_CAPTURES`` captures are already waiting.
        """
        trace_path = self._trace_path(trace_id)

        def persist() -> None:
            try:
                self._save(trace_path, trace_id, build_trace())
            except Exception:
                _logger.warning("Failed to persist debug trace", exc_info=True)

        return _TRACE_THREAD.hand_off(persist, limit=MAX_PENDING_CAPTURES)

    def keep_slow_in_background(self, trace_ids: Sequence[str], waited_ms: int) -> None:
        """Keep these traces beside the configured limit, without waiting.

        They belong to a request that waited ``waited_ms`` for its first output.
        The slowest of a day stay; the others count as normal traces again. Runs
        after every capture handed off before, and logs a failure.
        """

        def persist() -> None:
            try:
                self._keep_slow(frozenset(trace_ids), waited_ms)
            except Exception:
                _logger.warning("Failed to keep slow debug traces", exc_info=True)

        _TRACE_THREAD.hand_off(persist, limit=MAX_PENDING_CAPTURES)

    def get_traces(self) -> list[dict[str, Any]]:
        """Return trace metadata from the index, newest first (blocking).

        Each entry contains only metadata fields: ``trace_id``, ``type``,
        ``timestamp``, ``provider_id``, ``model_id``, ``method``, ``url``,
        ``status_code``, ``duration_ms`` and, for a slow request, ``slow_ms``.
        The listing includes every capture handed off before the call.

        Returns:
            A list of index entries sorted by ``timestamp`` descending.
            Returns an empty list when ``index.json`` does not exist or
            cannot be parsed.
        """
        return _TRACE_THREAD.call(self._list)

    async def get_traces_async(self) -> list[dict[str, Any]]:
        """Event-Loop-safe :meth:`get_traces`."""
        return await _TRACE_THREAD.call_async(self._list)

    async def count_traces_async(self) -> int:
        """Count readable index entries after all earlier trace writes."""
        return await _TRACE_THREAD.call_async(lambda: len(self._listed_entries()))

    def get_trace(self, trace_id: str) -> dict[str, Any]:
        """Return the full trace JSON for *trace_id* (blocking).

        Args:
            trace_id: Unique identifier for the trace to retrieve.

        Returns:
            The complete trace data dictionary.

        Raises:
            InvalidTraceIdError: *trace_id* is not a canonical UUID4 hex value.
            FileNotFoundError: No trace file exists for *trace_id*.
        """
        trace_path = self._trace_path(trace_id)
        return _TRACE_THREAD.call(partial(self._read_trace, trace_path, trace_id))

    async def get_trace_async(self, trace_id: str) -> dict[str, Any]:
        """Event-Loop-safe :meth:`get_trace`; the id is validated before queueing."""
        trace_path = self._trace_path(trace_id)
        return await _TRACE_THREAD.call_async(partial(self._read_trace, trace_path, trace_id))

    def clear_all(self) -> None:
        """Delete all trace files and the metadata index (blocking)."""
        _TRACE_THREAD.call(self._clear)
        _logger.info("Cleared all debug traces and index")

    async def clear_all_async(self) -> None:
        """Event-Loop-safe :meth:`clear_all`, ordered after earlier captures."""
        await _TRACE_THREAD.call_async(self._clear)
        _logger.info("Cleared all debug traces and index")

    # ------------------------------------------------------------------
    # Trace-thread operations
    # ------------------------------------------------------------------

    def _save(self, trace_path: Path, trace_id: str, trace_data: dict[str, Any]) -> None:
        if trace_data.get("trace_id", trace_id) != trace_id:
            raise ValueError("Debug trace id does not match its filename")
        if "trace_id" not in trace_data:
            trace_data = {**trace_data, "trace_id": trace_id}
        _capture_time(trace_data)
        # A Provider's JSON can decode to a lone surrogate, which UTF-8 cannot
        # write; the capture keeps U+FFFD in its place instead of failing.
        trace_json = replace_lone_surrogates(
            json.dumps(trace_data, ensure_ascii=False, separators=_COMPACT)
        )
        request = trace_data.get("request") or {}
        response = trace_data.get("response") or {}
        entry = _TraceIndexEntry(
            trace_id=trace_id,
            type=trace_data.get("type", ""),
            timestamp=trace_data.get("timestamp", ""),
            provider_id=trace_data.get("provider_id", ""),
            model_id=trace_data.get("model_id", ""),
            method=request.get("method", ""),
            url=request.get("url", ""),
            status_code=response.get("status_code"),
            duration_ms=trace_data.get("duration_ms"),
        )

        self._ensure_directories()
        catalog = self._catalog()
        if not catalog.swept:
            # Captures and temporary files an interrupted earlier save left.
            self._remove_unindexed_files(catalog.entries)
            catalog.swept = True
        entries = [item for item in catalog.entries if item.get("trace_id") != trace_id]
        entries.append(without_lone_surrogates(asdict(entry)))
        retained = self._retained(entries)
        pruned = {item["trace_id"] for item in entries} - {item["trace_id"] for item in retained}
        try:
            atomic_write_text(trace_path, trace_json, mode=PRIVATE_FILE_MODE)
            self._write_index(retained)
        except OSError:
            # The next operation reads the index again and sweeps what this
            # save may have left.
            _LOADED_INDEXES.pop(self._index_path, None)
            # Re-read publication state: a directory fsync can fail after
            # replacement already committed the new index.
            try:
                published = self._read_index()
                if published is not None:
                    self._remove_unindexed_files(published)
            except OSError, ValueError:
                _logger.warning("Failed to remove unindexed debug traces", exc_info=True)
            raise
        # Should checking the published file fail, the previous catalog stays
        # and no longer matches it: the next operation reads it and sweeps.
        try:
            _LOADED_INDEXES[self._index_path] = _LoadedIndex(self._index_stamp(), retained, True)
            for pruned_id in pruned:
                self._trace_path(pruned_id).unlink(missing_ok=True)
        except OSError:
            # Publication succeeded, but a transient sharing lock can leave
            # a pruned capture behind. Reconcile those orphans on the next save.
            _LOADED_INDEXES.pop(self._index_path, None)
            raise

    def _keep_slow(self, trace_ids: frozenset[str], waited_ms: int) -> None:
        entries = self._catalog().entries
        if not any(entry["trace_id"] in trace_ids for entry in entries):
            return
        # Only marks: the next save applies the retention to the new marks.
        marked = [
            {**entry, "slow_ms": waited_ms} if entry["trace_id"] in trace_ids else entry
            for entry in entries
        ]
        swept = self._catalog().swept
        _LOADED_INDEXES.pop(self._index_path, None)
        self._write_index(marked)
        _LOADED_INDEXES[self._index_path] = _LoadedIndex(self._index_stamp(), marked, swept)

    def _listed_entries(self) -> list[dict[str, Any]]:
        try:
            return self._catalog().entries
        except OSError, ValueError:
            _logger.warning("Debug trace index is unreadable; traces left unchanged")
            return []

    def _list(self) -> list[dict[str, Any]]:
        # The last published capture wins a tie, just as it does in retention.
        entries = [dict(entry) for entry in reversed(self._listed_entries())]
        entries.sort(key=_capture_time, reverse=True)
        return entries

    def _read_trace(self, trace_path: Path, trace_id: str) -> dict[str, Any]:
        if not debug_directory_exists(self._debug_dir) or not debug_directory_exists(
            self._traces_dir
        ):
            raise FileNotFoundError(f"Debug trace not found: {trace_id}")
        status = stat_or_none(trace_path, follow_symlinks=False)
        if status is None:
            raise FileNotFoundError(f"Debug trace not found: {trace_id}")
        if is_link_status(status) or not stat.S_ISREG(status.st_mode):
            raise ValueError("Debug trace must be a regular file")
        with open(trace_path, encoding="utf-8") as file:
            data = json.load(file, object_pairs_hook=_metadata_object)
        if not isinstance(data, dict) or data.get("trace_id") != trace_id:
            raise ValueError("Debug trace does not match its filename")
        return data

    def _clear(self) -> None:
        _LOADED_INDEXES.pop(self._index_path, None)
        if not debug_directory_exists(self._debug_dir):
            return
        status = stat_or_none(self._traces_dir, follow_symlinks=False)
        if status is not None:
            if is_link_status(status):
                if stat.S_ISDIR(status.st_mode):  # Windows junction
                    self._traces_dir.rmdir()
                else:
                    self._traces_dir.unlink()
            else:
                shutil.rmtree(self._traces_dir)
        self._remove_index_temporaries()
        self._index_path.unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _ensure_directories(self) -> None:
        """Create the debug and traces directories if they do not exist."""
        ensure_debug_directory(self._traces_dir)

    def _trace_path(self, trace_id: str) -> Path:
        """Return the trace path after validating its canonical UUID4 hex id."""
        if not isinstance(trace_id, str) or _TRACE_ID_PATTERN.fullmatch(trace_id) is None:
            raise InvalidTraceIdError("Invalid debug trace id")
        return self._traces_dir / f"{trace_id}.json"

    def _catalog(self) -> _LoadedIndex:
        """The current index entries, read from disk only after the file changed.

        Raises like :meth:`_read_index` for an unusable index, and with the
        error of checking the file (for example a denied ``stat``).
        """
        loaded = _LOADED_INDEXES.get(self._index_path)
        stamp = self._index_stamp()
        if loaded is not None and loaded.stamp == stamp:
            return loaded
        _LOADED_INDEXES.pop(self._index_path, None)
        loaded = _LoadedIndex(stamp, self._read_index() or [], swept=False)
        _LOADED_INDEXES[self._index_path] = loaded
        return loaded

    def _index_stamp(self) -> tuple[int, int, int] | None:
        if not debug_directory_exists(self._debug_dir):
            return None
        status = stat_or_none(self._index_path, follow_symlinks=False)
        if status is None:
            return None
        if is_link_status(status) or not stat.S_ISREG(status.st_mode):
            raise ValueError("Debug trace index must be a regular file")
        return (status.st_mtime_ns, status.st_size, status.st_ino)

    def _read_index(self) -> list[dict[str, Any]] | None:
        """Read the complete index; only a missing file returns ``None``.

        An unreadable or malformed index cannot authorize orphan cleanup or
        retention: a valid capture may belong to an entry we could not read.
        """
        try:
            with self._index_path.open(encoding="utf-8") as file:
                data = json.load(file, object_pairs_hook=_metadata_object)
        except FileNotFoundError:
            return None
        except RecursionError as error:
            raise ValueError("Debug trace index exceeds the JSON decoder limit") from error
        if not isinstance(data, list):
            raise ValueError("Debug trace index has an invalid format")
        seen: set[str] = set()
        for entry in data:
            try:
                item = _TraceIndexEntry(**entry)
            except TypeError:
                raise ValueError("Debug trace index has an invalid format") from None
            _capture_time(entry)
            if item.trace_id in seen or without_lone_surrogates(entry) is not entry:
                raise ValueError("Debug trace index has an invalid format")
            seen.add(item.trace_id)
        return data

    def _write_index(self, entries: list[dict[str, Any]]) -> None:
        """Write the index entries to disk."""
        self._ensure_directories()
        atomic_write_text(
            self._index_path,
            json.dumps(entries, ensure_ascii=False, separators=_COMPACT),
            mode=PRIVATE_FILE_MODE,
        )

    def _retained(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return the slowest requests of recent days and the newest other entries.

        Files are removed only after the replacement index is published.
        """
        limit = self._trace_limit() if callable(self._trace_limit) else self._trace_limit
        if limit <= 0:
            return entries
        slow = _slowest_by_day(entries)
        others = [entry for entry in entries if entry["trace_id"] not in slow]
        if len(others) > limit:
            others.sort(key=_capture_time)
            others = others[-limit:]
        kept = slow | {entry["trace_id"] for entry in others}
        return [entry for entry in entries if entry["trace_id"] in kept]

    def _remove_index_temporaries(self) -> None:
        for path in self._debug_dir.iterdir():
            if _temporary_json_stem(path) == self._index_path.stem:
                path.unlink(missing_ok=True)

    def _remove_unindexed_files(self, entries: list[dict[str, Any]]) -> None:
        """Remove orphan/pruned captures and interrupted atomic-write remnants."""
        self._remove_index_temporaries()
        retained = {f"{entry['trace_id']}.json" for entry in entries}
        for path in self._traces_dir.iterdir():
            is_trace = path.suffix == ".json" and _TRACE_ID_PATTERN.fullmatch(path.stem)
            is_temporary = _TRACE_ID_PATTERN.fullmatch(_temporary_json_stem(path) or "")
            if (is_trace and path.name not in retained) or is_temporary:
                path.unlink(missing_ok=True)

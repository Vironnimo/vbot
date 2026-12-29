"""Disposable Session search index and its canonical coverage proof."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from compression import zstd
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from functools import partial
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING

from core.database import DISPOSABLE, Database, DatabaseCorruptError, DatabaseError, DatabaseSpec
from core.database._connections import connect_tracked
from core.database.disposable import DisposableDatabase, projection_failure
from core.database.errors import DatabaseUnavailableError
from core.database.spec import APPLICATION_IDS
from core.sessions._io import _read_patience, session_worker_job
from core.sessions._search_events import SearchSource, release_changes, source_state
from core.sessions._search_postings import (
    INDEX_TOKENIZERS,
    SearchDocument,
    index_payloads,
    rank_totals_digest,
    verify_postings,
)
from core.sessions._store_compression import decode_payload
from core.sessions._store_search import SEARCH_INDEX_SCHEMA, SearchIndexView
from core.sessions._store_values import _LOGGER
from core.sessions.errors import FtsHealth, SessionStoreCorruptError
from core.sessions.schema import (
    FTS_COMPLETED_HIGH_WATER_KEY,
    FTS_DEGRADED_REASON_KEY,
    FTS_GENERATION_KEY,
    FTS_MEMBERSHIP_SQL,
    FTS_STALE_KEY,
    FTS_STORAGE_VERSION_KEY,
    FTS_TABLE,
    FTS_TARGET_HIGH_WATER_KEY,
    FTS_TRIGRAM_CONTENT_SQL,
    FTS_TRIGRAM_TABLE,
    FTS_TRIGRAM_VIEW,
    FTS_VIEW,
)
from core.utils.file_lock import acquire_file_lock, release_file_lock
from core.utils.file_status import is_file_strict

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage

INDEX_VERSION = 3
_APPLICATION_ID = APPLICATION_IDS["session_search"]
_BATCH_SIZE = 256
_BATCH_TEXT_BYTES = 2 * 1024 * 1024
_RETRY_SECONDS = 1.0
_MAX_RETRY_SECONDS = 30.0
_WRITE_PATIENCE_SECONDS = 0.25
_SHUTDOWN_JOIN_SECONDS = 2.0
_LEASE_TIMEOUT_SECONDS = 20.0
_END_OF_REVISION = 2**63 - 1

_SCHEMA = """
CREATE TABLE search_projection (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    state_json TEXT NOT NULL
) STRICT;
CREATE TABLE search_document_fingerprints (
    entry_key INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL,
    trigram INTEGER NOT NULL
) STRICT;
"""


@dataclass(frozen=True)
class _Projection:
    history_id: str
    generation: str
    has_trigram: bool
    target: int
    scanned: int
    base_revision: int
    delta_revision: int
    delta_entry: int
    revision: int | None = None
    token: str = ""
    standard_rank_revision: str | None = None
    trigram_rank_revision: str | None = None
    standard_rank_totals: str | None = None
    trigram_rank_totals: str | None = None

    def covers(self, source: SearchSource, history_id: str) -> bool:
        return (
            self.history_id == history_id
            and self.revision == source.revision
            and self.token == source.token
        )

    def view(self) -> SearchIndexView:
        return SearchIndexView(
            self.has_trigram,
            self.standard_rank_revision or self.generation,
            self.trigram_rank_revision or self.generation if self.has_trigram else None,
        )


@dataclass(frozen=True)
class _DamageRequest:
    generation: str | None


def search_index_path(session_path: Path) -> Path:
    return session_path.with_name("session-search.db")


def _index_spec(path: Path) -> DatabaseSpec:
    return DatabaseSpec(
        name="session_search",
        path=path,
        profile=DISPOSABLE,
        application_id=_APPLICATION_ID,
        format_generation=1,
        projection_version=INDEX_VERSION,
        schema_sql=_SCHEMA,
        after_open=_ensure_tables,
    )


def _table_exists(connection: sqlite3.Connection, table: str, *, schema: str = "main") -> bool:
    return (
        connection.execute(
            f"SELECT 1 FROM {schema}.sqlite_schema WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
        is not None
    )


def _ensure_tables(connection: sqlite3.Connection) -> None:
    state = _read_projection(connection)
    standard = _table_exists(connection, FTS_TABLE)
    trigram = _table_exists(connection, FTS_TRIGRAM_TABLE)
    if state is not None and (not standard or trigram != state.has_trigram):
        raise DatabaseCorruptError("Session search index tables are incomplete")
    if standard:
        return
    connection.execute("BEGIN IMMEDIATE")
    try:
        for table, tokenizer in INDEX_TOKENIZERS:
            try:
                connection.execute(
                    f"CREATE VIRTUAL TABLE {table} USING fts5(content, search_text, "
                    f"content='', contentless_delete=1, tokenize='{tokenizer}')"
                )
            except sqlite3.OperationalError as exc:
                if table == FTS_TABLE or "no such tokenizer" not in str(exc).casefold():
                    raise
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def _read_projection(connection: sqlite3.Connection, *, schema: str = "main") -> _Projection | None:
    row = connection.execute(
        f"SELECT state_json FROM {schema}.search_projection WHERE singleton = 1"
    ).fetchone()
    if row is None:
        return None
    try:
        state = _Projection(**json.loads(row[0]))
        if (
            type(state.has_trigram) is not bool
            or not isinstance(state.generation, str)
            or not state.generation
            or not isinstance(state.history_id, str)
            or not state.history_id
            or not isinstance(state.token, str)
            or not all(
                value is None or (isinstance(value, str) and bool(value))
                for value in (state.standard_rank_revision, state.trigram_rank_revision)
            )
            or not all(
                type(value) is int and 0 <= value <= _END_OF_REVISION
                for value in (
                    state.target,
                    state.scanned,
                    state.base_revision,
                    state.delta_revision,
                    state.delta_entry,
                )
            )
            or state.scanned > state.target
            or state.delta_revision < state.base_revision
            or not isinstance(state.standard_rank_totals, str)
            or (state.has_trigram and not isinstance(state.trigram_rank_totals, str))
            or (
                state.revision is not None
                and (
                    type(state.revision) is not int
                    or state.revision != state.base_revision
                    or state.revision != state.delta_revision
                    or state.delta_entry != _END_OF_REVISION
                    or state.scanned != state.target
                )
            )
        ):
            raise ValueError("invalid projection state")
        return state
    except (TypeError, ValueError, RecursionError) as exc:
        raise DatabaseCorruptError("Session search coverage record is malformed") from exc


def _save_projection(connection: sqlite3.Connection, state: _Projection) -> _Projection:
    if state.standard_rank_totals is None or (
        state.has_trigram and state.trigram_rank_totals is None
    ):
        # FTS5 flushes pending index changes at a savepoint. Capture the native
        # averages before the same outer transaction publishes this revision.
        connection.execute("SAVEPOINT session_rank_totals")
        connection.execute("RELEASE session_rank_totals")
        if state.standard_rank_totals is None:
            state = replace(state, standard_rank_totals=rank_totals_digest(connection, FTS_TABLE))
        if state.has_trigram and state.trigram_rank_totals is None:
            state = replace(
                state, trigram_rank_totals=rank_totals_digest(connection, FTS_TRIGRAM_TABLE)
            )
    connection.execute(
        "INSERT OR REPLACE INTO search_projection (singleton, state_json) VALUES (1, ?)",
        (json.dumps(asdict(state), separators=(",", ":")),),
    )
    return state


def _history_high_water(connection: sqlite3.Connection) -> int:
    row = connection.execute("SELECT seq FROM sqlite_sequence WHERE name = 'entries'").fetchone()
    return 0 if row is None else int(row[0])


def _message_is_searchable(message: ChatMessage) -> bool:
    from core.sessions.search_content import message_is_searchable

    return message_is_searchable(message)


def drop_legacy_search(connection: sqlite3.Connection) -> int:
    """Remove only the old embedded disposable search objects during offline compaction."""
    objects = (
        ("TABLE", FTS_TRIGRAM_TABLE),
        ("VIEW", FTS_TRIGRAM_VIEW),
        ("TABLE", FTS_TABLE),
        ("VIEW", FTS_VIEW),
        ("TABLE", "entries_fts_folded"),
    )
    removed = 0
    for kind, name in objects:
        if connection.execute("SELECT 1 FROM sqlite_schema WHERE name = ?", (name,)).fetchone():
            connection.execute(f"DROP {kind} {name}")
            removed += 1
    keys = (
        FTS_STALE_KEY,
        FTS_STORAGE_VERSION_KEY,
        FTS_GENERATION_KEY,
        FTS_DEGRADED_REASON_KEY,
        FTS_TARGET_HIGH_WATER_KEY,
        FTS_COMPLETED_HIGH_WATER_KEY,
        f"{FTS_TABLE}_rank_revision",
        f"{FTS_TRIGRAM_TABLE}_rank_revision",
    )
    removed += connection.execute(
        "DELETE FROM store_meta WHERE key IN (SELECT value FROM json_each(?))", (json.dumps(keys),)
    ).rowcount
    return removed


def _reset(
    connection: sqlite3.Connection, history_id: str, source: SearchSource, target: int
) -> _Projection:
    trigram = _table_exists(connection, FTS_TRIGRAM_TABLE)
    connection.execute(f"INSERT INTO {FTS_TABLE} ({FTS_TABLE}) VALUES ('delete-all')")
    if trigram:
        connection.execute(
            f"INSERT INTO {FTS_TRIGRAM_TABLE} ({FTS_TRIGRAM_TABLE}) VALUES ('delete-all')"
        )
    connection.execute("DELETE FROM search_document_fingerprints")
    state = _Projection(
        history_id,
        uuid.uuid4().hex,
        trigram,
        target,
        0,
        source.revision,
        source.revision,
        _END_OF_REVISION,
    )
    return _save_projection(connection, state)


type _TextRow = tuple[str | None, str | None, bool]


_READ_TEXT = (
    "SELECT t.content, t.content_zstd, t.search_text, "
    f"({FTS_TRIGRAM_CONTENT_SQL}) FROM entries AS e "
    "LEFT JOIN entry_text AS t ON t.entry_key = e.entry_key "
    f"WHERE e.entry_key = ? AND ({FTS_MEMBERSHIP_SQL})"
)


def _rows(connection: sqlite3.Connection, keys: list[int]) -> tuple[list[int], dict[int, _TextRow]]:
    processed: list[int] = []
    rows: dict[int, _TextRow] = {}
    text_bytes = 0
    for key in keys:
        if text_bytes >= _BATCH_TEXT_BYTES:
            break
        row = connection.execute(_READ_TEXT, (key,)).fetchone()
        if row is not None:
            text, frame, search_text, trigram = row
            search_bytes = len(search_text or "") * (
                4 if search_text and not search_text.isascii() else 1
            )
            if frame is not None and rows:
                # Defer a frame that cannot fit before expanding it. The full
                # decoder still validates it when that entry is processed.
                try:
                    frame_size = zstd.get_frame_info(frame).decompressed_size
                except zstd.ZstdError:
                    frame_size = None
                if (
                    frame_size is not None
                    and text_bytes + frame_size + search_bytes > _BATCH_TEXT_BYTES
                ):
                    break
            content = decode_payload(text, frame)
            # Allow one large entry to make progress while bounding batches of
            # smaller decoded entries. Use a conservative Unicode memory size.
            content_bytes = len(content or "") * (4 if content and not content.isascii() else 1)
            size = content_bytes + search_bytes
            if rows and text_bytes + size > _BATCH_TEXT_BYTES:
                break
            text_bytes += size
            rows[key] = (content, search_text, bool(trigram))
        processed.append(key)
    return processed, rows


def _document_fingerprint(content: str | None, search_text: str | None) -> str:
    digest = hashlib.sha256()
    for field in (content, search_text):
        if field is None:
            digest.update(b"\x00")
        else:
            data = field.encode()
            digest.update(b"\x01")
            digest.update(len(data).to_bytes(8, "big"))
            digest.update(data)
    return digest.hexdigest()


def _apply_rows(
    connection: sqlite3.Connection,
    keys: list[int],
    rows: dict[int, tuple[str | None, str | None, bool]],
    state: _Projection,
) -> _Projection:
    old = {
        int(key): (digest, bool(trigram))
        for key, digest, trigram in connection.execute(
            "SELECT entry_key, sha256, trigram FROM search_document_fingerprints "
            "WHERE entry_key IN (SELECT value FROM json_each(?))",
            (json.dumps(keys),),
        )
    }
    standard_changed = trigram_changed = False
    for key in keys:
        row = rows.get(key)
        previous = old.get(key)
        fingerprint = None
        if row is not None:
            content, search_text, trigram = row
            fingerprint = (
                _document_fingerprint(content, search_text),
                trigram and state.has_trigram,
            )
        if fingerprint == previous:
            continue
        if previous is not None:
            connection.execute(f"DELETE FROM {FTS_TABLE} WHERE rowid = ?", (key,))
            if previous[1]:
                connection.execute(f"DELETE FROM {FTS_TRIGRAM_TABLE} WHERE rowid = ?", (key,))
                trigram_changed = True
            connection.execute(
                "DELETE FROM search_document_fingerprints WHERE entry_key = ?", (key,)
            )
        if fingerprint is not None and row is not None:
            content, search_text, _ = row
            tokens, trigrams = index_payloads(key, content, search_text)
            connection.execute(
                f"INSERT INTO {FTS_TABLE} (rowid, content, search_text) VALUES (?, ?, ?)", tokens
            )
            if fingerprint[1]:
                connection.execute(
                    f"INSERT INTO {FTS_TRIGRAM_TABLE} (rowid, content, search_text) "
                    "VALUES (?, ?, ?)",
                    trigrams,
                )
                trigram_changed = True
            connection.execute(
                "INSERT INTO search_document_fingerprints (entry_key, sha256, trigram) "
                "VALUES (?, ?, ?)",
                (key, *fingerprint),
            )
        standard_changed = True
    if standard_changed:
        state = replace(state, standard_rank_revision=uuid.uuid4().hex, standard_rank_totals=None)
    if trigram_changed:
        state = replace(state, trigram_rank_revision=uuid.uuid4().hex, trigram_rank_totals=None)
    return state


def _write_batch(
    connection: sqlite3.Connection,
    keys: list[int],
    rows: dict[int, tuple[str | None, str | None, bool]],
    state: _Projection,
) -> _Projection:
    if rank_totals_digest(connection, FTS_TABLE) != state.standard_rank_totals or (
        state.has_trigram
        and rank_totals_digest(connection, FTS_TRIGRAM_TABLE) != state.trigram_rank_totals
    ):
        raise DatabaseCorruptError("Session search rank totals changed outside the projection")
    return _save_projection(connection, _apply_rows(connection, keys, rows, state))


@contextmanager
def _read_source(canonical: Database) -> Iterator[sqlite3.Connection]:
    try:
        with canonical.read(admission_patience_s=_read_patience()) as connection:
            yield connection
    except SessionStoreCorruptError:
        raise
    except (OSError, sqlite3.Error, DatabaseError) as exc:
        # A bad canonical payload cannot be repaired by throwing away the
        # verified disposable prefix. Keep that progress for a later retry.
        raise DatabaseUnavailableError(
            "the canonical Session search source is unavailable"
        ) from exc


def _batches(
    canonical: Database, derived: Database, history_id: str, stopped: Callable[[], bool]
) -> None:
    with derived.read() as connection:
        state = _read_projection(connection)
    while not stopped():
        with _read_source(canonical) as connection:
            source = source_state(connection)
            if state is not None and state.covers(source, history_id):
                return
            if (
                state is None
                or state.history_id != history_id
                or state.base_revision < source.floor
                or state.delta_revision > source.revision
                or (state.revision == source.revision and state.token != source.token)
            ):
                reset_target = _history_high_water(connection)
                keys: list[int] = []
                rows: dict[int, tuple[str | None, str | None, bool]] = {}
                next_state = None
            else:
                reset_target = None
                if state.scanned < state.target:
                    keys = [
                        int(row[0])
                        for row in connection.execute(
                            "SELECT entry_key FROM entries WHERE entry_key > ? AND entry_key <= ? "
                            "ORDER BY entry_key LIMIT ?",
                            (state.scanned, state.target, _BATCH_SIZE),
                        )
                    ]
                    keys, rows = _rows(connection, keys)
                    next_state = replace(state, scanned=keys[-1] if keys else state.target)
                else:
                    changes = list(
                        connection.execute(
                            "SELECT revision, entry_key FROM search_source_changes "
                            "WHERE (revision, entry_key) > (?, ?) "
                            "ORDER BY revision, entry_key LIMIT ?",
                            (state.delta_revision, state.delta_entry, _BATCH_SIZE),
                        )
                    )
                    keys, rows = _rows(connection, [int(row[1]) for row in changes])
                    if changes:
                        last = changes[len(keys) - 1]
                        next_state = replace(
                            state,
                            revision=None,
                            delta_revision=int(last[0]),
                            delta_entry=int(last[1]),
                        )
                    else:
                        next_state = replace(
                            state,
                            revision=source.revision,
                            token=source.token,
                            base_revision=source.revision,
                            delta_revision=source.revision,
                            delta_entry=_END_OF_REVISION,
                        )
        if stopped():
            return
        if reset_target is not None:
            state = derived.write(
                partial(_reset, history_id=history_id, source=source, target=reset_target),
                patience_s=_WRITE_PATIENCE_SECONDS,
            )
            continue
        assert next_state is not None
        state = derived.write(
            partial(_write_batch, keys=keys, rows=rows, state=next_state),
            patience_s=_WRITE_PATIENCE_SECONDS,
        )
        if state.revision is not None and state.revision > source.floor:
            revision = state.revision
            try:
                canonical.write(
                    partial(release_changes, revision=revision),
                    patience_s=_WRITE_PATIENCE_SECONDS,
                )
            except (OSError, sqlite3.Error, DatabaseError) as exc:
                # The matching sidecar certificate already committed. Keeping
                # older integer events is safe until a later transaction prunes.
                _LOGGER.debug("Could not prune Session search events (%s)", type(exc).__name__)


def _index_format(connection: sqlite3.Connection, schema: str) -> bool:
    app = connection.execute(f"PRAGMA {schema}.application_id").fetchone()
    if app is None or app[0] != _APPLICATION_ID:
        return False
    row = connection.execute(
        f"SELECT value FROM {schema}.kernel_meta WHERE key = 'projection_version'"
    ).fetchone()
    return row is not None and row[0] == str(INDEX_VERSION)


def _attached_projection(connection: sqlite3.Connection, history_id: str) -> _Projection | None:
    source = source_state(connection)
    if not _index_format(connection, SEARCH_INDEX_SCHEMA):
        return None
    state = _read_projection(connection, schema=SEARCH_INDEX_SCHEMA)
    if state is None or not state.covers(source, history_id):
        return None
    return state


def _coverage_documents(canonical: sqlite3.Connection) -> Iterator[SearchDocument]:
    for key, text, frame, search_text, trigram in canonical.execute(
        "SELECT e.entry_key, t.content, t.content_zstd, t.search_text, "
        f"({FTS_TRIGRAM_CONTENT_SQL}) FROM entries AS e "
        "LEFT JOIN entry_text AS t ON t.entry_key = e.entry_key "
        f"WHERE {FTS_MEMBERSHIP_SQL} ORDER BY e.entry_key"
    ):
        yield int(key), decode_payload(text, frame), search_text, bool(trigram)


def _coverage(
    canonical: sqlite3.Connection, derived: sqlite3.Connection, state: _Projection
) -> bool:
    tables = [FTS_TABLE, FTS_TRIGRAM_TABLE] if state.has_trigram else [FTS_TABLE]
    # Missing FTS5 tables (including shadow tables) are proved damage. Detect
    # them before a failed coverage query can look like a transient read error.
    required = {
        table + suffix
        for table in tables
        for suffix in ("", "_data", "_idx", "_docsize", "_config")
    }
    required.add("search_document_fingerprints")
    if not required.issubset(
        name for (name,) in derived.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
    ):
        return False
    keys = (
        (key, _document_fingerprint(content, search_text), trigram and state.has_trigram)
        for key, content, search_text, trigram in _coverage_documents(canonical)
    )
    projected = derived.execute(
        "SELECT entry_key, sha256, trigram FROM search_document_fingerprints ORDER BY entry_key"
    )
    for key, stored in zip_longest(keys, projected):
        if key != stored:
            return False
    for table in tables:
        where = "WHERE trigram = 1 " if table == FTS_TRIGRAM_TABLE else ""
        expected = derived.execute(
            f"SELECT entry_key FROM search_document_fingerprints {where}ORDER BY entry_key"
        )
        actual = derived.execute(f"SELECT id FROM {table}_docsize ORDER BY id")
        if any(left != right for left, right in zip_longest(expected, actual)):
            return False
    return verify_postings(
        derived,
        _coverage_documents(canonical),
        has_trigram=state.has_trigram,
        standard_rank_totals=state.standard_rank_totals,
        trigram_rank_totals=state.trigram_rank_totals,
    )


def fts_health(
    canonical: sqlite3.Connection,
    path: Path,
    history_id: str,
    *,
    verify_coverage: bool = False,
) -> FtsHealth:
    if not _table_exists(canonical, "search_source_state"):
        return FtsHealth("rebuilding", "Session search index has not been built")
    source = source_state(canonical)
    try:
        if not is_file_strict(path):
            return FtsHealth(
                "rebuilding",
                "Session search index has not been built",
                target_high_water=source.revision,
            )
        with closing(connect_tracked(path, readonly=True, timeout=0)) as derived:
            try:
                derived.execute("BEGIN")
                if not _index_format(derived, "main"):
                    return FtsHealth(
                        "degraded",
                        "Session search index format is unsupported",
                        target_high_water=source.revision,
                    )
                state = _read_projection(derived)
            except (sqlite3.Error, DatabaseError) as exc:
                if projection_failure(exc) != "rebuild":
                    raise
                return FtsHealth(
                    "degraded",
                    "Session search index metadata is damaged",
                    target_high_water=source.revision,
                )
            if state is None:
                return FtsHealth(
                    "rebuilding", "Session search is building", target_high_water=source.revision
                )
            if not state.covers(source, history_id):
                return FtsHealth(
                    "rebuilding",
                    "Session search is catching up",
                    state.generation,
                    source.revision,
                    state.base_revision,
                )
            if verify_coverage and not _coverage(canonical, derived, state):
                return FtsHealth(
                    "degraded",
                    "Session search coverage disagrees with canonical entries",
                    state.generation,
                    source.revision,
                    state.revision,
                )
            return FtsHealth(
                "healthy",
                generation=state.generation,
                target_high_water=source.revision,
                completed_high_water=state.revision,
            )
    except SessionStoreCorruptError:
        raise
    except OSError, sqlite3.Error, DatabaseError:
        return FtsHealth(
            "unavailable", "Session search index is unavailable", target_high_water=source.revision
        )


class SearchIndex:
    """One Session store's background projection worker and transient read proof."""

    def __init__(self, canonical: Database, *, maintain: bool) -> None:
        self.path = search_index_path(canonical.path)
        self.history_id = f"{canonical.database_id}:{canonical.restore_id or ''}"
        self._canonical = canonical
        self._maintain = maintain
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._damage_request: _DamageRequest | None = None
        self._thread: threading.Thread | None = None
        # Repair a repeated projection fault only once in this process.
        self._repairs: set[tuple[str, str]] = set()

    def kick(self) -> None:
        if not self._maintain or self._stop.is_set():
            return
        with self._lock:
            if self._stop.is_set():
                return
            self._wake.set()
            if self._thread is None:
                thread = threading.Thread(target=self._follow, name="session-search", daemon=True)
                try:
                    thread.start()
                except RuntimeError as exc:
                    _LOGGER.warning(
                        "Session search worker could not start (%s)", type(exc).__name__
                    )
                else:
                    self._thread = thread

    def close(self) -> None:
        with self._lock:
            self._stop.set()
            self._wake.set()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=_SHUTDOWN_JOIN_SECONDS)

    def mark_damaged(self, generation: str | None = None) -> None:
        with self._lock:
            if self._damage_request is None or (
                self._damage_request.generation is not None
                and self._damage_request.generation != generation
            ):
                self._damage_request = _DamageRequest(generation)
        self.kick()

    def trusts(self, generation: str | None) -> bool:
        with self._lock:
            request = self._damage_request
        return request is None or (
            request.generation is not None and request.generation != generation
        )

    def confirm(self, generation: str) -> None:
        """A new explicit proof can withdraw a pending repair of the same generation."""
        with self._lock:
            if self._damage_request is not None and self._damage_request.generation == generation:
                self._damage_request = None

    def view(
        self, connection: sqlite3.Connection, trusted: Callable[[str], bool]
    ) -> SearchIndexView | None:
        state = _attached_projection(connection, self.history_id)
        if state is None:
            return None
        if not trusted(state.generation):
            self.mark_damaged(state.generation)
            return None
        return state.view() if self.trusts(state.generation) else None

    def _follow(self) -> None:
        catch_up = session_worker_job(self.reconcile, wait=False)
        retry = 0.0
        while not self._stop.is_set():
            if retry:
                self._stop.wait(timeout=retry)
            else:
                self._wake.wait()
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                catch_up()
                retry = 0.0
            except (OSError, DatabaseError, sqlite3.Error) as exc:
                if self._stop.is_set():
                    return
                if not retry:
                    _LOGGER.warning(
                        "Session search index could not catch up (%s)", type(exc).__name__
                    )
                retry = min(_MAX_RETRY_SECONDS, max(_RETRY_SECONDS, retry * 2))

    @contextmanager
    def _lease(self, *, wait: bool) -> Iterator[None]:
        deadline = time.monotonic() + (_LEASE_TIMEOUT_SECONDS if wait else 0)
        with self.path.with_suffix(".lock").open("a+b") as lock:
            while True:
                try:
                    acquire_file_lock(lock.fileno())
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline or self._stop.wait(0.05):
                        raise DatabaseUnavailableError(
                            "Session search is indexing in another process"
                        ) from exc
            try:
                yield
            finally:
                release_file_lock(lock.fileno())

    def reconcile(self, *, wait: bool = True) -> None:
        """Build or advance in bounded batches, preserving progress across process loss."""
        if not self._maintain or self._stop.is_set():
            return
        with self._lease(wait=wait):
            candidate = DisposableDatabase(_index_spec(self.path))
            try:
                self._repair_requested_index(candidate)
                try:
                    _batches(self._canonical, candidate.get(), self.history_id, self._stop.is_set)
                except SessionStoreCorruptError:
                    raise
                except (DatabaseError, sqlite3.Error) as exc:
                    signature = (type(exc).__qualname__, str(exc))
                    if projection_failure(exc) != "rebuild" or signature in self._repairs:
                        raise
                    if len(self._repairs) >= 16:
                        raise
                    candidate.discard()
                    self._repairs.add(signature)
                    _batches(self._canonical, candidate.get(), self.history_id, self._stop.is_set)
            finally:
                candidate.close()

    def _repair_requested_index(self, candidate: DisposableDatabase) -> None:
        with self._lock:
            request = self._damage_request
        if request is None:
            return
        generation = request.generation
        if generation is None:
            candidate.discard()
        else:
            # A late diagnostic may describe a generation that a different
            # holder of the lease has already replaced.
            with candidate.get().read() as connection:
                state = _read_projection(connection)
            if state is not None and state.generation == generation:
                candidate.discard()
        with self._lock:
            if self._damage_request is request:
                self._damage_request = None

"""Canonical Session payloads stored as single checksummed UTF-8 Zstd frames."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from compression import zstd
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from core.sessions._search_events import SESSION_PAYLOAD_REENCODING_KEY
from core.sessions.errors import SessionStoreCorruptError
from core.utils.surrogates import replace_lone_surrogates

_MIN_BYTES = 1024
_SAMPLE_BYTES = 4096
_BATCH_TEXT_CHARS = 16 * 1024 * 1024
_MAX_TEXT_BYTES = 1_000_000_000  # SQLite's default maximum persisted value length.
_FRAME_MAGIC = b"\x28\xb5\x2f\xfd"
_OPTIONS: dict[int, int] = {
    zstd.CompressionParameter.compression_level: 1,
    zstd.CompressionParameter.checksum_flag: 1,
}
_SQL_READ: ContextVar[tuple[int, bool] | None] = ContextVar(
    "session_payload_sql_read", default=None
)


def _saves_space(encoded: bytes, compressed: bytes) -> bool:
    return len(encoded) - len(compressed) >= max(64, len(encoded) // 8)


def pack_payload(
    text: str | None, *, placeholder: str | None = None
) -> tuple[str | None, bytes | None]:
    """Keep small or poorly compressible fields as text."""
    if text is None or not _MIN_BYTES // 4 <= len(text) <= _MAX_TEXT_BYTES:
        return text, None
    encoded = text.encode("utf-8")
    if not _MIN_BYTES <= len(encoded) <= _MAX_TEXT_BYTES:
        return text, None
    if len(encoded) >= _SAMPLE_BYTES * 8:
        middle = len(encoded) // 2
        samples = (
            encoded[:_SAMPLE_BYTES],
            encoded[middle : middle + _SAMPLE_BYTES],
            encoded[-_SAMPLE_BYTES:],
        )
        if not any(
            _saves_space(sample, zstd.compress(sample, options=_OPTIONS)) for sample in samples
        ):
            return text, None
    frame = zstd.compress(encoded, options=_OPTIONS)
    if not _saves_space(encoded, frame):
        return text, None
    return placeholder, frame


def decode_payload(
    text: str | None, frame: bytes | None, *, placeholder: str | None = None
) -> str | None:
    """Read legacy text or a complete, checked frame, preserving NULL and empty text."""
    if frame is None:
        return text
    if text != placeholder:
        raise SessionStoreCorruptError(
            "a compressed Session payload has an invalid text placeholder"
        )
    if (
        not isinstance(frame, bytes)
        or len(frame) < 5
        or not frame.startswith(_FRAME_MAGIC)
        or not frame[4] & 0x04
    ):
        raise SessionStoreCorruptError("a compressed Session payload has an invalid frame header")
    try:
        size = zstd.get_frame_info(frame).decompressed_size
        if size is None or not 0 <= size <= _MAX_TEXT_BYTES:
            raise SessionStoreCorruptError("a compressed Session payload has an invalid size")
        decoder = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 27})
        decoded = decoder.decompress(frame, max_length=size + 1)
        if not decoder.eof or decoder.unused_data or len(decoded) != size:
            raise SessionStoreCorruptError("a compressed Session payload has an incomplete frame")
        return decoded.decode("utf-8")
    except zstd.ZstdError, UnicodeDecodeError:
        raise SessionStoreCorruptError("a compressed Session payload is damaged") from None


def register_session_text(connection: sqlite3.Connection) -> None:
    """Make canonical payload text available to SQLite JSON, search and prefix readers."""
    identity = id(connection)

    def session_text(
        text: str | None, frame: bytes | None, placeholder: str | None = None
    ) -> str | None:
        try:
            return decode_payload(text, frame, placeholder=placeholder)
        except SessionStoreCorruptError:
            scope = _SQL_READ.get()
            if scope is not None and scope[0] == identity:
                _SQL_READ.set((identity, True))
            raise

    def session_slice(text: str | bytes | None, offset: int, width: int) -> str | None:
        # SQLite's text substr() stops at U+0000. Offsets count Unicode code
        # points, so taking a substring of the UTF-8 bytes would split characters.
        if isinstance(text, bytes):
            # SQLite can unescape a JSON surrogate to invalid UTF-8. Inspection
            # passes these fields as BLOBs so sqlite3 doesn't decode them first.
            text = replace_lone_surrogates(text.decode("utf-8", errors="surrogatepass"))
        return None if text is None else text[offset : offset + width]

    def session_has_text(text: str | None) -> bool:
        return bool(text and not text.isspace())

    connection.create_function("session_has_text", 1, session_has_text, deterministic=True)
    connection.create_function("session_slice", 3, session_slice, deterministic=True)
    connection.create_function("session_text", 2, session_text, deterministic=True)
    connection.create_function("session_text", 3, session_text, deterministic=True)


@contextmanager
def session_payload_sql_errors(connection: sqlite3.Connection) -> Iterator[None]:
    """Keep the canonical error type when SQLite wraps the SQL callback failure."""
    scope = _SQL_READ.set((id(connection), False))
    try:
        yield
    except sqlite3.OperationalError as exc:
        if (
            _SQL_READ.get() == (id(connection), True)
            and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_ERROR
            and str(exc) == "user-defined function raised exception"
        ):
            raise SessionStoreCorruptError("a compressed Session payload is damaged") from None
        raise
    finally:
        _SQL_READ.reset(scope)


@dataclass(frozen=True)
class CompressionCursor:
    table: int
    after_key: int | None


@dataclass(frozen=True)
class _PayloadTable:
    name: str
    key: str
    fields: tuple[str, ...]


_PAYLOAD_TABLES = (
    _PayloadTable("entry_text", "entry_key", ("content",)),
    _PayloadTable("assistant_reasoning", "entry_key", ("reasoning", "summary_json", "meta_json")),
    _PayloadTable(
        "tool_call_payloads",
        "call_key",
        ("arguments_json", "rejection_message", "display_json", "timing_extra_json", "media_json"),
    ),
)


def compress_legacy_batch(
    connection: sqlite3.Connection, cursor: CompressionCursor | None = None, *, limit: int = 256
) -> tuple[CompressionCursor | None, int]:
    """Compress up to ``limit`` existing rows in the caller's offline transaction.

    Stop early when one batch reaches the text budget. The cursor is a scan
    position. A null result finishes the scan, including tables whose legacy
    rows were small or incompressible. It can start again after interruption
    without rewriting already compressed fields.
    """
    if limit <= 0:
        raise ValueError("the compression batch size must be positive")
    current = cursor if cursor is not None else CompressionCursor(0, None)
    table = _PAYLOAD_TABLES[current.table]
    source = f"{table.name} AS t"
    predicates = []
    args = []
    if table.name == "entry_text":
        # Walk the narrow entry keys first and look up payload rows for Tools.
        source = "entries AS t CROSS JOIN entry_text AS payload ON payload.entry_key = t.entry_key"
        predicates.append("t.role = 'tool'")
    if current.after_key is not None:
        predicates.append(f"t.{table.key} > ?")
        args.append(current.after_key)
    where = (" WHERE " + " AND ".join(predicates)) if predicates else ""
    keys = connection.execute(
        f"SELECT t.{table.key} FROM {source}{where} ORDER BY t.{table.key} LIMIT ?",
        (*args, limit),
    ).fetchall()
    fields = ", ".join(f"CASE WHEN {field}_zstd IS NULL THEN {field} END" for field in table.fields)
    changed = 0
    scanned_chars = 0
    reencoding = False
    try:
        for (key,) in keys:
            values = connection.execute(
                f"SELECT {fields} FROM {table.name} WHERE {table.key} = ?", (key,)
            ).fetchone()
            assignments: list[str] = []
            packed: list[str | bytes | None] = []
            for field, text in zip(table.fields, values, strict=True):
                if text is not None:
                    scanned_chars += len(text)
                placeholder = "{}" if field == "arguments_json" else None
                plain, frame = pack_payload(text, placeholder=placeholder)
                if frame is not None:
                    if decode_payload(plain, frame, placeholder=placeholder) != text:
                        raise SessionStoreCorruptError(
                            "Session compression did not preserve the payload"
                        )
                    assignments.extend((f"{field} = ?", f"{field}_zstd = ?"))
                    packed.extend((plain, frame))
            if assignments:
                if table.name == "entry_text" and not reencoding:
                    if not connection.in_transaction:
                        raise RuntimeError("Tool text reencoding requires an offline transaction")
                    connection.execute(
                        "INSERT INTO kernel_meta (key, value) VALUES (?, '1')",
                        (SESSION_PAYLOAD_REENCODING_KEY,),
                    )
                    reencoding = True
                connection.execute(
                    f"UPDATE {table.name} SET {', '.join(assignments)} WHERE {table.key} = ?",
                    (*packed, key),
                )
                changed += 1
            if scanned_chars >= _BATCH_TEXT_CHARS:
                return CompressionCursor(current.table, int(key)), changed
    finally:
        if reencoding and connection.in_transaction:
            connection.execute(
                "DELETE FROM kernel_meta WHERE key = ?", (SESSION_PAYLOAD_REENCODING_KEY,)
            )
    if len(keys) == limit:
        return CompressionCursor(current.table, int(keys[-1][0])), changed
    if current.table + 1 < len(_PAYLOAD_TABLES):
        return CompressionCursor(current.table + 1, None), changed
    return None, changed

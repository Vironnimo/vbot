"""Reconcile retained outlier measurements through the accounting owner's write boundary."""

import json
import sqlite3
from collections.abc import Iterator
from typing import Any

from core.usage._request_usage import MAX_REQUEST_TOKENS, normalize_request_usage

# The partial index keeps normal opens cheap, also after an older writer added new rows.
# Proven multi-request totals can enter the index and survive the final evidence check.
OUTLIER_PREDICATE = " OR ".join(
    f"json_extract(usage_json, '$.{field}') > {MAX_REQUEST_TOKENS}"
    # This Generation 1 index covers the fields older writers could overstate.
    # Keep its definition stable when introducing new validated counters.
    for field in (
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "speed.tokens",
    )
)
OUTLIER_INDEX_SQL = (
    f"CREATE INDEX usage_token_outliers ON usage_calls(id) WHERE {OUTLIER_PREDICATE};"
)


def next_revision(connection: sqlite3.Connection) -> int:
    row = connection.execute(
        "INSERT INTO usage_revision (singleton,revision) VALUES (1,1) "
        "ON CONFLICT (singleton) DO UPDATE SET revision=revision+1 RETURNING revision"
    ).fetchone()
    return int(row[0])


def corrected_rows(connection: sqlite3.Connection) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield only rows with a correction, retaining extensions to historical Usage."""
    position = ""
    while rows := connection.execute(
        f"SELECT id,usage_json FROM usage_calls WHERE ({OUTLIER_PREDICATE}) AND id>? "
        "ORDER BY id LIMIT 256",
        (position,),
    ).fetchall():
        for identifier, raw in rows:
            usage = json.loads(raw)
            clean = normalize_request_usage(usage)
            if clean is not usage:
                yield identifier, clean
        position = rows[-1][0]


def repair_rows(connection: sqlite3.Connection) -> None:
    for identifier, clean in corrected_rows(connection):
        connection.execute(
            "UPDATE usage_calls SET usage_json=?,revision=? WHERE id=?",
            (
                json.dumps(clean, ensure_ascii=False, allow_nan=False),
                next_revision(connection),
                identifier,
            ),
        )

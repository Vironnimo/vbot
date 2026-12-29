"""Recover retained Session Usage and request attribution with independent import cursors."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Sequence
from typing import Any, Protocol

from core.database import Database, DatabaseError
from core.usage._chat_origin import RetainedUsageAttribution, classify_chat_origin
from core.usage._repair import next_revision as _revision
from core.usage._request_usage import (
    TOKEN_COUNTERS,
    bounded_usage_count,
    normalize_request_usage,
    request_token_count,
)
from core.usage._schema import _INSERT_USAGE, HISTORY_IMPORT
from core.usage._usage_values import _encoded_usage, _import_usage, _stored_usage, _usage_fields

_ATTRIBUTION_IMPORT = "retained-request-attribution"


class UsageHistorySource(Protocol):
    @property
    def database(self) -> Database: ...

    def usage_history(
        self, after_entry_key: int = 0, *, limit: int = 1000
    ) -> tuple[dict[str, Any], ...]: ...

    def retained_usage_attribution(
        self, requests: Sequence[tuple[str, str | None]]
    ) -> dict[tuple[str, str | None], RetainedUsageAttribution]: ...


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


def _matches_session_receipt(existing: sqlite3.Row, record: dict[str, Any]) -> bool:
    """Edited history can carry an earlier call id in a different Run."""
    # A legacy request can lack a generation and Run ids can recur. A
    # conflicting Model rules out a receipt even if the Run ids match.
    model = (record["model"] or "unknown").split("::", 1)[0]
    return (
        existing["kind"] == record["kind"]
        and (model == "unknown" or existing["model"] in ("unknown", model))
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
        existing is not None and existing["model"] != (record["model"] or "").split("::", 1)[0]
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


def import_history(database: Database, sessions: UsageHistorySource) -> None:
    source = sessions.database
    source_id, source_restore_id = source.database_id, source.restore_id
    with database.read() as connection:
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
                    key in usage for key in (*TOKEN_COUNTERS, "cost", "reported_cost_usd")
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
                compatible = existing is None or _matches_session_receipt(existing, record)
                if compatible:
                    _retain_historical_speed(usage, record, existing)
                usage["usage_call_id"] = identifier
                encoded = _encoded_usage(usage)
                if existing is not None:
                    # A copied call id can recover counters but cannot settle
                    # another Run's in-flight or interrupted request.
                    if not compatible or existing["status"] not in {"started", "interrupted"}:
                        status = existing["status"]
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
                    if previous_origin is not None or existing["kind"] != "chat" or not compatible:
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
                    _INSERT_USAGE,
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
            database.write(operation)
        except UnicodeEncodeError as error:
            # The receipt's call id binds to the lookup before its Usage
            # is encoded. Refuse an unreadable id without minting a new one.
            raise DatabaseError("Session Usage contains invalid text") from error
        cursor = batch[-1]["entry_key"]
    if not resumed and cursor == 0:
        # A new or restored source without billable history still records
        # its identity, so later imports resume instead of replaying.
        database.write(
            lambda connection: _import_cursor(connection, source_id, source_restore_id, 0)
        )


def import_request_attribution(
    database: Database, sessions: UsageHistorySource, *, page_size: int
) -> None:
    """Keep provable legacy provenance before retained Session evidence leaves."""
    source = sessions.database
    source_id, restore_id = source.database_id, source.restore_id
    with database.read() as connection:
        cursor_row = connection.execute(
            "SELECT cursor FROM usage_imports WHERE name=? "
            "AND source_id=? AND source_restore_id IS ?",
            (_ATTRIBUTION_IMPORT, source_id, restore_id),
        ).fetchone()
        cursor = int(cursor_row[0]) if cursor_row is not None else 0
        high = int(
            connection.execute("SELECT COALESCE(MAX(revision),0) FROM usage_revision").fetchone()[0]
        )
    while cursor < high:
        with database.read() as connection:
            rows = connection.execute(
                "SELECT id,revision,session_generation_id,run_id,owner_name,kind,chat_origin,"
                "session_owner_name FROM usage_calls WHERE revision>? AND revision<=? "
                "AND session_generation_id IS NOT NULL "
                "AND ((kind='chat' AND chat_origin IS NULL) "
                "OR (owner_name IS NOT NULL AND session_owner_name IS NULL)) "
                "ORDER BY revision LIMIT ?",
                (cursor, high, page_size),
            ).fetchall()
        if not rows and (cursor_row is not None or cursor > 0):
            # The partial index skips fully attributed calls even if the
            # watermark trails them. Only a new source needs an empty save.
            return
        requests = tuple(
            dict.fromkeys((row["session_generation_id"], row["run_id"]) for row in rows)
        )
        evidence = sessions.retained_usage_attribution(requests) if requests else {}
        cursor = int(rows[-1]["revision"]) if len(rows) == page_size else high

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

        database.write(save)

"""Run-button wire data and Telegram target normalization for Channel state."""

from __future__ import annotations

import json
import sqlite3

from core.channels._telegram_messages import telegram_binding_target
from core.channels.adapter import RunButtonBinding
from core.channels.config import (
    ChannelConfigError,
    ChannelError,
)


def _normalize_legacy_telegram_bindings(
    connection: sqlite3.Connection,
    channel_id: str,
    *,
    binding_ids: set[str] | None = None,
    old_target: str | None = None,
) -> None:
    """Repair old Telegram targets only where a binding is about to be used."""
    query = (
        "SELECT binding_id, platform_target, thread_id FROM channel_run_buttons "
        "JOIN channels USING (channel_id) WHERE channel_id = ? AND platform = 'telegram' "
        "AND (platform_target != CAST(CAST(platform_target AS INTEGER) AS TEXT) "
        "OR thread_id != CAST(CAST(thread_id AS INTEGER) AS TEXT) OR thread_id = '1')"
    )
    # Topic 1 can mean General even in canonical decimal spelling. Only the
    # platform parser decides identity; SQLite also accepts '7not-a-topic'.
    args = [channel_id]
    if binding_ids is not None:
        query += " AND binding_id IN (SELECT value FROM json_each(?))"
        args.append(json.dumps(sorted(binding_ids)))
    for row_id, raw_chat, raw_topic in connection.execute(query, args).fetchall():
        try:
            chat, topic = telegram_binding_target(raw_chat, raw_topic)
        except ChannelConfigError:
            continue
        if (old_target is None or chat == old_target) and (chat, topic) != (raw_chat, raw_topic):
            connection.execute(
                "UPDATE channel_run_buttons SET platform_target = ?, thread_id = ? "
                "WHERE channel_id = ? AND binding_id = ?",
                (chat, topic, channel_id, row_id),
            )


def _run_button_binding(
    connection: sqlite3.Connection, channel_id: str, binding_id: str
) -> RunButtonBinding | None:
    row = connection.execute(
        "SELECT platform_target, thread_id, origin_session_id, button_data_json, created_at, "
        "consumed_at, origin_agent_id, origin_generation_id, bot_id, origin_agent_identity "
        "FROM channel_run_buttons WHERE channel_id = ? AND binding_id = ?",
        (channel_id, binding_id),
    ).fetchone()
    if row is None:
        return None
    (
        platform_target,
        thread_id,
        origin_session_id,
        button_data_json,
        created_at,
        consumed_at,
        origin_agent_id,
        origin_generation_id,
        bot_id,
        origin_agent_identity,
    ) = row
    button_data = json.loads(button_data_json)
    if not all(isinstance(item, str) for item in button_data):
        raise ChannelError(f"Run-button binding {binding_id!r} has invalid button data")
    return RunButtonBinding(
        id=binding_id,
        platform_target=platform_target,
        thread_id=thread_id,
        origin_session_id=origin_session_id,
        original_button_data=tuple(button_data),
        created_at=created_at,
        consumed=consumed_at is not None,
        origin_agent_id=origin_agent_id,
        origin_generation_id=origin_generation_id,
        bot_id=bot_id,
        origin_agent_identity=origin_agent_identity,
    )

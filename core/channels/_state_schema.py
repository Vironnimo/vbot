"""The canonical Channel state database declaration handed to the database kernel.

``channels.db`` holds the durable Channel state that is not configuration:
group access, conversation routing pointers, Run-button origin bindings,
inbound receipts, the replies a Channel still owes its conversations, the
Telegram polling watermark and the email mailbox watermarks and recent mails.
``channel.json`` stays the
configuration document. Routing/access/reply tables reference the ``channels``
registry and leave with it in one cascading delete. The transient observation
inbox survives removing that transport until accepted context reached Sessions.
The registry records the platform whose ids the state holds,
and the polling watermark names the Telegram bot whose update ids it counts.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from core.database import APPLICATION_IDS, CANONICAL, DatabaseSpec, Migration, SnapshotFacts
from core.utils.ids import new_id

CHANNEL_DATABASE_NAME = "channels"
DATABASE_NAME = CHANNEL_DATABASE_NAME
APPLICATION_ID = APPLICATION_IDS[DATABASE_NAME]
# The physical format generation, not a counter for additive changes: those
# reconcile in place. Raise it only for a change a converter must perform.
FORMAT_GENERATION = 1

# Timestamps are canonical fixed-width UTC text (YYYY-MM-DDTHH:MM:SS.ffffffZ),
# so text order is time order. Kinds are validated by the owning code, never by
# CHECK constraints.
SCHEMA_SQL = """
-- platform: the platform whose ids the state rows hold; NULL until a readable
-- channel.json names it.
CREATE TABLE channels (
  channel_id TEXT PRIMARY KEY,
  platform TEXT CHECK (platform IS NULL OR length(platform) > 0),
  self_user_id TEXT CHECK (self_user_id IS NULL OR length(self_user_id) > 0),
  conversation_agent_id TEXT,
  conversation_agent_identity TEXT,
  conversation_account TEXT,
  conversations_pinned INTEGER NOT NULL DEFAULT 0
) STRICT, WITHOUT ROWID;

-- Empty access_scope_id denotes the Channel default; non-empty scopes are
-- explicit group overrides. An absent default retains the historical web Tools.
CREATE TABLE channel_member_tool_policies (
  channel_id TEXT NOT NULL,
  access_scope_id TEXT NOT NULL,
  mode TEXT NOT NULL,
  PRIMARY KEY (channel_id, access_scope_id),
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

CREATE TABLE channel_member_tools (
  channel_id TEXT NOT NULL,
  access_scope_id TEXT NOT NULL,
  tool_name TEXT NOT NULL,
  PRIMARY KEY (channel_id, access_scope_id, tool_name),
  FOREIGN KEY (channel_id, access_scope_id)
    REFERENCES channel_member_tool_policies (channel_id, access_scope_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

CREATE TABLE channel_admins (
  channel_id TEXT NOT NULL,
  access_scope_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  PRIMARY KEY (channel_id, access_scope_id, user_id),
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

CREATE TABLE channel_participants (
  channel_id TEXT NOT NULL,
  access_scope_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  display_name TEXT NOT NULL CHECK (length(display_name) > 0),
  last_seen_at TEXT NOT NULL,
  PRIMARY KEY (channel_id, access_scope_id, user_id),
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

CREATE TABLE channel_conversations (
  channel_id TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  conversation_kind TEXT NOT NULL,
  active_session_id TEXT,
  active_generation_id TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (channel_id, conversation_id),
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

-- A conversation's selection while a different Agent serves the Channel.
-- No grants, access roles, delivery targets or history are kept here.
CREATE TABLE channel_agent_conversations (
  channel_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  agent_identity TEXT NOT NULL,
  account TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  conversation_kind TEXT NOT NULL,
  session_id TEXT,
  generation_id TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (channel_id, agent_id, agent_identity, account, conversation_id),
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

CREATE TABLE channel_run_buttons (
  channel_id TEXT NOT NULL,
  binding_id TEXT NOT NULL,
  platform_target TEXT NOT NULL,
  thread_id TEXT,
  origin_session_id TEXT NOT NULL,
  button_data_json TEXT NOT NULL
    CHECK (json_valid(button_data_json) AND json_type(button_data_json) = 'array'),
  created_at TEXT NOT NULL,
  consumed_at TEXT,
  consumed_by_delivery TEXT,
  origin_agent_id TEXT,
  origin_generation_id TEXT,
  bot_id INTEGER CHECK (bot_id IS NULL OR bot_id > 0),
  origin_agent_identity TEXT,
  PRIMARY KEY (channel_id, binding_id),
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

-- Reader: bounded retention of completed bindings (prune_run_button_bindings).
CREATE INDEX channel_run_buttons_by_consumed
  ON channel_run_buttons (consumed_at, channel_id, binding_id)
  WHERE consumed_at IS NOT NULL;

CREATE TABLE channel_received (
  channel_id TEXT NOT NULL,
  message_ref TEXT NOT NULL,
  received_at TEXT NOT NULL,
  PRIMARY KEY (channel_id, message_ref),
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

-- Reader: the FIFO prune after each recorded receipt (ChannelStateStore.record_received).
CREATE INDEX channel_received_by_time
  ON channel_received (channel_id, received_at);

-- Each route carries one self-chat history and its replies. NULL account_key
-- reserves an earlier installation's unassigned self chat. The last active
-- route holds a fresh version whenever an account switch commits.
CREATE TABLE channel_whatsapp_routes (
  channel_id TEXT NOT NULL,
  route TEXT NOT NULL,
  account_key TEXT,
  active_version TEXT,
  PRIMARY KEY (channel_id, route),
  UNIQUE (channel_id, account_key),
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

-- Reader: the default transfer source when a new WhatsApp account connects.
CREATE UNIQUE INDEX channel_whatsapp_active_route ON channel_whatsapp_routes (channel_id)
  WHERE active_version IS NOT NULL;

-- One reply the Channel owes a conversation, kept until it was sent. Without
-- run_id it answers an admitted inbound item that no Run took over yet; with
-- run_id it carries that Run's answer (agent_id and session_id locate the Run's
-- history). binding_id: the Run-button binding a tap claimed for the item.
-- retry_keyboard_json: optional open payload with the accepted tap's wire buttons;
-- cleared when a Run takes over, kept intact when an older reader rewrites it.
-- owner: the conversation engine that recorded the row; sending_at: set while a
-- send is in flight, so a row an ended engine left there is never sent again.
CREATE TABLE channel_pending_replies (
  channel_id TEXT NOT NULL,
  reply_id TEXT NOT NULL,
  platform_target TEXT NOT NULL,
  thread_id TEXT,
  reply_to_message_id TEXT,
  agent_id TEXT,
  session_id TEXT,
  run_id TEXT,
  binding_id TEXT,
  owner TEXT NOT NULL,
  created_at TEXT NOT NULL,
  sending_at TEXT,
  retry_keyboard_json TEXT,
  recovery_notice TEXT,
  recovery_bot_id INTEGER,
  recovery_token_env_var TEXT,
  retry_at TEXT,
  origin_generation_id TEXT,
  origin_agent_identity TEXT,
  conversation_account TEXT,
  PRIMARY KEY (channel_id, reply_id),
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

-- Reader: retention must keep bindings still needed by queued/running replies.
CREATE INDEX channel_pending_replies_by_binding
  ON channel_pending_replies (channel_id, binding_id)
  WHERE binding_id IS NOT NULL;

-- Accepted background context survives even deletion of its Channel. It is removed
-- only after canonical Session history recorded the batch with an idempotency receipt.
CREATE TABLE channel_observation_inbox (
  delivery_id TEXT PRIMARY KEY,
  admission_order INTEGER NOT NULL DEFAULT 0,
  owner TEXT NOT NULL,
  channel_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  config_json TEXT NOT NULL,
  conversation_json TEXT NOT NULL,
  notes_json TEXT NOT NULL,
  generation_id TEXT NOT NULL,
  fallback_session_id TEXT,
  routed INTEGER NOT NULL DEFAULT 0
) STRICT, WITHOUT ROWID;

-- Readers: startup recovery and an ended engine's FIFO-ordered route freeze.
CREATE INDEX channel_observation_inbox_by_owner
  ON channel_observation_inbox (owner, admission_order);
CREATE INDEX channel_observation_inbox_by_order
  ON channel_observation_inbox (admission_order);

-- bot_id: the Telegram bot whose update ids the watermark counts; another
-- bot's ids form an independent sequence. A NULL bot_id applies to no bot.
CREATE TABLE channel_polling (
  channel_id TEXT PRIMARY KEY,
  bot_id INTEGER CHECK (bot_id IS NULL OR bot_id > 0),
  last_update_id INTEGER NOT NULL CHECK (last_update_id >= 0),
  updated_at TEXT NOT NULL,
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

-- Unadmitted Telegram updates. Sensitive inputs have a receipt only and
-- remain unconfirmed upstream until the Channel admits or declines them.
CREATE TABLE channel_telegram_inbox (
  channel_id TEXT NOT NULL,
  bot_id INTEGER NOT NULL,
  update_id INTEGER NOT NULL,
  admission_order INTEGER NOT NULL,
  owner TEXT NOT NULL,
  received_at TEXT NOT NULL,
  replaced_at TEXT,
  reply_target TEXT,
  reply_thread TEXT,
  payload TEXT,
  handled INTEGER NOT NULL DEFAULT 0,
  checkpointed INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (channel_id, bot_id, update_id),
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

-- Reader: hourly cleanup of inbox rows left by replaced Telegram bots.
CREATE INDEX channel_telegram_inbox_by_replacement
  ON channel_telegram_inbox (replaced_at) WHERE replaced_at IS NOT NULL;

-- Confirmed outbound messages scoped to the bot and exact chat that posted them.
CREATE TABLE channel_telegram_outbound (
  channel_id TEXT NOT NULL,
  bot_id INTEGER NOT NULL CHECK (bot_id > 0),
  chat_id TEXT NOT NULL,
  message_id INTEGER NOT NULL CHECK (message_id > 0),
  thread_id TEXT,
  agent_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  generation_id TEXT,
  agent_identity TEXT,
  recorded_at TEXT NOT NULL,
  PRIMARY KEY (channel_id, bot_id, chat_id, message_id),
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

-- Reader: the per-Channel window in ChannelStateStore.record_telegram_messages.
CREATE INDEX channel_telegram_outbound_by_time
  ON channel_telegram_outbound (channel_id, recorded_at, bot_id, chat_id, message_id);

-- An email Channel's processed-mail watermark per folder: the last UID it
-- handled within the folder's UIDVALIDITY, for the mail account it names
-- (account: IMAP host and user name, account_key also covers the port).
CREATE TABLE channel_email_mailboxes (
  channel_id TEXT NOT NULL,
  folder TEXT NOT NULL,
  account TEXT NOT NULL,
  account_key TEXT,
  legacy_receipt INTEGER NOT NULL DEFAULT 0,
  uid_validity INTEGER NOT NULL CHECK (uid_validity > 0),
  last_uid INTEGER NOT NULL CHECK (last_uid >= 0),
  updated_at TEXT NOT NULL,
  PRIMARY KEY (channel_id, folder),
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

-- Recent mails of an email Channel's conversations, by Message-ID, so a reply
-- threads (subject, References); outbound marks the mails it sent itself.
CREATE TABLE channel_email_messages (
  channel_id TEXT NOT NULL,
  message_id TEXT NOT NULL,
  has_message_id INTEGER,
  subject TEXT NOT NULL,
  reference_ids TEXT NOT NULL,
  outbound INTEGER NOT NULL,
  recorded_at TEXT NOT NULL,
  PRIMARY KEY (channel_id, message_id),
  FOREIGN KEY (channel_id) REFERENCES channels (channel_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;

-- Reader: the FIFO prune after each recorded mail (EmailMailState.record_message).
CREATE INDEX channel_email_messages_by_time
  ON channel_email_messages (channel_id, recorded_at);
"""

# Owner facts every data snapshot records for the Channel member and
# re-verifies on its copy.
_SNAPSHOT_FACTS = SnapshotFacts(
    {
        "channel_count": "SELECT COUNT(*) FROM channels",
        "participant_count": "SELECT COUNT(*) FROM channel_participants",
        "run_button_count": "SELECT COUNT(*) FROM channel_run_buttons",
        "telegram_outbound_count": "SELECT COUNT(*) FROM channel_telegram_outbound",
    }
)


def _reserve_existing_whatsapp_routes(connection: sqlite3.Connection) -> None:
    # An earlier working Channel may have only an unpointed canonical Session,
    # even when neither a receipt nor a bridge file survived a data restore.
    existing = connection.execute(
        "SELECT channel_id FROM channels AS c WHERE platform = 'whatsapp' AND NOT EXISTS "
        "(SELECT 1 FROM channel_whatsapp_routes AS r WHERE r.channel_id = c.channel_id)"
    ).fetchall()
    connection.executemany(
        "INSERT INTO channel_whatsapp_routes (channel_id, route, account_key, active_version) "
        "VALUES (?, 'self', NULL, ?)",
        ((channel_id, new_id("wap")) for (channel_id,) in existing),
    )


def channel_database_spec(path: Path) -> DatabaseSpec:
    """Declare the canonical Channel state database at ``path`` (``<data-dir>/channels.db``)."""

    def bind_mailboxes(connection: sqlite3.Connection) -> None:
        from core.channels._email_state import bind_legacy_mailboxes

        bind_legacy_mailboxes(connection, path.parent)

    return DatabaseSpec(
        name=DATABASE_NAME,
        path=Path(path),
        profile=CANONICAL,
        application_id=APPLICATION_ID,
        format_generation=FORMAT_GENERATION,
        schema_sql=SCHEMA_SQL,
        migrations=(
            Migration("channels.0001_member_tool_policies", breaks_older=True),
            Migration(
                "channels.0002_whatsapp_account_routes",
                breaks_older=True,
                apply=_reserve_existing_whatsapp_routes,
            ),
            # Old readers would send a shared Channel's Run button to the owner
            # even when the binding captures another Agent or Session incarnation.
            Migration("channels.0003_telegram_outbound_routes", breaks_older=True),
            # Keep the migration id readable for early builds. A channel_send
            # selection cannot authorize the wider Telegram actions.
            Migration("channels.0004_telegram_member_tools"),
            # Older readers cannot enforce the destination of a queued shared relay.
            Migration("channels.0005_telegram_relay_binding", breaks_older=True),
            # Older versions discard the previous selection and cannot enforce
            # the owner or Session generation of a resumed conversation.
            Migration("channels.0006_agent_conversations", breaks_older=True),
            # Earlier readers can send pending replies through a different
            # account and recover a replacement Session as the old selection.
            Migration("channels.0007_account_bound_replies", breaks_older=True),
            # An old UPSERT can move the UID to a different port while leaving
            # the previous account key in place for the next current reader.
            Migration(
                "channels.0008_email_mailbox_accounts", breaks_older=True, apply=bind_mailboxes
            ),
        ),
        snapshot_facts=_SNAPSHOT_FACTS,
    )

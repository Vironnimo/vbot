"""Email Channel state in ``channels.db``: mailbox watermarks and recent mails.

Both tables belong to a registered Channel and leave with it, and with a
platform change (``ChannelStateStore.bind_platform``), through the registry's
cascading delete. The methods block; the email adapter runs them on the
database's worker pool (``Database.run_async``).
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import product
from pathlib import Path

from core.channels._access_state import _registered_self_user_id
from core.channels.config import ChannelError, _normalize_channel_id, canonical_email_folder
from core.channels.mail import MailboxAccount
from core.channels.storage import ChannelStorage
from core.database import Database
from core.utils.timestamps import format_canonical_timestamp, utc_now_timestamp

# Recent mails kept per Channel for reply threading and own-mail recognition.
EMAIL_MESSAGE_WINDOW = 4096
_INBOX_NAMES = tuple("".join(chars) for chars in product(*zip("INBOX", "inbox", strict=True)))


def bind_legacy_mailboxes(connection: sqlite3.Connection, data_root: Path) -> None:
    """Bind eligible legacy positions once, before any Channel edits or reconnects."""
    channels = connection.execute(
        "SELECT DISTINCT c.channel_id, c.conversation_account FROM channels AS c "
        "JOIN channel_email_mailboxes AS m ON m.channel_id = c.channel_id "
        "WHERE c.platform = 'email' AND m.account_key IS NULL"
    ).fetchall()
    storage = ChannelStorage(data_root)
    for channel_id, owner_account in channels:
        try:
            config = storage.get(channel_id)
            # A disabled Channel cannot have synced its saved configuration.
            # Its previous adapter could still have advanced the UID during shutdown.
            if not config.enabled or config.email is None:
                continue
            account = MailboxAccount.from_settings(config.email)
            # JSON can decode a lone surrogate that sqlite3 cannot bind as TEXT.
            account.name.encode("utf-8")
            path = data_root / "channels" / config.id / "channel.json"
            modified = format_canonical_timestamp(datetime.fromtimestamp(path.stat().st_mtime, UTC))
        except ChannelError, OSError, ValueError, OverflowError:
            # Missing or unreadable at upgrade: never infer a port from a later config.
            continue
        if (
            owner_account is not None
            and owner_account != replace(config, agent_id="").mailbox_grant_basis
        ):
            continue
        # A newer config might have changed just the port without ever connecting.
        connection.execute(
            "UPDATE channel_email_mailboxes SET account_key = ?, legacy_receipt = 1 "
            "WHERE channel_id = ? AND account = ? AND account_key IS NULL AND updated_at >= ?",
            (account.key, channel_id, account.name, modified),
        )


@dataclass(frozen=True, slots=True)
class MailboxWatermark:
    """The last handled UID of one folder, valid only for its account and UIDVALIDITY."""

    account: MailboxAccount | None
    uid_validity: int
    last_uid: int
    legacy_receipt: bool = False

    def fallback_message_id(self, channel_id: str, folder: str, uid: int) -> str:
        """A missing Message-ID must not collide across mailboxes sharing a UID range."""
        assert self.account is not None
        # A restore can rewind this folder past several existing Cron receipts.
        # Keep their namespace for the lifetime of the adopted folder generation.
        prefix = "" if self.legacy_receipt else self.account.key
        return self._receipt(channel_id, uid, prefix + canonical_email_folder(folder))

    def inbox_receipt_aliases(self, channel_id: str, uid: int) -> tuple[str, ...]:
        """Old spellings can survive in either receipt window even after a restore."""
        assert self.account is not None
        prefixes = ("", self.account.key) if self.legacy_receipt else (self.account.key,)
        return tuple(
            self._receipt(channel_id, uid, prefix + spelling)
            for prefix in prefixes
            for spelling in _INBOX_NAMES
            if spelling != "INBOX" or prefix != prefixes[0]
        )

    def _receipt(self, channel_id: str, uid: int, scope: str) -> str:
        folder_key = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:12]
        return f"<{self.uid_validity}.{uid}.{folder_key}@{channel_id}.vbot.invalid>"


@dataclass(frozen=True, slots=True)
class MailThread:
    """What a reply to one recorded mail needs: its subject and References chain."""

    subject: str
    references: tuple[str, ...]
    has_message_id: bool = True


def is_local_message_id(channel_id: str, message_id: str) -> bool:
    """Recognize the fallback in old or evicted records without header provenance."""
    return (
        re.fullmatch(
            rf"<[0-9]+\.[0-9]+\.[0-9a-f]{{12}}@{re.escape(channel_id)}\.vbot\.invalid>", message_id
        )
        is not None
    )


class EmailMailState:
    """Mailbox watermarks and recent mails of the email Channels."""

    def __init__(self, database: Database) -> None:
        self._database = database

    @property
    def database(self) -> Database:
        return self._database

    def watermark(
        self,
        channel_id: str,
        folder: str,
        *,
        account: MailboxAccount | None = None,
        uid_validity: int | None = None,
    ) -> MailboxWatermark | None:
        normalized_id = _normalize_channel_id(channel_id)
        folder = canonical_email_folder(folder)
        # Older registrations could skip a backlog under a new spelling. Start at
        # the earliest cursor for this account generation and let receipts dedupe.
        with self._database.read() as connection:
            row = connection.execute(
                "SELECT account, account_key, uid_validity, min(last_uid), max(legacy_receipt) "
                "FROM channel_email_mailboxes "
                "WHERE channel_id = ? AND "
                "(folder = ? OR (? = 'INBOX' AND folder = 'INBOX' COLLATE NOCASE)) "
                "GROUP BY account, account_key, uid_validity "
                "ORDER BY (account_key = ? AND uid_validity = ?) DESC, "
                "max(updated_at) DESC LIMIT 1",
                (normalized_id, folder, folder, account.key if account else None, uid_validity),
            ).fetchone()
        if row is None:
            return None
        name, key, validity, last_uid, legacy_receipt = row
        account = MailboxAccount(name, key) if key is not None else None
        return MailboxWatermark(account, validity, last_uid, bool(legacy_receipt))

    def save_watermark(self, channel_id: str, folder: str, watermark: MailboxWatermark) -> None:
        """Record the folder's watermark; refused for an unregistered Channel."""
        normalized_id = _normalize_channel_id(channel_id)
        folder = canonical_email_folder(folder)
        updated_at = utc_now_timestamp()

        def save(connection: sqlite3.Connection) -> None:
            _registered_self_user_id(connection, normalized_id)
            assert watermark.account is not None
            if folder == "INBOX":
                connection.execute(
                    "DELETE FROM channel_email_mailboxes WHERE channel_id = ? "
                    "AND folder = 'INBOX' COLLATE NOCASE AND folder != 'INBOX'",
                    (normalized_id,),
                )
            connection.execute(
                "INSERT INTO channel_email_mailboxes "
                "(channel_id, folder, account, account_key, uid_validity, last_uid, "
                "legacy_receipt, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (channel_id, folder) DO UPDATE SET account = excluded.account, "
                "account_key = excluded.account_key, legacy_receipt = excluded.legacy_receipt, "
                "uid_validity = excluded.uid_validity, last_uid = excluded.last_uid, "
                "updated_at = excluded.updated_at",
                (
                    normalized_id,
                    folder,
                    watermark.account.name,
                    watermark.account.key,
                    watermark.uid_validity,
                    watermark.last_uid,
                    int(watermark.legacy_receipt),
                    updated_at,
                ),
            )

        self._database.write(save)

    def record_message(
        self,
        channel_id: str,
        message_id: str,
        thread: MailThread,
        *,
        outbound: bool,
    ) -> None:
        """Remember one mail, keeping the newest ``EMAIL_MESSAGE_WINDOW`` per Channel."""
        normalized_id = _normalize_channel_id(channel_id)
        recorded_at = utc_now_timestamp()

        def record(connection: sqlite3.Connection) -> None:
            _registered_self_user_id(connection, normalized_id)
            connection.execute(
                "INSERT INTO channel_email_messages "
                "(channel_id, message_id, has_message_id, subject, reference_ids, "
                "outbound, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (channel_id, message_id) DO UPDATE SET "
                "has_message_id = excluded.has_message_id, "
                "subject = excluded.subject, reference_ids = excluded.reference_ids, "
                "outbound = max(channel_email_messages.outbound, excluded.outbound), "
                "recorded_at = excluded.recorded_at",
                (
                    normalized_id,
                    message_id,
                    int(thread.has_message_id),
                    thread.subject,
                    " ".join(thread.references),
                    int(outbound),
                    recorded_at,
                ),
            )
            connection.execute(
                "DELETE FROM channel_email_messages WHERE channel_id = ? AND message_id IN ("
                "SELECT message_id FROM channel_email_messages WHERE channel_id = ? "
                "ORDER BY recorded_at DESC, message_id DESC LIMIT -1 OFFSET ?)",
                (normalized_id, normalized_id, EMAIL_MESSAGE_WINDOW),
            )

        self._database.write(record)

    def thread(self, channel_id: str, message_id: str) -> MailThread | None:
        normalized_id = _normalize_channel_id(channel_id)
        with self._database.read() as connection:
            row = connection.execute(
                "SELECT subject, reference_ids, has_message_id FROM channel_email_messages "
                "WHERE channel_id = ? AND message_id = ?",
                (normalized_id, message_id),
            ).fetchone()
        if row is None:
            return None
        return MailThread(
            subject=str(row[0]),
            references=tuple(str(row[1]).split()),
            has_message_id=bool(row[2])
            if row[2] is not None
            else not is_local_message_id(normalized_id, message_id),
        )

    def is_outbound(self, channel_id: str, message_id: str) -> bool:
        """Return whether this Channel sent the mail itself."""
        normalized_id = _normalize_channel_id(channel_id)
        with self._database.read() as connection:
            row = connection.execute(
                "SELECT outbound FROM channel_email_messages "
                "WHERE channel_id = ? AND message_id = ?",
                (normalized_id, message_id),
            ).fetchone()
        return row is not None and bool(row[0])

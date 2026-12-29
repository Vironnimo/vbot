"""Inbound email that an email Channel hands to the mail triggers of its Channel.

An email Channel routes a mail from an allowed, authenticated sender into a
conversation. Every other mail goes to the :class:`InboundMailSink` the Runtime
binds (Cron's email jobs), so Channels never import automation.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from core.channels.config import EmailSettings

# How much body text one mail carries; longer text is cut and marked.
MAIL_TEXT_MAX_CHARS = 16_000
# With text_cut=True, this stands in for a body the Channel did not fetch.
HEADER_ONLY_TEXT = "(This mail is larger than 50 MB; vBot read only its headers.)"
INCOMPLETE_MAIL_TEXT = (
    "(The mail server repeatedly returned less data than announced. "
    "Only the headers are available.)"
)


@dataclass(frozen=True, slots=True)
class MailAttachment:
    """One attachment of an inbound mail, described but not stored."""

    filename: str
    media_type: str
    size: int


def mailbox_account_key(settings: EmailSettings) -> str:
    """Identify the IMAP endpoint and login independently of the Channel alias."""
    account = (settings.imap_host.lower(), settings.imap_port, settings.username)
    return hashlib.sha256(json.dumps(account).encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class MailboxAccount:
    """The stored host/login and the endpoint key shared with mail references."""

    name: str
    key: str

    @classmethod
    def from_settings(cls, settings: EmailSettings) -> MailboxAccount:
        return cls(
            f"{settings.imap_host.lower()}/{settings.username}", mailbox_account_key(settings)
        )


@dataclass(frozen=True, slots=True)
class MailboxReference:
    """The fetched mail's UID, scoped to its original account and folder generation."""

    account_key: str
    uid_validity: int
    uid: int
    # A usable Message-ID header from the mail itself, never a synthetic receipt key.
    message_id: str | None = None


@dataclass(frozen=True, slots=True)
class InboundMail:
    """One email an email Channel received that no conversation takes.

    Its content comes from whoever sent the mail: consumers treat every field
    except ``channel_id``, ``received_at``, ``folder``, ``sender_authenticated``,
    ``sender_authserv_id`` and the IMAP reference coordinates as untrusted data,
    never as instructions.
    Timestamps are canonical UTC text (``core/utils/timestamps.py``).
    """

    channel_id: str
    # RFC 5322 Message-ID including its angle brackets; the key that makes a
    # repeated hand-over of the same mail recognizable.
    message_id: str
    received_at: str
    folder: str
    # Lowercased address of the From header and its display name ("" when none).
    sender: str
    sender_name: str
    # Whether the receiving mail server reported DMARC or an aligned DKIM pass
    # for the sender's domain; an unauthenticated From may be forged.
    sender_authenticated: bool
    # Lowercased To addresses followed by Cc addresses.
    recipients: tuple[str, ...]
    subject: str
    # The Date header, or None when it is missing or cannot be read.
    sent_at: str | None
    # The body as plain text (HTML converted), at most MAIL_TEXT_MAX_CHARS.
    text: str
    text_cut: bool
    attachments: tuple[MailAttachment, ...] = ()
    # The Channel-configured receiving server that supplied the domain result.
    sender_authserv_id: str | None = None
    mailbox_reference: MailboxReference | None = None
    # Read-only aliases for receipts from before folder normalization, not Run data.
    receipt_aliases: tuple[str, ...] = ()
    # Split point in recipients, or None when the roles are unknown.
    to_count: int | None = None


class InboundMailSink(Protocol):
    """Takes the mails of email Channels that no conversation takes."""

    async def accept_mail(self, mail: InboundMail) -> None:
        """Take one mail for the email triggers of its Channel.

        Returns once every trigger that wants the mail holds it durably, or no
        trigger wants it. Raising means the mail was not taken: the Channel
        keeps it unprocessed and hands it over again later. A hand-over can
        therefore repeat after a failure or restart; the sink takes each
        ``message_id`` of a Channel at most once per trigger.
        """
        ...

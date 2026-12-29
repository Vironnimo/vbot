"""Blocking IMAP and SMTP connections of the email Channel.

Every method blocks and runs on the email Channel's worker pool, except
``MailboxConnection.interrupt``, which the Event Loop calls to end a blocking
read (IDLE) promptly when the Channel stops. TLS always uses the shared
context; mailboxes are opened read-only and mails fetched with ``BODY.PEEK``,
so the Channel never changes a flag in the user's mailbox.
"""

from __future__ import annotations

import base64
import contextlib
import imaplib
import re
import smtplib
import socket
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Protocol

from core.channels.config import ChannelConfigError, ChannelError, EmailSettings
from core.utils.tls import shared_ssl_context

_TIMEOUT_SECONDS = 30
# Larger mails are read from their headers only; their body is not fetched.
MAIL_FETCH_MAX_BYTES = 50 * 1024 * 1024
_STATUS_VALUE = re.compile(rb"\b(UIDNEXT|UIDVALIDITY)\s+(\d{1,10})\b", re.IGNORECASE)
_SIZE_VALUE = re.compile(rb"\bRFC822\.SIZE\s+(\d{1,10})\b", re.IGNORECASE)
_FETCH_UID = re.compile(rb"\bUID\s+(\d{1,10})\b", re.IGNORECASE)
_BODY_LITERAL = re.compile(rb"\bBODY\[(HEADER)?\]\s+\{(\d{1,10})\}$", re.IGNORECASE)
_BODY_QUOTED = re.compile(rb'\bBODY\[(HEADER)?\]\s+"((?:[^"\\]|\\["\\])*)"', re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class FolderStatus:
    uid_validity: int
    uid_next: int


class MailboxConnection(Protocol):
    """One logged-in IMAP connection, as the email Channel uses it."""

    @property
    def supports_idle(self) -> bool: ...

    def status(self, folder: str) -> FolderStatus: ...

    def select(self, folder: str) -> int | None:
        """Open ``folder`` read-only and return the UIDVALIDITY of that selection."""

    def uids_after(self, last_uid: int) -> list[int]:
        """Return the selected folder's UIDs above ``last_uid``, ascending."""

    def fetch(self, uid: int) -> tuple[bytes, bool]:
        """Return one mail of the selected folder and whether only its header was read."""

    def fetch_headers(self, uid: int) -> bytes:
        """Fetch the headers independently of an inconsistent full message."""

    def idle(self, seconds: float) -> bool:
        """Wait for a change or timeout. Return False if selection skipped IDLE."""

    def interrupt(self) -> None:
        """End a blocking read from another thread; the connection is unusable afterwards."""

    def close(self) -> None: ...


class MailSender(Protocol):
    def __call__(self, settings: EmailSettings, password: str, message: EmailMessage) -> None:
        """Send ``message`` to its To address; raise ``ChannelError`` on failure."""


def quote_folder(folder: str) -> str:
    """A folder name as an IMAP quoted string in modified UTF-7 (RFC 3501 5.1.3)."""
    encoded: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            data = base64.b64encode("".join(pending).encode("utf-16-be")).decode("ascii")
            encoded.append(f"&{data.rstrip('=').replace('/', ',')}-")
            pending.clear()

    for character in folder:
        if 0x20 <= ord(character) <= 0x7E:
            flush()
            encoded.append("&-" if character == "&" else character)
        else:
            pending.append(character)
    flush()
    escaped = "".join(encoded).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


class IdleRejectedError(Exception):
    """The server explicitly refused the IDLE command on this connection."""


class IncompleteFetchError(Exception):
    """The full message was shorter than the size reported for this UID."""


class ImapMailbox:
    """``MailboxConnection`` over ``imaplib.IMAP4_SSL``."""

    def __init__(self, settings: EmailSettings, password: str) -> None:
        try:
            client = imaplib.IMAP4_SSL(
                settings.imap_host,
                settings.imap_port,
                ssl_context=shared_ssl_context(),
                timeout=_TIMEOUT_SECONDS,
            )
        except (OSError, imaplib.IMAP4.error) as error:
            raise ChannelError(
                f"Cannot reach the IMAP server ({type(error).__name__})", retryable=True
            ) from None
        try:
            try:
                client.login(settings.username, password)
            except BaseException:
                with contextlib.suppress(Exception):
                    client.shutdown()
                raise
        except (OSError, imaplib.IMAP4.abort) as error:
            raise ChannelError(
                f"IMAP login failed ({type(error).__name__})", retryable=True
            ) from None
        except imaplib.IMAP4.error:
            raise ChannelConfigError("The IMAP server refused the login") from None
        self._client = client
        self._folder_status: dict[str, FolderStatus] = {}
        self._selection_change: tuple[str, int | None, int | None] | None = None
        self._last_rescan: tuple[str, int | None, int | None] | None = None

    @property
    def supports_idle(self) -> bool:
        return "IDLE" in self._client.capabilities

    def status(self, folder: str) -> FolderStatus:
        typ, data = self._client.status(quote_folder(folder), "(UIDNEXT UIDVALIDITY)")
        values = {
            key.upper(): int(value)
            for line in data
            if isinstance(line, bytes)
            for key, value in _STATUS_VALUE.findall(line)
        }
        if typ != "OK" or b"UIDVALIDITY" not in values or b"UIDNEXT" not in values:
            raise ChannelConfigError(f"The IMAP folder {folder!r} cannot be opened")
        if not all(0 < value <= 0xFFFFFFFF for value in values.values()):
            raise ChannelError("IMAP folder status is invalid", retryable=True)
        status = FolderStatus(uid_validity=values[b"UIDVALIDITY"], uid_next=values[b"UIDNEXT"])
        self._folder_status[folder] = status
        return status

    def select(self, folder: str) -> int | None:
        typ, _data = self._client.select(quote_folder(folder), readonly=True)
        if typ != "OK":
            raise ChannelConfigError(f"The IMAP folder {folder!r} cannot be opened")
        # A delivery between STATUS and EXAMINE is already part of the
        # selection. The server need not announce it again during IDLE.
        validity = self._selection_number("UIDVALIDITY")
        next_uid = self._selection_number("UIDNEXT")
        status = self._folder_status.get(folder)
        self._selection_change = None
        if status is not None and (
            (validity is not None and validity != status.uid_validity)
            or (next_uid is not None and status.uid_next < next_uid <= 0xFFFFFFFF)
        ):
            self._selection_change = (folder, validity, next_uid)
        return validity

    def _selection_number(self, code: str) -> int | None:
        _code, data = self._client.response(code)
        value = data[-1] if data else None
        if isinstance(value, bytes) and value.isdigit() and len(value) <= 10:
            return int(value)
        return None

    def uids_after(self, last_uid: int) -> list[int]:
        typ, data = self._client.uid("SEARCH", "UID", f"{last_uid + 1}:*")
        # imaplib returns [b""] for an empty SEARCH but [None] when the
        # response was missing. Only the former can prove a gap in the UIDs.
        if typ != "OK" or not data or not all(isinstance(line, bytes) for line in data):
            raise ChannelError("IMAP search failed", retryable=True)
        uids: set[int] = set()
        for line in data:
            for value in line.split():
                if not value.isdigit() or len(value) > 10 or not 0 < int(value) <= 0xFFFFFFFF:
                    raise ChannelError("IMAP search failed", retryable=True)
                uids.add(int(value))
        # "n:*" also names the newest mail when every UID is below n.
        return sorted(uid for uid in uids if uid > last_uid)

    def fetch(self, uid: int) -> tuple[bytes, bool]:
        typ, data = self._client.uid("FETCH", str(uid), "(RFC822.SIZE)")
        if typ != "OK":
            raise ChannelError("IMAP fetch failed", retryable=True)
        if data == [None]:
            # No matching message remains after the search.
            return b"", False
        for item in data:
            if (
                isinstance(item, bytes)
                and (match := _FETCH_UID.search(item))
                and int(match[1]) == uid
                and (size_match := _SIZE_VALUE.search(item))
            ):
                size = int(size_match[1])
                break
        else:
            raise ChannelError("IMAP fetch returned no message size", retryable=True)
        if size > MAIL_FETCH_MAX_BYTES:
            return self.fetch_headers(uid), True
        body = self._fetch_section(uid, header_only=False)
        if body is None:
            return b"", False
        if len(body) < size:
            raise IncompleteFetchError
        if len(body) > MAIL_FETCH_MAX_BYTES:
            return self.fetch_headers(uid), True
        return body, False

    def fetch_headers(self, uid: int) -> bytes:
        header = self._fetch_section(uid, header_only=True)
        if header == b"" or (header is not None and len(header) > MAIL_FETCH_MAX_BYTES):
            raise ChannelError("IMAP fetch returned invalid headers", retryable=True)
        return header or b""

    def _fetch_section(self, uid: int, *, header_only: bool) -> bytes | None:
        section = "(BODY.PEEK[HEADER])" if header_only else "(BODY.PEEK[])"
        typ, data = self._client.uid("FETCH", str(uid), section)
        if typ != "OK":
            raise ChannelError("IMAP fetch failed", retryable=True)
        if data == [None]:
            return None
        for index, item in enumerate(data):
            if isinstance(item, tuple) and len(item) == 2:
                metadata, body = item
                section_match = _BODY_LITERAL.search(metadata)
                if (
                    not section_match
                    or not isinstance(body, bytes)
                    or int(section_match[2]) != len(body)
                ):
                    continue
                # UID can follow the literal in imaplib's separate trailer.
                if index + 1 < len(data) and isinstance(trailer := data[index + 1], bytes):
                    metadata += trailer
            elif isinstance(item, bytes) and (section_match := _BODY_QUOTED.search(item)):
                # Short single-line bodies may be quoted. Do not read the UID
                # from text inside the quoted body.
                metadata = item[: section_match.start()] + item[section_match.end() :]
                body = re.sub(rb'\\(["\\])', rb"\1", section_match[2])
            else:
                continue
            match = _FETCH_UID.search(metadata)
            if match and int(match[1]) == uid and bool(section_match[1]) == header_only:
                return body
        raise ChannelError("IMAP fetch failed", retryable=True)

    def idle(self, seconds: float) -> bool:
        # A consistently stale STATUS must not turn the wait into a busy loop.
        if self._selection_change is not None and self._selection_change != self._last_rescan:
            self._last_rescan = self._selection_change
            return False
        self._last_rescan = None
        try:
            with self._client.idle(duration=seconds) as idler:
                for typ, _data in idler:
                    if typ.upper() in {"EXISTS", "RECENT"}:
                        break
                    if typ.upper() == "BYE":
                        raise imaplib.IMAP4.abort("Server disconnected during IDLE")
            return True
        except imaplib.IMAP4.error as error:
            # imaplib reports a tagged NO as an error and a tagged BAD during
            # the handshake as an abort, alongside unrelated socket aborts.
            reason = str(error)
            if reason.startswith("idle denied:") or re.match(
                r"unexpected status response: b['\"][A-Z0-9]+ BAD\b", reason, re.IGNORECASE
            ):
                raise IdleRejectedError from None
            raise

    def interrupt(self) -> None:
        with contextlib.suppress(OSError):
            self._client.sock.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._client.logout()
        # LOGOUT can fail before imaplib reaches its socket shutdown.
        with contextlib.suppress(Exception):
            self._client.shutdown()


def send_smtp(settings: EmailSettings, password: str, message: EmailMessage) -> None:
    """Send one mail; classify every failure for reply delivery.

    A failure before the message data was handed over cannot have delivered it;
    one while handing it over without the server's answer may have.
    """
    recipient = str(message["To"])
    context = shared_ssl_context()
    try:
        if settings.smtp_security == "ssl":
            client: smtplib.SMTP = smtplib.SMTP_SSL(
                settings.smtp_host, settings.smtp_port, timeout=_TIMEOUT_SECONDS, context=context
            )
        else:
            client = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=_TIMEOUT_SECONDS)
        try:
            if settings.smtp_security != "ssl":
                client.starttls(context=context)
            client.login(settings.username, password)
        except BaseException:
            # Setup failed before the send's cleanup scope. Do not retain an
            # authenticated or half-negotiated socket while the caller retries.
            with contextlib.suppress(Exception):
                client.close()
            raise
    except smtplib.SMTPAuthenticationError as error:
        if error.smtp_code == 454:
            raise ChannelError(
                "The SMTP server temporarily could not authenticate the account (454)",
                retryable=True,
            ) from None
        raise ChannelError("The SMTP server refused the login") from None
    except smtplib.SMTPResponseException as error:
        # Connection greeting, HELO and STARTTLS refusals carry a reply code
        # even though smtplib also categorizes them as OSError.
        raise _refused("connection setup", error.smtp_code) from None
    except (OSError, smtplib.SMTPException) as error:
        raise ChannelError(
            f"Cannot reach the SMTP server ({type(error).__name__})", retryable=True
        ) from None
    try:
        try:
            code, _reply = client.mail(settings.address)
            if code != 250:
                raise _refused("sender", code)
            code, _reply = client.rcpt(recipient)
            if code not in {250, 251}:
                raise _refused("recipient", code)
        except OSError, smtplib.SMTPServerDisconnected:
            raise ChannelError("The SMTP server closed the connection", retryable=True) from None
        try:
            code, _reply = client.data(message.as_bytes())
            if code != 250:
                raise _refused("message", code)
        except smtplib.SMTPDataError as error:
            raise _refused("message", error.smtp_code) from None
        except OSError, smtplib.SMTPException:
            raise ChannelError(
                "The SMTP server did not confirm the message", possibly_delivered=True
            ) from None
    finally:
        with contextlib.suppress(Exception):
            client.quit()
        with contextlib.suppress(Exception):
            client.close()


def _refused(what: str, code: int) -> ChannelError:
    return ChannelError(f"The SMTP server refused the {what} ({code})", retryable=400 <= code < 500)

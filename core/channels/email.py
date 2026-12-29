"""Email Channel: a mail account read over IMAP and written over SMTP.

A mail from an allowed sender whose domain the receiving server authenticated,
and that no machine sent, enters that correspondent's conversation; every other
mail goes to the bound ``InboundMailSink`` (Cron's email jobs). The Channel
never changes the mailbox: folders open read-only, mails are fetched with
``BODY.PEEK`` and a per-folder UID watermark in ``channels.db`` marks what was
handled. Each adapter owns separate workers for its mailbox and SMTP transactions.
"""

from __future__ import annotations

import asyncio
import contextlib
import imaplib
from collections.abc import Callable
from dataclasses import dataclass, replace
from email.utils import parseaddr
from time import monotonic
from typing import Any, override
from urllib.parse import unquote
from weakref import WeakKeyDictionary

from core.attachments import AttachmentStore
from core.channels._email_messages import (
    ParsedAttachment,
    ParsedMail,
    build_mail,
    conversation_text,
    parse_mail,
    reply_subject,
    subject_from_text,
)
from core.channels._email_state import (
    EmailMailState,
    MailboxWatermark,
    MailThread,
    is_local_message_id,
)
from core.channels._email_transport import (
    IdleRejectedError,
    ImapMailbox,
    IncompleteFetchError,
    MailboxConnection,
    MailSender,
    send_smtp,
)
from core.channels.adapter import (
    ChannelAdapter,
    ConversationFacts,
    DeniedChatFacts,
    DeniedChatLog,
    FileData,
    QuotedMessageFacts,
    ReceivedMessageStore,
    RouteFacts,
    content_blocks_for_attachment,
)
from core.channels.config import (
    ChannelConfig,
    ChannelConfigError,
    ChannelError,
    EmailSettings,
    normalize_email_address,
)
from core.channels.engine import ChannelConversationEngine
from core.channels.mail import (
    HEADER_ONLY_TEXT,
    INCOMPLETE_MAIL_TEXT,
    InboundMailSink,
    MailboxAccount,
    MailboxReference,
)
from core.chat.content_blocks import ContentBlock
from core.utils.logging import get_logger
from core.utils.timestamps import utc_now_timestamp
from core.utils.workers import BoundedWorkerPool, settle_before_cancelling

_LOGGER = get_logger("channels.email")
# Servers end an IDLE after about 30 minutes; renewing earlier keeps it alive.
IDLE_SECONDS = 9 * 60
# Without IDLE, or with several folders to watch, the Channel checks this often.
POLL_SECONDS = 60
# Waits before handling a mail again that its conversation or triggers could not take.
RETRY_SECONDS = (30, 60, 120, 300, 600)

# Tests patch this seam instead of the process-wide ``asyncio.sleep``.
_sleep = asyncio.sleep
_IDLE_PROBE_SECONDS = 3600
_IDLE_EARLY_ABORT_SECONDS = 5
_INTERRUPTED_COMMAND = (
    "Mail formatting makes this command ambiguous. It was not run or sent to the Agent. "
    "Send the command again as plain text."
)


@dataclass
class _IdleHealth:
    last_early_abort: float | None = None
    probe_at: float = 0


# The supervisor keeps a Channel's engine across reconnects and replaces it on
# reconfiguration or stop. The registered account's IDLE health follows it.
_idle_health: WeakKeyDictionary[ChannelConversationEngine, _IdleHealth] = WeakKeyDictionary()


class EmailChannelAdapter(ChannelAdapter):
    """Platform I/O of one email Channel."""

    platform = "email"
    platform_display_name = "Email"

    def __init__(
        self,
        config: ChannelConfig,
        engine: ChannelConversationEngine,
        credential_resolver: Callable[[str], str],
        *,
        attachment_store: AttachmentStore | None,
        received_messages: ReceivedMessageStore,
        mail_state: EmailMailState,
        mail_sink: Callable[[], InboundMailSink | None],
        open_mailbox: Callable[[EmailSettings, str], MailboxConnection] = ImapMailbox,
        send_mail: MailSender = send_smtp,
    ) -> None:
        if config.email is None:
            raise ChannelConfigError("An email Channel needs its email settings")
        password = credential_resolver(config.token_env_var)
        if not isinstance(password, str) or not password:
            raise ChannelConfigError(f"Missing Email credential in {config.token_env_var}")
        self._config = config
        self._settings = config.email
        self._password = password
        self._engine = engine
        self._attachment_store = attachment_store
        self._received = received_messages
        self._mail_state = mail_state
        self._mail_sink = mail_sink
        self._open_mailbox = open_mailbox
        self._send_mail = send_mail
        self._allowed = frozenset(config.allowed_chat_ids)
        self._account = MailboxAccount.from_settings(self._settings)
        self._denied = DeniedChatLog()
        self._mailbox: MailboxConnection | None = None
        self._connected = False
        self._retries: dict[str, tuple[int, float]] = {}  # attempts and next eligible time
        self._short_reads: dict[str, tuple[int, int, int]] = {}  # UIDVALIDITY, UID, attempts
        self._idle = _idle_health.setdefault(engine, _IdleHealth())
        # IMAP (including IDLE) and outbound SMTP use independent connections.
        self._mailbox_pool = BoundedWorkerPool(
            name="channel-email-mailbox", max_workers=1, daemon=True
        )
        self._smtp_pool = BoundedWorkerPool(name="channel-email-smtp", max_workers=1, daemon=True)
        self._smtp_transaction = asyncio.Lock()
        self._sending_id: str | None = None
        self._stopping = False

    # -- Connection -------------------------------------------------------------------

    @override
    async def start(self) -> None:
        self._engine.attach(self)
        mailbox: MailboxConnection | None = None

        def connect() -> None:
            # The pool settles a started worker before propagating cancellation.
            # Keep the connection here so that cancellation cannot lose its result.
            nonlocal mailbox
            mailbox = self._open_mailbox(self._settings, self._password)

        try:
            try:
                await self._mailbox_pool.run(connect)
            except ChannelError:
                raise
            except Exception:
                raise ChannelError("Email connection failed", retryable=True) from None
            assert mailbox is not None
            self._mailbox = mailbox
            # The first pass also proves that every folder exists.
            await self._sync(mailbox)
            self._connected = True
            self._report_connected()
            while True:
                await self._wait(mailbox)
                await self._sync(mailbox)
        except ChannelError:
            raise
        except OSError, imaplib.IMAP4.error:
            raise ChannelError("Email connection lost", retryable=True) from None
        finally:
            self._stopping = True
            self._connected = False
            self._mailbox = None
            try:
                if mailbox is not None:
                    with contextlib.suppress(Exception):
                        await settle_before_cancelling(self._mailbox_pool.run(mailbox.close))
            finally:
                self._mailbox_pool.shutdown(wait=False)
                await settle_before_cancelling(self._close_smtp())

    @override
    async def stop(self) -> None:
        self._stopping = True
        self._connected = False
        mailbox = self._mailbox
        if mailbox is not None:
            mailbox.interrupt()
        await settle_before_cancelling(self._close_smtp())

    async def _close_smtp(self) -> None:
        # A replacement adapter must not reuse this account before its last
        # accepted SMTP message has been recorded (or its failure reported).
        async with self._smtp_transaction:
            self._smtp_pool.shutdown(wait=False)

    def connection_status(self) -> dict[str, Any]:
        return {"connected": self._connected}

    @override
    def denied_chats(self) -> list[DeniedChatFacts]:
        return self._denied.entries()

    async def _mailbox_io(self, mailbox: MailboxConnection, function: Any, *args: Any) -> Any:
        """Run one blocking mailbox call; a cancellation ends a blocking read at once."""
        work = asyncio.ensure_future(self._mailbox_pool.run(function, *args))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            mailbox.interrupt()
            with contextlib.suppress(Exception):
                await work
            raise

    async def _wait(self, mailbox: MailboxConnection) -> None:
        folders = [folder for folder in self._settings.folders if folder not in self._retries]
        now = monotonic()
        next_retry = min((due for _, due in self._retries.values()), default=float("inf"))
        remaining = max(0.0, next_retry - now)
        if not folders:
            await _sleep(remaining)
            return
        if not mailbox.supports_idle or now < self._idle.probe_at or remaining < 1:
            await _sleep(min(POLL_SECONDS, remaining))
            return
        # IDLE watches one folder; the others are checked after each IDLE.
        await self._mailbox_io(mailbox, mailbox.select, folders[0])
        seconds = IDLE_SECONDS if len(self._settings.folders) == 1 else POLL_SECONDS
        started = monotonic()
        if started >= next_retry:
            return
        try:
            if not await self._mailbox_io(
                mailbox, mailbox.idle, min(seconds, next_retry - started)
            ):
                # Selection already saw a change. We have not tested IDLE yet.
                return
        except IdleRejectedError:
            self._defer_idle()
            await _sleep(min(POLL_SECONDS, max(0.0, next_retry - monotonic())))
        except OSError, imaplib.IMAP4.abort:
            if self._connected:
                now = monotonic()
                previous = self._idle.last_early_abort
                if now - started <= _IDLE_EARLY_ABORT_SECONDS:
                    if self._idle.probe_at or (previous is not None and now - previous <= 120):
                        self._defer_idle()
                    self._idle.last_early_abort = now
                else:
                    self._idle.last_early_abort = None
            # This connection is dead. The next supervised adapter inherits the
            # engine's IDLE health and opens a fresh connection for polling.
            raise
        else:
            self._idle.last_early_abort = None
            self._idle.probe_at = 0

    def _defer_idle(self) -> None:
        self._idle.probe_at = monotonic() + _IDLE_PROBE_SECONDS
        _LOGGER.info(
            "Email Channel switched from IMAP IDLE to polling (channel=%s)", self._config.id
        )

    # -- Inbound ----------------------------------------------------------------------

    async def _sync(self, mailbox: MailboxConnection) -> None:
        """Handle each eligible folder in order, independently of its neighbors."""
        for folder in self._settings.folders:
            if folder in self._retries and monotonic() < self._retries[folder][1]:
                continue
            if await self._sync_folder(mailbox, folder):
                self._retries.pop(folder, None)
                self._short_reads.pop(folder, None)
            else:
                attempts = self._retries.get(folder, (0, 0))[0]
                delay = RETRY_SECONDS[min(attempts, len(RETRY_SECONDS) - 1)]
                self._retries[folder] = attempts + 1, monotonic() + delay

    async def _sync_folder(self, mailbox: MailboxConnection, folder: str) -> bool:
        status = await self._mailbox_io(mailbox, mailbox.status, folder)
        database = self._mail_state.database
        watermark = await database.run_async(
            self._mail_state.watermark,
            self._config.id,
            folder,
            account=self._account,
            uid_validity=status.uid_validity,
        )
        if (
            watermark is None
            or watermark.account != self._account
            or watermark.uid_validity != status.uid_validity
            # A position above every assigned UID disproves a legacy account match.
            or (watermark.legacy_receipt and watermark.last_uid >= status.uid_next)
        ):
            if watermark is not None:
                _LOGGER.warning(
                    "Email folder restarts at its newest mail: the mailbox changed (channel=%s)",
                    self._config.id,
                )
            # A new or changed mailbox starts at its next mail, without a backlog.
            await database.run_async(
                self._mail_state.save_watermark,
                self._config.id,
                folder,
                MailboxWatermark(self._account, status.uid_validity, status.uid_next - 1),
            )
            return True
        if status.uid_next - 1 <= watermark.last_uid:
            return True
        selected_validity = await self._mailbox_io(mailbox, mailbox.select, folder)
        if selected_validity is not None and selected_validity != status.uid_validity:
            raise ChannelError("IMAP folder changed while it was opening", retryable=True)
        for uid in await self._mailbox_io(mailbox, mailbox.uids_after, watermark.last_uid):
            try:
                raw, header_only = await self._mailbox_io(mailbox, mailbox.fetch, uid)
                missing_body = HEADER_ONLY_TEXT if header_only else None
            except IncompleteFetchError:
                # Retry this UID on later passes, without holding up healthy folders.
                # A server can consistently overestimate RFC822.SIZE. Never treat
                # an unverified prefix as a complete message or execute it.
                previous = self._short_reads.get(folder)
                key = (status.uid_validity, uid)
                attempts = previous[2] + 1 if previous and previous[:2] == key else 1
                self._short_reads[folder] = (*key, attempts)
                if attempts < 3:
                    return False
                raw = await self._mailbox_io(mailbox, mailbox.fetch_headers, uid)
                if raw and attempts == 3:
                    _LOGGER.warning(
                        "Email Channel used headers after repeated short IMAP reads (channel=%s)",
                        self._config.id,
                    )
                missing_body = INCOMPLETE_MAIL_TEXT
            if raw and not await self._handle_mail(
                raw, missing_body, folder, watermark, uid, selected_validity
            ):
                return False
            self._short_reads.pop(folder, None)
            self._retries.pop(folder, None)
            watermark = replace(watermark, last_uid=uid)
            await database.run_async(
                self._mail_state.save_watermark, self._config.id, folder, watermark
            )
        # A successful search can end in a gap (messages already moved or deleted).
        # Only STATUS's boundary is known to have been assigned before the search.
        if selected_validity == status.uid_validity and watermark.last_uid < status.uid_next - 1:
            await database.run_async(
                self._mail_state.save_watermark,
                self._config.id,
                folder,
                replace(watermark, last_uid=status.uid_next - 1),
            )
        return True

    async def _handle_mail(
        self,
        raw: bytes,
        missing_body: str | None,
        folder: str,
        watermark: MailboxWatermark,
        uid: int,
        selected_validity: int | None,
    ) -> bool:
        """Route one mail; False when its triggers could not take it yet."""
        fallback_id = watermark.fallback_message_id(self._config.id, folder, uid)
        mail: ParsedMail = await self._mailbox_pool.run(
            parse_mail,
            raw,
            fallback_message_id=fallback_id,
            trusted_authserv_ids=self._settings.trusted_authserv_ids,
        )
        if missing_body:
            mail = replace(
                mail,
                text=missing_body,
                text_cut=True,
                command_text="",
                commands_with_values=(),
                interrupted_commands=(),
                attachments=(),
            )
        # A direct client can file a Sent copy under any name without a
        # Channel receipt. Preserve self-mail delivered into a filtered folder.
        address = self._settings.address
        if (
            self._settings.mailbox_access
            and folder != "INBOX"
            and mail.sender == address
            and address not in mail.delivered_to
            and not (mail.has_received_header and address in mail.recipients)
        ):
            return True
        # An IMAP copy can arrive before SMTP confirmation or the outbound
        # record. The current transaction already owns this fresh Message-ID.
        if mail.message_id == self._sending_id or await self._mail_state.database.run_async(
            self._mail_state.is_outbound, self._config.id, mail.message_id
        ):
            return True
        aliases: tuple[str, ...] = ()
        if mail.commented_message_id:
            # A lagging cursor can replay a UID receipted before comments were accepted.
            aliases = (fallback_id,)
        elif mail.header_message_id is None:
            if mail.message_id != fallback_id:
                # An invalid or ambiguous ID such as <unknown> can recur on
                # unrelated mails. Honor old receipts but never write it again.
                aliases = (mail.message_id,)
                mail = replace(mail, message_id=fallback_id)
            elif folder == "INBOX":
                aliases = watermark.inbox_receipt_aliases(self._config.id, uid)
        allowed = mail.sender in self._allowed
        trusted = mail.sender_authenticated or not self._settings.require_sender_authentication
        if allowed and not trusted:
            # The operator sees why an allowed sender gets no answer.
            self._denied.record(chat_id=mail.sender, kind="direct", display_name=mail.sender_name)
        if allowed and trusted and not mail.automatic:
            return await self._to_conversation(mail, aliases)
        sink = self._mail_sink()
        if sink is None:
            return True
        reference = (
            MailboxReference(self._account.key, selected_validity, uid, mail.header_message_id)
            if selected_validity is not None
            and 0 < selected_validity <= 0xFFFFFFFF
            and 0 < uid <= 0xFFFFFFFF
            else None
        )
        try:
            await sink.accept_mail(
                mail.inbound_mail(
                    channel_id=self._config.id,
                    folder=folder,
                    received_at=utc_now_timestamp(),
                    mailbox_reference=reference,
                    receipt_aliases=aliases,
                )
            )
        except Exception:
            log = _LOGGER.debug if folder in self._retries else _LOGGER.warning
            log(
                "Email mail not taken by its triggers; it is handed over again later (channel=%s)",
                self._config.id,
                exc_info=True,
            )
            return False
        return True

    async def _to_conversation(self, mail: ParsedMail, aliases: tuple[str, ...]) -> bool:
        if await self._received.has_received(self._config.id, mail.message_id, *aliases):
            return True
        await self._mail_state.database.run_async(
            self._mail_state.record_message,
            self._config.id,
            mail.message_id,
            MailThread(
                subject=mail.subject,
                references=mail.references,
                has_message_id=mail.header_message_id is not None,
            ),
            outbound=False,
        )
        facts = ConversationFacts(
            platform=self.platform,
            channel_id=self._config.id,
            chat_id=mail.sender,
            user_id=mail.sender,
            user_display_name=mail.sender_name or mail.sender,
            kind="direct",
            message_id=mail.message_id,
            thread_id=mail.message_id,
        )
        claim = self._received.receipt_claim(self._config.id, mail.message_id)
        command = self._engine.prepare_command(mail.command_text)
        # Never run a Command supplied by a form or alt text. Still protect a
        # Secret visible only there, or an argument that would disappear entirely.
        if any(
            (rendered := self._engine.prepare_command(value)) is not None
            and rendered.argument is not None
            and (rendered.secret_argument if command is None else command.argument is None)
            for value in mail.commands_with_values
            if value != mail.command_text
        ) or any(
            self._engine.prepare_command(text) is not None for text in mail.interrupted_commands
        ):
            # Even a rejected Command can carry a Secret. Keep all its content
            # out of Chat, including attachments, and never echo it in the reply.
            await settle_before_cancelling(
                self._engine.interrupt_inbound(facts, claim, _INTERRUPTED_COMMAND, bot_id=None)
            )
            return True
        if command is not None and command.secret_argument and mail.attachments:
            # Even an inline logo must not turn a Secret argument into Run input.
            mail = replace(mail, attachments=())
        text = conversation_text(mail, is_command=command is not None)
        if mail.attachments:
            admission = self._engine.handle_inbound_media(
                facts,
                tuple({"attachment": attachment} for attachment in mail.attachments),
                companion_text=text,
                inbox_claim=claim,
            )
        else:
            admission = self._engine.handle_inbound_text(facts, text, inbox_claim=claim)
        # The engine can finish admission despite cancellation. Stop this
        # mailbox loop after the write settles, before reading another UID.
        await settle_before_cancelling(admission)
        # A mail the conversation could not queue got the busy reply, like a
        # message on any other platform; handing it over again would mail that
        # reply once per retry.
        return True

    # -- Conversation transport -------------------------------------------------------

    def caption_text(self, raw_message: Any) -> str | None:
        return None

    async def build_quoted_message(self, raw_message: Any) -> QuotedMessageFacts | None:
        return None

    async def delete_message(self, platform_target: str, message_id: str) -> bool:
        return False

    def activity_indicator(
        self, platform_target: str, thread_id: str | None = None
    ) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    async def build_media_blocks(self, raw_message: Any) -> list[ContentBlock]:
        attachment: ParsedAttachment = raw_message["attachment"]
        if self._attachment_store is None:
            raise ChannelError("Attachment storage is unavailable")
        self._attachment_store.ensure_within_limit(len(attachment.data))
        record = await self._attachment_store.store_async(attachment.filename, attachment.data)
        return content_blocks_for_attachment(record, text_encoding=attachment.text_encoding)

    async def send_text(
        self,
        platform_target: str,
        text: str,
        *,
        reply_to_message_id: str | None = None,
        thread_id: str | None = None,
        buttons: Any = None,
    ) -> None:
        await self.send(
            text, platform_target, thread_id=thread_id or reply_to_message_id, buttons=buttons
        )

    # -- Outbound ---------------------------------------------------------------------

    @override
    async def send(
        self,
        message: str | None,
        platform_target: str,
        *,
        files: list[FileData] | None = None,
        thread_id: str | None = None,
        buttons: Any = None,
    ) -> None:
        if buttons is not None:
            raise ChannelError("Buttons are not supported on Email")
        if not message and not files:
            raise ChannelConfigError("Provide a message or files")
        recipient = _recipient(platform_target)
        async with self._smtp_transaction:
            if self._stopping:
                raise ChannelError("Email connection is closing", retryable=True)
            await self._send_transaction(message, recipient, files, thread_id)

    async def _send_transaction(
        self,
        message: str | None,
        recipient: str,
        files: list[FileData] | None,
        thread_id: str | None,
    ) -> None:
        database = self._mail_state.database
        thread = (
            await database.run_async(self._mail_state.thread, self._config.id, thread_id)
            if thread_id
            else None
        )
        subject = (
            reply_subject(thread.subject) if thread is not None else subject_from_text(message)
        )
        references = thread.references if thread is not None else ()
        parent_id = thread_id or None
        if thread is not None:
            if not thread.has_message_id:
                parent_id = None
        elif parent_id and is_local_message_id(self._config.id, parent_id):
            parent_id = None
        if parent_id:
            references = (*references, parent_id)

        async def deliver_and_record() -> None:
            mail = await self._smtp_pool.run(
                build_mail,
                sender=self._settings.address,
                recipient=recipient,
                subject=subject,
                text=message,
                files=files,
                is_reply=bool(thread_id),
                in_reply_to=parent_id,
                references=references,
            )
            self._sending_id = str(mail["Message-ID"])
            await self._smtp_pool.run(self._send_mail, self._settings, self._password, mail)
            try:
                await database.run_async(
                    self._mail_state.record_message,
                    self._config.id,
                    self._sending_id,
                    MailThread(subject=subject, references=references),
                    outbound=True,
                )
            except Exception:
                # The mail went out; failing the send now would only invite a duplicate.
                _LOGGER.warning(
                    "Sent email not recorded; a reply to it may not thread (channel=%s)",
                    self._config.id,
                    exc_info=True,
                )

        try:
            await settle_before_cancelling(deliver_and_record())
        finally:
            self._sending_id = None

    @override
    async def ensure_outbound_session(
        self, platform_target: str, *, thread_id: str | None = None
    ) -> RouteFacts:
        address = _recipient(platform_target)
        return await self._engine.ensure_channel_session(
            ConversationFacts(
                platform=self.platform,
                channel_id=self._config.id,
                chat_id=address,
                user_id=address,
                kind="direct",
                thread_id=thread_id,
            )
        )


def _recipient(platform_target: str) -> str:
    """The address of a target, also written as ``mailto:<address>`` or ``Name <address>``."""
    text = platform_target.strip()
    if text[:7].lower() == "mailto:":
        # A Channel target supplies one address. Never send to a literal
        # percent escape, or interpret URI headers as part of the domain.
        try:
            text = "" if "?" in text or "#" in text else unquote(text[7:], errors="strict")
        except UnicodeDecodeError:
            text = ""
    _name, parsed = parseaddr(text)
    address = normalize_email_address(parsed) if parsed else None
    domain = parsed.rpartition("@")[2]
    if address is None or "\r" in text or "\n" in text or "?" in domain or "#" in domain:
        raise ChannelConfigError(
            f'"{platform_target}" is not an email address. '
            "Use the recipient's address, such as name@example.com."
        )
    return address

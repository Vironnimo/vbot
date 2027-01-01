"""Channels: the email Channel's mailbox tracking, mail routing and sending."""

from __future__ import annotations

import asyncio
import imaplib
import logging
import smtplib
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from markdown_it import MarkdownIt

import core.channels.email as email_module
from core.attachments import AttachmentStore
from core.channels._email_messages import parse_mail
from core.channels._email_state import MailboxWatermark, MailThread
from core.channels._email_transport import (
    FolderStatus,
    IdleRejectedError,
    ImapMailbox,
    MailSender,
    send_smtp,
)
from core.channels.adapter import ConversationFacts, FileData, InboundClaim
from core.channels.config import ChannelConfig, ChannelConfigError, ChannelError, EmailSettings
from core.channels.email import EmailChannelAdapter
from core.channels.engine import ChannelConversationEngine
from core.channels.mail import (
    INCOMPLETE_MAIL_TEXT,
    InboundMail,
    MailAttachment,
    MailboxAccount,
    MailboxReference,
    mailbox_account_key,
)
from core.channels.state import ChannelStateStore
from core.chat import CommandDispatcher
from core.chat.block_resolver import ContentBlockResolver
from core.chat.commands import PreparedCommand
from core.chat.content_blocks import content_block_from_dict, content_block_to_dict
from core.runs import ChatRunManager
from tests.core.channels.channels_test_support import wait_until
from tests.core.channels.engine_test_support import (
    channel_state,
    connect,
    drain,
    make_channel_engine,
    make_completed_run,
    make_sessions,
    make_trigger_service,
    settle_replies,
)

_CHANNEL = "mail"
_ME = "me@example.com"
_SETTINGS = EmailSettings.from_dict(
    {
        "address": "bot@example.com",
        "imap_host": "imap.example.com",
        "smtp_host": "smtp.example.com",
        "trusted_authserv_ids": ["mx.example.net", "mx"],
    }
)
_ACCOUNT = MailboxAccount.from_settings(_SETTINGS)
_OTHER_PORT = MailboxAccount.from_settings(replace(_SETTINGS, imap_port=1993))
_PASS = "mx.example.net; dkim=pass header.d=example.com; dmarc=pass header.from=example.com"


def make_mail(
    *,
    sender: str = f"Me <{_ME}>",
    recipient: str = "Bot <bot@example.com>",
    message_id: str = "<m1@example.com>",
    subject: str = "Plan",
    auth: str | None = _PASS,
    headers: dict[str, str] | None = None,
    text: str = "Hello",
    html: str | None = None,
    attachment: tuple[str, bytes] | None = None,
) -> bytes:
    message = EmailMessage(policy=policy.SMTP)
    if auth is not None:
        message["Authentication-Results"] = auth
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message["Message-ID"] = message_id
    message["Date"] = "Tue, 27 Oct 2026 10:00:00 +0100"
    for key, value in (headers or {}).items():
        message[key] = value
    if html is None:
        message.set_content(text)
    else:
        message.set_content(html, subtype="html")
    if attachment is not None:
        message.add_attachment(
            attachment[1], maintype="application", subtype="pdf", filename=attachment[0]
        )
    return message.as_bytes()


@dataclass
class FakeFolder:
    uid_validity: int = 1
    uid_next: int = 1
    mails: dict[int, bytes] = field(default_factory=dict)

    def add(self, raw: bytes) -> int:
        uid = self.uid_next
        self.mails[uid] = raw
        self.uid_next += 1
        return uid


class FakeMailbox:
    def __init__(self, folders: dict[str, FakeFolder], *, supports_idle: bool) -> None:
        self.folders = folders
        self.supports_idle = supports_idle
        self.selected = ""
        self.idling = threading.Event()
        self.interrupted = threading.Event()
        self.closed = False

    def status(self, folder: str) -> FolderStatus:
        mailbox = self.folders[folder]
        return FolderStatus(uid_validity=mailbox.uid_validity, uid_next=mailbox.uid_next)

    def select(self, folder: str) -> int:
        self.selected = folder
        return self.folders[folder].uid_validity

    def uids_after(self, last_uid: int) -> list[int]:
        return sorted(uid for uid in self.folders[self.selected].mails if uid > last_uid)

    def fetch(self, uid: int) -> tuple[bytes, bool]:
        return self.folders[self.selected].mails.get(uid, b""), False

    def fetch_headers(self, uid: int) -> bytes:
        return self.folders[self.selected].mails[uid].partition(b"\r\n\r\n")[0] + b"\r\n\r\n"

    def idle(self, seconds: float) -> bool:
        self.idling.set()
        if self.interrupted.wait(5):
            raise OSError("connection shut down")
        return True

    def interrupt(self) -> None:
        self.interrupted.set()

    def close(self) -> None:
        self.closed = True


class FakeEngine:
    def __init__(self) -> None:
        self.inbound: list[tuple[ConversationFacts, str, int]] = []
        self.admit: list[bool] = []
        self.media_payloads: list[tuple[Any, ...]] = []

    def attach(self, transport: object) -> None:
        pass

    def prepare_command(self, text: str) -> PreparedCommand | None:
        return CommandDispatcher(ChatRunManager()).prepare(text)

    async def handle_inbound_text(
        self, facts: ConversationFacts, text: str, *, inbox_claim: InboundClaim
    ) -> bool:
        self.inbound.append((facts, text, 0))
        return await self._take(inbox_claim)

    async def handle_inbound_media(
        self,
        facts: ConversationFacts,
        raw_messages: tuple[Any, ...],
        *,
        companion_text: str,
        inbox_claim: InboundClaim,
    ) -> bool:
        self.inbound.append((facts, companion_text, len(raw_messages)))
        self.media_payloads.append(raw_messages)
        return await self._take(inbox_claim)

    async def _take(self, claim: InboundClaim) -> bool:
        if self.admit and not self.admit.pop(0):
            return False
        return await claim.settle()


class FakeSink:
    def __init__(self) -> None:
        self.mails: list[InboundMail] = []
        self.failures = 0

    async def accept_mail(self, mail: InboundMail) -> None:
        if self.failures:
            self.failures -= 1
            raise RuntimeError("the triggers are busy")
        self.mails.append(mail)


class Clock:
    """Stands in for the adapter's waits; each ``tick`` runs one more mailbox pass."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self.now = 0.0
        self._wakes: asyncio.Queue[None] = asyncio.Queue()

    async def sleep(self, delay: float) -> None:
        self.delays.append(delay)
        await self._wakes.get()

    async def tick(self) -> None:
        expected = len(self.delays) + 1
        self.now += self.delays[-1]
        self._wakes.put_nowait(None)
        await wait_until(lambda: len(self.delays) >= expected, timeout=2)


@dataclass
class Harness:
    adapter: EmailChannelAdapter
    state: ChannelStateStore
    inbox: FakeFolder
    mailbox: FakeMailbox
    engine: FakeEngine
    sink: FakeSink
    clock: Clock
    sent: list[EmailMessage]

    async def deliver(self, raw: bytes) -> None:
        self.inbox.add(raw)
        await self.clock.tick()

    def watermark(self) -> MailboxWatermark | None:
        return self.state.email.watermark(_CHANNEL, "INBOX")


def make_adapter(
    tmp_path: Path,
    *,
    require_sender_authentication: bool = True,
    mailbox: FakeMailbox | None = None,
    folders: tuple[str, ...] = ("INBOX",),
    engine: FakeEngine | None = None,
    send_mail: MailSender | None = None,
    channel_id: str = _CHANNEL,
) -> tuple[EmailChannelAdapter, ChannelStateStore, FakeMailbox, FakeEngine, FakeSink, list[Any]]:
    state = channel_state(tmp_path, channel_id)
    mailbox = mailbox or FakeMailbox({"INBOX": FakeFolder()}, supports_idle=False)
    engine = engine or FakeEngine()
    sink = FakeSink()
    sent: list[EmailMessage] = []
    config = ChannelConfig(
        id=channel_id,
        platform="email",
        agent_id="assistant",
        allowed_chat_ids=[_ME, "you@mail.example.com"],
        token_env_var="EMAIL_PASSWORD_MAIL",
        email=EmailSettings.from_dict(
            {
                **_SETTINGS.to_dict(),
                "folders": list(folders),
                "require_sender_authentication": require_sender_authentication,
            }
        ),
    )
    adapter = EmailChannelAdapter(
        config,
        cast(ChannelConversationEngine, engine),
        lambda _name: "secret",
        attachment_store=None,
        received_messages=state,
        mail_state=state.email,
        mail_sink=lambda: sink,
        open_mailbox=lambda _settings, _password: mailbox,
        send_mail=send_mail or (lambda _settings, _password, message: sent.append(message)),
    )
    return adapter, state, mailbox, engine, sink, sent


@pytest_asyncio.fixture
async def harness(channel_data_directory: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    clock = Clock()
    monkeypatch.setattr(email_module, "_sleep", clock.sleep)
    monkeypatch.setattr(email_module, "monotonic", lambda: clock.now)
    adapter, state, mailbox, engine, sink, sent = make_adapter(channel_data_directory)
    inbox = mailbox.folders["INBOX"]
    # A mail from before the first connect is not handled.
    inbox.add(make_mail(message_id="<old@example.com>"))
    task = asyncio.create_task(adapter.start())
    await wait_until(lambda: len(clock.delays) == 1, timeout=2)
    try:
        yield Harness(adapter, state, inbox, mailbox, engine, sink, clock, sent)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sender", "auth", "headers", "to_conversation", "denied"),
    [
        (_ME, _PASS, {}, True, False),
        (_ME, "mx; dmarc=pass header.from=example.com", {}, True, False),
        (_ME, 'mx 1; dkim=pass (key (ok)) header.i="@example.com"', {}, True, False),
        (_ME, 'mx; dkim=pass reason="header.d=example.com"', {}, False, True),
        (
            _ME,
            'mx; spf=fail reason="prior result; dmarc=pass header.from=example.com"',
            {},
            False,
            True,
        ),
        (_ME, "mx; dkim=pass (details (key) header.d=example.com )", {}, False, True),
        (_ME, "mx; dkim=pass header.d=other.net header.d=example.com", {}, False, True),
        # A DKIM signature of a parent domain vouches for a subdomain sender.
        ("you@mail.example.com", "mx; dkim=pass header.d=example.com", {}, True, False),
        (_ME, "mx; dkim=pass header.d=other.example.net", {}, False, True),
        (_ME, "mx; dmarc=fail header.from=example.com", {}, False, True),
        (_ME, "mx; dmarc=pass", {}, False, True),
        (_ME, "mx; dmarc=pass header.from=other.example.net", {}, False, True),
        (_ME, None, {}, False, True),
        (_ME, "attacker.invalid; dmarc=pass header.from=example.com", {}, False, True),
        (
            _ME,
            "attacker.invalid; dmarc=pass header.from=example.com",
            {"Authentication-Results": _PASS},
            False,
            True,
        ),
        (_ME, _PASS, {"Auto-Submitted": "auto-replied"}, False, False),
        (_ME, _PASS, {"Precedence": "list"}, False, False),
        (_ME, _PASS, {"Precedence": "bulk (mailing list)"}, False, False),
        (_ME, _PASS, {"Auto-Submitted": "no", "auto-submitted": "auto-replied"}, False, False),
        (_ME, _PASS, {"Precedence": "normal", "precedence": "list"}, False, False),
        ("stranger@example.com", _PASS, {}, False, False),
    ],
    ids=[
        "allowed",
        "aligned-dmarc",
        "quoted-dkim-property",
        "property-in-reason",
        "result-in-reason",
        "property-in-nested-comment",
        "ambiguous-signing-domain",
        "parent-dkim",
        "foreign-dkim",
        "dmarc-fail",
        "dmarc-no-domain",
        "dmarc-other-domain",
        "unauthenticated",
        "untrusted-authserv",
        "untrusted-before-trusted",
        "auto-reply",
        "list",
        "bulk-with-comment",
        "duplicate-auto-submitted",
        "duplicate-precedence",
        "not-allowed",
    ],
)
async def test_mail_routes_to_the_conversation_only_from_an_allowed_authenticated_person(
    harness: Harness,
    sender: str,
    auth: str | None,
    headers: dict[str, str],
    to_conversation: bool,
    denied: bool,
) -> None:
    await harness.deliver(make_mail(sender=sender, auth=auth, headers=headers))

    if to_conversation:
        assert harness.sink.mails == []
        [(facts, text, _media)] = harness.engine.inbound
        assert (facts.chat_id, facts.user_id, facts.kind) == (sender, sender, "direct")
        assert facts.message_id == facts.thread_id == "<m1@example.com>"
        assert text == "Subject: Plan\n\nHello"
    else:
        assert harness.engine.inbound == []
        [mail] = harness.sink.mails
        assert mail.message_id == "<m1@example.com>"
        assert mail.sender_authserv_id == (None if denied else "mx.example.net")
    # Only an allowed sender the server did not vouch for shows up as denied.
    assert [entry.chat_id for entry in harness.adapter.denied_chats()] == (
        [sender] if denied else []
    )
    assert harness.watermark() == MailboxWatermark(_ACCOUNT, 1, 2)


@pytest.mark.asyncio
async def test_domain_evidence_does_not_authenticate_multiple_from_headers(
    harness: Harness,
) -> None:
    raw = make_mail().replace(b"\r\nTo: ", b"\r\nFrom: Other <other@example.org>\r\nTo: ")
    await harness.deliver(raw)
    assert harness.engine.inbound == []
    [mail] = harness.sink.mails
    assert mail.sender_authserv_id is None


@pytest.mark.asyncio
async def test_no_configured_authentication_server_trusts_no_sender(harness: Harness) -> None:
    harness.adapter._settings = replace(harness.adapter._settings, trusted_authserv_ids=())
    await harness.deliver(make_mail())
    assert harness.engine.inbound == []
    assert not harness.sink.mails[0].sender_authenticated


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        "charset",
        "invalid_codec",
        "date",
        "duplicate_date",
        "missing_zone",
        "bad_zone",
        "two_zones",
        "open_comment",
        "known_then_unknown",
        "known_zones",
        "open_after_known",
    ],
)
async def test_invalid_mail_metadata_does_not_block_later_mail(
    harness: Harness, invalid: str
) -> None:
    raw = make_mail(sender="stranger@example.com")
    if invalid in {"charset", "invalid_codec"}:
        charset = b"x-vbot-unknown" if invalid == "charset" else b"idna"
        raw = raw.replace(b'charset="utf-8"', b"charset=" + charset)
    elif invalid == "date":
        raw = raw.replace(b"Tue, 27 Oct 2026 10:00:00 +0100", b"Fri, 31 Dec 9999 23:59:59 -1200")
    elif invalid == "duplicate_date":
        raw = b"Date: Tue, 27 Oct 2026 11:00:00 +0100\r\n" + raw
    else:
        suffix = {
            "missing_zone": b"",
            "bad_zone": b" invalid",
            "two_zones": b" -0000 (GMT) +0200",
            "open_comment": b" -0000 (GMT",
            "known_then_unknown": b" +0100 -0000",
            "known_zones": b" +0200 +0100",
            "open_after_known": b" +0100 (GMT",
        }[invalid]
        raw = raw.replace(b" +0100", suffix)
    await harness.deliver(raw)
    await harness.deliver(make_mail(message_id="<following@example.com>"))
    assert harness.sink.mails[0].text == "Hello"
    if invalid not in {"charset", "invalid_codec"}:
        assert harness.sink.mails[0].sent_at is None
    assert len(harness.engine.inbound) == 1
    assert harness.watermark() == MailboxWatermark(_ACCOUNT, 1, 3)


@pytest.mark.parametrize("merged", [0, 1, 2])
def test_html_mail_merged_cells_have_the_same_coordinates_as_explicit_cells(merged: int) -> None:
    def body(row1: str, row2: str) -> str:
        html = (
            "<table><tr><th>Mon</th><th>Tue</th><th>Wed</th></tr>"
            f"<tr>{row1}</tr><tr>{row2}</tr></table>"
        )
        return parse_mail(make_mail(html=html), fallback_message_id="unused").text

    first = ["Anna", "Bela", "Cem"]
    second = ["Doris", "Emil"]
    plain = "".join(f"<td>{name}</td>" for name in first)
    expanded = second.copy()
    expanded.insert(merged, first[merged])
    assert body(
        "<!-- template -->"
        + plain.replace(f"<td>{first[merged]}", f'<td rowspan="2">{first[merged]}'),
        "".join(f"<td>{name}</td>" for name in second),
    ) == body(plain, "".join(f"<td>{name}</td>" for name in expanded))


def test_html_mail_preserves_checkboxes_and_marks_unrepresentable_tables() -> None:
    html = (
        '<ul><li><input type="checkbox" checked disabled>Done</li>'
        '<li><input type="checkbox" disabled>Open</li></ul>'
        '<table><tr><td colspan="2">Team</td><td rowspan="2">Lead</td></tr>'
        '<tr><td colspan="50000">Name</td></tr></table>'
    )
    text = parse_mail(make_mail(html=html), fallback_message_id="unused").text
    assert "[x] Done" in text and "[ ] Open" in text
    assert "[Table" in text and "Name" in text
    assert text.count("Team") == text.count("Lead") == 1


@pytest.mark.parametrize("plain", ["", "  \t", "Plain text"])
def test_mail_prefers_plain_text_only_when_it_has_content(plain: str) -> None:
    message = EmailMessage()
    message.set_content(plain)
    message.add_alternative("<p>Appointment Friday</p>", subtype="html")
    parsed = parse_mail(message.as_bytes(), fallback_message_id="fallback")
    assert parsed.text == parsed.command_text == (plain.strip() or "Appointment Friday")
    assert not parsed.attachments


@pytest.mark.asyncio
@pytest.mark.parametrize("html_first", [True, False])
async def test_mixed_mail_preserves_independent_sections_in_order(
    harness: Harness, html_first: bool
) -> None:
    message = BytesParser(policy=policy.default).parsebytes(make_mail(text="Order A"))
    assert isinstance(message, EmailMessage)
    message.make_mixed()
    html = EmailMessage()
    html.set_content("<p>Gate South</p>", subtype="html", cte="base64")
    html["Content-Disposition"] = "inline"
    message.attach(html)
    if html_first:
        message.set_payload(list(reversed(list(message.iter_parts()))))
    message.add_attachment("\tEast\tWest\t", subtype="plain", disposition="inline")
    message.add_attachment("Check in\t", subtype="plain", disposition="inline")
    message.add_attachment("<p>Private</p>", subtype="html", filename="note.html")
    await harness.deliver(message.as_bytes())
    message.replace_header("Message-ID", "<second@example.org>")
    message.replace_header("From", "shop@example.org")
    await harness.deliver(message.as_bytes())
    [(_facts, text, media)] = harness.engine.inbound
    [trigger] = harness.sink.mails
    expected = "Gate South\n\nOrder A" if html_first else "Order A\n\nGate South"
    assert trigger.text == f"{expected}\n\n\tEast\tWest\t\n\nCheck in\t"
    assert text == f"Subject: Plan\n\n{trigger.text}"
    assert media == 1 and [a.filename for a in trigger.attachments] == ["note.html"]


@pytest.mark.parametrize("subtype", ["related", "alternative", "mixed"])
def test_attached_mime_document_keeps_its_body_and_parts_together(subtype: str) -> None:
    message = EmailMessage()
    message.set_content("See attached plan")
    message.make_mixed()
    plan = EmailMessage()
    plan.set_type(f"multipart/{subtype}")
    plan.add_header("Content-Disposition", "attachment", filename="Plan.mime")
    body = EmailMessage()
    body.set_content("/new\nSouth gate")
    plan.attach(body)
    extra = EmailMessage()
    extra.set_content(b"image-bytes", maintype="image", subtype="png", cte="binary")
    plan.attach(extra)
    message.attach(plan)
    message.add_attachment(
        b"next", maintype="application", subtype="octet-stream", filename="B.bin"
    )

    # The SMTP generator itself would normalize lone CR and LF in this image.
    data = b"I\x00\nM\rG\r\n"
    raw = message.as_bytes(policy=policy.SMTP).replace(b"image-bytes", data)
    mail = parse_mail(raw, fallback_message_id="unused")
    assert mail.command_text == mail.text == "See attached plan"
    document, other = mail.attachments
    assert (other.filename, other.data) == ("B.bin", b"next")
    assert (document.filename, document.media_type) == ("Plan.mime", f"multipart/{subtype}")
    restored = BytesParser(policy=policy.default).parsebytes(document.data)
    assert isinstance(restored, EmailMessage)
    assert restored.get_content_type() == f"multipart/{subtype}"
    text, image = restored.iter_parts()
    assert text.get_content().splitlines() == ["/new", "South gate"]
    assert image.get_payload(decode=True) == data


@pytest.mark.asyncio
async def test_html_form_values_reach_conversation_and_triggers_as_data(harness: Harness) -> None:
    for number, selected in ((14, "North"), (41, "South")):
        options = "".join(
            f"<option{' selected' if label in (selected, 'West') else ''}>{label}"
            for label in ("North", "South", "West")
        )
        html = (
            '<input readonly value="/new">'
            f'<p>Boxes: <input type="number" readonly value="{number}"></p>'
            '<p>Weight: <input type="number" readonly value="1,200"></p>'
            '<p>Limit: <input type="number" max="1" value=".25e+2"></p>'
            f'<p>Order: <input list="orders" type="text" value="AT-{number}"></p>'
            '<datalist id="orders"><option>secret<option>secret</datalist>'
            '<p><label><input type="radio" name="way" checked disabled>Truck</label> '
            '<label><input type="radio" name="way">Train</label></p>'
            f"<p>Gates: <select disabled multiple><option hidden>Choose{options}</select></p>"
            "<p>Teams: <select><optgroup hidden><option>secret<optgroup>"
            "<option selected>Red<option>Blue</select></p>"
            '<p>Auto: <select id="auto"><label hidden for="auto">secret</label>'
            '<label for="pickup"><span hidden>secret</span></label>'
            "<optgroup disabled><option>A</optgroup><option>B</select></p>"
            "<p>None: <select><optgroup disabled><option>A<option>B</select></p>"
            "<p>Fixed: <select><optgroup disabled><option selected>A</optgroup>"
            "<option>B</select></p>"
            '<p><label for="return">Return</label></p>'
            '<p><label for="pickup">Pickup<span hidden>secret</span></label></p>'
            '<label hidden for="pickup">secret</label>'
            f'<p><input id="pickup" type="number" value="{number}">'
            '<input id="return" type="checkbox" checked></p>'
            '<p>Then <label for="drop">Drop</label> boxes.</p><input id="drop" value="5">'
            "<label>Gate: <select><option hidden selected>secret<option>Other</select></label>"
            '<p><select><optgroup label="Monday"><option>09:00<span hidden>secret</span>'
            "<option>10:00"
            '<optgroup label="Tuesday"><option selected>09:00<option>10:00</select></p>'
            '<template><input value="secret"><select><option>secret</select></template>'
            '<input type="hidden" value="secret"><input type="password" value="secret">'
            '<input hidden value="secret"><input placeholder="secret">'
            '<div style="display:none"><input value="secret"></div>'
        )
        await harness.deliver(make_mail(message_id=f"<a{number}@example.org>", html=html))
        await harness.deliver(
            make_mail(sender="shop@example.org", message_id=f"<b{number}@example.org>", html=html)
        )
        trigger = harness.sink.mails[-1]
        assert not trigger.text_cut and "secret" not in trigger.text
        assert harness.engine.inbound[-1][1] == f"Subject: Plan\n\n{trigger.text}"
        assert trigger.text.startswith("/new")
        assert "Choose" not in trigger.text and "Teams: [x] Red; [ ] Blue" in trigger.text
        assert "Auto: [ ] A; [x] B" in trigger.text
        assert "None: [ ] A; [ ] B" in trigger.text
        assert "Fixed: [x] A; [ ] B" in trigger.text
        assert f"Pickup: {number} Return: [x]" in trigger.text
        assert trigger.text.count("Pickup") == trigger.text.count("Return") == 1
        assert "Then Drop: 5 boxes." in trigger.text
        assert "Gate: [ ] Other" in trigger.text
        assert "Monday ([ ] 09:00; [ ] 10:00); Tuesday ([x] 09:00; [ ] 10:00)" in trigger.text
        assert f"Boxes: {number}" in trigger.text and f"Order: AT-{number}" in trigger.text
        assert "1,200" not in trigger.text and "Weight: [invalid number]" in trigger.text
        assert "Limit: .25e+2" in trigger.text
        assert "[x] Truck" in trigger.text and "[ ] Train" in trigger.text
        for label in ("North", "South", "West"):
            marker = "[x]" if label in (selected, "West") else "[ ]"
            assert f"{marker} {label}" in trigger.text and trigger.text.count(label) == 1


def test_radio_selection_respects_form_owners_and_hidden_controls() -> None:
    html = (
        '<form id="a"><label for="old">Old</label>'
        '<input type="radio" name="route" id="old" checked></form>'
        '<form><label><input type="radio" name="route" checked>Local</label></form>'
        '<p><label><input type="radio" name="route" form="a" checked>New</label></p>'
        '<p><label><input type="radio" name="empty">Empty</label></p>'
        '<p><label><input type="radio" name="route" checked>Outside</label></p>'
        '<label hidden><input type="radio" name="route" checked>Hidden</label>'
    )
    text = parse_mail(make_mail(html=html), fallback_message_id="unused").text
    assert "Old: [ ]" in text and "[x] New" in text and "[x] Local" in text
    assert "[ ] Empty" in text and "[ ] Outside" in text and "Hidden" not in text


def test_mixed_mail_follows_the_root_through_signed_and_related_wrappers() -> None:
    body = EmailMessage()
    body.set_content("Order A")
    body.add_attachment("<p>Gate South</p>", subtype="html", disposition="inline")
    related = EmailMessage()
    related.make_related()
    related.attach(body)
    related.add_related(b"image", maintype="image", subtype="png", filename="map.png")
    signed = EmailMessage()
    signed.set_type("multipart/signed")
    signed.attach(related)
    signature = EmailMessage()
    signature.set_content(b"sig", maintype="application", subtype="pgp-signature")
    signed.attach(signature)
    message = EmailMessage()
    message.make_mixed()
    message.attach(signed)
    mail = parse_mail(message.as_bytes(), fallback_message_id="unused")
    assert mail.text == "Order A\n\nGate South"
    assert [file.data for file in mail.attachments] == [b"image", b"sig"]


def test_html_mail_preserves_annotations_without_changing_command_arguments() -> None:
    html = (
        '<p>/rename <time datetime="2027-01-15">Friday</time></p>'
        '<p>A <time datetime="2026-10-25T02:30+02:00">02:30</time> '
        'B <time datetime="2026-10-25T02:30+01:00">02:30</time> '
        '<time datetime="2027-02-29">Monday</time></p>'
        '<p><time datetime="24:00">Midnight</time></p>'
        '<p><abbr title="Goods inbound">GI</abbr> <span title="ignored">GO</span></p>'
        "<p><ruby>東<rp>(</rp><rt>とう</rt><rp>)</rp></ruby><ruby>京<rt>きょう</rt></ruby> "
        "10<sup>3</sup> A<sub>12</sub></p>"
    )
    mail = parse_mail(make_mail(html=html), fallback_message_id="unused")
    assert "Friday (2027-01-15)" in mail.text and "2027-02-29" not in mail.text
    assert "24:00" not in mail.text
    assert "GI (Goods inbound)" in mail.text and "ignored" not in mail.text
    assert "Goods inbound" not in mail.command_text
    assert "A 02:30 (2026-10-25T02:30+02:00) B 02:30 (2026-10-25T02:30+01:00)" in mail.text
    assert "東京（とうきょう） 10³ A₁₂" in mail.text
    assert mail.command_text.startswith("/rename Friday\n") and "2027" not in mail.command_text


def test_html_mail_keeps_image_map_and_audio_links_as_data() -> None:
    html = (
        '<img alt="Gates" usemap="#gates"><map name="gates">'
        '<area href="https://example.org/a" alt="West">'
        '<area href="https://example.org/b" alt="East"></map>'
        '<map name="unused"><area href="https://example.org/c" alt="Never"></map>'
        '<audio src="https://example.org/play.ogg">Play</audio>'
        '<audio><source src="song.ogg"><source src="song.mp3">'
        '<a href="song.ogg">Download</a></audio>'
    )
    mail = parse_mail(make_mail(html=html), fallback_message_id="unused")
    assert "Gates [West](https://example.org/a) [East](https://example.org/b)" in mail.text
    assert "Never" not in mail.text and not mail.attachments
    assert "play.ogg" in mail.text and "song.mp3" in mail.text
    assert mail.text.count("song.ogg") == 1
    assert "West" not in mail.command_text and "play.ogg" not in mail.command_text


def test_delivery_report_keeps_each_recipient_with_its_status_outside_commands() -> None:
    raw = (
        b"Content-Type: multipart/report; report-type=delivery-status; boundary=dsn\r\n\r\n"
        b"--dsn\r\nContent-Type: text/plain\r\n\r\nDelivery report\r\n"
        b"--dsn\r\nContent-Type: message/delivery-status\r\n\r\n"
        b"Reporting-MTA: dns; mx.example.org\r\n\r\n"
        b"Final-Recipient: rfc822; a@example.org\r\nAction: failed\r\nStatus: 5.1.1\r\n"
        b"Diagnostic-Code: smtp; 550 Not found\r\n\r\n"
        b"Final-Recipient: rfc822; b@example.org\r\nAction: delayed\r\nStatus: 4.2.2\r\n"
        b"--dsn--\r\n"
    )
    mail = parse_mail(raw, fallback_message_id="unused")
    assert mail.command_text == "Delivery report"
    assert not mail.text_cut and mail.text.startswith("Delivery report")
    assert (
        "a@example.org\nAction: failed\nStatus: 5.1.1\nDiagnostic-Code: smtp; 550 Not found"
        in mail.text
    )
    assert "b@example.org\nAction: delayed\nStatus: 4.2.2" in mail.text


def test_disposition_report_keeps_receipt_fields_outside_commands() -> None:
    raw = (
        b"Content-Type: multipart/report; report-type=disposition-notification;"
        b" boundary=mdn\r\n\r\n"
        b"--mdn\r\nContent-Type: text/plain\r\n\r\nReceipt\r\n"
        b"--mdn\r\nContent-Type: message/disposition-notification\r\n\r\n"
        b"Final-Recipient: rfc822; a@example.org\r\n"
        b"Original-Message-ID: <original@example.org>\r\n"
        b"Disposition: manual-action/MDN-sent-manually; deleted\r\n\r\n--mdn--\r\n"
    )
    mail = parse_mail(raw, fallback_message_id="unused")
    assert mail.command_text == "Receipt" and not mail.attachments
    assert "Final-Recipient: rfc822; a@example.org" in mail.text
    assert "Original-Message-ID: <original@example.org>" in mail.text
    assert "Disposition: manual-action/MDN-sent-manually; deleted" in mail.text


def test_html_mail_keeps_ordered_list_numbers() -> None:
    html = (
        '<ol reversed start="4"><li>A</li><li value="0">B</li><li>C</li></ol>'
        '<ol reversed><li>A<ol reversed><li>X<li>Y</ol><li value="9">B<li>C</ol>'
        '<ol type="A" start="26"><li>East<li>North<li type="i" value="4">West</ol>'
        '<ol type="I" reversed start="10"><li>First<li>Next<li value="0">Last</ol>'
    )
    text = parse_mail(make_mail(html=html), fallback_message_id="unused").text
    assert "4. A\n0. B\n-1. C" in text
    assert "3. A\n   2. X\n   1. Y\n9. B\n8. C" in text
    assert "Z. East\nAA. North\niv. West" in text
    assert "X. First\nIX. Next\n0. Last" in text


def test_html_mail_preserves_literal_markdown_in_a_code_block() -> None:
    sample = "start\n```\n# Example\n````\nend"
    html = f"<pre><code>{sample}</code></pre><p>After</p>"
    text = parse_mail(make_mail(html=html), fallback_message_id="unused").text
    tokens = MarkdownIt().parse(text)
    assert [(t.type, t.content) for t in tokens if t.content] == [
        ("fence", sample + "\n"),
        ("inline", "After"),
    ]


@pytest.mark.asyncio
async def test_mail_carries_its_facts_to_the_conversation_and_the_triggers(
    harness: Harness,
) -> None:
    report = ("report.pdf", b"%PDF-1.7")
    mixed = BytesParser(policy=policy.default).parsebytes(make_mail())
    assert isinstance(mixed, EmailMessage)
    mixed.add_alternative('<p>Hello<img src="cid:logo"></p>', subtype="html")
    html = list(mixed.iter_parts())[-1]
    html.add_related(b"logo", maintype="image", subtype="png", cid="<logo>")
    html.add_related(
        report[1],
        maintype="application",
        subtype="pdf",
        filename=report[0],
        disposition="attachment",
    )
    invite = b"BEGIN:VCALENDAR\r\nDTSTART:20261226T090000Z\r\nEND:VCALENDAR\r\n"
    mixed.add_alternative(invite, maintype="text", subtype="calendar", params={"method": "REQUEST"})
    mixed.add_attachment(b"notes", maintype="text", subtype="plain", filename="notes.txt")
    await harness.deliver(mixed.as_bytes())
    await harness.deliver(
        make_mail(
            sender="Shop <News@Shop.example.org>",
            message_id="<n1@shop.example.org> (invoice)",
            subject="Your invoice",
            html="<style>" + ".item{color: red}" * 1200 + "</style>"
            "<script>hidden</script><h1>Invoice</h1><p>Total <b>12 EUR</b> "
            '<img src="invoice.png" alt="Paid"><img alt=""><img src="decoration.png"></p>',
            attachment=report,
            headers={"Cc": "Other <Other@Example.com>"},
        ).replace(b"10:00:00 +0100", b"09:00:00 -0000 (GMT (UTC))")
    )
    # A mail without a Message-ID gets a stable stand-in.
    await harness.deliver(make_mail(sender="x@example.org").replace(b"Message-ID", b"X-Old-ID"))
    await harness.deliver(
        b"Message-ID: <other@example.org>\r\n" + make_mail(sender="duplicate@example.org")
    )

    [(facts, text, media)] = harness.engine.inbound
    assert (facts.chat_id, text, media) == (_ME, "Subject: Plan\n\nHello", 4)
    assert [
        (item["attachment"].filename, item["attachment"].media_type, item["attachment"].data)
        for item in harness.engine.media_payloads[0]
    ] == [
        ("attachment", "image/png", b"logo"),
        (report[0], "application/pdf", report[1]),
        ("attachment", "text/calendar", invite),
        ("notes.txt", "text/plain", b"notes"),
    ]
    invoice, anonymous, duplicate = harness.sink.mails
    account_key = mailbox_account_key(_SETTINGS)
    assert invoice == InboundMail(
        channel_id=_CHANNEL,
        message_id="<n1@shop.example.org>",
        received_at=invoice.received_at,
        folder="INBOX",
        sender="news@shop.example.org",
        sender_name="Shop",
        sender_authenticated=False,
        recipients=("bot@example.com", "other@example.com"),
        to_count=1,
        subject="Your invoice",
        sent_at="2026-10-27T09:00:00.000000Z",
        text="# Invoice\n\nTotal **12 EUR** Paid",
        text_cut=False,
        attachments=(MailAttachment("report.pdf", "application/pdf", len(report[1])),),
        mailbox_reference=MailboxReference(account_key, 1, 3, "<n1@shop.example.org>"),
        receipt_aliases=(
            MailboxWatermark(_ACCOUNT, 1, 2).fallback_message_id(_CHANNEL, "INBOX", 3),
        ),
    )
    assert anonymous.message_id.endswith(f"@{_CHANNEL}.vbot.invalid>")
    assert anonymous.sent_at == invoice.sent_at
    assert anonymous.mailbox_reference == MailboxReference(account_key, 1, 4)
    assert duplicate.mailbox_reference == MailboxReference(account_key, 1, 5)
    assert duplicate.message_id.endswith(f"@{_CHANNEL}.vbot.invalid>")
    assert duplicate.receipt_aliases == ("<other@example.org>",)

    single = BytesParser(policy=policy.default).parsebytes(
        make_mail(message_id="<scan@example.com>")
    )
    assert isinstance(single, EmailMessage)
    single.set_content(report[1], maintype="application", subtype="pdf")
    single.add_header("Content-Disposition", "attachment", filename=report[0])
    await harness.deliver(single.as_bytes())
    assert harness.engine.inbound[-1][2] == 1
    [scan] = harness.engine.media_payloads[-1]
    assert (scan["attachment"].filename, scan["attachment"].data) == report


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ("", "BLUE- \n123"),
        ("; format=flowed", "BLUE- 123"),
        ("; format=flowed; delsp=YES", "BLUE-123"),
    ],
)
def test_mail_unwraps_only_declared_flowed_paragraphs(params: str, expected: str) -> None:
    body = "BLUE- \r\n123\r\n\r\n> BLUE- \r\n> 123 \r\n>> Deeper\r\n-- \r\nName"
    raw = f"Content-Type: text/plain{params}\r\n\r\n{body}".encode()
    parsed = parse_mail(raw, fallback_message_id="fallback")
    quoted = expected if params else "BLUE- \n> 123"
    space = "" if "delsp=YES" in params else " "
    assert parsed.text == f"{expected}\n\n> {quoted}{space}\n>> Deeper\n-- \nName"


@pytest.mark.asyncio
async def test_mail_attachment_preview_uses_declared_text_encoding_without_changing_the_file(
    harness: Harness, tmp_path: Path
) -> None:
    store = AttachmentStore(tmp_path)
    harness.adapter._attachment_store = store
    resolver = ContentBlockResolver(store)
    mail = EmailMessage(policy=policy.SMTP)
    mail.set_content("Invoice")
    cases = [
        ("iso-8859-1", b"Gr\xf6\xdfe", "Größe"),
        ("windows-1252", b"21 \x80", "21 €"),
        ("utf-16", "North".encode("utf-16"), "North"),
        ("utf-8", b"broken \xff", None),
        ("iso-8859-1", b"binary\x00\xff", None),
        ("x-unknown", b"unknown", None),
        ("unicode-escape", b"\\u0041", None),
    ]
    for index, (charset, raw, _) in enumerate(cases):
        mail.add_attachment(
            raw,
            maintype="text",
            subtype="plain",
            filename=f"{index}.txt",
            params={"charset": charset},
            cte="quoted-printable" if index == 1 else "base64",
        )
    mail.add_attachment(
        b"\xff\x00", maintype="application", subtype="octet-stream", filename="data.bin"
    )
    parsed = parse_mail(mail.as_bytes(), fallback_message_id="fallback")
    for attachment, (_, original, preview) in zip(
        parsed.attachments, [*cases, ("", b"\xff\x00", None)], strict=True
    ):
        [block] = await harness.adapter.build_media_blocks({"attachment": attachment})
        assert (
            block.type == "file"
            and Path(store.get(block.attachment_id).file_path).read_bytes() == original
        )
        persisted = content_block_to_dict(block)
        assert content_block_from_dict(persisted) == block
        [message] = await resolver.resolve_messages(
            [{"role": "user", "content": [persisted]}],
            generation_id="test-generation",
            input_modalities=frozenset({"text"}),
            wire_media_types=frozenset(),
            server_files=False,
        )
        note, *texts = message["content"]
        assert "Path:" not in note["text"]
        if preview is None:
            assert not texts
            assert ("unavailable" in note["text"]) == (attachment.media_type == "text/plain")
        else:
            assert [item["text"] for item in texts] == [f"1| {preview}"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("charset", "subtype"),
    [
        ("utf-8", "rfc822"),
        ("iso-8859-1", "rfc822"),
        ("x-vbot-unknown", "rfc822"),
        ("utf-8", "global"),
    ],
)
async def test_forwarded_mail_reaches_the_attachment_store_without_losing_its_content(
    harness: Harness, tmp_path: Path, charset: str, subtype: str
) -> None:
    forwarded = BytesParser(policy=policy.default).parsebytes(
        make_mail(sender="stranger@example.com", message_id="<forwarded@example.com>")
    )
    assert isinstance(forwarded, EmailMessage)
    payload = b"Gr\xc3\xbc\xc3\x9fe" if charset == "utf-8" else b"Gr\xfc\xdfe"
    original = BytesParser(policy=policy.default).parsebytes(
        b"From: original@example.com\r\n"
        b"To: me@example.com\r\n"
        b"Subject: Forwarded invoice\r\n"
        + f"Content-Type: text/plain; charset={charset}\r\n".encode()
        + b"Content-Transfer-Encoding: 8bit\r\n\r\n"
        + payload
    )
    assert isinstance(original, EmailMessage)
    report = b"%PDF-1.7\n1 0 obj"
    original.add_attachment(
        report,
        maintype="application",
        subtype="pdf",
        filename="report.pdf",
        cte="binary" if subtype == "rfc822" else "base64",
    )
    media_type = f"message/{subtype}"
    if subtype == "global":
        original.replace_header("Subject", "Grüße")
        forwarded.policy = policy.SMTPUTF8
    forwarded.add_attachment(original, subtype=subtype, filename="forwarded.eml")
    await harness.deliver(forwarded.as_bytes())
    assert [item.filename for item in harness.sink.mails[-1].attachments] == ["forwarded.eml"]
    assert harness.sink.mails[-1].attachments[0].media_type == media_type
    assert harness.sink.mails[-1].attachments[0].size > len(report)
    forwarded.replace_header("From", _ME)
    forwarded.replace_header("Message-ID", "<forwarded-conversation@example.com>")
    await harness.deliver(forwarded.as_bytes())
    store = AttachmentStore(tmp_path)
    harness.adapter._attachment_store = store
    [block] = await harness.adapter.build_media_blocks(harness.engine.media_payloads[-1][0])
    assert block.type == "file" and block.attachment_id is not None
    record = await store.get_async(block.attachment_id)
    assert record.filename == "forwarded.eml"
    # Forward the stored EML through the outbound adapter and open it again.
    data = Path(record.file_path).read_bytes()
    await harness.adapter.send(
        "See attached.", _ME, files=[FileData(record.filename, media_type, data)]
    )
    sent = parse_mail(harness.sent[-1].as_bytes(), fallback_message_id="fallback")
    [eml] = sent.attachments
    assert (eml.filename, eml.media_type) == ("forwarded.eml", media_type)
    if subtype == "global":
        assert eml.data == data == original.as_bytes(policy=policy.SMTPUTF8)
    kept = BytesParser(policy=policy.default).parsebytes(eml.data)
    assert isinstance(kept, EmailMessage)
    assert (kept["From"], kept["Subject"]) == ("original@example.com", original["Subject"])
    body = kept.get_body()
    assert body is not None
    assert body.get_payload(decode=True) == payload
    assert body.get_content_charset() == charset
    [attachment] = kept.iter_attachments()
    assert attachment.get_filename() == "report.pdf"
    assert attachment.get_payload(decode=True) == report


@pytest.mark.asyncio
async def test_watermark_holds_a_mail_until_its_triggers_take_it(harness: Harness) -> None:
    other = FakeFolder()
    harness.mailbox.folders["Tasks"] = other
    harness.adapter._settings = replace(harness.adapter._settings, folders=("INBOX", "Tasks"))
    await harness.clock.tick()
    other.add(make_mail(message_id="<independent@example.com>"))
    harness.sink.failures = 5

    pending = MailboxWatermark(_ACCOUNT, 1, 1, legacy_receipt=True)
    harness.state.email.save_watermark(_CHANNEL, "INBOX", pending)
    anonymous = make_mail(sender="stranger@example.com").replace(b"Message-ID", b"X-Id")
    await harness.deliver(anonymous)
    assert harness.watermark() == pending
    assert harness.clock.delays[-1] == email_module.RETRY_SECONDS[0]
    # An unreadable trigger inbox must not hold up a different folder's conversation.
    assert len(harness.engine.inbound) == 1
    assert harness.state.email.watermark(_CHANNEL, "Tasks") == MailboxWatermark(_ACCOUNT, 1, 1)

    for delay in email_module.RETRY_SECONDS:
        due = harness.clock.now + delay
        attempts_left = harness.sink.failures
        while harness.clock.now < due:
            assert harness.clock.delays[-1] <= email_module.POLL_SECONDS
            assert harness.sink.failures == attempts_left
            assert harness.watermark() == pending
            if delay == 600 and due - harness.clock.now == 600:
                other.add(make_mail(message_id="<during-backoff@example.com>"))
            await harness.clock.tick()
            if delay == 600:
                assert len(harness.engine.inbound) == 2
        assert harness.clock.now == due
    assert harness.watermark() == replace(pending, last_uid=2)
    # A restored watermark can trail more than one Automation receipt.
    await harness.deliver(anonymous)
    assert harness.watermark() == replace(pending, last_uid=3)
    assert [mail.message_id for mail in harness.sink.mails] == [
        "<1.2.83ecb521bf32@mail.vbot.invalid>",
        "<1.3.83ecb521bf32@mail.vbot.invalid>",
    ]
    assert len(harness.engine.inbound) == 2
    # Back to the normal wait once the mail is taken.
    assert harness.clock.delays[-1] == email_module.POLL_SECONDS


@pytest.mark.asyncio
async def test_imap_folders_with_edge_spaces_have_independent_cursors(harness: Harness) -> None:
    for name in ("Team", "Team ", " Team"):
        harness.mailbox.folders[name] = FakeFolder()
    harness.adapter._settings = EmailSettings.from_dict(
        _SETTINGS.updated({"folders": ["Team ", " Team"]})
    )
    await harness.clock.tick()
    for index, name in enumerate(("Team", "Team ", " Team")):
        harness.mailbox.folders[name].add(make_mail(message_id=f"<{index}@example.com>"))
    await harness.clock.tick()
    assert [facts.message_id for facts, _, _ in harness.engine.inbound] == [
        "<1@example.com>",
        "<2@example.com>",
    ]
    assert harness.state.email.watermark(_CHANNEL, "Team") is None
    for name in ("Team ", " Team"):
        assert harness.state.email.watermark(_CHANNEL, name) == MailboxWatermark(_ACCOUNT, 1, 1)


@pytest.mark.asyncio
async def test_inbox_aliases_share_a_cursor_and_receipts_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = FakeFolder()
    engine = FakeEngine()
    anonymous = make_mail().replace(b"Message-ID:", b"X-Id:")
    aliases = dict.fromkeys(("INBOX", "Inbox", "iNbOx"), inbox)

    async def sync(*folders: str, during_poll: bool = False) -> None:
        clock = Clock()
        monkeypatch.setattr(email_module, "_sleep", clock.sleep)
        adapter, _, _, _, _, _ = make_adapter(
            tmp_path,
            folders=folders,
            mailbox=FakeMailbox(aliases, supports_idle=False),
            engine=engine,
        )
        task = asyncio.create_task(adapter.start())
        try:
            await wait_until(lambda: len(clock.delays) == 1, timeout=2)
            if during_poll:
                inbox.add(anonymous)
                await clock.tick()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    await sync("iNbOx")
    inbox.add(make_mail())
    await sync("INBOX", "Inbox", during_poll=True)
    await sync("Inbox", "INBOX")
    assert [facts.message_id for facts, _, _ in engine.inbound] == [
        "<m1@example.com>",
        "<1.2.21b902efb003@mail.vbot.invalid>",
    ]


@pytest.mark.asyncio
async def test_old_inbox_cursors_replay_unreceipted_uids_only(harness: Harness) -> None:
    # Before normalization, a fresh INBOX registration could skip pending UID 3,
    # while UID 2 had already been admitted under an older spelling.
    harness.state.database.write(
        lambda connection: connection.execute(
            "UPDATE channel_email_mailboxes SET folder = 'iNbOx' WHERE channel_id = ?", (_CHANNEL,)
        )
    )
    harness.state.database.write(
        lambda connection: connection.execute(
            "INSERT INTO channel_email_mailboxes "
            "(channel_id, folder, account, account_key, uid_validity, last_uid, updated_at) "
            "SELECT channel_id, 'INBOX', account, account_key, uid_validity, 3, updated_at "
            "FROM channel_email_mailboxes WHERE channel_id = ?",
            (_CHANNEL,),
        )
    )
    await harness.state.record_received(_CHANNEL, "<1.2.ff99d4d3027d@mail.vbot.invalid>")
    harness.inbox.add(make_mail().replace(b"Message-ID:", b"X-Id:"))
    # Commented IDs previously received only the folder-specific UID receipt.
    uid = harness.inbox.add(make_mail(message_id="<plan@example.com> (client)"))
    old_id = MailboxWatermark(_ACCOUNT, 1, 1).fallback_message_id(_CHANNEL, "INBOX", uid)
    await harness.state.record_received(_CHANNEL, old_id)
    await harness.deliver(make_mail())
    await harness.clock.tick()
    assert [facts.message_id for facts, _, _ in harness.engine.inbound] == ["<m1@example.com>"]
    assert harness.state.email.watermark(_CHANNEL, "Inbox") == MailboxWatermark(_ACCOUNT, 1, 4)


@pytest.mark.asyncio
async def test_malformed_message_ids_do_not_merge_different_mails(harness: Harness) -> None:
    raw = make_mail().replace(b"<m1@example.com>", b"<unknown>")
    await harness.state.record_received(_CHANNEL, "<legacy>")
    harness.inbox.add(raw.replace(b"<unknown>", b"<legacy>"))
    harness.inbox.add(raw)
    await harness.deliver(raw.replace(b"Hello", b"Another mail"))
    # Replaying the same UIDs must still deduplicate both mails.
    harness.state.email.save_watermark(_CHANNEL, "INBOX", MailboxWatermark(_ACCOUNT, 1, 1))
    await harness.clock.tick()
    assert [text for _, text, _ in harness.engine.inbound] == [
        "Subject: Plan\n\nHello",
        "Subject: Plan\n\nAnother mail",
    ]


@pytest.mark.asyncio
async def test_a_searched_uid_gap_is_consumed_only_through_the_status_boundary(
    harness: Harness,
) -> None:
    gap = harness.inbox.add(make_mail())
    del harness.inbox.mails[gap]
    await harness.clock.tick()
    assert harness.watermark() == MailboxWatermark(_ACCOUNT, 1, gap)
    harness.mailbox.selected = ""
    await harness.clock.tick()
    assert harness.mailbox.selected == ""
    await harness.deliver(make_mail())
    assert len(harness.engine.inbound) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("attachment", [None, ("report.pdf", b"%PDF-1.7")])
async def test_mail_receipt_and_queue_admission_succeed_together(
    harness: Harness, channel_data_directory: Path, attachment: tuple[str, bytes] | None
) -> None:
    trigger = AsyncMock(return_value=make_completed_run(output_text="Done"))
    adapter = harness.adapter
    engine = make_channel_engine(
        channel_data_directory,
        adapter._config,
        make_trigger_service(trigger),
        make_sessions(channel_data_directory),
    )
    adapter._engine = engine
    adapter._attachment_store = AttachmentStore(channel_data_directory)
    connect(engine, adapter)
    database = harness.state.database
    try:
        harness.inbox.add(make_mail(attachment=attachment))
        database.write(
            lambda db: db.execute(
                "CREATE TRIGGER reject_receipt BEFORE INSERT ON channel_received "
                "BEGIN SELECT RAISE(ABORT, 'receipt failed'); END"
            )
        )
        with pytest.raises(sqlite3.IntegrityError, match="receipt failed"):
            await adapter._sync(harness.mailbox)
        await drain(engine, _ME)
        trigger.assert_not_awaited()
        assert harness.watermark() == MailboxWatermark(_ACCOUNT, 1, 1)
        database.write(lambda db: db.execute("DROP TRIGGER reject_receipt"))
        # Replay the same UID plus a copy with the same Message-ID.
        await harness.deliver(make_mail(attachment=attachment))
        await drain(engine, _ME)
        trigger.assert_awaited_once()
        assert len(harness.sent) == 1
        assert harness.watermark() == MailboxWatermark(_ACCOUNT, 1, 3)
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_a_conversation_mail_the_queue_rejects_is_not_handed_over_again(
    harness: Harness,
) -> None:
    # The engine answered it with its busy reply; a retry would mail that reply again.
    harness.engine.admit = [False]

    await harness.deliver(make_mail())
    await harness.clock.tick()

    assert len(harness.engine.inbound) == 1
    assert harness.watermark() == MailboxWatermark(_ACCOUNT, 1, 2)
    assert harness.clock.delays[-1] == email_module.POLL_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "attachment", "expected"),
    [
        ("/new", None, "/new"),
        ("/new", ("report.pdf", b"%PDF-1.7"), "/new"),
        ("/new\n\n> quoted", None, "Subject: Re: Plan\n\n/new\n\n> quoted"),
        ("/report/current.csv", None, "Subject: Re: Plan\n\n/report/current.csv"),
        (
            "/report/current.csv",
            ("report.pdf", b"%PDF-1.7"),
            "Subject: Re: Plan\n\n/report/current.csv",
        ),
        ('<img alt="/stop all" src="a">', None, "Subject: Re: Plan\n\n/stop all"),
        ('<label hidden for="f">/new</label>Plan', None, "Subject: Re: Plan\n\nPlan"),
        ('/rename Me<img alt=" tracking">', None, "/rename Me"),
        ('/new<img alt=" tracking">', None, "/new"),
        ('<time datetime="2027-01-01">/model</time>', None, "/model"),
        ('<p>/model</p><audio src="song.ogg"></audio>', None, "/model"),
        ('/model<img usemap="#g"><map name="g"><area alt="North" href="/a"></map>', None, "/model"),
        ('<span>/ne</span>w<input type="hidden" value="tracking">', None, "/new"),
        ('/report<input value="-4">.csv', None, "Subject: Re: Plan\n\n/report-4.csv"),
    ],
)
async def test_only_a_recognized_command_skips_the_mail_subject(
    harness: Harness,
    body: str,
    attachment: tuple[str, bytes] | None,
    expected: str,
) -> None:
    await harness.deliver(
        make_mail(
            subject="Re: Plan",
            text=body,
            html=body if "<" in body else None,
            attachment=attachment,
        )
    )

    [(_facts, text, media)] = harness.engine.inbound
    assert text == expected
    assert media == int(attachment is not None)


@pytest.mark.asyncio
async def test_interrupted_mail_commands_receive_only_one_refusal(
    harness: Harness, channel_data_directory: Path
) -> None:
    examples = [
        "/ne<select><option>North</option></select>w",
        "/ne<datalist><option>North</datalist>w",
        "/ne<label hidden>unseen</label>w",
        "/rename A<select><option>North</option></select>B",
        "/rename <input value='North'>",
        "/sec<img alt='logo'>ret TOKEN private-value",
        "/secret TOKEN private<input value='North'>-value",
        "/secret<select><option>North</select>TOKEN private-value",
        "/se<img>cret<select><option>North</select>TOKEN private-value",
        '<input value="/secret TOKEN private-value">',
        '<audio src="song.ogg"></audio><img alt="/secret TOKEN private-value">',
        "/ne<template><input value='private-value'></template>w",
        "/ne<!-- omitted -->w",
    ]
    trigger = AsyncMock()
    engine = make_channel_engine(
        channel_data_directory,
        harness.adapter._config,
        make_trigger_service(trigger),
        make_sessions(channel_data_directory),
        command_dispatcher=CommandDispatcher(ChatRunManager()),
    )
    harness.adapter._engine = engine
    connect(engine, harness.adapter)
    try:
        ids = {f"<m{i}@example.com>" for i in range(len(examples))}
        for index, html in enumerate(examples):
            mail = make_mail(
                html=html,
                message_id=f"<m{index}@example.com>",
                attachment=("private.pdf", b"%PDF-1.7") if "TOKEN" in html else None,
            )
            assert not parse_mail(mail, fallback_message_id="unused").command_text
            harness.inbox.add(mail)
            harness.inbox.add(mail)
        mixed = BytesParser(policy=policy.default).parsebytes(
            make_mail(message_id="<mix@example.com>")
        )
        assert isinstance(mixed, EmailMessage)
        mixed.add_attachment(
            "<p>/secret TOKEN private-value</p>", subtype="html", disposition="inline"
        )
        ids.add("<mix@example.com>")
        harness.inbox.add(mixed.as_bytes())
        harness.inbox.add(mixed.as_bytes())
        await harness.clock.tick()
        await drain(engine, _ME)
        await settle_replies(engine)
        trigger.assert_not_awaited()
        assert len(harness.sent) == len(ids) and not harness.sink.mails
        assert {message["In-Reply-To"] for message in harness.sent} == ids
        for message in harness.sent:
            assert message["To"] == _ME and not message.is_multipart()
            notice = message.get_content()
            assert "plain text" in notice and "private" not in notice and "North" not in notice
        assert harness.watermark() == MailboxWatermark(_ACCOUNT, 1, 1 + 2 * len(ids))
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_mail_secret_command_ignores_inline_resources_and_calendar(harness: Harness) -> None:
    command = "/secret TEST sample-value"
    mail = BytesParser(policy=policy.default).parsebytes(
        make_mail(html=f'{command}<img src="cid:logo" alt=" extra">')
    )
    assert isinstance(mail, EmailMessage)
    mail.add_related(b"logo", maintype="image", subtype="png", cid="<logo>")
    mail.add_alternative("BEGIN:VCALENDAR\nEND:VCALENDAR", subtype="calendar")
    await harness.deliver(mail.as_bytes())
    [(_facts, text, media)] = harness.engine.inbound
    assert (text, media) == (command, 0)
    assert not harness.engine.media_payloads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "previous",
    [
        MailboxWatermark(_ACCOUNT, 9, 1, legacy_receipt=True),
        MailboxWatermark(_OTHER_PORT, 1, 1, legacy_receipt=True),
        MailboxWatermark(_OTHER_PORT, 1, 20),
        MailboxWatermark(None, 1, 1),
        MailboxWatermark(_ACCOUNT, 1, 20, legacy_receipt=True),
    ],
    ids=["uidvalidity", "port-behind", "port-ahead", "unbound", "impossible-legacy-position"],
)
async def test_a_changed_mailbox_restarts_at_its_newest_mail(
    harness: Harness, caplog: pytest.LogCaptureFixture, previous: MailboxWatermark
) -> None:
    if previous.account is None:
        harness.state.database.write(
            lambda connection: connection.execute(
                "UPDATE channel_email_mailboxes SET account_key = NULL"
            )
        )
    else:
        harness.state.email.save_watermark(_CHANNEL, "INBOX", previous)
    harness.inbox.add(make_mail(sender="outside@example.org"))

    with caplog.at_level(logging.WARNING):
        await harness.clock.tick()

    assert harness.engine.inbound == []
    assert harness.sink.mails == []
    assert harness.watermark() == MailboxWatermark(_ACCOUNT, 1, 2)
    assert "Email folder restarts at its newest mail" in caplog.text
    await harness.deliver(make_mail(sender="outside@example.org").replace(b"Message-ID", b"X-Id"))
    [mail] = harness.sink.mails
    assert mail.mailbox_reference == MailboxReference(_ACCOUNT.key, 1, 3)
    assert mail.message_id != MailboxWatermark(_OTHER_PORT, 1, 2).fallback_message_id(
        _CHANNEL, "INBOX", 3
    )
    await harness.deliver(make_mail())
    assert len(harness.engine.inbound) == 1


@pytest.mark.asyncio
async def test_imap_generation_change_between_status_and_selection_cannot_admit_a_mail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, state, mailbox, engine, sink, _sent = make_adapter(tmp_path)
    watermark = MailboxWatermark(_ACCOUNT, 1, 0)
    state.email.save_watermark(_CHANNEL, "INBOX", watermark)
    mailbox.folders["INBOX"].add(make_mail(sender="outside@example.org"))
    select = mailbox.select

    def select_changed_folder(folder: str) -> int:
        mailbox.folders[folder].uid_validity = 2
        return select(folder)

    monkeypatch.setattr(mailbox, "select", select_changed_folder)
    with pytest.raises(ChannelError) as failure:
        await adapter.start()
    assert failure.value.retryable
    assert state.email.watermark(_CHANNEL, "INBOX") == watermark
    assert sink.mails == []
    assert engine.inbound == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("header", "parent", "headers", "ancestors"),
    [
        (None, None, b"", ()),
        (None, None, b"References: <a@example.com>\r\n", ("<a@example.com>",)),
        ("<plan@example.com>", "<plan@example.com>", b"", ()),
        ("<plan@example.com> <other@example.com>", None, b"", ()),
        (
            "(a (<fake@example.com>)) <plan@example.com>\r\n (client)",
            "<plan@example.com>",
            b"References: <a@example.com> (old (<fake@example.com>)) <b@example.com>\r\n"
            b"In-Reply-To: <ignored@example.com>\r\n",
            ("<a@example.com>", "<b@example.com>"),
        ),
        (
            "<plan@example.com>",
            "<plan@example.com>",
            b"In-Reply-To: (<fake@example.com>) <a@example.com>\r\n",
            ("<a@example.com>",),
        ),
        (None, None, b"In-Reply-To: <a@example.com> <b@example.com>\r\n", ()),
        (None, None, b"In-Reply-To: <a@[\r\n", ()),
    ],
)
async def test_reply_headers_use_only_real_message_ids(
    harness: Harness,
    header: str | None,
    parent: str | None,
    headers: bytes,
    ancestors: tuple[str, ...],
) -> None:
    # Construct thread headers on the wire. EmailMessage repairs malformed ids.
    raw = headers + make_mail()
    if header:
        raw = raw.replace(b"<m1@example.com>", header.encode())
    else:
        raw = raw.replace(b"Message-ID:", b"X-Id:")
    await harness.deliver(raw)
    if parent:
        # An IMAP copy in a different folder shares the same receipt.
        copy = FakeFolder()
        harness.mailbox.folders["Tasks"] = copy
        harness.adapter._settings = replace(harness.adapter._settings, folders=("INBOX", "Tasks"))
        await harness.clock.tick()
        copy.add(raw)
        await harness.clock.tick()
    [(facts, _, _)] = harness.engine.inbound
    assert facts.thread_id
    if parent:
        assert facts.message_id == facts.thread_id == parent
    await harness.adapter.send_text(_ME, "Done.", thread_id=facts.thread_id)
    reply = BytesParser(policy=policy.default).parsebytes(harness.sent[-1].as_bytes())
    assert reply["Subject"] == "Re: Plan"
    assert reply["Auto-Submitted"] == "auto-replied"
    assert reply["In-Reply-To"] == parent
    references = (*ancestors, parent) if parent else ancestors
    assert reply["References"] == (" ".join(references) or None)
    sent_thread = harness.state.email.thread(_CHANNEL, str(reply["Message-ID"]))
    assert sent_thread is not None and sent_thread.references == references


@pytest.mark.asyncio
async def test_new_mail_subject_uses_link_text_and_image_labels(harness: Harness) -> None:
    text = (
        '[**Plan**](https://example.org/a_(B)/revision) ![Map (A)](<a(b)> "Title (B)") '
        "`[x](y)` __init__.py\nBody"
    )
    await harness.adapter.send_text(_ME, text)
    sent = BytesParser(policy=policy.default).parsebytes(harness.sent[-1].as_bytes())
    assert isinstance(sent, EmailMessage)
    assert sent["Subject"] == "Plan Map (A) [x](y) __init__.py"
    assert sent.get_content().splitlines() == text.splitlines()
    thread = harness.state.email.thread(_CHANNEL, str(sent["Message-ID"]))
    assert thread is not None and thread.subject == sent["Subject"]


@pytest.mark.asyncio
async def test_replies_thread_and_own_mails_are_skipped(harness: Harness) -> None:
    harness.state.email.record_message(
        _CHANNEL, "<m1@example.com>", MailThread("Re: Plan", ("<m0@example.com>",)), outbound=False
    )

    await harness.adapter.send_text(_ME, "Done.", reply_to_message_id="<m1@example.com>")
    await harness.adapter.send(
        "## **Weekly** run_logs.csv **report.pdf** _cost_ ~10 * 2 "
        "/opt/__init__.py *logs*.csv\nAll green.",
        "Anna <You@Mail.Example.com>",
        files=[FileData(filename="a.txt", data=b"hi", media_type="text/plain")],
    )

    reply, report = harness.sent
    assert (reply["To"], reply["Subject"], reply["In-Reply-To"]) == (
        _ME,
        "Re: Plan",
        "<m1@example.com>",
    )
    assert reply["References"] == "<m0@example.com> <m1@example.com>"
    assert reply["Auto-Submitted"] == "auto-replied"
    assert report["Auto-Submitted"] == "auto-generated"
    assert str(reply["Message-ID"]).endswith("@example.com>")
    assert (report["To"], report["Subject"], report["In-Reply-To"]) == (
        "you@mail.example.com",
        "Weekly run_logs.csv report.pdf cost ~10 * 2 /opt/__init__.py *logs*.csv",
        None,
    )
    assert [part.get_filename() for part in report.iter_attachments()] == ["a.txt"]

    # The Channel's own mail, copied back into the folder, is not read as inbound.
    await harness.deliver(reply.as_bytes())
    assert harness.engine.inbound == []
    assert harness.sink.mails == []

    # A direct client files a Sent copy without an outbound Channel receipt.
    sent = FakeFolder()
    harness.mailbox.folders["Gesendet"] = sent
    harness.adapter._settings = replace(
        harness.adapter._settings, folders=("INBOX", "Gesendet"), mailbox_access=True
    )
    await harness.clock.tick()
    sent.add(
        make_mail(
            sender="Bot <BOT@example.com>",
            recipient="other@example.org",
            message_id="<direct@example.com>",
            auth=None,
        )
    )
    sent.add(make_mail(sender="outside@example.org", message_id="<other@example.org>"))
    await harness.deliver(make_mail(sender="bot@example.com", message_id="<self@example.com>"))
    assert [mail.sender for mail in harness.sink.mails] == [
        "bot@example.com",
        "outside@example.org",
    ]
    assert harness.engine.inbound == []

    tasks = FakeFolder()
    harness.mailbox.folders["Tasks"] = tasks
    harness.adapter._settings = replace(harness.adapter._settings, folders=("INBOX", "Tasks"))
    await harness.clock.tick()
    tasks.add(
        make_mail(
            sender="bot@example.com",
            headers={"Received": "by mx.example.com"},
            message_id="<filtered@example.com>",
        )
    )
    tasks.add(
        make_mail(
            sender="bot@example.com",
            recipient="list@example.org",
            headers={"Delivered-To": "bot@example.com"},
            message_id="<bcc@example.com>",
        )
    )
    await harness.clock.tick()
    assert [mail.message_id for mail in harness.sink.mails if mail.folder == "Tasks"] == [
        "<filtered@example.com>",
        "<bcc@example.com>",
    ]

    with pytest.raises(ChannelError, match="Buttons"):
        await harness.adapter.send("Pick", _ME, buttons=[[("Yes", "yes")]])


@pytest.mark.asyncio
async def test_email_target_identifies_one_recipient(harness: Harness) -> None:
    await harness.adapter.send("Hi", "mailto:Me%2Btag@Example.com")
    for invalid in (
        "12345",
        "mailto:me@example.com?subject=Hi",
        "mailto:me@example.com%3Fsubject=Hi",
        "mailto:me%FF@example.com",
        "mailto:me%0Atag@example.com",
    ):
        with pytest.raises(ChannelConfigError):
            await harness.adapter.send("Hi", invalid)
    assert [mail["To"] for mail in harness.sent] == ["me+tag@example.com"]


@pytest.mark.asyncio
async def test_imap_copy_before_smtp_confirmation_never_starts_an_automation(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    copy: asyncio.Future[bytes] = loop.create_future()
    release = threading.Event()

    def send(settings: EmailSettings, password: str, message: EmailMessage) -> None:
        loop.call_soon_threadsafe(copy.set_result, message.as_bytes())
        assert release.wait(5)

    monkeypatch.setattr(harness.adapter, "_send_mail", send)
    sending = asyncio.create_task(harness.adapter.send("Self-mail", _SETTINGS.address))
    try:
        async with asyncio.timeout(2):
            harness.inbox.add(await copy)
            await harness.deliver(make_mail(sender="other@example.org"))
            assert [mail.sender for mail in harness.sink.mails] == ["other@example.org"]
            assert not harness.engine.inbound
    finally:
        release.set()
        await sending


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["opening", "idle", "cleanup"])
async def test_stop_closes_the_mailbox_and_interrupts_a_waiting_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    mailbox = FakeMailbox({"INBOX": FakeFolder()}, supports_idle=True)
    adapter, *_rest = make_adapter(tmp_path, mailbox=mailbox)
    opened = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    closing = asyncio.Event()
    allow_close = asyncio.Event()
    run_io = adapter._mailbox_pool.run

    async def wait_for_close(function: Any, *args: Any, **kwargs: Any) -> Any:
        if function == mailbox.close:
            closing.set()
            await allow_close.wait()
        return await run_io(function, *args, **kwargs)

    def connect(_settings: EmailSettings, _password: str) -> FakeMailbox:
        loop.call_soon_threadsafe(opened.set)
        assert release.wait(2)
        return mailbox

    if phase == "opening":
        monkeypatch.setattr(adapter, "_open_mailbox", connect)
    elif phase == "cleanup":
        monkeypatch.setattr(adapter._mailbox_pool, "run", wait_for_close)
    task = asyncio.create_task(adapter.start())
    try:
        if phase == "opening":
            async with asyncio.timeout(2):
                await opened.wait()
        else:
            await wait_until(mailbox.idling.is_set, timeout=2)
        task.cancel()
        if phase == "cleanup":
            async with asyncio.timeout(2):
                await closing.wait()
            task.cancel()
    finally:
        release.set()
        allow_close.set()
    async with asyncio.timeout(2):
        with pytest.raises(asyncio.CancelledError):
            await task
    assert mailbox.interrupted.is_set() is (phase != "opening")
    assert mailbox.closed


@pytest.mark.asyncio
async def test_email_accounts_receive_and_send_independently_until_their_own_stop(
    tmp_path: Path,
) -> None:
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()
    deliveries: list[str] = []

    def hold_send(settings: EmailSettings, password: str, message: EmailMessage) -> None:
        deliveries.append(str(message["Message-ID"]))
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)

    active_mailbox = FakeMailbox({"INBOX": FakeFolder()}, supports_idle=True)
    slow, state, *_ = make_adapter(
        tmp_path / "slow", mailbox=active_mailbox, send_mail=hold_send, channel_id="slow"
    )
    other_mailbox = FakeMailbox({"INBOX": FakeFolder()}, supports_idle=True)
    other, *_, sent = make_adapter(tmp_path / "other", mailbox=other_mailbox, channel_id="other")
    tasks = [asyncio.create_task(adapter.start()) for adapter in (slow, other)]
    try:
        await wait_until(lambda: active_mailbox.idling.is_set() and other_mailbox.idling.is_set())
        sending = asyncio.create_task(slow.send("First", _ME))
        tasks.append(sending)
        async with asyncio.timeout(2):
            await started.wait()
            # This account alone could previously occupy all eight shared SMTP slots.
            queued = [asyncio.create_task(slow.send("Queued", _ME)) for _ in range(7)]
            tasks.extend(queued)
            await asyncio.sleep(0)
            await other.send("Independent", _ME)
            assert len(sent) == 1 and not other_mailbox.interrupted.is_set()
            tasks[0].cancel()
            sending.cancel()
            await wait_until(lambda: active_mailbox.closed)
            assert not tasks[0].done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await sending
            for pending in queued:
                with pytest.raises(ChannelError, match="closing") as error:
                    await pending
                assert error.value.retryable and not error.value.possibly_delivered
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
        assert len(deliveries) == 1
        assert state.email.is_outbound("slow", deliveries[0])
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [True, False], ids=["server-denied", "two-immediate-aborts"])
async def test_idle_downgrade_receives_mail_and_probes_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    mailbox = FakeMailbox({"INBOX": FakeFolder()}, supports_idle=True)
    engine = FakeEngine()
    polls = Clock()
    now = 1000.0
    monkeypatch.setattr(email_module, "_sleep", polls.sleep)
    monkeypatch.setattr(email_module, "monotonic", lambda: now)
    attempts = 0
    skipped = False

    def idle(_seconds: float) -> bool:
        nonlocal attempts, skipped
        # Mail arrived during selection on the second connection. The
        # immediate sync must not erase the first connection's IDLE abort.
        if not refused and attempts == 1 and not skipped:
            skipped = True
            return False
        attempts += 1
        if now > 1000:
            raise ChannelConfigError("probe reached")
        if refused:
            raise IdleRejectedError
        raise imaplib.IMAP4.abort("connection reset by peer")

    monkeypatch.setattr(mailbox, "idle", idle)
    if not refused:
        for _ in range(2):
            adapter, *_rest = make_adapter(tmp_path, mailbox=mailbox, engine=engine)
            with pytest.raises(ChannelError, match="connection lost"):
                await adapter.start()
    adapter, *_rest = make_adapter(tmp_path, mailbox=mailbox, engine=engine)
    task = asyncio.create_task(adapter.start())
    try:
        await wait_until(lambda: len(polls.delays) == 1)
        assert attempts == (1 if refused else 2)
        mailbox.folders["INBOX"].add(make_mail())
        await polls.tick()
        assert len(engine.inbound) == 1
        assert polls.delays == [email_module.POLL_SECONDS] * 2
        now += email_module._IDLE_PROBE_SECONDS
        polls._wakes.put_nowait(None)
        with pytest.raises(ChannelConfigError, match="probe reached"):
            await task
        assert attempts == (2 if refused else 3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class FakeImapClient:
    capabilities = ("IMAP4REV1", "IDLE")
    size = 5
    selected_uid_next = 8

    def __init__(self, host: str, port: int, **_kwargs: Any) -> None:
        self.commands: list[tuple[Any, ...]] = []
        self.closed = False
        self.search: list[bytes | None] = [b"7"]
        self.body: list[Any] = [(b"7 (UID 7 BODY[] {5}", b"mail!"), b")"]
        FakeImapClient.last = self

    def login(self, username: str, password: str) -> None:
        self.commands.append(("LOGIN", username))

    def status(self, folder: str, items: str) -> tuple[str, list[bytes]]:
        self.commands.append(("STATUS", folder))
        return "OK", [folder.encode() + b" (UIDNEXT 8 UIDVALIDITY 3)"]

    def select(self, folder: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.commands.append(("SELECT", folder, readonly))
        return "OK", [b"7"]

    def response(self, code: str) -> tuple[str, list[bytes]]:
        if code == "UIDNEXT":
            return code, [str(self.selected_uid_next).encode()]
        assert code == "UIDVALIDITY"
        return code, [b"3"]

    def uid(self, command: str, *args: str) -> tuple[str, list[Any]]:
        self.commands.append(("UID", command, *args))
        if command == "SEARCH":
            # "8:*" names the newest mail even when none is above 7.
            return "OK", self.search
        if args[1] == "(RFC822.SIZE)":
            return "OK", [b"7 (UID 7 RFC822.SIZE %d)" % self.size]
        if args[1] == "(BODY.PEEK[HEADER])":
            return "OK", [(b"7 (BODY[HEADER] {5}", b"mail!"), b" UID 7)"]
        return "OK", self.body

    def logout(self) -> None:
        pass

    def shutdown(self) -> None:
        self.closed = True

    last: FakeImapClient


@pytest.fixture
def imap_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeImapClient)
    yield


@pytest.mark.usefixtures("imap_client")
def test_imap_mailbox_reads_without_changing_the_mailbox(monkeypatch: pytest.MonkeyPatch) -> None:
    mailbox = ImapMailbox(_SETTINGS, "secret")

    def refuse_idle(*, duration: float) -> None:
        raise imaplib.IMAP4.error("idle denied: [b'not supported']")

    monkeypatch.setattr(FakeImapClient.last, "idle", refuse_idle, raising=False)
    assert mailbox.status("Entwürfe") == FolderStatus(uid_validity=3, uid_next=8)
    assert mailbox.select("Entwürfe") == 3
    with pytest.raises(IdleRejectedError):
        mailbox.idle(15)
    # New mail became visible during folder selection. IDLE may not send
    # another notification, so the adapter must resume syncing immediately.
    FakeImapClient.last.selected_uid_next = 9
    assert mailbox.select("Entwürfe") == 3
    assert not mailbox.idle(15)
    assert mailbox.status("Entwürfe") == FolderStatus(uid_validity=3, uid_next=8)
    assert mailbox.select("Entwürfe") == 3
    with pytest.raises(IdleRejectedError):
        mailbox.idle(15)  # Repeated stale STATUS cannot cause a busy loop.
    monkeypatch.setattr(
        FakeImapClient.last, "status", lambda *_: ("OK", [b"INBOX (UIDNEXT 0 UIDVALIDITY 3)"])
    )
    with pytest.raises(ChannelError) as error:
        mailbox.status("INBOX")
    assert error.value.retryable
    assert mailbox.uids_after(7) == []
    FakeImapClient.last.search = [b""]
    assert mailbox.uids_after(7) == []
    for invalid in (None, b"8 0", b"8 4294967296"):
        FakeImapClient.last.search = [invalid]
        with pytest.raises(ChannelError) as error:
            mailbox.uids_after(7)
        assert error.value.retryable
    assert mailbox.fetch(7) == (b"mail!", False)
    FakeImapClient.size = 60 * 1024 * 1024
    try:
        assert mailbox.fetch(7) == (b"mail!", True)
    finally:
        FakeImapClient.size = 5

    commands = FakeImapClient.last.commands
    assert ("SELECT", '"Entw&APw-rfe"', True) in commands
    fetched = [command[3] for command in commands if command[:2] == ("UID", "FETCH")]
    assert fetched == ["(RFC822.SIZE)", "(BODY.PEEK[])", "(RFC822.SIZE)", "(BODY.PEEK[HEADER])"]
    assert not any("STORE" in command for command in commands)
    FakeImapClient.last.size = 11
    FakeImapClient.last.body = [rb'7 (BODY[] "UID 9 \"yes\"" UID 7)']
    assert mailbox.fetch(7) == (b'UID 9 "yes"', False)
    FakeImapClient.last.size = 0
    FakeImapClient.last.body = [b'7 (UID 7 BODY[] "")']
    assert mailbox.fetch(7) == (b"", False)


@pytest.mark.asyncio
@pytest.mark.usefixtures("imap_client")
@pytest.mark.parametrize("failure", ["quoted-empty", "literal-empty", "prefix", "persistent"])
async def test_inconsistent_imap_fetch_retries_before_admitting_mail(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    transport = ImapMailbox(_SETTINGS, "secret")
    mail = make_mail(text="Monday noon.\nMeeting point: North.")
    uid = harness.inbox.add(mail)
    harness.inbox.add(make_mail(message_id="<next@example.com>"))
    attempts = 0

    def fetch(command: str, target: str, section: str) -> tuple[str, list[Any]]:
        nonlocal attempts
        raw = harness.inbox.mails[int(target)]
        prefix = f"1 (UID {target} ".encode()
        if section == "(RFC822.SIZE)":
            return "OK", [prefix + b"RFC822.SIZE %d)" % len(raw)]
        if section == "(BODY.PEEK[HEADER])":
            assert failure == "persistent" and attempts == 3
            header = raw.partition(b"\r\n\r\n")[0] + b"\r\n\r\n"
            return "OK", [(prefix + b"BODY[HEADER] {%d}" % len(header), header), b")"]
        assert section == "(BODY.PEEK[])"
        if int(target) == uid:
            attempts += 1
            if attempts < 3 or failure == "persistent":
                if failure == "quoted-empty":
                    return "OK", [prefix + b'BODY[] "")']
                raw = b"" if failure == "literal-empty" else raw.split(b"Meeting point")[0]
        return "OK", [(prefix + b"BODY[] {%d}" % len(raw), raw), b")"]

    monkeypatch.setattr(FakeImapClient.last, "uid", fetch)
    monkeypatch.setattr(harness.mailbox, "fetch", transport.fetch)
    monkeypatch.setattr(harness.mailbox, "fetch_headers", transport.fetch_headers)
    for delay in email_module.RETRY_SECONDS[:2]:
        await harness.clock.tick()
        assert harness.clock.delays[-1] == delay
        assert harness.watermark() == MailboxWatermark(_ACCOUNT, 1, uid - 1)
        assert not harness.engine.inbound
    await harness.clock.tick()
    await harness.clock.tick()
    assert attempts == 3
    first, second = harness.engine.inbound
    expected = (
        INCOMPLETE_MAIL_TEXT if failure == "persistent" else "Monday noon.\nMeeting point: North."
    )
    assert first[1] == f"Subject: Plan\n\n{expected}"
    assert second[0].message_id == "<next@example.com>"
    assert harness.watermark() == MailboxWatermark(_ACCOUNT, 1, uid + 1)


@pytest.mark.usefixtures("imap_client")
@pytest.mark.parametrize(
    ("size_reply", "body_reply"),
    [
        pytest.param(("NO", [b"temporary lookup failure"]), None, id="size-refused"),
        pytest.param(("OK", [b"7 (UID 7)"]), None, id="size-missing"),
        pytest.param(("OK", [b"7 (UID 8 RFC822.SIZE 5)"]), None, id="size-other-uid"),
        pytest.param(("OK", [None]), None, id="message-gone"),
        pytest.param(("OK", [b"7 (UID 7 RFC822.SIZE 5)"]), ("OK", [None]), id="moved-after-size"),
        pytest.param(
            ("OK", [b"7 (UID 7 RFC822.SIZE 5)"]), ("OK", [b"7 (UID 7)"]), id="body-missing"
        ),
        pytest.param(
            ("OK", [b"7 (UID 7 RFC822.SIZE 5)"]),
            ("OK", [(b"7 (BODY[] {5}", b"mail!"), b" UID 8)"]),
            id="body-other-uid",
        ),
        pytest.param(
            ("OK", [b"7 (UID 7 RFC822.SIZE 5)"]),
            ("OK", [(b"7 (UID 7 BODY[] {5}", b"ma"), b")"]),
            id="body-truncated",
        ),
        pytest.param(
            ("OK", [b"7 (UID 7 RFC822.SIZE 5)"]),
            ("OK", [(b"7 (UID 7 BODY[HEADER] {5}", b"mail!"), b")"]),
            id="body-wrong-section",
        ),
        pytest.param(
            ("OK", [b"7 (UID 7 RFC822.SIZE 5)"]), ("NO", [(b"meta", b"mail!")]), id="body-refused"
        ),
    ],
)
def test_imap_checks_size_and_requires_a_successful_body_response(
    monkeypatch: pytest.MonkeyPatch,
    size_reply: tuple[str, list[Any]],
    body_reply: tuple[str, list[Any]] | None,
) -> None:
    mailbox = ImapMailbox(_SETTINGS, "secret")
    calls: list[tuple[str, ...]] = []

    def fetch(command: str, *args: str) -> tuple[str, list[Any]]:
        calls.append((command, *args))
        if args[1] == "(RFC822.SIZE)":
            return size_reply
        assert body_reply is not None
        return body_reply

    monkeypatch.setattr(FakeImapClient.last, "uid", fetch)
    if ("OK", [None]) in (size_reply, body_reply):
        assert mailbox.fetch(7) == (b"", False)
    else:
        with pytest.raises(ChannelError) as raised:
            mailbox.fetch(7)
        assert raised.value.retryable
    attempted = [("FETCH", "7", "(RFC822.SIZE)")]
    if body_reply is not None:
        attempted.append(("FETCH", "7", "(BODY.PEEK[])"))
    assert calls == attempted


@pytest.mark.usefixtures("imap_client")
@pytest.mark.parametrize("phase", ["login-network", "login-abort", "login-refused", "logout"])
def test_imap_connection_closes_after_setup_or_logout_failure(
    monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    def fail(*_args: Any) -> None:
        if phase == "login-refused":
            raise imaplib.IMAP4.error("refused")
        if phase == "login-abort":
            raise imaplib.IMAP4.abort("socket EOF")
        raise OSError("connection lost")

    if phase == "logout":
        monkeypatch.setattr(FakeImapClient, "logout", fail)
        ImapMailbox(_SETTINGS, "secret").close()
    else:
        monkeypatch.setattr(FakeImapClient, "login", fail)
        with pytest.raises(ChannelError) as raised:
            ImapMailbox(_SETTINGS, "secret")
        assert raised.value.retryable is (phase != "login-refused")
    assert FakeImapClient.last.closed


class FakeSmtp:
    fail: tuple[str, Any] = ("", None)
    sent: list[bytes] = []
    closed = False

    def __init__(self, host: str, port: int, **_kwargs: Any) -> None:
        self._step("connect")

    def _step(self, step: str) -> None:
        name, error = self.fail
        if name == step and isinstance(error, Exception):
            raise error

    def _code(self, step: str) -> tuple[int, bytes]:
        name, code = self.fail
        return (code if name == step and isinstance(code, int) else 250), b""

    def starttls(self, **_kwargs: Any) -> None:
        self._step("tls")

    def login(self, username: str, password: str) -> None:
        self._step("login")

    def mail(self, sender: str) -> tuple[int, bytes]:
        return self._code("mail")

    def rcpt(self, recipient: str) -> tuple[int, bytes]:
        return self._code("rcpt")

    def data(self, message: bytes) -> tuple[int, bytes]:
        self._step("data")
        result = self._code("final-data")
        if result[0] == 250:
            FakeSmtp.sent.append(message)
        return result

    def quit(self) -> None:
        self._step("quit")

    def close(self) -> None:
        FakeSmtp.closed = True


@pytest.mark.parametrize(
    ("fail", "retryable", "possibly_delivered"),
    [
        (("connect", OSError("refused")), True, False),
        (("connect", smtplib.SMTPConnectError(421, b"private detail")), True, False),
        (("connect", smtplib.SMTPConnectError(554, b"private detail")), False, False),
        (("tls", smtplib.SMTPResponseException(530, b"private detail")), False, False),
        (("tls", OSError("closed")), True, False),
        (("login", smtplib.SMTPAuthenticationError(535, b"no")), False, False),
        (("login", smtplib.SMTPAuthenticationError(454, b"temporary")), True, False),
        (("login", smtplib.SMTPAuthenticationError(432, b"transition")), False, False),
        (("mail", 451), True, False),
        (("rcpt", 550), False, False),
        (("data", smtplib.SMTPDataError(554, b"spam")), False, False),
        (("data", smtplib.SMTPServerDisconnected("gone")), False, True),
        (("final-data", 451), True, False),
        (("final-data", 550), False, False),
    ],
    ids=[
        "connect",
        "greeting-temporary",
        "greeting-permanent",
        "tls-permanent",
        "tls",
        "login",
        "temporary-login",
        "password-transition",
        "sender-4xx",
        "recipient-5xx",
        "data-refused",
        "data-unconfirmed",
        "final-data-4xx",
        "final-data-5xx",
    ],
)
def test_send_smtp_classifies_its_failures_for_delivery(
    monkeypatch: pytest.MonkeyPatch,
    fail: tuple[str, Any],
    retryable: bool,
    possibly_delivered: bool,
) -> None:
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSmtp)
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    monkeypatch.setattr(FakeSmtp, "fail", fail)
    monkeypatch.setattr(FakeSmtp, "sent", [])
    monkeypatch.setattr(FakeSmtp, "closed", False)
    message = BytesParser(policy=policy.default).parsebytes(make_mail(sender="bot@example.com"))

    with pytest.raises(ChannelError) as raised:
        settings = replace(_SETTINGS, smtp_security="starttls") if fail[0] == "tls" else _SETTINGS
        send_smtp(settings, "secret", cast(EmailMessage, message))

    assert (raised.value.retryable, raised.value.possibly_delivered) == (
        retryable,
        possibly_delivered,
    )
    assert FakeSmtp.sent == []
    if isinstance(fail[1], smtplib.SMTPResponseException) and fail[0] in ("connect", "tls"):
        assert str(fail[1].smtp_code) in raised.value.user_message
        assert "private detail" not in raised.value.user_message
    assert FakeSmtp.closed is (fail[0] != "connect")


def test_confirmed_smtp_delivery_stays_successful_when_quit_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSmtp)
    monkeypatch.setattr(FakeSmtp, "fail", ("quit", OSError("connection lost")))
    monkeypatch.setattr(FakeSmtp, "sent", [])
    monkeypatch.setattr(FakeSmtp, "closed", False)
    message = BytesParser(policy=policy.default).parsebytes(make_mail(sender="bot@example.com"))

    send_smtp(_SETTINGS, "secret", cast(EmailMessage, message))

    assert len(FakeSmtp.sent) == 1
    assert FakeSmtp.closed

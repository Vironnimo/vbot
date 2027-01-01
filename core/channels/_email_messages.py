"""Reading inbound mails and building outbound ones for the email Channel.

Pure functions over the standard library's ``email`` package; the adapter owns
every mailbox and server connection.
"""

from __future__ import annotations

import base64
import copy
import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, time
from email import policy
from email.message import EmailMessage, Message, MIMEPart
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses, make_msgid, parsedate_to_datetime
from io import StringIO
from typing import TYPE_CHECKING, override

from core.channels._email_subject import subject_from_text
from core.channels.adapter import FileData
from core.channels.config import normalize_email_address
from core.channels.mail import MAIL_TEXT_MAX_CHARS, InboundMail, MailAttachment, MailboxReference
from core.chat.content_blocks import attachment_text_encoding
from core.utils.timestamps import format_canonical_timestamp

if TYPE_CHECKING:
    from bs4 import Tag

_AUTOMATIC_PRECEDENCE = frozenset(("bulk", "junk", "list"))
_BOUNCE_LOCAL_PARTS = frozenset(("mailer-daemon", "postmaster"))
_RESULT = re.compile(r"(dkim|dmarc)\s*=\s*pass(?=\s|$)", re.IGNORECASE | re.ASCII)
_PROPERTY = re.compile(
    r'\s+([a-z0-9._-]+)\s*=\s*("(?:[^"\\]|\\.)*"|[^\s"]+)(?=\s|$)',
    re.IGNORECASE | re.ASCII,
)
_MESSAGE_ID = re.compile(r"<[^<>\s]+>")
_TEXT_CUT_MARK = "\n\n[Cut: the mail is longer.]"


@dataclass(frozen=True, slots=True)
class ParsedAttachment:
    filename: str
    media_type: str
    data: bytes
    text_encoding: str | None = None


@dataclass(frozen=True, slots=True)
class ParsedMail:
    """One inbound mail as the email Channel routes it."""

    message_id: str
    sender: str
    sender_name: str
    sender_authserv_id: str | None
    automatic: bool
    recipients: tuple[str, ...]
    to_count: int
    subject: str
    sent_at: str | None
    text: str
    text_cut: bool
    command_text: str
    # Candidate readings used only to refuse an ambiguous Command.
    commands_with_values: tuple[str, ...]
    interrupted_commands: tuple[str, ...]
    attachments: tuple[ParsedAttachment, ...]
    references: tuple[str, ...]
    header_message_id: str | None
    commented_message_id: bool
    has_received_header: bool
    delivered_to: tuple[str, ...]

    @property
    def sender_authenticated(self) -> bool:
        return self.sender_authserv_id is not None

    def inbound_mail(
        self,
        *,
        channel_id: str,
        folder: str,
        received_at: str,
        mailbox_reference: MailboxReference | None,
        receipt_aliases: tuple[str, ...] = (),
    ) -> InboundMail:
        return InboundMail(
            channel_id=channel_id,
            message_id=self.message_id,
            received_at=received_at,
            folder=folder,
            sender=self.sender,
            sender_name=self.sender_name,
            sender_authenticated=self.sender_authenticated,
            recipients=self.recipients,
            to_count=self.to_count,
            subject=self.subject,
            sent_at=self.sent_at,
            text=self.text,
            text_cut=self.text_cut,
            sender_authserv_id=self.sender_authserv_id,
            mailbox_reference=mailbox_reference,
            receipt_aliases=receipt_aliases,
            attachments=tuple(
                MailAttachment(
                    filename=attachment.filename,
                    media_type=attachment.media_type,
                    size=len(attachment.data),
                )
                for attachment in self.attachments
            ),
        )


class _IncomingMail(EmailMessage):
    @override
    def get_content_maintype(self) -> str:
        # FeedParser recurses into every message/* before decoding its transfer
        # encoding. RFC 6532 permits an encoded message/global: read it as a file
        # leaf so get_payload(decode=True) returns the original international mail.
        # get_content_type() still reports its actual MIME type.
        if self.get_content_type() == "message/global":
            return "application"
        return super().get_content_maintype()


def parse_mail(
    raw: bytes, *, fallback_message_id: str, trusted_authserv_ids: tuple[str, ...] = ()
) -> ParsedMail:
    """Read one RFC 5322 mail; ``fallback_message_id`` stands in for a missing Message-ID."""
    message = BytesParser(_class=_IncomingMail, policy=policy.default).parsebytes(raw)
    from_headers = message.get_all("From", [])
    from_addresses = getaddresses([str(header) for header in from_headers])
    name, sender = _first_address(from_addresses)
    trusted_from = (
        len(from_headers) == 1
        and len(from_addresses) == 1
        and not getattr(from_headers[0], "defects", ())
    )
    message_id_headers = message.get_all("Message-ID", [])
    first_message_id = message_id_headers[0] if message_id_headers else None
    header_message_id = (
        _header_message_id(first_message_id) if len(message_id_headers) == 1 else None
    )
    # For ambiguous or malformed headers, retain the old token for receipt lookups only.
    message_id = header_message_id or fallback_message_id
    if not header_message_id and (legacy := _MESSAGE_ID.search(str(first_message_id or ""))):
        message_id = legacy[0]
    body = _body_text(message)
    text, cut = _bounded_text(body.text, content=True)
    command_text = _bounded_text(body.text if body.command_text is None else body.command_text)[0]
    if not cut and (report := _delivery_report(message)):
        # A report is sender data, never part of a Command.
        text, cut = _bounded_text(f"{text}\n\n{report}", content=True)
    to = _recipient_addresses(message, "To")
    return ParsedMail(
        message_id=message_id,
        sender=sender,
        sender_name=name,
        sender_authserv_id=(
            _sender_authserv_id(message, sender, trusted_authserv_ids) if trusted_from else None
        ),
        automatic=is_automatic(message, sender),
        recipients=to + _recipient_addresses(message, "Cc"),
        to_count=len(to),
        subject=_header_text(message.get("Subject")),
        sent_at=_sent_at(message),
        text=text,
        text_cut=cut,
        command_text=command_text,
        commands_with_values=body.commands_with_values,
        interrupted_commands=body.interrupted_commands,
        attachments=tuple(_attachments(message)),
        references=_references(message),
        header_message_id=header_message_id,
        commented_message_id=(
            header_message_id is not None and header_message_id != str(first_message_id).strip()
        ),
        has_received_header="Received" in message,
        delivered_to=tuple(
            address
            for value in message.get_all("Delivered-To", [])
            if (address := normalize_email_address(str(value).strip())) is not None
        ),
    )


def _recipient_addresses(message: Message, key: str) -> tuple[str, ...]:
    return tuple(
        address
        for _name, value in getaddresses([str(header) for header in message.get_all(key, [])])
        if (address := normalize_email_address(value)) is not None
    )


def _delivery_report(message: EmailMessage) -> str:
    """Keep delivery and disposition reports with their own recipient and status."""
    parts = message.iter_parts() if message.get_content_type() == "multipart/report" else (message,)
    for part in parts:
        kind = part.get_content_type()
        if kind not in {"message/delivery-status", "message/disposition-notification"}:
            continue
        # FeedParser represents the report and each recipient as a separate
        # header block. They have neither a text body nor file bytes.
        output = StringIO()
        for block in part.iter_parts():
            for name, value in block.items():
                output.write(f"{name}: {value}\n")
                if output.tell() > MAIL_TEXT_MAX_CHARS:
                    break
            output.write("\n")
            if output.tell() > MAIL_TEXT_MAX_CHARS:
                break
        if status := output.getvalue().strip():
            return f"{kind}\n{status}"
    return ""


def _header_clauses(value: str) -> list[str]:
    """Strip nested RFC 5322 comments and split unquoted semicolons."""
    clauses: list[str] = []
    current: list[str] = []
    depth = 0
    quoted = escaped = False
    for char in value:
        if escaped:
            escaped = False
        elif (quoted or depth) and char == "\\":
            escaped = True
        elif not depth and char == '"':
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
        elif not quoted and char == ")":
            if not depth:
                return []
            depth -= 1
            char = " "
        elif not quoted and not depth and char == ";":
            clauses.append("".join(current).strip())
            current.clear()
            continue
        if not depth:
            current.append(char)
    if quoted or depth:
        return []
    clauses.append("".join(current).strip())
    return clauses


def _auth_properties(clause: str, start: int) -> dict[str, str]:
    """Consume whole assignments so a quoted reason cannot supply a property."""
    properties: dict[str, str] = {}
    while start < len(clause):
        match = _PROPERTY.match(clause, start)
        if match is None:
            return {}
        key, value = match.groups()
        key = key.lower()
        if key in properties:
            return {}
        properties[key] = value.strip('"').lower()
        start = match.end()
    return properties


def _sender_authserv_id(
    message: Message, sender: str, trusted_authserv_ids: tuple[str, ...] = ()
) -> str | None:
    """Which trusted receiving server's Authentication-Results vouches for the From domain.

    Authenticated means ``dmarc=pass`` for the From domain, or ``dkim=pass`` for
    a signing domain that equals the From domain or is a parent of it.
    """
    domain = sender.rpartition("@")[2]
    if not domain or not trusted_authserv_ids:
        return None
    # Read the first field before display decoding can turn encoded words into syntax.
    header = next(
        (value for name, value in message.raw_items() if name.lower() == "authentication-results"),
        "",
    )
    parts = _header_clauses(header)
    if not parts:
        return None
    authserv = parts[0].lower().split()
    if not authserv or authserv[0] not in trusted_authserv_ids or authserv[1:] not in ([], ["1"]):
        return None
    for clause in parts[1:]:
        result = _RESULT.match(clause)
        if result is None:
            continue
        properties = _auth_properties(clause, result.end())
        if result.group(1).lower() == "dmarc":
            if properties.get("header.from") == domain:
                return authserv[0]
        else:
            signer = properties.get("header.d", properties.get("header.i", "").rpartition("@")[2])
            if signer and (domain == signer or domain.endswith(f".{signer}")):
                return authserv[0]
    return None


def is_automatic(message: Message, sender: str) -> bool:
    """Whether a mail was sent by a machine: auto-replies, bulk and list mail, bounces."""
    for value in message.get_all("Auto-Submitted", []):
        if str(value).strip().lower() not in ("", "no"):
            return True
    for value in message.get_all("Precedence", []):
        clauses = _header_clauses(str(value))
        if clauses and clauses[0].lower() in _AUTOMATIC_PRECEDENCE:
            return True
    return not sender or sender.partition("@")[0] in _BOUNCE_LOCAL_PARTS


def conversation_text(mail: ParsedMail, *, is_command: bool) -> str:
    """The text a conversation receives: the subject line, a blank line, the body.

    A body that starts with a Command (``/new``) stays alone, so the Command runs.
    """
    if is_command:
        # The media path receives content and never executes Commands.
        return mail.text if mail.attachments else mail.command_text
    subject = mail.subject or "(no subject)"
    return f"Subject: {subject}\n\n{mail.text}".rstrip("\r\n")


def build_mail(
    *,
    sender: str,
    recipient: str,
    subject: str | None,
    text: str | None,
    files: list[FileData] | None,
    is_reply: bool,
    in_reply_to: str | None = None,
    references: tuple[str, ...] = (),
    now: datetime | None = None,
) -> EmailMessage:
    """Build one outbound plain-text mail with a fresh Message-ID on the sender's domain."""
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject if subject is not None else subject_from_text(text)
    message["Date"] = format_datetime(now or datetime.now(UTC))
    message["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2])
    message["Auto-Submitted"] = "auto-replied" if is_reply else "auto-generated"
    if in_reply_to is not None:
        message["In-Reply-To"] = in_reply_to
    if references:
        message["References"] = " ".join(references)
    message.set_content(text or "", subtype="plain", charset="utf-8")
    for file in files or []:
        if file.media_type.lower() == "message/rfc822":
            # The message itself is the MIME payload, not a Base64 text body.
            nested = BytesParser(policy=policy.SMTP).parsebytes(file.data)
            message.add_attachment(nested, filename=file.filename)
            continue
        maintype, _, subtype = file.media_type.partition("/")
        if not maintype or not subtype:
            maintype, subtype = "application", "octet-stream"
        message.add_attachment(
            file.data, maintype=maintype, subtype=subtype, filename=file.filename
        )
    return message


def _first_address(addresses: list[tuple[str, str]]) -> tuple[str, str]:
    for name, value in addresses:
        address = normalize_email_address(value)
        if address is not None:
            return name.strip(), address
    return "", ""


def _header_message_id(header: object) -> str | None:
    if getattr(header, "defects", ()):
        return None
    # The email parser validates the whole field but leaves surrounding comments
    # in the string. Skip nested comments, including ID-like text inside them.
    text = str(header)
    depth = 0
    for token in re.finditer(r"\\.|[()<]", text):
        if token[0] == "(":
            depth += 1
        elif token[0] == ")":
            depth -= 1
        elif depth == 0 and token[0] == "<":
            match = _MESSAGE_ID.match(text, token.start())
            if not match or not match[0].isascii() or len(match[0]) > 998:
                return None
            # '>' within a domain literal must not truncate the ID.
            return match[0] if _header_clauses(text[match.end() :]) == [""] else None
    return None


def _references(message: Message) -> tuple[str, ...]:
    if "References" in message:
        clauses = _header_clauses(str(message["References"]))
        return tuple(_MESSAGE_ID.findall(" ".join(clauses)))
    # RFC 5322 3.6.4: only a single parent can stand in for missing References.
    parents = message.get_all("In-Reply-To", [])
    parent = _header_message_id(parents[0]) if len(parents) == 1 else None
    return (parent,) if parent else ()


def _header_text(value: object) -> str:
    return " ".join(str(value or "").split())


def _sent_at(message: Message) -> str | None:
    # The parsed Date header also renders missing or unknown zones as -0000.
    dates = [value for name, value in message.raw_items() if name.lower() == "date"]
    if len(dates) != 1:
        return None
    # The stdlib parser ignores extra zones and unclosed comments. Strip
    # balanced comments and require exactly one zone after the clock.
    clauses = _header_clauses(dates[0])
    if len(clauses) != 1:
        return None
    clock = re.search(r"\b\d\d?:\d\d(?::\d\d)?\s*", clauses[0])
    if clock is None:
        return None
    zone = clauses[0][clock.end() :]
    if not re.fullmatch(r"[+-]\d\d[0-5]\d|[a-zA-Z]+", zone):
        return None
    try:
        sent = parsedate_to_datetime(clauses[0][: clock.end()] + " " + zone)
    except TypeError, ValueError, IndexError, OverflowError:
        return None
    if sent.tzinfo is None:
        # RFC 5322: -0000 gives the UTC instant but no local zone.
        if zone != "-0000":
            return None
        sent = sent.replace(tzinfo=UTC)
    try:
        return format_canonical_timestamp(sent.astimezone(UTC))
    except OverflowError, ValueError:
        return None


@dataclass(frozen=True, slots=True)
class _BodyText:
    """The mail content and separate readings for Command routing."""

    text: str
    command_text: str | None = None
    commands_with_values: tuple[str, ...] = ()
    interrupted_commands: tuple[str, ...] = ()


def _mixed_section(part: MIMEPart) -> bool:
    """Independent body sections, as opposed to files in the same envelope."""
    return (
        not part.is_attachment()
        and (not part.get_filename() or part.get_content_disposition() == "inline")
        and (
            part.get_content_type() in {"text/plain", "text/html"}
            or part.get_content_maintype() == "multipart"
        )
    )


def _body_text(message: MIMEPart) -> _BodyText:
    if message.is_attachment():
        return _BodyText("")
    if message.get_content_type() == "multipart/mixed":
        sections = [
            section
            for part in message.iter_parts()
            if _mixed_section(part) and (section := _body_text(part)).text.strip()
        ]
        if not sections:
            return _BodyText("")
        if len(sections) == 1:
            return sections[0]
        # Never run a Command built across independent sections or pass a
        # Secret argument from a later section to Chat as ordinary text.
        interrupted: list[str] = []
        for section in sections:
            interrupted.extend(section.interrupted_commands)
            command = section.command_text if section.command_text is not None else section.text
            if command.lstrip().startswith("/"):
                interrupted.append(_bounded_text(command)[0])
        return _BodyText(
            text="\n\n".join(section.text.strip("\r\n") for section in sections),
            command_text="",
            commands_with_values=tuple(
                text for section in sections for text in section.commands_with_values
            ),
            interrupted_commands=tuple(interrupted),
        )
    body = message.get_body(preferencelist=("plain", "html"))
    if body is None:
        return _BodyText("")
    text = _part_text(body)
    if body.get_content_subtype() == "plain" and not text.strip():
        alternative = message.get_body(preferencelist=("html",))
        if alternative is not None:
            body = alternative
            text = _part_text(body)
    # get_body selects a leaf. Follow its branch through wrappers such as
    # related or signed so a mixed root retains all its independent sections.
    if message is not body:
        for part in message.iter_parts():
            if part.get_content_maintype() == "multipart" and body in part.walk():
                return _body_text(part)
    if body.get_content_subtype() == "html":
        return _html_text(text)
    if str(body.get_param("format")).lower() == "flowed":
        text = _flowed_text(text, delsp=str(body.get_param("delsp")).lower() == "yes")
    return _BodyText(text)


def _bounded_text(text: str, *, content: bool = False) -> tuple[str, bool]:
    # A leading or trailing tab can mark an empty column. Command readings
    # still trim all surrounding whitespace before applying their own limit.
    text = text.replace("\r\n", "\n").strip("\r\n" if content else None)
    if len(text) <= MAIL_TEXT_MAX_CHARS:
        return text, False
    limit = MAIL_TEXT_MAX_CHARS - len(_TEXT_CUT_MARK)
    cut = text[:limit]
    newline = cut.rfind("\n", limit // 2)
    return (cut[:newline] if newline > 0 else cut).rstrip() + _TEXT_CUT_MARK, True


def _flowed_text(text: str, *, delsp: bool) -> str:
    """Unwrap RFC 3676 paragraphs without crossing quotes or a signature."""
    output = StringIO()
    previous_depth = None
    for raw in StringIO(text, newline=None):
        line = raw.removesuffix("\n")
        content = line.lstrip(">")
        depth = len(line) - len(content)
        content = content.removeprefix(" ")  # space-stuffing follows the quote marks
        if depth != previous_depth or content == "-- ":
            if output.tell():
                output.write("\n")
            if depth:
                output.write(">" * depth + " ")
        flowed = content.endswith(" ") and content != "-- "
        output.write(content[:-1] if flowed and delsp else content)
        previous_depth = depth if flowed else None
    return output.getvalue()


def _part_text(part: Message) -> str:
    try:
        content = part.get_content() if isinstance(part, EmailMessage) else part.get_payload()
    except LookupError, ValueError:
        content = None
    if isinstance(content, str):
        return content
    payload = part.get_payload(decode=True)
    if isinstance(payload, bytes):
        try:
            return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except LookupError, ValueError:
            # Even registered codecs can refuse error replacement (e.g. IDNA).
            return payload.decode("utf-8", errors="replace")
    return ""


def _expand_table(table: Tag) -> bool:
    """Fill merged cells within each row group, bounding untrusted expansion."""
    from bs4 import Comment, Tag

    budget = MAIL_TEXT_MAX_CHARS
    # Email templates often nest tables. A nested table has its own coordinates.
    rows = [
        r for r in table.find_all("tr") if isinstance(r, Tag) and r.find_parent("table") is table
    ]
    if not rows:
        return False
    occupied: dict[int, tuple[int, Tag]] = {}
    layout: list[list[Tag]] = []
    group = None
    for index, row in enumerate(rows):
        if row.parent is not group:
            occupied.clear()
            group = row.parent
        cells = [c for c in row.find_all(["td", "th"], recursive=False) if isinstance(c, Tag)]
        if any(
            isinstance(c, Tag)
            and c.name not in ("td", "th")
            or not isinstance(c, (Tag, Comment))
            and str(c).strip()
            for c in row.children
        ):
            return False
        column = 0
        filled: list[Tag] = []
        for cell in cells:
            while column in occupied:
                filled.append(copy.copy(occupied[column][1]))
                column += 1
            width = str(cell.get("colspan", "1")).strip()
            height = str(cell.get("rowspan", "1")).strip()
            if not all(re.fullmatch(r"[0-9]{1,5}", n) for n in (width, height)):
                return False
            columns = max(1, int(width))
            end = min(len(rows), index + (int(height) or len(rows)))
            if "colspan" in cell.attrs or "rowspan" in cell.attrs:
                # Keep the source intact until every row has a valid layout.
                cell = copy.copy(cell)
                cell.attrs.pop("colspan", None)
                cell.attrs.pop("rowspan", None)
            copies = columns * (end - index) - 1
            if copies:
                budget -= copies * len(str(cell))
                if budget < 0:
                    return False
            for offset in range(columns):
                if column in occupied:
                    return False
                filled.append(copy.copy(cell) if offset else cell)
                if end > index + 1:
                    occupied[column] = end, cell
                column += 1
        while column in occupied:
            filled.append(copy.copy(occupied[column][1]))
            column += 1
        if any(pos >= column for pos in occupied):
            return False
        occupied = {pos: slot for pos, slot in occupied.items() if slot[0] > index + 1}
        layout.append(filled)
    for row, filled in zip(rows, layout, strict=True):
        row.clear()
        row.extend(filled)
    return True


def _hidden_field(field: Tag) -> bool:
    for tag in (field, *field.parents):
        if tag.has_attr("hidden") or re.search(
            r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b",
            str(tag.get("style", "")),
            re.IGNORECASE,
        ):
            return True
    return False


def _resolve_radios(soup: Tag) -> None:
    """The last checked radio wins within its form, even if hidden or disabled."""
    from bs4 import Tag

    checked = soup.select('input[type="radio" i][checked][name]')
    if not checked:
        return
    # An explicit form attribute addresses the first matching id, and
    # overrides ancestry even when it does not resolve to a form.
    targets: dict[str, Tag] = {}
    for target in soup.find_all(id=True):
        if isinstance(target, Tag):
            targets.setdefault(str(target["id"]), target)
    groups: dict[tuple[int, str], Tag] = {}
    for radio in checked:
        name = str(radio["name"])
        if not name:
            continue
        if radio.has_attr("form"):
            form = targets.get(str(radio["form"]))
            if form is not None and form.name != "form":
                form = None
        else:
            form = radio.find_parent("form")
        key = id(form), name
        if key in groups:
            del groups[key]["checked"]
        groups[key] = radio


def _form_value(field: Tag) -> str | None:
    """None for a hidden control, empty text for a visible one without a readable value."""
    from core.utils.html_markdown import select_text

    if _hidden_field(field):
        return None
    if field.name == "input":
        kind = str(field.get("type", "text")).lower()
        if kind == "hidden":
            return None
        if kind in ("checkbox", "radio"):
            return "[x] " if field.has_attr("checked") else "[ ] "
        if kind in ("text", "number"):
            value = str(field.get("value", ""))
            if kind == "number" and value:
                syntax = r"-?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
                if not re.fullmatch(syntax, value) or not math.isfinite(float(value)):
                    return "[invalid number]"
            return value
        return ""
    return select_text(field, _hidden_field)


def _external_labels(soup: Tag) -> dict[str, list[Tag]]:
    """Move only unambiguous, visible captions outside their own control."""
    from bs4 import Tag

    labels = soup.find_all("label", attrs={"for": True})
    if not labels:
        return {}
    ids = Counter(str(tag["id"]) for tag in soup.find_all(id=True) if isinstance(tag, Tag))
    result: dict[str, list[Tag]] = {}
    for label in labels:
        # Contents of a select are only visible through its options. Moving
        # nested markup out of the control would expose hidden captions.
        if not isinstance(label, Tag) or label.find_parent("select"):
            continue
        target = str(label["for"])
        if not target or ids[target] != 1 or not label.get_text(strip=True):
            continue
        # A wrapping label already displays its own control in place.
        if label.find(["label", "input", "select", "textarea", "button"]) is None:
            result.setdefault(target, []).append(label)
    return result


def _interrupted_readings(joined: str, spaced: str) -> tuple[str, ...]:
    """Check a gap inside the name and another before the argument as well."""
    joined, spaced = _bounded_text(joined)[0], _bounded_text(spaced)[0]
    readings = dict.fromkeys((joined, spaced))
    # Chat accepts names up to 64 characters. At most one argument character
    # is needed for recognition; no need to copy long arguments for each split.
    name = ""
    for fragment in spaced.split(maxsplit=65):
        name += fragment
        if (
            len(name) > 65
            or not joined.startswith(name)
            or len(name) >= len(joined)
            or joined[len(name)].isspace()
        ):
            break
        readings[f"{name} {joined[len(name)]}"] = None
    return tuple(readings)


def _mail_time(value: str) -> bool:
    """Accept complete dates, times and date-times without inventing a zone."""
    clock = r"(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9](?:\.[0-9]{1,3})?)?"
    date = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    zone = r"(?:Z|[+-][0-9]{2}:?[0-5][0-9])?"
    try:
        if re.fullmatch(clock, value):
            time.fromisoformat(value)
        elif re.fullmatch(rf"{date}(?:[T ]{clock}{zone})?", value):
            datetime.fromisoformat(value)
        else:
            return False
    except ValueError:
        return False
    return True


def _mail_link(value: object) -> str:
    """Keep static references as data, without embedded media or scripts."""
    link = str(value or "").strip()
    if re.search(r"[\x00-\x1f\x7f]", link):
        return ""
    scheme = re.match(r"^[a-z][a-z0-9+.-]*:", link, re.IGNORECASE)
    if scheme and scheme[0].lower() not in {"https:", "http:", "cid:", "mailto:", "tel:"}:
        return ""
    return link


def _html_text(html: str) -> _BodyText:
    """Return content, eligible Command text and readings for refusal only."""
    from bs4 import Comment, NavigableString, Tag

    from core.utils.html_markdown import ListSoup, StructuredMarkdown

    soup = ListSoup(html, "html.parser")
    for tag in soup.find_all(["script", "style", "template", "datalist"]):
        if tag.parent is not None:
            tag.clear()
    _resolve_radios(soup)
    # A hidden label can contain Command text. Reuse the gap check for
    # Commands that would only exist after removing it or a hidden child.
    for tag in soup.select("label, label [hidden], label [style]"):
        # Hidden options still participate in selection before they disappear.
        if tag.parent is not None and _hidden_field(tag) and not tag.find_parent("select"):
            tag.replace_with(soup.new_tag("template"))
    tables = {
        id(table): table
        for cell in soup.select("td[rowspan], th[rowspan], td[colspan], th[colspan]")
        if isinstance(table := cell.find_parent("table"), Tag)
    }
    for table in reversed(tables.values()):
        if not _expand_table(table):
            for cell in table.find_all(["td", "th"]):
                if isinstance(cell, Tag) and cell.find_parent("table") is table:
                    cell.attrs.pop("colspan", None)
                    cell.attrs.pop("rowspan", None)
            table.insert_before("\n[Table layout unavailable: merged cells could not be mapped.]\n")

    class MailMarkdown(StructuredMarkdown):
        gap = ""

        def convert_input(self, el: Tag, text: str, parent_tags: set[str]) -> str:
            return self.gap

        convert_select = convert_img = convert_input
        convert_template = convert_script = convert_style = convert_datalist = convert_input

        def convert_abbr(self, el: Tag, text: str, parent_tags: set[str]) -> str:
            meaning = _header_text(el.get("title"))
            if not self.annotations or not meaning or _hidden_field(el):
                return text
            if not text.strip() or meaning == text.strip():
                return text
            return f"{text} ({meaning})"

        def convert_time(self, el: Tag, text: str, parent_tags: set[str]) -> str:
            value = str(el.get("datetime", ""))
            if not self.annotations or value == text.strip() or not _mail_time(value):
                return text
            return f"{text} ({value})" if text.strip() else value

        def convert_audio(self, el: Tag, text: str, parent_tags: set[str]) -> str:
            if not self.annotations:
                return text
            sources = [el, *el.find_all("source", recursive=False)]
            urls = dict.fromkeys(
                url
                for source in sources
                if isinstance(source, Tag) and (url := _mail_link(source.get("src")))
            )
            if not urls:
                return text
            # A player often repeats a source as a fallback download link.
            for link in el.find_all("a", href=True):
                if isinstance(link, Tag) and link.get_text(strip=True):
                    urls.pop(str(link["href"]), None)
            if not urls:
                return f"Audio: {text}"
            return f"{text} [Audio: {', '.join(urls)}]".strip()

        def convert_pre(self, el: Tag, text: str, parent_tags: set[str]) -> str:
            code = text.strip("\n")
            if not code:
                return ""
            longest = max((len(m[0]) for m in re.finditer(r"`+", code)), default=0)
            fence = "`" * max(3, longest + 1)
            return f"\n\n{fence}\n{code}\n{fence}\n\n"

    def render(gap: str = "", *, content: bool = False) -> str:
        try:
            converter = MailMarkdown(heading_style="ATX")
            converter.annotations = content
            converter.gap = gap
            return str(converter.convert_soup(soup))
        except Exception:
            return soup.get_text("\n")

    # Form values and annotations are data. They cannot supply a Command or change
    # its arguments, even by pushing visible text beyond the truncation limit.
    labels = _external_labels(soup)
    prose_labels = {
        id(label)
        for group in labels.values()
        for label in group
        if len(group) == 1
        and any(
            isinstance(node, str) and node.strip()
            for node in (label.previous_sibling, label.next_sibling)
        )
    }
    fields = []
    for field in soup.find_all(["input", "select"]):
        if isinstance(field, Tag) and field.parent is not None:
            value = _form_value(field)
            field.clear()
            if value is not None:
                fields.append((field, value))
    visible = render()
    interrupted: tuple[str, ...] = ()
    if visible.lstrip().startswith("/"):
        # Only Chat can decide whether either reading is a Command. Never
        # execute one made by joining tokens across a gap or dropping a value
        # (even a trailing one, e.g. /rename <select> would clear the title).
        # Trailing tracking images leave both readings identical.
        for comment in soup.find_all(string=lambda node: isinstance(node, Comment)):
            comment.replace_with(soup.new_tag("template"))
        separated = render(" ")
        if fields or visible.strip() != separated.strip():
            interrupted = _interrupted_readings(visible, separated)
    images = [image for image in soup.find_all("img") if image.get("alt") or image.get("usemap")]
    annotated = soup.find(("abbr", "audio", "time", "ruby", "sup", "sub")) or soup.find(
        ("ol", "li"), type=True
    )
    if not images and not fields and not annotated:
        return _BodyText(visible, "" if interrupted else None, interrupted_commands=interrupted)
    captions = []
    for field, value in fields:
        if value:
            replacement = NavigableString(value)
            field.replace_with(replacement)
            if external := labels.get(str(field.get("id", ""))):
                captions.append((replacement, external))
    maps: dict[str, Tag] = {}
    for item in soup.find_all("map"):
        if isinstance(item, Tag) and item.get("name"):
            maps.setdefault(f"#{item['name']}", item)
    linked = []
    for image in images:
        alternative = NavigableString(str(image.get("alt", "")))
        image.replace_with(alternative)
        # Emit each map once beside its first image. Repeated references to
        # one large map must not multiply its size before the mail text cap.
        mapping = maps.pop(str(image.get("usemap", "")), None)
        if mapping:
            linked.append((alternative, mapping))
    # Refuse a hidden Secret or a lost argument based on form values and alt
    # text alone. A date, media source or map link cannot supply an argument.
    with_values = render() if fields or images else visible
    # Keep the original order for every Command reading, including refusals.
    for _, external in captions:
        for label in external:
            if id(label) not in prose_labels:
                label.extract()
    for replacement, external in captions:
        for label in external:
            suffix = " " if label.get_text(strip=True).endswith(":") else ": "
            if id(label) in prose_labels:
                # Preserve prose around an inline label.
                label.insert_after(suffix, replacement.extract())
            else:
                if replacement.previous_sibling:
                    replacement.insert_before(" ")
                replacement.insert_before(label, suffix)
    for alternative, mapping in linked:
        links = soup.new_tag("span")
        for area in mapping.find_all("area"):
            if isinstance(area, Tag) and (href := _mail_link(area.get("href"))):
                link = soup.new_tag("a", href=href)
                link.string = str(area.get("alt") or area.get("title") or href)
                links.append(" ")
                links.append(link)
        alternative.insert_after(links)
    return _BodyText(
        text=render(content=True) if annotated or linked or captions else with_values,
        command_text="" if interrupted else visible,
        commands_with_values=(_bounded_text(with_values)[0],)
        if with_values.lstrip().startswith("/")
        else (),
        interrupted_commands=interrupted,
    )


def _attachment_parts(message: MIMEPart) -> Iterable[MIMEPart]:
    # Apply each container's own body rules. A skipped alternative can still
    # carry a calendar invitation or a related bundle with inline resources.
    # iter_attachments skips only the first section of each type in mixed
    # mail. Use the same partition here and in _body_text, even on repeats.
    selected = (
        {part for part in message.iter_parts() if not _mixed_section(part)}
        if message.get_content_type() == "multipart/mixed"
        else set(message.iter_attachments())
    )
    for part in message.iter_parts():
        if part in selected or part.is_attachment() or part.get_content_type() == "text/calendar":
            yield part
        elif part.get_content_maintype() == "multipart":
            yield from _attachment_parts(part)


def _attachments(message: Message) -> list[ParsedAttachment]:
    if not isinstance(message, MIMEPart):
        return []
    attachments: list[ParsedAttachment] = []
    # A mail can consist entirely of one file without a multipart wrapper.
    parts: Iterable[MIMEPart]
    if (
        message.get_content_type() == "message/rfc822"
        or (message.is_attachment() and message.get_content_maintype() == "multipart")
        or (not message.is_multipart() and message.get_body() is None)
    ):
        parts = (message,)
    else:
        parts = _attachment_parts(message)
    for part in parts:
        if part.get_content_type() == "message/rfc822":
            nested = part.get_payload()
            if isinstance(nested, list):
                for index, attached in enumerate(nested):
                    if isinstance(attached, Message):
                        attachments.append(
                            ParsedAttachment(
                                filename=part.get_filename() or f"forwarded-{index + 1}.eml",
                                media_type="message/rfc822",
                                data=_attached_message_bytes(attached),
                            )
                        )
            continue
        if part.is_multipart():
            if part.get_content_maintype() == "multipart" and (
                part.is_attachment()
                or (part.get_filename() and part.get_content_disposition() != "inline")
            ):
                # An attached MIME document owns its body and resources.
                attachments.append(
                    ParsedAttachment(
                        filename=part.get_filename() or "attachment.mime",
                        media_type=part.get_content_type(),
                        data=_attached_message_bytes(part),
                    )
                )
            else:
                attachments.extend(_attachments(part))
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue
        attachments.append(
            ParsedAttachment(
                filename=part.get_filename()
                or (
                    "forwarded-1.eml"
                    if part.get_content_type() == "message/global"
                    else "attachment"
                ),
                media_type=part.get_content_type(),
                data=payload,
                text_encoding=attachment_text_encoding(part.get_content_charset() or "")
                if part.get_content_maintype() == "text" and part.get_param("charset") is not None
                else None,
            )
        )
    return attachments


def _attached_message_bytes(message: Message) -> bytes:
    """Serialize a mail with ASCII MIME bodies, preserving every decoded leaf."""
    for part in message.walk():
        if part.is_multipart():
            continue
        raw = part.get_payload()
        # SMTP serialization normalizes even ASCII-only binary data to CRLF.
        binary = getattr(part.get("Content-Transfer-Encoding"), "cte", "") == "binary"
        if not isinstance(raw, str) or (raw.isascii() and not binary):
            continue
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            # Re-encode bytes rather than decoding their declared charset: even
            # an unknown charset must survive and remain storable as text.
            del part["Content-Transfer-Encoding"]
            part.set_payload(base64.encodebytes(payload).decode("ascii"))
            part["Content-Transfer-Encoding"] = "base64"
    return message.as_bytes(policy=policy.SMTP)

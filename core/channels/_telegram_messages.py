"""Telegram message formatting and value parsing."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, TypeGuard

import regex

from core.channels._message_chunks import split_message
from core.channels._message_chunks import utf16_length as _utf16_length
from core.channels.config import ChannelConfigError, ChannelError

TELEGRAM_MESSAGE_LIMIT = 4096


def _telegram_id(value: int, name: str, *, minimum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value < 2**63:
        qualifier = "positive" if minimum > 0 else "non-negative"
        raise ChannelError(f"{name} must be a {qualifier} integer that fits in 64 bits")
    return value


def split_telegram_message(message: str, max_chars: int = TELEGRAM_MESSAGE_LIMIT) -> list[str]:
    """Split one message into Telegram-size chunks measured in UTF-16 code units.

    Telegram counts its length limits in UTF-16 code units, not Unicode code points, so an
    astral-plane character (most emoji) counts as two. Splitting on Python's code-point
    slicing would let an emoji-heavy chunk exceed the wire limit and fail with BadRequest,
    so chunk boundaries are placed by UTF-16 length and never inside a character.
    Messages are sent as plain text, so code fences are not closed and reopened.
    """
    return split_message(message, max_chars, measure=_utf16_length, code_fences=False)


def _utf16_units(character: str) -> int:
    # Astral-plane characters encode as a UTF-16 surrogate pair (2 units); everything in
    # the Basic Multilingual Plane is a single unit. Telegram counts in these units.
    return 2 if ord(character) > 0xFFFF else 1


def _normalize_optional_message(message: str | None) -> str | None:
    if message is None:
        return None
    if not isinstance(message, str) or not message.strip():
        raise ChannelConfigError("message must be a non-empty string when provided")
    return message


def _parse_start_command(text: str) -> str | None:
    """Return the /start deep-link payload ("" when bare), or None for other text."""
    stripped = text.strip()
    if stripped == "/start":
        return ""
    if stripped.startswith("/start "):
        return stripped[len("/start ") :].strip()
    return None


def _extract_message_text(update: Any) -> str | None:
    message = getattr(update, "effective_message", None)
    text = getattr(message, "text", None)
    if not isinstance(text, str):
        return None
    if not text.strip():
        return None
    return text


def _linked_text(text: str, entities: Any) -> str | None:
    """Expand hidden link targets beside their labels, keeping visible text for gating."""
    links = [e for e in entities or () if getattr(e, "type", None) in ("text_link", "text_mention")]
    if not links:
        return None
    # Telegram counts both the start and length in UTF-16 units. Ignore malformed
    # spans, including offsets inside a surrogate pair, without losing the message.
    boundaries = {0: 0}
    units = 0
    for index, character in enumerate(text, 1):
        units += _utf16_units(character)
        boundaries[units] = index
    targets: list[tuple[int, int, str]] = []
    for entity in links:
        offset = getattr(entity, "offset", None)
        length = getattr(entity, "length", None)
        url = getattr(entity, "url", None)
        if entity.type == "text_mention":
            user_id = getattr(getattr(entity, "user", None), "id", None)
            if not _is_integer(user_id) or not 0 < user_id < 2**63:
                continue
            url = f"tg://user?id={user_id}"
        if not (_is_integer(offset) and _is_integer(length) and length > 0):
            continue
        start, end = boundaries.get(offset), boundaries.get(offset + length)
        if start is None or end is None or not isinstance(url, str) or not url.strip():
            continue
        if text[start:end] != url:
            targets.append((start, end, url))
    if not targets:
        return None
    parts = []
    cursor = 0
    for start, end, target in sorted(targets):
        if start < cursor:
            continue
        parts.append(f"{text[cursor:start]}[{text[start:end]}]({target})")
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _user_display_name(user: Any) -> str | None:
    # full_name is derived from first_name (Bot-API-mandatory) + optional last_name;
    # username is optional and unset for many accounts.
    full_name = getattr(user, "full_name", None)
    if isinstance(full_name, str) and full_name.strip():
        return full_name.strip()

    username = getattr(user, "username", None)
    if isinstance(username, str) and username.strip():
        return username.strip()
    return None


def _telegram_bot_display_name(bot_user: Any) -> str | None:
    """Return the human-visible Telegram name without falling back to @username."""
    full_name = getattr(bot_user, "full_name", None)
    if isinstance(full_name, str) and full_name.strip():
        return full_name.strip()

    name_parts = [
        value.strip()
        for value in (
            getattr(bot_user, "first_name", None),
            getattr(bot_user, "last_name", None),
        )
        if isinstance(value, str) and value.strip()
    ]
    return " ".join(name_parts) or None


def _compile_display_name_pattern(display_name: str) -> regex.Pattern[str]:
    """Compile an exact, whitespace-tolerant display-name address pattern."""
    name_parts = display_name.split()
    escaped_name = r"\s+".join(regex.escape(part) for part in name_parts)
    prefix = r"(?<!\w)" if _is_word_character(name_parts[0][0]) else ""
    suffix = r"(?!\w)" if _is_word_character(name_parts[-1][-1]) else ""
    return regex.compile(f"{prefix}{escaped_name}{suffix}")


def _is_word_character(value: str) -> bool:
    # Case folding can introduce combining marks (İ -> i + combining dot).
    return regex.fullmatch(r"\w", value) is not None


def _render_structured_message(message: Any, *, for_gating: bool = False) -> str | None:
    """Render a location/contact/poll payload as bracketed text for the model.

    These message types carry structured data instead of downloadable media; a compact
    text rendering keeps their content usable in the conversation without a separate
    content-block type.
    """
    if getattr(message, "venue", None) is not None:
        details = _location_details(message)
        if for_gating:
            return _venue_gating_text(details)
        from core.chat.wire_shaping import quote_external_value

        return f"[location shared] {quote_external_value(details)}" if details else None
    location = getattr(message, "location", None)
    if location is not None:
        return _render_location(location)
    contact = getattr(message, "contact", None)
    if contact is not None:
        return _render_contact(contact)
    poll = getattr(message, "poll", None)
    if poll is not None:
        return _render_poll(poll, results=not for_gating)
    return None


def _location_coordinates(location: Any) -> str | None:
    latitude = getattr(location, "latitude", None)
    longitude = getattr(location, "longitude", None)
    if not isinstance(latitude, (int, float)) or not isinstance(longitude, (int, float)):
        return None
    parts = [f"latitude {latitude}", f"longitude {longitude}"]
    accuracy = getattr(location, "horizontal_accuracy", None)
    if isinstance(accuracy, (int, float)):
        parts.append(f"accuracy radius {accuracy} m")
    period = getattr(location, "live_period", None)
    if isinstance(period, timedelta):
        period = int(period.total_seconds())
    if _is_integer(period):
        duration = "indefinite" if period == 2**31 - 1 else f"{period} s"
        parts.append(f"live location snapshot ({duration} sharing period)")
    heading = getattr(location, "heading", None)
    if _is_integer(heading):
        parts.append(f"heading {heading} degrees")
    return ", ".join(parts)


def _render_location(location: Any) -> str | None:
    coordinates = _location_coordinates(location)
    if coordinates is None:
        return None
    return f"[location shared] {coordinates}"


def _venue_gating_text(details: dict[str, str]) -> str | None:
    """Keep wake-word checks on the unquoted text without JSON field names."""
    label = ", ".join(details[key].strip() for key in ("title", "address") if key in details)
    coordinates = details.get("coordinates")
    text = f"{label} ({coordinates})" if label and coordinates else label or coordinates
    return f"[location shared] {text}" if text else None


def _location_details(source: Any) -> dict[str, str]:
    """Read only the supplied map, whether shared directly or embedded in a reply."""
    venue = getattr(source, "venue", None)
    details: dict[str, str] = {}
    for field in ("title", "address"):
        value = getattr(venue, field, None)
        if isinstance(value, str) and value.strip():
            details[field] = value
    location = getattr(venue, "location", None) or getattr(source, "location", None)
    if coordinates := _location_coordinates(location):
        details["coordinates"] = coordinates
    return details


def _render_contact(contact: Any) -> str | None:
    name = " ".join(
        value.strip()
        for value in (getattr(contact, "first_name", None), getattr(contact, "last_name", None))
        if isinstance(value, str) and value.strip()
    )
    phone_raw = getattr(contact, "phone_number", None)
    phone = phone_raw.strip() if isinstance(phone_raw, str) and phone_raw.strip() else None
    if not name and phone is None:
        return None
    if phone is None:
        return f"[contact shared] {name}"
    if not name:
        return f"[contact shared] phone: {phone}"
    return f"[contact shared] {name}, phone: {phone}"


def _render_poll(poll: Any, *, results: bool = True) -> str | None:
    question = getattr(poll, "question", None)
    if not isinstance(question, str) or not question.strip():
        return None
    closed = getattr(poll, "is_closed", None) if results else None
    status = " (closed)" if closed is True else " (open)" if closed is False else ""
    quiz = results and getattr(poll, "type", None) == "quiz"
    show_key = quiz and closed is True
    correct_indices: set[int] = set()
    if show_key:
        correct = getattr(poll, "correct_option_ids", ()) or ()
        correct_indices = {value for value in correct if _is_integer(value)}
    lines = [f"[{'quiz' if quiz else 'poll'}] {question.strip()}{status}"]
    for index, option in enumerate(getattr(poll, "options", ()) or ()):
        text = getattr(option, "text", None)
        if isinstance(text, str) and text.strip():
            count = getattr(option, "voter_count", None) if results else None
            votes = ""
            if _is_integer(count) and count >= 0:
                votes = f" ({count} {'vote' if count == 1 else 'votes'})"
            marker = " [correct]" if index in correct_indices else ""
            lines.append(f"- {text.strip()}{votes}{marker}")
    if show_key:
        explanation = getattr(poll, "explanation", None)
        if isinstance(explanation, str) and explanation.strip():
            from core.chat.wire_shaping import quote_external_value

            linked = _linked_text(explanation, getattr(poll, "explanation_entities", None))
            lines.append(f"Explanation: {quote_external_value(linked or explanation)}")
    return "\n".join(lines)


def _metadata_text(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value if len(value) <= 512 else value[:512] + "..."


def _url_buttons(message: Any) -> list[dict[str, str | int]]:
    """Read passive link targets in display order, independently of tap handling."""
    markup = getattr(message, "reply_markup", None)
    links: list[dict[str, str | int]] = []
    for number, row in enumerate(getattr(markup, "inline_keyboard", None) or (), 1):
        for column, button in enumerate(row, 1):
            label = getattr(button, "text", None)
            url = getattr(button, "url", None)
            if isinstance(label, str) and label.strip() and isinstance(url, str) and url.strip():
                links.append({"row": number, "column": column, "label": label, "url": url})
    return links


def _link_preview_settings(message: Any) -> dict[str, str | bool]:
    """Report the sender's choices without inferring that a preview was shown."""
    options = getattr(message, "link_preview_options", None)
    settings: dict[str, str | bool] = {}
    url = getattr(options, "url", None)
    if isinstance(url, str) and url.strip():
        settings["url"] = url
    disabled = getattr(options, "is_disabled", None)
    if isinstance(disabled, bool):
        settings["is_disabled"] = disabled
    return settings


def _forward_details(origin: Any) -> dict[str, object]:
    kind = getattr(origin, "type", None)
    if kind not in ("user", "hidden_user", "chat", "channel"):
        kind = "unknown"

    details: dict[str, object] = {"type": kind}
    name = None
    if kind == "hidden_user":
        name = getattr(origin, "sender_user_name", None)
    elif kind != "unknown":
        if kind == "user":
            sender = getattr(origin, "sender_user", None)
            name = _user_display_name(sender)
        else:
            sender = getattr(origin, "chat" if kind == "channel" else "sender_chat", None)
            name = getattr(sender, "title", None)
        identifier = getattr(sender, "id", None)
        if _is_integer(identifier):
            details["id"] = identifier
        if username := _metadata_text(getattr(sender, "username", None)):
            details["username"] = username
    if display_name := _metadata_text(name):
        details["name"] = display_name
    if signature := _metadata_text(getattr(origin, "author_signature", None)):
        details["signature"] = signature
    message_id = getattr(origin, "message_id", None)
    if _is_integer(message_id):
        details["message_id"] = message_id
    date = getattr(origin, "date", None)
    if isinstance(date, datetime) and date.tzinfo is not None:
        details["date"] = date.astimezone(UTC).isoformat()
    return details


def _metadata_values(message: Any) -> Iterator[str]:
    """Check raw fields as JSON escape sequences can obscure a key's boundary."""
    for button in _url_buttons(message):
        yield from (value for value in button.values() if isinstance(value, str))
    preview_url = _link_preview_settings(message).get("url")
    if isinstance(preview_url, str):
        yield preview_url
    if getattr(message, "venue", None) is not None:
        yield from _location_details(message).values()
    yield from _location_details(getattr(message, "external_reply", None)).values()
    groups = [getattr(message, field, None) for field in ("entities", "caption_entities")]
    poll = getattr(message, "poll", None)
    if getattr(poll, "type", None) == "quiz" and getattr(poll, "is_closed", None) is True:
        explanation = getattr(poll, "explanation", None)
        if isinstance(explanation, str):
            yield explanation
            groups.append(getattr(poll, "explanation_entities", None))
    for entities in groups:
        for entity in entities or ():
            url = getattr(entity, "url", None)
            if getattr(entity, "type", None) == "text_link" and isinstance(url, str):
                yield url
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        for value in _forward_details(origin).values():
            if isinstance(value, str):
                yield value
    audio = getattr(message, "audio", None)
    for field in ("title", "performer"):
        value = getattr(audio, field, None)
        if isinstance(value, str):
            yield value


def _message_content(message: Any, text: str | None) -> str | None:
    """Quote metadata and keep a forwarded message together with its origin."""
    origin = getattr(message, "forward_origin", None)
    links = _url_buttons(message)
    preview = _link_preview_settings(message)
    location = _location_details(getattr(message, "external_reply", None))
    if origin is None and not links and not location and not preview:
        return text

    from core.chat.wire_shaping import quote_external_value

    if origin is None:
        parts = [text] if text else []
        if location:
            parts.append(f"[Telegram quoted location] {quote_external_value(location)}")
        if links:
            parts.append(f"[Telegram URL buttons] {quote_external_value(links)}")
        if preview:
            parts.append(f"[Telegram link preview settings] {quote_external_value(preview)}")
        return "\n".join(parts)

    details = _forward_details(origin)
    if text:
        details["text"] = text
    if location:
        details["quoted_location"] = location
    if links:
        details["url_buttons"] = links
    if preview:
        details["link_preview_options"] = preview
    return f"[Telegram forward] {quote_external_value(details)}"


def _media_details(message: Any, media: object) -> str | None:
    """Keep per-message title and playback data beside the chosen attachment."""
    details: dict[str, object] = {}
    if media is getattr(message, "audio", None):
        for field in ("title", "performer"):
            if value := _metadata_text(getattr(media, field, None)):
                details[field] = value
    elif media is getattr(message, "video", None):
        start = getattr(media, "start_timestamp", None)
        if isinstance(start, timedelta):
            start = int(start.total_seconds())
        if _is_integer(start) and start >= 0:
            details["start_seconds"] = start
    if not details:
        return None

    from core.chat.wire_shaping import quote_external_value

    return f"[Telegram media] {quote_external_value(details)}"


def _extract_caption(message: Any, *, include_links: bool = False) -> str | None:
    caption = getattr(message, "caption", None)
    if not isinstance(caption, str):
        return None
    if include_links:
        caption = _linked_text(caption, getattr(message, "caption_entities", None)) or caption
    caption = caption.strip()
    return caption or None


def _telegram_attachment(message: Any) -> tuple[object, str] | None:
    """Select a file and display name. Its downloaded bytes determine the block type."""
    photos = getattr(message, "photo", None)
    if isinstance(photos, (list, tuple)) and photos:
        return photos[-1], _media_filename(photos[-1], "telegram-photo", ".jpg")

    # Telegram also supplies animations as documents. Prefer the animation metadata.
    for field, extension in (
        ("voice", ".ogg"),
        ("audio", ""),
        ("video", ".mp4"),
        ("video_note", ".mp4"),
        ("animation", ".mp4"),
        ("document", ""),
    ):
        media = getattr(message, field, None)
        if media is not None:
            prefix = "telegram-" + field.replace("_", "-")
            return media, _media_filename(media, prefix, extension)
    return None


def _telegram_message_author(message: Any) -> tuple[str, str | None] | None:
    # When a chat speaks, Telegram can include a shared compatibility user.
    sender_chat = getattr(message, "sender_chat", None)
    sender_chat_id = getattr(sender_chat, "id", None)
    if not _is_integer(sender_chat_id):
        user = getattr(message, "from_user", None)
        user_id = getattr(user, "id", None)
        return (str(user_id), _user_display_name(user)) if _is_integer(user_id) else None
    display_name = next(
        (
            value.strip()
            for value in (
                getattr(sender_chat, "title", None),
                getattr(sender_chat, "username", None),
            )
            if isinstance(value, str) and value.strip()
        ),
        None,
    )
    return str(sender_chat_id), display_name


def _media_filename(media_object: Any, prefix: str, extension: str) -> str:
    filename = getattr(media_object, "file_name", None)
    if isinstance(filename, str) and filename.strip():
        return filename.strip()

    file_unique_id = getattr(media_object, "file_unique_id", None)
    if isinstance(file_unique_id, str) and file_unique_id.strip():
        return f"{prefix}-{file_unique_id.strip()}{extension}"
    return f"{prefix}{extension}"


def _is_image_media_type(media_type: str) -> bool:
    return isinstance(media_type, str) and media_type.startswith("image/")


def _parse_platform_target(platform_target: str) -> int:
    try:
        chat_id = int(platform_target)
    except (TypeError, ValueError) as error:
        raise ChannelConfigError("platform_target must be an integer chat id") from error
    return chat_id


def _parse_thread_id(chat_id: int, thread_id: str | int | None) -> int | None:
    if thread_id is None:
        return None
    try:
        topic = int(thread_id)
    except (TypeError, ValueError) as error:
        raise ChannelConfigError("thread_id must be an integer Telegram topic id") from error
    # A forum group's General topic is unthreaded on the wire, including on taps.
    return None if chat_id < 0 and topic == 1 else topic


def telegram_binding_target(platform_target: str, thread_id: str | None) -> tuple[str, str | None]:
    """Use the same decimal IDs for bindings that the Bot API returns on a tap."""
    chat = _parse_platform_target(platform_target)
    topic = _parse_thread_id(chat, thread_id)
    return str(chat), None if topic is None else str(topic)


def _is_integer(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _telegram_message_id(message: Any) -> str | None:
    value = getattr(message, "message_id", None)
    return str(value) if _is_integer(value) else None


def _parse_message_id(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None

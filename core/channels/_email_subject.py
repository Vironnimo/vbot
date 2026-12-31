"""Email subject lines for new messages and replies."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from markdown_it.token import Token

_SUBJECT_MAX_CHARS = 78
_DEFAULT_SUBJECT = "Message"
_REPLY_PREFIX = re.compile(r"^\s*(re|aw|sv|antw)\s*:\s*", re.IGNORECASE)
_MARKDOWN_LEAD = re.compile(r"^\s*(?:#{1,6}\s+|>\s*|[-*+]\s+|\d+[.)]\s+)+")
# Stop at the next identical delimiter. Searching to the end of the line for
# every unpaired opening mark takes quadratic time on long lists of wildcards.
_MARKDOWN_MARKS = re.compile(
    r"(?<![\w\\])(?P<mark>\*{1,3}|_{1,3}|`{1,3}|~~)(?!\s)"
    r"(?P<body>(?:(?!(?P=mark)).)+)"
    r"(?<!\s)(?P=mark)(?!\w)"
)
_FILE_EXTENSION = re.compile(r"\.\w")


def reply_subject(subject: str) -> str:
    """``Re: <subject>`` without stacking another reply prefix."""
    base = subject.strip()
    while (match := _REPLY_PREFIX.match(base)) is not None:
        base = base[match.end() :]
    return f"Re: {base}" if base else f"Re: {_DEFAULT_SUBJECT}"


def _subject_inline_text(match: re.Match[str]) -> str:
    # In __init__.py and *logs*.csv the marks belong to the filename or glob.
    # Emphasis around the whole name, such as **run_logs.csv**, still unwraps.
    if match["mark"][0] in "_*" and _FILE_EXTENSION.match(match.string, match.end()):
        return match[0]
    return match["body"]


def _visible_links(line: str) -> str:
    if "](" not in line:
        return line
    from markdown_it import MarkdownIt

    # Resolve balanced destinations, titles, nested image labels and code spans
    # as CommonMark does. Keep emphasis for the filename-aware pass below and
    # never decode entities into line breaks in a mail header.
    parser = MarkdownIt("commonmark").disable(["emphasis", "autolink", "entity"])

    def visible(tokens: list[Token]) -> str:
        parts: list[str] = []
        for token in tokens:
            if token.type == "image":
                parts.append(visible(token.children or []))
            elif token.type == "code_inline":
                parts.append(f"{token.markup}{token.content}{token.markup}")
            else:
                parts.append(token.content)
        return "".join(parts)

    return visible(parser.parseInline(line)[0].children or [])


def subject_from_text(text: str | None) -> str:
    """A subject from the first non-empty line, without Markdown markers."""
    for line in (text or "").splitlines():
        plain = _visible_links(_MARKDOWN_LEAD.sub("", line))
        plain = _MARKDOWN_MARKS.sub(_subject_inline_text, plain).strip()
        if not plain:
            continue
        if len(plain) <= _SUBJECT_MAX_CHARS:
            return plain
        cut = plain[: _SUBJECT_MAX_CHARS - 1].rsplit(" ", 1)[0].rstrip()
        return f"{cut or plain[: _SUBJECT_MAX_CHARS - 1]}…"
    return _DEFAULT_SUBJECT

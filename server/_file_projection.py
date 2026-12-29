"""Public Assistant file markers, Tool media and plain copy text."""

from __future__ import annotations

import html
import mimetypes
import os
import re
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

from core.utils.canonical_file import open_canonical_file
from server._file_capabilities import FILE_URL_PREFIX

JsonObject = dict[str, Any]

# How the WebUI presents the files of a Tool display.
_TOOL_MEDIA_KINDS = ("image", "video", "audio")
CHAT_IMAGE_MEDIA_TYPES = frozenset(
    {
        "image/avif",
        "image/bmp",
        "image/gif",
        "image/jpeg",
        "image/png",
        "image/webp",
    }
)


def project_links(
    projected: JsonObject,
    output_link: Callable[[JsonObject, str], JsonObject | None],
) -> JsonObject:
    content = projected.get("content")
    references = projected.pop("output_files", None)
    if (
        projected.get("role") != "assistant"
        or not isinstance(content, str)
        or not isinstance(references, list)
    ):
        return projected

    lines = content.splitlines(keepends=True)
    links: list[JsonObject] = []
    replacements_by_line: dict[int, list[tuple[int, int, str]]] = {}
    copies_by_line: dict[int, list[tuple[int, int, str]]] = {}
    placeholders: dict[tuple[int, int], str] = {}
    for reference in references:
        if not isinstance(reference, dict):
            continue
        line_index = reference.get("line_index")
        path_value = reference.get("path")
        start_index = reference.get("start_index")
        end_index = reference.get("end_index")
        if (
            isinstance(line_index, bool)
            or not isinstance(line_index, int)
            or line_index < 0
            or line_index >= len(lines)
            or not isinstance(path_value, str)
            or isinstance(start_index, bool)
            or not isinstance(start_index, int)
            or isinstance(end_index, bool)
            or not isinstance(end_index, int)
            or not 0 <= start_index < end_index <= len(lines[line_index].rstrip("\r\n"))
        ):
            continue
        link = output_link(reference, path_value)
        if link is None:
            # A saved copy keeps its original location private even if its
            # blob is gone. Failed markers have only the attempted spelling
            # or an authorized original. Neither grants a new file here.
            name = PurePosixPath(path_value.replace("\\", "/")).name
            label = reference.get("label") or name or path_value
            original = name if "attachment_id" in reference else path_value
            too_large = reference.get("error") == "too_large"
            reason = "file too large" if too_large else "file unavailable"
            plain = f"{reference.get('label') or original} ({reason})"
            # Plain Markdown readers need a readable failure. Only the WebUI
            # uses the local fragment to place an inert, localized control.
            markdown = _escape_markdown_label(plain)
            image = lines[line_index].startswith("![", start_index) or (
                mimetypes.guess_file_type(name)[0] in CHAT_IMAGE_MEDIA_TYPES
            )
            status = "image-unavailable" if image else "file-unavailable"
            if too_large:
                status = "file-too-large"
            placeholders[line_index, start_index] = (
                f"[{_escape_markdown_label(label)}](#vbot:{status})"
            )
        else:
            links.append(link)
            plain = link.get("label") or link["filename"]
            if not link.get("label"):
                if "line" in link:
                    plain += f"#L{link['line']}"
                elif "heading" in link:
                    plain += f"#{link['heading']}"
            markdown = _file_markdown(link, plain)
        replacements_by_line.setdefault(line_index, []).append((start_index, end_index, markdown))
        copies_by_line.setdefault(line_index, []).append((start_index, end_index, plain))
    copy_lines = lines.copy()
    display_lines = lines.copy() if placeholders else None
    for line_index, replacements in replacements_by_line.items():
        if display_lines is not None:
            display_lines[line_index] = _apply_line_replacements(
                lines[line_index],
                [
                    (start, end, placeholders.get((line_index, start), text))
                    for start, end, text in replacements
                ],
            )
        lines[line_index] = _apply_line_replacements(lines[line_index], replacements)
        copy_lines[line_index] = _apply_line_replacements(
            copy_lines[line_index], copies_by_line[line_index]
        )
    projected["content"] = "".join(lines)
    if display_lines is not None:
        projected["file_markup"] = "".join(display_lines)
    if links:
        projected["file_links"] = links
    if copies_by_line:
        projected["copy_content"] = "".join(copy_lines)
    return projected


def project_media_files(
    references: Any,
    mint_token: Callable[[Path, os.stat_result | None], str],
    *,
    legacy_kind: str | None = None,
) -> list[JsonObject]:
    """Expose a Tool's display images, videos and audio as revision-aware URLs.

    Nothing is read or copied. Missing originals still get URLs: the
    ordinary 404 lets the UI show its unavailable placeholder, including
    after a server restart. References recorded without a ``kind`` take
    it from their ``media_type`` or else ``legacy_kind``.
    """
    if not isinstance(references, list):
        return []
    media: list[JsonObject] = []
    for reference in references:
        if not isinstance(reference, dict):
            continue
        path_value = reference.get("path")
        kind = reference.get("kind", legacy_kind)
        media_type = reference.get("media_type")
        if kind is None and isinstance(media_type, str):
            kind = media_type.partition("/")[0]
        if not isinstance(path_value, str) or "\0" in path_value:
            continue
        if kind not in _TOOL_MEDIA_KINDS:
            continue
        path = Path(path_value)
        if not path.is_absolute():
            continue
        filename = reference.get("filename")
        try:
            handle = open_canonical_file(path)
        except OSError, RuntimeError, ValueError:
            status = None
        else:
            status = handle.status
            handle.close()
        item: JsonObject = {
            "url": f"{FILE_URL_PREFIX}{mint_token(path, status)}",
            "filename": filename if isinstance(filename, str) and filename else path.name,
            "kind": kind,
        }
        if reference.get("role") == "source":
            item["role"] = "source"
        media.append(item)
    return media


def _remote_type(filename: str, *, line: int | None) -> str:
    # OS MIME databases disagree on common source extensions (e.g. .ts).
    # An explicit line location always requests a bounded, inert text preview.
    if line or PurePosixPath(filename).suffix.lower() in {
        ".c",
        ".cpp",
        ".cs",
        ".css",
        ".go",
        ".h",
        ".hpp",
        ".ini",
        ".java",
        ".js",
        ".json",
        ".jsx",
        ".kt",
        ".log",
        ".lua",
        ".md",
        ".php",
        ".ps1",
        ".py",
        ".rb",
        ".rs",
        ".sh",
        ".sql",
        ".svelte",
        ".swift",
        ".toml",
        ".ts",
        ".tsx",
        ".vue",
        ".yaml",
        ".yml",
    }:
        return "text/plain"
    return mimetypes.guess_file_type(filename)[0] or "application/octet-stream"


def _link_kind(media_type: str) -> str:
    if media_type in CHAT_IMAGE_MEDIA_TYPES:
        return "image"
    if media_type.startswith(("audio/", "video/")):
        return media_type.partition("/")[0]
    if media_type == "application/pdf":
        return "pdf"
    if media_type == "text/html":
        return "html"
    if media_type.startswith("text/") or media_type in {
        "application/json",
        "application/xml",
        "application/javascript",
        "image/svg+xml",
    }:
        return "text"
    return "file"


def _file_markdown(link: JsonObject, plain: str) -> str:
    label = _escape_markdown_label(plain)
    if link["kind"] == "image":
        return f"![{label}]({link['url']})"
    title = ""
    if path := link.get("path"):
        escaped = html.escape(path.replace("\\", "\\\\"), quote=True)
        escaped = escaped.replace("(", "&#40;").replace(")", "&#41;")
        escaped = escaped.replace("\r", "&#13;").replace("\n", "&#10;")
        title = f' "{escaped}"'
    return f"[{label}]({link['url']}{title})"


def _escape_markdown_label(value: str) -> str:
    # Keep URI-like labels from absorbing the next destination during binding.
    return re.sub(r"([\\\[\]_*~\x60<>&|])", r"\\\1", value).replace(":", "&#58;")


def _line_ending(value: str) -> str:
    if value.endswith("\r\n"):
        return "\r\n"
    if value.endswith(("\r", "\n")):
        return value[-1]
    return ""


def _apply_line_replacements(
    line: str,
    replacements: list[tuple[int, int, str]],
) -> str:
    ending = _line_ending(line)
    body = line[: -len(ending)] if ending else line
    for start_index, end_index, markdown in sorted(
        replacements,
        key=lambda replacement: replacement[0],
        reverse=True,
    ):
        if start_index < 0 or end_index <= start_index or end_index > len(body):
            continue
        body = body[:start_index] + markdown + body[end_index:]
    return body + ending

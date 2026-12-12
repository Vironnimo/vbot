"""Terminal presentation of semantic timeline entries supplied by the server."""

from __future__ import annotations

import json
import re
import textwrap
from datetime import UTC, datetime
from typing import Any

from cli.formatting import duration_text, inline_text
from core.utils.ids import is_safe_id

# A Tool row is one line, built as the WebUI builds it: its primary values
# shortened by their own rules, then its facts. The complete values stay in the
# expanded detail.
_TOOL_PRIMARY_WIDTH = 64
_TOOL_PATH_SEGMENTS = 3
_TOOL_FACT_UNITS = {
    "edits": ("edit", "edits"),
    "failures": ("failed", "failed"),
    "files": ("file", "files"),
    "matches": ("match", "matches"),
    "results": ("result", "results"),
}
_PREVIEW_TEXT_LABELS = frozenset({"stdout", "stderr", "output", "command output", "error"})
_ABNORMAL_TOOL_STATUS = frozenset(
    {"failed", "error", "cancelled", "partial", "interrupted", "refused"}
)
_LIVE_TOOL_STATUS = frozenset({"running", "pending", "queued", "streaming"})

# A notice block names its level; its text reads as the message's own sentence.
_NOTICE_LABELS = {"warning": "Warning", "error": "Error"}
_MEMORY_CHANGE_MARKS = {"added": "+", "removed": "-", "replaced": "~"}

type JsonObject = dict[str, Any]

_CONTROL = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|"
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]"
)


def terminal_text(value: str) -> str:
    """Keep content text from emitting terminal control sequences."""
    return _CONTROL.sub("", value)


def terminal_label(value: str) -> str:
    """Strip terminal sequences and escape line breaks before styling a single row."""
    return inline_text(terminal_text(value))


def content_text(content: Any) -> str:
    if isinstance(content, str):
        return terminal_text(content)
    if isinstance(content, list):
        result: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                result.append(str(block.get("text", "")))
            elif block.get("type") in {"media", "file", "image", "file_mention"}:
                label = block.get(
                    "filename", block.get("path", block.get("attachment_id", "attachment"))
                )
                result.append(f"\nfile: {label}")
        return terminal_text("\n".join(result))
    return "" if content is None else terminal_text(str(content))


def one_line(value: str, width: int = 96) -> str:
    """One picker row for content that may span many lines."""
    return textwrap.shorten(" ".join(value.split()), width=width, placeholder="…")


def truncated(value: str, width: int) -> str:
    """Cut a one-line value to the room it has, so nothing wraps out of sight.

    `one_line` drops whole words and suits prose; a row that carries a path keeps
    its beginning instead, which is what the width is there to show.
    """
    value = terminal_label(value)
    if len(value) <= width:
        return value
    return f"{value[: max(1, width - 1)]}…"


def scalar_text(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return terminal_text(str(value))


def structured(value: Any, *, level: int = 0) -> str:
    """Read a payload as indented `key: value` lines instead of raw JSON.

    Detail dialogs and expanded Tool rows show machine payloads to a human, so
    braces, quotes and commas only cost attention here.
    """
    pad = "  " * level
    if isinstance(value, dict):
        lines: list[str] = []
        for key, item in value.items():
            key = terminal_label(str(key))
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{pad}{key}:")
                lines.append(structured(item, level=level + 1))
            elif isinstance(item, str) and "\n" in item:
                lines.append(f"{pad}{key}:")
                lines.append(
                    "\n".join(f"{pad}  {line}" for line in terminal_text(item).splitlines())
                )
            elif item == "" or item is None:
                continue
            else:
                lines.append(f"{pad}{key}: {scalar_text(item)}")
        return "\n".join(lines)
    if isinstance(value, list):
        if not value:
            return ""
        lines = []
        for item in value:
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{pad}-")
                lines.append(structured(item, level=level + 1))
            else:
                lines.append(f"{pad}- {scalar_text(item)}")
        return "\n".join(lines)
    return f"{pad}{scalar_text(value)}"


def pretty(value: Any) -> str:
    """Kept name for callers that render a payload for a human to read."""
    return structured(value)


_GOAL_PAUSES = {
    "user": "Goal paused",
    "agent": "Goal paused by the agent",
    "stop": "Goal paused because the turn was stopped",
    "run_failed": "Goal paused because a turn failed",
    "limit": "Goal paused at its limit of automatic turns",
    "restart": "Goal paused because vBot restarted",
    "takeover": "Goal paused because the session moved to another agent",
}
_GOAL_EVENTS = {
    "resumed": "Goal resumed",
    "reactivated": "Goal continues after your reply",
    "blocked": "Goal waiting: the agent needs your input",
    "complete": "Goal complete",
    "cleared": "Goal cleared",
}


def goal_text(item: JsonObject) -> str:
    """One goal change, a Run child or a History row; unknown facts read plainly."""
    message = item.get("message")
    goal: JsonObject = message if isinstance(message, dict) else item
    event, limit = goal.get("event"), goal.get("max_turns")
    limited = isinstance(limit, int) and not isinstance(limit, bool)
    if event == "set":
        objective = goal.get("objective")
        if not isinstance(objective, str) or not objective:
            return "Goal set"
        suffix = f" · up to {limit} automatic turns" if limited else ""
        return terminal_text(f"Goal set: {objective}{suffix}")
    if event == "turn":
        turn = goal.get("turn")
        if isinstance(turn, int) and limited:
            return f"Goal · automatic turn {turn} of {limit}"
        return "Goal · automatic turn"
    if event == "paused":
        if goal.get("reason") == "limit" and limited:
            return f"Goal paused at its limit of {limit} automatic turns"
        return _GOAL_PAUSES.get(str(goal.get("reason")), "Goal paused")
    return _GOAL_EVENTS.get(str(event), "Goal updated")


def subagent_messages(item: JsonObject) -> list[JsonObject]:
    """The ``message_parent`` messages of a Run child or a History row."""
    message = item.get("message")
    source: JsonObject = message if isinstance(message, dict) else item
    entries = source.get("messages")
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def widget_states(item: JsonObject) -> list[JsonObject]:
    """The widget states of a Run child or a History row the user sent."""
    message = item.get("message")
    source: JsonObject = message if isinstance(message, dict) else item
    entries = source.get("widgets")
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def item_text(item: JsonObject) -> str:
    kind = item.get("type")
    if kind == "provider_retry":
        attempt, maximum = item.get("attempt"), item.get("max_attempts")
        retry_notice = "Provider retry"
        if type(attempt) is int and type(maximum) is int and 1 <= attempt <= maximum:
            retry_notice += f" {attempt}/{maximum}"
        delay = item.get("delay_seconds")
        if isinstance(delay, (int, float)) and not isinstance(delay, bool) and 0 < delay < 2**53:
            retry_notice += f" · announced delay {delay:g}s"
        return retry_notice
    if kind == "usage_limit_warning":
        window = item.get("window")
        label = {
            "five_hour": "five-hour limit",
            "seven_day": "weekly limit",
            "seven_day_opus": "weekly Opus limit",
            "seven_day_sonnet": "weekly Sonnet limit",
            "overage": "extra usage limit",
        }.get(window if isinstance(window, str) else "", "usage limit")
        warning = f"You’re approaching Claude’s {label}."
        if (reset := _instant(item.get("resets_at"))) is not None:
            warning += f" Resets {reset.astimezone(UTC):%Y-%m-%d %H:%M UTC}."
        return warning
    if kind == "goal_event":
        return goal_text(item)
    if kind == "widget_state":
        return "\n".join(
            terminal_text(
                f"{entry.get('title') or 'Widget'}: "
                + json.dumps(entry.get("state") or {}, ensure_ascii=False)
            )
            for entry in widget_states(item)
        )
    if kind == "subagent_message":
        entries = subagent_messages(item)
        if len(entries) == 1:
            return terminal_text(str(entries[0].get("content") or ""))
        return "\n\n".join(
            terminal_text(f"{entry.get('title') or 'Sub-Agent'}: {entry.get('content') or ''}")
            for entry in entries
        )
    if kind == "message":
        return content_text((item.get("message") or {}).get("content"))
    if kind == "user_message":
        content = item.get("content")
        if content is None:
            content = (item.get("message") or {}).get("content")
        return content_text(content)
    if kind == "takeover_separator":
        message = item.get("message") or {}
        content = message.get("content")
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError:
                content = None
        if isinstance(content, dict):
            source, destination = content.get("from"), content.get("to")
            if isinstance(source, str) and isinstance(destination, str):
                return terminal_text(f"{source} → {destination}")
        return "Control passed to another Agent."
    if kind == "compaction_separator":
        status = item.get("status") or "completed"
        if status not in {"running", "failed", "completed"}:
            status = "completed"
        descriptions = {
            "running": "Context compaction is running.",
            "failed": "Context compaction failed.",
            "completed": "Context compaction completed.",
        }
        details: list[str] = []
        message = item.get("message") or {}
        usage = message.get("usage") or {}
        before = item.get("contextTokensBefore", usage.get("context_tokens_before"))
        after = item.get("contextTokensAfter", usage.get("context_tokens_after"))
        if isinstance(before, (int, float)) and isinstance(after, (int, float)):
            details.append(f"Context: {before:,} → {after:,} tokens")
        duration_ms = item.get("durationMs", usage.get("compaction_duration_ms"))
        if isinstance(duration_ms, (int, float)) and duration_ms >= 0:
            details.append(f"Duration: {duration_text(duration_ms)}")
        return terminal_text("\n".join([descriptions[status], *details]))
    return content_text(item.get("content", item.get("text", "")))


def item_heading(item: JsonObject) -> str | None:
    """Name only the rows whose kind is not obvious from how they look."""
    kind = item.get("type")
    if kind == "message":
        role = terminal_label(str((item.get("message") or {}).get("role", "message")))
        # The operator's own rows carry an accent bar, model output reads as the
        # default body; a label above each of them repeats what the eye sees.
        return None if role in {"user", "assistant"} else role.capitalize()
    if kind == "user_message":
        return "User Steer · delivered"
    if kind == "widget_state":
        return "Widget values sent"
    if kind == "subagent_message":
        entries = subagent_messages(item)
        if len(entries) == 1:
            return terminal_text(f"Message from Sub-Agent {entries[0].get('title') or ''}".strip())
        return "Messages from Sub-Agents"
    if kind == "takeover_separator":
        return "Agent takeover"
    if kind == "compaction_separator":
        status = item.get("status") or "completed"
        if status not in {"running", "failed", "completed"}:
            status = "completed"
        return f"Compaction · {status}"
    return None


def tool_title(item: JsonObject) -> str:
    """The Tool's name, what this call worked on, and a status worth reading."""
    parts = (str(item.get("name") or "Tool"), tool_summary(item))
    title = " · ".join(part for part in parts if part)
    status = str(item.get("status") or "")
    # A Tool that ran through needs no verdict in its row; running and failed
    # calls are the two the operator must not read past.
    if status not in {"success", "completed", ""}:
        title += f" · {status}"
    return title


def tool_summary(item: JsonObject) -> str:
    """What the call worked on and what came of it, in one short line."""
    _, primary, facts, _ = tool_parts(item)
    return " · ".join([*primary, *(text for text, _ in facts)])


def tool_parts(item: JsonObject) -> tuple[str, list[str], list[tuple[str, str]], str]:
    """Structured header parts for styled rendering: name, primaries, typed facts, status."""
    name = terminal_text(str(item.get("name") or "Tool"))
    display = item.get("display") or {}
    primary = [
        text
        for part in (display.get("primary") or [])[:2]
        if isinstance(part, dict) and (text := _primary_text(part))
    ]
    if not primary and (summary := terminal_text(str(display.get("summary") or "")).strip()):
        primary = [_shortened(summary, "end", _TOOL_PRIMARY_WIDTH)]
    facts: list[tuple[str, str]] = []
    for fact in display.get("facts") or []:
        if text := _fact_text(fact):
            role = "muted"
            if isinstance(fact, dict) and fact.get("kind") == "line_change":
                role = "added" if fact.get("change") == "added" else "removed"
            facts.append((text, role))
    if used := _secrets_used(display):
        facts.append(
            (f"{len(used)} secret" if len(used) == 1 else f"{len(used)} secrets", "accent")
        )
    status = terminal_label(str(item.get("status") or ""))
    status_tag = (
        status
        if status not in {"success", "completed", ""} and status not in _LIVE_TOOL_STATUS
        else ""
    )
    return name, primary, facts, status_tag


def _last_meaningful_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        cleaned = " ".join(terminal_text(line).split())
        if cleaned:
            return cleaned
    return ""


def _first_meaningful_line(text: str) -> str:
    for line in text.splitlines():
        cleaned = " ".join(terminal_text(line).split())
        if cleaned:
            return cleaned
    return ""


def tool_preview(item: JsonObject) -> tuple[str, str] | None:
    """One concise preview line for collapsed calls with high-signal output or errors.

    Ordinary file reads and searches return None so long histories stay compact.
    """
    status = str(item.get("status") or "")
    if (
        not item.get("finished")
        and item.get("output")
        and (line := _last_meaningful_line(content_text(item["output"])))
    ):
        return line, "muted"

    display = item.get("display") or {}
    details = display.get("details") or []
    abnormal = status in _ABNORMAL_TOOL_STATUS
    level = "error" if status in {"failed", "error"} else "warning"

    for block in details:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "notice":
            line = _first_meaningful_line(scalar_text(block.get("text")))
            if line:
                notice_level = "error" if block.get("level") == "error" else "warning"
                return line, notice_level

    if abnormal:
        result = _json_value(item.get("result"))
        if isinstance(result, dict):
            for key in ("error", "message", "stderr", "detail"):
                val = result.get(key)
                if isinstance(val, str) and (line := _first_meaningful_line(val)):
                    return line, level
                if (
                    isinstance(val, dict)
                    and isinstance(val.get("message"), str)
                    and (line := _first_meaningful_line(val["message"]))
                ):
                    return line, level
        elif isinstance(result, str) and (line := _first_meaningful_line(result)):
            return line, level

    for block in details:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            label = str(block.get("label") or "").strip().casefold()
            if label in _PREVIEW_TEXT_LABELS:
                given = block.get("text")
                raw = given if isinstance(given, str) else _source_text(block.get("source"), item)
                line = (
                    _first_meaningful_line(raw)
                    if label in {"stderr", "error"}
                    else _last_meaningful_line(raw)
                )
                if line:
                    return line, ("error" if label == "error" else "muted")
        elif kind == "memory_changes":
            changes = block.get("changes") or []
            for change in changes:
                if isinstance(change, dict) and change.get("text"):
                    mark = _MEMORY_CHANGE_MARKS.get(str(change.get("op")), "·")
                    line = _first_meaningful_line(f"{mark} {scalar_text(change.get('text'))}")
                    if line:
                        return line, "muted"
    return None


def _secrets_used(display: JsonObject) -> list[str]:
    """The Secrets vBot put into the call, as `GITHUB.password (terminal)`."""
    used = display.get("secrets_used")
    if not isinstance(used, list):
        return []
    return [terminal_text(entry) for entry in used if isinstance(entry, str) and entry]


def _primary_text(part: JsonObject) -> str:
    value = terminal_text(str(part.get("value") or part.get("full_value") or "")).strip()
    if not value:
        return ""
    if part.get("kind") == "path":
        segments = [segment for segment in value.replace("\\", "/").split("/") if segment]
        if len(segments) > _TOOL_PATH_SEGMENTS:
            value = "…/" + "/".join(segments[-_TOOL_PATH_SEGMENTS:])
    width = part.get("max_characters")
    if not isinstance(width, int) or width < 1:
        width = _TOOL_PRIMARY_WIDTH
    return _shortened(value, str(part.get("truncate") or "end"), width)


def _shortened(value: str, mode: str, width: int) -> str:
    if mode == "never" or len(value) <= width:
        return value
    if width == 1:
        return "…"
    if mode == "start":
        return "…" + value[-(width - 1) :]
    if mode == "middle":
        head = width // 2
        return value[:head] + "…" + value[len(value) - (width - 1 - head) :]
    return value[: width - 1] + "…"


def _fact_text(fact: Any) -> str:
    if not isinstance(fact, dict):
        return ""
    kind, value = fact.get("kind"), fact.get("value")
    if kind == "line_range":
        start, end = fact.get("start"), fact.get("end")
        if isinstance(start, int) and isinstance(end, int) and 1 <= start <= end:
            return f"lines {start}-{end}"
        return ""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return ""
    if kind == "line_change" and fact.get("change") in {"added", "removed"}:
        return f"{'+' if fact['change'] == 'added' else '-'}{value}"
    if kind == "count" and (labels := _TOOL_FACT_UNITS.get(str(fact.get("unit")))):
        at_least = fact.get("at_least") is True
        label = labels[0] if value == 1 and not at_least else labels[1]
        return f"{value}{'+' if at_least else ''} {label}"
    return ""


def _instant(value: Any) -> datetime | None:
    try:
        instant = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return instant if instant.tzinfo else instant.replace(tzinfo=UTC)


def tool_time(item: JsonObject, now: datetime | None = None) -> str:
    """How long a Tool call ran, or has run so far; empty while it is prepared."""
    status = str(item.get("status") or "")
    timing = item.get("timing") or {}
    if status == "running":
        started = _instant(
            timing.get("started_at") or item.get("startedAt") or item.get("timestamp")
        )
        if started is None:
            return ""
        elapsed = ((now or datetime.now(UTC)) - started).total_seconds() * 1000
        return duration_text(elapsed)
    if status in {"preparing", "pending", "queued", "interrupted"}:
        return ""
    duration = item.get("durationMs")
    if not isinstance(duration, (int, float)):
        duration = timing.get("duration_ms")
    if not isinstance(duration, (int, float)):
        started, ended = _instant(timing.get("started_at")), _instant(timing.get("completed_at"))
        if started is None or ended is None or ended < started:
            return ""
        duration = (ended - started).total_seconds() * 1000
    return duration_text(duration) if duration >= 0 else ""


def tool_detail_sections(item: JsonObject) -> list[tuple[str, Any]]:
    """Structured detail sections ordered for human scanning (diffs and output first)."""
    display = item.get("display") or {}
    rich_sections: list[tuple[str, Any]] = []
    for detail in display.get("details") or []:
        if not isinstance(detail, dict):
            continue
        kind = detail.get("type")
        if kind == "file_changes":
            files = [entry for entry in detail.get("files") or [] if isinstance(entry, dict)]
            if files:
                rich_sections.append(("file_changes", files))
        elif kind == "memory_changes":
            rich_sections.append(("memory_changes", detail))
        elif kind == "notice":
            text = scalar_text(detail.get("text")).strip()
            if text:
                rich_sections.append(("notice", (str(detail.get("level") or "warning"), text)))
        elif kind == "text":
            label = scalar_text(detail.get("label") or "text")
            given = detail.get("text")
            text = given if isinstance(given, str) else _source_text(detail.get("source"), item)
            text = text.strip()
            if text:
                rich_sections.append(("text", (label, terminal_text(text))))
        elif kind == "results":
            entries = [entry for entry in detail.get("items") or [] if isinstance(entry, dict)]
            if entries:
                rich_sections.append(("results", entries))
        else:
            fallback = structured(detail)
            if fallback:
                rich_sections.append(("raw", fallback))

    if not item.get("finished") and item.get("output"):
        live = content_text(item["output"]).strip()
        if live:
            rich_sections.insert(0, ("live_output", live))

    secondary: list[tuple[str, Any]] = []
    if used := _secrets_used(display):
        secondary.append(("secrets", used))
    hidden = display.get("hidden_argument_keys") or []
    args = {key: value for key, value in (item.get("arguments") or {}).items() if key not in hidden}
    if args:
        secondary.append(("arguments", structured(args)))
    if item.get("result") is not None:
        result_text = structured(_json_value(item["result"]))
        if result_text:
            secondary.append(("result", result_text))
    if display.get("media"):
        media_text = structured(display["media"])
        if media_text:
            secondary.append(("media", media_text))
    return [*rich_sections, *secondary]


def tool_detail(item: JsonObject) -> str:
    display = item.get("display") or {}
    hidden = display.get("hidden_argument_keys") or []
    args = {key: value for key, value in (item.get("arguments") or {}).items() if key not in hidden}
    parts: list[str] = []
    # Each section's lines sit indented under its label.
    if args:
        parts.append(f"Arguments\n{_indent(structured(args))}")
    if used := _secrets_used(display):
        parts.append("Secrets used\n" + "\n".join(f"  {entry}" for entry in used))
    if not item.get("finished") and item.get("output"):
        parts.append(f"Output\n{_indent(content_text(item['output']))}")
    if item.get("result") is not None:
        parts.append(f"Result\n{_indent(structured(_json_value(item['result'])))}")
    for detail in display.get("details") or []:
        if not isinstance(detail, dict):
            continue
        if detail.get("type") == "file_changes":
            for change in detail.get("files", []):
                parts.append(f"{change.get('change', '')} {change.get('path', '')}".strip())
                for hunk in change.get("hunks", []):
                    parts.append(f"@@ -{hunk.get('old_start')} +{hunk.get('new_start')} @@")
                    parts.extend(hunk.get("lines", []))
                if change.get("omitted_lines"):
                    parts.append(f"{change['omitted_lines']} more diff lines omitted by the server")
            continue
        block = _detail_block(detail, item)
        if block:
            parts.append(block)
    if display.get("media"):
        parts.extend(["Files (download through F8)", structured(display["media"])])
    return terminal_text("\n\n".join(parts))


def _indent(text: str, pad: str = "  ") -> str:
    return "\n".join(f"{pad}{line}" if line else "" for line in text.splitlines())


def _path_value(value: Any, path: list[Any]) -> Any:
    for key in path:
        if isinstance(value, dict) and isinstance(key, str):
            value = value.get(key)
        elif isinstance(value, list) and isinstance(key, int) and 0 <= key < len(value):
            value = value[key]
        else:
            return None
    return value


def _source_text(source: Any, item: JsonObject) -> str:
    """Read a detail block's value from the call's arguments or its own result."""
    if not isinstance(source, dict):
        return ""
    origin = source.get("from")
    path = source.get("path")
    if origin not in {"arguments", "result"} or not isinstance(path, list):
        return ""
    root = item.get("arguments") if origin == "arguments" else _json_value(item.get("result"))
    value = _path_value(root, path)
    if value is None or value == "":
        return ""
    if isinstance(value, dict | list):
        return structured(value)
    return scalar_text(value)


def _detail_block(block: JsonObject, item: JsonObject) -> str:
    """Read one of a Tool's structured detail blocks as text a human reads."""
    kind = block.get("type")
    if kind == "notice":
        text = scalar_text(block.get("text"))
        prefix = _NOTICE_LABELS.get(str(block.get("level")))
        return f"{prefix}: {text}" if prefix else text
    if kind == "text":
        label = scalar_text(block.get("label") or "text")
        given = block.get("text")
        text = given if isinstance(given, str) else _source_text(block.get("source"), item)
        text = text.strip()
        if not text:
            return ""
        return f"{label}:\n{_indent(text)}" if "\n" in text else f"{label}: {text}"
    if kind == "results":
        rows: list[str] = []
        for entry in block.get("items") or []:
            if not isinstance(entry, dict):
                continue
            head = " · ".join(
                scalar_text(entry[field]) for field in ("title", "meta", "time") if entry.get(field)
            )
            if head:
                rows.append(head)
            body = entry.get("text")
            if isinstance(body, str) and body.strip():
                rows.append(_indent(body.strip()))
        return "\n".join(rows)
    if kind == "memory_changes":
        revision = block.get("revision")
        rows = [
            f"Memory ({scalar_text(block.get('scope'))})"
            + (f" · revision {revision}" if isinstance(revision, int) else "")
        ]
        for change in block.get("changes") or []:
            if not isinstance(change, dict):
                continue
            mark = _MEMORY_CHANGE_MARKS.get(str(change.get("op")), "·")
            previous = change.get("previous")
            if change.get("op") == "replaced" and previous:
                rows.append(f"{mark} {scalar_text(previous)} → {scalar_text(change.get('text'))}")
            else:
                rows.append(f"{mark} {scalar_text(change.get('text'))}")
        return "\n".join(rows)
    return structured(block)


def flatten(items: list[JsonObject]) -> list[JsonObject]:
    result = []
    for item in items:
        result.append(item)
        if item.get("type") == "assistant_run":
            result.extend(item.get("items", []))
    return result


def transcript_item_text(item: JsonObject) -> str:
    """The complete loaded row for conversation search, copy and export."""
    if item.get("type") == "tool_call":
        title = terminal_text(tool_title(item))
        detail = tool_detail(item)
        return f"{title}\n{detail}" if detail else title
    return item_text(item)


def file_links(items: list[JsonObject]) -> list[tuple[str, str]]:
    """Expose delivery links for an explicit local download; never fetch them here."""
    result: dict[str, str] = {}
    for item in flatten(items):
        for media in (item.get("display") or {}).get("media") or []:
            if isinstance(media, dict) and isinstance(media.get("url"), str):
                result[media["url"]] = str(
                    media.get("filename") or media.get("label") or media["url"]
                )
        for label, url in re.findall(r"\[([^\]]*)\]\(([^\s)]+)(?:\s+[^)]*)?\)", item_text(item)):
            if any(
                prefix in url
                for prefix in ("/api/files/", "/api/attachments/", "/api/speech/artifacts/")
            ):
                result[url] = label or url
        message = item.get("message")
        if not isinstance(message, dict):
            message = item
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("attachment_id"):
                    url = f"/api/attachments/{block['attachment_id']}"
                    result[url] = str(block.get("filename") or block["attachment_id"])
        tool_result = _json_value(item.get("result")) if item.get("type") == "tool_call" else None
        if isinstance(tool_result, dict):
            artifacts = tool_result.get("artifacts")
            if isinstance(artifacts, list):
                for artifact in artifacts:
                    _add_artifact_link(result, artifact)
            data = tool_result.get("data")
            if isinstance(data, dict):
                _add_artifact_link(result, data.get("artifact"))
    return [(label, url) for url, label in result.items()]


def _json_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _add_artifact_link(result: dict[str, str], artifact: Any) -> None:
    if not isinstance(artifact, dict):
        return
    attachment_id = artifact.get("attachment_id")
    if artifact.get("kind") == "read_media" and is_safe_id(attachment_id):
        result[f"/api/attachments/{attachment_id}"] = str(artifact.get("filename") or attachment_id)
        return
    url = artifact.get("url")
    if not isinstance(url, str) or not any(
        prefix in url for prefix in ("/api/files/", "/api/attachments/", "/api/speech/artifacts/")
    ):
        return
    result[url] = str(artifact.get("filename") or artifact.get("label") or url)

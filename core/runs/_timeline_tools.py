"""Tool row identity and presentation for the timeline and raw lookup.

A Tool row is presentation: its display, status and times, plus bounded previews
of the call's arguments and result that hold the small fields rows are built from
(a command's id and status, a Sub-Agent's Session, a speech artifact). The
complete arguments and result stay with the projection and reach a client only
when it asks for the raw call. Detail blocks that point into the arguments or
result are resolved here, so a client never needs the full values to show them.
"""

from __future__ import annotations

import copy
import json
from bisect import insort
from dataclasses import dataclass
from typing import Any

JsonObject = dict[str, Any]

# Canonical History has no provisional ids. Its existing matcher passes this
# default previous key, which can still match a stored call literally named "None".
_HISTORY_PREVIOUS_KEY = "id-None"


@dataclass(frozen=True, slots=True)
class ToolOccurrence:
    position: int
    row: JsonObject


class LiveToolRows:
    """Find live occurrences by their current key, including provisional aliases."""

    def __init__(self) -> None:
        self._by_key: dict[str, list[ToolOccurrence]] = {}
        self._by_identity: dict[int, ToolOccurrence] = {}

    def find(
        self, key: str, previous_key: str, assistant_id: str | None, *, unfinished: bool
    ) -> JsonObject | None:
        current = self._candidate(key, assistant_id, unfinished)
        if previous_key != key:
            current = _later(current, self._candidate(previous_key, assistant_id, unfinished))
        return current.row if current is not None else None

    def _candidate(
        self, key: str, assistant_id: str | None, unfinished: bool
    ) -> ToolOccurrence | None:
        for occurrence in reversed(self._by_key.get(key, ())):
            child = occurrence.row
            owner = child.get("assistantMessageId")
            if (not assistant_id or not owner or assistant_id == owner) and (
                not unfinished or not child.get("finished")
            ):
                return occurrence
        return None

    def record(self, child: JsonObject, key: str) -> None:
        """Index the row before its key changes, keeping its creation position."""
        identity = id(child)
        occurrence = self._by_identity.get(identity)
        if occurrence is None:
            occurrence = ToolOccurrence(len(self._by_identity), child)
            self._by_identity[identity] = occurrence
            self._by_key.setdefault(key, []).append(occurrence)
            return
        old_key = child["key"]
        if old_key != key:
            bucket = self._by_key[old_key]
            bucket.remove(occurrence)
            if not bucket:
                del self._by_key[old_key]
            insort(self._by_key.setdefault(key, []), occurrence, key=lambda row: row.position)


class HistoryToolRows:
    """Find the last matching durable Tool row in creation order.

    Once a row has an Assistant id, only that Assistant can declare it again.
    Rows under the historical previous key can move to another key on a match.
    """

    def __init__(self) -> None:
        self._position = 0
        self._by_key: dict[str, ToolOccurrence] = {}
        self._by_assistant: dict[tuple[str, str], ToolOccurrence] = {}
        self._unassigned: dict[str, list[ToolOccurrence]] = {}
        self._alias_rows: list[ToolOccurrence] = []

    def find(self, key: str, assistant_id: str | None) -> ToolOccurrence | None:
        current = self._candidate(key, assistant_id)
        if key == _HISTORY_PREVIOUS_KEY or not self._alias_rows:
            return current
        return _later(current, self._candidate(_HISTORY_PREVIOUS_KEY, assistant_id))

    def _candidate(self, key: str, assistant_id: str | None) -> ToolOccurrence | None:
        if assistant_id:
            unassigned = self._unassigned.get(key)
            if unassigned is not None:
                # A declaration can claim an orphan result. Remove it from the
                # unassigned lookup when it next reaches the end of the list.
                while unassigned and (
                    unassigned[-1].row.get("assistantMessageId") or unassigned[-1].row["key"] != key
                ):
                    unassigned.pop()
            return _later(
                self._by_assistant.get((key, assistant_id)), unassigned[-1] if unassigned else None
            )
        if key == _HISTORY_PREVIOUS_KEY:
            while self._alias_rows and self._alias_rows[-1].row["key"] != key:
                self._alias_rows.pop()
            return self._alias_rows[-1] if self._alias_rows else None
        return self._by_key.get(key)

    def record(
        self,
        child: JsonObject,
        occurrence: ToolOccurrence | None,
        key: str,
        assistant_id: str | None,
    ) -> None:
        """Record a match before the caller updates the row's key and owner."""
        old_key = child["key"] if occurrence is not None else None
        old_assistant = child.get("assistantMessageId")
        if old_key == key and (old_assistant or not assistant_id):
            return
        if occurrence is None:
            occurrence = ToolOccurrence(self._position, child)
            self._position += 1
        if old_key != key:
            if key == _HISTORY_PREVIOUS_KEY:
                self._alias_rows.append(occurrence)
            else:
                previous = self._by_key.get(key)
                if previous is None or occurrence.position > previous.position:
                    self._by_key[key] = occurrence
            if old_key == _HISTORY_PREVIOUS_KEY and old_assistant:
                del self._by_assistant[old_key, old_assistant]
        if owner := assistant_id or old_assistant:
            self._by_assistant[key, owner] = occurrence
        elif old_key != key:
            # Only a result can add an ownerless row. It always takes the last
            # candidate, so these rows enter each key in creation order.
            self._unassigned.setdefault(key, []).append(occurrence)


def _later(first: ToolOccurrence | None, second: ToolOccurrence | None) -> ToolOccurrence | None:
    if first is None or (second is not None and second.position > first.position):
        return second
    return first


# A preview keeps every field, but each string to this many characters, each
# list to this many entries and nesting to this depth.
PREVIEW_STRING_LENGTH = 1_000
_COLLAPSED_RESULT_LENGTH = 160
PREVIEW_LIST_LENGTH = 20
PREVIEW_DEPTH = 6
# A resolved detail text, like the Tool display's own text blocks
# (`core.tools._tool_display.MAX_TOOL_DISPLAY_TEXT_LENGTH`).
DETAIL_TEXT_LENGTH = 16_384
# Texts whose newest lines matter most keep their end when shortened.
_TAIL_TEXT_LABELS = frozenset({"output", "screen", "scrollback"})
_TRUNCATED = "…"


def bounded_preview(
    value: Any, *, tool_result: bool = False, compact_plain_text: bool = False
) -> tuple[Any, bool]:
    """Return a bounded copy of *value* and whether anything was left out.

    A JSON string is previewed as the value it holds, so a persisted result
    reads like a live one.
    """
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            decoded = None
        if isinstance(decoded, (dict, list)):
            value = decoded
        elif compact_plain_text and len(value) > PREVIEW_STRING_LENGTH:
            return value[: _COLLAPSED_RESULT_LENGTH - 1] + _TRUNCATED, True
    preview, cut = _bounded(value, PREVIEW_DEPTH)
    if tool_result and isinstance(value, dict) and isinstance(value.get("artifacts"), list):
        # Keep only compact media references beyond the normal list limit,
        # so a large MCP result can still expose every item in its gallery.
        for artifact in value["artifacts"][PREVIEW_LIST_LENGTH:]:
            if isinstance(artifact, dict) and artifact.get("kind") == "read_media":
                preview["artifacts"].append(
                    {
                        key: field[:PREVIEW_STRING_LENGTH]
                        for key in ("kind", "attachment_id", "filename", "media_type")
                        if isinstance(field := artifact.get(key), str)
                    }
                )
    return preview, cut


def _bounded(value: Any, depth: int) -> tuple[Any, bool]:
    if isinstance(value, str):
        if len(value) <= PREVIEW_STRING_LENGTH:
            return value, False
        return value[: PREVIEW_STRING_LENGTH - 1] + _TRUNCATED, True
    if isinstance(value, dict):
        if depth <= 0:
            return {}, bool(value)
        result: JsonObject = {}
        cut = False
        for key, entry in value.items():
            result[key], entry_cut = _bounded(entry, depth - 1)
            cut = cut or entry_cut
        return result, cut
    if isinstance(value, list):
        if depth <= 0:
            return [], bool(value)
        entries = []
        cut = len(value) > PREVIEW_LIST_LENGTH
        for entry in value[:PREVIEW_LIST_LENGTH]:
            bounded, entry_cut = _bounded(entry, depth - 1)
            entries.append(bounded)
            cut = cut or entry_cut
        return entries, cut
    return copy.deepcopy(value), False


def presented_display(display: Any, arguments: Any, result: Any) -> Any:
    """Return *display* with each detail text that names a source resolved.

    A source that holds no text drops its block, as the WebUI did before.
    """
    if not isinstance(display, dict) or not isinstance(display.get("details"), list):
        return copy.deepcopy(display)
    presented = copy.deepcopy(display)
    blocks = []
    for block in presented["details"]:
        if isinstance(block, dict) and block.get("type") == "text" and "source" in block:
            text = _source_text(block["source"], arguments, result)
            if not text:
                continue
            block = {key: value for key, value in block.items() if key != "source"}
            block["text"], cut = _detail_text(text, tail=block.get("label") in _TAIL_TEXT_LABELS)
            if cut:
                block["truncated"] = True
        blocks.append(block)
    presented["details"] = blocks
    return presented


def merged_secrets_used(previous: Any, display: Any) -> Any:
    """Keep the Secrets an earlier display of the call named in its newer one."""
    if not isinstance(display, dict) or not isinstance(previous, dict):
        return display
    earlier = previous.get("secrets_used")
    if not isinstance(earlier, list) or not earlier:
        return display
    later = display.get("secrets_used")
    if not isinstance(later, list):
        later = []
    merged = list(dict.fromkeys([*earlier, *later]))
    return {**display, "secrets_used": merged} if merged != later else display


def tool_result_status(result: Any, name: str, display: Any, error: Any) -> str:
    """Classify a Tool result for conversation rows and activity summaries."""
    if isinstance(result, str):
        result = _decoded(result)
    if not isinstance(result, dict):
        return "failed" if error else "success"
    failure = result.get("error") or {}
    if isinstance(failure, dict) and failure.get("code") == "cancelled_by_user":
        return "cancelled"
    if isinstance(failure, dict) and failure.get("code") == "permission_denied":
        return "refused"
    result_data = result.get("data")
    if (
        name in {"bash", "code_mode", "execute_code"}
        and result.get("ok") is True
        and isinstance(result_data, dict)
        and result_data.get("status") == "stopped"
    ):
        return "cancelled"
    if (
        name in {"code_mode", "execute_code"}
        and isinstance(result_data, dict)
        and result_data.get("status") in {"failed", "timed_out"}
    ):
        return "failed"
    if (
        error
        or failure
        or result.get("ok") is False
        or result.get("success") is False
        or result.get("status") in ("error", "failed")
    ):
        return "failed"
    if (
        isinstance(display, dict)
        and isinstance(display.get("details"), list)
        and any(
            record.get("type") == "notice" and record.get("level") == "error"
            for record in display["details"]
            if isinstance(record, dict)
        )
    ):
        return "partial"
    return "success"


def _source_text(source: Any, arguments: Any, result: Any) -> str:
    if not isinstance(source, dict) or not isinstance(source.get("path"), list):
        return ""
    origin = source.get("from")
    value = _decoded(arguments if origin == "arguments" else result if origin == "result" else None)
    for key in source["path"]:
        if not isinstance(key, str) or not isinstance(value, dict):
            return ""
        value = value.get(key)
    return value if isinstance(value, str) and value.strip() else ""


def _decoded(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _detail_text(text: str, *, tail: bool) -> tuple[str, bool]:
    if len(text) <= DETAIL_TEXT_LENGTH:
        return text, False
    if tail:
        return _TRUNCATED + text[-(DETAIL_TEXT_LENGTH - 1) :], True
    return text[: DETAIL_TEXT_LENGTH - 1] + _TRUNCATED, True

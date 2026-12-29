"""Present the search query, matches and coverage notices in Tool display."""

from __future__ import annotations

from typing import Any

from core.tools.tools import (
    JsonObject,
    ToolDisplayPart,
    display_notice,
    display_results,
    display_text,
)


def _display_search_parts(arguments: JsonObject) -> tuple[ToolDisplayPart, ...]:
    """Show the query the call searched for as the row's value."""
    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        return ()
    return (ToolDisplayPart(query, truncate="never", tooltip="none"),)


_HIT_KINDS = {"user": "User", "assistant": "Assistant"}
_CONTENT_KINDS = {
    "conversation_excerpt": "Conversation",
    "compaction_summary": "Summary",
    "assistant_interim": "Assistant (interim)",
}


def _session_search_details(arguments: JsonObject, result: JsonObject | None) -> list[JsonObject]:
    """Show the user the query and each match with its conversation, time and excerpt."""
    blocks = [display_text("query", source="arguments", path=("query",))]
    data = result.get("data") if isinstance(result, dict) and result.get("ok") is True else None
    if isinstance(data, dict) and "items" in data:
        blocks.extend(_search_display_results(data))
    return blocks


def _search_display_results(data: JsonObject) -> list[JsonObject]:
    blocks: list[JsonObject] = []
    raw_items = data.get("items")
    items = (
        [item for item in raw_items if isinstance(item, dict)]
        if isinstance(raw_items, list)
        else []
    )
    if not items:
        blocks.append(display_notice("info", "No saved conversation matched the search."))
    else:
        titles = {
            descriptor.get("session_id"): descriptor.get("title")
            for descriptor in data.get("sessions") or []
            if isinstance(descriptor, dict)
        }
        blocks.append(display_results([_match_display(item, titles) for item in items]))
    if data.get("has_more") is True:
        blocks.append(display_notice("info", "Additional search candidates are not shown."))
    if data.get("degraded") is True:
        blocks.append(
            display_notice("warning", "The search ran in a reduced mode; matches may be missing.")
        )
    return blocks


def _match_display(item: JsonObject, titles: dict[Any, Any]) -> dict[str, str | None]:
    title = titles.get(item.get("session_id"))
    kind = _CONTENT_KINDS.get(str(item.get("content_kind"))) or _HIT_KINDS.get(
        str(item.get("role"))
    )
    if item.get("include_subagents") is True:
        kind = f"{kind} · Sub-Agent" if kind else "Sub-Agent"
    if item.get("match_kind") == "semantic_candidate":
        kind = f"{kind} · Semantic candidate" if kind else "Semantic candidate"
    excerpt = item.get("excerpt")
    text = None
    if isinstance(excerpt, dict) and isinstance(excerpt.get("text"), str):
        text = excerpt["text"].strip()
        if text and excerpt.get("leading_truncated") is True:
            text = f"…{text}"
        if text and excerpt.get("trailing_truncated") is True:
            text = f"{text}…"
    timestamp = item.get("timestamp")
    return {
        "title": title if isinstance(title, str) and title.strip() else "Untitled conversation",
        "meta": kind,
        "time": timestamp if isinstance(timestamp, str) else None,
        "text": text,
    }

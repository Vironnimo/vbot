"""Project Tool events into live and historical rows, including nested calls."""

import copy
from typing import Any

from core.runs._timeline_rows import JsonObject, TimelineRows
from core.runs._timeline_tools import (
    HistoryToolRows,
    LiveToolRows,
    bounded_preview,
    merged_secrets_used,
    presented_display,
    tool_result_status,
)

_PROXY_TOOL = "call_tool"


class ToolRows:
    def __init__(self, rows: TimelineRows, *, history: bool) -> None:
        self._rows = rows
        # The complete arguments and result of each Tool row, which the row
        # itself only previews; read through `raw_tool_call`.
        self.raw_calls: dict[str, JsonObject] = {}
        # A script's calls stay ordinary Tool rows, grouped under the call
        # that dispatched them. History can supply them before their parent
        # Assistant declaration; unfinished parents disambiguate reused ids.
        self._programmatic_parents: dict[str, str] = {}
        self._pending_programmatic: dict[str, list[str]] = {}
        self._parent_tools: dict[str, JsonObject] = {}
        self._history_tools = HistoryToolRows() if history else None
        self.live_tools = None if history else LiveToolRows()

    def ordered_children(self, children: list[JsonObject]) -> list[JsonObject]:
        """Keep linked calls together without changing event lookup order."""
        if not self._programmatic_parents:
            return list(children)
        by_parent: dict[str, list[JsonObject]] = {}
        present = {child["id"] for child in children}
        pending: list[JsonObject] = []
        for child in children:
            parent = self._programmatic_parents.get(child["id"])
            if parent is not None and parent in present:
                by_parent.setdefault(parent, []).append(child)
            else:
                pending.append(child)

        # Visit each call's children before its next sibling. Only the direct
        # target replaces a proxy, even when that target makes calls of its own.
        pending.reverse()
        ordered: list[JsonObject] = []
        while pending:
            child = pending.pop()
            calls = by_parent.get(child["id"], ())
            if calls and child.get("name") == _PROXY_TOOL:
                pending.extend({**call, "proxied": True} for call in reversed(calls))
            else:
                ordered.append(child)
                pending.extend(reversed(calls))
        return ordered

    def declare(self, message: JsonObject, event: JsonObject, *, preview: bool) -> None:
        for index, call in enumerate(message.get("tool_calls") or []):
            self.apply(
                {
                    **event,
                    "type": "tool_call_started",
                    "payload": {
                        "assistant_message_id": message.get("id"),
                        "tool_call": {"index": index, **call},
                        **{
                            key: message[key]
                            for key in ("programmatic", "parent_tool_call_id")
                            if key in message
                        },
                    },
                },
                preview=preview,
            )

    def apply(
        self, event: JsonObject, *, preview: bool = True, track_stream: bool = False
    ) -> tuple[JsonObject, str] | None:
        kind = event["type"]
        payload = event.get("payload") or {}
        call = payload.get("tool_call") or {}
        message = payload.get("message") or {}
        programmatic = payload.get("programmatic", message.get("programmatic", False))
        parent_call_id = payload.get("parent_tool_call_id", message.get("parent_tool_call_id"))
        call_id = call.get("id") or payload.get("tool_call_id") or payload.get("id")
        assistant_id = payload.get("assistant_message_id")
        key = f"id-{call_id}" if call_id else f"index-{call.get('index', 0)}"
        occurrence = None
        if self._history_tools is not None:
            occurrence = self._history_tools.find(key, assistant_id)
            child = occurrence.row if occurrence is not None else None
        else:
            assert self.live_tools is not None
            child = self.live_tools.find(
                key,
                f"id-{payload.get('previous_tool_call_id')}",
                assistant_id,
                unfinished=kind == "tool_call_delta",
            )
        if (
            kind == "tool_call_delta"
            and "display" in payload
            and (child is None or child["started"] or child["finished"])
        ):
            # A preview display only restyles a row still being written. One
            # that arrives after the call started, or after its stream attempt
            # was dropped, must not bring back a row.
            return None
        streamed_field = (
            self._streamed_tool_field(child, kind, key, call_id, payload) if track_stream else None
        )
        if child is None:
            child = {
                # Programmatic ids are generated per call, unlike Provider
                # ids. They must not consume the normal Tool ordinal: their
                # durable declaration can precede the parent's declaration.
                "id": (
                    f"{self._rows.run['id']}-programmatic-tool-{call_id}"
                    if programmatic and call_id
                    else self._rows.new_id("tool_call")
                ),
                "identityKey": key,
                "type": "tool_call",
                "key": key,
                "timestamp": event.get("timestamp"),
                "status": "running",
                "name": "",
                "display": None,
                "partialArgumentsText": None,
                "previewArguments": None,
                "arguments": None,
                "result": None,
                "rawTruncated": False,
                "started": False,
                "startedAt": None,
                "finished": False,
                "finishedAt": None,
                "timing": None,
                "durationMs": None,
                "output": "",
            }
            self._rows.run["items"].append(child)
        if self._history_tools is not None:
            self._history_tools.record(child, occurrence, key, assistant_id)
        else:
            assert self.live_tools is not None
            self.live_tools.record(child, key)
        child["toolCallId"] = call_id or child.get("toolCallId")
        self._rows.dirty.add(child["id"])
        child["key"] = key
        child["identityKey"] = key
        if assistant_id:
            child["assistantMessageId"] = assistant_id
        if programmatic:
            child["programmatic"] = True
            if parent_call_id:
                child["parentToolCallId"] = parent_call_id
                self._link_programmatic(child, str(parent_call_id))
        # A programmatic call (e.g. code_mode through call_tool) can itself be a parent.
        if call_id:
            self._parent_tools[str(call_id)] = child
            for child_id in self._pending_programmatic.pop(str(call_id), ()):
                self._programmatic_parents[child_id] = child["id"]
        if kind == "tool_call_delta":
            self._rows.argument_parts.setdefault(child["id"], []).append(
                payload.get("arguments_delta", "")
            )
            child.update(
                streaming=True,
                status="preparing",
                name=child["name"] + payload.get("name_delta", ""),
            )
            # Chat sends the completed top-level fields, and the Tool's display
            # of them, each time a field completes (`chat/timeline.md`).
            if isinstance(payload.get("preview_arguments"), dict):
                child["previewArguments"] = copy.deepcopy(payload["preview_arguments"])
            if isinstance(payload.get("display"), dict):
                child["display"] = presented_display(payload["display"], None, None)
            return (child, streamed_field) if streamed_field is not None else None
        raw = self.raw_calls.setdefault(child["id"], {"arguments": None, "result": None})
        if call:
            child["name"] = call.get("name") or child["name"]
            raw["name"] = child["name"]
            child["index"] = call.get("index", child.get("index"))
            if "arguments" in call:
                raw["arguments"] = copy.deepcopy(call["arguments"])
        if kind == "tool_call_started":
            self._rows.argument_parts.pop(child["id"], None)
            child.update(streaming=False, partialArgumentsText=None, previewArguments=None)
            # A final Assistant boundary may arrive after a Tool completed.
            # Never overwrite its richer dispatch/result presentation.
            if not child["started"] or "display" in payload:
                child.update(started=True, startedAt=event.get("timestamp"))
            if "display" in payload:
                raw["display"] = merged_secrets_used(raw.get("display"), payload["display"])
            if not child["finished"]:
                child["status"] = "running"
        elif kind == "tool_call_result":
            message = payload.get("message") or {}
            raw["result"] = copy.deepcopy(payload.get("result", message.get("content")))
            child.update(
                streaming=False, finished=True, finishedAt=event.get("timestamp"), output=""
            )
            if preview:
                raw["display"] = merged_secrets_used(
                    raw.get("display"),
                    payload.get("display", message.get("tool_display", raw.get("display"))),
                )
                child["timing"] = copy.deepcopy(payload.get("timing") or message.get("timing"))
                child["durationMs"] = (child["timing"] or {}).get("duration_ms")
                child["status"] = tool_result_status(
                    raw["result"], child["name"], raw["display"], payload.get("error")
                )
        elif kind == "tool_call_output" and not child["finished"]:
            child["output"] = payload.get("output", "")
        elif kind == "subagent_session_started":
            child["subAgentSession"] = copy.deepcopy(payload.get("data") or {})
        elif kind == "speech_playback":
            child["speechPlayback"] = payload.get("url")
        if preview and (kind in {"tool_call_started", "tool_call_result"} or call):
            self._present_tool(child, raw)
        return (child, streamed_field) if streamed_field is not None else None

    def _streamed_tool_field(
        self, child: JsonObject | None, kind: str, key: str, call_id: Any, payload: JsonObject
    ) -> str | None:
        """A narrow update is safe only while every other row fact stays the same."""
        if (
            child is None
            or not isinstance(call_id, str)
            or not call_id
            or child.get("toolCallId") != call_id
            or child["key"] != key
            or child["finished"]
            or child.get("programmatic")
            or call_id in self._pending_programmatic
        ):
            return None
        if (
            kind == "tool_call_delta"
            and payload.keys() - {"preview_arguments"} == {"tool_call_id", "arguments_delta"}
            and isinstance(payload["arguments_delta"], str)
            and child.get("streaming")
            and child["status"] == "preparing"
        ):
            return "partialArgumentsText"
        if (
            kind == "tool_call_output"
            and payload.keys() == {"tool_call_id", "command_id", "output"}
            and isinstance(payload["output"], str)
        ):
            return "output"
        return None

    def _link_programmatic(self, child: JsonObject, parent_call_id: str) -> None:
        if child["id"] in self._programmatic_parents:
            return
        parent = self._parent_tools.get(parent_call_id)
        if parent is not None and not parent.get("finished"):
            self._programmatic_parents[child["id"]] = parent["id"]
        else:
            pending = self._pending_programmatic.setdefault(parent_call_id, [])
            if child["id"] not in pending:
                pending.append(child["id"])

    def _present_tool(self, child: JsonObject, raw: JsonObject) -> None:
        """Rebuild what the row shows of its call from the complete values."""
        display = raw.get("display")
        has_summary = isinstance(display, dict) and bool(
            display.get("summary") or display.get("primary")
        )
        arguments, arguments_cut = bounded_preview(raw["arguments"])
        result, result_cut = bounded_preview(
            raw["result"],
            tool_result=True,
            compact_plain_text=has_summary and child["status"] == "success",
        )
        child.update(
            arguments=arguments,
            result=result,
            rawTruncated=arguments_cut or result_cut,
            display=presented_display(display, raw["arguments"], raw["result"]),
        )

    def drop_drafts(self) -> None:
        self._rows.run["items"] = [
            item
            for item in self._rows.run["items"]
            if item["type"] != "tool_call" or not item.get("streaming")
        ]
        self.forget_dropped_calls()

    def forget_dropped_calls(self) -> None:
        if self.live_tools is not None:
            self.live_tools = LiveToolRows()
            for child in self._rows.run["items"]:
                if child["type"] == "tool_call":
                    self.live_tools.record(child, child["key"])
        retained = {item["id"] for item in self._rows.run["items"]}
        self.raw_calls = {key: value for key, value in self.raw_calls.items() if key in retained}
        self._parent_tools = {
            key: value for key, value in self._parent_tools.items() if value["id"] in retained
        }

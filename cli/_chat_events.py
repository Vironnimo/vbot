"""Receive Run events and fold them into a live transcript, Tool calls and Usage."""

from __future__ import annotations

import json
import queue
import sys
import threading
from collections.abc import Generator, Iterator
from contextlib import suppress
from time import monotonic
from typing import Any, TextIO

from cli._chat_submission import JsonObject, _object_or_none, _text
from cli._progress import Status, status_line
from cli.formatting import inline_text
from core.runs import (
    ASSISTANT_OUTPUT_DELTA_EVENT,
    ASSISTANT_OUTPUT_EVENT,
    COMPACTION_STARTED_EVENT,
    ERROR_MESSAGE_PERSISTED_EVENT,
    MODEL_FALLBACK_ACTIVATED_EVENT,
    MODEL_STEP_USAGE_EVENT,
    PROVIDER_REQUEST_STATUS_EVENT,
    SILENT_ANSWER,
    STREAM_ATTEMPT_RESTARTED_EVENT,
    TERMINAL_EVENT_TYPES,
    TOOL_CALL_RESULT_EVENT,
    TOOL_CALL_STARTED_EVENT,
    is_silent_answer,
)

# Token fields a Model step reports; the Run's Usage is their sum over its steps.
_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)
_PREVIEW_CHARACTERS = 500
_PROGRESS_CHARACTERS = 200
# The caller waits for streamed events in short polls so Ctrl-C lands promptly.
_POLL_SECONDS = 0.2
_EVENT_HANDOFF_LIMIT = 128


class _WaitExpiredError(Exception):
    """The caller's local wait expired after the server identified the Run."""


def _in_background(
    events: Iterator[JsonObject], deadline: float | None = None
) -> Generator[JsonObject]:
    """Iterate ``events`` on a worker thread while this thread waits in short polls.

    A blocking socket read does not see Ctrl-C on Windows until data arrives;
    the polling thread does. What the worker raises is raised here.
    """
    handoff: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=_EVENT_HANDOFF_LIMIT)

    def pump() -> None:
        try:
            for item in events:
                handoff.put(("item", item))
            handoff.put(("end", None))
        except queue.ShutDown:
            return
        except BaseException as error:  # noqa: BLE001 - re-raised by the consumer
            with suppress(queue.ShutDown):
                handoff.put(("error", error))
        finally:
            close = getattr(events, "close", None)
            if callable(close):
                close()

    threading.Thread(target=pump, name="vbot-chat-events", daemon=True).start()
    try:
        while True:
            try:
                timeout = _POLL_SECONDS
                if deadline is not None:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise _WaitExpiredError
                    timeout = min(timeout, remaining)
                kind, value = handoff.get(timeout=timeout)
            except queue.Empty:
                continue
            if kind == "item":
                yield value
            elif kind == "end":
                return
            else:
                raise value
    finally:
        handoff.shutdown(immediate=True)


class _RunTimeline:
    """Fold one Run's events into its outcome, printing text and progress as they arrive."""

    def __init__(self, *, stream_text: bool, show_progress: bool) -> None:
        self.stream_text = stream_text
        self.show_progress = show_progress
        self.last_sequence = 0
        self.events_truncated = False
        self.answer_missing = False
        self.terminal: JsonObject | None = None
        self.status: str | None = None
        self.message = ""
        self.tool_calls: dict[tuple[str | None, str | int], JsonObject] = {}
        self.usage: dict[str, int] = {}
        self.error_text: str | None = None
        self._answer_model: str | None = None
        self.request_model: str | None = None
        # Compare only the current attempt's visible deltas with its confirmed text.
        self._step_deltas: list[str] = []
        self._step_gap = False
        self._pending_text = ""
        self._line_open = False

    @property
    def finished(self) -> bool:
        return self.terminal is not None

    @property
    def model(self) -> str | None:
        return self._answer_model or self.request_model

    def observed(self) -> JsonObject:
        """Run facts observed so far, even if waiting ends before a terminal event."""
        return {
            "tool_calls": list(self.tool_calls.values()),
            "usage": self.usage or None,
            **({"events_truncated": True} if self.events_truncated else {}),
        }

    def apply(self, event: JsonObject) -> bool:
        """Apply one event once; return whether the Run has ended."""
        sequence = event.get("sequence")
        if isinstance(sequence, int) and not isinstance(sequence, bool):
            if sequence <= self.last_sequence:
                return self.finished
            if sequence > self.last_sequence + 1:
                self.events_truncated = True
                self.answer_missing = True
                self._step_gap = True
            self.last_sequence = sequence
        kind = event.get("type")
        payload = event.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        if kind == ASSISTANT_OUTPUT_DELTA_EVENT:
            text = payload.get("content_delta")
            if isinstance(text, str) and text and self.stream_text:
                if not self._step_deltas:
                    self._pending_text += text
                    if SILENT_ANSWER.startswith(self._pending_text.strip()):
                        return self.finished
                    text, self._pending_text = self._pending_text, ""
                self._step_deltas.append(text)
                self._write(text)
        elif kind == ASSISTANT_OUTPUT_EVENT:
            self.apply_answer(payload.get("message"))
        elif kind == STREAM_ATTEMPT_RESTARTED_EVENT:
            if self._step_deltas:
                self._progress(
                    "warning", "The Model restarted its response; the partial text above is void"
                )
            self._reset_step()
        elif kind == TOOL_CALL_STARTED_EVENT:
            self._tool_call_started(payload)
        elif kind == TOOL_CALL_RESULT_EVENT:
            self._tool_call_result(payload)
        elif kind == PROVIDER_REQUEST_STATUS_EVENT:
            self._request_status(payload)
        elif kind == MODEL_FALLBACK_ACTIVATED_EVENT:
            to_model = payload.get("to_model")
            if isinstance(to_model, str) and to_model:
                self.request_model = to_model
            self._progress(
                "warning",
                f"Model {payload.get('from_model')} unavailable; continuing with {to_model}",
            )
        elif kind == MODEL_STEP_USAGE_EVENT:
            usage = payload.get("usage")
            if isinstance(usage, dict):
                for name in _USAGE_FIELDS:
                    value = usage.get(name)
                    if isinstance(value, int) and not isinstance(value, bool):
                        self.usage[name] = self.usage.get(name, 0) + value
        elif kind == ERROR_MESSAGE_PERSISTED_EVENT:
            message = payload.get("message")
            text = _message_text(message.get("content")) if isinstance(message, dict) else ""
            self.error_text = text or self.error_text
        elif kind == COMPACTION_STARTED_EVENT:
            self._progress("info", "Compacting the Session context")
        elif kind in TERMINAL_EVENT_TYPES:
            totals = payload.get("run_usage")
            if isinstance(totals, dict):
                self.usage.update(
                    {
                        name: value
                        for name in _USAGE_FIELDS
                        if isinstance(value := totals.get(name), int)
                        and not isinstance(value, bool)
                    }
                )
            self.terminal = payload
            status = payload.get("status")
            self.status = status if isinstance(status, str) else str(kind).removeprefix("run_")
            self.finish_text()
        return self.finished

    def finish_text(self) -> None:
        """Preserve an unfinished ordinary prefix when following this Run ends."""
        if self._pending_text and not is_silent_answer(self._pending_text):
            self._write(self._pending_text)
        self._pending_text = ""
        self.end_text_line()

    def end_text_line(self) -> None:
        """Finish a partly written line of streamed text."""
        if self._line_open:
            self._write("\n")

    def apply_answer(self, message: Any, *, final: bool = False) -> None:
        if isinstance(message, dict):
            model = message.get("model")
            if isinstance(model, str) and model:
                self._answer_model = model
            text = _message_text(message.get("content"))
            if is_silent_answer(text) or (final and not text):
                self.answer_missing = False
                self.message = ""
            elif text:
                self.answer_missing = False
                repeated = final and text == self.message
                self.message = text
                if self.stream_text and not self._step_deltas and not repeated:
                    self._write(text)
                elif self._step_gap and self._step_deltas and "".join(self._step_deltas) != text:
                    self.end_text_line()
                    self._write("Confirmed answer after missing Run events:\n")
                    self._write(text)
        self._reset_step()
        self.end_text_line()

    def _reset_step(self) -> None:
        self._step_deltas.clear()
        self._step_gap = False
        self._pending_text = ""

    def _tool_call_started(self, payload: JsonObject) -> None:
        entry = self._tool_entry(payload)
        summary = _argument_summary(entry["arguments"], payload.get("display"))
        name = entry["name"]
        self._progress("info", f"Tool {name}: {summary}" if summary else f"Tool {name}")

    def _tool_call_result(self, payload: JsonObject) -> None:
        entry = self._tool_entry(payload)
        result = payload.get("result")
        result = result if isinstance(result, dict) else {}
        if result.get("ok") is True:
            entry["is_error"] = False
            entry["error"] = None
            entry["result_preview"] = _preview(result.get("data"))
            return
        error = result.get("error")
        if not isinstance(error, dict):
            error = {"code": payload.get("error_code"), "message": "no error details"}
        entry["is_error"] = True
        entry["error"] = error
        self._progress(
            "warning", f"Tool {entry['name']} failed: {error.get('code')}: {error.get('message')}"
        )

    def _tool_entry(self, payload: JsonObject) -> JsonObject:
        call = payload.get("tool_call")
        call = call if isinstance(call, dict) else {}
        call_id = call.get("id")
        # A Provider may reuse an id in a later Model step of the same Run.
        key = (_text(payload.get("assistant_message_id")), _text(call_id) or len(self.tool_calls))
        name = call.get("name")
        return self.tool_calls.setdefault(
            key,
            {
                "id": call_id if isinstance(call_id, str) else None,
                "name": name if isinstance(name, str) else "?",
                "arguments": _object_or_none(call.get("arguments")) or {},
                "is_error": False,
                "error": None,
                "result_preview": None,
            },
        )

    def _request_status(self, payload: JsonObject) -> None:
        model = payload.get("model")
        if isinstance(model, str) and model:
            self.request_model = model
        if payload.get("state") != "retrying":
            return
        details = []
        error_kind = payload.get("error_kind")
        if isinstance(error_kind, str) and error_kind:
            details.append(error_kind)
        attempt, limit = payload.get("attempt"), payload.get("max_attempts")
        if isinstance(attempt, int) and isinstance(limit, int):
            details.append(f"attempt {attempt}/{limit}")
        delay = payload.get("delay_seconds")
        if isinstance(delay, (int, float)) and not isinstance(delay, bool):
            details.append(f"in {delay:g}s")
        suffix = f" ({', '.join(details)})" if details else ""
        current = self.request_model or self._answer_model or "the Model"
        self._progress("warning", f"Model request of {current} retrying{suffix}")

    def _write(self, text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()
        self._line_open = not text.endswith("\n")

    def _progress(self, status: Status, message: str) -> None:
        if not self.show_progress:
            return
        self.end_text_line()
        print(
            status_line(status, _one_line(message, _PROGRESS_CHARACTERS), stream=sys.stderr),
            file=sys.stderr,
            flush=True,
        )


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )
    return ""


def _argument_summary(arguments: JsonObject, display: Any) -> str:
    """The Tool's own display summary, else its visible arguments as compact JSON."""
    display = display if isinstance(display, dict) else {}
    summary = display.get("summary")
    if isinstance(summary, str) and summary.strip():
        return summary.strip()
    hidden = display.get("hidden_argument_keys")
    hidden_keys = set(hidden) if isinstance(hidden, list) else set()
    visible = {key: value for key, value in arguments.items() if key not in hidden_keys}
    return (_preview(visible) or "") if visible else ""


def _preview(value: Any) -> str | None:
    if value is None:
        return None
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return _shorten(text, _PREVIEW_CHARACTERS)


def _one_line(text: str, limit: int) -> str:
    return _shorten(inline_text(" ".join(text.split())), limit)


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _is_terminal(stream: TextIO | None) -> bool:
    isatty = getattr(stream, "isatty", None)
    return bool(callable(isatty) and isatty())

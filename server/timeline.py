"""Shared conversation snapshots and batched semantic Run streams.

Snapshots replace the named Run. Updates are ordered, keyed edits against that
snapshot; a reconnect always starts with a new snapshot, so a slow reader needs
neither an unbounded event queue nor client-side History reconciliation.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from collections.abc import AsyncGenerator, Sequence
from time import monotonic
from typing import Any, cast, override

from core.chat.messages import ChatMessage
from core.chat.timeline import history_timeline
from core.compaction import compaction_summary_text
from core.runs import Run, RunStatus, RunTimeline
from core.sessions import SessionAddress, SessionMessagePage
from core.utils.workers import finish_despite_cancel
from server._http_dependencies import StreamingResponse
from server.rpc.payloads import (
    RUN_PROJECTION_WORKERS,
    file_url_candidates,
    history_records,
    project_window_files,
    remove_opaque_provider_metadata,
    remove_opaque_provider_metadata_async,
    verified_file_urls,
)

JsonObject = dict[str, Any]
TIMELINE_VERSION = 1
TIMELINE_BATCH_INTERVAL_SECONDS = 0.05
_LOGGER = logging.getLogger("vbot.server.timeline")


def window_timeline_items(items: list[JsonObject], limit: int) -> list[JsonObject]:
    """Bound each Run's initial delivery without changing its semantic identity."""
    if not limit:
        return items
    result = []
    for item in items:
        if item.get("type") != "assistant_run":
            result.append(item)
            continue
        children = item.get("items", [])
        start = max(0, len(children) - limit)
        visible = [
            {**child, "position": index} for index, child in enumerate(children[start:], start)
        ]
        if start:
            visible.insert(0, history_gap(item, children[start]["id"], start))
        result.append({**item, "items": visible, "window_start": start})
    return result


def history_gap(run: JsonObject, before: str, remaining: int) -> JsonObject:
    return {
        "id": f"{run['id']}-history-gap",
        "type": "history_gap",
        "run_id": run.get("run_id", run.get("runId")),
        "before": before,
        "remaining": remaining,
        "position": -1,
    }


def window_timeline_update(
    previous: JsonObject, current: JsonObject, known_children: set[str]
) -> JsonObject:
    """Sparse updates also work when a client has not loaded earlier children.

    Previously undelivered children are self-contained. Delivered text keeps
    using suffix edits; positions replace an ever-growing full order array.
    """
    patch = timeline_update(previous, current)
    changed = {child["id"] for child in patch.get("children", [])}
    updates = patch.pop("child_updates", [])
    changed.update(child["id"] for child in updates if child["id"] not in known_children)
    if delivered_updates := [child for child in updates if child["id"] in known_children]:
        patch["child_updates"] = delivered_updates
    if patch.pop("order", None) is not None or changed:
        run = next(item for item in current["items"] if item["type"] == "assistant_run")
        old_run = next(item for item in previous["items"] if item["type"] == "assistant_run")
        old = old_run["items"]
        positions = {}
        children = []
        for index, child in enumerate(run["items"]):
            if child["id"] in changed:
                children.append({**child, "position": index})
            elif index >= len(old) or old[index]["id"] != child["id"]:
                positions[child["id"]] = index
        if positions:
            patch["positions"] = positions
        if children:
            patch["children"] = children
    patch["windowed"] = True
    known_children.difference_update(patch.get("remove_children", []))
    known_children.update(changed)
    return patch


class TimelineStreamingResponse(StreamingResponse):  # type: ignore[misc]
    """Close the projection stream also when the socket fails during a yield."""

    def __init__(self, content: AsyncGenerator[str], **kwargs: Any) -> None:
        super().__init__(content, **kwargs)
        self._timeline_stream = content

    @override
    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await finish_despite_cancel(self._timeline_stream.aclose())


def _with_tool_call_counts(items: list[JsonObject], counts: dict[str, int]) -> list[JsonObject]:
    return [
        {**item, "toolCallCount": counts[item["run_id"]]}
        if item["type"] == "assistant_run" and item["run_id"] in counts
        else item
        for item in items
    ]


def capture_run_timeline(run: Run, projection: RunTimeline | None = None) -> JsonObject | None:
    """Freeze the live projection and lifecycle facts before any asynchronous I/O."""
    projection = projection or run.timeline
    if projection is None:
        return None
    terminal = run.status != RunStatus.RUNNING
    if terminal:
        # An attached reader can still hold the last good projection when
        # applying the terminal event failed. Settle its visible children too.
        projection.finish_history(run.status.value)
    return {
        "run_id": run.id,
        "sequence": run.last_sequence if terminal else projection.sequence,
        "items": _with_tool_call_counts(
            projection.snapshot(), {run.id: run.top_level_tool_call_count}
        ),
        "state": _run_state(run, projection),
        "terminal": terminal,
    }


def _run_state(run: Run, projection: RunTimeline) -> JsonObject:
    # The reducer replaces state fields on change and owns the nested values.
    # Control replacements have their own sequence. Text deltas do not make
    # an unchanged set of actions newer.
    controls_sequence = (
        run.last_sequence
        if run.cancel_requested or run.status != RunStatus.RUNNING
        else projection.state.get("controls_sequence", 0)
    )
    return {
        **projection.state,
        **({"model_reference": run.model_reference} if run.model_reference else {}),
        "status": projection.run["status"],
        "controls": run.controls(),
        "controls_sequence": controls_sequence,
        "iteration_count": projection.run["iterationCount"],
        "started_at": projection.run["startTimestamp"],
    }


def _with_stored_message(item: JsonObject, stored_messages: dict[str, JsonObject]) -> JsonObject:
    """Match the Run-local occurrence before using the public Message id."""
    stored = stored_messages.get(item["id"])
    if stored is None:
        return item
    message = item.get("message") or {}
    if stored["id"] != message.get("id") or stored["role"] != message.get("role"):
        return item
    return {**item, "message": {**message, **stored}}


def project_timeline_history(
    history_response: JsonObject,
    active_run_snapshot: JsonObject | None = None,
    child_limit: int | None = None,
    *,
    fork_point: int = 0,
    context_messages: Sequence[ChatMessage] = (),
    file_delivery: Any | None = None,
) -> JsonObject:
    """Add complete semantic elements to an already public History response."""
    response = {**history_response, "timeline_version": TIMELINE_VERSION}
    last_usage = next(
        (
            message["usage"]
            for message in reversed(history_response.get("messages") or [])
            if message.get("role") == "assistant" and isinstance(message.get("usage"), dict)
        ),
        None,
    )
    # The newest page can consist entirely of User or Tool records. Its Context
    # tail still contains the last measured Assistant, even across Compaction.
    if last_usage is None and not history_response.get("incremental"):
        last_usage = next(
            (
                remove_opaque_provider_metadata(message.usage)
                for message in reversed(context_messages)
                if message.role == "assistant" and message.usage is not None
            ),
            None,
        )
    if last_usage is not None or not history_response.get("incremental"):
        response["last_usage"] = last_usage
    items = history_timeline(
        history_response.get("messages") or [],
        fork_point=fork_point,
        run_statuses={
            row["run_id"]: row["status"]
            for row in history_response.get("runs", [])
            if row.get("status")
        },
    )
    items = _with_tool_call_counts(
        items,
        {
            row["run_id"]: row["tool_call_count"]
            for row in history_response.get("runs", [])
            if "tool_call_count" in row
        },
    )
    if child_limit:
        items = window_timeline_items(items, child_limit)
    if active_run_snapshot is not None:
        active_state = remove_opaque_provider_metadata(
            active_run_snapshot.get("state", {}), file_delivery=file_delivery
        )
        for field in ("output_speed", "output_latency", "run_usage"):
            if field in active_state:
                response[field] = active_state[field]
        if "usage" in active_state:
            response["last_usage"] = active_state["usage"]
        run_id = active_run_snapshot["run_id"]
        positions = [index for index, item in enumerate(items) if item.get("run_id") == run_id]
        position = positions[0] if positions else len(items)
        stored_messages = {
            row["id"]: row["message"]
            for index in positions
            for row in (items[index], *items[index].get("items", ()))
            if row["type"] in {"message", "user_message"}
        }
        captured = active_run_snapshot["items"]
        if child_limit:
            captured = window_timeline_items(captured, child_limit)
        live_items = []
        for item in remove_opaque_provider_metadata(captured, file_delivery=file_delivery):
            if item["type"] == "assistant_run" and stored_messages:
                item = {
                    **item,
                    "items": [
                        _with_stored_message(child, stored_messages) for child in item["items"]
                    ],
                }
            live_items.append(_with_stored_message(item, stored_messages))
        items = [item for item in items if item.get("run_id") != run_id]
        items[position:position] = live_items
        response["timeline_sequence"] = active_run_snapshot["sequence"]
    compact = child_limit is not None
    if child_limit and file_delivery is not None:
        items = project_window_files(items, file_delivery)
    response["items"] = _synchronize_public_text(items, compact=compact)
    response["replace_run_ids"] = list(
        dict.fromkeys(
            [row["run_id"] for row in history_response.get("runs", [])]
            + [item["run_id"] for item in items if item.get("run_id")]
        )
    )
    # An explicit limit selects semantic rows with only the User records
    # needed for edits. Zero selects that shape without cutting the children.
    if compact:
        response["messages"] = [
            message
            for message in history_response.get("messages", [])
            if message.get("role") == "user"
        ]
    if child_limit:
        response["windowed"] = True
    return response


async def timeline_snapshot(state: Any, run: Run, *, child_limit: int = 0) -> JsonObject:
    """Read exactly one Run, including unretained live output or durable completion."""
    snapshot = await _timeline_snapshot(state, run, child_limit=child_limit)
    return await _public_frame(state, snapshot, include_file_urls=False)


async def _timeline_snapshot(state: Any, run: Run, *, child_limit: int) -> JsonObject:
    snapshot = capture_run_timeline(run)
    if snapshot is not None:
        if child_limit:
            snapshot["items"] = window_timeline_items(snapshot["items"], child_limit)
    else:
        address = SessionAddress(run.project_id, run.agent_id, run.session_id)
        session = await state.runtime.chat_sessions.get_async(address)
        page = await session.load_run_page_async(run.id, child_limit=child_limit)

        def project() -> tuple[list[JsonObject], JsonObject]:
            from core.chat import output_measurements

            output: JsonObject = {}
            for message in reversed(page.messages):
                if message.role == "assistant" and not message.programmatic:
                    measurement = output_measurements(
                        message.usage, model=message.model, message_id=message.id
                    )
                    for field, sample in measurement.items():
                        output.setdefault(field, sample)
                    if "output_speed" in output and "output_latency" in output:
                        break
            items = _run_history_items(
                page,
                run.id,
                state.file_delivery,
                defer_files=bool(child_limit),
                status=run.status.value,
            )
            if child_limit:
                items = window_timeline_items(items, child_limit)
                if state.file_delivery is not None:
                    items = project_window_files(items, state.file_delivery)
            return items, output

        items, output = await RUN_PROJECTION_WORKERS.for_owner(run.id).run(project)
        if not any(item["type"] == "assistant_run" for item in items):
            fallback = RunTimeline(run.id, timestamp=run.created_at)
            for event in run.events:
                if event.type in {
                    "run_completed",
                    "run_failed",
                    "run_cancelled",
                    "run_interrupted",
                }:
                    try:
                        fallback.apply(event.to_dict())
                    except Exception:
                        _LOGGER.exception(
                            "Could not project retained terminal event for Run %s", run.id
                        )
            fallback.finish_history(run.status.value)
            items.extend(window_timeline_items(fallback.snapshot(), child_limit))
        snapshot = {
            "run_id": run.id,
            "sequence": run.last_sequence,
            "items": _with_tool_call_counts(items, {run.id: run.top_level_tool_call_count}),
            "state": {
                **copy.deepcopy(run.terminal_payload_extras),
                **output,
                "status": run.status.value,
                "controls": run.controls(),
                "controls_sequence": run.last_sequence,
                "iteration_count": run.iteration_count,
                "started_at": run.created_at,
            },
            "terminal": run.status.value != "running",
        }
    snapshot["timeline_version"] = TIMELINE_VERSION
    snapshot["history_generation"] = run.expected_session_generation_id
    if child_limit:
        snapshot["windowed"] = True
    return snapshot


def _run_history_items(
    page: SessionMessagePage,
    run_id: str,
    file_delivery: Any,
    *,
    defer_files: bool,
    status: str | None = None,
) -> list[JsonObject]:
    return history_timeline(
        history_records(page, file_delivery=file_delivery, defer_files=defer_files),
        run_statuses={run_id: status} if status is not None else None,
        fork_point=page.fork_point,
    )


async def timeline_children(
    state: Any,
    address: SessionAddress,
    run_id: str,
    before: str,
    limit: int,
    generation: str,
    *,
    include_file_urls: bool = False,
) -> JsonObject:
    """Read an earlier child page of exactly one addressed Run, including live work.

    ``include_file_urls`` lists the page's verified file links for a host that
    grants them per page, such as an Extension page.
    """
    session = await state.runtime.chat_sessions.get_async(address)
    if session.generation_id != generation:
        raise ValueError("The Session changed; reload its history.")
    active = state.chat_runs.active_run(
        agent_id=address.agent_id, session_id=address.session_id, project_id=address.project_id
    )
    if active is not None and active.id == run_id:
        captured = capture_run_timeline(active)
        assert captured is not None
        page = _child_page(captured["items"], before, limit)
    else:
        history = await session.load_run_page_async(run_id, child_limit=limit, before_child=before)

        def project() -> list[JsonObject]:
            delivery = state.file_delivery
            items = _run_history_items(history, run_id, delivery, defer_files=True)
            page = _child_page(items, before, limit)
            return project_window_files(page, delivery) if delivery is not None else page

        page = await RUN_PROJECTION_WORKERS.for_owner(run_id).run(project)
    return await _public_frame(
        state,
        {
            "run_id": run_id,
            "history_generation": generation,
            "items": page,
            "before": before,
            "has_more": bool(page and page[0]["type"] == "history_gap"),
        },
        include_file_urls=include_file_urls,
    )


def _child_page(items: list[JsonObject], before: str, limit: int) -> list[JsonObject]:
    run = next((item for item in items if item.get("type") == "assistant_run"), None)
    children = [] if run is None else run.get("items", [])
    end = next((index for index, child in enumerate(children) if child["id"] == before), None)
    if run is None or end is None:
        raise ValueError("The history position is unavailable; reload the conversation.")
    start = max(0, end - limit)
    page = [{**child, "position": index} for index, child in enumerate(children[start:end], start)]
    if start:
        page.insert(0, history_gap(run, children[start]["id"], start))
    return page


async def timeline_tool_call(
    state: Any,
    address: SessionAddress,
    run_id: str,
    tool_id: str,
    generation: str,
    *,
    include_file_urls: bool = False,
) -> JsonObject:
    """Read the complete arguments and result of one Tool row of an addressed Run.

    Timeline rows carry only previews of them; a client reads the raw call when
    the user opens it. ``include_file_urls`` lists its verified file links for a
    host that grants them per read, such as an Extension page.
    """
    session = await state.runtime.chat_sessions.get_async(address)
    if session.generation_id != generation:
        raise ValueError("The Session changed; reload its history.")
    active = state.chat_runs.active_run(
        agent_id=address.agent_id, session_id=address.session_id, project_id=address.project_id
    )
    raw = None
    if active is not None and active.id == run_id and active.timeline is not None:
        raw = active.timeline.raw_tool_call(tool_id)
    if raw is None:
        raw = await session.load_run_tool_call_async(run_id, tool_id)
        if raw is not None:
            raw = await remove_opaque_provider_metadata_async(
                raw, run_id=run_id, file_delivery=state.file_delivery
            )
    if raw is None:
        raise ValueError("The Tool call is unavailable; reload the conversation.")
    if raw.pop("name", None) == "bash" and isinstance(raw["arguments"], dict):
        from core.tools.shell import shell_display_values

        command, _ = await RUN_PROJECTION_WORKERS.for_owner(run_id).run(
            shell_display_values, raw["arguments"]
        )
        if command is not None:
            raw["shell_command"] = command
    return await _public_frame(
        state,
        {"run_id": run_id, "tool_id": tool_id, "history_generation": generation, **raw},
        include_file_urls=include_file_urls,
    )


def _unchanged_prefix(previous: list[JsonObject], current: list[JsonObject]) -> int:
    """Snapshots share settled rows. Index only the tail on edits and appends."""
    if len(previous) > len(current):
        return 0
    start = len(previous)
    for index, child in enumerate(previous):
        if child is not current[index]:
            if child["id"] != current[index]["id"]:
                return 0  # Structural changes need the full keyed diff.
            start = min(start, index)
    return start


def timeline_update(previous: JsonObject, current: JsonObject) -> JsonObject:
    """Return only changed elements/fields; growing text travels as a suffix."""
    old_items = {item["id"]: item for item in previous["items"]}
    new_items = {item["id"]: item for item in current["items"]}
    old_run: JsonObject = next(
        (item for item in old_items.values() if item["type"] == "assistant_run"), {}
    )
    run = next(item for item in new_items.values() if item["type"] == "assistant_run")
    old_rows = old_run.get("items", [])
    rows = run["items"]
    start = _unchanged_prefix(old_rows, rows)
    old_children = {item["id"]: item for item in old_rows[start:]}
    new_children = {item["id"]: item for item in rows[start:]}
    patch: JsonObject = {
        "run_id": current["run_id"],
        "sequence": current["sequence"],
        "base_sequence": previous["sequence"],
        "run": {
            "id": run["id"],
            **{
                key: value
                for key, value in run.items()
                if key not in {"items", "reasoning", "outputs", "tools"}
                and old_run.get(key) != value
            },
        },
    }
    upsert = [
        item
        for key, item in new_items.items()
        if item["type"] != "assistant_run" and old_items.get(key) != item
    ]
    if upsert:
        patch["upsert"] = upsert
    if removed := old_items.keys() - new_items.keys():
        patch["remove"] = list(removed)
    if removed_children := old_children.keys() - new_children.keys():
        patch["remove_children"] = list(removed_children)
    if current["terminal"]:
        patch["terminal"] = True
    if current["terminal"] or current["state"] != previous["state"]:
        patch["state"] = current["state"]
    children, child_updates = [], []
    for child_id, child in new_children.items():
        old = old_children.get(child_id)
        if old is None:
            children.append(child)
            continue
        if old == child:
            continue
        append, changed = {}, {}
        for key, value in child.items():
            if old.get(key) == value:
                continue
            if (
                key in {"content", "partialArgumentsText", "name"}
                and isinstance(value, str)
                and isinstance(old.get(key), str)
                and value.startswith(old[key])
            ):
                append[key] = value[len(old[key]) :]
            else:
                changed[key] = value
        if append or changed:
            update: JsonObject = {"id": child_id, "type": child["type"]}
            if append:
                update["append"] = append
            if changed:
                update["set"] = changed
            child_updates.append(update)
    if children:
        patch["children"] = children
    if child_updates:
        patch["child_updates"] = child_updates
    if list(old_children) != list(new_children):
        patch["order"] = [child["id"] for child in rows]
    if list(old_items) != list(new_items):
        patch["item_order"] = list(new_items)
    return patch


async def _public_frame(
    state: Any,
    data: JsonObject,
    *,
    include_file_urls: bool,
    file_actor: str | None = None,
    file_expires_at: int | None = None,
    text_only: bool = False,
) -> JsonObject:
    # Text-only edits have no nested records or private metadata. File
    # capability verification and recipient binding still apply to their text.
    result = data
    if not text_only:
        result = cast(
            JsonObject,
            await remove_opaque_provider_metadata_async(
                data, run_id=data["run_id"], file_delivery=state.file_delivery
            ),
        ).copy()
        for field in ("items", "children"):
            if field in result:
                result[field] = _synchronize_public_text(result[field])
        if "child_updates" in result:
            result["child_updates"] = _synchronize_public_text(
                result["child_updates"], partial=True
            )
    if include_file_urls:
        candidates = file_url_candidates(result)
        result["file_urls"] = (
            await RUN_PROJECTION_WORKERS.for_owner(data["run_id"]).run(
                verified_file_urls, candidates, state.file_delivery
            )
            if candidates
            else []
        )
    return (
        cast(
            JsonObject,
            state.file_delivery.bind_payload(result, file_actor, expires_at=file_expires_at),
        )
        if state.file_delivery is not None
        else result
    )


_ROW_DEFAULTS: dict[str, JsonObject] = {
    "assistant_run": {
        "endTimestamp": None,
        "timing": None,
        "durationMs": None,
        "providerHeartbeat": None,
        "providerRequestStatus": None,
    },
    "assistant_output": {
        "durationMs": None,
        "durationEstimateMs": None,
        "streaming": False,
        "interrupted": False,
    },
    "reasoning": {"durationEstimateMs": None, "streaming": False, "interrupted": False},
    "tool_call": {
        "partialArgumentsText": None,
        "previewArguments": None,
        "output": "",
    },
}
_MISSING = object()
_FILE_FIELDS = frozenset({"file_links", "copy_content", "file_markup"})


def _synchronize_public_text(
    items: list[JsonObject], *, partial: bool = False, compact: bool = True
) -> list[JsonObject]:
    """Project signed answers and unframed Compaction summaries onto displayed rows."""
    result = items
    for index, item in enumerate(items):
        updated = item
        if item.get("type") == "assistant_run":
            children = _synchronize_public_text(item["items"], compact=compact)
            if not compact:
                updated = {**item, "items": children, "events": []}
            elif children is not item["items"]:
                updated = {**item, "items": children}
        elif item.get("type") == "compaction_separator":
            target = item.get("set", item)
            message = target.get("message")
            if message and isinstance(content := message.get("content"), str):
                message = {**message, "content": compaction_summary_text(content)}
                target = {**target, "message": message}
                updated = {**item, "set": target} if partial else target
        elif item.get("type") == "assistant_output":
            target = item.get("set", item)
            messages = target.get("messages") or []
            latest = messages[-1] if messages else {}
            text = latest.get("content")
            # The non-windowed History fold already moved public Markdown to
            # the row. Its file metadata must follow it even in compact mode.
            if (
                "content" not in latest
                and latest
                and (not compact or not _FILE_FIELDS.isdisjoint(latest))
            ):
                text = target.get("content")
            if isinstance(text, str):
                fields = {key: latest[key] for key in _FILE_FIELDS if key in latest}
                if compact:
                    messages = [
                        {
                            key: value
                            for key, value in message.items()
                            if key != "content" and key not in _FILE_FIELDS
                        }
                        for message in messages
                    ]
                elif "content" not in messages[-1]:
                    messages = [*messages[:-1], {**messages[-1], "content": text}]
                target = {**target, "content": text, "messages": messages, **fields}
                if partial:
                    updated = {**item, "set": target}
                    if appendix := {
                        k: v for k, v in item.get("append", {}).items() if k != "content"
                    }:
                        updated["append"] = appendix
                    else:
                        updated.pop("append", None)
                else:
                    updated = target
        if compact and not partial and (defaults := _ROW_DEFAULTS.get(item.get("type", ""))):
            pruned = updated
            for key, default in defaults.items():
                if updated.get(key, _MISSING) == default:
                    if pruned is updated:
                        pruned = updated.copy()
                    del pruned[key]
            updated = pruned
        if updated is not item:
            if result is items:
                result = items.copy()
            result[index] = updated
    return result


def _frame(kind: str, data: JsonObject) -> str:
    encoded = json.dumps(data, separators=(",", ":"))
    return f"id: {data['sequence']}\nevent: {kind}\ndata: {encoded}\n\n"


async def _wait_for_batch(run: Run, remaining: float) -> None:
    try:
        async with asyncio.timeout(remaining):
            await run.wait_settled()
    except TimeoutError:
        pass


class _StreamSnapshot:
    """The reader's last full diff base plus narrow edits already sent since it."""

    def __init__(self, snapshot: JsonObject, known: set[str] | None) -> None:
        self.snapshot = snapshot
        self.sequence = snapshot["sequence"]
        self.run = next(row for row in snapshot["items"] if row["type"] == "assistant_run")
        self.known = known
        self.updated_child: JsonObject | None = None
        self.append_field: str | None = None
        self.sent: list[str] = []
        self.set_fields: JsonObject = {}

    def update(self, run: Run, projection: RunTimeline) -> tuple[JsonObject, bool] | None:
        if (
            run.status != RunStatus.RUNNING
            or run.cancel_requested
            or self.run.get("toolCallCount") != run.top_level_tool_call_count
            or self.snapshot["state"].get("model_reference") != run.model_reference
        ):
            return None
        preview = None
        reasoning_duration = None
        if delta := projection.appended_text_since(self.sequence):
            child_id, kind, value, reasoning_duration = delta
            field = "content"
        elif tool_change := projection.streamed_tool_since(self.sequence):
            child_id, field, value, preview = tool_change
            kind = "tool_call"
        else:
            return None
        child = self.updated_child
        if child is None:
            if self.known is not None and child_id not in self.known:
                return None
            child = next((item for item in self.run["items"] if item["id"] == child_id), None)
            if child is None:
                return None
        if child["id"] != child_id:
            return None
        if field == "content" and self.updated_child is None:
            # A visible whitespace-only answer can still become a hidden [SILENT].
            if not child.get("streaming") or not child["content"].strip():
                return None
        elif field == "partialArgumentsText" and not isinstance(child.get(field), str):
            return None
        self.updated_child = child
        base = self.sequence
        self.sequence = projection.sequence

        update: JsonObject = {"id": child_id, "type": kind}
        text_only = True
        fields: JsonObject = {}
        if field == "output":
            if self.set_fields.get(field, child.get(field)) != value:
                fields[field] = value
        else:
            if value:
                self.append_field = field
                self.sent.append(value)
                update["append"] = {field: value}
            if (
                kind == "reasoning"
                and self.set_fields.get("durationEstimateMs", child.get("durationEstimateMs"))
                != reasoning_duration
            ):
                fields["durationEstimateMs"] = reasoning_duration
            if field == "partialArgumentsText" and (
                self.set_fields.get("previewArguments", child.get("previewArguments")) != preview
            ):
                fields["previewArguments"] = preview
                text_only = False
        if fields:
            update["set"] = fields
            self.set_fields.update(fields)
        patch: JsonObject = {
            "run_id": run.id,
            "sequence": self.sequence,
            "base_sequence": base,
            "run": {"id": self.run["id"]},
            **({"child_updates": [update]} if "append" in update or fields else {}),
            **({"windowed": True} if self.known is not None else {}),
        }
        return patch, text_only

    def diff_base(self) -> JsonObject:
        child = self.updated_child
        if child is None:
            return self.snapshot
        # Only a structural change needs the complete text the client holds.
        updated = {**child, **self.set_fields}
        if self.append_field is not None:
            updated[self.append_field] = "".join([child[self.append_field], *self.sent])
        row = {
            **self.run,
            "items": [updated if item is child else item for item in self.run["items"]],
        }
        return {
            **self.snapshot,
            "sequence": self.sequence,
            "items": [row if item is self.run else item for item in self.snapshot["items"]],
        }


async def sse_timeline(
    state: Any,
    run: Run,
    *,
    shutdown_event: asyncio.Event | None = None,
    heartbeat_interval_seconds: float = 10.0,
    include_file_urls: bool = False,
    batch_interval_seconds: float = TIMELINE_BATCH_INTERVAL_SECONDS,
    child_limit: int = 0,
    file_actor: str | None = None,
    file_expires_at: int | None = None,
) -> AsyncGenerator[str]:
    """Stream one authoritative snapshot, then bounded-rate semantic patches.

    There is deliberately no replay cursor: every connection starts from truth,
    independently of raw Run-event retention. An attached stream holds the
    projection through completion even after Run releases its reference.
    """
    if shutdown_event is not None and shutdown_event.is_set():
        return
    projection = run.timeline
    previous = capture_run_timeline(run, projection)
    if previous is None:
        initial = await _timeline_snapshot(state, run, child_limit=child_limit)
        if shutdown_event is not None and shutdown_event.is_set():
            return
    else:
        previous.update(
            timeline_version=TIMELINE_VERSION, history_generation=run.expected_session_generation_id
        )
        initial = previous
        if child_limit:
            initial = {
                **previous,
                "items": window_timeline_items(previous["items"], child_limit),
                "windowed": True,
            }
    initial = await _public_frame(
        state,
        initial,
        include_file_urls=include_file_urls,
        file_actor=file_actor,
        file_expires_at=file_expires_at,
    )
    if shutdown_event is not None and shutdown_event.is_set():
        return
    frame = _frame("timeline_snapshot", initial)
    next_frame_at = monotonic() + batch_interval_seconds
    yield frame
    del frame
    if initial["terminal"] or projection is None or previous is None:
        return
    known_children = None
    if child_limit:
        known_children = {
            child["id"]
            for item in initial["items"]
            if item["type"] == "assistant_run"
            for child in item["items"]
            if child["type"] != "history_gap"
        }
    cursor = _StreamSnapshot(previous, known_children)
    del previous, initial
    changed_task: asyncio.Task[None] | None = None
    shutdown_task = (
        asyncio.create_task(shutdown_event.wait(), name=f"timeline-shutdown:{run.id}")
        if shutdown_event is not None
        else None
    )
    try:
        while True:
            changed_task = asyncio.create_task(
                run.wait_timeline_change(cursor.sequence), name=f"timeline-next:{run.id}"
            )
            waiting: set[asyncio.Task[Any]] = {changed_task}
            if shutdown_task is not None:
                waiting.add(shutdown_task)
            while True:
                done, _ = await asyncio.wait(
                    waiting, timeout=heartbeat_interval_seconds, return_when=asyncio.FIRST_COMPLETED
                )
                if shutdown_task in done:
                    return
                if changed_task in done:
                    changed_task.result()
                    changed_task = None
                    break
                yield "event: heartbeat\ndata: {}\n\n"
            remaining = next_frame_at - monotonic()
            if remaining > 0 and run.status == RunStatus.RUNNING:
                await _wait_for_batch(run, remaining)
            if shutdown_event is not None and shutdown_event.is_set():
                return
            narrow_update = cursor.update(run, projection)
            if narrow_update is None:
                current = capture_run_timeline(run, projection)
                assert current is not None
                # The base may contain a complete reconstructed answer. Release
                # it once the patch is built, before waiting for further events.
                patch = (
                    window_timeline_update(cursor.diff_base(), current, known_children)
                    if known_children is not None
                    else timeline_update(cursor.diff_base(), current)
                )
                cursor = _StreamSnapshot(current, known_children)
                text_only = False
            else:
                patch, text_only = narrow_update
            public = await _public_frame(
                state,
                patch,
                include_file_urls=include_file_urls,
                file_actor=file_actor,
                file_expires_at=file_expires_at,
                text_only=text_only,
            )
            if shutdown_event is not None and shutdown_event.is_set():
                return
            frame = _frame("timeline_update", public)
            terminal = patch.get("terminal")
            del patch, public, narrow_update
            next_frame_at = monotonic() + batch_interval_seconds
            yield frame
            del frame
            if terminal:
                return
    finally:
        tasks = [task for task in (changed_task, shutdown_task) if task is not None]
        for task in tasks:
            task.cancel()
        await finish_despite_cancel(asyncio.gather(*tasks, return_exceptions=True))

"""Server-push stream delivery, reconnect snapshots and window presence."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast, override

import psutil  # type: ignore[import-untyped]

from core.performance import count
from core.runs import (
    ASSISTANT_OUTPUT_DELTA_EVENT,
    REASONING_DELTA_EVENT,
    RUN_AGENT_ACTIVITY_FIELD,
    TOOL_CALL_DELTA_EVENT,
    TOOL_CALL_OUTPUT_EVENT,
    Run,
    RunEvent,
    RunStatus,
)
from core.utils.timestamps import format_canonical_timestamp
from core.utils.workers import finish_despite_cancel
from server._app_lifecycle import _app_chat_runs
from server._http_dependencies import Request, StreamingResponse, WebSocket
from server.clients import ClientEntry, ClientRegistry
from server.events import (
    RESOURCE_KIND_CLIENTS,
    ServerEventBus,
    ServerEventFrame,
    encode_socket_json,
)
from server.file_delivery import FileDelivery
from server.rpc.event_bridge import (
    publish_resource_changed,
    session_activity_payload,
    session_activity_service,
)
from server.rpc.payloads import (
    RUN_PROJECTION_WORKERS,
    file_url_candidates,
    remove_opaque_provider_metadata_async,
    verified_file_urls,
)

if TYPE_CHECKING:
    from core.sessions import SessionAddress

JsonObject = dict[str, Any]


class ServerReplayGapError(Exception):
    """The shared socket's first retained event no longer follows its cursor."""


async def _shared_socket_frames(
    event_bus: ServerEventBus, hello: JsonObject, *, after_sequence: int
) -> AsyncGenerator[object]:
    """Send the hello, then reject a missing replay head before partial replay."""
    yield hello
    del hello
    async with aclosing(
        event_bus.subscribe_frames(
            after_sequence=after_sequence, idle_interval_seconds=WS_HEARTBEAT_INTERVAL_SECONDS
        )
    ) as stream:
        # Binding a previously loopless bus can finish a concurrent publish.
        if _server_replay_gap(event_bus, after_sequence):
            raise ServerReplayGapError
        async for event in stream:
            yield _WS_IDLE if event is None else event


SSE_HEARTBEAT_INTERVAL_SECONDS = 10.0
_SSE_BUFFERED_BURST = 32

# Run events sent over SSE, all streams together; heartbeats are not counted.
SSE_EVENTS_METRIC = "events.sse"
_TEXT_DELTA_FIELDS = {
    ASSISTANT_OUTPUT_DELTA_EVENT: "content_delta",
    REASONING_DELTA_EVENT: "reasoning_delta",
}
_STREAM_CHUNK_TYPES = {*_TEXT_DELTA_FIELDS, TOOL_CALL_DELTA_EVENT, TOOL_CALL_OUTPUT_EVENT}

WS_HEARTBEAT_INTERVAL_SECONDS = 25.0
_WS_IDLE = object()
_WS_BUFFERED_BURST = 32

REPLAY_STATUS_FRESH = "fresh"

REPLAY_STATUS_RESUMED = "resumed"

REPLAY_STATUS_GAP = "gap"

REPLAY_STATUS_EPOCH_CHANGED = "epoch_changed"


class _RunStreamingResponse(StreamingResponse):  # type: ignore[misc]
    """Close the Run subscription and its pending waits when a socket send fails."""

    def __init__(self, content: AsyncGenerator[str], **kwargs: Any) -> None:
        super().__init__(content, **kwargs)
        self._run_stream = content

    @override
    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await finish_despite_cancel(self._run_stream.aclose())


async def _websocket_heartbeat_frames(stream: Any) -> AsyncGenerator[Any]:
    """Keep an arbitrary stream's blocking read alive across heartbeats."""
    stream_iter = stream.__aiter__()
    event_task: asyncio.Task[Any] | None = None
    try:
        while True:
            if event_task is None:
                event_task = asyncio.create_task(
                    stream_iter.__anext__(), name="websocket-stream-next", eager_start=True
                )
            if event_task.done():
                await asyncio.sleep(0)
            else:
                await asyncio.wait((event_task,), timeout=WS_HEARTBEAT_INTERVAL_SECONDS)
            if not event_task.done():
                yield _WS_IDLE
                continue
            completed_event_task, event_task = event_task, None
            try:
                event = completed_event_task.result()
            except StopAsyncIteration:
                return
            yield event
    finally:
        if event_task is not None:
            event_task.cancel()
            await finish_despite_cancel(asyncio.gather(event_task, return_exceptions=True))


async def _stream_websocket_events(
    websocket: WebSocket,
    stream: Any,
    *,
    on_binary: Callable[[bytes], None] | None = None,
    on_text: Callable[[str], None] | None = None,
    file_delivery: FileDelivery | None = None,
    file_actor: str | None = None,
    shared: bool = False,
) -> bool:
    """Push *stream* items to the socket: ``bytes`` as binary frames, others as JSON.

    Inbound binary frames go to *on_binary* and text frames to *on_text* when
    given; every other inbound frame is ignored. Returns ``True`` when *stream*
    ended and ``False`` when the client disconnected first. Receiving stays
    independent of sending, so a slow download cannot hold up microphone
    audio, playback reports, or the disconnect that ends a blocked send.
    The shared bus already supplies idle notifications and can reuse its
    unbound event encodings across connections.
    """

    async def receive() -> None:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return
            data = message.get("bytes")
            if on_binary is not None and isinstance(data, bytes):
                on_binary(data)
            text = message.get("text")
            if on_text is not None and isinstance(text, str):
                on_text(text)

    def encode_event(event: JsonObject | ServerEventFrame) -> str:
        if isinstance(event, ServerEventFrame):
            if (
                not event.possible_capability
                or file_delivery is None
                or file_actor in (None, "open")
            ):
                return event.text
            payload = event.decode()
            bound = file_delivery.bind_payload(payload, file_actor)
            return event.text if bound is payload else encode_socket_json(bound)
        if shared and file_delivery is not None:
            # The connection's hello can contain large snapshots. Check its
            # encoding before walking the entire object for capabilities.
            text = encode_socket_json(event)
            bound = file_delivery.bind_payload(event, file_actor, encoded=text)
            return text if bound is event else encode_socket_json(bound)
        if file_delivery is not None:
            event = file_delivery.bind_payload(event, file_actor)
        return encode_socket_json(event)

    async def send() -> None:
        frames = stream if shared else _websocket_heartbeat_frames(stream)
        buffered = 0
        async with aclosing(frames):
            async for event in frames:
                if shared and buffered >= _WS_BUFFERED_BURST:
                    await asyncio.sleep(0)
                    buffered = 0
                if event is _WS_IDLE:
                    buffered = 0
                    event = {"type": "heartbeat", "timestamp": datetime.now(UTC).isoformat()}
                else:
                    buffered += 1
                if isinstance(event, bytes):
                    await websocket.send_bytes(event)
                else:
                    await websocket.send_text(encode_event(event))
                # An idle connection may otherwise retain its entire hello snapshot.
                del event

    receiver = asyncio.create_task(receive(), name="websocket-receive")
    sender = asyncio.create_task(send(), name="websocket-send")
    try:
        done, _pending = await asyncio.wait({receiver, sender}, return_when=asyncio.FIRST_COMPLETED)
        if receiver in done:
            receiver.result()
            return False
        sender.result()
        return True
    finally:
        receiver.cancel()
        sender.cancel()
        # ASGI shutdown can cancel again while cleanup is already settling.
        # Neither pump nor an outstanding stream read may outlive this call.
        await finish_despite_cancel(asyncio.gather(receiver, sender, return_exceptions=True))


async def _close_log_stream(stream: Any) -> None:
    try:
        await asyncio.wait_for(stream.aclose(), timeout=1)
    except TimeoutError:
        return


def _parse_after_sequence(raw: str | None) -> int:
    """Parse the after_sequence query param, clamping to int ≥ 0 with 0 on failure."""
    if raw is None:
        return 0
    # int() accepts Python literals such as "5_0". A malformed wire cursor
    # must never skip retained events by being interpreted as a later sequence.
    raw = raw.strip()
    if not raw.isascii() or not raw.isdecimal():
        return 0
    try:
        return int(raw)
    except ValueError:  # Exceeds the interpreter's digit limit.
        return 0


def _parse_query_string(raw: str | None) -> str:
    """Return the query string value as-is, or empty when absent/blank."""
    if raw is None:
        return ""
    return raw.strip()


def _register_ws_client(websocket: WebSocket) -> ClientEntry:
    """Register the connecting window in the presence roster.

    Reads the client-minted connection id and accessor type from the query
    params and the browser/OS from the ``User-Agent`` header, then publishes a
    ``clients`` reload-on-change signal so other windows refresh the roster.
    Returns the registry entry (the unregister handle).
    """
    registry: ClientRegistry = websocket.app.state.client_registry
    entry = registry.register(
        connection_id=_parse_query_string(websocket.query_params.get("connection_id")),
        accessor=_parse_query_string(websocket.query_params.get("accessor")),
        user_agent=websocket.headers.get("user-agent", ""),
    )
    publish_resource_changed(websocket.app.state, RESOURCE_KIND_CLIENTS)
    return entry


def _unregister_ws_client(state: Any, entry: ClientEntry) -> None:
    """Remove a previously registered window and signal the roster change."""
    state.client_registry.unregister(entry.id)
    publish_resource_changed(state, RESOURCE_KIND_CLIENTS)


def _bus_epoch(event_bus: ServerEventBus) -> str:
    """Return the event bus generation epoch."""
    return event_bus.epoch


def _bus_last_sequence(event_bus: ServerEventBus) -> int:
    """Return the bus's last issued sequence number."""
    return event_bus.last_sequence


def _connection_replay_status(
    event_bus: ServerEventBus,
    *,
    client_epoch: str,
    client_after_sequence: int,
    last_sequence: int,
) -> str:
    """Classify whether a reconnect cursor can be replayed without a gap."""
    server_epoch = _bus_epoch(event_bus)
    if client_epoch and client_epoch != server_epoch:
        return REPLAY_STATUS_EPOCH_CHANGED
    if not client_epoch or client_after_sequence <= 0:
        return REPLAY_STATUS_FRESH
    if client_after_sequence > last_sequence:
        return REPLAY_STATUS_GAP

    if client_after_sequence == last_sequence:
        return REPLAY_STATUS_RESUMED
    if _server_replay_gap(event_bus, client_after_sequence):
        return REPLAY_STATUS_GAP
    return REPLAY_STATUS_RESUMED


def _server_replay_gap(event_bus: ServerEventBus, after_sequence: int) -> bool:
    if event_bus.last_sequence <= after_sequence:
        return False
    oldest = event_bus.oldest_sequence
    return oldest is None or after_sequence < oldest - 1


def _server_identity(runtime: Any) -> JsonObject:
    """Name the running server for the connection_ready hello: version and start time.

    ``started_at`` is when this server process started (canonical UTC), so a client
    that connects later can tell how long the server has been running.
    """
    try:
        version = str(runtime.config.get("VBOT_VERSION") or runtime.build.version)
    except Exception:
        version = ""
    try:
        started = datetime.fromtimestamp(psutil.Process().create_time(), tz=UTC)
    except OSError, psutil.Error, OverflowError, ValueError:
        # Clients can connect without uptime. The tray needs a verified time for recovery.
        return {"version": version, "started_at": ""}
    return {"version": version, "started_at": format_canonical_timestamp(started)}


def _active_runs_snapshot(state: Any) -> list[JsonObject]:
    """Build the active-runs list for the connection_ready hello frame.

    The snapshot is connection-specific: the client treats an empty
    ``active_runs`` list as authoritative for that scope.
    """
    snapshot: list[JsonObject] = []
    for run in _app_chat_runs(state).active_runs():
        if run.status != RunStatus.RUNNING:
            continue
        item: JsonObject = {
            "run_id": run.id,
            "agent_id": run.agent_id,
            # Bare ``agent_id`` plus project so a reconnecting client can
            # rebuild the address-keyed session and re-attach the run.
            "project_id": run.project_id,
            "session_id": run.session_id,
            "run_kind": run.run_kind.value,
            "status": RunStatus.RUNNING.value,
            "started_at": run.created_at,
            "iteration_count": run.iteration_count,
            "controls": run.controls(),
            "controls_sequence": run.last_sequence,
            "sse_url": f"/api/runs/{run.id}/events",
        }
        if not getattr(run, "contributes_to_agent_activity", True):
            item[RUN_AGENT_ACTIVITY_FIELD] = False
        source_session_id = getattr(run, "source_session_id", None)
        if source_session_id:
            item["source_session_id"] = source_session_id
        snapshot.append(item)
    return snapshot


def _session_activity_snapshot(state: Any) -> list[JsonObject]:
    """Build the Session activity list for the connection-ready hello frame.

    Every Session that is not idle, in the shape of ``session_activity_changed``
    without ``finished_work``; a Session missing from it is idle.
    """
    activity = session_activity_service(state)
    if activity is None:
        return []
    return [session_activity_payload(address, current) for address, current in activity.snapshot()]


def _queues_snapshot(state: Any) -> list[JsonObject]:
    """Build the public Queue snapshot for the connection-ready hello frame."""
    grouped: dict[SessionAddress, list[JsonObject]] = {}
    for address, item in _app_chat_runs(state).all_queued():
        if item.internal:
            continue
        grouped.setdefault(address, []).append(item.to_dict())

    return [
        {
            "project_id": address.project_id,
            "agent_id": address.agent_id,
            "session_id": address.session_id,
            "items": items,
        }
        for address, items in sorted(
            grouped.items(),
            key=lambda entry: (
                entry[0].project_id or "",
                entry[0].agent_id,
                entry[0].session_id,
            ),
        )
    ]


def _replay_after_sequence(request: Request) -> int:
    if "after_sequence" in request.query_params:
        return _parse_after_sequence(request.query_params.get("after_sequence"))
    return _parse_after_sequence(request.headers.get("last-event-id"))


async def _public_run_event(
    event: RunEvent, file_delivery: FileDelivery | None, *, compact_deltas: bool = False
) -> JsonObject:
    # Keep one frame per event. A Run follower that knows the address can
    # request the text and cursor without repeated routing metadata.
    field = _TEXT_DELTA_FIELDS.get(event.type)
    if field is not None and isinstance(event.payload.get(field), str):
        fields = (
            event.payload.keys() - {"duration_ms"}
            if event.type == REASONING_DELTA_EVENT and type(event.payload.get("duration_ms")) is int
            else event.payload.keys()
        )
        if len(fields) == 1:
            if compact_deltas:
                return {"sequence": event.sequence, "type": event.type, "payload": event.payload}
            return event.to_dict()
        if (
            event.type == REASONING_DELTA_EVENT
            and fields == {field, "summary_index", "summary_text"}
            and type(event.payload["summary_index"]) is int
            and isinstance(event.payload["summary_text"], str)
        ):
            return event.to_dict()
    data = event.to_dict()
    # Only known, string-only shapes skip recursive private metadata filtering.
    if (
        event.type == TOOL_CALL_DELTA_EVENT
        and "tool_call_id" in event.payload
        and event.payload.keys()
        <= {"tool_call_id", "previous_tool_call_id", "name_delta", "arguments_delta"}
        and all(isinstance(value, str) for value in event.payload.values())
    ):
        return data
    if (
        event.type == TOOL_CALL_OUTPUT_EVENT
        and event.payload.keys() == {"tool_call_id", "command_id", "output"}
        and all(isinstance(value, str) for value in event.payload.values())
    ):
        return data
    return cast(
        JsonObject,
        await remove_opaque_provider_metadata_async(
            data, run_id=event.run_id, file_delivery=file_delivery
        ),
    )


async def _sse_run_events(
    run: Run,
    *,
    after_sequence: int = 0,
    shutdown_event: asyncio.Event | None = None,
    heartbeat_interval_seconds: float = SSE_HEARTBEAT_INTERVAL_SECONDS,
    file_delivery: FileDelivery | None = None,
    include_file_urls: bool = False,
    file_actor: str | None = None,
    file_expires_at: int | None = None,
    compact_deltas: bool = False,
) -> AsyncGenerator[str]:
    if shutdown_event is not None and shutdown_event.is_set():
        return
    async with aclosing(
        run.subscribe_with_heartbeats(
            after_sequence=after_sequence,
            idle_interval_seconds=heartbeat_interval_seconds,
            stop_event=shutdown_event,
        )
    ) as events:
        buffered = 0
        async for event in events:
            if buffered >= _SSE_BUFFERED_BURST:
                # A ready burst must give disconnects and other Runs a turn.
                await asyncio.sleep(0)
                buffered = 0
            if shutdown_event is not None and shutdown_event.is_set():
                break
            if event is None:
                # A heartbeat has no sequence and never enters Run history.
                buffered = 0
                yield "event: heartbeat\ndata: {}\n\n"
                continue
            data = await _public_run_event(event, file_delivery, compact_deltas=compact_deltas)
            if shutdown_event is not None and shutdown_event.is_set():
                break
            if include_file_urls:
                # Only a candidate needs filesystem verification off the loop.
                candidates = file_url_candidates(data)
                data["file_urls"] = (
                    await RUN_PROJECTION_WORKERS.for_owner(event.run_id).run(
                        verified_file_urls, candidates, file_delivery
                    )
                    if candidates
                    else []
                )
                if shutdown_event is not None and shutdown_event.is_set():
                    break
            is_chunk = event.type in _STREAM_CHUNK_TYPES
            if file_delivery is not None and not is_chunk:
                # Settled events may carry capabilities in large payloads.
                # Sign before encoding to serialize those payloads only once.
                data = file_delivery.bind_payload(data, file_actor, expires_at=file_expires_at)
            encoded = json.dumps(data, separators=(",", ":"))
            if file_delivery is not None and is_chunk:
                bound = file_delivery.bind_payload(
                    data, file_actor, expires_at=file_expires_at, encoded=encoded
                )
                if bound is not data:
                    encoded = json.dumps(bound, separators=(",", ":"))
            count(SSE_EVENTS_METRIC)
            buffered += 1
            yield f"id: {event.sequence}\nevent: {event.type}\ndata: {encoded}\n\n"

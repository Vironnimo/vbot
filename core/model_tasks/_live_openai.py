"""OpenAI GPT-Live wires: ChatGPT subscription (Codex route) and public API.

Both dialects create a WebRTC call over HTTP and join the call's control
WebSocket before the SDP answer is returned, because the control channel does
not replay earlier events. The browser's data channel duplicates control
events; the server never relies on it.

The voice model hands requests on through native delegation. With client
delegation, vBot answers each one (:class:`WireDelegation`). With an
:class:`OpenAIBackend`, OpenAI's hosted backend model answers them
(``delegation: {type: "responses"}``) and calls vBot's function Tools; each
call arrives as a :class:`WireToolCall`, and its output goes back as a
``function_call_output`` item. The hosted backend's event shapes are not
verified live yet; the parser accepts the Responses item and flat forms.

* ``codex`` (Connection mode ``codex_responses``): ``POST
  /codex/realtime/calls`` returns the raw SDP answer and the call id in
  ``Location``; control is ``wss://api.openai.com/v1/live/<call_id>``. The
  delegation event carries the request text.
* ``public`` (API key): ``POST /live/sessions`` returns JSON; control is
  ``<base>/live/sessions/<id>/attach``. Delegations carry no text.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx
from websockets.exceptions import ConnectionClosed, InvalidStatus

from core.model_tasks._live_brief import SELECTED_CHAT_PREFIX
from core.model_tasks._live_wire import (
    MEDIA_WEBRTC,
    JsonObject,
    PlaybackReceipt,
    WireCaption,
    WireClosed,
    WireConnection,
    WireDelegation,
    WireEvent,
    WireProblem,
    WireSendError,
    WireStarted,
    WireToolCall,
    WireUsage,
    websocket_url,
)
from core.providers.errors import ProviderAuthError
from core.providers.openai_subscription_auth import extract_chatgpt_account_id
from core.providers.task_client import (
    NON_IDEMPOTENT_TASK_REQUEST_RETRY_POLICY,
    ProviderTaskClient,
)
from core.usage import discard_inconsistent_token_subsets, request_token_count
from core.utils.tls import shared_ssl_context

DIALECT_CODEX = "codex"
DIALECT_PUBLIC = "public"
CODEX_CONNECTION_MODE = "codex_responses"
_CHATGPT_DEFAULT = "chatgpt-live"

CODEX_CALLS_ENDPOINT = "/codex/realtime/calls?intent=quicksilver&architecture=avas"
CODEX_CONTROL_URL = "wss://api.openai.com/v1/live/{call_id}"
CODEX_LIVE_HEADERS = {"OpenAI-Alpha": "quicksilver=v2", "originator": "vbot"}
PUBLIC_SESSIONS_ENDPOINT = "/live/sessions"

_CREATE_TIMEOUT_SECONDS = 30.0
_CONTROL_OPEN_TIMEOUT_SECONDS = 10.0
_CONTROL_MAX_FRAME_BYTES = 8 * 1024 * 1024
_CONTROL_RECONNECT_SECONDS = 10.0
_CONTROL_RECONNECT_ATTEMPTS = 3
_sleep = asyncio.sleep
# Codex appends accept at most 500 bytes of text; the public API 500 tokens.
_CODEX_APPEND_MAX_BYTES = 500
_PUBLIC_APPEND_MAX_BYTES = 1500
_CALL_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
# The sideband mirrors call audio (~128 KB/s). The event type leads each frame,
# so those frames are dropped before JSON decoding.
_AUDIO_FRAME = re.compile(
    r'\s*\{\s*"type"\s*:\s*"session\.(?:input_audio\.append|output_audio\.delta)"'
)
_CAPTION_ROLES = frozenset({"user", "assistant"})

# Events that can carry a finished function call of the hosted backend model.
_FUNCTION_CALL_EVENTS = frozenset(
    {
        "response.output_item.done",
        "response.function_call_arguments.done",
        "delegation.output_item.done",
        "delegation.function_call",
    }
)
# Events that wrap another event of the hosted backend model.
_WRAPPER_EVENTS = frozenset({"response.event", "delegation.event", "delegation.response.event"})

WebSocketConnector = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class OpenAIBackend:
    """OpenAI's hosted backend model, which answers what the voice model hands on.

    *tools* are vBot's function Tools it can call (``name``, ``description``,
    JSON Schema ``parameters``).
    """

    model: str
    instructions: str
    tools: Sequence[JsonObject]


class ControlJoinError(Exception):
    """The call was created, but its control channel could not be joined."""

    def __init__(self, call_id: str, error_type: str) -> None:
        super().__init__(f"Live control channel join failed ({error_type})")
        self.call_id = call_id
        self.error_type = error_type


def openai_live_dialect(connection_mode: str | None) -> str:
    """Return the GPT-Live dialect for an OpenAI Connection mode."""

    return DIALECT_CODEX if connection_mode == CODEX_CONNECTION_MODE else DIALECT_PUBLIC


async def open_openai_live_wire(
    runtime: Any,
    target_ref: Any,
    *,
    offer_sdp: str,
    instructions: str,
    voice: str | None,
    backend: OpenAIBackend | None = None,
    work_context: str | None = None,
    connect: WebSocketConnector | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> OpenAILiveWire:
    """Create the provider call and join its control channel.

    Without *backend*, vBot answers the voice model's delegations.

    Provider errors from call creation propagate unchanged. A control join
    failure raises :class:`ControlJoinError`; the created call then ends when
    its media disconnects.
    """

    from websockets.asyncio.client import connect as websocket_connect

    client = await _OpenAILiveClient.from_runtime_async(runtime, target_ref)
    call_id, answer_sdp, control_url, headers = await client.create_call(
        offer_sdp=offer_sdp,
        instructions=instructions,
        voice=voice,
        backend=backend,
        work_context=work_context,
        http_client=http_client,
    )
    try:
        socket = await _join_control(connect or websocket_connect, control_url, headers)
    except Exception as exc:
        raise ControlJoinError(call_id, type(exc).__name__) from exc

    async def rejoin() -> Any:
        headers = (
            await client._codex_headers()
            if client.dialect == DIALECT_CODEX
            else await client._public_headers()
        )
        return await _join_control(connect or websocket_connect, control_url, headers)

    return OpenAILiveWire(
        call_id=call_id,
        answer_sdp=answer_sdp,
        socket=socket,
        dialect=client.dialect,
        reconnect=rejoin,
    )


class _OpenAILiveClient(ProviderTaskClient):
    """Creates GPT-Live calls on one resolved OpenAI Connection."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.dialect = openai_live_dialect(getattr(self._connection, "mode", None))
        self._control_headers: dict[str, str] = {}
        self._call_headers = {
            "session-id": str(uuid4()),
            "thread-id": str(uuid4()),
            "x-session-id": str(uuid4()),
        }

    async def create_call(
        self,
        *,
        offer_sdp: str,
        instructions: str,
        voice: str | None,
        backend: OpenAIBackend | None,
        work_context: str | None,
        http_client: httpx.AsyncClient | None,
    ) -> tuple[str, str, str, dict[str, str]]:
        session: JsonObject = {
            "instructions": instructions,
            "delegation": _delegation(backend),
        }
        if work_context is not None:
            # This is already a masked, role-labelled snapshot. Do not turn a
            # historical request into a fresh user turn or a developer message.
            history_key = "initial_items" if self.dialect == DIALECT_CODEX else "input"
            session[history_key] = [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": SELECTED_CHAT_PREFIX + work_context,
                        }
                    ],
                }
            ]
        # ChatGPT selects its own Model and voice when the fields are absent.
        # The selection id and the automatic voice are local catalog choices.
        automatic = self.dialect == DIALECT_CODEX and self._model_id == _CHATGPT_DEFAULT
        if not automatic:
            session["model"] = self._model_id
        if voice and not (automatic and voice == "auto"):
            session["audio"] = {"output": {"voice": voice}}
        if self.dialect == DIALECT_CODEX:
            call_id, answer_sdp = await self.post_and_parse(
                CODEX_CALLS_ENDPOINT,
                timeout=_CREATE_TIMEOUT_SECONDS,
                parse=_parse_codex_call,
                json={"sdp": offer_sdp, "session": session},
                headers=self._codex_headers,
                retry_policy=NON_IDEMPOTENT_TASK_REQUEST_RETRY_POLICY,
                http_client=http_client,
            )
            control_url = CODEX_CONTROL_URL.format(call_id=call_id)
        else:
            # The page's data channel may neither send commands nor see events.
            session["client"] = {
                "data_channel": {"allowed_client_events": [], "allowed_server_events": []}
            }
            call_id, answer_sdp = await self.post_and_parse(
                PUBLIC_SESSIONS_ENDPOINT,
                timeout=_CREATE_TIMEOUT_SECONDS,
                parse=_parse_public_session,
                json={"session": session, "transport": {"type": "webrtc", "sdp": offer_sdp}},
                headers=self._public_headers,
                retry_policy=NON_IDEMPOTENT_TASK_REQUEST_RETRY_POLICY,
                http_client=http_client,
            )
            control_url = websocket_url(self._base_url, f"/live/sessions/{call_id}/attach")
        return call_id, answer_sdp, control_url, dict(self._control_headers)

    async def _codex_headers(self) -> dict[str, str]:
        credential = await self._credential_value()
        account_id = extract_chatgpt_account_id(credential)
        if account_id is None:
            raise ProviderAuthError(
                "OpenAI Subscription OAuth token is missing a ChatGPT account id; please reconnect"
            )
        headers = self._headers_from_credential(credential)
        headers["chatgpt-account-id"] = account_id
        headers.update(CODEX_LIVE_HEADERS)
        headers.update(self._call_headers)
        self._control_headers = dict(headers)
        return headers

    async def _public_headers(self) -> dict[str, str]:
        headers = await self._headers()
        self._control_headers = dict(headers)
        return headers


def _delegation(backend: OpenAIBackend | None) -> JsonObject:
    if backend is None:
        return {"type": "client"}
    return {
        "type": "responses",
        "responses": {
            "model": backend.model,
            "instructions": backend.instructions,
            "tools": [
                {
                    "type": "function",
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
                }
                for tool in backend.tools
            ],
        },
    }


def _parse_codex_call(response: httpx.Response) -> tuple[str, str]:
    answer_sdp = response.text
    if not answer_sdp.lstrip().startswith("v=0"):
        raise ValueError("GPT-Live call creation returned no SDP answer")
    location = response.headers.get("location") or ""
    segments = [segment for segment in location.split("?", 1)[0].split("/") if segment]
    call_id = segments[-1] if segments else ""
    if not _CALL_ID.fullmatch(call_id):
        raise ValueError("GPT-Live call creation returned no call id")
    return call_id, answer_sdp


def _parse_public_session(response: httpx.Response) -> tuple[str, str]:
    data = response.json()
    session = data.get("session") if isinstance(data, dict) else None
    transport = data.get("transport") if isinstance(data, dict) else None
    call_id = session.get("id") if isinstance(session, dict) else None
    answer_sdp = transport.get("sdp") if isinstance(transport, dict) else None
    if not isinstance(call_id, str) or not _CALL_ID.fullmatch(call_id):
        raise ValueError("GPT-Live session creation returned no session id")
    if not isinstance(answer_sdp, str) or not answer_sdp.lstrip().startswith("v=0"):
        raise ValueError("GPT-Live session creation returned no SDP answer")
    return call_id, answer_sdp


async def _join_control(connect: WebSocketConnector, url: str, headers: dict[str, str]) -> Any:
    options: JsonObject = {
        "additional_headers": headers,
        "open_timeout": _CONTROL_OPEN_TIMEOUT_SECONDS,
        "max_size": _CONTROL_MAX_FRAME_BYTES,
    }
    if url.startswith("wss://"):
        options["ssl"] = shared_ssl_context()
    return await connect(url, **options)


class OpenAILiveWire:
    """A joined GPT-Live call in one of the two OpenAI dialects."""

    def __init__(
        self,
        *,
        call_id: str,
        answer_sdp: str,
        socket: Any,
        dialect: str,
        reconnect: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self._call_id = call_id
        self._answer_sdp = answer_sdp
        self._socket = socket
        self._dialect = dialect
        self._reconnect = reconnect
        self._closed = False
        self._closing = False
        self._ready = asyncio.Event()
        self._ready.set()
        self._normalizer: _CodexEvents | _PublicEvents = (
            _CodexEvents() if dialect == DIALECT_CODEX else _PublicEvents()
        )
        # Function calls of the hosted backend model: seen, and still unanswered.
        self._function_calls: set[str] = set()
        self._open_function_calls: set[str] = set()

    @property
    def call_id(self) -> str:
        return self._call_id

    @property
    def media(self) -> JsonObject:
        return {"type": MEDIA_WEBRTC, "sdp": self._answer_sdp}

    @property
    def announces_as_user_input(self) -> bool:
        return False

    async def events(self) -> AsyncIterator[WireEvent]:
        losses_without_events = 0
        while not self._closed:
            try:
                async for frame in self._socket:
                    if not isinstance(frame, str):
                        continue
                    if _AUDIO_FRAME.match(frame):
                        losses_without_events = 0
                        continue
                    try:
                        event = json.loads(frame)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    losses_without_events = 0
                    for normalized in [*self._normalizer.normalize(event), *self._calls(event)]:
                        yield normalized
                        if isinstance(normalized, WireClosed):
                            return
            except ConnectionClosed, OSError:
                pass
            if self._closed or self._closing or self._reconnect is None:
                break
            losses_without_events += 1
            if losses_without_events > _CONTROL_RECONNECT_ATTEMPTS:
                break
            self._ready.clear()
            yield WireConnection(reconnecting=True)
            if not await self._reattach():
                break
            yield WireConnection(reconnecting=False)
        yield WireClosed(reason=None, usage=None, confirmed=False)

    async def _reattach(self) -> bool:
        assert self._reconnect is not None
        try:
            async with asyncio.timeout(_CONTROL_RECONNECT_SECONDS):
                with contextlib.suppress(Exception):
                    await self._socket.close()
                for attempt in range(_CONTROL_RECONNECT_ATTEMPTS):
                    if self._closed:
                        return False
                    try:
                        socket = await self._reconnect()
                    except InvalidStatus as exc:
                        # Auth, permission and an ended session require a new
                        # call; reconnecting never recreates or replays one.
                        if exc.response.status_code not in {408, 429, 500, 502, 503, 504}:
                            return False
                    except OSError, ConnectionClosed, TimeoutError:
                        pass
                    else:
                        if self._closed:
                            await socket.close()
                            return False
                        self._socket = socket
                        self._ready.set()
                        return True
                    if attempt + 1 < _CONTROL_RECONNECT_ATTEMPTS:
                        await _sleep(0.25 * 2**attempt)
        except TimeoutError:
            pass
        return False

    def _calls(self, event: JsonObject) -> list[WireEvent]:
        calls: list[WireEvent] = []
        for call in _function_calls(event):
            if call.call_id not in self._function_calls:
                self._function_calls.add(call.call_id)
                self._open_function_calls.add(call.call_id)
                calls.append(call)
        return calls

    async def deliver_result(self, delegation_id: str, text: str) -> None:
        if delegation_id in self._function_calls:
            await self._send(
                {
                    "type": "response.item.create",
                    "item": {
                        "type": "function_call_output",
                        "call_id": delegation_id,
                        "output": text,
                    },
                }
            )
            self._open_function_calls.discard(delegation_id)
            if not self._open_function_calls:
                # The hosted backend continues once every call it made has an output.
                await self._send({"type": "response.create"})
            return
        if self._dialect == DIALECT_CODEX:
            for chunk in chunk_text(text, _CODEX_APPEND_MAX_BYTES):
                await self._send(
                    {
                        "type": "delegation.context.append",
                        "delegation_item_id": delegation_id,
                        "channel": "speakable",
                        "content": [{"type": "input_text", "text": chunk}],
                    }
                )
            return
        for chunk in chunk_text(text, _PUBLIC_APPEND_MAX_BYTES):
            await self._send(
                {
                    "type": "session.commentary.append",
                    "delegation_id": delegation_id,
                    "content": chunk,
                }
            )

    async def send_audio(self, pcm: bytes) -> None:
        """WebRTC audio flows between the accessor and OpenAI; nothing to forward."""

    async def update_playback(self, receipt: PlaybackReceipt) -> list[WireEvent]:
        """WebRTC playback is managed by the Provider."""
        return []

    async def focus_changed(self) -> None:
        """WebRTC has no buffered relay events to retire."""

    async def announce(self, text: str, *, notice_id: str = "") -> None:
        if self._dialect == DIALECT_CODEX:
            for chunk in chunk_text(text, _CODEX_APPEND_MAX_BYTES):
                await self._send(
                    {
                        "type": "session.context.append",
                        "channel": "speakable",
                        "content": [{"type": "input_text", "text": chunk}],
                    }
                )
            return
        for chunk in chunk_text(text, _PUBLIC_APPEND_MAX_BYTES):
            await self._send(
                {"type": "session.commentary.append", "delegation_id": None, "content": chunk}
            )

    async def request_close(self) -> None:
        self._closing = True
        await self._send({"type": "session.close"})

    async def aclose(self) -> None:
        self._closed = True
        self._ready.set()
        with contextlib.suppress(Exception):
            await self._socket.close()

    async def _send(self, event: JsonObject) -> None:
        if self._closed:
            raise WireSendError("Live control channel is closed")
        try:
            async with asyncio.timeout(_CONTROL_RECONNECT_SECONDS):
                await self._ready.wait()
        except TimeoutError as exc:
            raise WireSendError("Live control channel did not reconnect") from exc
        if self._closed:
            raise WireSendError("Live control channel is closed")
        try:
            await self._socket.send(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
        except ConnectionClosed as exc:
            raise WireSendError("Live control channel is closed") from exc


def chunk_text(text: str, max_bytes: int) -> list[str]:
    """Split *text* into pieces of at most *max_bytes* UTF-8 bytes.

    Only trim the outside. Keep separators at chunk boundaries verbatim.
    """

    remaining = text.strip()
    chunks: list[str] = []
    while remaining:
        cut = _byte_prefix_length(remaining, max_bytes)
        if cut == len(remaining):
            chunks.append(remaining)
            break
        space = remaining.rfind(" ", 0, cut)
        if space > cut // 2:
            cut = space + 1
        chunks.append(remaining[:cut])
        remaining = remaining[cut:]
    return chunks


def _byte_prefix_length(text: str, max_bytes: int) -> int:
    size = 0
    for index, character in enumerate(text):
        size += len(character.encode("utf-8"))
        if size > max_bytes:
            return max(index, 1)
    return len(text)


def _function_calls(event: JsonObject, depth: int = 0) -> list[WireToolCall]:
    """The finished function calls of the hosted backend model *event* carries."""
    kind = event.get("type")
    if kind in _WRAPPER_EVENTS and depth < 2:
        inner = event.get("event")
        return _function_calls(inner, depth + 1) if isinstance(inner, dict) else []
    if kind not in _FUNCTION_CALL_EVENTS:
        return []
    item = event.get("item")
    call = item if isinstance(item, dict) else event
    if isinstance(item, dict) and item.get("type") != "function_call":
        return []
    # A done event can end transmission of an unfinished item. Only a
    # completed call may claim its id, including on the older statusless wire.
    if call.get("status", "completed") != "completed":
        return []
    call_id, name = call.get("call_id"), call.get("name")
    if not isinstance(call_id, str) or not call_id or not isinstance(name, str) or not name:
        return []
    return [WireToolCall(call_id=call_id, name=name, arguments=call.get("arguments"))]


def _usage(event: JsonObject, previous: dict[str, int]) -> JsonObject | None:
    usage = event.get("usage")
    if not isinstance(usage, dict):
        return None
    result: JsonObject = {**previous, **usage}
    result.pop("request_token_parts", None)
    for key, value in usage.items():
        if key.endswith("_tokens") and request_token_count(value) is None:
            if key in previous:
                result[key] = previous[key]
            else:
                result.pop(key)
    # These snapshots are cumulative. Do not carry a rejected detail into
    # a later snapshot whose new total could mask the inconsistency.
    discard_inconsistent_token_subsets(result)
    if rejected := previous.keys() - result.keys():
        result.update((key, previous[key]) for key in rejected)
        discard_inconsistent_token_subsets(result)
    previous.clear()
    previous.update((key, value) for key, value in result.items() if key.endswith("_tokens"))
    return result


def _expires_at(event: JsonObject) -> float | None:
    session = event.get("session")
    value = session.get("expires_at") if isinstance(session, dict) else None
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _problem(event: JsonObject) -> WireProblem:
    error = event.get("error")
    error = error if isinstance(error, dict) else {}
    code = error.get("code") or error.get("type") or "unknown"
    code = code if isinstance(code, str) else "unknown"
    message = error.get("message")
    # These reject one command without invalidating the running session.
    local_errors = {"invalid_value", "invalid_event", "invalid_event_type"}
    return WireProblem(
        code=str(code),
        message=message if isinstance(message, str) else "",
        fatal=code not in local_errors,
    )


class _CodexEvents:
    """Normalize Codex-route events; turns carry ids, roles, and full transcripts."""

    def __init__(self) -> None:
        self._turns: dict[str, tuple[str, str]] = {}
        self._closed: dict[tuple[str, str], WireCaption] = {}
        self._turn_numbers = {"user": 0, "assistant": 0}
        self._done_events: set[str] = set()
        self._token_counts: dict[str, int] = {}

    def normalize(self, event: JsonObject) -> list[WireEvent]:
        kind = event.get("type")
        if kind == "session.started":
            return [WireStarted(expires_at=_expires_at(event))]
        if kind in {"turn.created", "turn.done"}:
            event_id = event.get("event_id")
            if kind == "turn.done" and isinstance(event_id, str) and event_id:
                if event_id in self._done_events:
                    return []
                self._done_events.add(event_id)
            return self._turn(event.get("turn"), final=kind == "turn.done")
        if kind == "turn.delta":
            return self._turn_delta(event)
        if kind == "delegation.created":
            return self._delegation(event.get("item"))
        if kind == "session.usage.updated":
            usage = _usage(event, self._token_counts)
            return [WireUsage(usage)] if usage is not None else []
        if kind == "session.closed":
            reason = event.get("reason")
            return [
                WireClosed(
                    reason=reason if isinstance(reason, str) else None,
                    usage=_usage(event, self._token_counts),
                    confirmed=True,
                )
            ]
        if kind == "error":
            return [_problem(event)]
        return []

    def _turn(self, turn: Any, *, final: bool) -> list[WireEvent]:
        if not isinstance(turn, dict):
            return []
        turn_id, role, text = turn.get("id"), turn.get("role"), turn.get("transcript")
        if not isinstance(turn_id, str) or role not in _CAPTION_ROLES:
            return []
        key = role, turn_id
        closed = self._closed.get(key)
        if not final:
            if closed is not None:
                return []
            text = text if isinstance(text, str) else ""
            self._turns[turn_id] = (role, text)
            return [WireCaption(role, text.strip(), final=False)]
        previous = self._turns.pop(turn_id, None)
        if not isinstance(text, str):
            text = previous[1] if previous and previous[0] == role else ""
        text = text.strip()
        if closed is not None:
            if not text or closed.text == text:
                return []
            caption = WireCaption(
                role, text, True, closed.turn, correction=bool(closed.text), late=not closed.text
            )
        else:
            self._turn_numbers[role] += 1
            caption = WireCaption(role, text, True, self._turn_numbers[role])
        self._closed[key] = caption
        return [caption]

    def _turn_delta(self, event: JsonObject) -> list[WireEvent]:
        turn_id, delta = event.get("turn_id"), event.get("delta")
        if not isinstance(turn_id, str) or not isinstance(delta, str) or turn_id not in self._turns:
            return []
        role, text = self._turns[turn_id]
        text += delta
        self._turns[turn_id] = (role, text)
        return [WireCaption(role=role, text=text.strip(), final=False)]

    @staticmethod
    def _delegation(item: Any) -> list[WireEvent]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            return []
        parts = item.get("content")
        texts = [
            part["text"]
            for part in (parts if isinstance(parts, list) else [])
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        request = " ".join(text.strip() for text in texts if text.strip())
        return [WireDelegation(delegation_id=item["id"], request=request or None)]


class _PublicEvents:
    """Normalize public-API events; transcripts are role-tagged deltas without turns."""

    def __init__(self) -> None:
        self._role: str | None = None
        self._token_counts: dict[str, int] = {}
        self._text = ""

    def normalize(self, event: JsonObject) -> list[WireEvent]:
        kind = event.get("type")
        if kind == "session.started":
            return [WireStarted(expires_at=_expires_at(event))]
        if kind == "session.input_transcript.delta":
            return self._delta("user", event.get("delta"))
        if kind == "session.output_transcript.delta":
            return self._delta("assistant", event.get("delta"))
        if kind == "session.delegation.created":
            delegation = event.get("delegation")
            if (
                isinstance(delegation, dict)
                and isinstance(delegation.get("id"), str)
                and delegation.get("target", "client") == "client"
            ):
                # Public transcripts have no turn-done event. A client handoff
                # consumes the user text so far even if the Model stays silent
                # while waiting for us. The next input starts a new turn.
                captions = self._finish() if self._role == "user" else []
                return [*captions, WireDelegation(delegation_id=delegation["id"], request=None)]
            return []
        if kind == "session.usage.updated":
            usage = _usage(event, self._token_counts)
            return [WireUsage(usage)] if usage is not None else []
        if kind == "session.closed":
            reason = event.get("reason")
            return [
                *self._finish(),
                WireClosed(
                    reason=reason if isinstance(reason, str) else None,
                    usage=_usage(event, self._token_counts),
                    confirmed=True,
                ),
            ]
        if kind == "error":
            return [_problem(event)]
        return []

    def _delta(self, role: str, delta: Any) -> list[WireEvent]:
        if not isinstance(delta, str) or not delta:
            return []
        events = self._finish() if role != self._role else []
        self._role = role
        self._text += delta
        events.append(WireCaption(role=role, text=self._text.strip(), final=False))
        return events

    def _finish(self) -> list[WireEvent]:
        role, text = self._role, self._text.strip()
        self._role, self._text = None, ""
        if role is None or not text:
            return []
        return [WireCaption(role=role, text=text, final=True)]

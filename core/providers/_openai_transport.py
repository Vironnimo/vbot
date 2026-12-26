"""OpenAI Responses transport for Platform HTTP and streaming over WebSocket or SSE."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import aclosing
from typing import TYPE_CHECKING, Any

import httpx

from core.providers._codex_turn_state import TURN_STATE_HEADER, CodexTurnState
from core.providers._openai_constants import (
    _RESPONSES_TRANSPORT_AUTO,
    CODEX_RESPONSES_ENDPOINT,
    ResponsesTransport,
    ResponsesWebSocketConnector,
)
from core.providers._openai_policy import _clamp_cache_scope, codex_websocket_headers
from core.providers._responses_websocket import (
    ResponsesConnectionKey,
    ResponsesRequestDigest,
    ResponsesTransports,
    ResponsesWebSocket,
    _ResponsesWebSocketTransportError,
)
from core.providers._responses_wire import ResponsesStreamState, stream_responses_sse
from core.providers.errors import ProviderError
from core.providers.http import (
    HttpErrorStatusHandler,
    PreparedRequest,
    connect_streaming_with_retry,
    post_json_with_retry,
)
from core.providers.providers import AuthConfig
from core.providers.token_getter import OAuthRequestRecovery, TokenGetter
from core.utils.retry import request_attempt_restarted

if TYPE_CHECKING:
    from core.debug import ProviderDebugRecorder


class OpenAIResponses:
    """Run prepared requests over a Session socket or the Adapter's HTTP client."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        token_getter: TokenGetter,
        auth_config: AuthConfig,
        build_headers: Callable[[str | None], Awaitable[dict[str, str]]],
        endpoint: str,
        transport: ResponsesTransport,
        connect: ResponsesWebSocketConnector,
        debug_recorder: ProviderDebugRecorder | None,
        pool: ResponsesTransports,
        connection: ResponsesConnectionKey,
        account_id: str | None,
    ) -> None:
        self._client = client
        self._token_getter = token_getter
        self._auth_config = auth_config
        self._build_headers = build_headers
        self._transport = transport
        self._endpoint = endpoint
        self._pool = pool
        self._connection = connection
        # The Run owns this state even when a later Run can reuse the socket.
        self._codex_turn_state: CodexTurnState | None = None
        self.socket = ResponsesWebSocket(
            base_url=str(client.base_url),
            endpoint_path=endpoint,
            connect=connect,
            debug_recorder=debug_recorder,
            transports=pool,
            connection=connection,
            account_id=account_id,
            turn_state_for=self._turn_state_for,
        )

    def _turn_state_for(
        self, conversation_id: str | None, account_id: str
    ) -> CodexTurnState | None:
        if self._endpoint != CODEX_RESPONSES_ENDPOINT or not conversation_id or not account_id:
            return None
        owner = (conversation_id, account_id)
        if self._codex_turn_state is None or self._codex_turn_state.owner != owner:
            self._codex_turn_state = CodexTurnState(owner)
        return self._codex_turn_state

    def tries_websocket(self, cache_scope_id: str | None, conversation_id: str | None) -> bool:
        """Whether a Responses request with these ids starts on the WebSocket."""
        return bool(
            cache_scope_id
            and conversation_id
            and self._transport == _RESPONSES_TRANSPORT_AUTO
            and self._pool.websocket_available(self._connection)
        )

    async def websocket_headers(self, cache_scope_id: str) -> tuple[dict[str, str], str]:
        """A socket's handshake headers and the account its route names.

        The Platform takes the API key as on HTTP, like OpenAI's Python SDK
        (``responses.connect()``, read 2026-10-19); its route names no account,
        and a changed key changes the handshake, so it opens a new socket. Codex
        needs its WebSocket beta header and cache-scope headers, and its route
        names the ChatGPT account.
        """
        if self._endpoint != CODEX_RESPONSES_ENDPOINT:
            headers = await self._build_headers(None)
            return {
                name: value
                for name, value in headers.items()
                if name.lower() not in {"accept", "content-type"}
            }, ""
        wire_cache_scope = _clamp_cache_scope(cache_scope_id)
        headers = codex_websocket_headers(
            await self._build_headers(wire_cache_scope), wire_cache_scope
        )
        return headers, headers["chatgpt-account-id"]

    async def post_json(
        self,
        request: PreparedRequest,
        *,
        request_headers: Mapping[str, str],
        handle_error_status: HttpErrorStatusHandler,
    ) -> dict[str, Any]:
        """POST one request and decode its reply; a large Responses body goes compressed."""

        async def attempt_headers() -> dict[str, str]:
            return {
                **await self._build_headers(None),
                **request.headers,
                **request_headers,
            }

        return await post_json_with_retry(
            self._client,
            self._endpoint,
            request,
            build_headers=attempt_headers,
            handle_error_status=handle_error_status,
            provider_context="OpenAI provider",
            auth_recovery=OAuthRequestRecovery(self._token_getter, self._auth_config),
        )

    async def stream(
        self,
        request: PreparedRequest,
        *,
        request_headers: Mapping[str, str],
        cache_scope_id: str | None,
        conversation_id: str | None,
        state: ResponsesStreamState,
        handle_error_status: HttpErrorStatusHandler,
    ) -> AsyncGenerator[dict[str, Any]]:
        """Retry over SSE only if a failed WebSocket delivered no Provider event."""
        if cache_scope_id and conversation_id and self._transport == _RESPONSES_TRANSPORT_AUTO:
            websocket_headers, account_id = await self.websocket_headers(cache_scope_id)
            # The socket sends its handshake headers once; the request's stable
            # headers ride on that handshake like on an SSE request.
            websocket_headers.update(request.headers)
            websocket_headers.update(request_headers)
            model_id = request.payload.get("model")
            if not isinstance(model_id, str) or not model_id:
                raise ProviderError(
                    "Responses WebSocket request is missing a model", retryable=False
                )
            # The provider-visible headers share cache locality across compatible
            # forks; the local route must remain Session-unique so one branch can
            # never consume another branch's ``previous_response_id`` state.
            route = (conversation_id, model_id, account_id)
            # A request planned while the WebSocket was unavailable has no digest.
            digest = request.digest
            if isinstance(digest, ResponsesRequestDigest) and self._pool.websocket_available(
                self._connection
            ):
                try:
                    async with aclosing(
                        self.socket.stream(
                            request.payload,
                            digest=digest,
                            image_upload=request.image_upload,
                            headers=websocket_headers,
                            route=route,
                            state=state,
                        )
                    ) as deltas:
                        async for delta in deltas:
                            yield delta
                    return
                except _ResponsesWebSocketTransportError as exc:
                    if exc.events_received:
                        raise
                    request_attempt_restarted()
                    # No event arrived, so no delta was yielded and the prepared
                    # request is still held for SSE.

        async def build_headers() -> dict[str, str]:
            headers = await self._build_headers(cache_scope_id)
            turn = self._turn_state_for(conversation_id, headers.get("chatgpt-account-id", ""))
            state.on_metadata_headers = turn.capture if turn is not None else None
            if turn is not None and turn.value is not None:
                headers[TURN_STATE_HEADER] = turn.value
            return {**headers, **request.headers, **request_headers}

        response = await connect_streaming_with_retry(
            self._client,
            self._endpoint,
            request,
            build_headers=build_headers,
            handle_error_status=handle_error_status,
            auth_recovery=OAuthRequestRecovery(self._token_getter, self._auth_config),
        )
        async with aclosing(stream_responses_sse(response, state)) as deltas:
            async for delta in deltas:
                yield delta

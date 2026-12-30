"""Shared HTTP plumbing for provider-backed task-model clients.

The provider-backed specialized-task domains each bind one resolved
``(provider, connection, token_getter, model_id)`` tuple to a small
OpenAI-compatible HTTP client. :class:`ProviderTaskClient` owns that
shared plumbing — target resolution from a runtime handle, auth
headers, the POST/classify/parse request cycle, and retry semantics —
while each domain keeps its own payload shaping and response parsing.

Task-specific execution lives in the per-task ``*_providers`` wire clients in
:mod:`core.model_tasks`; only the shared wire plumbing lives here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Literal, Protocol, Self
from uuid import uuid4

import httpx

from core.debug import DebugContext, ProviderDebugRecorder
from core.providers._openrouter_policy import openrouter_budget_error
from core.providers.accounts import ConnectionRef
from core.providers.adapter_types import adapter_type_for_config
from core.providers.errors import (
    ProviderContentRefusedError,
    ProviderError,
    ProviderOutcomeUnknownError,
    ProviderRateLimitError,
    exhausted_quota_code,
)
from core.providers.http import (
    ProviderHTTPTransportScope,
    build_async_client,
    classify_http_status,
    json_body_headers,
    transport_error_cause,
    transport_error_detail,
    wrap_network_error,
)
from core.providers.token_getter import OAuthRequestRecovery, StaticTokenGetter, TokenGetter
from core.utils.errors import FailureClass
from core.utils.retry import retry_async
from core.utils.workers import BoundedWorkerPool, settle_before_cancelling

JsonObject = dict[str, Any]
type TaskRequestRoute = tuple[str, str, ProviderHTTPTransportScope | None]
HeaderBuilder = Callable[[], Awaitable[dict[str, str]]]


class StatusClassifier(Protocol):
    """Raise the Provider error an HTTP status reports (``classify_http_status``)."""

    def __call__(
        self,
        status_code: int,
        *,
        idempotent: bool,
        extra_retryable: set[int] | None,
        detail: str,
        response_headers: httpx.Headers,
    ) -> None: ...


_TASK_CLIENT_WORKERS = BoundedWorkerPool(name="task-client-setup", max_workers=4)
_TASK_RESPONSE_WORKERS = BoundedWorkerPool(name="task-response", max_workers=2)
_TASK_RESPONSE_WORKER_MIN_BYTES = 64 * 1024
_UNDECODABLE_RESPONSE = "Could not decode the provider response"

# Option name of the JSON escape hatch every provider task target carries:
# a free-form object adding provider-specific request fields not authored by
# the task wire client, so an option vBot does not surface stays usable without
# a code change. Owned here because all task wire clients share the semantics.
EXTRA_OPTIONS_KEY = "extra_options"

# Bytes kept of each task request and response body in a debug trace: enough
# for errors, refusals and JSON metadata, while image, audio and video data
# would fill the trace store.
TASK_TRACE_BODY_LIMIT = 64 * 1024


@dataclass(frozen=True)
class TaskRequestRetryPolicy:
    """Retry contract for one task-provider endpoint.

    ``replay_safe`` covers intrinsically idempotent requests. A verified
    provider idempotency header also makes ambiguous retries safe; one logical
    operation key is generated outside the retry loop and reused on every
    attempt. ``verified_safe_retry_status_codes`` covers statuses whose endpoint
    contract proves that the operation was not processed.
    """

    replay_safe: bool = True
    verified_safe_retry_status_codes: frozenset[int] = frozenset()
    idempotency_header_name: str | None = None

    def __post_init__(self) -> None:
        if self.idempotency_header_name is not None and not self.idempotency_header_name.strip():
            raise ValueError("idempotency_header_name must be non-empty when provided")

    @property
    def can_replay_after_ambiguous_failure(self) -> bool:
        return self.replay_safe or self.idempotency_header_name is not None


DEFAULT_TASK_REQUEST_RETRY_POLICY = TaskRequestRetryPolicy()
NON_IDEMPOTENT_TASK_REQUEST_RETRY_POLICY = TaskRequestRetryPolicy(replay_safe=False)


@dataclass(frozen=True)
class _TaskJsonDocument:
    payload: Any
    error: ValueError | RecursionError | None = None

    @classmethod
    def decode(cls, response: httpx.Response, *, on_worker: bool = False) -> Self:
        try:
            payload = (
                response.json(object_hook=_yield_after_json_object)
                if on_worker
                else response.json()
            )
        except (ValueError, RecursionError) as error:
            return cls(None, error)
        return cls(payload)


def _yield_after_json_object(payload: JsonObject) -> JsonObject:
    # A Python callback gives the C JSON scanner GIL scheduling points between
    # objects (one per embedding vector) on a large response's worker thread.
    return payload


def is_omittable_option(value: Any) -> bool:
    """True when an option value carries nothing to forward to the provider.

    Empty placeholders (``None``, ``""``, ``[]``, ``{}``) are option-form
    defaults that mean "unset" — they are injected by the schema's
    ``default_options`` for optional text/json fields and must not reach the
    wire (providers reject stray empties). Real values such as numeric
    ``0``/``0.0`` and ``False`` carry information and are kept.
    """

    if value is None:
        return True
    return isinstance(value, str | list | dict) and len(value) == 0


def merge_extra_options(payload: JsonObject, options: JsonObject) -> None:
    """Add ``extra_options`` fields without overriding authored payload fields.

    Empty placeholder values are dropped like everywhere else. A collision is
    rejected before mutating *payload* so the escape hatch cannot silently
    redirect a request or replace task-owned content and controls.
    """

    extra = options.get(EXTRA_OPTIONS_KEY)
    if not isinstance(extra, dict):
        return
    additions = {
        key: value
        for key, value in extra.items()
        if isinstance(key, str) and key and not is_omittable_option(value)
    }
    collisions = sorted(payload.keys() & additions.keys())
    if collisions:
        raise ProviderError(
            "extra_options cannot override request fields: " + ", ".join(collisions),
            retryable=False,
        )
    payload.update(additions)


class _ProviderLookupProtocol(Protocol):
    """Provider-config lookup surface used during target resolution."""

    def get(self, provider_id: str) -> Any: ...


class TaskClientRuntime(Protocol):
    """The runtime surface a provider task client needs.

    Defined locally (not imported from ``core.runtime.interfaces``)
    because a runtime import of the ``core.runtime`` package would pull
    in the full ``Runtime`` bootstrap and create an import cycle with
    the task domains.
    """

    @property
    def providers(self) -> _ProviderLookupProtocol: ...

    def prepare_provider_http(
        self, connection: ConnectionRef
    ) -> tuple[TokenGetter, ProviderHTTPTransportScope]:
        """Resolve one Account once and return its token getter and lazy HTTP scope."""
        ...

    def provider_debug_recorder(
        self, *, body_limit: int | None = None
    ) -> ProviderDebugRecorder | None:
        """Return a new trace recorder while debug mode is on, else None."""
        ...


class TaskTargetRef(Protocol):
    """Structural shape of a parsed provider task-model target.

    Mirrors the fields of ``core.model_tasks.TaskModelTargetRef`` that
    target resolution reads; typed structurally so this module never
    imports from ``core.model_tasks`` (import-cycle risk).
    """

    @property
    def provider_id(self) -> str: ...

    @property
    def model_id(self) -> str: ...

    @property
    def connection_id(self) -> str: ...

    @property
    def local_connection_id(self) -> str: ...


class TaskRequestObserver(Protocol):
    """Usage-only observation of Model attempts, independent of HTTP behavior."""

    async def start(self) -> str: ...

    async def finish(
        self,
        call_id: str,
        *,
        usage: Mapping[str, Any] | None = None,
        result: Any = None,
        status: Literal["completed", "failed", "cancelled"] = "completed",
        failure: BaseException | FailureClass | None = None,
    ) -> None: ...

    async def update_latest(self, usage: Mapping[str, Any] | None) -> None: ...

    async def related(
        self,
        model_id: str,
        usage: Mapping[str, Any] | None,
        *,
        failure: BaseException | None = None,
    ) -> None: ...


async def prepare_task_client[Client: ProviderTaskClient](
    client_type: Callable[[], type[Client]],
    runtime: TaskClientRuntime,
    target_ref: TaskTargetRef,
    *,
    usage_observer: TaskRequestObserver | None = None,
    debug_context: DebugContext | None = None,
) -> Client:
    """Resolve the wire implementation and its credentials on the preparation worker."""
    return await _TASK_CLIENT_WORKERS.run(
        lambda: client_type().from_runtime(
            runtime, target_ref, usage_observer=usage_observer, debug_context=debug_context
        )
    )


class ProviderTaskClient:
    """Base HTTP client bound to one resolved provider task target."""

    EXTRA_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset()

    def __init__(
        self,
        *,
        provider: Any,
        connection: Any,
        model_id: str,
        credential: str | None = None,
        token_getter: TokenGetter | None = None,
        usage_observer: TaskRequestObserver | None = None,
        debug_recorder: ProviderDebugRecorder | None = None,
        http_transport: ProviderHTTPTransportScope | None = None,
    ) -> None:
        if token_getter is None:
            if credential is None:
                raise ValueError("Provider task clients require a credential or token getter")
            token_getter = StaticTokenGetter(credential)
        self._provider = provider
        self._connection = connection
        self._token_getter = token_getter
        self._model_id = model_id
        # Task endpoints are OpenAI-compatible paths below the Adapter's
        # OpenAI-compatible base, which can differ from a native chat base.
        # The Adapter also owns its Provider's HTTP error semantics.
        adapter_type = adapter_type_for_config(provider)
        base_url = connection.base_url or provider.base_url
        self._base_url = (
            adapter_type.openai_compatible_base_url(base_url) if adapter_type else base_url
        )
        self._classify_status: StatusClassifier = (
            adapter_type.classify_task_http_status if adapter_type else classify_http_status
        )
        self._usage_observer = usage_observer
        self._debug_recorder = debug_recorder
        self._http_transport = http_transport

    @classmethod
    def from_runtime(
        cls,
        runtime: TaskClientRuntime,
        target_ref: TaskTargetRef,
        *,
        usage_observer: TaskRequestObserver | None = None,
        debug_context: DebugContext | None = None,
    ) -> Self:
        """Create a client from runtime provider configuration and credentials.

        With a *debug_context*, the client's requests are recorded as debug
        traces of that Run while debug mode is on. Requests outside a Run,
        such as indexing, stay untraced so they cannot crowd out the Run traces.
        """

        provider = runtime.providers.get(target_ref.provider_id)
        connection = provider.get_connection(target_ref.local_connection_id)
        connection_ref = ConnectionRef(
            target_ref.provider_id,
            target_ref.connection_id,
        )
        token_getter, http_transport = runtime.prepare_provider_http(connection_ref)
        return cls(
            provider=provider,
            connection=connection,
            model_id=target_ref.model_id,
            token_getter=token_getter,
            usage_observer=usage_observer,
            debug_recorder=_task_debug_recorder(runtime, debug_context),
            http_transport=http_transport,
        )

    @classmethod
    async def from_runtime_async(
        cls,
        runtime: TaskClientRuntime,
        target_ref: TaskTargetRef,
        *,
        usage_observer: TaskRequestObserver | None = None,
        debug_context: DebugContext | None = None,
    ) -> Self:
        """Resolve credentials and debug configuration without blocking the Event Loop.

        Construction owns no transport; HTTP clients are opened only by requests.
        A cancelled preparation therefore has no transport resource to retire.
        """
        return await prepare_task_client(
            lambda: cls,
            runtime,
            target_ref,
            usage_observer=usage_observer,
            debug_context=debug_context,
        )

    @property
    def request_route(self) -> TaskRequestRoute:
        """The effective endpoint, Model and authenticated transport of this client."""
        return self._base_url, self._model_id, self._http_transport

    def http_client(self, timeout: float) -> httpx.AsyncClient:
        """Return an isolated client borrowing this target's reusable HTTP transport."""

        return build_async_client(
            base_url=self._base_url,
            timeout=httpx.Timeout(timeout),
            debug_recorder=self._debug_recorder,
            http_transport=self._http_transport,
        )

    async def post_and_parse[ParsedResultT](
        self,
        endpoint: str,
        *,
        timeout: float,
        parse: Callable[[httpx.Response], ParsedResultT] | None = None,
        parse_json: Callable[[Any], ParsedResultT] | None = None,
        consume: Callable[[httpx.Response], Awaitable[ParsedResultT]] | None = None,
        json: JsonObject | None = None,
        json_body: bytes | None = None,
        before_send: Callable[[], None] | None = None,
        data: Mapping[str, str | list[str]] | None = None,
        files: Any | None = None,
        headers: HeaderBuilder | None = None,
        retry_policy: TaskRequestRetryPolicy = DEFAULT_TASK_REQUEST_RETRY_POLICY,
        http_client: httpx.AsyncClient | None = None,
    ) -> ParsedResultT:
        """POST to *endpoint*, classify the status, and parse the response.

        The whole cycle — request, status classification, and the
        *parse* callback — runs inside :func:`retry_async`, so parse
        failures raised as retryable ``ProviderError``s are retried the
        same way transient network/HTTP errors are when the endpoint is replay
        safe. Non-idempotent endpoints suppress ambiguous retries unless their
        policy declares an explicit safe status or verified idempotency header.
        With *consume*, successful response bytes are read by that asynchronous
        callback while the response is open, without buffering ahead. Error
        bodies are still read before classification. Streaming callbacks own
        incremental decoding and must tolerate replay if the policy permits it.
        For a buffered JSON response, *parse_json* receives the same decoded
        document that provides Usage. A pre-encoded *json_body* is reused
        verbatim on retries, with headers rebuilt for every attempt.
        A supplied HTTP client is caller-owned and remains open after this call.
        A caller can revalidate a prepared body with `before_send` immediately
        before every POST, including transient retries and OAuth replays.
        """

        if parse_json is not None and (parse is not None or consume is not None):
            raise TypeError("parse_json requires a buffered JSON response")
        if parse is None and parse_json is None and consume is None:
            raise TypeError("A task response parser is required")
        if json_body is not None and (json is not None or data is not None or files is not None):
            raise TypeError("json_body supplies the entire request body")

        operation_key = uuid4().hex
        auth_recovery = OAuthRequestRecovery(self._token_getter, self._connection.auth)

        async def _do_request() -> ParsedResultT:
            self._provider.ensure_available()
            context = (
                nullcontext(http_client) if http_client is not None else self.http_client(timeout)
            )
            async with context as client:
                attempt_headers = dict(await (headers or self._headers)())
                if retry_policy.idempotency_header_name is not None:
                    attempt_headers[retry_policy.idempotency_header_name] = operation_key
                request_headers = (
                    json_body_headers(attempt_headers) if json_body is not None else attempt_headers
                )
                observer = self._usage_observer
                call_id = await observer.start() if observer is not None else ""
                usage: Mapping[str, Any] | None = None
                usage_observed = False
                parsed: Any = None
                status: Literal["completed", "failed", "cancelled"] = "completed"
                failure: BaseException | None = None
                interrupted: asyncio.CancelledError | None = None

                async def decode_buffered_json(response: httpx.Response) -> _TaskJsonDocument:
                    nonlocal usage
                    document = await _TASK_RESPONSE_WORKERS.run(
                        _TaskJsonDocument.decode, response, on_worker=True
                    )
                    if observer is not None:
                        usage = self._observe_json_response_usage(document.payload)
                    return document

                try:
                    if before_send is not None:
                        before_send()
                    try:
                        response_context = (
                            client.stream(
                                "POST",
                                endpoint,
                                follow_redirects=False,
                                content=json_body,
                                json=json,
                                data=data,
                                files=files,
                                headers=request_headers,
                                timeout=timeout,
                            )
                            if consume is not None
                            else nullcontext(
                                await client.post(
                                    endpoint,
                                    follow_redirects=False,
                                    content=json_body,
                                    json=json,
                                    data=data,
                                    files=files,
                                    headers=request_headers,
                                    timeout=timeout,
                                )
                            )
                        )
                        async with response_context as response:
                            if consume is not None and response.status_code >= 400:
                                await response.aread()
                            document = None
                            large_document = False
                            if parse_json is not None:
                                large_document = (
                                    len(response.content) >= _TASK_RESPONSE_WORKER_MIN_BYTES
                                )
                                if large_document:
                                    # The call has received the body's Usage even if
                                    # cancellation arrives before the decode worker starts.
                                    decoding = decode_buffered_json(response)
                                    document = (
                                        await settle_before_cancelling(decoding)
                                        if observer is not None
                                        else await decoding
                                    )
                                else:
                                    document = _TaskJsonDocument.decode(response)
                            if observer is not None:
                                if document is not None:
                                    if not large_document:
                                        usage = self._observe_json_response_usage(document.payload)
                                    usage_observed = True
                                else:
                                    try:
                                        _ = response.content
                                    except httpx.ResponseNotRead:
                                        pass
                                    else:
                                        usage = await self._observe_response_usage(response)
                                        usage_observed = True
                            auth_recovery.record_response(
                                response.status_code,
                                request_headers,
                                response.text if response.status_code >= 400 else "",
                            )
                            classify_task_response_for_retry_policy(
                                response,
                                retry_policy=retry_policy,
                                operation_key=operation_key,
                                extra_retryable_status_codes=self.EXTRA_RETRYABLE_STATUS_CODES,
                                classify_status=self._classify_status,
                                json_document=document,
                            )
                            try:
                                if consume is not None:
                                    parsed = await consume(response)
                                elif parse_json is not None:
                                    assert document is not None
                                    if document.error is not None:
                                        raise document.error
                                    parsed = (
                                        await _TASK_RESPONSE_WORKERS.run(
                                            parse_json, document.payload
                                        )
                                        if large_document
                                        else parse_json(document.payload)
                                    )
                                else:
                                    assert parse is not None
                                    parsed = parse(response)
                                return parsed  # type: ignore[no-any-return]
                            except ProviderOutcomeUnknownError, ProviderContentRefusedError:
                                raise
                            except (ProviderError, ValueError) as exc:
                                if retry_policy.can_replay_after_ambiguous_failure:
                                    raise
                                raise _outcome_unknown(
                                    operation_key,
                                    f"the provider returned HTTP {response.status_code}, "
                                    "but vBot could not "
                                    f"confirm a usable result: {exc}",
                                ) from exc
                            finally:
                                if observer is not None and not usage_observed:
                                    try:
                                        _ = response.content
                                    except httpx.ResponseNotRead:
                                        # Iterating binary output need not retain
                                        # it. Accounting never forces a full read.
                                        pass
                                    else:
                                        usage = await self._observe_response_usage(response)
                    except (httpx.TransportError, httpx.DecodingError, RecursionError) as exc:
                        raise classify_task_transport_error(
                            exc,
                            retry_policy=retry_policy,
                            operation_key=operation_key,
                        ) from transport_error_cause(exc)
                except asyncio.CancelledError as exc:
                    status = "cancelled"
                    interrupted = exc
                    raise
                except BaseException as exc:
                    status = "failed"
                    failure = exc
                    raise
                finally:
                    if observer is not None:
                        finish = observer.finish(
                            call_id, usage=usage, result=parsed, status=status, failure=failure
                        )
                        if interrupted is None:
                            await finish
                        else:
                            try:
                                await settle_before_cancelling(finish)
                            except BaseException as cleanup_error:
                                raise interrupted from cleanup_error

        return await auth_recovery.run(lambda: retry_async(_do_request))

    async def get_and_parse[ParsedResultT](
        self,
        endpoint: str,
        *,
        timeout: float,
        parse: Callable[[httpx.Response], ParsedResultT],
    ) -> ParsedResultT:
        """GET *endpoint* with task auth, retrying the replay-safe whole cycle."""

        auth_recovery = OAuthRequestRecovery(self._token_getter, self._connection.auth)

        async def _do_request() -> ParsedResultT:
            self._provider.ensure_available()
            async with self.http_client(timeout) as client:
                request_headers = await self._headers()
                try:
                    response = await client.get(endpoint, headers=request_headers)
                except httpx.DecodingError as exc:
                    raise ProviderError(_UNDECODABLE_RESPONSE, retryable=False) from exc
                except httpx.TransportError as exc:
                    raise wrap_network_error(exc) from transport_error_cause(exc)
                auth_recovery.record_response(
                    response.status_code,
                    request_headers,
                    response.text if response.status_code >= 400 else "",
                )
                # A GET is replay-safe by contract here (status polls, result
                # downloads): a transient 500 retries instead of aborting hard.
                classify_task_response(
                    response,
                    extra_retryable_status_codes=self.EXTRA_RETRYABLE_STATUS_CODES,
                    idempotent=True,
                    classify_status=self._classify_status,
                )
                try:
                    return parse(response)
                except RecursionError as exc:
                    raise ProviderError(_UNDECODABLE_RESPONSE, retryable=False) from exc

        return await auth_recovery.run(lambda: retry_async(_do_request))

    async def _credential_value(self) -> str:
        """Return the current credential value for this request attempt."""

        return await self._token_getter()

    def _headers_from_credential(self, credential: str) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._connection.type != "none":
            auth = self._connection.auth
            headers[auth.header] = f"{auth.prefix}{credential}"
        if self._provider.extra_headers:
            headers.update(self._provider.extra_headers)
        return headers

    async def _headers(self) -> dict[str, str]:
        return self._headers_from_credential(await self._credential_value())

    async def _observe_response_usage(self, response: httpx.Response) -> Mapping[str, Any] | None:
        return self._observe_json_response_usage(_TaskJsonDocument.decode(response).payload)

    def _observe_json_response_usage(self, payload: Any) -> Mapping[str, Any] | None:
        """Read optional telemetry from a decoded response document."""
        usage = payload.get("usage") if isinstance(payload, Mapping) else None
        return usage if isinstance(usage, Mapping) else None


def classify_task_transport_error(
    error: httpx.TransportError | httpx.DecodingError | RecursionError,
    *,
    retry_policy: TaskRequestRetryPolicy,
    operation_key: str,
) -> Exception:
    """Classify a transport failure without replaying an ambiguous operation."""

    # Decompression can fail before response headers reach the caller.
    # JSON decoding can fail later in either a buffered or a streaming parser.
    if isinstance(error, (httpx.DecodingError, RecursionError)):
        if not retry_policy.can_replay_after_ambiguous_failure:
            return _outcome_unknown(operation_key, _UNDECODABLE_RESPONSE)
        return ProviderError(_UNDECODABLE_RESPONSE, retryable=False)
    if retry_policy.can_replay_after_ambiguous_failure:
        return wrap_network_error(error)
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return wrap_network_error(error)
    detail = transport_error_detail(error)
    if isinstance(error, (httpx.LocalProtocolError, httpx.UnsupportedProtocol)):
        return ProviderError(f"Provider request could not be sent: {detail}", retryable=False)
    return _outcome_unknown(
        operation_key,
        f"the provider connection failed after the request may have been sent: {detail}",
    )


def classify_task_response_for_retry_policy(
    response: httpx.Response,
    *,
    retry_policy: TaskRequestRetryPolicy,
    operation_key: str,
    extra_retryable_status_codes: frozenset[int],
    classify_status: StatusClassifier = classify_http_status,
    json_document: _TaskJsonDocument | None = None,
) -> None:
    refusal = content_refusal(response, json_document=json_document)
    if refusal is not None:
        raise refusal
    verified_status_codes = retry_policy.verified_safe_retry_status_codes
    try:
        classify_task_response(
            response,
            extra_retryable_status_codes=extra_retryable_status_codes | verified_status_codes,
            classify_status=classify_status,
            json_document=json_document,
        )
    except ProviderRateLimitError:
        # 429 is an explicit refusal rather than an ambiguous execution result.
        raise
    except ProviderError as exc:
        if retry_policy.can_replay_after_ambiguous_failure:
            raise
        if response.status_code in verified_status_codes:
            raise
        if response.status_code == 206 or response.status_code >= 500 or exc.retryable:
            raise _outcome_unknown(
                operation_key,
                f"the provider returned an ambiguous HTTP {response.status_code} response: {exc}",
            ) from exc
        raise


# Error codes and message phrases with which providers report that they
# declined the requested content. OpenAI sends ``moderation_blocked``;
# OpenRouter forwards the upstream message under a numeric code ("Your request
# was rejected by the safety system", 2026-10) or reports its own moderation as
# "... was flagged ...". Google's Decisions API names its input-filter block as
# the string ``code`` of an HTTP 400 (aistudio.google.com/docs/decisions-api).
_REFUSAL_ERROR_CODES = frozenset(
    {
        "moderation_blocked",
        "content_policy_violation",
        "safety",
        "prohibited_content",
        "blocklist",
        "image_safety",
        "content_blocked",
    }
)
_REFUSAL_PHRASES = ("rejected by the safety system", "content policy", "was flagged")


def content_refusal(
    response: httpx.Response, *, json_document: _TaskJsonDocument | None = None
) -> ProviderContentRefusedError | None:
    """Return the refusal a client-error response reports, if it reports one."""

    if not 400 <= response.status_code < 500:
        return None
    payload = (json_document or _TaskJsonDocument.decode(response)).payload
    if not isinstance(payload, Mapping):
        return None
    refusal = content_refusal_in(payload.get("error"))
    if refusal is not None and isinstance(usage := payload.get("usage"), Mapping):
        refusal.task_usage = usage
    return refusal


def content_refusal_in(error: Any) -> ProviderContentRefusedError | None:
    """Return the refusal a provider error object or message reports, if it reports one.

    *error* is the ``error`` member of a provider answer: an object with
    ``code`` and ``message``, or a bare message string.
    """

    if isinstance(error, str):
        error = {"message": error}
    if not isinstance(error, Mapping):
        return None
    code = error.get("code")
    raw_message = error.get("message")
    message = " ".join(raw_message.split()) if isinstance(raw_message, str) else ""
    refused = (isinstance(code, str) and code in _REFUSAL_ERROR_CODES) or any(
        phrase in message.lower() for phrase in _REFUSAL_PHRASES
    )
    if not refused:
        return None
    return ProviderContentRefusedError(message or None)


def _outcome_unknown(operation_key: str, message: str) -> ProviderOutcomeUnknownError:
    return ProviderOutcomeUnknownError(
        f"{message}. Automatic retry was suppressed because repeating the request could "
        "duplicate a completed or billed result",
        operation_key=operation_key,
    )


def classify_task_response(
    response: httpx.Response,
    *,
    extra_retryable_status_codes: frozenset[int] = frozenset(),
    idempotent: bool = False,
    classify_status: StatusClassifier = classify_http_status,
    json_document: _TaskJsonDocument | None = None,
) -> None:
    """Classify a task HTTP response, including body detail on error.

    Callers declare idempotency explicitly so replay-safe reads and billed
    non-idempotent generation cannot share the wrong retry branch: a status
    poll or result download GET may retry HTTP 500, a generation POST may not.
    An OpenRouter in-flight budget rejection with an actionable Retry-After
    never reached a provider and is safe under every policy. *classify_status* is the Provider's
    status policy (``ProviderAdapter.classify_task_http_status``).
    """

    # A redirect or unsolicited byte range can contain valid JSON or audio.
    # Never hand that body to a task as its result.
    if response.status_code == 206 or (response.status_code < 400 and not response.is_success):
        unexpected = ProviderError(
            f"Unexpected provider HTTP status {response.status_code}", retryable=False
        )
        unexpected.status_code = response.status_code
        raise unexpected
    detail = str(response.status_code)
    if response.status_code >= 400:
        detail = f"{detail} {response.text}".strip()
    if response.status_code in {402, 403}:
        budget_error = openrouter_budget_error(
            response.status_code, _response_error(response, json_document), detail, response.headers
        )
        if budget_error is not None:
            raise budget_error
    if response.status_code == 429:
        error = _response_error(response, json_document)
        if isinstance(error, Mapping):
            metadata = error.get("metadata")
            if isinstance(metadata, Mapping) and metadata.get("error_type"):
                error = {**error, "error_type": metadata["error_type"]}
            if quota := exhausted_quota_code(error):
                reason = error.get("message")
                message = f"Quota exhausted ({quota})"
                if isinstance(reason, str) and reason.strip():
                    message += f": {reason.strip()}"
                exhausted = ProviderError(message, retryable=False)
                exhausted.status_code = response.status_code
                raise exhausted
    classify_status(
        response.status_code,
        idempotent=idempotent,
        extra_retryable=set(extra_retryable_status_codes),
        detail=detail,
        response_headers=response.headers,
    )


def _response_error(response: httpx.Response, json_document: _TaskJsonDocument | None) -> Any:
    payload = (json_document or _TaskJsonDocument.decode(response)).payload
    return payload.get("error") if isinstance(payload, Mapping) else None


def _task_debug_recorder(
    runtime: TaskClientRuntime, context: DebugContext | None
) -> ProviderDebugRecorder | None:
    if context is None:
        return None
    recorder = runtime.provider_debug_recorder(body_limit=TASK_TRACE_BODY_LIMIT)
    if recorder is not None:
        recorder.set_context(context)
    return recorder

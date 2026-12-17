"""HTTP client for the vBot server calls of Desktop speech input.

:class:`SpeechServerClient` wraps the server's JSON RPC endpoint
(``POST /api/rpc``) and speech upload endpoint (``POST
/api/speech/transcribe``) behind typed operations: speech-to-text readiness and
preparation, transcription, and the speech upload budget. Consumers that need
more RPC operations (Voice commands) extend it and reuse :meth:`_rpc`.

Failures raise typed errors whose ``error_code`` is a stable code:

- :class:`SpeechServerUnreachable` (``server_unreachable``): no HTTP response,
  or a retryable server status still failing after the last attempt (RPC).
- :class:`SpeechServerRejected`: the server answered and refused. The code names
  the failed operation (``transcription_failed`` here; subclasses add theirs);
  ``status_code`` and ``rpc_code`` keep the detail for diagnostics.
- :class:`SpeechServerInvalidResponse`: a response that does not match the
  contract, with the failed operation's code.

:class:`SpeechRequestCancelled` is not a server failure: setting the client's
cancel event also cancels requests in flight. The public interface stays
synchronous; one private event-loop thread owns the async HTTP transport, so
cancelling a request closes its connection instead of abandoning a blocked
network thread.

Retries: idempotent reads make up to :data:`MAX_ATTEMPTS` attempts on transport
failures and retryable statuses. A transcription only retries before admission
is possible. The best-effort ``speech.prepare_transcription`` hint makes
one attempt. Environment proxies are ignored (``trust_env=False``).

Sign-in: with a :class:`ServerAuthorization`, every request carries its
``Authorization`` header. A 401 is reported to it; when it has another
credential (a re-read local access token) the request is sent once more,
otherwise the refusal surfaces as the operation's error with ``status_code``
401 (``rpc_code`` ``auth_required``). A 403 (``access_denied``) is never retried.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import io
import logging
import random
import threading
import time
import wave
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Protocol, Self

if TYPE_CHECKING:
    import httpx

from desktop._http import retry_after_seconds, ssl_context_for
from desktop.server_address import is_loopback_host

logger = logging.getLogger("vbot.desktop.speech.server_client")

RPC_TIMEOUT_SECONDS = 10.0
_CANCELLATION_POLL_SECONDS = 0.05
_CLOSE_TIMEOUT_SECONDS = 2.0
MAX_ATTEMPTS = 3
MAX_BACKOFF_SECONDS = 10.0
# Mirrors the always-retryable set in core/utils/http_status.py; duplicated
# because the Desktop process does not import from core.
RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})

# Mirrors the server's default ``speech.upload_max_size_bytes``.
DEFAULT_SPEECH_UPLOAD_LIMIT_BYTES = 104_857_600
# Headroom for container overhead beyond the canonical 44-byte WAV header.
UPLOAD_SAFETY_FRACTION = 0.9
WAV_HEADER_BYTES = 44
_MIN_WAV_UPLOAD_BYTES = WAV_HEADER_BYTES + 2

ERROR_SERVER_UNREACHABLE = "server_unreachable"
ERROR_TRANSCRIPTION_FAILED = "transcription_failed"
ERROR_SPEECH_TO_TEXT_UNCONFIGURED = "speech_to_text_unconfigured"
ERROR_SPEECH_TO_TEXT_UNAVAILABLE = "speech_to_text_unavailable"
ERROR_SPEECH_TO_TEXT_READINESS_FAILED = "speech_to_text_readiness_failed"

_RPC_PATH = "/api/rpc"
_TRANSCRIBE_PATH = "/api/speech/transcribe"
_UPLOAD_LIMIT_SETTING_PATH = "speech.upload_max_size_bytes"
_SPEECH_TO_TEXT_TASK = "speech_to_text"
_MIN_LOSSLESS_UPLOAD_BYTES = 32 * 1024
_WAV_TRANSPORT_MEDIA_TYPE = "audio/flac; vbot-source=pcm16-wav"


class SpeechServerError(RuntimeError):
    """A failed server call with a stable ``error_code``."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


class SpeechServerUnreachable(SpeechServerError):  # noqa: N818 - names the outcome
    """The server could not be reached (``server_unreachable``)."""

    def __init__(self, message: str) -> None:
        super().__init__(ERROR_SERVER_UNREACHABLE, message)


class SpeechServerRejected(SpeechServerError):  # noqa: N818 - names the outcome
    """The server answered and refused the operation."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int | None = None,
        rpc_code: str | None = None,
    ) -> None:
        super().__init__(code, message)
        self.status_code = status_code
        self.rpc_code = rpc_code


class SpeechServerInvalidResponse(SpeechServerError):  # noqa: N818 - names the outcome
    """The server's answer does not match the expected contract."""


class SpeechRequestCancelled(Exception):  # noqa: N818 - a signal, not a failure
    """The client's lifetime ended before or during a request."""


class ServerAuthorization(Protocol):
    """The credentials of native requests (``desktop.access.ServerAccess``)."""

    def header(self, server_url: str) -> str | None:
        """Return the ``Authorization`` value for ``server_url``, or ``None``."""

    def rejected(self, server_url: str, header: str | None) -> bool:
        """Report a 401 for ``header``; ``True`` when another credential is worth a retry."""


def inference_timeout() -> httpx.Timeout:
    """Bound connection and upload separately from a long inference wait."""
    import httpx

    return httpx.Timeout(600.0, connect=10.0, write=30.0, pool=10.0)


class SpeechServerClient:
    """Typed, retrying access to one vBot server for speech input.

    Safe to share between threads. ``cancel`` belongs to the owner's lifetime
    (for example one listener session): once set, every call of this client
    raises :class:`SpeechRequestCancelled` instead of starting or retrying a
    request. ``authorization`` signs requests in; ``transport`` replaces the
    network transport (tests).
    """

    def __init__(
        self,
        server_url: str,
        *,
        cancel: threading.Event,
        authorization: ServerAuthorization | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        import httpx

        base_url = (server_url or "").strip().rstrip("/")
        if not base_url:
            raise ValueError("A server URL is required")
        self._server_url = base_url
        self._server_is_loopback = is_loopback_host(httpx.URL(base_url).host)
        self._cancel = cancel
        self._authorization = authorization
        # No keep-alive: a pooled connection the server closed in the meantime
        # would fail a single-attempt mutation for no reason.
        self._http = httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            verify=ssl_context_for(base_url),
            limits=httpx.Limits(max_keepalive_connections=0),
        )
        self._budget_lock = threading.Lock()
        self._upload_limit_bytes: int | None = None
        self._request_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._closed = threading.Event()

    @property
    def server_url(self) -> str:
        """The normalized server base URL."""
        return self._server_url

    def close(self) -> None:
        """Cancel outstanding requests and release their connections and loop."""
        with self._request_lock:
            if self._closed.is_set():
                return
            self._closed.set()
            loop, thread = self._loop, self._thread
            if loop is None:
                return  # No request opened the transport.
            closing = asyncio.run_coroutine_threadsafe(self._close_http(), loop)
        try:
            closing.result(_CLOSE_TIMEOUT_SECONDS)
        except Exception:
            logger.warning("Speech HTTP client did not close cleanly", exc_info=True)
        finally:
            loop.call_soon_threadsafe(loop.stop)
            if thread is not None:
                thread.join(_CLOSE_TIMEOUT_SECONDS)

    async def _close_http(self) -> None:
        current = asyncio.current_task()
        pending = [task for task in asyncio.all_tasks() if task is not current]
        for task in pending:
            if not task.cancelling():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await self._http.aclose()

    def _serve_http(self, loop: asyncio.AbstractEventLoop) -> None:
        try:
            loop.run_forever()
        finally:
            loop.close()

    def _request(self, url: str, **request: Any) -> httpx.Response:
        with self._request_lock:
            self._raise_if_cancelled()
            if self._loop is None:
                loop = asyncio.new_event_loop()
                thread = threading.Thread(
                    target=self._serve_http,
                    args=(loop,),
                    name="vbot-speech-http",
                    daemon=True,
                )
                try:
                    thread.start()
                except RuntimeError as exc:
                    loop.close()
                    raise SpeechServerUnreachable("Speech HTTP worker could not start") from exc
                self._loop, self._thread = loop, thread
            future = asyncio.run_coroutine_threadsafe(self._http.post(url, **request), self._loop)
        try:
            while not future.done():
                self._raise_if_cancelled()
                concurrent.futures.wait((future,), timeout=_CANCELLATION_POLL_SECONDS)
            self._raise_if_cancelled()
            try:
                return future.result()
            except concurrent.futures.CancelledError as exc:
                raise SpeechRequestCancelled("Speech server request cancelled") from exc
        finally:
            if not future.done():
                future.cancel()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()

    # -- Operations ----------------------------------------------------------

    def speech_readiness(self) -> str | None:
        """Return ``None`` when server speech-to-text can run, else its problem code.

        Codes: ``speech_to_text_unconfigured``, ``speech_to_text_unavailable``,
        ``server_unreachable``, ``speech_to_text_readiness_failed`` (any other
        failure). Only cancellation raises.
        """
        try:
            result = self._rpc(
                "task_model.status",
                {"task_type": _SPEECH_TO_TEXT_TASK},
                error_code=ERROR_SPEECH_TO_TEXT_READINESS_FAILED,
                attempts=MAX_ATTEMPTS,
            )
        except SpeechServerError as exc:
            logger.warning("Speech-to-text readiness check failed: %s", exc)
            return exc.error_code
        configured = result.get("configured")
        usable = result.get("usable")
        if configured is False:
            return ERROR_SPEECH_TO_TEXT_UNCONFIGURED
        if usable is False:
            return ERROR_SPEECH_TO_TEXT_UNAVAILABLE
        if configured is not True or usable is not True:
            logger.warning("Speech-to-text readiness result omitted its readiness fields")
            return ERROR_SPEECH_TO_TEXT_READINESS_FAILED
        return None

    def prepare_transcription(self) -> str | None:
        """Ask the server to start loading its local speech-to-text model now.

        A best-effort hint sent when a recording starts, so a model that
        is not loaded yet loads while the user speaks. Returns the server's state
        (``loading``, ``loaded``, ``not_local``, ``unavailable``), or ``None``
        when the request failed or was cancelled. Never raises.
        """
        try:
            result = self._rpc(
                "speech.prepare_transcription",
                {},
                error_code=ERROR_TRANSCRIPTION_FAILED,
                attempts=1,
            )
        except SpeechRequestCancelled:
            return None
        except SpeechServerError as exc:
            logger.warning("Speech-to-text preparation failed: %s", exc)
            return None
        state = result.get("state")
        if state == "loading":
            logger.info("Server started loading its speech-to-text model")
        return state if isinstance(state, str) else None

    def transcribe(
        self,
        audio: bytes,
        *,
        filename: str = "recording.wav",
        media_type: str = "audio/wav",
    ) -> str:
        """Upload one recording and return its transcript (``""`` when silent).

        Failures raise with ``transcription_failed``, except an unreachable
        server (``server_unreachable``). A lost response or gateway error can
        mean that the Provider already processed the recording.
        """
        self._raise_if_cancelled()
        if (
            not self._server_is_loopback
            and media_type == "audio/wav"
            and len(audio) >= _MIN_LOSSLESS_UPLOAD_BYTES
        ):
            compressed = _compress_pcm_recording(audio, check_cancel=self._raise_if_cancelled)
            if compressed is not None:
                audio, filename, media_type = (
                    compressed,
                    f"{filename.rsplit('.', 1)[0]}.flac",
                    _WAV_TRANSPORT_MEDIA_TYPE,
                )
        response = self._post(
            _TRANSCRIBE_PATH,
            attempts=MAX_ATTEMPTS,
            timeout=inference_timeout(),
            replay_safe=False,
            files={"file": (filename, audio, media_type)},
        )
        payload = _json_object(response)
        if response.status_code != 200:
            raise SpeechServerRejected(
                ERROR_TRANSCRIPTION_FAILED,
                f"Speech transcription failed: HTTP {response.status_code}",
                status_code=response.status_code,
                rpc_code=_error_code(payload),
            )
        text = payload.get("text") if payload is not None else None
        if not isinstance(text, str):
            raise SpeechServerInvalidResponse(
                ERROR_TRANSCRIPTION_FAILED, "Speech transcription returned no text"
            )
        return text

    def upload_budget_bytes(self) -> int:
        """Return how many audio payload bytes one recording may reach.

        Derived once per client from the server's active speech upload limit:
        the limit minus the WAV header, keeping :data:`UPLOAD_SAFETY_FRACTION`
        of it. When the limit cannot be read, the server default is used, so a
        recording is never unbounded; an unreachable server is asked again on
        the next call. An explicit limit too small for PCM16 makes speech unavailable.
        """
        return self.wav_upload_budget_bytes() - WAV_HEADER_BYTES

    def wav_upload_budget_bytes(self) -> int:
        """Return a complete WAV budget, including its header and one PCM sample."""
        limit = self._get_upload_limit_bytes()
        if limit < _MIN_WAV_UPLOAD_BYTES:
            raise SpeechServerError(
                ERROR_SPEECH_TO_TEXT_UNAVAILABLE,
                "The configured speech upload limit cannot hold a WAV header and sample",
            )
        return _wav_upload_budget_for_limit(limit)

    # -- Internals -----------------------------------------------------------

    def _get_upload_limit_bytes(self) -> int:
        with self._budget_lock:
            if self._upload_limit_bytes is not None:
                return self._upload_limit_bytes
        try:
            limit = self._fetch_upload_limit_bytes()
        except SpeechServerUnreachable as exc:
            logger.warning("Speech upload limit unavailable (%s); using the default limit", exc)
            return DEFAULT_SPEECH_UPLOAD_LIMIT_BYTES
        if limit < _MIN_WAV_UPLOAD_BYTES:
            return limit  # An unusable limit may be repaired while Voice is listening.
        with self._budget_lock:
            if self._upload_limit_bytes is None:
                self._upload_limit_bytes = limit
            return self._upload_limit_bytes

    def _fetch_upload_limit_bytes(self) -> int:
        try:
            result = self._rpc(
                "settings.get_path",
                {"path": _UPLOAD_LIMIT_SETTING_PATH},
                error_code=ERROR_TRANSCRIPTION_FAILED,
                attempts=MAX_ATTEMPTS,
            )
        except SpeechServerUnreachable:
            raise
        except SpeechServerError as exc:
            logger.warning("Speech upload limit unavailable (%s); using the default limit", exc)
            return DEFAULT_SPEECH_UPLOAD_LIMIT_BYTES
        setting = result.get("setting")
        value = setting.get("value") if isinstance(setting, Mapping) else None
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            logger.warning("Speech upload limit is malformed; using the default limit")
            return DEFAULT_SPEECH_UPLOAD_LIMIT_BYTES
        return value

    def _rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        error_code: str,
        attempts: int,
        timeout: float | httpx.Timeout = RPC_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        response = self._post(
            _RPC_PATH,
            attempts=attempts,
            timeout=timeout,
            replay_safe=attempts > 1,
            json={"method": method, "params": params},
        )
        payload = _json_object(response)
        if response.status_code in RETRYABLE_STATUS_CODES:
            raise SpeechServerUnreachable(f"{method} failed: HTTP {response.status_code}")
        if payload is not None and payload.get("ok") is False:
            error = payload.get("error")
            rpc_code = error.get("code") if isinstance(error, Mapping) else None
            message = error.get("message") if isinstance(error, Mapping) else None
            rpc_code = rpc_code if isinstance(rpc_code, str) else None
            raise SpeechServerRejected(
                error_code,
                f"{method} was rejected: {message if isinstance(message, str) else rpc_code}",
                status_code=response.status_code,
                rpc_code=rpc_code,
            )
        if response.status_code != 200:
            raise SpeechServerRejected(
                error_code,
                f"{method} failed: HTTP {response.status_code}",
                status_code=response.status_code,
            )
        result = payload.get("result") if payload is not None else None
        if payload is None or payload.get("ok") is not True or not isinstance(result, dict):
            raise SpeechServerInvalidResponse(error_code, f"{method} returned an invalid response")
        return result

    def _post(
        self,
        path: str,
        *,
        attempts: int,
        timeout: float | httpx.Timeout,
        replay_safe: bool,
        **request: Any,
    ) -> httpx.Response:
        """Return the first response worth interpreting.

        A transcription may already have incurred a charge even on HTTP 502
        (the server's response for an unknown Provider outcome). Retry only
        connection setup failures and explicit pre-execution refusals.
        """
        import httpx

        url = f"{self._server_url}{path}"
        for attempt in range(attempts):
            self._raise_if_cancelled()
            last_attempt = attempt == attempts - 1
            try:
                response = self._signed_in_request(url, timeout=timeout, **request)
            except httpx.RequestError as exc:
                if last_attempt or not (
                    replay_safe
                    or isinstance(
                        exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
                    )
                ):
                    raise SpeechServerUnreachable(
                        f"{path} could not reach the server: {type(exc).__name__}"
                    ) from exc
                logger.debug("Retrying %s after %s", path, type(exc).__name__)
                self._wait_before_retry(_backoff_delay(attempt))
                continue
            if response.status_code in RETRYABLE_STATUS_CODES and not last_attempt:
                unavailable = (
                    response.status_code == 503
                    and _error_code(_json_object(response)) == "devices_unavailable"
                )
                if not replay_safe and response.status_code != 429 and not unavailable:
                    return response
                logger.debug("Retrying %s after HTTP %s", path, response.status_code)
                retry_after = retry_after_seconds(response.headers) or 0.0
                if unavailable:
                    retry_after = max(30.0, retry_after)
                self._wait_before_retry(max(_backoff_delay(attempt), retry_after))
                continue
            return response
        raise AssertionError("attempts must be at least 1")

    def _signed_in_request(self, url: str, **request: Any) -> httpx.Response:
        """Send with the current credential; after a 401 once more if a new one exists."""
        authorization = self._authorization
        if authorization is None:
            return self._request(url, **request)
        header = authorization.header(self._server_url)
        response = self._request(url, headers=_authorization_headers(header), **request)
        if response.status_code != 401 or not authorization.rejected(self._server_url, header):
            return response
        header = authorization.header(self._server_url)
        response = self._request(url, headers=_authorization_headers(header), **request)
        if response.status_code == 401:
            authorization.rejected(self._server_url, header)
        return response

    def _wait_before_retry(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while True:
            self._raise_if_cancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._closed.wait(min(remaining, _CANCELLATION_POLL_SECONDS))

    def _raise_if_cancelled(self) -> None:
        if self._cancel.is_set() or self._closed.is_set():
            raise SpeechRequestCancelled("Speech server request cancelled")


def _compress_pcm_recording(audio: bytes, *, check_cancel: Callable[[], None]) -> bytes | None:
    """Use FLAC for captured mono PCM16 when it yields a smaller upload."""
    import soundfile

    output = io.BytesIO()
    try:
        with wave.open(io.BytesIO(audio), mode="rb") as original:
            if original.getsampwidth() != 2 or original.getnchannels() != 1:
                return None
            samples = 0
            with soundfile.SoundFile(
                output,
                mode="w",
                samplerate=original.getframerate(),
                channels=1,
                subtype="PCM_16",
                format="FLAC",
                compression_level=0.4,
            ) as encoded:
                while chunk := original.readframes(8192):
                    check_cancel()
                    encoded.buffer_write(chunk, dtype="int16")
                    samples += len(chunk) // 2
            if samples == 0 or samples != original.getnframes():
                return None
    except wave.Error, EOFError, soundfile.SoundFileError:
        # Send the WAV to the server for its usual validation if the optional
        # encoding cannot use this recording.
        logger.debug("Speech upload kept WAV after FLAC preparation failed")
        return None
    result = output.getvalue()
    return result if len(result) < len(audio) else None


def _backoff_delay(attempt: int) -> float:
    """Exponential backoff with jitter, capped at :data:`MAX_BACKOFF_SECONDS`."""
    return float(min(2**attempt + random.random(), MAX_BACKOFF_SECONDS))


def _upload_budget_for_limit(limit_bytes: int) -> int:
    return max(2, int((limit_bytes - WAV_HEADER_BYTES) * UPLOAD_SAFETY_FRACTION))


def _wav_upload_budget_for_limit(limit_bytes: int) -> int:
    return WAV_HEADER_BYTES + _upload_budget_for_limit(limit_bytes)


DEFAULT_UPLOAD_BUDGET_BYTES = _upload_budget_for_limit(DEFAULT_SPEECH_UPLOAD_LIMIT_BYTES)
"""The PCM recording budget that applies while the server's own limit is unknown."""

DEFAULT_WAV_UPLOAD_BUDGET_BYTES = _wav_upload_budget_for_limit(DEFAULT_SPEECH_UPLOAD_LIMIT_BYTES)
"""The complete WAV budget that applies while the server's own limit is unknown."""


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _error_code(payload: Mapping[str, Any] | None) -> str | None:
    error = payload.get("error") if payload is not None else None
    code = error.get("code") if isinstance(error, Mapping) else None
    return code if isinstance(code, str) else None


def _authorization_headers(header: str | None) -> dict[str, str]:
    return {} if header is None else {"Authorization": header}

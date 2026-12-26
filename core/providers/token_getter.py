"""Async provider token getters for static and OAuth credentials."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable
from urllib.parse import urlparse

import httpx

from core.providers.account_catalogs import OAUTH_CATALOG_GRANT, credential_fingerprint
from core.providers.accounts import Account
from core.providers.errors import ProviderAuthError, ProviderError, ProviderRateLimitError
from core.providers.http import transport_error_cause, wrap_network_error
from core.providers.openai_subscription_auth import refreshed_openai_token_extra
from core.providers.providers import (
    MINIMAX_OAUTH_DEVICE_FLOW,
    NOUS_OAUTH_DEVICE_FLOW,
    OPENAI_CODEX_DEVICE_FLOW,
    OPENCODE_OAUTH_DEVICE_FLOW,
    XAI_OAUTH_DEVICE_FLOW,
    AuthConfig,
    OAuthConfig,
    resolve_minimax_oauth_expiry,
)
from core.providers.token_store import OAuthToken, TokenStore
from core.utils.http_status import is_retryable_status
from core.utils.logging import get_logger
from core.utils.retry import request_attempt_restarted, retry_async
from core.utils.tls import shared_ssl_context
from core.utils.workers import settle_before_cancelling

_LOGGER = get_logger("providers.token_getter")

_OAUTH_ERROR_CODE_PATTERN = re.compile(r"[a-z0-9_.:-]{1,64}")

TOKEN_EXPIRY_BUFFER_SECONDS = 30
TOKEN_EXCHANGE_FALLBACK_MINUTES = 25
GITHUB_OAUTH_TOKEN_EXTRA_KEY = "github_oauth_token"
COPILOT_API_ENDPOINT_EXTRA_KEY = "copilot_api_endpoint"
COPILOT_INTEGRATION_ID = "vscode-chat"
COPILOT_EDITOR_VERSION = "vscode/1.128.0"
NOUS_INFERENCE_INVOKE_SCOPE = "inference:invoke"
OAUTH_SCOPE_EXTRA_KEY = "oauth_scope"
ROTATING_REFRESH_DEVICE_FLOWS = frozenset(
    {
        MINIMAX_OAUTH_DEVICE_FLOW,
        NOUS_OAUTH_DEVICE_FLOW,
        OPENCODE_OAUTH_DEVICE_FLOW,
        XAI_OAUTH_DEVICE_FLOW,
    }
)
_COPILOT_API_HOST_SUFFIXES = (
    ".githubcopilot.com",
    ".ghe.com",
)
_COPILOT_PROXY_ENDPOINT_PATTERN = re.compile(r"(?:^|;)\s*proxy-ep=([^;\s]+)")


class RequestCredentialsChangedError(ProviderError):
    """The request's selected Account changed before its credentials were used."""


_CREDENTIALS_CURRENT: ContextVar[Callable[[], bool] | None] = ContextVar(
    "provider_credentials_current", default=None
)


def _check_credentials() -> None:
    current = _CREDENTIALS_CURRENT.get()
    if current is not None and not current():
        raise RequestCredentialsChangedError("Account credentials changed before dispatch")


@contextmanager
def request_credentials(current: Callable[[], bool] | None) -> Iterator[None]:
    """Guard one request, including late OAuth reads on retries, without mutating its Adapter."""
    with _CREDENTIALS_CURRENT.set(current):
        _check_credentials()
        yield


class TokenGetter(Protocol):
    """Async callable that returns the current provider auth token."""

    async def __call__(self) -> str: ...


@runtime_checkable
class RejectedTokenRefresher(Protocol):
    """Optional token-getter capability for recovering from a rejected token."""

    async def refresh_after_rejection(
        self, rejected_access_token: str, *, status_code: int, response_body: str
    ) -> str | None:
        """Refresh a recognized token rejection; return None for other auth errors."""
        ...


class OAuthRequestRecovery:
    """Recover one rejected HTTP request using its exact Account token getter.

    Record responses at the HTTP boundary, before Provider status classification,
    and run the operation (including its transient retries) through ``run``.
    Only an actual HTTP auth error recognized by the getter permits one refresh.
    Token exchange happens outside the operation's retry loop; stream consumption
    happens after it, so neither a failed exchange nor partial output is replayed.
    """

    def __init__(self, token_getter: TokenGetter, auth: AuthConfig) -> None:
        self._token_getter = token_getter
        self._auth = auth
        self._rejection: tuple[str, int, str] | None = None
        self._attempted = False

    def record_response(
        self, status_code: int, request_headers: Mapping[str, str], response_body: str = ""
    ) -> None:
        """Remember the credential and error actually returned by an HTTP request."""

        self._rejection = None
        if status_code not in {401, 403} or not self._auth.header:
            return
        value = httpx.Headers(request_headers).get(self._auth.header, "")
        if value.startswith(self._auth.prefix):
            token = value.removeprefix(self._auth.prefix)
            if token:
                self._rejection = (token, status_code, response_body)

    async def run[RequestResult](
        self, operation: Callable[[], Awaitable[RequestResult]]
    ) -> RequestResult:
        """Run with at most one rejected-token refresh for this logical request."""

        self._rejection = None
        try:
            return await operation()
        except ProviderAuthError:
            if (
                self._attempted
                or self._rejection is None
                or not isinstance(self._token_getter, RejectedTokenRefresher)
            ):
                raise
            self._attempted = True
            rejected_token, status_code, response_body = self._rejection
            self._rejection = None
            refreshed = await self._token_getter.refresh_after_rejection(
                rejected_token, status_code=status_code, response_body=response_body
            )
            if refreshed is None:
                raise
            request_attempt_restarted()
            return await operation()


class StaticTokenGetter:
    """Token getter for static API-key credentials."""

    def __init__(self, token: str) -> None:
        self._token = token

    async def __call__(self) -> str:
        """Return the configured static token."""

        return self._token


class OAuthTokenGetter:
    """Token getter that refreshes stored OAuth Provider tokens when needed."""

    def __init__(
        self,
        token_store: TokenStore,
        account: Account,
        oauth_config: OAuthConfig,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token_store = token_store
        self._account = account
        self._oauth_config = oauth_config
        self._client = client
        self._lock = token_store.refresh_lock(account)

    async def __call__(self) -> str:
        """Return a valid OAuth-backed API token, refreshing when needed."""

        return await self._access_token()

    async def _access_token(self, rejected: str | None = None) -> str:
        async with self._lock:
            token = await self._token_store.load_async(self._account)
            _check_credentials()
            if token is None:
                if rejected is None:
                    _LOGGER.warning(
                        "No usable OAuth token (provider=%s connection=%s) — reconnect required",
                        self._account.provider_id,
                        self._account.local_connection_id,
                    )
                raise ProviderAuthError("No OAuth token — please connect this provider first")
            if token.access_token != rejected and not _is_expiring(token):
                return token.access_token
            refreshed = await self._refresh_token(token)
            _check_credentials()
            return refreshed

    async def refresh_after_rejection(
        self, rejected_access_token: str, *, status_code: int, response_body: str
    ) -> str | None:
        """Renew recognized token rejections, including xAI's token-specific 403.

        The OAuth flow owns its rejection vocabulary as well as its exchange.
        An ordinary permission/entitlement error cannot mutate stored tokens.
        """

        if status_code != 401:
            if status_code != 403 or self._oauth_config.device_flow != XAI_OAUTH_DEVICE_FLOW:
                return None
            try:
                payload = json.loads(response_body)
            except ValueError:
                return None
            if (
                not isinstance(payload, dict)
                or payload.get("code") != "unauthenticated:bad-credentials"
            ):
                return None

        return await self._access_token(rejected_access_token)

    async def _refresh_token(self, token: OAuthToken) -> str:
        token_exchange_url = self._oauth_config.token_exchange_url
        github_oauth_token = token.extra.get(GITHUB_OAUTH_TOKEN_EXTRA_KEY)
        if token_exchange_url and github_oauth_token:
            return await self._refresh_token_exchange(token, token_exchange_url, github_oauth_token)
        if token.refresh_token:
            refresh = self._refresh_oauth_token(token, token.refresh_token)
            if self._oauth_config.device_flow in ROTATING_REFRESH_DEVICE_FLOWS:
                # The server may have spent the old grant before its response arrives.
                # Keep the Account lock through the response and its publication.
                return await settle_before_cancelling(refresh)
            return await refresh
        _LOGGER.warning(
            "OAuth token expired with no refresh path (provider=%s connection=%s) — "
            "reconnect required",
            self._account.provider_id,
            self._account.local_connection_id,
        )
        raise ProviderAuthError("OAuth token expired — please reconnect")

    async def _refresh_token_exchange(
        self,
        token: OAuthToken,
        token_exchange_url: str,
        github_oauth_token: str,
    ) -> str:
        now = datetime.now(UTC)
        try:
            data = await retry_async(
                self._exchange_token,
                token_exchange_url,
                github_oauth_token,
            )
        except ProviderError as exc:
            self._log_refresh_failure(exc)
            raise
        try:
            expires_at = _parse_token_expiry(data.get("expires_at"))
        except OverflowError:
            # A valid ISO value can overflow during UTC conversion. A refresh
            # still publishes the replacement token using its fallback lifetime.
            expires_at = None
        exchanged = _decode_copilot_token(
            data,
            github_oauth_token,
            expires_at=expires_at or now + timedelta(minutes=TOKEN_EXCHANGE_FALLBACK_MINUTES),
        )
        refreshed_token = replace(
            exchanged,
            refresh_token=token.refresh_token,
            extra={**token.extra, **exchanged.extra},
        )
        return await settle_before_cancelling(self._save_refreshed_token(token, refreshed_token))

    async def _refresh_oauth_token(self, token: OAuthToken, stored_refresh_token: str) -> str:
        now = datetime.now(UTC)
        try:
            if self._oauth_config.device_flow in ROTATING_REFRESH_DEVICE_FLOWS:
                # These providers rotate refresh tokens. Retrying a POST after
                # an ambiguous transport failure can replay the retired token,
                # whose auth rejection would then clear the stored login.
                response_data = await self._post_refresh_token(stored_refresh_token)
            else:
                response_data = await retry_async(self._post_refresh_token, stored_refresh_token)
            if self._oauth_config.device_flow == MINIMAX_OAUTH_DEVICE_FLOW:
                status = response_data.get("status")
                if status == "error":
                    raise ProviderAuthError("OAuth token refresh failed — please reconnect")
                if status != "success":
                    raise ProviderError(
                        "OAuth token endpoint response did not contain a valid status",
                        retryable=False,
                    )
            access_token = _required_token_string(response_data.get("access_token"))
            refresh_token = response_data.get("refresh_token")
            if refresh_token is not None and (
                not isinstance(refresh_token, str) or not refresh_token
            ):
                raise ProviderError(
                    "OAuth token endpoint response contained an unusable refresh token",
                    retryable=False,
                )
            extra = dict(token.extra)
            if self._oauth_config.device_flow == OPENCODE_OAUTH_DEVICE_FLOW:
                extra.setdefault(OAUTH_CATALOG_GRANT, credential_fingerprint(token.access_token))
            if self._oauth_config.device_flow == NOUS_OAUTH_DEVICE_FLOW:
                validate_nous_oauth_scope(response_data, self._oauth_config.scopes)
                extra[OAUTH_SCOPE_EXTRA_KEY] = oauth_scope_value(
                    response_data, self._oauth_config.scopes
                )
            if self._oauth_config.device_flow == OPENAI_CODEX_DEVICE_FLOW:
                extra = refreshed_openai_token_extra(token.access_token, token.extra, access_token)
            if self._oauth_config.device_flow == MINIMAX_OAUTH_DEVICE_FLOW:
                try:
                    expires_at = resolve_minimax_oauth_expiry(
                        response_data.get("expired_in"), now=now
                    )
                except ValueError as exc:
                    raise ProviderAuthError(
                        "OAuth token refresh failed — please reconnect"
                    ) from exc
            else:
                expires_at = _parse_oauth_expiry(response_data, now)
            refreshed_token = OAuthToken(
                access_token=access_token,
                refresh_token=refresh_token or stored_refresh_token,
                expires_at=expires_at,
                extra=extra,
            )
        except ProviderError as exc:
            # Only a definite rejection quarantines the login; a server error or
            # an inconclusive auth failure leaves the refresh token untouched.
            if (
                isinstance(exc, ProviderAuthError)
                and not isinstance(exc, _InconclusiveRejectionError)
                and self._oauth_config.device_flow in ROTATING_REFRESH_DEVICE_FLOWS
            ):
                await self._token_store.replace_if_current_async(self._account, token, None)
            self._log_refresh_failure(exc)
            raise
        return await settle_before_cancelling(self._save_refreshed_token(token, refreshed_token))

    async def _save_refreshed_token(self, original: OAuthToken, refreshed: OAuthToken) -> str:
        if not await self._token_store.replace_if_current_async(self._account, original, refreshed):
            current = await self._token_store.load_async(self._account)
            if current is not None and not _is_expiring(current):
                return current.access_token
            raise ProviderAuthError(
                "OAuth credentials changed during refresh; retry with the current Connection"
            )
        self._log_refresh_success()
        return refreshed.access_token

    def _log_refresh_success(self) -> None:
        # Routine and frequent: only a failed refresh reaches the INFO log.
        _LOGGER.debug(
            "Refreshed OAuth token (provider=%s connection=%s)",
            self._account.provider_id,
            self._account.local_connection_id,
        )

    def _log_refresh_failure(self, exc: Exception) -> None:
        _LOGGER.warning(
            "OAuth token refresh failed (provider=%s connection=%s): %s",
            self._account.provider_id,
            self._account.local_connection_id,
            exc,
        )

    def _refresh_client(self) -> httpx.AsyncClient | nullcontext[httpx.AsyncClient]:
        if self._client is not None:
            return nullcontext(self._client)
        return httpx.AsyncClient(timeout=60.0, verify=shared_ssl_context())

    async def _exchange_token(
        self, token_exchange_url: str, github_oauth_token: str
    ) -> dict[str, object]:
        async with self._refresh_client() as client:
            try:
                response = await _request_copilot_token(
                    client, token_exchange_url, github_oauth_token
                )
            except httpx.TransportError as exc:
                raise wrap_network_error(exc) from transport_error_cause(exc)

        _classify_token_exchange_status(response.status_code, response.text)
        return _token_response_object(response)

    async def _post_refresh_token(self, refresh_token: str) -> dict[str, object]:
        async with self._refresh_client() as client:
            try:
                data: dict[str, object] = {
                    "grant_type": "refresh_token",
                    "client_id": self._oauth_config.client_id,
                }
                headers = {"Accept": "application/json"}
                if self._oauth_config.device_flow == NOUS_OAUTH_DEVICE_FLOW:
                    headers["x-nous-refresh-token"] = refresh_token
                elif self._oauth_config.device_flow == OPENCODE_OAUTH_DEVICE_FLOW:
                    response = await client.post(
                        self._oauth_config.token_url,
                        json={**data, "refresh_token": refresh_token},
                        headers=headers,
                    )
                else:
                    data["refresh_token"] = refresh_token
                if self._oauth_config.device_flow != OPENCODE_OAUTH_DEVICE_FLOW:
                    response = await client.post(
                        self._oauth_config.token_url,
                        data=data,
                        headers=headers,
                    )
            except httpx.TransportError as exc:
                raise wrap_network_error(exc) from transport_error_cause(exc)

        if self._oauth_config.device_flow == NOUS_OAUTH_DEVICE_FLOW:
            _classify_nous_refresh_status(response.status_code, response.text)
        else:
            _classify_token_exchange_status(response.status_code, response.text)
        return _token_response_object(response)


def _is_expiring(token: OAuthToken) -> bool:
    if token.expires_at is None:
        return False
    expiry_threshold = datetime.now(UTC) + timedelta(seconds=TOKEN_EXPIRY_BUFFER_SECONDS)
    return token.expires_at <= expiry_threshold


def _parse_token_expiry(value: object) -> datetime | None:
    """Parse an absolute Unix or ISO timestamp without imposing a fallback lifetime."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float) or (isinstance(value, str) and value.isdecimal()):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC)
        except OverflowError, OSError, ValueError:
            return None
    if not isinstance(value, str) or not value:
        return None
    return _iso_expiry(value)


def _iso_expiry(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_oauth_expiry(data: dict[str, object], now: datetime) -> datetime:
    expires_at = data.get("expires_at")
    if isinstance(expires_at, str) and expires_at:
        try:
            if parsed := _iso_expiry(expires_at):
                return parsed
        except OverflowError:
            pass

    expires_in = data.get("expires_in")
    if isinstance(expires_in, bool):
        expires_in = None
    if isinstance(expires_in, int) or (isinstance(expires_in, str) and expires_in.isdecimal()):
        try:
            return now + timedelta(seconds=int(expires_in))
        except OverflowError, ValueError:
            pass
    return now + timedelta(minutes=TOKEN_EXCHANGE_FALLBACK_MINUTES)


def _token_response_object(response: httpx.Response) -> dict[str, object]:
    """Decode a successful token-endpoint reply without leaking parser errors.

    A non-JSON or non-object 2xx body is malformed Provider output:
    non-retryable and not an authentication failure, so a rotating Account
    token is not quarantined because of it.
    """

    try:
        data = response.json()
    except ValueError as exc:
        raise ProviderError(
            f"OAuth token endpoint sent a malformed JSON response (HTTP {response.status_code})",
            retryable=False,
        ) from exc
    if not isinstance(data, dict):
        raise ProviderError(
            "OAuth token endpoint response must be a JSON object",
            retryable=False,
        )
    return data


def _required_token_string(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ProviderError(
            "OAuth token endpoint response did not contain a usable access token",
            retryable=False,
        )
    return value


def _oauth_scope_tokens(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return tuple(token for token in value.split() if token)
    if isinstance(value, list) and all(isinstance(token, str) for token in value):
        return tuple(token for token in value if token)
    return ()


def oauth_scope_value(data: dict[str, object], requested_scopes: list[str]) -> str:
    """Return the advertised OAuth scope, or the exact requested scope."""

    advertised = _oauth_scope_tokens(data.get("scope"))
    return " ".join(advertised or tuple(requested_scopes))


def validate_nous_oauth_scope(data: dict[str, object], requested_scopes: list[str]) -> None:
    """Reject a Nous token response that explicitly lacks inference access."""

    advertised = _oauth_scope_tokens(data.get("scope"))
    if advertised and NOUS_INFERENCE_INVOKE_SCOPE not in advertised:
        raise ProviderAuthError(
            "Nous Portal login did not grant inference access — please reconnect"
        )
    if NOUS_INFERENCE_INVOKE_SCOPE not in requested_scopes:
        raise ProviderAuthError("Nous Portal connection is missing the inference scope")


class _InconclusiveRejectionError(ProviderAuthError):
    """A token-endpoint authentication failure that does not prove the login dead.

    Callers see an ordinary ``ProviderAuthError``; rotating flows keep the stored
    login for it, because deleting it costs a full device re-login.
    """


def _classify_nous_refresh_status(status_code: int, response_body: str) -> None:
    if status_code < 400:
        return
    normalized = response_body.casefold()
    if "refresh_token_reused" in normalized or "reuse detected" in normalized:
        raise ProviderAuthError(
            "Nous Portal detected refresh-token reuse and revoked this login — reconnect"
        )
    _classify_token_exchange_status(status_code, response_body)


def _classify_token_exchange_status(status_code: int, response_body: str) -> None:
    """Raise the error a failed token-endpoint status stands for.

    Only a client error carrying the RFC 6749 ``invalid_grant`` code proves the
    refresh token unusable and raises a plain ``ProviderAuthError``. Server-side
    failures raise non-auth errors, and every other client error (a WAF page, a
    bare 401, ``invalid_client``, ...) is an ``_InconclusiveRejectionError`` that
    rotating flows must not treat as a dead login.
    """

    if status_code < 400:
        return
    # Token endpoints may echo credentials or account details in their error
    # bodies, so messages and logs carry only the status and the error code.
    error_code, detail = oauth_failure_details(status_code, response_body)
    if status_code == 429:
        raise ProviderRateLimitError(f"OAuth token refresh rate limited ({detail})")
    # OAuth token exchange is a non-idempotent POST: authorization codes are
    # single-use, so a 500 (possibly already-consumed code, often deterministic)
    # must not be blindly retried.
    if is_retryable_status(status_code, idempotent=False):
        raise ProviderError(f"OAuth token endpoint unavailable ({detail})", retryable=True)
    if status_code >= 500 or status_code == 408:
        # A server-side failure (including CDN 52x pages) says nothing about the
        # credential: neither an authentication error nor a reason to reconnect.
        raise ProviderError(f"OAuth token endpoint failed ({detail})", retryable=False)
    message = f"OAuth token refresh failed ({detail}) — please reconnect"
    if error_code == "invalid_grant":
        raise ProviderAuthError(message)
    raise _InconclusiveRejectionError(message)


def oauth_failure_details(status_code: int, response_body: str) -> tuple[str | None, str]:
    """Return the validated OAuth error code and a safe diagnostic for login and refresh."""

    code = _oauth_error_code(response_body)
    return code, f"HTTP {status_code}, {code}" if code else f"HTTP {status_code}"


def _oauth_error_code(response_body: str) -> str | None:
    """Return the OAuth endpoint's ``error`` code, or ``None``.

    Reads the RFC 6749 string ``error`` member, or ``error.code`` when a
    Provider nests its error object. Only a short lowercase code matching
    ``_OAUTH_ERROR_CODE_PATTERN`` survives; ``error_description`` and all other
    body text are dropped.
    """

    try:
        payload = json.loads(response_body)
    except ValueError, RecursionError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        error = error.get("code")
    if isinstance(error, str) and _OAUTH_ERROR_CODE_PATTERN.fullmatch(error):
        return error
    return None


async def _request_copilot_token(
    client: httpx.AsyncClient,
    token_exchange_url: str,
    github_oauth_token: str,
) -> httpx.Response:
    """Issue one exchange GET. Login and refresh classify failed statuses separately."""
    return await client.get(
        token_exchange_url,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {github_oauth_token}",
            "Copilot-Integration-Id": COPILOT_INTEGRATION_ID,
            "Editor-Version": COPILOT_EDITOR_VERSION,
        },
    )


def _decode_copilot_token(
    data: dict[str, object], github_oauth_token: str, *, expires_at: datetime
) -> OAuthToken:
    """Validate the successful exchange before either caller can persist credentials."""
    access_token = _required_token_string(data.get("token"))
    return OAuthToken(
        access_token=access_token,
        expires_at=expires_at,
        extra=copilot_token_extra(data, github_oauth_token, access_token),
    )


def copilot_token_extra(
    response_data: dict[str, object],
    github_oauth_token: str,
    copilot_api_token: str,
) -> dict[str, str]:
    """Return the safe persisted metadata from one Copilot token exchange."""

    extra = {GITHUB_OAUTH_TOKEN_EXTRA_KEY: github_oauth_token}
    api_endpoint = _copilot_api_endpoint(response_data, copilot_api_token)
    if api_endpoint is not None:
        extra[COPILOT_API_ENDPOINT_EXTRA_KEY] = api_endpoint
    return extra


def _copilot_api_endpoint(
    response_data: dict[str, object],
    copilot_api_token: str,
) -> str | None:
    endpoints = response_data.get("endpoints")
    if isinstance(endpoints, dict):
        api_endpoint = _validated_copilot_api_endpoint(endpoints.get("api"))
        if api_endpoint is not None:
            return api_endpoint

    proxy_match = _COPILOT_PROXY_ENDPOINT_PATTERN.search(copilot_api_token)
    if proxy_match is None:
        return None
    proxy_endpoint = proxy_match.group(1).strip().rstrip("/")
    parsed_proxy = urlparse(
        proxy_endpoint if "://" in proxy_endpoint else f"https://{proxy_endpoint}"
    )
    proxy_host = (parsed_proxy.hostname or "").lower()
    if proxy_host.startswith("proxy."):
        proxy_host = f"api.{proxy_host.removeprefix('proxy.')}"
    return _validated_copilot_api_endpoint(f"https://{proxy_host}")


def _validated_copilot_api_endpoint(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    endpoint = value.strip().rstrip("/")
    parsed = urlparse(endpoint)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        return None
    if host == "api.githubcopilot.com" or host.endswith(_COPILOT_API_HOST_SUFFIXES):
        return endpoint
    return None

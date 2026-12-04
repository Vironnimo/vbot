"""HTTP clients for configured Web Search and extraction services."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import TYPE_CHECKING

import httpx

from core.utils.tls import shared_ssl_context

if TYPE_CHECKING:
    from core.providers.http import ProviderHTTPTransports


def open_vendor_client(
    *,
    pools: ProviderHTTPTransports | None,
    service: str,
    provider: str,
    request_headers: Mapping[str, str] | None,
    timeout: httpx.Timeout,
    headers: Mapping[str, str] | None = None,
) -> httpx.AsyncClient:
    """Share connections only, with one cookie jar per Tool call."""
    transport = None
    if pools is not None:
        # A credential change must not reuse the previous account's socket. Keep
        # the pool identity separate from the request and its raw credentials.
        key = hashlib.sha256(repr(sorted((request_headers or {}).items())).encode()).hexdigest()
        transport = pools.scope(service, provider, key).borrow()
    return httpx.AsyncClient(
        headers=headers,
        timeout=timeout,
        verify=shared_ssl_context(),
        follow_redirects=False,
        transport=transport,
    )

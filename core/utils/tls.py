"""Process-wide TLS verification contexts for outbound HTTP clients.

Constructing an ``httpx`` client without an explicit ``verify`` context builds
a fresh ``ssl.SSLContext`` and parses the complete CA bundle: 150-250 ms of
blocking work per client on Windows. Provider Adapters, OAuth refreshes, and
HTTP-calling Tools construct clients on the Event Loop, so under concurrent
Runs that work serialized every Agent behind it.

Every outbound ``httpx`` client and transport in the server therefore passes
``verify=shared_ssl_context()``, and so do the ``httpx2`` clients of the MCP
SDK. The context carries httpx's default verification (certifi bundle, or
``SSL_CERT_FILE``/``SSL_CERT_DIR`` from the environment) plus the operating
system's trusted CAs (``load_default_certs``: the Windows ROOT and CA stores,
OpenSSL's default paths elsewhere), so servers behind a private CA the system
trusts verify too. It is built once per process; the system store adds about
25 ms to that build and nothing per handshake. ``truststore`` (httpx2's
default) is not used: it switches the shared context to unverified for the
duration of each handshake, which races across threads.

httpcore and httpcore2 set the ALPN list on the context before every
handshake. HTTP/2-capable clients share a separate context so concurrent
handshakes always advertise the protocols their own clients enabled.

httpx also imports its connection stack lazily: the first client imports
httpcore, h11 and anyio, and the first request anyio's asyncio backend. On a
cold start that took 380 ms on the Event Loop at the first Run, so the startup
prewarm imports them too.

Short-lived processes that only talk plain HTTP, such as the CLI talking to its
local server, would pay the CA parsing for nothing: ``ssl_context_for(url)``
gives a plain ``http://`` URL a context without trust anchors. It costs no CA
parsing and fails closed: should a request through it ever reach a TLS
handshake, no certificate verifies. Every other URL gets the shared context.
"""

from __future__ import annotations

import importlib
import ssl
import sys
import threading

_lock = threading.Lock()
_contexts: dict[bool, ssl.SSLContext] = {}
_plain_http_context: ssl.SSLContext | None = None
# What httpx imports on its first client and first request.
_LAZY_TRANSPORT_MODULES = ("httpcore", "anyio._backends._asyncio", "h2.connection")


def shared_ssl_context(*, http2: bool = False) -> ssl.SSLContext:
    """Return the shared verified context for one HTTP protocol configuration."""
    context = _contexts.get(http2)
    if context is not None:
        return context
    with _lock:
        context = _contexts.get(http2)
        if context is None:
            import httpx

            context = httpx.create_ssl_context()
            context.load_default_certs(ssl.Purpose.SERVER_AUTH)
            _contexts[http2] = context
        return context


def ssl_context_for(url: str) -> ssl.SSLContext:
    """Return the context a client for ``url`` verifies with, without CA parsing for HTTP.

    A plain ``http://`` URL gets a client context with certificate and hostname
    verification on but no trust anchors; any other URL gets ``shared_ssl_context()``.
    """
    global _plain_http_context
    if not url.lower().startswith("http://"):
        return shared_ssl_context()
    context = _plain_http_context
    if context is None:
        # PROTOCOL_TLS_CLIENT requires a certificate and checks the hostname; with
        # no CA loaded, no certificate can verify. A racing duplicate is harmless.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        _plain_http_context = context
    return context


def prewarm_outbound_http() -> None:
    """Build the shared context and import httpx's lazy modules on a daemon thread.

    CA parsing and import file access release the GIL, so warming at startup
    keeps the first outbound client and request from paying either on the Event
    Loop. A client created while the thread still runs waits only for the rest.
    """
    if len(_contexts) == 2 and all(module in sys.modules for module in _LAZY_TRANSPORT_MODULES):
        return
    threading.Thread(
        target=_prewarm,
        name="vbot-http-prewarm",
        daemon=True,
    ).start()


def _prewarm() -> None:
    shared_ssl_context()
    shared_ssl_context(http2=True)
    for module in _LAZY_TRANSPORT_MODULES:
        importlib.import_module(module)

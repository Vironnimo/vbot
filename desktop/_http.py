"""Desktop-owned HTTP initialization shared by server probes and speech clients.

Keep the existing httpx verification policy with ``trust_env=False``: its
certificate bundle, without proxy or certificate overrides from the environment.
Only the verified TLS context is shared; callers still own their connections,
timeouts, retries and cancellation. Desktop never imports the server's TLS owner.
"""

from __future__ import annotations

import importlib
import logging
import math
import ssl
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

_lock = threading.Lock()
_context: ssl.SSLContext | None = None
_plain_http_context: ssl.SSLContext | None = None
_logger = logging.getLogger("vbot.desktop.http")


def shared_ssl_context() -> ssl.SSLContext:
    """Return one verified context, including when clients start concurrently."""
    global _context
    context = _context
    if context is not None:
        return context
    with _lock:
        if _context is None:
            import httpx

            _context = httpx.create_ssl_context(trust_env=False)
        return _context


def ssl_context_for(url: str) -> ssl.SSLContext:
    """Plain HTTP needs no trust anchors. An unexpected TLS handshake still fails closed."""
    global _plain_http_context
    if not url.lower().startswith("http://"):
        return shared_ssl_context()
    if _plain_http_context is None:
        _plain_http_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return _plain_http_context


def retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    """The HTTP retry hint, as seconds or an HTTP date; invalid hints are ignored."""
    raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            deadline = parsedate_to_datetime(raw)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=UTC)
            seconds = (deadline - datetime.now(UTC)).total_seconds()
        except TypeError, ValueError, OverflowError:
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


def prewarm_outbound_http() -> None:
    """Prepare lazy transports once the window is visible, ahead of the first dictation."""
    try:
        threading.Thread(target=_prewarm, name="vbot-desktop-http-prewarm", daemon=True).start()
    except RuntimeError:
        _logger.warning("Desktop HTTP preparation could not start", exc_info=True)


def _prewarm() -> None:
    try:
        # httpx otherwise imports these on the first client and async request.
        importlib.import_module("httpcore")
        importlib.import_module("anyio._backends._asyncio")
    except Exception:
        # A later client still reports the actual failure and may retry creation.
        _logger.warning("Desktop HTTP preparation failed", exc_info=True)

"""Sensitive-data redaction utilities for debug traces.

Redacts credentials, secrets, and identifying values (Provider Account
ids, organization ids, cookies) from provider wire captures before they
are written to disk. The rules use whole words in header names and URL query
parameters. URL userinfo is always redacted in full.

Free-text redaction inside string values is intentionally out of scope —
only structured credentials and keys are checked.
"""

from __future__ import annotations

from urllib.parse import quote, unquote_plus, urlparse, urlunparse

# Header/keyword fragments that trigger redaction when they appear as
# a whole word inside a header name or query-param name:
# credential-like words plus identifying words (``chatgpt-account-id``,
# ``openai-organization``, ``cookie``/``set-cookie``, ``account_id``).
_SENSITIVE_WORDS = {
    "authorization",
    "apikey",
    "token",
    "secret",
    "key",
    "password",
    "credential",
    "account",
    "organization",
    "cookie",
}

_REDACTED = "[REDACTED]"


def redact_error(error: BaseException) -> dict[str, str]:
    """Snapshot a failure without allowing diagnostics to replace the original error."""
    import httpx

    # Protocol diagnostics can quote an entire malformed HTTP header.
    try:
        message = _REDACTED if isinstance(error, httpx.ProtocolError) else str(error)
    except BaseException:
        # Even an exception's formatting hook can fail during cancellation.
        message = _REDACTED
    return {"type": type(error).__name__, "message": message}


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    """Return a copy of *headers* with sensitive values replaced.

    A header is sensitive when its name contains any of the sensitive
    words, including ``Authorization`` in ``Proxy-Authorization``.

    Whole-word matching splits on hyphens, underscores, and dots so
    that ``x-api-key``, ``x_token_header``, ``auth.token``,
    ``chatgpt-account-id``, and ``set-cookie`` all match while
    ``donkey`` and ``accounting`` do not.
    """
    return {
        name: _REDACTED if _is_sensitive_key(name) else value for name, value in headers.items()
    }


def redact_url(url: str) -> str:
    """Return *url* with credentials and sensitive query-parameter values redacted.

    Query-parameter names are checked against the same rules as header
    names (see :func:`redact_headers`). If the URL cannot be parsed it
    is redacted in full, since its query cannot be checked safely.
    """
    try:
        parsed = urlparse(url)
    except Exception:
        return _REDACTED

    if "@" in parsed.netloc:
        host = parsed.netloc.rsplit("@", 1)[1]
        parsed = parsed._replace(netloc=f"{quote(_REDACTED, safe='')}@{host}")
        url = urlunparse(parsed)

    if not parsed.query:
        return url

    # Decode only names for matching. Regrouping or re-encoding the query
    # changes the wire order of repeated keys, bare flags and escaped bytes.
    fields = parsed.query.split("&")
    for index, field in enumerate(fields):
        name = field.partition("=")[0]
        if _is_sensitive_key(unquote_plus(name)):
            fields[index] = f"{name}={quote(_REDACTED, safe='')}"
    query = "&".join(fields)
    return url if query == parsed.query else urlunparse(parsed._replace(query=query))


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _is_sensitive_key(key: str) -> bool:
    """Return ``True`` when *key* matches a sensitive pattern."""
    lower = key.lower()
    parts = lower.replace("_", "-").replace(".", "-").split("-")
    return any(part in _SENSITIVE_WORDS for part in parts)

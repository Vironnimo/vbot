"""Content fingerprints for exact continuation of stateful Provider requests."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any

_LARGE_STRING_CHARS = 4 * 1024


def string_digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()


def json_digest(value: Any, cached_digest: Callable[[str], bytes] | None = None) -> bytes:
    """Hash a JSON value ignoring only object member order, without rendering it."""
    digest = hashlib.sha256()
    _feed_json(digest.update, value, cached_digest)
    return digest.digest()


def _feed_json(
    feed: Callable[[bytes], object], value: Any, cached_digest: Callable[[str], bytes] | None
) -> None:
    """Feed one JSON value, every part tagged and strings length-prefixed.

    Small strings go in as their UTF-8 bytes without escaping. Large strings
    go in as a separate type tag and their own SHA-256 digest.
    """
    if isinstance(value, str):
        if len(value) >= _LARGE_STRING_CHARS:
            feed(b"S")
            feed(
                cached_digest(value)
                if cached_digest is not None and type(value) is str
                else string_digest(value)
            )
        else:
            data = value.encode("utf-8", "surrogatepass")
            feed(b"s%d:" % len(data))
            feed(data)
    elif value is None:
        feed(b"n")
    elif value is True:
        feed(b"t")
    elif value is False:
        feed(b"f")
    elif isinstance(value, int):
        feed(b"i%d;" % value)
    elif isinstance(value, float):
        feed(b"d%s;" % float.__repr__(value).encode("ascii"))
    elif isinstance(value, dict):
        feed(b"{%d:" % len(value))
        for key in sorted(value, key=str):
            _feed_json(feed, key, cached_digest)
            _feed_json(feed, value[key], cached_digest)
    elif isinstance(value, list | tuple):
        feed(b"[%d:" % len(value))
        for element in value:
            _feed_json(feed, element, cached_digest)
    else:
        raise TypeError(f"Request value of type {type(value).__name__} is not JSON")

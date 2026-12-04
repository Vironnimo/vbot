"""A byte-bounded memo for one owner's immutable text transformations."""

from __future__ import annotations

import sys
from collections.abc import Callable


class TextMemo[Result: (bool, str)]:
    """Reuse exact plain strings, preserving the prefix across repeated scans."""

    def __init__(
        self,
        transform: Callable[[str], Result],
        *,
        byte_limit: int,
        cacheable: Callable[[str], bool] | None = None,
    ) -> None:
        self._transform: Callable[[str], Result] = transform
        self._cacheable = cacheable
        self._byte_limit = byte_limit
        self._bytes = 0
        self._items: dict[int, tuple[str, Result]] = {}

    def __call__(self, text: str) -> Result:
        # A str subclass can carry mutable provenance alongside its characters.
        if type(text) is not str:
            return self._transform(text)
        key = id(text)
        if (cached := self._items.get(key)) is not None:
            return cached[1]
        projected = self._transform(text)
        if self._cacheable is not None and not self._cacheable(text):
            return projected
        size = sys.getsizeof(text) + 128
        if projected is not text:
            size += sys.getsizeof(projected)
        if self._bytes + size <= self._byte_limit:
            self._items[key] = (text, projected)
            self._bytes += size
        return projected

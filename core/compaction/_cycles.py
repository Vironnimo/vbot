"""Tool-cycle safety shared by canonical Tail and request-overflow scans."""

from collections import Counter
from collections.abc import Iterable
from typing import Any


class ToolCycleSuffix:
    """Validate one suffix while visiting its messages from newest to oldest.

    Results accumulate until the preceding Assistant declares exactly those
    Call ids, including repeated occurrences in older history. Extra Results
    or an incomplete cycle make every earlier cut unsafe. Callers stop at the
    first refusal and own metadata filtering and which valid messages may start
    their Tail or User exchange.
    """

    def __init__(self) -> None:
        self._results: Counter[Any] = Counter()

    def accepts(
        self, role: str | None, *, call_ids: Iterable[Any] = (), result_id: Any = None
    ) -> bool:
        if role == "tool":
            self._results[result_id] += 1
            return True
        if role == "assistant":
            if Counter(call_ids) != self._results:
                return False
            self._results.clear()
            return True
        return not self._results

"""Which function caused a database transaction, for the measurements' sources.

Most stores reach the kernel through a few shared methods, so the transaction
alone says nothing about the work it served. The name comes from the code that
is running: the nearest calling function outside the database plumbing.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from functools import partial
from typing import Any

# A module whose functions only forward transactions for other modules sets
# this global, so that its callers are named instead.
FORWARDER_MARK = "__forwards_database_calls__"
_FORWARDING_MODULES = frozenset({"contextlib", "functools"})
# Behind these the caller runs elsewhere; the operation itself is named instead.
_HAND_OFF_PACKAGES = frozenset({"asyncio", "concurrent", "contextvars", "threading"})
_HAND_OFF_MODULES = frozenset({"core.utils.workers", "core.utils._daemon_executor"})
_MAX_FRAMES = 24
_CACHE_LIMIT = 4096
_UNKNOWN = "unknown"
_HAND_OFF = ""

# (file, qualified name) -> source, None for plumbing, _HAND_OFF where the walk ends.
_SOURCES: dict[tuple[str, str], str | None] = {}


def transaction_source(operation: Callable[..., Any] | None = None) -> str:
    """Return the dotted name of the function that opened this transaction.

    Runs for every transaction: a few frames and one dictionary lookup each.
    ``operation`` names the work when a worker thread runs it on its own.
    """
    frame = sys._getframe(1)  # noqa: SLF001 - the running code names its caller.
    for _ in range(_MAX_FRAMES):
        code = frame.f_code
        key = (code.co_filename, code.co_qualname)
        try:
            source = _SOURCES[key]
        except KeyError:
            source = _classify(str(frame.f_globals.get("__name__", "")), frame.f_globals, key[1])
            if len(_SOURCES) < _CACHE_LIMIT:
                _SOURCES[key] = source
        if source:
            return source
        if source == _HAND_OFF or frame.f_back is None:
            break
        frame = frame.f_back
    return _operation_source(operation)


def _classify(module: str, module_globals: dict[str, Any], qualname: str) -> str | None:
    if module.partition(".")[0] in _HAND_OFF_PACKAGES or module in _HAND_OFF_MODULES:
        return _HAND_OFF
    if (
        module in _FORWARDING_MODULES
        or module.startswith("core.database.")
        or module_globals.get(FORWARDER_MARK)
    ):
        return None
    return _source_name(module, qualname)


def _operation_source(operation: Callable[..., Any] | None) -> str:
    while isinstance(operation, partial):
        operation = operation.func
    qualname = getattr(operation, "__qualname__", None)
    if qualname is None:
        return _UNKNOWN
    return _source_name(str(getattr(operation, "__module__", "")), qualname)


def _source_name(module: str, qualname: str) -> str:
    # Callbacks and comprehensions belong to the function that defines them.
    return f"{module}.{qualname.partition('.<locals>')[0]}"

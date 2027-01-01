"""Measurement-only identities of child processes started by vBot."""

from __future__ import annotations

from collections.abc import Callable
from threading import Lock
from typing import Literal

type ProcessRole = Literal["embedding", "mcp", "shell"]

# The sampler prunes exited processes. Keep a bound even with no monitor
# (for example a synchronous Runtime), and never hold a process or its owner.
_MAX_ROOTS = 4096
_ROOTS: dict[tuple[int, float], ProcessRole] = {}
_LOCK = Lock()


def _creation_time(pid: int) -> float | None:
    import psutil  # type: ignore[import-untyped]

    try:
        return float(psutil.Process(pid).create_time())
    except psutil.Error, OSError, ValueError, AttributeError:
        # A fast child can already be gone or inaccessible. Never classify
        # a later holder of its PID using a PID-only fallback.
        return None


def record_process(pid: int, role: ProcessRole) -> None:
    """Mark a newly launched root for RAM attribution, without taking ownership."""
    if type(pid) is not int or pid <= 0 or role not in ("embedding", "mcp", "shell"):
        return
    born = _creation_time(pid)
    if born is None:
        return
    with _LOCK:
        if len(_ROOTS) >= _MAX_ROOTS and (pid, born) not in _ROOTS:
            del _ROOTS[next(iter(_ROOTS))]
        _ROOTS[pid, born] = role


def process_descendant_recorder(root_pid: int) -> Callable[[int], None] | None:
    """Keep the role of a tracked Job even if its root exits before a child."""
    born = _creation_time(root_pid)
    if born is None:
        return None
    with _LOCK:
        role = _ROOTS.get((root_pid, born))
    if role is None:
        return None
    return lambda pid: record_process(pid, role)


def process_roles() -> dict[tuple[int, float], ProcessRole]:
    """Capture the candidates before reading the OS, without blocking launchers."""
    with _LOCK:
        return _ROOTS.copy()


def discard_process_roles(expired: set[tuple[int, float]]) -> None:
    """Forget only identities already registered before the sampler's snapshot."""
    with _LOCK:
        for identity in expired:
            _ROOTS.pop(identity, None)

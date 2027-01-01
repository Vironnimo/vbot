"""Disposable load server with exact Python allocation tracing during warm cycles.

CPython 3.14 can crash when a subinterpreter used during tracing shuts down.
Select the existing inline hosts **before** building the Runtime and keep a
guard against new interpreters throughout this process. The ordinary server
never imports this module or enables tracemalloc.
"""

from __future__ import annotations

import gc
import re
import sysconfig
import tracemalloc
from concurrent import interpreters
from pathlib import Path
from time import monotonic
from typing import Any
from unittest.mock import patch

_ROOTS = (
    ("packages/", Path(sysconfig.get_path("purelib")).resolve()),
    ("packages/", Path(sysconfig.get_path("platlib")).resolve()),
    ("stdlib/", Path(sysconfig.get_path("stdlib")).resolve()),
    ("", Path(__file__).resolve().parents[2]),
)


def _source(filename: str) -> str | None:
    """Keep only relative module names in known source trees, never source lines."""
    path = Path(filename)
    if ".." not in path.parts:
        for prefix, root in _ROOTS:
            if path.is_relative_to(root):
                relative = path.relative_to(root).as_posix()
                if re.fullmatch(r"[\w./-]{1,256}\.py", relative):
                    return prefix + relative
    return None


class _ExactCapture:
    """Use the disposable server's ordinary allocation timer, worker and shutdown."""

    def __init__(self) -> None:
        self._deadline: float | None = None

    def start(self, *, max_seconds: int) -> None:
        if tracemalloc.is_tracing() or len(interpreters.list_all()) != 1:
            raise RuntimeError("Exact profiling needs one untraced interpreter")
        self._deadline = monotonic() + max_seconds
        tracemalloc.start(1)

    def stop(self, *, top: int) -> dict[str, Any]:
        if self._deadline is None or not tracemalloc.is_tracing():
            raise RuntimeError("Exact allocation tracing was interrupted")
        try:
            expired = monotonic() > self._deadline
            peak = tracemalloc.get_traced_memory()[1]
            overhead = tracemalloc.get_tracemalloc_memory()
            snapshot = tracemalloc.take_snapshot()
            # Preserve ordinary idle evidence before deliberately running
            # finalizers. Only this disposable server ever forces collection.
            gc.collect()
            collected = tracemalloc.take_snapshot()
        finally:
            self.discard()
        # Stop tracing before aggregating to exclude reporting work. Count
        # everything still traced, including code whose paths we cannot show.
        remaining = {stat.traceback: stat for stat in collected.statistics("lineno")}
        sites: list[dict[str, str | int]] = []
        retained = blocks = 0
        for row in snapshot.statistics("lineno"):
            retained += row.size
            blocks += row.count
            frame = row.traceback[0]
            if len(sites) < top and (file := _source(frame.filename)) is not None:
                after = remaining.get(row.traceback)
                sites.append(
                    {
                        "file": file,
                        "line": frame.lineno,
                        "bytes": row.size,
                        "blocks": row.count,
                        "after_gc_bytes": after.size if after else 0,
                        "after_gc_blocks": after.count if after else 0,
                    }
                )
        return {
            "exact": {
                "expired": expired,
                "sites": sites,
                "bytes": retained,
                "blocks": blocks,
                "after_gc_bytes": sum(stat.size for stat in remaining.values()),
                "after_gc_blocks": sum(stat.count for stat in remaining.values()),
                # A few more blocks can arrive between the peak read and snapshot.
                "peak_bytes": max(peak, retained),
                "tracer_bytes": overhead,
            }
        }

    def discard(self) -> None:
        if self._deadline is not None:
            self._deadline = None
            tracemalloc.stop()


def main() -> None:
    from core.tools._interpreter_host import InterpreterHost
    from core.tools._terminal_render_host import TerminalRenderHost
    from server import main as server

    args = server.parse_args()
    directory = Path(args.data_dir or "").resolve()
    if not (
        args.host == "127.0.0.1"
        and args.port
        and directory.name.startswith("data-level-")
        and directory.parent.name.startswith("vbot-perf-load-")
    ):
        raise SystemExit("Run this profile through scripts/perf_load.py --memory-allocations")
    with (
        patch(
            "_interpreters.create", side_effect=RuntimeError("Subinterpreters disabled for tracing")
        ),
        patch("core.tools.command_manager.command_output_host", InterpreterHost.in_process),
        patch("core.tools.terminal_manager.TerminalRenderHost", TerminalRenderHost.in_process),
        patch("core.performance._allocation_session._new_capture", _ExactCapture),
    ):
        server.main()


if __name__ == "__main__":
    main()

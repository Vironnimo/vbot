"""Opt-in Python memory diagnostics, including servers with active subinterpreters.

RSS belongs to the server process. A sampled location is a clue to where to
investigate: several threads can run while RSS grows, and a burst can end
between samples. On CPython 3.14, both tracemalloc and sys.getallocatedblocks
can crash the process when a worker subinterpreter closes.
"""

from __future__ import annotations

import re
import sys
import threading
from itertools import cycle
from pathlib import Path
from time import monotonic
from types import FrameType
from typing import Any

import psutil  # type: ignore[import-untyped]

from core.performance._heap import HeapCensus, census_result, take_census
from core.performance._thread_cpu import thread_cpu_reader
from core.utils.logging import get_logger

_LOGGER = get_logger("performance")
_PROJECT = Path(__file__).resolve().parents[2]
_STDLIB = Path(threading.__file__).resolve().parent
_MAX_LOCATIONS = 1024
_MAX_DEPTH = 40
# A worker may have consumed CPU since the previous sample but already
# returned to its queue. Do not credit the dispatch loop or its caller.
_DISPATCHERS = {
    "asyncio/base_events.py",
    "asyncio/events.py",
    "asyncio/windows_events.py",
    "concurrent/futures/thread.py",
    "queue.py",
    "selectors.py",
    "threading.py",
}
_QUALIFIED_NAME = re.compile(
    r"(?:\w+|<locals>|<module>|<lambda>|<genexpr>|<listcomp>|<dictcomp>|<setcomp>)"
    r"(?:\.(?:\w+|<locals>|<lambda>|<genexpr>|<listcomp>|<dictcomp>|<setcomp>))*"
)

type _Location = tuple[str, int, str]
type _Activity = tuple[float | None, int, int]


class AllocationCapture:
    """One pair of independent Heap Censuses and the samples between them.

    Start and stop on the performance workers. Shutdown can discard from
    another thread even while the initial census is being taken.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._finished = threading.Event()
        self._initial: HeapCensus | None = None
        self._worker: threading.Thread | None = None
        self._samples = _Samples()
        self._before = 0

    def start(self, *, max_seconds: int) -> None:
        initial = take_census(size_containers=True)
        with self._lock:
            if self._finished.is_set():
                return
            if self._worker is not None:
                raise RuntimeError("Allocation capture already started")
            worker = threading.Thread(
                target=self._samples.run,
                args=(self._finished, monotonic() + max_seconds),
                name="vbot-allocation-sampler",
                daemon=True,
            )
            self._before = self._samples.rss()
            worker.start()
            self._initial = initial
            self._worker = worker

    def _finish(self) -> HeapCensus | None:
        with self._lock:
            self._finished.set()
            worker, self._worker = self._worker, None
            initial, self._initial = self._initial, None
        if worker is not None:
            worker.join()
        return initial

    def discard(self) -> None:
        self._finish()

    def stop(self, *, top: int) -> dict[str, Any]:
        initial = self._finish()
        if initial is None:
            raise RuntimeError("Allocation capture is not active")
        after = self._samples.rss()
        locations = self._samples.locations(top)
        final = take_census(size_containers=True)
        changes = census_result(final, initial, top=top)
        growth = [
            row
            for row in changes["growth"]
            if len(row["name"]) <= 256 and _QUALIFIED_NAME.fullmatch(row["name"])
        ]
        containers: list[dict[str, Any]] = []
        for name in initial.container_bytes.keys() | final.container_bytes.keys():
            size = final.container_bytes.get(name, 0)
            change = size - initial.container_bytes.get(name, 0)
            containers.append({"name": name, "bytes": size, "change_bytes": change})
        containers.sort(key=lambda row: (-abs(row["change_bytes"]), row["name"]))
        return {
            "rss_before_bytes": self._before,
            "rss_after_bytes": after,
            "rss_peak_bytes": max(self._before, self._samples.peak, after),
            "samples": self._samples.count,
            "growth_samples": self._samples.growth,
            "truncated": self._samples.truncated,
            "locations": locations,
            "tracked_before": sum(initial.generations),
            "tracked_after": sum(final.generations),
            "growth": growth,
            "containers": containers[:top],
        }


class _Samples:
    def __init__(self) -> None:
        self.peak = 0
        self.count = 0
        self.growth = 0
        self.truncated = False
        self._process = psutil.Process()
        self._read_cpu = thread_cpu_reader()
        self._previous: dict[int, _Activity] = {}
        self._sites: dict[_Location, tuple[int, int]] = {}

    def rss(self) -> int:
        return int(self._process.memory_info().rss)

    def run(self, finished: threading.Event, deadline: float) -> None:
        try:
            self._active_locations(grew=False)
            # Rotate the interval to avoid locking onto periodic work. Read
            # RSS again after sampling to exclude our own bookkeeping.
            for delay in cycle((0.021, 0.029, 0.023)):
                before = self.rss()
                if finished.wait(min(delay, deadline - monotonic())) or monotonic() >= deadline:
                    self.peak = max(self.peak, before)
                    break
                self.observe(before, self.rss())
        except Exception:
            self.truncated = True
            _LOGGER.warning("Sampling resident memory growth failed", exc_info=True)
        finally:
            self._previous.clear()

    def observe(self, before: int, current: int) -> None:
        self.count += 1
        self.peak = max(self.peak, before, current)
        delta = current - before
        if delta > 0:
            self.growth += 1
        for site in self._active_locations(grew=delta > 0):
            if len(self._sites) >= _MAX_LOCATIONS and site not in self._sites:
                self.truncated = True
                continue
            count, total = self._sites.get(site, (0, 0))
            self._sites[site] = count + 1, total + delta

    def _active_locations(self, *, grew: bool) -> set[_Location]:
        """Keep one sighting per location and interval, ignoring sleeping threads."""
        current: dict[int, _Activity] = {}
        sites: set[_Location] = set()
        frames = sys._current_frames()  # noqa: SLF001 - sampling profiler access.
        # Our own frame holds this dict. Keeping it would retain every sampled
        # stack and its locals until a cyclic collection.
        frames.pop(threading.get_ident(), None)
        try:
            for thread in threading.enumerate():
                ident, native = thread.ident, thread.native_id
                if ident is None or (frame := frames.get(ident)) is None:
                    continue
                cpu = self._read_cpu(native) if native is not None and self._read_cpu else None
                # Frame position catches short bursts below a Windows CPU tick.
                activity = cpu, id(frame.f_code), frame.f_lasti
                current[ident] = activity
                if grew and self._previous.get(ident) != activity and (site := _location(frame)):
                    sites.add(site)
        finally:
            # A concurrent stall sample can also hold this sampler's frame.
            frame = None
            frames.clear()
        self._previous = current
        return sites

    def locations(self, top: int) -> list[dict[str, Any]]:
        ordered = sorted(self._sites.items(), key=lambda item: (-item[1][1], item[0]))
        self._sites.clear()
        return [
            {
                "file": file,
                "line": line,
                "function": function,
                "samples": count,
                "observed_growth_bytes": total,
            }
            for (file, line, function), (count, total) in ordered[:top]
        ]


def _location(frame: FrameType | None) -> _Location | None:
    """Prefer a vBot call site. Exclude dynamic and unknown code, without file I/O."""
    library = None
    for _ in range(_MAX_DEPTH):
        if frame is None:
            break
        code, line = frame.f_code, frame.f_lineno
        frame = frame.f_back
        name, filename = code.co_qualname, code.co_filename
        if (
            not line
            or type(name) is not str
            or type(filename) is not str
            or len(filename) > 1024
            or len(name) > 256
            or not _QUALIFIED_NAME.fullmatch(name)
        ):
            continue
        path = Path(filename)
        if ".." in path.parts or "site-packages" in path.parts or "dist-packages" in path.parts:
            continue
        project = path.is_relative_to(_PROJECT)
        if not project and not path.is_relative_to(_STDLIB):
            continue
        file = path.relative_to(_PROJECT if project else _STDLIB).as_posix()
        if not re.fullmatch(r"[\w./-]{1,256}\.py", file):
            continue
        if project:
            if not file.startswith(("core/", "server/", "cli/", "resources/extensions/", "tests/")):
                continue
            return file, line, name
        if file in _DISPATCHERS:
            break
        if library is None:
            library = file, line, name
    return library

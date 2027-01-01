"""What allocation diagnostics may attribute to running code and tracked containers."""

from __future__ import annotations

import gc
import sys
import weakref
from types import SimpleNamespace
from typing import override

import pytest

from core.performance import _allocations
from core.performance._allocations import AllocationCapture, _Samples


def test_sampling_releases_stacks_without_a_cyclic_collection() -> None:
    class Marker:
        pass

    samples = _Samples()

    def sample() -> weakref.ReferenceType[Marker]:
        marker = Marker()
        samples.observe(1, 2)
        return weakref.ref(marker)

    enabled = gc.isenabled()
    gc.disable()
    try:
        reference = sample()
        assert reference() is None
    finally:
        if enabled:
            gc.enable()


def test_capture_reports_shallow_sizes_without_running_user_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CustomName(str):
        @override
        def __format__(self, format_spec: str, /) -> str:
            raise AssertionError("A diagnostic must never run arbitrary formatting hooks")

    class CustomList(list[int]):
        __module__ = CustomName("allocation_probe")

        @override
        def __sizeof__(self) -> int:
            raise AssertionError("A diagnostic must never run arbitrary size hooks")

    items: list[int] = []
    tracked: list[object] = [items, CustomList()]
    monkeypatch.setattr(
        gc, "get_objects", lambda generation: tracked.copy() if not generation else []
    )
    before = sys.getsizeof(items)
    capture = AllocationCapture()
    capture.start(max_seconds=1)
    try:
        items.extend(range(100))
        tracked.extend([CustomList(), type("hidden/path", (), {})()])
        data = capture.stop(top=10)
    finally:
        capture.discard()

    assert (data["tracked_before"], data["tracked_after"]) == (2, 4)
    assert len(data["growth"]) == 1
    assert data["growth"][0]["name"].endswith(".CustomList")
    assert data["growth"][0]["change"] == 1
    assert data["containers"] == [
        {
            "name": "builtins.list",
            "bytes": sys.getsizeof(items),
            "change_bytes": sys.getsizeof(items) - before,
        }
    ]
    assert data["rss_peak_bytes"] >= max(data["rss_before_bytes"], data["rss_after_bytes"]) > 0


def test_growth_samples_credit_active_sites_once_per_interval_without_external_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def frame(path: str, name: str) -> SimpleNamespace:
        return SimpleNamespace(
            f_code=SimpleNamespace(co_filename=path, co_qualname=name),
            f_lineno=42,
            f_lasti=0,
            f_back=None,
        )

    frames = {
        1: frame(__file__, "active"),
        2: frame(__file__, "active"),
        3: frame(__file__, "asleep"),
        4: frame("/users/private/file.py", "external"),
        5: frame("<dynamic content>", "dynamic"),
        6: frame(__file__, "unsafe\nfunction"),
        7: frame(str(_allocations._STDLIB / "threading.py"), "Condition.wait"),
    }
    frames[7].f_back = frame(__file__, "caller_that_waits")
    threads = [SimpleNamespace(ident=key, native_id=key) for key in frames]
    monkeypatch.setattr(_allocations, "sys", SimpleNamespace(_current_frames=frames.copy))
    monkeypatch.setattr(
        _allocations, "threading", SimpleNamespace(get_ident=lambda: 0, enumerate=lambda: threads)
    )
    monkeypatch.setattr(_allocations, "thread_cpu_reader", lambda: None)
    samples = _Samples()
    samples.observe(90, 10)
    for key, site in frames.items():
        if key != 3:
            site.f_lasti += 1
    samples.observe(10, 80)
    samples.observe(80, 81)
    assert samples.count == 3 and samples.growth == 2 and samples.peak == 90
    assert samples.locations(10) == [
        {
            "file": "tests/core/performance/test_allocations.py",
            "line": 42,
            "function": "active",
            "samples": 1,
            "observed_growth_bytes": 70,
        }
    ]

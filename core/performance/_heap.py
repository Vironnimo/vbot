"""On-demand census of the objects the cyclic garbage collector tracks.

A census counts the tracked objects of each collector generation by type. It
answers what fills the old generation, whose size drives full collection
pauses. Objects frozen at startup sit in the permanent generation and are
only counted in total.

Listing the objects of one generation is a single interpreter call that holds
the GIL, roughly as long as a collection's traversal of the same objects.
Automatic collection pauses while the generations are listed, so no object is
counted twice or missed. The counting that follows runs in slices, so the
Event Loop gets the GIL back between them. Only type and module names leave
this module, never values.
"""

from __future__ import annotations

import gc
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from time import perf_counter
from typing import Any

_GENERATIONS = 3
_COUNT_SLICE = 20_000
_MODULE_SEGMENTS = 2


@dataclass(frozen=True, slots=True)
class HeapCensus:
    """Tracked objects by generation and by module-qualified type name."""

    taken_at: datetime
    duration_ms: float
    generations: tuple[int, ...]
    frozen: int
    collections: tuple[dict[str, int], ...]
    types: dict[str, int]
    modules: dict[str, int]
    container_bytes: dict[str, int]


def take_census(*, size_containers: bool = False) -> HeapCensus:
    """Count the tracked objects of every generation; call off the Event Loop."""
    taken_at = datetime.now(UTC)
    started = perf_counter()
    listed = _list_generations()
    generations = tuple(map(len, listed))
    # A metaclass can disable hashing or compare unrelated classes as equal.
    # Keep each class alive until its identity has been resolved to a name.
    custom: dict[int, type] = {}
    by_type: defaultdict[type | int, int] = defaultdict(int)
    sizes: Counter[type] = Counter()
    while listed:
        objects = listed.pop(0)
        for chunk in batched(objects, _COUNT_SLICE, strict=False):
            if size_containers:
                _size_containers(chunk, sizes)
            for kind in map(type, chunk):
                key: type | int = kind
                if type(kind) is not type:
                    key = id(kind)
                    custom[key] = kind
                by_type[key] += 1
        # Drop the references at once so the objects can be freed again.
        del objects
    types: Counter[str] = Counter()
    modules: Counter[str] = Counter()
    for key, count in by_type.items():
        kind = custom[key] if isinstance(key, int) else key
        # Bypass both metaclass attributes and string subclasses' hooks.
        # Even isinstance() can call a user-defined __class__ property.
        raw_module = vars(type)["__module__"].__get__(kind)
        module = str.__str__(raw_module) if issubclass(type(raw_module), str) else None
        qualname = str.__str__(vars(type)["__qualname__"].__get__(kind))
        if module:
            types[f"{module}.{qualname}"] += count
            modules[".".join(module.split(".")[:_MODULE_SEGMENTS])] += count
        else:
            types[qualname] += count
            modules["?"] += count
    return HeapCensus(
        taken_at=taken_at,
        duration_ms=(perf_counter() - started) * 1000.0,
        generations=generations,
        frozen=gc.get_freeze_count(),
        collections=tuple(dict(stats) for stats in gc.get_stats()),
        types=dict(types),
        modules=dict(modules),
        container_bytes={f"builtins.{kind.__name__}": size for kind, size in sizes.items()},
    )


def _size_containers(objects: tuple[Any, ...], sizes: Counter[type]) -> None:
    """Count shallow storage only. Never invoke a user-defined __sizeof__ or metaclass."""
    for item in objects:
        kind = type(item)
        if kind is list or kind is tuple or kind is dict or kind is set or kind is frozenset:
            sizes[kind] += sys.getsizeof(item)


def _list_generations() -> list[list[Any]]:
    # A collection between two listings, started by any thread's allocations,
    # moves objects to another generation list, which would count them twice
    # or not at all. Pausing automatic collection for the listings keeps each
    # object in exactly one list; the counting afterwards needs no pause.
    enabled = gc.isenabled()
    gc.disable()
    try:
        return [gc.get_objects(generation) for generation in range(_GENERATIONS)]
    finally:
        if enabled:
            gc.enable()


def census_result(census: HeapCensus, previous: HeapCensus | None, *, top: int) -> dict[str, Any]:
    """Return the public census projection, with changes since ``previous``."""
    previous_types = None if previous is None else previous.types
    previous_modules = None if previous is None else previous.modules
    growth: list[dict[str, Any]] = []
    if previous_types is not None:
        changes = {
            name: census.types.get(name, 0) - previous_types.get(name, 0)
            for name in census.types.keys() | previous_types.keys()
        }
        grown = sorted(
            (item for item in changes.items() if item[1] > 0), key=lambda item: (-item[1], item[0])
        )
        growth = [
            {"name": name, "count": census.types.get(name, 0), "change": change}
            for name, change in grown[:top]
        ]
    return {
        "taken_at": census.taken_at.isoformat(),
        "duration_ms": round(census.duration_ms, 1),
        "previous_taken_at": None if previous is None else previous.taken_at.isoformat(),
        "tracked": sum(census.generations),
        "generations": [
            {"objects": objects, **stats}
            for objects, stats in zip(census.generations, census.collections, strict=False)
        ],
        "frozen": census.frozen,
        "types": _top_rows(census.types, previous_types, top),
        "modules": _top_rows(census.modules, previous_modules, top),
        "growth": growth,
    }


def _top_rows(
    counts: dict[str, int], previous: dict[str, int] | None, top: int
) -> list[dict[str, Any]]:
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:top]
    return [
        {
            "name": name,
            "count": count,
            "change": None if previous is None else count - previous.get(name, 0),
        }
        for name, count in ordered
    ]

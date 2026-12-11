"""Learned prompt-cache retention per Provider.

Providers document at most how long a prompt cache lives at least, never when it
is surely gone. Chat therefore observes it: a request that follows a pause on an
unchanged prompt prefix (a cache probe) reports how much input the Provider read
from its cache. A read of at least half the previous request's input counts as a
hit. Hits and probes are kept per pause bucket as sums that decay with each
probe of the same bucket, so a bucket reflects its own recent probes.
The learned retention is the start of the shortest bucket from which on every
bucket with enough evidence rarely hits; without such evidence nothing is learned.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
from typing import NamedTuple

from core.database import Database
from core.utils.timestamps import utc_now_timestamp

# Lower pause bounds of the buckets, in seconds. Shorter pauses never probe:
# every Provider keeps its cache that long, so they carry no information.
BUCKET_STARTS: tuple[int, ...] = (300, 600, 1200, 2400, 3600, 7200, 21600, 86400)
# Weight of a bucket's previous sums per new probe in it: about its last fifty probes count.
_DECAY = 0.98
# A bucket needs this much decayed evidence before it counts.
_MIN_WEIGHT = 3.0
# A bucket that hits less often than this has lost the cache.
_COLD_HIT_RATE = 0.25
# The cached share of the previous input that makes a probe a hit.
_HIT_SHARE = 0.5
# Smaller prefixes fall below the minimum cacheable size of several Providers.
MIN_PROBE_PREFIX_TOKENS = 4096


class CacheProbe(NamedTuple):
    """One request after a pause on the previous request's unchanged prompt prefix.

    ``provider`` is the Provider id that served both requests, ``pause_seconds``
    the time since the previous request ended, and ``prefix_tokens`` that
    request's measured input.
    """

    provider: str
    pause_seconds: float
    prefix_tokens: int


class _Buckets(NamedTuple):
    hits: tuple[float, ...]
    probes: tuple[float, ...]
    samples: int


class LearnedProbe(NamedTuple):
    """A written probe: the Provider and its new sums, adopted after commit."""

    provider: str
    buckets: _Buckets


def _bucket(pause_seconds: float) -> int | None:
    index = None
    for position, start in enumerate(BUCKET_STARTS):
        if pause_seconds >= start:
            index = position
    return index


def _stored_buckets(raw: str) -> _Buckets | None:
    try:
        value = json.loads(raw)
    except ValueError, RecursionError:
        return None
    if not isinstance(value, dict) or value.get("starts") != list(BUCKET_STARTS):
        # Sums learned against other buckets describe other pauses.
        return None
    hits, probes, samples = value.get("hits"), value.get("probes"), value.get("samples")
    if not (
        isinstance(hits, list)
        and isinstance(probes, list)
        and len(hits) == len(probes) == len(BUCKET_STARTS)
        and all(
            type(hit) in (int, float)
            and type(probe) in (int, float)
            and 0 <= hit <= probe <= sys.float_info.max
            for hit, probe in zip(hits, probes, strict=True)
        )
        and type(samples) is int
        and samples > 0
    ):
        return None
    return _Buckets(tuple(map(float, hits)), tuple(map(float, probes)), samples)


def _retention(buckets: _Buckets) -> int | None:
    cold_from: int | None = None
    for start, hits, probes in zip(BUCKET_STARTS, buckets.hits, buckets.probes, strict=True):
        if probes < _MIN_WEIGHT:
            continue
        if hits / probes < _COLD_HIT_RATE:
            cold_from = start if cold_from is None else cold_from
        else:
            cold_from = None
    return cold_from


def probe_hit(probe: CacheProbe, cache_read_tokens: int) -> bool:
    return cache_read_tokens >= probe.prefix_tokens * _HIT_SHARE


def is_usable_probe(probe: CacheProbe) -> bool:
    return (
        bool(probe.provider)
        and probe.prefix_tokens >= MIN_PROBE_PREFIX_TOKENS
        and _bucket(probe.pause_seconds) is not None
    )


class PromptCacheRetention:
    """In-memory learned retention backed by one ``model-usage.db`` row per Provider."""

    def __init__(self, database: Database) -> None:
        self._lock = threading.Lock()
        with database.read() as connection:
            rows = connection.execute(
                "SELECT provider,buckets_json FROM prompt_cache_retention"
            ).fetchall()
        self._buckets = {
            row["provider"]: buckets
            for row in rows
            if (buckets := _stored_buckets(row["buckets_json"])) is not None
        }

    def seconds(self, provider: str) -> int | None:
        """The learned retention of *provider*, or ``None`` without enough evidence."""
        buckets = self._buckets.get(provider)
        return None if buckets is None else _retention(buckets)

    def write(
        self, connection: sqlite3.Connection, probe: CacheProbe, cache_read_tokens: int
    ) -> LearnedProbe | None:
        """Add one probe inside the caller's write transaction.

        Pass the result to :meth:`adopt` once that transaction committed;
        ``None`` means the probe was not usable and nothing was written.
        """
        index = _bucket(probe.pause_seconds)
        if index is None or not is_usable_probe(probe):
            return None
        row = connection.execute(
            "SELECT buckets_json FROM prompt_cache_retention WHERE provider=?",
            (probe.provider,),
        ).fetchone()
        stored = _stored_buckets(row["buckets_json"]) if row is not None else None
        empty = (0.0,) * len(BUCKET_STARTS)
        previous = stored or _Buckets(empty, empty, 0)
        hit = 1.0 if probe_hit(probe, cache_read_tokens) else 0.0
        hits, probes = list(previous.hits), list(previous.probes)
        hits[index] = hits[index] * _DECAY + hit
        probes[index] = probes[index] * _DECAY + 1.0
        buckets = _Buckets(tuple(hits), tuple(probes), previous.samples + 1)
        connection.execute(
            "INSERT INTO prompt_cache_retention (provider,buckets_json,updated_at) "
            "VALUES (?,?,?) ON CONFLICT(provider) DO UPDATE SET "
            "buckets_json=excluded.buckets_json,updated_at=excluded.updated_at",
            (
                probe.provider,
                json.dumps(
                    {
                        "starts": list(BUCKET_STARTS),
                        "hits": list(buckets.hits),
                        "probes": list(buckets.probes),
                        "samples": buckets.samples,
                    }
                ),
                utc_now_timestamp(),
            ),
        )
        return LearnedProbe(probe.provider, buckets)

    def adopt(self, learned: LearnedProbe | None) -> None:
        """Serve a committed probe's sums from memory."""
        if learned is None:
            return
        with self._lock:
            # Concurrent Runs may finish their writes out of order.
            current = self._buckets.get(learned.provider)
            if current is None or learned.buckets.samples > current.samples:
                self._buckets[learned.provider] = learned.buckets

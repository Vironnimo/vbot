"""Private resident memory of the disposable server and its descendants.

Read idle endpoints through the fresh measurement RPC. During the timed pass
reuse the Recording's periodic samples, with one last reading before stop
even for very short phases. A peak of the total is a peak of simultaneous
readings, never the sum of each group's individual peak.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

import httpx

from scripts.perf_load_suite.recording import METHOD_NOT_FOUND_CODE
from scripts.perf_load_suite.rpc import RpcCaller, RpcCallError

GROUPS = ("total", "server", "embedding", "mcp", "shell", "other")
IDLE_SETTLE_SECONDS = 1.0
IDLE_ATTEMPTS = 5


class MemoryUnsupportedError(RuntimeError):
    """The target server predates performance.memory."""


def _uss(gauges: Mapping[str, Any]) -> dict[str, float]:
    return {
        group: value
        for group in GROUPS
        if isinstance(value := gauges.get(f"memory.{group}.uss_mb"), int | float)
    }


def idle_memory(rpc: RpcCaller, notes: list[str], *, label: str) -> dict[str, Any] | None:
    """Wait for a short quiet period, with bounded retries for lingering Runs."""
    for _ in range(IDLE_ATTEMPTS):
        time.sleep(IDLE_SETTLE_SECONDS)
        try:
            reading = rpc.call("performance.memory", {})
        except (RpcCallError, httpx.HTTPError) as exc:
            if isinstance(exc, RpcCallError) and exc.code == METHOD_NOT_FOUND_CODE:
                raise MemoryUnsupportedError("the server has no performance.memory") from exc
            notes.append(f"private RAM {label} unavailable: {exc}")
            return None
        gauges = reading["gauges"]
        uss = _uss(gauges)
        if gauges.get("memory.complete") != 1 or len(uss) != len(GROUPS):
            reason = "incomplete process readings"
        elif "memory.idle.uss_mb" not in gauges:
            reason = "could not confirm zero active and queued Runs"
        else:
            return {
                "taken_at": reading["taken_at"],
                "uss_mb": uss,
                "processes": {group: gauges.get(f"memory.{group}.processes") for group in GROUPS},
            }
    notes.append(f"private RAM {label} unavailable: {reason}")
    return None


def change_mb(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, float]:
    return {group: round(after["uss_mb"][group] - before["uss_mb"][group], 3) for group in GROUPS}


def recorded_memory(
    rpc: RpcCaller,
    before: Mapping[str, Any] | None,
    recording: Mapping[str, Any],
    notes: list[str],
) -> dict[str, Any]:
    """Measure again only after the server published and dropped its trace buffer."""
    summary = recording["summary"]
    counters = summary.get("counters") or {}
    samples = counters.get("memory.samples", 0)
    incomplete = counters.get("memory.incomplete", 0)
    memory: dict[str, Any] = {
        "samples": samples,
        "incomplete": incomplete,
        "cycles": [],
    }
    if before is not None:
        memory["before"] = before
    # The total needs at least one complete reading inside the Recording.
    if samples > incomplete:
        memory["peak_mb"] = _uss(summary["gauges_max"])
    else:
        notes.append("no complete private RAM sample during the Recording")
    if incomplete:
        notes.append(f"{incomplete} of {samples} private RAM samples were incomplete")
    after = idle_memory(rpc, notes, label="after load")
    if after is not None:
        memory["after"] = after
        if before is not None:
            memory["change_mb"] = change_mb(before, after)
    return memory

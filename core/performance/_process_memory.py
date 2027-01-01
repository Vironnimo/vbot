"""Private resident memory of this server and its local process tree.

Run off the Event Loop. Only fixed group names and numbers leave the sampler.
No command lines, environment variables or executable names are needed.
"""

from __future__ import annotations

import ctypes
import os
import struct
import sys
from collections import defaultdict
from typing import NamedTuple

import psutil  # type: ignore[import-untyped]

from core.performance._process_roles import discard_process_roles, process_roles
from core.utils.processes import server_job_members

_GROUPS = ("server", "embedding", "mcp", "shell", "other")
_MIB = 1024 * 1024


class _Process(NamedTuple):
    parent: int
    created: float
    resident: int | None


def sample_memory() -> dict[str, float]:
    """Report sizes in MiB. Omit unknown sizes, including an incomplete total."""
    roles = process_roles()
    root = os.getpid()
    try:
        job = server_job_members()
        processes = _windows_snapshot(root)
        if processes is None:
            processes = _psutil_snapshot(root, job)
        if job is not None:
            # Anchor the snapshot to this server's Job. Explicit breakaways
            # are independent. A PID that changed owners during the sample
            # must not bring an unrelated process into the measurement.
            if job != server_job_members() or not job <= processes.keys():
                return {"memory.complete": 0}
            processes = {pid: processes[pid] for pid in job}
    except OSError:
        return {"memory.complete": 0}
    if root not in processes:
        return {"memory.complete": 0}

    children: dict[int, list[int]] = defaultdict(list)
    for pid, process in processes.items():
        if pid == root:
            continue
        parent = processes.get(process.parent)
        if parent is not None and parent.created <= process.created:
            children[process.parent].append(pid)
        elif job is not None:
            # A Job member survives a missing launcher or a reused parent PID.
            children[root].append(pid)

    counts = dict.fromkeys(_GROUPS, 0)
    sizes = dict.fromkeys(_GROUPS, 0)
    missing: set[str] = set()
    pending = [(root, "server")]
    visited: set[int] = set()
    while pending:
        pid, group = pending.pop()
        if pid in visited:
            continue
        visited.add(pid)
        process = processes[pid]
        counts[group] += 1
        if process.resident is None:
            missing.add(group)
        else:
            sizes[group] += process.resident

        inherited = "other" if pid == root else group
        for child in children.get(pid, ()):
            created = processes[child].created
            pending.append((child, roles.get((child, created), inherited)))

    if job is not None and visited != job:
        return {"memory.complete": 0}
    discard_process_roles(roles.keys() - {(pid, processes[pid].created) for pid in visited})
    counts["total"] = sum(counts.values())
    if not missing:
        sizes["total"] = sum(sizes.values())
    result: dict[str, float] = {"memory.complete": float(not missing)}
    for group, count in counts.items():
        result[f"memory.{group}.processes"] = count
    for group, size in sizes.items():
        if group not in missing:
            result[f"memory.{group}.uss_mb"] = round(size / _MIB, 2)
    return result


def _psutil_snapshot(root: int, job: frozenset[int] | None) -> dict[int, _Process]:
    try:
        server = psutil.Process(root)
        children = (
            server.children(recursive=True)
            if job is None
            else [psutil.Process(pid) for pid in job if pid != root]
        )
    except psutil.Error, OSError:
        return {}
    result: dict[int, _Process] = {}
    for process in (server, *children):
        try:
            created = process.create_time()
            parent = 0 if process is server else process.ppid()
            try:
                size = getattr(process.memory_full_info(), "uss", None)
            except psutil.AccessDenied, PermissionError:
                size = None
            # The PID can change owners between discovery and the memory read.
            if process.is_running():
                result[process.pid] = _Process(parent, created, size)
        except psutil.NoSuchProcess, ProcessLookupError:
            continue
        except psutil.Error, OSError:
            # Without the parent or identity even the group is uncertain.
            return {}
    return result


def _windows_data() -> memoryview | None:
    """Get parent IDs, creation times and private working sets in one call.

    psutil on Windows scans every process on each ppid() call, then walks
    every working-set page for USS. Both hold the GIL for milliseconds. A
    WinDLL call releases it and captures every process at the same instant.
    Fall back to psutil if the native layout or call is unavailable.
    """
    if sys.platform != "win32" or ctypes.sizeof(ctypes.c_void_p) != 8:
        return None
    try:
        query = ctypes.windll.ntdll["NtQuerySystemInformation"]
    except AttributeError, OSError:
        return None
    query.argtypes = (
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
    )
    query.restype = ctypes.c_ulong
    length = ctypes.c_ulong()
    capacity = _MIB
    for _ in range(3):
        buffer = ctypes.create_string_buffer(capacity)
        status = query(5, buffer, capacity, ctypes.byref(length))  # SystemProcessInformation
        if status == 0 and length.value <= capacity:
            return memoryview(buffer)[: length.value]
        if status != 0xC0000004 or length.value > 16 * _MIB:  # STATUS_INFO_LENGTH_MISMATCH
            return None
        capacity = length.value + 128 * 1024
    return None


def _windows_snapshot(root: int) -> dict[int, _Process] | None:
    data = _windows_data()
    if data is None:
        return None
    # Prefix of 64-bit SYSTEM_PROCESS_INFORMATION. WorkingSetPrivateSize
    # is resident memory, unlike PrivatePageCount (committed memory).
    entry = struct.Struct("<I4xQ16xQ40xQQ")
    result: dict[int, _Process] = {}
    offset = 0
    while offset + entry.size <= len(data):
        step, size, ticks, pid, parent = entry.unpack_from(data, offset)
        # Match psutil's FILETIME conversion exactly. Dividing two integers
        # directly can round differently and lose a role keyed by this time.
        created = float(ticks - 116444736000000000) / 10_000_000
        result[pid] = _Process(parent, created, size)
        if step == 0:
            if root in result and result[root].resident and result[root].created > 0:
                return result
            return None
        if step < entry.size:
            return None
        offset += step
    return None

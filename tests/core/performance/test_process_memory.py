"""Process-tree RAM attribution, including races and unavailable measurements."""

import struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.performance import _process_memory as memory
from core.performance import _process_roles
from core.utils import processes

_MIB = 1 << 20


def test_group_sizes_follow_process_identities_and_include_descendants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 64-bit SYSTEM_PROCESS_INFORMATION entries, unrelated processes included.
    # This FILETIME rounds differently if converted with Python integer division.
    started = 134444736000000003
    roles = {(11, 1800000000.0000005): "mcp", (13, 123.0): "embedding"}
    rows = (
        (10, 1, started - 1000, 12),
        (11, 10, started, 2),
        (12, 11, started + 100, 3),
        (13, 10, started + 200, 4),  # A reused PID loses the old role.
        (14, 11, started - 800, 80),  # Older than this incarnation of the parent.
        (15, 1, started, 100),
    )
    data = bytearray(256 * len(rows))
    for index, (pid, parent, ticks, mib) in enumerate(rows):
        offset = 256 * index
        struct.pack_into("<I", data, offset, 256 if index + 1 < len(rows) else 0)
        struct.pack_into("<Q", data, offset + 8, mib * _MIB)
        struct.pack_into("<Q", data, offset + 32, ticks)
        struct.pack_into("<QQ", data, offset + 80, pid, parent)
    monkeypatch.setattr(memory, "os", SimpleNamespace(getpid=lambda: 10))
    monkeypatch.setattr(_process_roles, "_ROOTS", roles)
    monkeypatch.setattr(memory, "_windows_data", lambda: memoryview(data))

    result = memory.sample_memory()

    assert result["memory.complete"] == 1
    assert result["memory.server.uss_mb"] == 12
    assert result["memory.mcp.uss_mb"] == 5
    assert result["memory.mcp.processes"] == 2
    assert result["memory.other.uss_mb"] == 4
    assert result["memory.embedding.uss_mb"] == 0
    assert result["memory.total.processes"] == 4
    assert result["memory.total.uss_mb"] == 21
    assert _process_roles.process_roles() == {(11, 1800000000.0000005): "mcp"}


def test_only_the_servers_own_job_recovers_orphans_and_excludes_breakaways(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(memory, "os", SimpleNamespace(getpid=lambda: 10))
    monkeypatch.setattr(_process_roles, "_ROOTS", {(12, 3.0): "shell"})
    table = {
        10: memory._Process(1, 1, 10 * _MIB),
        11: memory._Process(10, 2, 20 * _MIB),  # Detached, outside the server Job.
        12: memory._Process(20, 3, 30 * _MIB),  # The launcher (20) exited.
        13: memory._Process(12, 4, 40 * _MIB),
        14: memory._Process(21, 5, 50 * _MIB),  # Orphan with no known role.
    }
    monkeypatch.setattr(memory, "_windows_snapshot", lambda root: table)
    members = frozenset({10, 12, 13, 14})
    query = Mock(return_value=members)
    monkeypatch.setattr(processes, "windows_job_members", query)
    monkeypatch.setattr(processes, "_WINDOWS_SERVER_JOB_HANDLE", None)
    assert memory.server_job_members() is None
    query.assert_not_called()

    monkeypatch.setattr(processes, "_WINDOWS_SERVER_JOB_HANDLE", 75)
    result = memory.sample_memory()
    query.assert_called_with(75)
    assert result["memory.complete"] == 1
    assert result["memory.total.processes"] == 4
    assert result["memory.total.uss_mb"] == 130
    assert result["memory.shell.uss_mb"] == 70
    assert result["memory.other.uss_mb"] == 50

    query.side_effect = [members, members - {12}, OSError()]
    assert memory.sample_memory() == {"memory.complete": 0}
    assert memory.sample_memory() == {"memory.complete": 0}


def test_unreadable_memory_is_unknown_and_exited_children_drop_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, denied, reused, gone = (Mock(pid=pid) for pid in range(10, 14))
    for process in (server, denied, reused, gone):
        process.create_time.return_value = process.pid
        process.ppid.return_value = 10
    server.children.return_value = [denied, reused, gone]
    server.memory_full_info.return_value = SimpleNamespace(uss=5 * _MIB)
    denied.memory_full_info.side_effect = PermissionError()
    reused.is_running.return_value = False
    gone.memory_full_info.side_effect = ProcessLookupError()
    monkeypatch.setattr(memory, "os", SimpleNamespace(getpid=lambda: 10))
    monkeypatch.setattr(_process_roles, "_ROOTS", {(11, 11): "shell"})
    monkeypatch.setattr(memory, "_windows_data", lambda: memoryview(b"truncated"))
    monkeypatch.setattr(memory.psutil, "Process", lambda pid: server)

    result = memory.sample_memory()

    assert result["memory.complete"] == 0
    assert result["memory.server.uss_mb"] == 5
    assert result["memory.total.processes"] == 2
    assert result["memory.shell.processes"] == 1
    assert "memory.shell.uss_mb" not in result
    assert "memory.total.uss_mb" not in result

"""Windows package targets and the OS label describe the host under emulation."""

import ctypes
from types import SimpleNamespace

import pytest

from cli.application import state
from core.utils import host_platform, search_binary


@pytest.mark.parametrize(
    ("native_id", "target", "package"),
    [
        (0x8664, "x86_64-pc-windows-msvc", "windows-x86_64"),
        (0xAA64, "aarch64-pc-windows-msvc", None),
        (0x014C, None, None),
    ],
)
def test_windows_targets_follow_native_cpu(monkeypatch, native_id, target, package):
    def query(handle, process, native):
        process._obj.value = 0x014C
        native._obj.value = native_id
        return True

    windows = SimpleNamespace(platform="win32")
    for module in (host_platform, search_binary, state):
        monkeypatch.setattr(module, "sys", windows)
    monkeypatch.setattr(
        ctypes, "WinDLL", lambda dll: SimpleNamespace(IsWow64Process2=query), raising=False
    )
    host_platform.host_machine.cache_clear()
    try:
        if target:
            assert search_binary.target_platform() == target
        else:
            with pytest.raises(ValueError, match="No bundled search engine"):
                search_binary.target_platform()
        if package:
            assert state.current_platform() == package
        else:
            with pytest.raises(state.ApplicationError, match="not available"):
                state.current_platform()
    finally:
        host_platform.host_machine.cache_clear()


@pytest.mark.parametrize(
    ("product_type", "build", "release"),
    [(1, 19045, "10"), (1, 26300, "11"), (2, 20348, "2022Server"), (3, 26100, "2025Server")],
)
def test_windows_os_label_uses_running_build(monkeypatch, product_type, build, release):
    version = SimpleNamespace(
        major=10,
        minor=0,
        build=build,
        product_type=product_type,
        service_pack_major=0,
        service_pack_minor=0,
        platform_version=(10, 0, build - 1),
    )
    monkeypatch.setattr(
        host_platform, "sys", SimpleNamespace(platform="win32", getwindowsversion=lambda: version)
    )
    assert host_platform.operating_system() == f"Windows-{release}-10.0.{build}-SP0"
    version.major, version.minor = 6, 1
    monkeypatch.setattr(host_platform.platform, "platform", lambda: "from platform")
    assert host_platform.operating_system() == "from platform"

"""Native host facts for package selection and the server's OS label."""

from __future__ import annotations

import platform
import sys
from functools import cache


@cache
def host_machine() -> str:
    if sys.platform == "win32":
        import ctypes

        # The second output names the native CPU even under WOW64 or Arm64 emulation.
        native = ctypes.c_ushort()
        process = ctypes.c_ushort()
        try:
            query = ctypes.WinDLL("kernel32").IsWow64Process2
            if query(ctypes.c_void_p(-1), ctypes.byref(process), ctypes.byref(native)):
                machine = {0x014C: "x86", 0x8664: "amd64", 0xAA64: "arm64"}.get(native.value)
                if machine:
                    return machine
        except AttributeError, OSError:
            pass  # Older Windows releases may lack this API.
    return platform.machine().lower()


def operating_system() -> str:
    if sys.platform == "win32":
        version = sys.getwindowsversion()
        major, minor, build = version.major, version.minor, version.build
        # kernel32.dll's build can lag the running OS after an enablement update.
        # A different major or minor reflects a compatibility mode.
        if (major, minor) == (10, 0) and version.platform_version[:2] == (major, minor):
            if version.product_type == 1:
                release = "11" if build >= 22000 else "10"
            elif build >= 26100:
                release = "2025Server"
            elif build >= 20348:
                release = "2022Server"
            elif build >= 17763:
                release = "2019Server"
            else:
                release = "2016Server"
            service_pack = f"SP{version.service_pack_major}"
            if version.service_pack_minor:
                service_pack += f".{version.service_pack_minor}"
            return f"Windows-{release}-{major}.{minor}.{build}-{service_pack}"
    return platform.platform()

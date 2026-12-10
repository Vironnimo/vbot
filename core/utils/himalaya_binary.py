"""Locate and verify the bundled Himalaya executable without downloading it."""

from __future__ import annotations

import platform
import sys
from pathlib import Path

from core.utils.host_platform import host_machine
from core.utils.native_binary import RESOURCE_ROOT as RESOURCE_ROOT
from core.utils.native_binary import binary_matches, locked_binary


def target_platform() -> str:
    machine = host_machine()
    if sys.platform == "win32" and machine in {"amd64", "x86_64", "arm64", "aarch64"}:
        # Upstream ships only x64 for Windows. vBot's Windows package is x64 too.
        return "x86_64-windows"
    if sys.platform == "linux":
        architecture = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
        if architecture in {"x86_64", "aarch64", "armv7l"}:
            return f"{architecture}-linux"
    raise ValueError(f"No bundled Himalaya for {platform.system()} {machine}.")


def binary_spec(
    root: Path = RESOURCE_ROOT, target: str | None = None
) -> tuple[Path, dict[str, str]]:
    return locked_binary(root, "himalaya", "himalaya", target or target_platform())


def require_binary(root: Path = RESOURCE_ROOT) -> Path:
    try:
        path, artifact = binary_spec(root)
        if not binary_matches(path, artifact["binary_sha256"]):
            raise ValueError("Bundled Himalaya failed integrity verification.")
        return path
    except (OSError, KeyError, ValueError) as error:
        raise ValueError(
            "The bundled Himalaya CLI is unavailable. Repair the vBot installation; "
            "in a development checkout run python -m cli.himalaya_runtime. " + str(error)
        ) from error

"""Locate and verify bundled ripgrep without installing it during a Run."""

from __future__ import annotations

import platform
import sys
from pathlib import Path

from core.utils.host_platform import host_machine
from core.utils.native_binary import RESOURCE_ROOT as RESOURCE_ROOT
from core.utils.native_binary import binary_matches, locked_binary


def target_platform() -> str:
    machine = host_machine()
    system = "Windows" if sys.platform == "win32" else platform.system()
    architecture = {
        "amd64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "aarch64",
        "aarch64": "aarch64",
        "armv7l": "armv7",
    }.get(machine)
    targets = {
        ("Windows", "x86_64"): "x86_64-pc-windows-msvc",
        ("Windows", "aarch64"): "aarch64-pc-windows-msvc",
        ("Linux", "x86_64"): "x86_64-unknown-linux-musl",
        ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
        ("Linux", "armv7"): "armv7-unknown-linux-gnueabihf",
    }
    target = targets.get((system, architecture or ""))
    if target is None:
        raise ValueError(f"No bundled search engine for {system} {machine}.")
    return target


def binary_spec(
    root: Path = RESOURCE_ROOT, target: str | None = None
) -> tuple[Path, dict[str, str]]:
    return locked_binary(root, "ripgrep", "rg", target or target_platform())


def require_binary(root: Path = RESOURCE_ROOT) -> Path:
    try:
        path, artifact = binary_spec(root)
        if not binary_matches(path, artifact["binary_sha256"]):
            raise ValueError("Bundled ripgrep failed integrity verification.")
        return path
    except (OSError, KeyError, ValueError) as error:
        raise ValueError(
            "The bundled search engine is unavailable. Repair the vBot installation; "
            "in a development checkout run python -m cli.search_runtime. " + str(error)
        ) from error

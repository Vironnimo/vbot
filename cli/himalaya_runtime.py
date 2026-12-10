"""Provision the pinned Himalaya CLI into a checkout or package."""

from __future__ import annotations

import argparse
from pathlib import Path

from cli._native_runtime import provision_binary
from core.utils.himalaya_binary import RESOURCE_ROOT, binary_spec, target_platform


def provision_himalaya_runtime(
    root: Path = RESOURCE_ROOT, *, target: str | None = None, reuse_from: Path | None = None
) -> Path:
    selected = target or target_platform()
    destination, artifact = binary_spec(root, selected)
    cached = binary_spec(reuse_from, selected)[0] if reuse_from is not None else None
    version = destination.parent.parent.name
    return provision_binary(
        destination,
        artifact,
        label="Himalaya CLI",
        probe=("--version", f"himalaya v{version} ".encode())
        if selected == target_platform()
        else None,
        cached=cached,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=RESOURCE_ROOT)
    parser.add_argument("--target")
    args = parser.parse_args()
    provision_himalaya_runtime(args.root, target=args.target)
    print("Himalaya CLI verified and ready.")


if __name__ == "__main__":
    main()

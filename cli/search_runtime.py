"""Provision the pinned native search dependency during installation or update."""

from __future__ import annotations

import argparse
from pathlib import Path

from cli._native_runtime import provision_binary
from core.utils.search_binary import RESOURCE_ROOT, binary_spec, target_platform


def provision_search_runtime(
    root: Path = RESOURCE_ROOT, *, target: str | None = None, reuse_from: Path | None = None
) -> Path:
    """Atomically install a digest-locked upstream binary, reusing a verified copy."""
    selected = target or target_platform()
    destination, artifact = binary_spec(root, selected)
    cached = binary_spec(reuse_from, selected)[0] if reuse_from is not None else None
    return provision_binary(
        destination,
        artifact,
        label="search engine",
        probe=("--pcre2-version", b"") if selected == target_platform() else None,
        cached=cached,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=RESOURCE_ROOT)
    parser.add_argument("--target")
    args = parser.parse_args()
    provision_search_runtime(args.root, target=args.target)
    print("Search engine verified and ready.")


if __name__ == "__main__":
    main()

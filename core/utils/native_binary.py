"""Resolve bundled native programs from pinned release manifests."""

from __future__ import annotations

import hashlib
import json
import stat
import time
from functools import lru_cache
from os import stat_result
from pathlib import Path

RESOURCE_ROOT = Path(__file__).resolve().parents[2] / "resources"

type _FileIdentity = tuple[int, int, int, int] | None


def _identity(info: stat_result) -> _FileIdentity:
    # A coarse filesystem timestamp can cover several writes of the same size.
    # Until its tick is past, verify the current bytes on every call.
    if max(info.st_mtime_ns, info.st_ctime_ns) >= time.time_ns() - 2_000_000_000:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def locked_binary(
    root: Path, dependency: str, executable: str, target: str
) -> tuple[Path, dict[str, str]]:
    lock = root / f"{dependency}.lock.json"
    identity = _identity(lock.stat())
    read = _locked_spec if identity is not None else _locked_spec.__wrapped__
    path, artifact = read(lock, executable, target, identity)
    return path, artifact.copy()


@lru_cache(maxsize=16)
def _locked_spec(
    lock: Path, executable: str, target: str, identity: _FileIdentity
) -> tuple[Path, dict[str, str]]:
    """Read a release's lock once, reloading if a checkout or package replaces it."""
    del identity
    manifest = json.loads(lock.read_text(encoding="utf-8"))
    name = f"{executable}.exe" if "windows" in target else executable
    path = (
        lock.parent
        / "native"
        / lock.stem.removesuffix(".lock")
        / manifest["version"]
        / target
        / name
    )
    return path, manifest["artifacts"][target]


def binary_matches(path: Path, expected: str) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    identity = _identity(info)
    verify = _verified if identity is not None else _verified.__wrapped__
    return stat.S_ISREG(info.st_mode) and verify(path, identity, expected)


@lru_cache(maxsize=16)
def _verified(path: Path, identity: _FileIdentity, expected: str) -> bool:
    del identity
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest() == expected

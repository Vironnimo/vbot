"""Provision digest-locked upstream executables for dev and package builds."""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path, PurePosixPath

from core.utils.native_binary import binary_matches
from core.utils.processes import subprocess_creation_flags

_MAX_BYTES = 32 * 1024 * 1024


def _download(url: str, label: str) -> bytearray:
    # Packaging runs in a stdlib-only interpreter. Disable ambient proxies,
    # retain normal TLS verification/redirects, and bound the streamed archive.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        response = opener.open(url, timeout=60)
    except urllib.error.HTTPError as error:
        if error.code != 618:
            raise
        # GitHub's CDN can serve a cached redirect after its download token expires.
        error.close()
        original = urllib.parse.urlsplit(url)
        query = original.query + "&" if original.query else ""
        fresh = original._replace(query=f"{query}vbot_retry={uuid.uuid4().hex}")
        response = opener.open(fresh.geturl(), timeout=60)
    with response:
        data = bytearray()
        while chunk := response.read(64 * 1024):
            data.extend(chunk)
            if len(data) > _MAX_BYTES:
                raise ValueError(f"The {label} archive exceeds its allowed size.")
    return data


def _read_binary(data: bytearray, name: str, url: str, label: str) -> bytes:
    if url.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            candidates = [
                item
                for item in archive.infolist()
                if not item.is_dir() and PurePosixPath(item.filename).name == name
            ]
            if len(candidates) == 1 and candidates[0].file_size <= _MAX_BYTES:
                return archive.read(candidates[0])
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            members = [
                item
                for item in archive.getmembers()
                if item.isfile() and PurePosixPath(item.name).name == name
            ]
            if len(members) == 1 and members[0].size <= _MAX_BYTES:
                extracted = archive.extractfile(members[0])
                if extracted is not None:
                    with extracted:
                        return extracted.read()
    raise ValueError(f"Invalid {label} archive layout.")


def provision_binary(
    destination: Path,
    artifact: dict[str, str],
    *,
    label: str,
    probe: tuple[str, bytes] | None,
    cached: Path | None,
) -> Path:
    """Atomically install the binary, reusing a verified local copy when available."""
    expected = artifact["binary_sha256"]
    if binary_matches(destination, expected):
        return destination
    if cached is not None and binary_matches(cached, expected):
        executable = cached.read_bytes()
        # Reusing a verified checkout binary is the same offline path as reusing the destination.
        probe = None
    else:
        url = artifact["url"]
        data = _download(url, label)
        if hashlib.sha256(data).hexdigest() != artifact["sha256"]:
            raise ValueError(f"The {label} archive failed integrity verification.")
        executable = _read_binary(data, destination.name, url, label)
    if hashlib.sha256(executable).hexdigest() != expected:
        raise ValueError(f"The extracted {label} executable failed integrity verification.")

    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{destination.stem}-", suffix=destination.suffix, dir=destination.parent
    )
    staging = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(executable)
            output.flush()
            os.fsync(output.fileno())
        staging.chmod(0o755)
        if probe is not None:
            argument, expected_output = probe
            result = subprocess.run(
                [str(staging), argument],
                capture_output=True,
                timeout=15,
                creationflags=subprocess_creation_flags(),
                check=False,
            )
            if result.returncode or not result.stdout.startswith(expected_output):
                raise ValueError(f"The pinned {label} failed its executable check on this host.")
        os.replace(staging, destination)
    finally:
        staging.unlink(missing_ok=True)
    return destination

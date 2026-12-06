"""Authenticated local control record for one running vBot server process."""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import secrets
import stat
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

import psutil  # type: ignore[import-untyped]

from core.utils.atomic import atomic_write_bytes
from core.utils.file_lock import acquire_file_lock, release_file_lock
from core.utils.file_status import exists_strict, is_dir_strict, is_link_status, stat_or_none

CONTROL_DIRECTORY_NAME = "runtime"
CONTROL_TOKEN_HEADER = "X-VBot-Control-Token"
CONTROL_SHUTDOWN_PATH = "/_vbot/control/shutdown"
# Optional: who asked for the shutdown; the server reports it in its stop line.
CONTROL_INITIATOR_HEADER = "X-VBot-Stop-Initiator"
STOP_INITIATORS = frozenset(
    {"cli", "scheduled_restart", "tray_quit", "tray_restart", "tray_stop", "update"}
)
UNKNOWN_STOP_INITIATOR = "unknown"
# Exit statuses of a server process that a supervisor must not answer with a restart:
# a failed application startup (uvicorn's own status for it) would fail again, and a
# stop whose Runtime shutdown failed was requested. A crash and a failed bind still
# end with other statuses.
STARTUP_FAILED_EXIT_CODE = 3
# sysexits EX_SOFTWARE.
SHUTDOWN_FAILED_EXIT_CODE = 70
CONTROL_RECORD_VERSION = 2
CONTROL_RECORD_MAX_BYTES = 16_384
CONTROL_TOKEN_BYTES = 32
# The control record carries the shutdown authority token; only the owner reads it.
CONTROL_RECORD_MODE = 0o600
_CLAIM_FILE_PATTERN = re.compile(r"^server-(\d{1,5})\.lock$")
_PSUTIL_PROCESS = psutil.Process


def process_started(process: psutil.Process) -> float:
    """When *process* started, as the value that identifies it beside its PID.

    psutil's creation time on Linux is the boot time plus the process's start
    since boot, and the boot time moves whenever the system clock is set, such
    as by NTP after a boot without a real-time clock. A recorded creation time
    would then no longer match its own process, so Linux identifies a process
    by its start since boot, which never moves. Elsewhere the creation time is
    fixed. Test doubles report their creation time unchanged.
    """
    created = float(process.create_time())
    if sys.platform.startswith("linux") and isinstance(process, _PSUTIL_PROCESS):
        return created - float(psutil.boot_time())
    return created


def _unlock_claim(handle: IO[bytes]) -> None:
    with suppress(OSError):
        release_file_lock(handle.fileno())


class ServerAdmissionBusyError(OSError):
    """Another process holds the data directory's server-admission fence."""


@contextmanager
def _lock_handle(handle: IO[bytes]) -> Iterator[None]:
    with handle:
        try:
            acquire_file_lock(handle.fileno())
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise ServerAdmissionBusyError(exc.errno, "Server admission is busy") from exc
            raise
        try:
            yield
        finally:
            _unlock_claim(handle)


@contextmanager
def _outer_admission(root: Path, *, create: bool) -> Iterator[bool]:
    """The sibling fence survives replacement of the root and is never unlinked."""
    key = hashlib.sha256(os.fsencode(os.path.normcase(root.name))).hexdigest()
    path = root.parent / f".vbot-server-admission-{key}.lock"
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    entry = stat_or_none(path, follow_symlinks=False)
    if entry is not None and (is_link_status(entry) or not stat.S_ISREG(entry.st_mode)):
        raise OSError(f"Invalid server admission lock: {path}")
    flags = os.O_RDWR | (os.O_CREAT if create else 0)
    if sys.platform != "win32":
        flags |= os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        handle = os.fdopen(os.open(path, flags, 0o600), "r+b")
    except FileNotFoundError:
        if create:
            raise
        yield False
        return
    with _lock_handle(handle):
        yield True


@contextmanager
def _inner_admission(root: Path) -> Iterator[None]:
    directory = root / CONTROL_DIRECTORY_NAME
    # Only a server with the outer fence may create a missing root.
    directory.mkdir(exist_ok=True)
    with _lock_handle((directory / "server-admission.lock").open("a+b")):
        yield


@contextmanager
def _server_admission_lock(root: Path, *, server_start: bool = False) -> Iterator[None]:
    with ExitStack() as locks:
        new = server_start and not exists_strict(root)
        outer = locks.enter_context(_outer_admission(root, create=new))
        if new and not exists_strict(root):
            from core.storage.layout import initialize_data_directory

            initialize_data_directory(root)
        locks.enter_context(_inner_admission(root))
        if not outer:
            # A reset may have published the sibling fence after our first lookup.
            # Existing roots otherwise need no write permission in their parent.
            locks.enter_context(_outer_admission(root, create=False))
        yield


def _require_offline(root: Path) -> None:
    ports = live_server_ports(root)
    if ports:
        raise OSError(
            "A vBot server still uses this data directory (port "
            + ", ".join(str(port) for port in ports)
            + "); stop it before changing the data"
        )


@contextmanager
def offline_data_removal(root: Path) -> Iterator[None]:
    """Fence a same-parent rename. Keep the outer lock until the move is recorded."""
    root = root.resolve()
    with _outer_admission(root, create=True), ExitStack() as legacy:
        if is_dir_strict(root):
            legacy.enter_context(_inner_admission(root))
            _require_offline(root)
            if sys.platform == "win32":
                # An open file in the tree prevents its Windows rename. All new
                # claims now check the outer lock. Windows also refuses the move
                # if a legacy server opens its inner or lifetime lock meanwhile.
                legacy.close()
        yield


@contextmanager
def offline_data_change(data_dir: str | Path) -> Iterator[None]:
    """Keep every server off this directory while an offline mutation settles.

    The caller stops its intended server first and restarts it after leaving.
    A live claim on any port or an unavailable claim inventory refuses before
    yielding. New servers cannot acquire their lifetime claims until this ends.
    """
    root = Path(data_dir).expanduser().resolve()
    if not is_dir_strict(root):
        raise FileNotFoundError(f"The data directory does not exist: {root}")
    with _server_admission_lock(root):
        _require_offline(root)
        yield


@contextmanager
def server_control_claim(data_dir: str | Path, port: int) -> Iterator[ServerControlRecord | None]:
    """Hold the OS-owned lifetime claim for one data-directory/port authority.

    Yields the control record of an earlier server process that ended without
    removing it, which its own shutdown does last: that process never finished
    its shutdown. ``None`` when no earlier record was left behind.
    """
    record_path = control_record_path(data_dir, port)
    lock_path = record_path.with_suffix(".lock")
    handle: IO[bytes] | None = None
    locked = False
    try:
        with _server_admission_lock(record_path.parent.parent, server_start=True):
            handle = lock_path.open("a+b")
            acquire_file_lock(handle.fileno())
            locked = True
        existing = read_server_control(data_dir, port)
        stale: ServerControlRecord | None = None
        if existing is not None and existing.pid != os.getpid():
            try:
                process = psutil.Process(existing.pid)
                alive = (
                    abs(process_started(process) - existing.process_create_time) < 0.001
                    and process.is_running()
                )
            except OSError, psutil.Error:
                alive = False
            if alive:
                raise RuntimeError("Another live server owns this control authority")
            stale = existing
        yield stale
    except OSError as exc:
        if not locked:
            raise RuntimeError("Could not reserve server control authority") from exc
        raise
    finally:
        if handle is not None:
            if locked:
                _unlock_claim(handle)
            handle.close()


def live_server_ports(data_dir: str | Path) -> tuple[int, ...]:
    """Ports whose lifetime claim a live server process holds in ``data_dir``.

    The operating system releases a claim when its process exits, so this
    sees every running vBot server on the data directory whatever its port,
    version or startup mode. A claim that cannot be probed counts as held.
    """

    directory = Path(data_dir).expanduser().resolve() / CONTROL_DIRECTORY_NAME
    try:
        entries = sorted(directory.iterdir())
    except FileNotFoundError:
        return ()
    ports: list[int] = []
    for entry in entries:
        match = _CLAIM_FILE_PATTERN.fullmatch(entry.name)
        if match is None or not 1 <= int(match.group(1)) <= 65_535:
            continue
        if _claim_held(entry):
            ports.append(int(match.group(1)))
    return tuple(ports)


def _claim_held(path: Path) -> bool:
    try:
        handle = path.open("r+b")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    with handle:
        try:
            acquire_file_lock(handle.fileno())
        except OSError:
            return True
        _unlock_claim(handle)
    return False


@dataclass(frozen=True, slots=True)
class ServerControlRecord:
    """Per-process authority required to request cooperative server shutdown."""

    pid: int
    process_create_time: float
    port: int
    token: str
    path: Path


def control_record_path(data_dir: str | Path, port: int) -> Path:
    """Return the target-specific local control-record path."""

    if not 1 <= port <= 65_535:
        raise ValueError("Server control port must be between 1 and 65535")
    return Path(data_dir).expanduser().resolve() / CONTROL_DIRECTORY_NAME / f"server-{port}.json"


def create_server_control(
    data_dir: str | Path,
    port: int,
    *,
    pid: int | None = None,
    process_create_time: float | None = None,
    token: str | None = None,
) -> ServerControlRecord:
    """Create and atomically persist fresh authority for the current server."""

    resolved_pid = os.getpid() if pid is None else pid
    if resolved_pid <= 0:
        raise ValueError("Server control PID must be positive")
    resolved_create_time = (
        process_started(psutil.Process(resolved_pid))
        if process_create_time is None
        else process_create_time
    )
    if (
        isinstance(resolved_create_time, bool)
        or not isinstance(resolved_create_time, (int, float))
        or not math.isfinite(resolved_create_time)
        or resolved_create_time <= 0
    ):
        raise ValueError("Server control process creation time must be positive and finite")
    resolved_token = token or secrets.token_urlsafe(CONTROL_TOKEN_BYTES)
    if not resolved_token:
        raise ValueError("Server control token must not be empty")
    path = control_record_path(data_dir, port)
    payload = json.dumps(
        {
            "version": CONTROL_RECORD_VERSION,
            "pid": resolved_pid,
            "process_create_time": resolved_create_time,
            "port": port,
            "token": resolved_token,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    atomic_write_bytes(path, payload, mode=CONTROL_RECORD_MODE, owner_only=True)
    return ServerControlRecord(
        pid=resolved_pid,
        process_create_time=float(resolved_create_time),
        port=port,
        token=resolved_token,
        path=path,
    )


def read_server_control(data_dir: str | Path, port: int) -> ServerControlRecord | None:
    """Read one valid control record without trusting arbitrary persisted fields."""

    path = control_record_path(data_dir, port)
    try:
        if path.stat().st_size > CONTROL_RECORD_MAX_BYTES:
            return None
        payload: Any = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("version") != CONTROL_RECORD_VERSION:
        return None
    pid = payload.get("pid")
    process_create_time = payload.get("process_create_time")
    stored_port = payload.get("port")
    token = payload.get("token")
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or pid <= 0
        or isinstance(process_create_time, bool)
        or not isinstance(process_create_time, (int, float))
        or not math.isfinite(process_create_time)
        or process_create_time <= 0
        or stored_port != port
        or not isinstance(token, str)
        or not token
    ):
        return None
    return ServerControlRecord(
        pid=pid,
        process_create_time=float(process_create_time),
        port=port,
        token=token,
        path=path,
    )


def remove_server_control(record: ServerControlRecord) -> None:
    """Remove the record only while it still belongs to this exact process."""

    current = read_server_control(record.path.parents[1], record.port)
    if current is None or current.pid != record.pid:
        return
    if not secrets.compare_digest(current.token, record.token):
        return
    with suppress(OSError):
        record.path.unlink()


def normalize_stop_initiator(value: str | None) -> str:
    """Return *value* when it names a known shutdown initiator, else ``unknown``."""

    return value if value in STOP_INITIATORS else UNKNOWN_STOP_INITIATOR


def is_authorized_control_token(provided: str | None, expected: str | None) -> bool:
    """Compare a supplied control token without exposing timing differences.

    Bytes are compared: ``compare_digest`` refuses non-ASCII text, and a header or
    RPC parameter may carry any.
    """

    if not provided or not expected:
        return False
    return secrets.compare_digest(
        provided.encode("utf-8", "surrogatepass"), expected.encode("utf-8", "surrogatepass")
    )


__all__ = [
    "CONTROL_INITIATOR_HEADER",
    "CONTROL_SHUTDOWN_PATH",
    "CONTROL_TOKEN_HEADER",
    "STOP_INITIATORS",
    "UNKNOWN_STOP_INITIATOR",
    "ServerAdmissionBusyError",
    "ServerControlRecord",
    "control_record_path",
    "create_server_control",
    "is_authorized_control_token",
    "live_server_ports",
    "normalize_stop_initiator",
    "offline_data_change",
    "offline_data_removal",
    "read_server_control",
    "remove_server_control",
    "server_control_claim",
]

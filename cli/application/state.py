"""Validated installation facts and durable operations for packaged applications."""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from core.access.config import (
    AccessConfig,
    AccessConfigError,
    access_config,
    access_config_from_record,
    check_bind_host,
    inferred_access_mode,
)
from core.utils.atomic import atomic_write_text, read_replaced_text
from core.utils.file_lock import acquire_file_lock, release_file_lock
from core.utils.file_status import exists_strict
from core.utils.host_platform import host_machine
from core.utils.ids import is_safe_id, new_id

SHAPES = frozenset({"server", "server-desktop", "desktop-client"})
TERMINAL = frozenset({"completed", "failed", "rolled_back", "needs_attention", "prepared"})
PHASES = TERMINAL | {
    "queued",
    "preparing",
    # Stored by earlier versions while the server drained accepted work; still a
    # valid record, never written now. Recovery runs such an operation again.
    "waiting_for_idle",
    "stopping",
    "activating",
    "verifying",
}
#: Terminal phases that end an update without activating its candidate as planned.
_FAILURE_PHASE_LEVELS = {
    "failed": logging.WARNING,
    "rolled_back": logging.WARNING,
    "needs_attention": logging.ERROR,
}
_UPDATE_LOGGER = logging.getLogger("vbot.application.update")
NATIVE_HOST_NAMES = frozenset(
    {
        "vbot.exe",
        "vbot.gui.exe",
        "vbot.python.exe",
        "vbot.server.exe",
        "vbot.desktop.exe",
        "vbot.update.exe",
    }
)


#: The update channels as ``application.json`` records them (``release_url``).
#: These GitHub API URLs are only the stored channel identity: installed
#: applications validate the recorded value against them, so they never change,
#: and nothing requests them. Downloads use ``CHANNEL_DOWNLOADS``.
CHANNEL_URLS = {
    "release": "https://api.github.com/repos/Vironnimo/vbot/releases/latest",
    "main": "https://api.github.com/repos/Vironnimo/vbot/releases/tags/main-build",
}
#: Where each update channel publishes its release identity, as
#: ``<base>/vbot-release.json``. CI publishes every green ``main`` commit to the
#: rolling ``main-build`` prerelease. Release downloads, unlike the GitHub API (60
#: anonymous requests per hour and IP), have no request limit.
CHANNEL_DOWNLOADS = {
    "release": "https://github.com/Vironnimo/vbot/releases/latest/download",
    "main": "https://github.com/Vironnimo/vbot/releases/download/main-build",
}
#: The assets of the tagged release ``v<version>`` download from ``<base>/v<version>``.
RELEASE_TAG_DOWNLOADS = "https://github.com/Vironnimo/vbot/releases/download"
_RELEASE_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


#: Set only for a tray host started by its predecessor's restart handoff.
HOST_SUCCESSOR_ENV = "VBOT_HOST_SUCCESSOR"


def child_environment(install: Installation) -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("VBOT_RUN_")
        and key
        not in {
            "VBOT_UPDATE_HANDOFF",
            HOST_SUCCESSOR_ENV,
            "PYTHONPATH",
            "PYTHONHOME",
            "VIRTUAL_ENV",
            "VBOT_DATA_DIR",
        }
    }
    environment["VBOT_INSTALL_ROOT"] = str(install.root)
    environment["PYTHONNOUSERSITE"] = "1"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    if os.name != "nt":
        # Native Windows hosts run in UTF-8 mode; a POSIX runtime needs it requested.
        environment["PYTHONUTF8"] = "1"
    return environment


class ApplicationError(ValueError):
    """An installation cannot safely perform the requested operation."""


class ApplicationLockBusyError(ApplicationError):
    """Another process owns the requested application lock."""


def normalize_release_version(value: str) -> str:
    """Accept an exact published release, with or without its tag's leading v."""
    version = value.removeprefix("v")
    if not _RELEASE_VERSION.fullmatch(version):
        raise ApplicationError("Select a release version in X.Y.Z or vX.Y.Z form")
    return version


def current_platform() -> str:
    """Name the package platform of this host, as release manifests record it."""
    machine = host_machine()
    if sys.platform == "win32" and machine in {"amd64", "x86_64"}:
        return "windows-x86_64"
    if sys.platform.startswith("linux"):
        architecture = {
            "x86_64": "x86_64",
            "amd64": "x86_64",
            "aarch64": "aarch64",
            "arm64": "aarch64",
        }
        if machine in architecture:
            return f"linux-{architecture[machine]}"
    raise ApplicationError(f"vBot packages are not available for {sys.platform} {machine}")


def package_name(shape: str, platform: str | None = None) -> str:
    """The update archive of one shape for one platform, as releases publish it."""
    return f"vbot-{platform or current_platform()}-{shape}.zip"


def timestamp() -> str:
    return datetime.now(UTC).isoformat()


def safe_id(value: Any) -> str:
    if not is_safe_id(value):
        raise ApplicationError("Invalid application version or operation identifier")
    return str(value)


def contained(root: Path, relative: str) -> Path:
    """Reject traversal and Windows reparse points before using managed paths."""
    if root.is_symlink() or root.is_junction():
        raise ApplicationError("Application root must not be a link or junction")
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise ApplicationError("Application path escapes its installation")
    current = path
    while current != root and current != current.parent:
        if current.is_symlink() or current.is_junction():
            raise ApplicationError("Application paths must not contain links or junctions")
        current = current.parent
    return path


def read_json(path: Path, *, limit: int = 1024 * 1024) -> dict[str, Any]:
    try:
        if path.stat().st_size > limit:
            raise ApplicationError(f"Application record is too large: {path.name}")
        value = json.loads(read_replaced_text(path))
    except ApplicationError:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise ApplicationError(f"Cannot read application record: {path.name}") from exc
    if not isinstance(value, dict):
        raise ApplicationError(f"Application record must be an object: {path.name}")
    return value


def write_json(path: Path, value: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n", mode=0o600)


@dataclass(frozen=True)
class Installation:
    root: Path
    install_shape: str
    server_host: str | None
    server_port: int | None
    server_data_directory: str | None
    release_url: str = CHANNEL_URLS["release"]
    release_public_key: str = ""
    #: The server's access mode and its options; ``None`` in a record written
    #: before access modes, whose mode follows ``server_host``.
    server_access: AccessConfig | None = None

    def __post_init__(self) -> None:
        if self.release_url not in CHANNEL_URLS.values():
            raise ApplicationError("Unknown application update channel")

    @property
    def owns_server(self) -> bool:
        return self.install_shape != "desktop-client"

    @property
    def access(self) -> AccessConfig | None:
        """The access configuration the installed server runs with; ``None`` without one."""
        if not self.owns_server:
            return None
        if self.server_access is not None:
            return self.server_access
        return access_config(inferred_access_mode(self.server_host or "127.0.0.1"))

    @property
    def bootstrap(self) -> Path:
        """The stable protocol-1 bootstrap that always runs the active version."""
        return self.root / ("vBot.exe" if os.name == "nt" else "vbot")

    @property
    def channel(self) -> str:
        """The update channel ``release_url`` publishes: ``release`` or ``main``."""
        return next(name for name, url in CHANNEL_URLS.items() if url == self.release_url)

    @property
    def download_base(self) -> str:
        """Where the channel's release identity downloads from."""
        return CHANNEL_DOWNLOADS[self.channel]

    def asset_base(self, version: object) -> str:
        """Where the assets of the release whose identity names ``version`` download from.

        The release channel pins the tag ``v<version>``: ``releases/latest`` can move
        to a newer release between reading the identity and downloading a package,
        which would mix two releases. The main channel has only ``main-build``.
        """
        if self.channel != "release":
            return self.download_base
        if not isinstance(version, str) or not _RELEASE_VERSION.fullmatch(version):
            raise ApplicationError("The latest release identity names no valid release version")
        return f"{RELEASE_TAG_DOWNLOADS}/v{version}"

    def version(self, version_id: str | None = None) -> Path:
        if version_id is None:
            try:
                version_id = (
                    contained(self.root, "active-version").read_text(encoding="ascii").strip()
                )
            except (OSError, UnicodeError) as exc:
                raise ApplicationError("The active application version is unavailable") from exc
        return contained(self.root, f"versions/{safe_id(version_id)}")

    def interpreter(self, version_id: str | None = None, role: str = "Python") -> Path:
        if role not in {"Python", "Server", "Desktop", "Update"}:
            raise ApplicationError("Unknown application process role")
        version = self.version(version_id)
        executable = (
            version / "runtime" / (f"vBot.{role}.exe" if os.name == "nt" else "bin/python3")
        )
        if not executable.is_file():
            raise ApplicationError(f"Application runtime is missing: {executable.name}")
        return executable

    def activate(self, version_id: str) -> None:
        from cli.application.packages import require_access_compatible_release

        candidate = self.version(version_id)
        if not (candidate / "release.json").is_file():
            raise ApplicationError("Cannot activate an incomplete application version")
        require_access_compatible_release(
            read_json(candidate / "release.json", limit=32 * 1024**2), self.access
        )
        atomic_write_text(contained(self.root, "active-version"), safe_id(version_id) + "\n")

    def save(self) -> None:
        """Write the record; fields a newer version added and this one does not know stay."""
        path = self.root / "application.json"
        try:
            value = read_json(path)
        except ApplicationError as exc:
            if not isinstance(exc.__cause__, FileNotFoundError):
                raise
            value = {}
        value.update(self.to_record())
        if self.server_access is None:
            value.pop("server_access", None)
        write_json(path, value)

    def to_record(self) -> dict[str, Any]:
        known = asdict(self)
        known.pop("root")
        known.pop("server_access")
        if self.server_access is not None:
            known["server_access"] = self.server_access.to_record()
        known["schema_version"] = 1
        return known


def load_installation(root: Path) -> Installation:
    root = root.expanduser().absolute()
    value = read_json(contained(root, "application.json"))
    if value.get("schema_version") != 1 or value.get("install_shape") not in SHAPES:
        raise ApplicationError("Unsupported application installation record")
    shape = value["install_shape"]
    host, port, data = (
        value.get(name) for name in ("server_host", "server_port", "server_data_directory")
    )
    if shape == "desktop-client":
        if any(item is not None for item in (host, port, data)):
            raise ApplicationError("A Desktop Client must not own a server target")
    elif (
        not isinstance(host, str)
        or not host
        or type(port) is not int
        or not 1 <= port <= 65535
        or not isinstance(data, str)
        or not Path(data).is_absolute()
    ):
        raise ApplicationError("Application server target is incomplete")
    url, key = value.get("release_url"), value.get("release_public_key")
    if not isinstance(url, str) or url not in CHANNEL_URLS.values() or not isinstance(key, str):
        raise ApplicationError("Invalid application release configuration")
    access = _recorded_access(value.get("server_access"), shape, host)
    return Installation(root, shape, host, port, data, url, key, access)


def _recorded_access(value: Any, shape: str, host: Any) -> AccessConfig | None:
    if value is None:
        return None
    if shape == "desktop-client":
        raise ApplicationError("A Desktop Client must not record a server access mode")
    try:
        access = access_config_from_record(value)
        check_bind_host(access, str(host))
    except AccessConfigError as exc:
        raise ApplicationError(f"Invalid recorded server access configuration: {exc}") from exc
    return access


def _module_install_root(source: Path) -> Path | None:
    """Return the recorded install containing one loaded application payload."""

    app = source.resolve().parents[2]
    if app.name != "app" or app.parent.parent.name != "versions":
        return None
    root = app.parent.parent.parent
    # The loaded package layout establishes provenance even when the record is
    # missing or unavailable. Loading it must fail, never fall back to another
    # installation or a weaker data-directory access record.
    return root


def loaded_version_id(source: Path) -> str | None:
    """Return the installed version whose payload holds one loaded ``cli/application`` module.

    ``None`` when the module does not run from a recorded installation's payload,
    for example from a development checkout.
    """

    if _module_install_root(source) is None:
        return None
    version = source.resolve().parents[3].name
    return version if is_safe_id(version) else None


def _native_install_root(executable: Path) -> Path | None:
    """Return the install recorded by a native vBot host path, when available."""

    executable = executable.resolve()
    if executable.name.casefold() not in NATIVE_HOST_NAMES:
        return None
    candidates = (executable.parent, executable.parent.parent.parent.parent)
    for path in candidates:
        try:
            if exists_strict(path / "application.json"):
                return path
        except OSError as exc:
            raise ApplicationError("Cannot check application record: application.json") from exc
    return None


def discover(root: Path | None = None) -> Installation | None:
    if root is not None:
        return load_installation(root)
    # Loaded packaged code and its native host are stronger provenance than an
    # inherited environment. In particular, the CLI of a development checkout
    # spawned by a packaged server must not adopt that installation even though
    # Bash preserves server context.
    module_root = _module_install_root(Path(__file__))
    if module_root is not None:
        return load_installation(module_root)
    executable = Path(sys.executable)
    native_root = _native_install_root(executable)
    if native_root is not None:
        return load_installation(native_root)
    # Temporary native payloads used during install do not yet have a recorded
    # ancestor, so their native host may use the explicit destination root.
    if executable.name.casefold() in NATIVE_HOST_NAMES:
        explicit = os.environ.get("VBOT_INSTALL_ROOT")
        if explicit:
            return load_installation(Path(explicit))
    return None


def ensure_not_removing(root: Path) -> None:
    if exists_strict(contained(root, "removal-pending.json"), follow_symlinks=False):
        raise ApplicationError(
            "Application removal is pending. Finish the uninstaller, or after an interrupted "
            "removal inspect the installation and run vbot application removal-reset"
        )


@contextmanager
def exclusive(
    root: Path,
    name: str = "operation",
    *,
    timeout: float = 0,
    allow_removal: bool = False,
    create_root: bool = True,
    busy_message: str = "Another application operation is running",
) -> Iterator[None]:
    """An OS-owned lock: process death releases it; age never breaks it."""
    path = contained(root, f".{safe_id(name)}.lock")
    if create_root:
        path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                acquire_file_lock(handle.fileno())
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
                    raise
                if time.monotonic() >= deadline:
                    raise ApplicationLockBusyError(busy_message) from exc
                time.sleep(0.1)
        try:
            if name in {"operation", "host"} and not allow_removal:
                ensure_not_removing(root)
            yield
        finally:
            release_file_lock(handle.fileno())


@dataclass
class Operation:
    id: str
    phase: str = "queued"
    message: str = "Update accepted"
    created_at: str = field(default_factory=timestamp)
    updated_at: str = field(default_factory=timestamp)
    previous_version: str | None = None
    candidate_version: str | None = None
    previous_label: str | None = None
    target_label: str | None = None
    package: str | None = None
    local_package: bool = False
    restart: bool = True
    server_was_running: bool = False
    handoff_ticket: str | None = None
    error: str | None = None
    worker_pid: int | None = None
    worker_created: float | None = None
    release_version: str | None = None
    reviewed_version_id: str | None = None
    candidate_manifest_sha256: str | None = None
    candidate_notes_expected: bool = False
    rollback: bool = False
    rollback_source: str | None = None
    restore_snapshot: str | None = None
    data_snapshot: str | None = None
    data_restore_started: bool = False
    order_at: str | None = None

    @property
    def order_key(self) -> str:
        """Dispatch order even when the wall clock repeats or moves backwards."""
        return self.order_at or self.created_at

    @property
    def terminal(self) -> bool:
        return self.phase in TERMINAL

    def duration(self) -> str | None:
        """Time from the update request to its saved outcome, e.g. ``2m 05s``."""
        try:
            elapsed = datetime.fromisoformat(self.updated_at) - datetime.fromisoformat(
                self.created_at
            )
        except TypeError, ValueError:
            return None
        seconds = round(elapsed.total_seconds())
        if seconds < 0:
            return None
        return f"{seconds}s" if seconds < 60 else f"{seconds // 60}m {seconds % 60:02d}s"

    def save(self, install: Installation) -> None:
        self.updated_at = timestamp()
        value = asdict(self)
        # Keep display and recovery metadata outside the original record shape.
        # Admission prevents predecessor hosts from rewriting this sidecar.
        labels = {name: value.pop(name) for name in _OPERATION_DETAILS}
        labels["reviewed_version_id"] = value.pop("reviewed_version_id")
        labels["candidate_manifest_sha256"] = value.pop("candidate_manifest_sha256")
        labels["candidate_notes_expected"] = value.pop("candidate_notes_expected")
        if (order_at := value.pop("order_at")) is not None:
            labels["order_at"] = order_at
        write_json(contained(install.root, f"operations/details/{safe_id(self.id)}.json"), labels)
        # Ordinary updates retain the original record shape. Explicit switches
        # also mark their target intent in the root record's schema version.
        value["schema_version"] = 2 if self.release_version is not None or self.rollback else 1
        write_json(contained(install.root, f"operations/{safe_id(self.id)}.json"), value)

    def transition(self, install: Installation, phase: str, message: str) -> None:
        if phase not in PHASES:
            raise ApplicationError("Unknown update phase")
        previous_phase = self.phase
        self.phase, self.message = phase, message
        self.save(install)
        if phase == previous_phase:
            # Progress within one phase (download, unpack, snapshot steps).
            _UPDATE_LOGGER.debug(
                "Application update progressed (operation=%s phase=%s step=%s)",
                self.id,
                phase,
                json.dumps(message, ensure_ascii=False),
            )
            return
        fields = [
            f"operation={self.id}",
            f"kind={'package' if self.package else 'online'}",
            f"from={previous_phase}",
            f"to={phase}",
        ]
        for name in ("previous_version", "candidate_version"):
            value = getattr(self, name)
            if value is not None:
                fields.append(f"{name}={value}")
        level = _FAILURE_PHASE_LEVELS.get(phase, logging.INFO)
        if level > logging.INFO and self.error:
            fields.append(f"error={json.dumps(self.error, ensure_ascii=False)}")
        _UPDATE_LOGGER.log(level, "Application update phase changed (%s)", " ".join(fields))


_OPERATION_DETAILS = (
    "previous_label",
    "target_label",
    "release_version",
    "rollback",
    "rollback_source",
    "restore_snapshot",
    "data_snapshot",
    "data_restore_started",
)


def _requires_operation_details(install: Installation, value: dict[str, Any], schema: int) -> bool:
    if schema == 2:
        return True
    previous = value.get("previous_version")
    # A predecessor tray can still queue an ordinary update after activation.
    # A supported worker writes full details and refuses that host before work.
    if previous is None or value["phase"] == "queued":
        return False
    try:
        release = read_json(install.version(previous) / "release.json", limit=32 * 1024**2)
    except ApplicationError as exc:
        if not isinstance(exc.__cause__, FileNotFoundError):
            raise
        # Retention can remove the payloads of completed historical operations.
        return False
    return release.get("version_switch_protocol") == 1


def load_operation(install: Installation, operation_id: str) -> Operation:
    try:
        value = read_json(contained(install.root, f"operations/{safe_id(operation_id)}.json"))
    except ApplicationError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            raise ApplicationError(
                f"No recorded update operation {operation_id}. "
                "Use vbot update status to see the latest operation."
            ) from exc
        raise
    schema = value.pop("schema_version", None)
    if type(schema) is not int or schema not in {1, 2} or value.get("id") != operation_id:
        raise ApplicationError("Unsupported update operation record")
    if value.get("phase") not in PHASES:
        raise ApplicationError("Invalid update operation phase")
    for name in ("previous_version", "candidate_version"):
        if value.get(name) is not None:
            safe_id(value[name])
    for name in ("local_package", "restart", "server_was_running"):
        if type(value.get(name)) is not bool:
            raise ApplicationError("Invalid update operation policy")
    if "order_at" in value:
        raise ApplicationError("Invalid update operation metadata")
    for name in ("message", "created_at", "updated_at"):
        if not isinstance(value.get(name), str):
            raise ApplicationError("Invalid update operation metadata")
    for name in ("package", "handoff_ticket", "error", "previous_label", "target_label"):
        if value.get(name) is not None and not isinstance(value[name], str):
            raise ApplicationError("Invalid update operation reference")
    if value.get("worker_pid") is not None and (
        type(value["worker_pid"]) is not int or value["worker_pid"] <= 0
    ):
        raise ApplicationError("Invalid update worker identity")
    if value.get("worker_created") is not None and (
        type(value["worker_created"]) not in {int, float} or value["worker_created"] <= 0
    ):
        raise ApplicationError("Invalid update worker creation time")
    details = contained(install.root, f"operations/details/{safe_id(operation_id)}.json")
    try:
        labels = read_json(details, limit=4096)
    except ApplicationError as exc:
        if not isinstance(exc.__cause__, FileNotFoundError):
            raise
        if _requires_operation_details(install, value, schema):
            raise ApplicationError("Required version switching details are unavailable") from exc
        labels = None
    if labels is not None:
        if "order_at" in labels:
            order_at = labels["order_at"]
            if not isinstance(order_at, str) or order_at <= value["created_at"]:
                raise ApplicationError("Invalid update operation metadata")
            try:
                ordered = datetime.fromisoformat(order_at)
            except ValueError as exc:
                raise ApplicationError("Invalid update operation metadata") from exc
            if ordered.tzinfo != UTC or ordered.isoformat() != order_at:
                raise ApplicationError("Invalid update operation metadata")
            value["order_at"] = order_at
        if not set(_OPERATION_DETAILS).issubset(labels) and _requires_operation_details(
            install, value, schema
        ):
            raise ApplicationError("Required version switching details are incomplete")
        for name in ("previous_label", "target_label"):
            label = labels.get(name)
            if label is not None and (
                not isinstance(label, str) or len(label) > 200 or not label.isprintable()
            ):
                raise ApplicationError("Invalid update version label")
            value[name] = label
        if labels.get("reviewed_version_id") is not None:
            value["reviewed_version_id"] = safe_id(labels["reviewed_version_id"])
        manifest_sha256 = labels.get("candidate_manifest_sha256")
        if manifest_sha256 is not None:
            if not isinstance(manifest_sha256, str) or not re.fullmatch(
                r"[0-9a-f]{64}", manifest_sha256
            ):
                raise ApplicationError("Invalid update candidate manifest digest")
            value["candidate_manifest_sha256"] = manifest_sha256
        release_version = labels.get("release_version")
        if release_version is not None:
            if not isinstance(release_version, str):
                raise ApplicationError("Invalid selected release version")
            value["release_version"] = normalize_release_version(release_version)
        for name in ("rollback", "data_restore_started", "candidate_notes_expected"):
            if name in labels:
                if type(labels[name]) is not bool:
                    raise ApplicationError("Invalid version switching policy")
                value[name] = labels[name]
        if labels.get("rollback_source") is not None:
            value["rollback_source"] = safe_id(labels["rollback_source"])
        for name in ("restore_snapshot", "data_snapshot"):
            snapshot = labels.get(name)
            if snapshot is not None:
                if not isinstance(snapshot, str) or not is_safe_id(snapshot.lower()):
                    raise ApplicationError("Invalid application data snapshot reference")
                value[name] = snapshot
    if schema == 2 and not (value.get("release_version") is not None or value.get("rollback")):
        raise ApplicationError("The version switching request has lost its selected target")
    try:
        return Operation(**value)
    except TypeError as exc:
        raise ApplicationError("Invalid update operation fields") from exc


def operations(install: Installation) -> list[Operation]:
    directory = contained(install.root, "operations")
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return []
    # glob suppresses enumeration errors. An unavailable inventory must not
    # look empty to update admission, uninstall, or fallback-version retention.
    return sorted(
        (load_operation(install, path.stem) for path in entries if path.match("*.json")),
        key=lambda value: value.order_key,
        reverse=True,
    )


def create_operation(
    install: Installation, *, latest: Operation | None, **kwargs: Any
) -> Operation:
    # The caller holds the dispatch lock from inventory through atomic publication.
    directory = contained(install.root, "operations")
    directory.mkdir(parents=True, exist_ok=True)

    def claim(candidate: str) -> bool:
        return not exists_strict(directory / f"{candidate}.json", follow_symlinks=False)

    operation = Operation(id=new_id("upd", claim=claim), created_at=timestamp(), **kwargs)
    if latest is not None and operation.created_at <= latest.order_key:
        try:
            previous = datetime.fromisoformat(latest.order_key)
            operation.order_at = (previous + timedelta(microseconds=1)).isoformat()
        except (ValueError, OverflowError) as exc:
            raise ApplicationError("Invalid update operation metadata") from exc
        if previous.tzinfo != UTC or operation.order_at <= latest.order_key:
            raise ApplicationError("Invalid update operation metadata")
    operation.save(install)
    return operation

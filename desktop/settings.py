"""Per-user Desktop settings store for the vBot pywebview accessor.

Desktop preferences live in the OS per-user config directory, never beside the
program (a real install puts the program inside a package/venv that is not
user-writable and is replaced on update) and never in the shared server
``data_dir`` (that directory belongs to the selected vBot instance).

The on-disk schema is::

    {
      "servers": [{"host": "...", "port": 22332, "label": "...", "scheme": "https"}],
      "last_used": {"host": "...", "port": 22332, "scheme": "https"},
      "window": {"width": 1280, "height": 800},
      "zoom": {"percent": 100},
      "microphone": {...},
      "audio_ducking": {"enabled": true, "level": 0.25},
      "wakeword": {...},
      "live_voice": {"hotkey": {...}},
      "dictation": {...}
    }

``servers`` is the list of remembered targets, ``last_used`` points at the
target to auto-connect on launch (a ``{host, port}`` reference, not an index, so
it survives list reordering). ``scheme`` is present only for a server reached
over ``https://`` (its ``host`` is then the lower-case domain and ``port`` the
effective port); without it an entry is ``http://<host>:<port>/``, as every
earlier file wrote it. ``zoom`` holds the page zoom level (:mod:`desktop.zoom`).
``microphone`` holds the input device and echo cancellation every Desktop speech
feature uses (:mod:`desktop.speech.microphone`). ``audio_ducking`` controls
how much short recordings lower other apps' volume (:mod:`desktop.speech.ducking`).
``wakeword`` holds the Voice configuration
(owner: :mod:`desktop.wakeword.config`), ``live_voice`` holds the Desktop-only
Live voice start preferences (the global hotkey), and ``dictation`` holds the
dictation shortcut and mode (owner: :mod:`desktop.dictation`). Section owners
read and write through :func:`read_section` / :func:`update_section`
(:func:`update_sections` for a change spanning sections). Reads tolerate a
malformed file by returning defaults; writes preserve unrelated top-level keys
so one concern never clobbers another.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any, TypeGuard

logger = logging.getLogger("vbot.desktop.settings")

APP_CONFIG_DIR_NAME = "vbot"
SETTINGS_FILE_NAME = "settings.json"
SERVERS_KEY = "servers"
COMPUTER_SHARING_KEY = "computer_sharing"
LAST_USED_KEY = "last_used"
WINDOW_KEY = "window"
MICROPHONE_KEY = "microphone"
WAKEWORD_KEY = "wakeword"
LIVE_VOICE_KEY = "live_voice"
DICTATION_KEY = "dictation"
SCHEME_KEY = "scheme"
HTTP_SCHEME = "http"
HTTPS_SCHEME = "https"
# Read and write both retry a few times on transient I/O errors (e.g. a
# Windows file lock from antivirus or another accessor) before giving up.
_IO_RETRY_ATTEMPTS = 3
_IO_RETRY_BASE_DELAY_SECONDS = 0.05

# pywebview may dispatch bridge calls on different threads. All sections share
# one JSON document, so each section update must hold the same per-file lock for
# its complete read-modify-write transaction. The registry also coordinates
# callers that independently resolve the default settings path.
_SETTINGS_LOCKS_GUARD = threading.Lock()
_SETTINGS_LOCKS: dict[str, threading.RLock] = {}
_SETTINGS_CACHE: dict[Path, tuple[tuple[int, ...], dict[str, Any]]] = {}


def resolve_config_dir(
    os_name: str,
    environ: Mapping[str, str],
    home: PurePath,
) -> PurePath:
    """Resolve the per-user config dir from explicit platform inputs.

    Windows (``os_name == "nt"``) uses ``%APPDATA%\\vbot`` (falling back to
    ``<home>\\AppData\\Roaming\\vbot`` when ``APPDATA`` is unset); every other
    platform follows the XDG base directory convention — ``$XDG_CONFIG_HOME/vbot``
    when set, else ``~/.config/vbot``. macOS falls into the XDG branch until a Mac
    installer exists. Pure inputs make both branches testable on any host without
    mutating the global ``os.name`` (which would break ``pathlib`` flavor
    selection).
    """

    if os_name == "nt":
        appdata = environ.get("APPDATA")
        base: PurePath = PureWindowsPath(appdata) if appdata else home / "AppData" / "Roaming"
        return base / APP_CONFIG_DIR_NAME

    xdg_config_home = environ.get("XDG_CONFIG_HOME")
    base = PurePosixPath(xdg_config_home) if xdg_config_home else home / ".config"
    return base / APP_CONFIG_DIR_NAME


def config_dir() -> Path:
    """Return the per-user Desktop config directory for the current host.

    Thin binding of :func:`resolve_config_dir` to the live platform; the policy
    (Windows ``%APPDATA%`` vs XDG) lives there. The directory is not created here
    — writers create it on demand.
    """

    return Path(resolve_config_dir(os.name, os.environ, Path.home()))


def settings_path(base_dir: Path | None = None) -> Path:
    """Return the Desktop settings file path inside the per-user config dir."""

    return (base_dir if base_dir is not None else config_dir()) / SETTINGS_FILE_NAME


def read_settings(path: Path | None = None) -> dict[str, Any]:
    """Read Desktop settings, defaulting to empty settings.

    A missing file, an unreadable file, or malformed/non-object JSON all yield
    an empty dict rather than raising, so a corrupt file never crashes launch.
    """

    resolved_path = _resolve_settings_path(path)
    with _settings_lock(resolved_path):
        try:
            return _read_settings_unlocked(resolved_path, for_update=False)
        except OSError, ValueError:
            return {}


def finite_json_float(token: str) -> float:
    """Reject non-finite JSON numbers, including exponents that overflow a float."""
    number = float(token)
    if not math.isfinite(number):
        raise ValueError("Desktop JSON numbers must be finite")
    return number


def _read_settings_unlocked(resolved_path: Path, *, for_update: bool = True) -> dict[str, Any]:
    """Read under the file lock, retaining read failures for mutation callers."""

    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        for key, value in pairs:
            if key in fields:
                raise ValueError(
                    f"Remove duplicate JSON key {key!r} in {resolved_path} before saving."
                )
            fields[key] = value
        return fields

    def signature(status: os.stat_result) -> tuple[int, ...]:
        return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns

    # A cached read contains only the last value for each key.
    cached = None if for_update else _SETTINGS_CACHE.get(resolved_path)
    for attempt in range(_IO_RETRY_ATTEMPTS):
        try:
            # A lock or ACL can deny reads while leaving file metadata unchanged.
            with resolved_path.open(encoding="utf-8") as stream:
                opened = signature(os.fstat(stream.fileno()))
                if cached and cached[0] == opened:
                    return copy.deepcopy(cached[1])
                data: dict[str, Any] = json.load(
                    stream,
                    object_pairs_hook=unique_fields if for_update else None,
                    parse_constant=finite_json_float,
                    parse_float=finite_json_float,
                )
                if not isinstance(data, dict):
                    raise ValueError("Desktop settings must be a JSON object")
                # Copying nested containers can exhaust the recursion limit
                # even when the JSON decoder could parse the document.
                if opened == signature(os.fstat(stream.fileno())):
                    _SETTINGS_CACHE[resolved_path] = (opened, copy.deepcopy(data))
        except RecursionError as error:
            raise ValueError("Desktop settings exceed the nesting limit") from error
        except PermissionError:
            if attempt < _IO_RETRY_ATTEMPTS - 1:
                time.sleep(_IO_RETRY_BASE_DELAY_SECONDS * (attempt + 1))
                continue
            raise
        except FileNotFoundError:
            # A dangling link is still an existing entry. Replacing it would
            # silently detach these preferences from the user's chosen file.
            try:
                resolved_path.lstat()
            except FileNotFoundError:
                return {}
            raise
        else:
            break
    return data


def _write_settings_unlocked(settings: dict[str, Any], resolved_path: Path) -> None:
    """Write a resolved settings path while its caller owns the file lock."""

    payload = json.dumps(settings, indent=2, sort_keys=True, allow_nan=False) + "\n"

    for attempt in range(_IO_RETRY_ATTEMPTS):
        try:
            resolved_path.parent.mkdir(parents=True, exist_ok=True)
            # Leaving the block removes the temporary file unless it replaced the settings.
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=resolved_path.parent,
                delete_on_close=False,
                prefix=f".{resolved_path.name}.",
                suffix=".tmp",
            ) as temporary_file:
                temporary_file.write(payload)
                temporary_file.close()
                Path(temporary_file.name).replace(resolved_path)
                _SETTINGS_CACHE.pop(resolved_path, None)
            return
        except OSError:
            if attempt < _IO_RETRY_ATTEMPTS - 1:
                time.sleep(_IO_RETRY_BASE_DELAY_SECONDS * (attempt + 1))
                continue
            logger.error(
                "Desktop settings could not be persisted after %s attempts: %s",
                _IO_RETRY_ATTEMPTS,
                resolved_path,
                exc_info=True,
            )
            raise


def read_servers(path: Path | None = None, *, strict: bool = False) -> list[dict[str, Any]]:
    """Return the remembered-servers list, ignoring malformed entries.

    Each kept entry is a dict with a string ``host`` and an integer ``port``; an
    optional ``label`` string is carried through when present. Anything that does
    not fit that shape is dropped rather than raising, so a hand-edited file with
    one bad entry still yields the usable ones.
    """

    if strict:
        # A removal lookup must not mistake a failed read for an absent target.
        resolved_path = _resolve_settings_path(path)
        with _settings_lock(resolved_path):
            return _normalized_servers(_read_settings_unlocked(resolved_path))
    return _normalized_servers(read_settings(path))


def read_server_selection(
    path: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Read the remembered servers and launch target from the same document."""
    full = read_settings(path)
    return _normalized_servers(full), _normalize_target_reference(full.get(LAST_USED_KEY))


def _normalized_servers(full: dict[str, Any], *, for_update: bool = False) -> list[dict[str, Any]]:
    raw_servers = full.get(SERVERS_KEY)
    if not isinstance(raw_servers, list):
        return []
    servers: list[dict[str, Any]] = []
    for entry in raw_servers:
        server = _normalize_server_entry(entry)
        if server is not None:
            if for_update:
                server.update(_server_extras(entry))
            servers.append(server)
    return servers


def _server_extras(entry: dict[str, Any]) -> dict[str, Any]:
    """Keep later Desktop fields in editable copies, out of the public read result."""
    return {
        key: copy.deepcopy(value)
        for key, value in entry.items()
        if key not in {"host", "port", "label", SCHEME_KEY}
    }


def update_servers(
    mutate: Callable[[list[dict[str, Any]]], list[dict[str, Any]] | None],
    path: Path | None = None,
    *,
    forget_origin: str | None = None,
) -> bool:
    """Edit one snapshot, clearing last-used and sharing grants on removal.

    Returning None cancels the edit without normalizing the stored entries.
    """

    resolved_path = _resolve_settings_path(path)
    with _settings_lock(resolved_path):
        full = _read_settings_unlocked(resolved_path)
        current = _normalized_servers(full, for_update=True)
        last_used = _normalize_target_reference(full.get(LAST_USED_KEY))
        was_listed = last_used is not None and any(
            _normalize_target_reference(item) == last_used for item in current
        )
        servers = mutate(current)
        if servers is None:
            return False
        changed = not _same_json(full.get(SERVERS_KEY), servers)
        full[SERVERS_KEY] = servers
        if was_listed and not any(
            _normalize_target_reference(item) == last_used for item in servers
        ):
            del full[LAST_USED_KEY]
            changed = True
        if changed:
            sharing = full.get(COMPUTER_SHARING_KEY)
            if forget_origin is not None and isinstance(sharing, dict):
                for section in ("servers", "capability_sources"):
                    by_origin = sharing.get(section)
                    if isinstance(by_origin, dict):
                        by_origin.pop(forget_origin, None)
            _write_settings_unlocked(full, resolved_path)
        return changed


def read_last_used(path: Path | None = None) -> dict[str, Any] | None:
    """Return the last-used target reference, or ``None`` when unset/malformed."""

    full = read_settings(path)
    return _normalize_target_reference(full.get(LAST_USED_KEY))


def write_last_used(
    host: str, port: int, path: Path | None = None, *, scheme: str = HTTP_SCHEME
) -> None:
    """Persist the last-used target reference, preserving other settings keys."""

    reference: dict[str, Any] = {"host": host, "port": port}
    if scheme == HTTPS_SCHEME:
        reference[SCHEME_KEY] = HTTPS_SCHEME

    def select(saved: dict[str, Any]) -> dict[str, Any]:
        # Extra fields belong to this target. Never carry them to another one.
        if _normalize_target_reference(saved) == reference:
            return {**_server_extras(saved), **reference}
        return reference

    update_section(LAST_USED_KEY, select, path)


def read_window_size(path: Path | None = None) -> tuple[int, int] | None:
    """Return the last Desktop window size, or ``None`` when unset/malformed."""

    full = read_settings(path)
    window = full.get(WINDOW_KEY)
    if not isinstance(window, dict):
        return None
    width = window.get("width")
    height = window.get("height")
    if not _valid_window_dimension(width) or not _valid_window_dimension(height):
        return None
    return int(width), int(height)


def write_window_size(width: int, height: int, path: Path | None = None) -> None:
    """Persist the Desktop window size while preserving other settings keys."""

    if not _valid_window_dimension(width) or not _valid_window_dimension(height):
        raise ValueError("window width and height must be positive integers")
    update_section(WINDOW_KEY, lambda saved: {**saved, "width": width, "height": height}, path)


def read_section(key: str, path: Path | None = None) -> dict[str, Any]:
    """Return an isolated copy of one raw top-level settings object.

    A missing, non-object, or unreadable section yields an empty dict; the
    section's owner interprets and validates its fields.
    """

    section = read_settings(path).get(key)
    if not isinstance(section, dict):
        return {}
    return section


def update_section(
    key: str,
    mutate: Callable[[dict[str, Any]], dict[str, Any]],
    path: Path | None = None,
) -> dict[str, Any]:
    """Apply ``mutate`` to one top-level section as a serialized transaction.

    ``mutate`` receives an isolated copy of the stored section (``{}`` when it
    is missing or not an object) and returns the complete new section. Other
    settings keys are preserved, an unchanged section is not rewritten, and an
    exception from ``mutate`` or an unreadable settings file leaves the file
    untouched. Returns an isolated copy of the stored section.
    """

    resolved_path = _resolve_settings_path(path)
    with _settings_lock(resolved_path):
        full = _read_settings_unlocked(resolved_path)
        stored = full.get(key)
        current = copy.deepcopy(stored) if isinstance(stored, dict) else {}
        updated = mutate(copy.deepcopy(current))
        if not isinstance(updated, dict):
            raise TypeError(f"Settings section {key!r} must be an object")
        if not _same_json(current, updated):
            full[key] = copy.deepcopy(updated)
            _write_settings_unlocked(full, resolved_path)
        return copy.deepcopy(updated)


def update_sections(
    keys: tuple[str, ...],
    mutate: Callable[[dict[str, dict[str, Any]]], dict[str, dict[str, Any]]],
    path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Apply ``mutate`` to several top-level sections as one serialized transaction.

    ``mutate`` receives ``{key: isolated section copy}`` for every key (``{}``
    when missing or not an object) and returns the complete new sections for
    the same keys. Like :func:`update_section`, other keys are preserved, an
    unchanged document is not rewritten, and an exception leaves the file
    untouched. Returns isolated copies of the stored sections.
    """

    resolved_path = _resolve_settings_path(path)
    with _settings_lock(resolved_path):
        full = _read_settings_unlocked(resolved_path)
        current = {
            key: copy.deepcopy(full[key]) if isinstance(full.get(key), dict) else {} for key in keys
        }
        updated = mutate(copy.deepcopy(current))
        if set(updated) != set(keys) or not all(isinstance(v, dict) for v in updated.values()):
            raise TypeError(f"Settings sections {keys!r} must all be returned as objects")
        changed = [key for key in keys if not _same_json(current[key], updated[key])]
        for key in changed:
            full[key] = copy.deepcopy(updated[key])
        if changed:
            _write_settings_unlocked(full, resolved_path)
        return copy.deepcopy(updated)


def _same_json(stored: Any, updated: Any) -> bool:
    """Compare the values as persisted, including integer, float and boolean types."""
    return json.dumps(stored, sort_keys=True) == json.dumps(updated, sort_keys=True)


def _resolve_settings_path(path: Path | None) -> Path:
    """Resolve an explicit or default path once for a complete store operation."""

    return (path if path is not None else settings_path()).absolute()


def _settings_lock(resolved_path: Path) -> threading.RLock:
    """Return the process-wide transaction lock for one settings file."""

    key = os.path.normcase(os.path.abspath(os.fspath(resolved_path)))
    with _SETTINGS_LOCKS_GUARD:
        lock = _SETTINGS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SETTINGS_LOCKS[key] = lock
        return lock


def _normalize_server_entry(entry: Any) -> dict[str, Any] | None:
    """Return a clean ``{host, port[, label][, scheme]}`` dict, or ``None`` when invalid.

    ``scheme`` is kept only as ``"https"``; any other value is a server a later
    Desktop added over a scheme this one cannot reach, so the entry is dropped
    rather than misread as HTTP.
    """

    if not isinstance(entry, dict):
        return None
    host = entry.get("host")
    port = entry.get("port")
    if not isinstance(host, str) or not host:
        return None
    # bool is an int subclass; an accidental True/False port is not a valid port.
    if not isinstance(port, int) or isinstance(port, bool):
        return None
    server: dict[str, Any] = {"host": host, "port": port}
    label = entry.get("label")
    if isinstance(label, str):
        server["label"] = label
    scheme = entry.get(SCHEME_KEY, HTTP_SCHEME)
    if scheme == HTTPS_SCHEME:
        server[SCHEME_KEY] = HTTPS_SCHEME
    elif scheme != HTTP_SCHEME:
        return None
    return server


def _normalize_target_reference(reference: Any) -> dict[str, Any] | None:
    """Return a clean ``{host, port[, scheme]}`` reference, or ``None`` when invalid."""

    server = _normalize_server_entry(reference)
    if server is None:
        return None
    server.pop("label", None)
    return server


def _valid_window_dimension(value: Any) -> TypeGuard[int]:
    """Return whether a persisted window dimension has the supported shape."""

    return isinstance(value, int) and not isinstance(value, bool) and value > 0

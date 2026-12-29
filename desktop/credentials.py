"""The Desktop's stored sign-ins: one device token per server origin.

A Desktop paired with a server in the access mode ``authenticated`` keeps the
device token it received in ``device-tokens.json`` beside the Desktop
settings, never in ``settings.json``. On Windows the token is wrapped with
DPAPI for the current Windows user (bound to its server origin); on other
platforms the file is owner-only (0600). Neither protects against another
process of the same user, which could read either store, so the Desktop adds no
keyring dependency.

Beside the token, a record keeps the device id and when it was paired. The
document carries ``format_version``; readers tolerate and writers keep fields
they do not know (earlier versions also kept ``webview_device_id``). Tokens never
appear in logs or in exceptions.

The tray of a Desktop Client reads this file through :class:`DeviceTokenStore`
to sign in as the Desktop (``cli/application/desktop.py``); only the Desktop
writes it.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import copy
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.utils import dpapi
from core.utils.file_status import exists_strict
from core.utils.ids import is_safe_id, new_id
from desktop.settings import finite_json_float

logger = logging.getLogger("vbot.desktop.credentials")

DEVICE_TOKENS_FILE_NAME = "device-tokens.json"
FORMAT_VERSION = 1
_SERVERS_KEY = "servers"
_TOKEN_KEY = "token"
_DPAPI_TOKEN_KEY = "token_dpapi"
_DEVICE_ID_KEY = "device_id"
_PAIRED_AT_KEY = "paired_at"
DEVICE_TOKEN_PATTERN = re.compile(r"vbt_(dev_[0-9a-z]{16})_[A-Za-z0-9_-]{43}")


class CredentialStoreError(OSError):
    """The token store could not be written, or the token could not be protected."""


@dataclass(frozen=True)
class StoredSignIn:
    """What the Desktop keeps for one server origin (the token stays out of its repr)."""

    token: str | None = field(repr=False)
    device_id: str | None


@dataclass(frozen=True)
class StoredComputerIdentity:
    """A computer's identity for one server; the registration key is private."""

    computer_id: str
    key: str = field(repr=False)


class DeviceTokenStore:
    """Read and write ``device-tokens.json``; safe to share between threads.

    The Desktop is a single instance per config directory, so the decoded
    document is cached after the first read and every write replaces the file
    atomically.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._document: dict[str, Any] | None = None

    @property
    def path(self) -> Path:
        return self._path

    def get(self, origin: str) -> StoredSignIn | None:
        """Return the stored sign-in of ``origin``, or ``None``."""
        with self._lock:
            record = self._servers().get(origin)
            return _stored(origin, record) if isinstance(record, dict) else None

    def computer_identity(
        self, origin: str, *, create: bool = False
    ) -> StoredComputerIdentity | None:
        """Read or allocate the computer registration, protected like a sign-in.

        Its id and key belong to this origin. Forgetting that server removes
        both, so a later registration cannot silently take over the old one.
        """
        with self._lock:
            record = self._servers(for_write=create).get(origin)
            computer = record.get("computer") if isinstance(record, dict) else None
            if isinstance(computer, dict):
                computer_id = computer.get("id")
                key = _unprotect(computer, f"computer:{origin}")
                if (
                    isinstance(computer_id, str)
                    and computer_id.startswith("pc_")
                    and is_safe_id(computer_id)
                    and key is not None
                    and re.fullmatch(r"[A-Za-z0-9_-]{43}", key)
                ):
                    return StoredComputerIdentity(computer_id, key)
                # An unreadable key must never overwrite the registered identity.
                if create:
                    raise CredentialStoreError("The computer registration could not be opened")
                return None
            if not create:
                return None
            key = secrets.token_urlsafe(32)
            computer_id = new_id("pc")
            document = self._copy_for_write()
            servers = document.setdefault(_SERVERS_KEY, {})
            if not isinstance(servers, dict):
                raise CredentialStoreError("The stored sign-ins could not be read")
            target = servers.setdefault(origin, {})
            if not isinstance(target, dict):
                raise CredentialStoreError("The stored sign-in could not be read")
            target["computer"] = {"id": computer_id, **_protect(key, f"computer:{origin}")}
            self._write(document)
            return StoredComputerIdentity(computer_id, key)

    def assign_computer_id(
        self, origin: str, identity: StoredComputerIdentity, computer_id: str
    ) -> StoredComputerIdentity:
        if not is_safe_id(computer_id) or not computer_id.startswith("pc_"):
            raise ValueError("Invalid registered computer identity")

        def change(record: dict[str, Any]) -> None:
            computer = record.get("computer")
            if (
                not isinstance(computer, dict)
                or computer.get("id") != identity.computer_id
                or _unprotect(computer, f"computer:{origin}") != identity.key
            ):
                raise CredentialStoreError("The computer registration changed")
            computer["id"] = computer_id

        self._update(origin, change)
        return StoredComputerIdentity(computer_id, identity.key)

    def save_device(self, origin: str, token: str, device_id: str) -> None:
        """Store a newly paired device token for ``origin`` (replacing an earlier one)."""
        match = DEVICE_TOKEN_PATTERN.fullmatch(token)
        if match is None or match.group(1) != device_id:
            raise ValueError("Not a device token of this device")
        protected = _protect(token, origin)

        def change(record: dict[str, Any]) -> None:
            # The registration key identifies this installation independently
            # of its sign-in. Only explicitly forgetting the origin removes it.
            record.pop(_TOKEN_KEY, None)
            record.pop(_DPAPI_TOKEN_KEY, None)
            record.update(protected)
            record[_DEVICE_ID_KEY] = device_id
            record[_PAIRED_AT_KEY] = datetime.now(UTC).isoformat(timespec="seconds")

        self._update(origin, change)

    def drop_device(self, origin: str, token: str) -> bool:
        """Remove the device token of ``origin`` if it still is ``token``; reports a removal."""
        with self._lock:
            record = self._servers(for_write=True).get(origin)
            stored = _stored(origin, record) if isinstance(record, dict) else None
            if stored is None or stored.token != token:
                return False
            document = self._copy_for_write()
            record = document[_SERVERS_KEY][origin]
            for key in (_TOKEN_KEY, _DPAPI_TOKEN_KEY, _DEVICE_ID_KEY, _PAIRED_AT_KEY):
                record.pop(key, None)
            if not record:
                del document[_SERVERS_KEY][origin]
            self._write(document)
            return True

    def remove(self, origin: str) -> StoredSignIn | None:
        """Forget everything stored for ``origin``; returns what was stored."""
        with self._lock:
            servers = self._servers(for_write=True)
            record = servers.get(origin)
            if not isinstance(record, dict):
                return None
            stored = _stored(origin, record)
            document = self._copy_for_write()
            del document[_SERVERS_KEY][origin]
            self._write(document)
            return stored

    # -- Internals ---------------------------------------------------------------

    def _update(self, origin: str, change: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            document = self._copy_for_write()
            servers = document.get(_SERVERS_KEY)
            if not isinstance(servers, dict):
                servers = document[_SERVERS_KEY] = {}
            record = servers.get(origin)
            if not isinstance(record, dict):
                record = servers[origin] = {}
            change(record)
            if not record:
                del servers[origin]
            self._write(document)

    def _copy_for_write(self) -> dict[str, Any]:
        try:
            return copy.deepcopy(self._loaded(for_write=True))
        except RecursionError:
            raise CredentialStoreError("The stored sign-ins exceed the nesting limit") from None

    def _servers(self, *, for_write: bool = False) -> dict[str, Any]:
        servers = self._loaded(for_write=for_write).get(_SERVERS_KEY)
        return servers if isinstance(servers, dict) else {}

    def _loaded(self, *, for_write: bool = False) -> dict[str, Any]:
        if self._document is not None:
            return self._document
        try:
            document = _read_document(self._path)
        except (OSError, ValueError, RecursionError) as exc:
            # Possibly transient (a lock held by a scanner): read as signed out,
            # but never replace a file that could not be read.
            logger.warning(
                "Desktop sign-ins could not be read (path=%s): %s", self._path, type(exc).__name__
            )
            if for_write:
                raise CredentialStoreError("The stored sign-ins could not be read") from None
            return _empty_document()
        self._document = document
        return document

    def _write(self, document: dict[str, Any]) -> None:
        document["format_version"] = document.get("format_version", FORMAT_VERSION)
        payload = json.dumps(document, indent=2, sort_keys=True) + "\n"
        directory = self._path.parent
        try:
            directory.mkdir(parents=True, exist_ok=True)
            # mkstemp creates the file owner-only (0600) where modes exist.
            descriptor, temporary = tempfile.mkstemp(
                dir=directory, prefix=f".{self._path.name}.", suffix=".tmp"
            )
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(payload)
                if sys.platform != "win32":
                    os.chmod(temporary, 0o600)
                os.replace(temporary, self._path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temporary)
                raise
        except OSError as exc:
            logger.error("Desktop sign-ins could not be saved (path=%s): %s", self._path, exc)
            raise CredentialStoreError("The sign-in could not be saved") from None
        self._document = document


def _empty_document() -> dict[str, Any]:
    return {"format_version": FORMAT_VERSION, _SERVERS_KEY: {}}


def _read_document(path: Path) -> dict[str, Any]:
    """Decode the document; a damaged one reads as empty and the next write replaces it."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if exists_strict(path, follow_symlinks=False):
            raise  # A dangling link must not be replaced with an empty store.
        return _empty_document()
    try:
        data = json.loads(text, parse_constant=finite_json_float, parse_float=finite_json_float)
    except json.JSONDecodeError:
        # A decoder limit (for example, an oversized integer) can hide a
        # valid registration. Only a syntax error starts a new document.
        data = None
    if not isinstance(data, dict):
        logger.warning("Desktop sign-ins are damaged and start empty (path=%s)", path)
        return _empty_document()
    return data


def _stored(origin: str, record: dict[str, Any]) -> StoredSignIn:
    device_id = record.get(_DEVICE_ID_KEY)
    token = _unprotect(record, origin)
    if token is not None:
        match = DEVICE_TOKEN_PATTERN.fullmatch(token)
        if match is None or match.group(1) != device_id:
            token = None
    return StoredSignIn(token=token, device_id=device_id if token is not None else None)


# -- Token protection ------------------------------------------------------------


def _protect(token: str, origin: str) -> dict[str, str]:
    """Return the record fields that keep ``token`` on this platform."""
    if sys.platform == "win32":
        blob = _windows_token(dpapi.protect, token.encode("ascii"), origin)
        return {_DPAPI_TOKEN_KEY: base64.b64encode(blob).decode("ascii")}
    return {_TOKEN_KEY: token}


def _unprotect(record: dict[str, Any], origin: str) -> str | None:
    """Return the stored token, or ``None`` when there is none this platform can open."""
    wrapped = record.get(_DPAPI_TOKEN_KEY)
    if isinstance(wrapped, str) and sys.platform == "win32":
        try:
            blob = base64.b64decode(wrapped.encode("ascii"), validate=True)
            return _windows_token(dpapi.unprotect, blob, origin).decode("ascii")
        except UnicodeError, binascii.Error, CredentialStoreError:
            logger.warning(
                "The stored sign-in for %s cannot be opened by this Windows user", origin
            )
            return None
    plain = record.get(_TOKEN_KEY)
    return plain if isinstance(plain, str) else None


def _windows_token(operation: Callable[[bytes, bytes], bytes], data: bytes, origin: str) -> bytes:
    """Bind the stored credential to this server and translate native failures."""
    entropy = f"vbot-desktop-device-token:{origin}".encode()
    try:
        return operation(data, entropy)
    except OSError as exc:
        raise CredentialStoreError("Windows DPAPI could not be loaded") from exc
    except dpapi.DpapiError as exc:
        if exc.code is None:
            raise CredentialStoreError("Windows DPAPI is not available on this system") from exc
        action = "protect" if operation is dpapi.protect else "unprotect"
        raise CredentialStoreError(
            f"Windows DPAPI could not {action} the sign-in (error {exc.code})"
        ) from exc

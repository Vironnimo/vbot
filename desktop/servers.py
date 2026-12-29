"""Remembered Desktop servers: identity, persisted entries and launch selection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from desktop.server_address import Scheme, ServerAddress, parse_server_address
from desktop.settings import (
    HTTPS_SCHEME,
    SCHEME_KEY,
    read_server_selection,
    read_servers,
    update_servers,
    write_last_used,
)


@dataclass(frozen=True)
class ServerEntry:
    """A remembered Desktop server target.

    Identity is ``(scheme, host, port)`` — the optional ``label`` is display
    only. This mirrors the on-disk ``servers`` entry shape so the settings store
    and the controller speak the same vocabulary.
    """

    host: str
    port: int
    label: str | None = None
    scheme: Scheme = "http"

    @classmethod
    def for_address(cls, address: ServerAddress, label: str | None = None) -> ServerEntry:
        """The entry of a validated address."""

        return cls(address.host, address.port, label or None, address.scheme)

    @property
    def address(self) -> ServerAddress:
        """The server address of the entry."""

        return ServerAddress(self.scheme, self.host, self.port)

    @property
    def key(self) -> tuple[str, str, int]:
        """Return the identity used to match/deduplicate remembered servers."""

        return (self.scheme, self.host, self.port)

    @property
    def validated_address(self) -> ServerAddress | None:
        """A legacy host may parse as a *different* server. Never revoke its grants."""
        address = self.address
        try:
            parsed = parse_server_address(address.bridge_host, self.port)
        except ValueError:
            return None
        return address if address == parsed else None

    def to_storage(self) -> dict[str, Any]:
        """Render the entry as a settings ``servers`` dict (scheme only for HTTPS)."""

        entry: dict[str, Any] = {"host": self.host, "port": self.port}
        if self.scheme == HTTPS_SCHEME:
            entry[SCHEME_KEY] = HTTPS_SCHEME
        if self.label:
            entry["label"] = self.label
        return entry

    @classmethod
    def from_storage(cls, entry: dict[str, Any]) -> ServerEntry:
        """Build an entry from a normalized settings ``servers`` dict."""

        label = entry.get("label")
        return cls(
            host=entry["host"],
            port=entry["port"],
            label=label if isinstance(label, str) else None,
            scheme="https" if entry.get(SCHEME_KEY) == HTTPS_SCHEME else "http",
        )

    def to_bridge(self) -> dict[str, Any]:
        """Render the entry for bridge callers, which pass ``host`` and ``port`` back.

        ``host`` is the plain host of an HTTP server and the ``https://`` address
        of an HTTPS one.
        """

        payload: dict[str, Any] = {
            "host": self.address.bridge_host,
            "port": self.port,
            "scheme": self.scheme,
        }
        if self.label:
            payload["label"] = self.label
        return payload

    def display_name(self) -> str:
        """Return a human label for the UI — explicit label or the address."""

        display = self.address.display
        return f"{self.label} ({display})" if self.label else display


def list_servers(settings_file: Path | None = None) -> list[ServerEntry]:
    """Return the remembered servers in stored order."""

    return [ServerEntry.from_storage(entry) for entry in read_servers(settings_file)]


def add_server(
    host: str,
    port: Any,
    label: str | None = None,
    *,
    settings_file: Path | None = None,
    keep_label: bool = False,
) -> ServerEntry:
    """Add (or update) a remembered server, keyed by scheme, host and port.

    ``host`` may be an ``https://`` address (its port then wins over ``port``).
    An existing entry with the same identity is replaced in place (so a re-add
    can refresh its label) rather than duplicated; the list order is otherwise
    preserved. The address is validated through the shared Desktop rules before
    anything is persisted, so a malformed entry never reaches disk.
    """

    entry = ServerEntry.for_address(parse_server_address(host, port), label)

    def upsert(servers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal entry
        for raw in servers:
            existing = ServerEntry.from_storage(raw)
            if existing.key == entry.key:
                if keep_label and label is None:
                    entry = existing
                elif entry.label:
                    raw["label"] = entry.label
                else:
                    raw.pop("label", None)
                break
        else:
            servers.append(entry.to_storage())
        return servers

    update_servers(upsert, settings_file)
    return entry


def removal_target(
    host: str, port: Any, *, settings_file: Path | None = None
) -> ServerEntry | None:
    """Resolve the listed row to present for removal, before the settings transaction."""
    entries = [ServerEntry.from_storage(raw) for raw in read_servers(settings_file, strict=True)]
    return _listed_entry(entries, host, port)


def _listed_entry(entries: list[ServerEntry], host: str, port: Any) -> ServerEntry | None:
    """Match exactly the host and port that listServers returned, not a connection alias."""
    if not isinstance(host, str):
        return None
    # A caller omitting the port must identify a valid HTTPS entry, not a legacy HTTP host.
    implied = None
    if port is None:
        try:
            implied = parse_server_address(host, None)
        except ValueError:
            return None
        port = implied.port
    elif isinstance(port, str):
        try:
            port = int(port)
        except ValueError:
            return None
    if type(port) is not int:
        return None
    matches = [
        entry for entry in entries if entry.port == port and entry.address.bridge_host == host
    ]
    if len(matches) != 1 or (implied is not None and matches[0].address != implied):
        return None
    return matches[0]


def remove_server(
    host: str,
    port: Any,
    *,
    settings_file: Path | None = None,
    expected: ServerEntry | None = None,
) -> bool:
    """Remove one listed server, rechecking its identity after any user confirmation.

    Returns whether an entry was removed. Clear its sharing grants and a
    matching last-used reference in the same settings write.
    """

    target = expected or removal_target(host, port, settings_file=settings_file)
    if target is None:
        return False
    address = target.validated_address

    def remove(servers: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        entries = [ServerEntry.from_storage(raw) for raw in servers]
        current = _listed_entry(entries, host, port)
        if current is None or current.key != target.key:
            return None
        del servers[entries.index(current)]
        return servers

    return update_servers(remove, settings_file, forget_origin=address.origin if address else None)


def select_server(
    host: str,
    port: Any,
    *,
    settings_file: Path | None = None,
) -> None:
    """Mark a server as last-used so the next launch auto-connects to it."""

    address = parse_server_address(host, port)
    write_last_used(address.host, address.port, settings_file, scheme=address.scheme)


def resolve_last_used(settings_file: Path | None = None) -> ServerEntry | None:
    """Resolve the target to auto-connect on launch.

    The last-used reference wins; when it names a remembered server the stored
    label is carried through. With no last-used reference, the first remembered
    server is used. With nothing remembered at all, ``None`` signals first-run —
    the caller opens the connection screen instead of grabbing a default.
    """

    entries, last_used = read_server_selection(settings_file)
    servers = [ServerEntry.from_storage(entry) for entry in entries]
    if last_used is not None:
        wanted = ServerEntry.from_storage(last_used)
        for entry in servers:
            if entry.key == wanted.key:
                return entry
        return wanted
    if servers:
        return servers[0]
    return None

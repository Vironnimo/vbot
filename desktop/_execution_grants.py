"""Desktop sharing choices and stored grants bound to a local Extension source."""

from __future__ import annotations

import platform
from collections.abc import Mapping
from typing import Any

from core.utils.native_capabilities import qualified_capability_id
from desktop.credentials import DeviceTokenStore
from desktop.extensions import NativeCapability
from desktop.wakeword.sharing import WakewordRouting


class SharingError(Exception):
    """A Desktop sharing setting could not be applied."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = code


def automatic_routing(item: NativeCapability) -> bool:
    # A same-name local Extension must still require an explicit grant.
    return (
        item.source == "builtin:wakeword"
        and item.id == qualified_capability_id("wakeword", "routing")
        and item.factory is WakewordRouting
    )


def enabled_grants(
    settings: dict[str, Any], origin: str, capabilities: Mapping[str, NativeCapability]
) -> dict[str, bool]:
    servers = settings.get("servers")
    grants = servers.get(origin) if isinstance(servers, dict) else None
    sources = settings.get("capability_sources")
    server_sources = sources.get(origin) if isinstance(sources, dict) else None

    def enabled(name: str, item: NativeCapability) -> bool:
        if automatic_routing(item):
            return True
        if not isinstance(grants, dict) or grants.get(name) is not True:
            return False
        if isinstance(server_sources, dict) and name in server_sources:
            return bool(server_sources[name] == item.source)
        return not item.source or item.source.startswith("builtin:")

    return {name: enabled(name, item) for name, item in capabilities.items()}


def computer_name(value: Any) -> str:
    return value if isinstance(value, str) and value else platform.node() or "This computer"


def normalize_changes(
    changes: Any, choices: Mapping[str, NativeCapability], available: Mapping[str, bool]
) -> dict[str, Any]:
    if not isinstance(changes, dict) or set(changes) - {"name", *choices}:
        raise SharingError("computer_sharing_invalid", "Invalid computer sharing settings")
    normalized: dict[str, Any] = {}
    for name in choices:
        if name in changes:
            if not isinstance(changes[name], bool):
                raise SharingError("computer_sharing_invalid", "A sharing choice must be boolean")
            if changes[name] and not available.get(name, False):
                raise SharingError(
                    "computer_capability_unavailable", "This capability is unavailable"
                )
            normalized[name] = changes[name]
    if "name" in changes:
        name = changes["name"]
        if (
            not isinstance(name, str)
            or not name.strip()
            or len(name.strip()) > 80
            or not name.isprintable()
        ):
            raise SharingError(
                "computer_name_invalid", "Use a computer name of 1 to 80 printable characters"
            )
        normalized["name"] = name.strip()
        if name.strip().casefold() == "server":
            raise SharingError("computer_name_reserved", "Choose a name other than Server")
    return normalized


def apply_grants(
    settings: dict[str, Any],
    *,
    normalized: dict[str, Any],
    origin: str,
    capabilities: Mapping[str, NativeCapability],
    identities: DeviceTokenStore,
) -> dict[str, Any]:
    """Apply a confirmed edit to the latest settings inside the file transaction."""
    if "name" in normalized:
        settings["name"] = normalized["name"]
    servers = settings.setdefault("servers", {})
    if not isinstance(servers, dict):
        raise SharingError(
            "computer_sharing_invalid",
            "Stored computer sharing settings are invalid",
        )
    grants = servers.setdefault(origin, {})
    if not isinstance(grants, dict):
        raise SharingError(
            "computer_sharing_invalid",
            "Stored computer sharing settings are invalid",
        )
    grants.update({name: normalized[name] for name in capabilities if name in normalized})
    sources = settings.setdefault("capability_sources", {})
    if not isinstance(sources, dict):
        raise SharingError("computer_sharing_invalid", "Stored capability sources are invalid")
    server_sources = sources.setdefault(origin, {})
    if not isinstance(server_sources, dict):
        raise SharingError("computer_sharing_invalid", "Stored capability sources are invalid")
    server_sources.update(
        {name: capabilities[name].source for name in capabilities if normalized.get(name) is True}
    )
    if any(normalized.get(name) is True for name in capabilities):
        # A failed identity write must not commit a new grant.
        identities.computer_identity(origin, create=True)
    return settings

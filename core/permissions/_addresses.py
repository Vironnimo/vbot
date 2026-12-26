"""Address normalization, local host identity and HTTP targets for Permission Rules."""

from __future__ import annotations

import functools
import ipaddress
import socket
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from core.utils.ipv4 import parse_ipv4

_DEFAULT_PORTS: Final = {"http": 80, "https": 443}


def canonical_host(host: str) -> str:
    """*host* with an IPv4 address in its dotted form (``127.1`` -> ``127.0.0.1``)."""
    address = parse_ipv4(host.rstrip("."))
    return str(address) if address is not None else host


def literal_address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """An IPv4-mapped IPv6 literal reaches the IPv4 host."""
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def address_form(text: str) -> str | None:
    address = literal_address(text)
    return address.compressed if address is not None else None


def is_own_host(host: str) -> bool:
    """Whether the normalized ``host`` names this machine, where the vBot API listens.

    Loopback and unspecified addresses in every form the resolver reads
    (``127.1``, ``0x7f000001``), ``localhost`` and this machine's own name.
    Its LAN addresses only a boundary knows (``BoundaryContext.own_hosts``,
    :meth:`PermissionBoundary.is_server_host`).
    """
    host = canonical_host(host.strip("[]").rstrip("."))
    if host == "localhost" or host.endswith(".localhost"):
        return True
    machine = _machine_name()
    if machine and (host == machine or host.startswith(machine + ".")):
        return True
    address = literal_address(host)
    return address is not None and (address.is_loopback or address.is_unspecified)


@functools.cache
def _machine_name() -> str:
    return socket.gethostname().casefold().rstrip(".")


def _host_key(host: str) -> str:
    """One comparison form of a host name or address (no brackets, zone or IPv4 mapping)."""
    text = canonical_host(host.strip().strip("[]").rstrip(".").casefold().partition("%")[0])
    return address_form(text) or text


@dataclass(frozen=True, slots=True)
class WebTarget:
    host: str
    port: int
    authority: str


def web_target(url: str) -> WebTarget | None:
    """Resolve a web URL's host and effective port without contacting it."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    return WebTarget(
        parts.hostname,
        port if port is not None else _DEFAULT_PORTS[scheme],
        f"{scheme}://{parts.netloc}",
    )

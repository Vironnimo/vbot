"""Validate local and resolved addresses and apply per-hop Permission Rules."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import replace
from urllib.parse import urlparse

from core.permissions import (
    PermissionBoundary,
    PermissionDenied,
    PermissionGrant,
    PermissionRefusal,
    normalize_host,
)

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class _InvalidUrlError(ValueError):
    """The address is not a fetchable http(s) URL."""


class _BlockedUrlError(ValueError):
    """The address is valid but the public-URL policy refuses it."""

    def __init__(self, message: str, redirect_target: str) -> None:
        super().__init__(message)
        self.redirect_target = redirect_target


class _HostNotFoundError(ValueError):
    """The host name does not resolve."""


def _default_port_for_scheme(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _parse_ipv4_component(value: str) -> int | None:
    if not value:
        return None
    if value.startswith(("+", "-")):
        return None

    if value.lower().startswith("0x"):
        digits = value[2:]
        if not digits:
            return None
        base = 16
    elif len(value) > 1 and value.startswith("0"):
        digits = value[1:]
        if not digits:
            return 0
        base = 8
    else:
        digits = value
        base = 10

    try:
        return int(digits, base)
    except ValueError:
        return None


def _parse_obfuscated_ipv4(host: str) -> ipaddress.IPv4Address | None:
    parts = host.split(".")

    if len(parts) == 1:
        value = _parse_ipv4_component(parts[0])
        if value is None or value > 0xFFFFFFFF:
            return None
        return ipaddress.IPv4Address(value)

    if len(parts) < 2 or len(parts) > 4:
        return None

    parsed_parts: list[int] = []
    for part in parts:
        value = _parse_ipv4_component(part)
        if value is None:
            return None
        parsed_parts.append(value)

    if len(parsed_parts) == 2:
        first, second = parsed_parts
        if first > 0xFF or second > 0xFFFFFF:
            return None
        packed = (first << 24) | second
        return ipaddress.IPv4Address(packed)

    if len(parsed_parts) == 3:
        first, second, third = parsed_parts
        if first > 0xFF or second > 0xFF or third > 0xFFFF:
            return None
        packed = (first << 24) | (second << 16) | third
        return ipaddress.IPv4Address(packed)

    first, second, third, fourth = parsed_parts
    if first > 0xFF or second > 0xFF or third > 0xFF or fourth > 0xFF:
        return None
    return ipaddress.IPv4Address((first << 24) | (second << 16) | (third << 8) | fourth)


def _parse_ip_literal(host: str) -> IpAddress | None:
    host_without_zone = host.split("%", 1)[0]

    try:
        return ipaddress.ip_address(host_without_zone)
    except ValueError:
        pass

    return _parse_obfuscated_ipv4(host_without_zone)


def _is_blocked_ip(address: IpAddress) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return _is_blocked_ip(address.ipv4_mapped)

    return (
        not address.is_global
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


async def _resolve_host_addresses(host: str, port: int) -> list[IpAddress]:
    loop = asyncio.get_running_loop()

    try:
        info = await loop.getaddrinfo(
            host,
            port,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
    except socket.gaierror as error:
        raise _HostNotFoundError(_host_not_found(host)) from error

    addresses: list[IpAddress] = []
    seen: set[str] = set()
    for family, _, _, _, socket_address in info:
        if family not in {socket.AF_INET, socket.AF_INET6}:
            continue

        address_text = str(socket_address[0]).split("%", 1)[0]
        try:
            address = ipaddress.ip_address(address_text)
        except ValueError:
            continue

        key = str(address)
        if key in seen:
            continue
        seen.add(key)
        addresses.append(address)

    if not addresses:
        raise _HostNotFoundError(_host_not_found(host))

    return addresses


def _host_not_found(host: str) -> str:
    return f'Host "{host}" was not found (DNS lookup failed). Check the address for typos.'


def failure_url(url: str) -> str:
    """Identify a failed request without repeating credentials or signed queries."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return "the requested URL"
    return parsed._replace(
        netloc=parsed.netloc.rpartition("@")[2], params="", query="", fragment=""
    ).geturl()


def _private_address(host: str) -> _BlockedUrlError:
    return _BlockedUrlError(
        f"{host} is a private or local network address; only public internet addresses "
        "can be fetched.",
        f"the private or local address {host}",
    )


async def _validate_public_target(
    scheme: str,
    host: str | None,
    port: int,
    resolve: Callable[[str, int], Awaitable[list[IpAddress]]],
) -> tuple[str, tuple[str, ...]]:
    """Validate the entire DNS answer before any address can be pinned to a request."""
    if not scheme:
        raise _InvalidUrlError(
            "This is not a web address. Pass a full URL such as https://example.com/page."
        )
    if scheme not in {"http", "https"}:
        raise _InvalidUrlError(f"Only http and https URLs can be fetched, not {scheme}: URLs.")

    if not (host or "").strip().rstrip("."):
        raise _InvalidUrlError(
            "The URL has no host name. Pass a full URL such as https://example.com/page."
        )
    # The form the permission rules compared; a name it has none for is refused.
    normalized_host = normalize_host(host or "")
    if normalized_host is None:
        visible = "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in host or "")
        raise _InvalidUrlError(
            f'"{visible}" is not a valid host name. Check the address for typos and '
            "invisible characters."
        )

    if normalized_host == "localhost" or normalized_host.endswith(".localhost"):
        raise _private_address(normalized_host)

    literal_address = _parse_ip_literal(normalized_host)
    if literal_address is not None:
        if _is_blocked_ip(literal_address):
            # Name the address as the URL wrote it; an IPv4-mapped one compares as IPv4.
            raise _private_address((host or "").strip().strip("[]").lower())
        return str(literal_address), (str(literal_address),)

    resolved_addresses = await resolve(normalized_host, port)
    for resolved in resolved_addresses:
        if _is_blocked_ip(resolved):
            raise _private_address(normalized_host)
    return normalized_host, tuple(map(str, resolved_addresses))


_CREDENTIALS_BLOCKED = (
    "URLs containing a user name or password cannot be fetched; remove the credentials "
    "from the address."
)


def _url_parts(url: str) -> tuple[str, str | None, int]:
    """Split a URL for validation, reporting malformed ones as invalid URLs."""
    try:
        parsed = urlparse(url)
        if parsed.username or parsed.password:
            raise _BlockedUrlError(
                _CREDENTIALS_BLOCKED, "an address containing a user name or password"
            )
        return (
            parsed.scheme,
            parsed.hostname,
            parsed.port or _default_port_for_scheme(parsed.scheme),
        )
    except _BlockedUrlError:
        raise
    except ValueError as error:
        raise _InvalidUrlError(
            f"The URL is malformed ({error}). Pass a full URL such as https://example.com/page."
        ) from error


def hop_refusal(
    permissions: PermissionBoundary | PermissionGrant, url: str, hop: str
) -> PermissionRefusal | None:
    """Whether *permissions* refuse *hop*, an address a fetch of *url* reached.

    A refused hop other than *url* (a redirect, or the page a service or the
    browser ended on) names the address asked for and the host it led to.
    """
    refused = permissions.check_url(hop)
    if refused is not None and hop != url:
        refused = replace(refused, target=url, resolved=refused.target)
    return refused


def _check_hop(permissions: PermissionBoundary | PermissionGrant, url: str, hop: str) -> None:
    """Raise ``PermissionDenied`` when *permissions* refuse *hop* of a fetch of *url*."""
    refused = hop_refusal(permissions, url, hop)
    if refused is not None:
        raise PermissionDenied(refused)


def _curl_resolve_address(address: str) -> str:
    """Format a validated IP for curl's ``HOST:PORT:ADDRESS`` resolve syntax."""
    parsed = ipaddress.ip_address(address)
    if isinstance(parsed, ipaddress.IPv6Address):
        return f"[{address}]"
    return address

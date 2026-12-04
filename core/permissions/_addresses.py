"""Canonical host spelling for Permission Rules."""

from __future__ import annotations

from core.utils.ipv4 import parse_ipv4


def canonical_host(host: str) -> str:
    """*host* with an IPv4 address in its dotted form (``127.1`` -> ``127.0.0.1``)."""
    address = parse_ipv4(host.rstrip("."))
    return str(address) if address is not None else host

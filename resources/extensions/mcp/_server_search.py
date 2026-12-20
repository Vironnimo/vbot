"""Read-only search for MCP servers, independent of connected servers' Tools."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

import httpx2

from ._connectors import ConnectorCatalog
from ._network import http_client

REGISTRY_URL = "https://registry.modelcontextprotocol.io/v0.1/servers"
PAGE_SIZE = 10
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_TIMEOUT = 8.0


async def search_servers(
    query: str,
    cursor: str | None,
    catalog: ConnectorCatalog,
    connections: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    """Return local matches even when the public directory is unavailable."""
    query = query.strip()
    if not query:
        raise ValueError("Provide a public app or server name in query.")
    if cursor is not None and not cursor.strip():
        raise ValueError("Use next_cursor from the previous search or omit cursor.")
    terms = query.casefold().split()

    def matches(*fields: str) -> bool:
        text = " ".join(fields).casefold()
        return all(term in text for term in terms)

    registry: dict[str, Any] = {"source": REGISTRY_URL}
    try:
        registry.update(await _registry_page(query, cursor))
    except httpx2.HTTPStatusError as error:
        registry["error"] = f"MCP Registry returned HTTP {error.response.status_code}."
    except TimeoutError, httpx2.TimeoutException:
        registry["error"] = "MCP Registry search timed out."
    except httpx2.HTTPError, OSError:
        registry["error"] = "Could not reach the MCP Registry."
    except ValueError, RecursionError:
        registry["error"] = "MCP Registry returned an invalid or oversized page."

    return {
        "connections": [
            {"id": name, "enabled": config["enabled"]}
            for name, config in connections.items()
            if matches(name, config.get("description") or "")
        ],
        "catalog": [
            entry
            for entry in catalog.listing(connections)
            if matches(entry["id"], entry["name"], entry["description"], entry["category"])
        ],
        "registry": registry,
    }


async def _registry_page(query: str, cursor: str | None) -> dict[str, Any]:
    params = {"search": query, "version": "latest", "limit": str(PAGE_SIZE)}
    if cursor is not None:
        params["cursor"] = cursor
    body = bytearray()
    async with (
        asyncio.timeout(_TIMEOUT),
        http_client(REGISTRY_URL, timeout=httpx2.Timeout(_TIMEOUT)) as client,
        client.stream("GET", REGISTRY_URL, params=params) as response,
    ):
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                raise ValueError("Oversized registry page")
            body.extend(chunk)

    data = json.loads(body)
    if not isinstance(data, dict) or not isinstance(data.get("servers"), list):
        raise ValueError("Missing registry page")
    entries = data["servers"]
    metadata = data.get("metadata")
    if len(entries) > PAGE_SIZE or not isinstance(metadata, dict):
        raise ValueError("Invalid registry page")
    servers = [entry for item in entries if (entry := _listing(item))]
    page: dict[str, Any] = {"servers": servers}
    if len(servers) < len(entries):
        page["omitted"] = len(entries) - len(servers)
    if following := metadata.get("nextCursor"):
        if not isinstance(following, str) or len(following) > 1024 or following == cursor:
            raise ValueError("Invalid registry continuation")
        page["next_cursor"] = following
    return page


def _fields(record: Any, *names: str) -> dict[str, str]:
    """Allow only short display fields. Omit setup commands, arguments and secret inputs."""
    if not isinstance(record, dict):
        return {}
    return {
        name: value
        for name in names
        if isinstance(value := record.get(name), str) and value.strip() and len(value) <= 1024
    }


def _listing(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict) or not isinstance(server := item.get("server"), dict):
        return None
    result: dict[str, Any] = _fields(
        server, "name", "title", "description", "version", "websiteUrl"
    )
    if "name" not in result or "version" not in result:
        return None
    meta = item.get("_meta")
    if isinstance(meta, dict):
        official = meta.get("io.modelcontextprotocol.registry/official")
        result.update(_fields(official, "status", "publishedAt", "updatedAt"))
    if repository := _fields(server.get("repository"), "url", "subfolder"):
        result["repository"] = repository
    for key, names in (
        ("packages", ("registryType", "identifier", "version")),
        ("remotes", ("type", "url")),
    ):
        variants = server.get(key)
        if not isinstance(variants, list):
            continue
        options = []
        for variant in variants[:5]:
            if fields := _fields(variant, *names):
                if transport := _fields(variant.get("transport"), "type"):
                    fields["transport"] = transport["type"]
                options.append(fields)
        if options:
            result[key] = options
        if len(variants) > 5:
            result[f"{key}_omitted"] = len(variants) - 5
    return result

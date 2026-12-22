"""The last catalog of each connection and what the connection Tool's definition shows of it.

The description of ``mcp_<id>`` names the application; its ``target`` parameter
lists the names of its remote Tools. A restart or reconnect reuses the last
catalog summary (server title, Tool names and the first line of server guidance)
from memory or the Extension database ``catalog`` until a new catalog arrives.
The catalog itself is kept too, encrypted, so an Agent can use the actions and
saved results it knows before the server answers after a restart.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

from core.extensions.databases import Database, ExtensionDataProtection
from core.extensions.operations import ExtensionHost
from core.utils.errors import VBotError
from core.utils.timestamps import utc_now_timestamp

from ._definitions import (
    DESCRIPTION_TITLE_CHARACTERS,
    MCP_DESCRIPTION_USAGE,
    MCP_PARAMETERS,
    MCP_TARGET_MORE_TOOLS,
    MCP_TARGET_NO_TOOLS,
    MCP_TARGET_TOOLS,
    SUMMARY_CHARACTERS,
    TARGET_TOOLS_CHARACTERS,
)

CATALOG_DATABASE = "catalog"

# Words a server title adds to the connection's name without saying what it is for.
_GENERIC_TITLE_WORDS = frozenset({"mcp", "server"})

# One row per connection. Changes stay additive; reads name their columns.
CATALOG_SCHEMA = """
CREATE TABLE connection_catalogs(
    connection_id TEXT PRIMARY KEY,
    server_title TEXT NOT NULL,
    tool_names TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    endpoint_key TEXT,
    negotiated_transport TEXT,
    instruction_summary TEXT,
    sealed_catalog TEXT
) STRICT;
"""


@dataclass(frozen=True)
class CatalogSummary:
    """Connection details available before the server answers."""

    title: str
    tools: tuple[str, ...]
    endpoint_key: str | None = None
    transport: str | None = None
    instruction_summary: str | None = None


def _endpoint_key(config: dict[str, Any]) -> str:
    """Bind the catalog to its server. Keep existing auto-transport URL hashes valid."""
    if config["transport"] == "stdio":
        endpoint = json.dumps(
            [config["command"], config.get("args", []), config.get("cwd") or None]
        )
    else:
        endpoint = config["url"]
    return hashlib.sha256(endpoint.encode()).hexdigest()


def catalog_summary(
    catalog: dict[str, Any], config: dict[str, Any], transport: str, instructions: str
) -> CatalogSummary:
    """Summarize a catalog the connection reported."""
    info = catalog.get("server_info")
    title = ""
    if isinstance(info, dict):
        for key in ("title", "name"):
            value = info.get(key)
            if isinstance(value, str) and value.strip():
                title = _capped(value, DESCRIPTION_TITLE_CHARACTERS)
                break
    instructions = instructions.strip()
    return CatalogSummary(
        title,
        tuple(str(tool["name"]) for tool in catalog.get("tools", [])),
        _endpoint_key(config),
        transport if config["transport"] == "auto" else None,
        _capped(instructions.splitlines()[0], SUMMARY_CHARACTERS) if instructions else None,
    )


def connection_description(connection: str, about: str) -> str:
    """Render the connection Tool's description.

    *about* is the user's description of the connection, else the server's title;
    empty leaves it out.
    """
    return f"{_heading(connection, about)} {MCP_DESCRIPTION_USAGE}"


def connection_parameters(tools: Sequence[str]) -> dict[str, Any]:
    """Render the connection Tool's parameters: ``target`` lists *tools* in server order."""
    if not tools:
        listing = MCP_TARGET_NO_TOOLS
    else:
        shown, hidden = _shown(tools, TARGET_TOOLS_CHARACTERS)
        names = ", ".join(shown)
        if hidden:
            more = MCP_TARGET_MORE_TOOLS.format(count=hidden)
            names = f"{names}, {more}" if names else more
        listing = MCP_TARGET_TOOLS.format(names=names)
    parameters = copy.deepcopy(MCP_PARAMETERS)
    target = parameters["properties"]["target"]
    target["description"] = f"{target['description']} {listing}"
    return parameters


def _heading(connection: str, about: str) -> str:
    about = " ".join(about.split())
    if _repeats_name(about, connection):
        about = ""
    heading = f"MCP connection {connection}"
    if about:
        heading = f"{heading}: {about}"
    if not heading.endswith((".", "!", "?")):
        heading += "."
    return heading


class CatalogSummaries:
    """The last catalog and its summary per connection, and their durable copy."""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self._summaries: dict[str, CatalogSummary] = {}
        self._catalogs: dict[str, dict[str, Any]] = {}
        self._database: Database | None = None
        self._protection: ExtensionDataProtection | None = None
        self._write_lock = asyncio.Lock()
        self._writes: set[asyncio.Task[None]] = set()

    async def open(self, host: ExtensionHost) -> None:
        """Load what was saved; without the database it lives in memory only."""
        if host.open_database is None:
            return
        try:
            database = await host.open_database(CATALOG_DATABASE, CATALOG_SCHEMA)
            rows = await database.read_async(_read_rows)
        except (VBotError, ValueError, OSError, sqlite3.Error) as error:
            self._logger.warning("MCP catalog summaries are unavailable: %s", error)
            return
        self._database = database
        self._protection = host.protected_data
        for connection, title, names, endpoint, transport, instructions, sealed in rows:
            try:
                tools = json.loads(names)
            except ValueError:
                tools = None
            if not isinstance(tools, list) or not all(isinstance(name, str) for name in tools):
                self._logger.warning(
                    "MCP catalog summary ignored: invalid Tool names (connection=%s)", connection
                )
                continue
            self._summaries[connection] = CatalogSummary(
                title, tuple(tools), endpoint, transport, instructions
            )
            if sealed is None or self._protection is None:
                continue
            try:
                self._catalogs[connection] = await database.run_async(
                    partial(_unseal, self._protection, connection, sealed)
                )
            except (VBotError, ValueError, OSError) as error:
                # The server reports it again; until then its actions stay unknown.
                self._logger.warning(
                    "MCP catalog could not be read (connection=%s): %s", connection, error
                )

    async def close(self) -> None:
        """Finish the pending writes; later changes stay in memory."""
        while self._writes:
            writes = tuple(self._writes)
            await asyncio.gather(*writes, return_exceptions=True)
            self._writes.difference_update(writes)
        self._database = None

    def prepare(self, config: dict[str, Any]) -> str | None:
        """Before publishing, discard a different server's catalog and return any saved route."""
        connection = config["id"]
        known = self._summaries.get(connection)
        if known is None:
            return None
        if known.endpoint_key != _endpoint_key(config):
            self.forget(connection)
            return None
        return known.transport

    def catalog(self, connection: str) -> dict[str, Any] | None:
        """The last catalog this connection's server reported, if known."""
        return self._catalogs.get(connection)

    def record(self, connection: str, summary: CatalogSummary, catalog: dict[str, Any]) -> None:
        """Keep a new catalog and its summary."""
        # The raw protocol pages repeat every entry and are only of use live.
        catalog = {key: value for key, value in catalog.items() if key != "pages"}
        if self._summaries.get(connection) == summary and self._catalogs.get(connection) == catalog:
            return
        self._summaries[connection] = summary
        self._catalogs[connection] = catalog
        self._save(connection)

    def forget(self, connection: str) -> None:
        """Drop a removed connection's catalog and summary."""
        self._catalogs.pop(connection, None)
        if self._summaries.pop(connection, None) is not None:
            self._save(connection)

    def description(self, connection: str, about: str | None) -> str:
        """The connection Tool's description; *about* is the user's description."""
        summary = self._summaries.get(connection)
        title = summary.title if summary is not None else ""
        return connection_description(connection, about or title)

    def parameters(self, connection: str) -> dict[str, Any]:
        """The connection Tool's parameters, listing its last known Tool names."""
        summary = self._summaries.get(connection)
        return connection_parameters(summary.tools if summary is not None else ())

    def summary(self, connection: str, about: str | None) -> str:
        """List only the connection name on demand when neither source describes it."""
        if about:
            return about
        known = self._summaries.get(connection)
        if known and known.instruction_summary:
            return _quoted_summary(known.instruction_summary)
        return f"mcp_{connection}"

    def _save(self, connection: str) -> None:
        if self._database is None:
            return
        task = asyncio.create_task(self._write(connection), name=f"mcp-catalog:{connection}")
        self._writes.add(task)
        task.add_done_callback(self._writes.discard)

    async def _write(self, connection: str) -> None:
        # Writes run one at a time, each saving the summary current when it starts,
        # so the last write always stores the latest summary.
        async with self._write_lock:
            database = self._database
            if database is None:
                return
            summary = self._summaries.get(connection)
            sealed = await self._seal(database, connection)

            def write(connection_db: sqlite3.Connection) -> None:
                if summary is None:
                    connection_db.execute(
                        "DELETE FROM connection_catalogs WHERE connection_id=?", (connection,)
                    )
                    return
                connection_db.execute(
                    "INSERT INTO connection_catalogs(connection_id,server_title,tool_names,"
                    "updated_at,endpoint_key,negotiated_transport,instruction_summary,"
                    "sealed_catalog) VALUES(?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(connection_id) DO UPDATE SET "
                    "server_title=excluded.server_title,tool_names=excluded.tool_names,"
                    "updated_at=excluded.updated_at,endpoint_key=excluded.endpoint_key,"
                    "negotiated_transport=excluded.negotiated_transport,"
                    "instruction_summary=excluded.instruction_summary,"
                    "sealed_catalog=excluded.sealed_catalog",
                    (
                        connection,
                        summary.title,
                        json.dumps(list(summary.tools), ensure_ascii=False),
                        utc_now_timestamp(),
                        summary.endpoint_key,
                        summary.transport,
                        summary.instruction_summary,
                        sealed,
                    ),
                )

            try:
                await database.write_async(write)
            except (VBotError, OSError, sqlite3.Error) as error:
                self._logger.warning(
                    "MCP catalog summary was not saved (connection=%s): %s", connection, error
                )

    async def _seal(self, database: Database, connection: str) -> str | None:
        """Encrypt the current catalog; without protection only the summary is saved."""
        catalog, protection = self._catalogs.get(connection), self._protection
        if catalog is None or protection is None:
            return None
        try:
            return await database.run_async(partial(_sealed, protection, connection, catalog))
        except (VBotError, ValueError, TypeError, OSError) as error:
            self._logger.warning("MCP catalog was not saved (connection=%s): %s", connection, error)
            return None


def _identity(connection: str) -> str:
    return f"connection_catalogs.catalog/{connection}"


def _sealed(protection: ExtensionDataProtection, connection: str, catalog: dict[str, Any]) -> str:
    return protection.seal(_identity(connection), json.dumps(catalog).encode())


def _unseal(protection: ExtensionDataProtection, connection: str, sealed: str) -> dict[str, Any]:
    catalog = json.loads(protection.open(_identity(connection), sealed))
    if not isinstance(catalog, dict):
        raise ValueError("not a catalog")
    return catalog


def _read_rows(
    connection: sqlite3.Connection,
) -> list[tuple[str, str, str, str | None, str | None, str | None, str | None]]:
    rows = connection.execute(
        "SELECT connection_id,server_title,tool_names,endpoint_key,negotiated_transport,"
        "instruction_summary,sealed_catalog "
        "FROM connection_catalogs"
    ).fetchall()
    return [(str(row[0]), str(row[1]), str(row[2]), *row[3:7]) for row in rows]


def _repeats_name(about: str, connection: str) -> bool:
    """Whether *about* only repeats the connection's name, such as ``blender-mcp`` for blender."""
    words = [word for word in re.split(r"[^0-9a-z]+", about.casefold()) if word]
    named = [word for word in words if word not in _GENERIC_TITLE_WORDS]
    return bool(words) and "".join(named) == re.sub(r"[^0-9a-z]+", "", connection.casefold())


def _capped(text: str, limit: int) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 3].rstrip() + "..."


def _quoted_summary(line: str) -> str:
    """Bound the whole quote, keeping JSON escapes intact in prompts and reminders."""
    prefix = "External server description: "
    budget = SUMMARY_CHARACTERS - len(prefix) - 2
    parts: list[str] = []
    for char in line:
        escaped = json.dumps(char, ensure_ascii=not char.isprintable())[1:-1]
        escaped = escaped.replace("<", "\\u003c").replace(">", "\\u003e")
        if len(escaped) > budget:
            while budget < 3:
                budget += len(parts.pop())
            parts.append("...")
            break
        parts.append(escaped)
        budget -= len(escaped)
    return f'{prefix}"{"".join(parts)}"'


def _shown(names: Sequence[str], limit: int) -> tuple[list[str], int]:
    """The leading names whose joined list fits *limit*, and how many are left out."""
    shown: list[str] = []
    length = 0
    for name in names:
        length += len(name) + (2 if shown else 0)
        if length > limit:
            break
        shown.append(name)
    return shown, len(names) - len(shown)

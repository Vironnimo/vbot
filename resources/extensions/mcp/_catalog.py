"""What the connection Tool's definition shows of each connection's catalog.

The description of ``mcp_<id>`` names the application; its ``target`` parameter
lists the names of its remote Tools. A catalog summary (server title and Tool
names in server order) is kept per connection, in memory and in the Extension
database ``catalog``, so a restart or reconnect publishes the same names before
the server answers. Only a new catalog changes a summary; removing the connection
drops it.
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
from typing import Any

from core.extensions.databases import Database
from core.extensions.operations import ExtensionHost
from core.utils.errors import VBotError
from core.utils.timestamps import utc_now_timestamp

from ._definitions import (
    DESCRIPTION_TITLE_CHARACTERS,
    MCP_DESCRIPTION_USAGE,
    MCP_PARAMETERS,
    MCP_SUMMARY_TOOLS,
    MCP_TARGET_MORE_TOOLS,
    MCP_TARGET_NO_TOOLS,
    MCP_TARGET_TOOLS,
    SUMMARY_CHARACTERS,
    SUMMARY_TOOLS_CHARACTERS,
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
    negotiated_transport TEXT
) STRICT;
"""


@dataclass(frozen=True)
class CatalogSummary:
    """The server's title ("" when it reports none) and its Tool names in server order."""

    title: str
    tools: tuple[str, ...]
    endpoint_key: str | None = None
    transport: str | None = None


def endpoint_key(config: dict[str, Any]) -> str | None:
    """Bind a negotiated route to the exact endpoint without storing its URL again."""
    if config.get("transport") != "auto":
        return None
    return hashlib.sha256(config["url"].encode()).hexdigest()


def catalog_summary(
    catalog: dict[str, Any], endpoint: str | None, transport: str | None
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
    return CatalogSummary(
        title,
        tuple(str(tool["name"]) for tool in catalog.get("tools", [])),
        endpoint,
        transport if endpoint else None,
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


def connection_summary(connection: str, about: str, tools: Sequence[str] = ()) -> str:
    """The line that lists the connection Tool while it is loaded on demand.

    It is the description's heading. *tools*, the connection's Tool names in
    server order, are given only when the user did not describe the connection:
    the first of them then say what the application does, which a server title
    such as ``blender-mcp`` does not.
    """
    summary = _heading(connection, about)
    shown, _hidden = _shown(tools, SUMMARY_TOOLS_CHARACTERS)
    if shown:
        summary = f"{summary} {MCP_SUMMARY_TOOLS.format(names=', '.join(shown))}"
    return _capped(summary, SUMMARY_CHARACTERS)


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
    """Catalog summaries per connection and their durable copy."""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self._summaries: dict[str, CatalogSummary] = {}
        self._database: Database | None = None
        self._write_lock = asyncio.Lock()
        self._writes: set[asyncio.Task[None]] = set()

    async def open(self, host: ExtensionHost) -> None:
        """Load the saved summaries; without the database they live in memory only."""
        if host.open_database is None:
            return
        try:
            database = await host.open_database(CATALOG_DATABASE, CATALOG_SCHEMA)
            rows = await database.read_async(_read_rows)
        except (VBotError, ValueError, OSError, sqlite3.Error) as error:
            self._logger.warning("MCP catalog summaries are unavailable: %s", error)
            return
        self._database = database
        for connection, title, names, endpoint, transport in rows:
            try:
                tools = json.loads(names)
            except ValueError:
                tools = None
            if not isinstance(tools, list) or not all(isinstance(name, str) for name in tools):
                self._logger.warning(
                    "MCP catalog summary ignored: invalid Tool names (connection=%s)", connection
                )
                continue
            self._summaries[connection] = CatalogSummary(title, tuple(tools), endpoint, transport)

    async def close(self) -> None:
        """Finish the pending writes; later changes stay in memory."""
        while self._writes:
            writes = tuple(self._writes)
            await asyncio.gather(*writes, return_exceptions=True)
            self._writes.difference_update(writes)
        self._database = None

    def get(self, connection: str) -> CatalogSummary | None:
        return self._summaries.get(connection)

    def record(self, connection: str, summary: CatalogSummary) -> None:
        """Keep the summary of a new catalog."""
        if self._summaries.get(connection) == summary:
            return
        self._summaries[connection] = summary
        self._save(connection)

    def forget(self, connection: str) -> None:
        """Drop a removed connection's summary."""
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
        """The connection Tool's summary; *about* is the user's description."""
        if about:
            return connection_summary(connection, about)
        known = self._summaries.get(connection)
        if known is None:
            return connection_summary(connection, "")
        return connection_summary(connection, known.title, known.tools)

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

            def write(connection_db: sqlite3.Connection) -> None:
                if summary is None:
                    connection_db.execute(
                        "DELETE FROM connection_catalogs WHERE connection_id=?", (connection,)
                    )
                    return
                connection_db.execute(
                    "INSERT INTO connection_catalogs(connection_id,server_title,tool_names,"
                    "updated_at,endpoint_key,negotiated_transport) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(connection_id) DO UPDATE SET "
                    "server_title=excluded.server_title,tool_names=excluded.tool_names,"
                    "updated_at=excluded.updated_at,endpoint_key=excluded.endpoint_key,"
                    "negotiated_transport=excluded.negotiated_transport",
                    (
                        connection,
                        summary.title,
                        json.dumps(list(summary.tools), ensure_ascii=False),
                        utc_now_timestamp(),
                        summary.endpoint_key,
                        summary.transport,
                    ),
                )

            try:
                await database.write_async(write)
            except (VBotError, OSError, sqlite3.Error) as error:
                self._logger.warning(
                    "MCP catalog summary was not saved (connection=%s): %s", connection, error
                )


def _read_rows(
    connection: sqlite3.Connection,
) -> list[tuple[str, str, str, str | None, str | None]]:
    rows = connection.execute(
        "SELECT connection_id,server_title,tool_names,endpoint_key,negotiated_transport "
        "FROM connection_catalogs"
    ).fetchall()
    return [(str(row[0]), str(row[1]), str(row[2]), row[3], row[4]) for row in rows]


def _repeats_name(about: str, connection: str) -> bool:
    """Whether *about* only repeats the connection's name, such as ``blender-mcp`` for blender."""
    words = [word for word in re.split(r"[^0-9a-z]+", about.casefold()) if word]
    named = [word for word in words if word not in _GENERIC_TITLE_WORDS]
    return bool(words) and "".join(named) == re.sub(r"[^0-9a-z]+", "", connection.casefold())


def _capped(text: str, limit: int) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 3].rstrip() + "..."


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

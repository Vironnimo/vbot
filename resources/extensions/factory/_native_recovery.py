"""Repair persisted native intentions independently of post-commit publication."""

from __future__ import annotations

import sqlite3
from typing import Any

from ._native_store import retire_factory_work

type Json = dict[str, Any]


async def recover_archives(native: Any) -> None:
    factories = {item["id"]: item for item in await native._all("list_factories")}
    archived = [fid for fid, factory in factories.items() if factory["state"] == "archived"]
    if archived:
        # Earlier releases left these transitions to a later scheduler pass.
        def recover(connection: sqlite3.Connection) -> None:
            for factory_id in archived:
                retire_factory_work(connection, factory_id)

        await native.store.database.write_async(recover)
    for execution in await native.all_executions():
        member = await native.store.get_member(execution["member_id"])
        if (
            factories[execution["factory_id"]]["state"] == "archived"
            or member["state"] == "retired"
        ) and (execution["state"] != "closed" or not execution["runtime"].get("archive")):
            await native.sessions.drain(execution, archive=True)

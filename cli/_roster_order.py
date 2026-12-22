"""Reorder a versioned Agent or Project roster in one CLI call."""

from __future__ import annotations

from collections.abc import Sequence
from difflib import get_close_matches
from typing import Literal

from cli.formatting import inline_text
from cli.rpc_client import rpc_call
from cli.server_management import CommandResult, ServerInstance


def reorder_roster(
    instance: ServerInstance, area: Literal["agent", "project"], requested: Sequence[str]
) -> CommandResult:
    selected = set(requested)
    if len(selected) != len(requested):
        return CommandResult(
            ok=False,
            message=f"duplicate {area} ids in reorder list",
            instance=instance,
            refused=True,
        )
    listing = rpc_call(instance, f"{area}.list", {})
    if not listing.ok:
        return listing.to_command_result()
    rows = listing.data.get(f"{area}s")
    key = "id" if area == "agent" else "project_id"
    revision = listing.data.get("order_revision")
    if (
        listing.data.get("incomplete") is True
        or type(revision) is not int
        or not isinstance(rows, list)
        or not all(isinstance(row, dict) and isinstance(row.get(key), str) for row in rows)
    ):
        return CommandResult(
            ok=False,
            message=f"The server returned no valid {area} order. Nothing was changed.",
            instance=instance,
        )
    existing = [row[key] for row in rows]
    unknown = [name for name in requested if name not in existing]
    if unknown:
        lines = [f"unknown {area} id: {', '.join(map(inline_text, unknown))}"]
        if suggestion := get_close_matches(unknown[0], existing, n=1):
            lines.append(f"did you mean: {inline_text(suggestion[0])}")
        if existing:
            lines.append(f"available {area}s: {', '.join(map(inline_text, existing))}")
        lines.append("Nothing was changed.")
        return CommandResult(ok=False, message="\n".join(lines), instance=instance)
    order = [*requested, *(name for name in existing if name not in selected)]
    saved = rpc_call(
        instance, f"{area}.reorder", {f"{area}_ids": order, "expected_revision": revision}
    )
    if not saved.ok:
        return saved.to_command_result()
    saved_revision = inline_text(saved.data.get("order_revision"))
    return CommandResult(
        ok=True,
        instance=instance,
        message=f"{area} roster reordered (revision {saved_revision}): "
        + ", ".join(map(inline_text, order)),
        data={f"{area}_ids": order, "order_revision": saved.data.get("order_revision")},
    )

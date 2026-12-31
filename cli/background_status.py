"""Read the server's background activity snapshot and semantic Recall index status."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from cli._pagination import encode_cursor
from cli._recovery import format_command, target_options
from cli._server_target import CommandResult, ServerInstance
from cli.formatting import inline_text
from cli.rpc_client import rpc_call
from core.model_tasks.constants import TASK_TEXT_EMBEDDING


def read_background_status(args: argparse.Namespace, instance: ServerInstance) -> CommandResult:
    if args.area == "activity" and (not 1 <= args.limit <= 100 or args.offset < 0):
        return _failure(
            CommandResult(
                False, "Use --limit 1-100 and --offset 0 or greater.", instance, refused=True
            ),
            "invalid_arguments",
            args.json,
        )
    if args.area == "activity" and args.all and (args.offset or args.cursor is not None):
        return _failure(
            CommandResult(
                False,
                "--all starts at the beginning. Omit --offset and --cursor.",
                instance,
                refused=True,
            ),
            "invalid_arguments",
            args.json,
        )
    method = f"{args.area}.{args.command}"
    payload = rpc_call(instance, method, {})
    if not payload.ok:
        return _failure(
            payload.to_command_result(),
            (payload.failure.code if payload.failure else None) or "request_failed",
            args.json,
        )
    if args.area == "activity":
        return _activity_page(args, instance, payload.data)
    status = payload.data
    if not isinstance(status.get("state"), str) or not all(
        type(status.get(key)) is int for key in ("indexed", "waiting", "skipped")
    ):
        return _failure(
            CommandResult(
                False, "The server returned an incomplete Recall index status.", instance
            ),
            "invalid_response",
            args.json,
        )
    state = status["state"]
    lines = [
        f"Semantic Recall index: {inline_text(state)}.",
        f"Passages: {status['indexed']} indexed, {status['waiting']} waiting, "
        f"{status['skipped']} skipped.",
    ]
    if status.get("provider") or status.get("model"):
        lines.append(
            f"Embedding Model: {inline_text(status.get('provider'))}/"
            f"{inline_text(status.get('model'))}"
        )
    for label, key in (
        ("Last completed", "last_completed_at"),
        ("Next attempt", "next_attempt_at"),
    ):
        if status.get(key):
            lines.append(f"{label}: {inline_text(status[key])}")
    if status.get("eta_seconds") is not None:
        lines.append(f"Estimated time remaining: {inline_text(status['eta_seconds'])} seconds")
    if isinstance(error := status.get("last_error"), dict):
        lines.append(
            f"Last error: {inline_text(error.get('code'))}: {inline_text(error.get('message'))}"
        )
    if state == "idle" and status["skipped"] > 0:
        lines.append(
            "To retry skipped passages, use Settings > Conversation search > Rebuild in the WebUI. "
            "This rebuilds the entire semantic index and can incur embedding costs."
        )
    if state == "unconfigured":
        lines.append(
            "Next: "
            + format_command(
                ("vbot", "task-model", "status", TASK_TEXT_EMBEDDING, *target_options(instance))
            )
        )
    return CommandResult(
        True,
        json.dumps(dict(status), ensure_ascii=True) if args.json else "\n".join(lines),
        instance,
        attention=(f"Recall indexing is {inline_text(state)}",)
        if state in ("error", "retrying")
        else (),
    )


def _activity_page(
    args: argparse.Namespace, instance: ServerInstance, data: Mapping[str, Any]
) -> CommandResult:
    activities = data.get("activities")
    if not isinstance(activities, list) or not all(
        isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and isinstance(item.get("state"), str)
        for item in activities
    ):
        return _failure(
            CommandResult(
                False, "The server returned an incomplete background activity list.", instance
            ),
            "invalid_response",
            args.json,
        )
    total = len(activities)
    target = target_options(instance)

    # State changes can move a row across the page boundary. Check the entire
    # skipped prefix, without invalidating the cursor for progress updates.
    def cursor(index: int) -> dict[str, object]:
        data = json.dumps((target, [item["id"] for item in activities[:index]])).encode()
        return {"offset": index, "prefix": hashlib.blake2s(data, digest_size=16).hexdigest()}

    offset = args.offset
    if args.cursor is not None:
        offset = args.cursor.get("offset")
        if type(offset) is not int or not 0 < offset <= total or args.cursor != cursor(offset):
            return _failure(
                CommandResult(
                    False,
                    "The cursor no longer matches this activity list. "
                    "Start again without --cursor or use --all for one snapshot.",
                    instance,
                ),
                "stale_cursor",
                args.json,
            )
    warning = (
        "An offset in the live list can skip activities. Use the previous page's cursor or --all."
        if args.offset
        else None
    )
    page = activities if args.all else activities[offset : offset + args.limit]
    rows: list[str] = []
    if not args.json:
        size = 0
        for item in page:
            row = _activity_row(item, full=args.all)
            if not args.all and rows and size + len(row) > 8800:
                break
            rows.append(row)
            size += len(row) + 1
        page = page[: len(rows)]
    end = offset + len(page)
    next_offset = end if end < total else None
    next_cursor = encode_cursor(cursor(end)) if next_offset is not None else None
    needs_attention = any(item["state"] in ("failed", "action_required") for item in page)
    if args.json:
        message = json.dumps(
            {
                "activities": page,
                "total": total,
                "offset": offset,
                "next_offset": next_offset,
                "next_cursor": next_cursor,
                **({"warnings": [warning]} if warning else {}),
            },
            ensure_ascii=True,
        )
    else:
        if rows:
            heading = (
                f"Background activities: {total}. Showing {offset + 1}-{end} "
                "(running, action required, failed, completed)."
            )
        elif total:
            heading = f"Background activities: {total}. No entries at offset {offset}."
        else:
            heading = "No background activities are currently reported."
        lines = [heading, *rows]
        if needs_attention:
            lines.append(
                "In WebUI Settings > General, Dismiss hides the notice for all clients "
                "without changing the underlying work."
            )
        if warning:
            lines.append(warning)
        if next_cursor is not None:
            lines.append(
                "Next: "
                + format_command(
                    (
                        "vbot",
                        "activity",
                        "list",
                        "--limit",
                        str(args.limit),
                        "--cursor",
                        next_cursor,
                        *target,
                    )
                )
            )
        message = "\n".join(lines)
    return CommandResult(
        True,
        message,
        instance,
        attention=("background work needs attention",) if needs_attention else (),
    )


def _activity_row(item: dict[str, Any], *, full: bool = False) -> str:
    fields = [inline_text(item["id"]), inline_text(item["state"]).replace("_", " ")]
    for key in ("label", "phase", "error", "message"):
        if value := item.get(key):
            fields.append(f"{key}={inline_text(value)}")
    if isinstance(progress := item.get("progress"), dict):
        fields.append(
            f"{inline_text(progress.get('completed'))}/{inline_text(progress.get('total'))} "
            f"{inline_text(progress.get('unit'))}"
        )
    if item.get("eta_seconds") is not None:
        fields.append(f"estimated time remaining={inline_text(item['eta_seconds'])} seconds")
    row = "  " + "  ".join(fields)
    return (
        row
        if full or len(row) <= 2000
        else row[:1940] + " ... [preview; --json shows the full activity]"
    )


def _failure(result: CommandResult, code: str, as_json: bool) -> CommandResult:
    if not as_json:
        return result
    return replace(
        result,
        message=json.dumps({"ok": False, "error": {"code": code, "message": result.message}}),
    )

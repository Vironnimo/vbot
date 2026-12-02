"""Log viewer RPC commands for the vBot CLI."""

from __future__ import annotations

from collections.abc import Sequence

from cli.formatting import inline_text
from cli.formatting import string_or_default as _string_or_default
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance


def log_list(instance: ServerInstance) -> CommandResult:
    """Return available log files via `log.list` RPC."""

    payload = _rpc_call(instance, "log.list", {})
    if not payload.ok:
        return payload.to_command_result()
    files = payload.data.get("files")
    if not isinstance(files, list):
        return CommandResult(ok=False, message="RPC result missing files list", instance=instance)
    return CommandResult(
        ok=True,
        message=_format_log_files(files, payload.data.get("default_file")),
        instance=instance,
    )


def log_read(
    instance: ServerInstance,
    file_name: str,
    *,
    limit: int = 100,
    level: str | None = None,
    query: str | None = None,
) -> CommandResult:
    """Read one log file via `log.read` RPC.

    `log.read` returns one page of the newest entries; older pages are read until
    ``limit`` entries match, or the whole file for ``limit`` 0.
    """

    before: int | None = None
    needle = query.strip().casefold() if query else ""
    resolved_file = file_name
    matching: list[object] = []
    while True:
        params: dict[str, object] = {"file": resolved_file}
        if before is not None:
            params["before"] = before
        payload = _rpc_call(instance, "log.read", params)
        if not payload.ok:
            return payload.to_command_result()
        entries = payload.data.get("entries")
        if not isinstance(entries, list):
            return CommandResult(
                ok=False, message="RPC result missing log entries", instance=instance
            )
        resolved_file = _string_or_default(payload.data.get("file"), resolved_file)
        if level is not None:
            entries = [
                entry
                for entry in entries
                if isinstance(entry, dict) and entry.get("level") == level
            ]
        if needle:
            entries = [
                entry
                for entry in entries
                if isinstance(entry, dict)
                and needle
                in " ".join(
                    str(entry.get(key) or "")
                    for key in ("timestamp", "level", "logger_name", "message", "continuation")
                ).casefold()
            ]
        matching = entries + matching
        next_before = payload.data.get("next_before")
        more = next_before is not None
        if more and (
            type(next_before) is not int
            or next_before <= 0
            or (before is not None and next_before >= before)
        ):
            return CommandResult(
                ok=False,
                message="The server returned an invalid cursor for older log entries.",
                instance=instance,
            )
        if not more or 0 < limit <= len(matching):
            break
        before = next_before
    selected = matching[-limit:] if limit > 0 else matching
    total = f"{len(matching)}+" if more else str(len(matching))
    return CommandResult(
        ok=True,
        message=_format_log_entries(
            resolved_file,
            selected,
            f"showing {len(selected)} of {total} matching entries; --limit 0 reads all",
        ),
        instance=instance,
    )


def _format_log_files(files: Sequence[object], default_file: object) -> str:
    if not files:
        return "no log files"

    default_text = _string_or_default(default_file, "-")
    lines = [f"logs: default={inline_text(default_text)}"]
    for file_name in files:
        lines.append(f"- {inline_text(_string_or_default(file_name, '?'))}")
    return "\n".join(lines)


def _format_log_entries(file_name: str, entries: Sequence[object], cursor: str) -> str:
    lines = [f"log: {inline_text(file_name)}", cursor]
    if not entries:
        lines.append("no entries")
        return "\n".join(lines)

    for entry in entries:
        lines.append(_format_log_entry(entry))
    return "\n".join(lines)


def _format_log_entry(entry: object) -> str:
    if not isinstance(entry, dict):
        return "- invalid log entry"

    timestamp = inline_text(_string_or_default(entry.get("timestamp"), "?"))
    level = inline_text(_string_or_default(entry.get("level"), "?"))
    logger_name = inline_text(_string_or_default(entry.get("logger_name"), "?"))
    message = inline_text(_string_or_default(entry.get("message"), ""))
    line = f"- {timestamp} [{level}] {logger_name} - {message}"
    continuation = _string_or_default(entry.get("continuation"), "")
    if not continuation:
        return line
    detail = "\n".join(f"  {inline_text(part)}" for part in continuation.split("\n"))
    return f"{line}\n{detail}"

"""Log viewer RPC commands for the vBot CLI."""

from __future__ import annotations

from collections.abc import Sequence

from cli._pagination import list_result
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
    default_file = payload.data.get("default_file")
    return list_result(
        instance,
        files,
        lambda page: _format_log_files(page, default_file),
        project=lambda page: {"files": page, "default_file": default_file},
    )


def log_read(
    instance: ServerInstance,
    file_name: str,
    *,
    limit: int = 100,
    level: str | None = None,
    query: str | None = None,
    before: int | None = None,
    cursor: str | None = None,
    json_output: bool = False,
    paged: bool = False,
) -> CommandResult:
    """Read one log file via `log.read` RPC.

    `log.read` returns one page of the newest entries; older pages are read until
    ``limit`` entries match, or the whole file for ``limit`` 0.
    """

    from cli._recovery import format_command, target_options

    # Read newest to oldest, then present each page in file order. The byte
    # offset of the oldest displayed entry survives appends and skipped matches.
    options: tuple[str, ...] = ("--level", level) if level is not None else ()
    if query is not None:
        options += (f"--query={query}",)
    if json_output:
        options += ("--json",)
    base = ("vbot", "log", "read", *target_options(instance), *options)
    count_option = "--page-size" if paged and limit else "--limit"
    count = limit

    def continuation(offset: int) -> str:
        operand = ("--", file_name) if file_name.startswith("-") else (file_name,)
        anchor = ("--cursor", cursor) if cursor else ()
        return format_command(
            (*base, count_option, str(count), "--before", str(offset), *anchor, *operand)
        )

    def next_line(offset: int) -> str:
        command = continuation(offset)
        if len(command) > 5_000 or inline_text(command) != command:
            anchor = f" --cursor {inline_text(cursor)}" if cursor else ""
            return (
                f"Continue the same log read with {count_option} {count} --before {offset}{anchor}."
            )
        return "Next: " + command

    needle = query.casefold() if query else ""
    selected: list[object] = []
    rendered: list[str] = []
    # Reserve the command, summary and byte offset before taking whole rows.
    budget = 10_000 - len(next_line(2**63 - 1)) - len(inline_text(file_name)) - 150
    if cursor is None:
        budget -= 96  # Allow for the cursor returned by the newest read.
    page_end = before
    following: int | None = None
    interrupted: CommandResult | None = None
    matched = 0
    fragmented = False
    # A manually entered offset has no originating page. Anchor it to the file
    # as it is now, so any generated continuation still verifies its identity.
    if before is not None and cursor is None:
        newest = _rpc_call(instance, "log.read", {"file": file_name})
        if not newest.ok:
            return newest.to_command_result()
        cursor = newest.data.get("cursor")
    while True:
        params: dict[str, object] = {"file": file_name}
        if before is not None:
            params["before"] = before
            if not isinstance(cursor, str) or not cursor:
                return CommandResult(
                    False, "Missing log cursor. Restart from the newest page.", instance
                )
            params["cursor"] = cursor
        payload = _rpc_call(instance, "log.read", params)
        if not payload.ok:
            error = payload.to_command_result()
            # No verified progress on the first page. A rejected anchor can
            # mean the file changed and must never be used to combine reads.
            if before == page_end or (error.failure and error.failure.code == "invalid_request"):
                return error
            interrupted = error
            following = before
            count = limit - len(selected) if limit else 0
            break
        if before is None:
            cursor = payload.data.get("cursor")
        entries = payload.data.get("entries")
        if not isinstance(entries, list):
            return CommandResult(False, "RPC result missing log entries", instance)
        resolved_file = _string_or_default(payload.data.get("file"), file_name)
        if resolved_file != file_name:
            return CommandResult(
                False, "The server returned a page from a different log file.", instance
            )
        next_before = payload.data.get("next_before")
        if next_before is not None and (
            type(next_before) is not int
            or next_before <= 0
            or (before is not None and next_before >= before)
        ):
            return CommandResult(
                False, "The server returned an invalid cursor for older log entries.", instance
            )

        if any(isinstance(entry, dict) and entry.get("fragment") for entry in entries):
            fragmented = True
        matches = [entry for entry in entries if _matches_entry(entry, level, needle)]
        matched += len(matches)
        for entry in reversed(matches):
            line = _format_log_entry(entry)
            if (
                limit
                and selected
                and (len(selected) >= limit or (paged and len(line) + 1 > budget))
            ):
                break
            if paged and limit and len(line) > budget:
                line = (
                    line[: max(0, budget - 58)]
                    + " ... [preview; --json returns the complete entry]"
                )
            selected.append(entry)
            rendered.append(line)
            budget -= len(line) + 1
        else:
            if next_before is None:
                break
            if not limit or len(selected) < limit:
                before = next_before
                continue
        if not paged:
            break
        oldest = selected[-1]
        offset = oldest.get("offset") if isinstance(oldest, dict) else None
        if type(offset) is not int or offset <= 0 or (page_end is not None and offset >= page_end):
            return CommandResult(
                False, "The server returned no valid byte offset for the next log page.", instance
            )
        if not isinstance(cursor, str) or not cursor:
            return CommandResult(
                False, "Missing log cursor. Restart from the newest page.", instance
            )
        following = offset
        break

    selected.reverse()
    next_command = continuation(following) if following is not None else None
    lines = [f"log: {inline_text(file_name)}"]
    if interrupted:
        lines.extend([interrupted.message, "Incomplete log read."])
    if paged or interrupted:
        lines.append(f"Showing {len(selected)} matching entries, in file order.")
    else:
        total = f"{matched}+" if next_before is not None else str(matched)
        lines.append(f"showing {len(selected)} of {total} matching entries; --limit 0 reads all")
    warning = (
        "Oversized log entries were split. Filters can miss matches. "
        "Read with --all and no filters to inspect all fragments."
    )
    if fragmented:
        lines.append(warning)
    if rendered:
        lines.extend(reversed(rendered))
    elif not fragmented and not interrupted:
        lines.append("no entries")
    if following is not None:
        lines.append(next_line(following))
    return CommandResult(
        ok=interrupted is None,
        message=interrupted.message if interrupted and json_output else "\n".join(lines),
        instance=instance,
        failure=interrupted.failure if interrupted else None,
        attention=(warning,) if fragmented else (),
        data={
            "file": file_name,
            "entries": selected,
            **({"incomplete": True} if interrupted else {}),
            **({"fragmented": True} if fragmented else {}),
            "next_before": following,
            "cursor": cursor if following is not None else None,
            "next_command": next_command,
        },
    )


def _matches_entry(entry: object, level: str | None, needle: str) -> bool:
    if not isinstance(entry, dict):
        return level is None and not needle
    if level is not None and entry.get("level") != level:
        return False
    return not needle or any(
        needle in str(entry.get(key) or "").casefold()
        for key in ("timestamp", "level", "logger_name", "message", "continuation")
    )


def _format_log_files(files: Sequence[object], default_file: object) -> str:
    if not files:
        return "no log files"

    default_text = _string_or_default(default_file, "-")
    lines = [f"logs: default={inline_text(default_text)}"]
    for file_name in files:
        lines.append(f"- {inline_text(_string_or_default(file_name, '?'))}")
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

"""Paging of native catalog records and shell-safe cursors for CLI lists."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cli._server_target import CommandResult, ServerInstance
    from cli.rpc_client import RpcPayload


# These reads have the complete collection before rendering. Server-paged reads
# keep their own continuation protocols and parser options.
CATALOG_PATHS = frozenset(
    {
        "agent list",
        "project list",
        "skill list",
        "skill inventory",
        "skill archived",
        "skill read",
        "agent-secrets list",
        "agent-secrets source list",
        "memory list",
        "librarian status",
        "automation list",
        "external sources",
        "provider list",
        "provider status",
        "provider custom list",
        "provider routes",
        "provider usage",
        "provider history list",
        "model list",
        "model favorite list",
        "task-model list",
        "task-model option list",
        "task-model target list",
        "channel list",
        "channel access",
        "extensions list",
        "extensions operations",
        "tool list",
        "prompt list",
        "log list",
        "config list",
        "debug traces",
        "performance recordings",
        "performance history",
        "devices list",
        "data-store snapshot list",
        "data-store config-backup list",
        "data-store secrets list",
    }
)

PAGE_CHARACTERS = 10_000
_DEFAULT_LIMIT = 40


def add_list_paging(parser: argparse.ArgumentParser) -> None:
    """Register options once on each canonical catalog leaf, including its aliases."""

    def children(node: argparse.ArgumentParser) -> Mapping[str, argparse.ArgumentParser]:
        return next(a.choices for a in node._actions if isinstance(a, argparse._SubParsersAction))

    areas = children(parser)
    for path in CATALOG_PATHS:
        area, *commands = path.split()
        if area not in areas:
            continue
        leaf = areas[area]
        for word in commands:
            leaf = children(leaf)[word]
        if "--limit" not in leaf._option_string_actions:
            leaf.add_argument(
                "--limit",
                type=int,
                metavar="N",
                help=(
                    "Show up to N entries on a text-sized page. "
                    "Omit paging flags for the full listing."
                ),
            )
        leaf.add_argument(
            "--cursor", metavar="TOKEN", help="Continue from the previous page's cursor."
        )
        leaf.add_argument(
            "--all",
            action="store_true",
            help="Return the entire matching collection, overriding --limit.",
        )


def prepare_list_paging(
    parser: argparse.ArgumentParser, args: argparse.Namespace, tokens: Sequence[str]
) -> None:
    """Remember the selection as literal arguments so a continuation keeps every filter."""
    if args._command_path not in CATALOG_PATHS:
        return
    option_tokens = tokens[: tokens.index("--")] if "--" in tokens else tokens
    args._list_requested = bool(
        args.all
        or args.cursor is not None
        or any(t.partition("=")[0] == "--limit" for t in option_tokens)
    )
    if args.limit is not None and args.limit < 1:
        parser.error("--limit requires a positive number of entries")
    if args.all and args.cursor is not None:
        parser.error(
            "--all starts at the beginning. Omit --cursor or continue one page without --all."
        )
    if args.cursor is not None:
        try:
            cursor = decode_cursor(args.cursor, scope=args._command_path)
        except argparse.ArgumentTypeError as error:
            parser.error(str(error))
        offset = cursor.get("offset")
        if (
            type(offset) is not int
            or offset < 1
            or not isinstance(cursor.get("scope"), str)
            or not isinstance(cursor.get("anchor"), str)
        ):
            parser.error("Use the cursor from the previous page of this list.")
        args._list_cursor = cursor
    options: list[str] = []
    positionals: list[str] = []
    seen = {
        "help",
        "limit",
        "cursor",
        "all",
        "output",
        "json",
        "json_output",
        "_structured_output",
        "host",
        "port",
        "url",
        "data_dir",
    }
    for action in parser._actions:
        if action.dest in seen or not hasattr(args, action.dest):
            continue
        seen.add(action.dest)
        value = getattr(args, action.dest)
        if value is None or value == action.default:
            continue
        values = value if isinstance(value, list) else [value]
        if not action.option_strings:
            positionals.extend(str(v) for v in values)
        elif action.nargs != 0:
            option = action.option_strings[0]
            for v in values:
                if str(v).startswith("-"):
                    options.append(f"{option}={v}")
                else:
                    options.extend((option, str(v)))
        else:
            options.append(action.option_strings[0])
    args._list_options = tuple(options)
    args._list_positionals = tuple(positionals)


def _list_arguments() -> argparse.Namespace | None:
    from cli._output import command_arguments

    try:
        return command_arguments()
    except LookupError:
        # Direct calls to management functions use their original presentation.
        return None


def paging_requested() -> bool:
    """Whether the current catalog read explicitly requests a page or all rows."""
    return bool(getattr(_list_arguments(), "_list_requested", False))


def list_result[T](
    instance: ServerInstance,
    items: Sequence[T],
    render: Callable[[list[T]], str],
    *,
    key: str = "items",
    project: Callable[[list[T]], dict[str, Any]] | None = None,
    json_text: bool = False,
    incomplete_notice: str | None = None,
) -> CommandResult:
    """Render actual records and expose the same page to structured output."""
    from cli._output import json_requested
    from cli._recovery import format_command, target_options
    from cli._server_target import CommandResult
    from cli.formatting import inline_text

    attention = (incomplete_notice,) if incomplete_notice else ()
    warning = f"Warning: {incomplete_notice}\n" if incomplete_notice and not json_text else ""

    def render_rows(rows: list[T]) -> str:
        # A partial scan cannot establish that the catalog is empty.
        return "" if incomplete_notice and not rows and not json_text else render(rows)

    args = _list_arguments()
    if args is None or not getattr(args, "_list_requested", False) or args.all:
        rows = list(items)
        return CommandResult(
            ok=True,
            instance=instance,
            message=warning + render_rows(rows),
            data=project(rows) if project else {key: rows},
            attention=attention,
        )
    # Bind cursors to the originating command, filters, positionals and server.
    target = target_options(instance)
    base = ("vbot", *args._command_path.split(), *args._list_options, *target)
    positionals = args._list_positionals
    if any(p.startswith("-") for p in positionals):
        positionals = ("--", *positionals)
    scope = hashlib.sha256(json.dumps((*base, *positionals)).encode()).hexdigest()[:24]
    cursor = getattr(args, "_list_cursor", None)
    if cursor and cursor["scope"] != scope:
        return CommandResult(
            ok=False,
            refused=True,
            instance=instance,
            message=(
                "This cursor belongs to another list, filter or target. "
                "Use the previous page's Next command."
            ),
        )
    offset = cursor["offset"] if cursor else 0
    empty = project([]) if project else {}

    def anchor(index: int) -> str:
        # A reorder can move rows across an unchanged boundary. Keep the
        # roster revision and scan completeness, but ignore volatile metadata.
        row = [items[index - 1]]
        projected = project(row) if project else {key: row}
        record = {
            k: v
            for k, v in projected.items()
            if k in {"order_revision", "incomplete"} or v != empty.get(k)
        }
        return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()[:24]

    if cursor and (offset > len(items) or cursor["anchor"] != anchor(offset)):
        return CommandResult(
            ok=False,
            refused=True,
            instance=instance,
            message="This list changed since the previous page. Start again without --cursor.",
        )
    limit = args.limit or _DEFAULT_LIMIT
    presentation: tuple[str, ...] = (
        ("--output", args.output) if getattr(args, "output", None) else ()
    )
    if json_requested(args):
        presentation += ("--json",)

    def token(index: int) -> str:
        return encode_cursor({"scope": scope, "offset": index, "anchor": anchor(index)})

    def command(cursor_token: str | None, *, force_json: bool = False) -> str | None:
        paging: tuple[str, ...] = ("--limit", str(limit))
        if cursor_token:
            paging += ("--cursor", cursor_token)
        mode = presentation + (("--json",) if force_json and "--json" not in presentation else ())
        rendered = format_command((*base, *mode, *paging, *positionals))
        if len(rendered) > PAGE_CHARACTERS // 3 or inline_text(rendered) != rendered:
            return None
        return rendered

    def continuation(metadata: dict[str, Any]) -> str:
        if metadata["next_command"]:
            return f"\nNext: {metadata['next_command']}"
        if metadata["next_cursor"]:
            return f"\nContinue this command with --cursor {metadata['next_cursor']}"
        return ""

    of_total = "" if incomplete_notice else f" of {len(items)}"

    def page(count: int) -> tuple[str, dict[str, Any]]:
        rows = list(items[offset : offset + count])
        end = offset + count
        next_cursor = token(end) if end < len(items) else None
        data: dict[str, Any] = project(rows) if project else {key: rows}
        data = {
            **data,
            "page": {
                "total": None if incomplete_notice else len(items),
                "offset": offset,
                "count": count,
                "next_cursor": next_cursor,
                "next_command": command(next_cursor) if next_cursor else None,
            },
        }
        if json_text:
            return json.dumps(data, ensure_ascii=False), data
        bounds = f"{offset + 1}–{end}" if count else "0"
        label = f"Showing {bounds}{of_total}."
        message = f"{warning}{label}\n{render_rows(rows)}" + continuation(data["page"])
        return message, data

    count = min(limit, len(items) - offset)
    message, data = page(count)
    if len(message) + 1 > PAGE_CHARACTERS and count > 1:
        count = fitting_count(count, lambda n: len(page(n)[0]) + 1, PAGE_CHARACTERS)
        message, data = page(count)
    if len(message) + 1 > PAGE_CHARACTERS and not (json_text and json_requested(args)):
        label = f"Entry {offset + 1}{of_total}" if count else "The empty page's metadata"
        notice = f"{label} exceeds the text page size."
        read = command(token(offset) if offset else None, force_json=True)
        if read is None:
            notice += " Repeat this command with --json to read it in full."
        if json_text:
            message = json.dumps({"message": notice, "read_command": read, "page": data["page"]})
        else:
            message = (
                warning
                + (f"{notice} Read it in full: {read}" if read else notice)
                + continuation(data["page"])
            )
    return CommandResult(
        ok=True, message=message, data=data, instance=instance, attention=attention
    )


def fitting_count(count: int, size: Callable[[int], int], budget: int) -> int:
    """A too-large page fits this many whole rows, or one for its full-text handoff."""
    low, high = 1, count - 1
    while low < high:
        mid = (low + high + 1) // 2
        if size(mid) <= budget:
            low = mid
        else:
            high = mid - 1
    return low


def encode_cursor(cursor: Mapping[str, object]) -> str:
    """Keep every server cursor field in a token shells can pass without quoting."""
    payload = json.dumps(
        dict(cursor), ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "v1." + base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_cursor(raw: str, *, scope: str = "Session") -> dict[str, object]:
    """Accept a printed token or the CLI's existing JSON-object cursor syntax."""
    try:
        if raw.startswith("v1."):
            encoded = raw[3:]
            if not encoded or any(
                character not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
                for character in encoded
            ):
                raise ValueError
            payload = base64.b64decode(
                encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True
            )
            value = json.loads(payload)
        else:
            value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            f"Use the exact cursor from the previous {scope} page; a JSON object is also accepted"
        ) from error


def grouped_list_result(
    instance: ServerInstance,
    groups: Mapping[str, list[Any]],
    render: Callable[[dict[str, list[Any]]], str],
    *,
    project: Callable[[dict[str, list[Any]]], dict[str, Any]] | None = None,
) -> CommandResult:
    """Page related collections together, preserving their public field names and order."""
    rows = [(name, item) for name, items in groups.items() for item in items]

    def regroup(selected: list[tuple[str, Any]]) -> dict[str, list[Any]]:
        page: dict[str, list[Any]] = {name: [] for name in groups}
        for name, item in selected:
            page[name].append(item)
        return page

    return list_result(
        instance,
        rows,
        lambda page: render(regroup(page)),
        project=lambda page: (project or dict)(regroup(page)),
    )


def revision_pages(
    instance: ServerInstance,
    fetch: Callable[[dict[str, int]], RpcPayload],
    *,
    limit: int,
    before: int | None,
    all_pages: bool,
    supports_positions: bool = False,
    before_position: int | None = None,
) -> dict[str, Any] | CommandResult:
    """Follow strictly descending cursors, even when an old Memory log repeats revision ids."""
    from cli._server_target import CommandResult

    if limit < 1 or (before is not None and before < 1):
        return CommandResult(
            False, "--limit and --before need positive integers.", instance, refused=True
        )
    if before_position is not None and (before_position < 1 or before is not None):
        return CommandResult(
            False, "--before-position needs a positive row and no --before.", instance, refused=True
        )
    cursor = {"before": before} if before is not None else {}
    if before_position is not None:
        cursor = {"before_position": before_position}
    positional_expected = True if before_position is not None else None
    revisions: list[dict[str, Any]] = []
    while True:
        payload = fetch(cursor)
        if not payload.ok:
            return payload.to_command_result()
        rows = payload.data.get("revisions")
        positional = "next_before_position" in payload.data
        if (
            (positional_expected is not None and positional != positional_expected)
            or (positional and not supports_positions)
            or (positional and payload.data.get("next_before") is not None)
        ):
            return CommandResult(
                False, "The server returned an invalid revision continuation.", instance
            )
        positional_expected = positional
        next_key = "next_before_position" if positional else "next_before"
        key = "position" if positional else "id"
        following = payload.data.get(next_key)
        if not isinstance(rows, list) or not all(
            isinstance(row, dict) and type(row.get("id")) is int for row in rows
        ):
            return CommandResult(False, "The server returned no valid revision history.", instance)
        cursor_key = "before_position" if positional else "before"
        previous = cursor.get(cursor_key)
        for row in rows:
            value = row.get(key)
            if (
                row["id"] <= 0
                or type(value) is not int
                or value <= 0
                or (previous is not None and value >= previous)
            ):
                return CommandResult(
                    False,
                    "The server returned revisions outside the requested descending page.",
                    instance,
                )
            previous = value
        if following is not None and (
            type(following) is not int or following <= 0 or not rows or following != rows[-1][key]
        ):
            return CommandResult(
                False, "The server returned an invalid revision continuation.", instance
            )
        if all_pages and next_key not in payload.data and len(rows) >= limit:
            return CommandResult(
                False,
                "This server does not report the end of the revision history. "
                "Update the server to read every page.",
                instance,
            )
        revisions.extend(rows)
        if not all_pages or following is None:
            return {**payload.data, "revisions": revisions}
        cursor = {cursor_key: following}


def revision_result(
    instance: ServerInstance,
    data: dict[str, Any],
    render: Callable[[list[dict[str, Any]]], str],
    command: tuple[str, ...],
    *,
    limit: int,
    all_pages: bool,
) -> CommandResult:
    """Fit complete revisions to one text page and continue from its final visible row."""
    from cli._output import json_requested
    from cli._recovery import format_command, target_options
    from cli._server_target import CommandResult

    if json_requested():
        return CommandResult(True, "", instance, data=data)
    rows = data["revisions"]
    if all_pages or not rows:
        return CommandResult(True, render(rows), instance, data=data)

    positional = "next_before_position" in data
    key = "position" if positional else "id"
    next_key = "next_before_position" if positional else "next_before"
    flag = "--before-position" if positional else "--before"

    def continuation(anchor: int) -> str:
        return "\nNext: " + format_command(
            (*command, "--limit", str(limit), flag, str(anchor), *target_options(instance))
        )

    def render_page(count: int) -> tuple[str, int | None]:
        selected = rows[:count]
        anchor = selected[-1][key] if count < len(rows) else data.get(next_key)
        message = render(selected)
        if anchor is not None:
            message += continuation(anchor)
        return message, anchor

    count = len(rows)
    message, anchor = render_page(count)
    if len(message) + 1 > PAGE_CHARACTERS:
        count = fitting_count(count, lambda n: len(render_page(n)[0]) + 1, PAGE_CHARACTERS)
        message, anchor = render_page(count)
        if len(message) + 1 > PAGE_CHARACTERS:
            revision = rows[0]["id"]
            read = format_command(
                (
                    *command,
                    "--limit",
                    "1",
                    flag,
                    str(rows[0][key] + 1),
                    "--json",
                    *target_options(instance),
                )
            )
            message = f"Revision {revision} exceeds the text page size. Read it in full: {read}"
            if anchor is not None:
                message += continuation(anchor)
    page = {**data, "revisions": rows[:count]}
    if anchor is not None:
        if positional:
            page.pop("next_before", None)
        page[next_key] = anchor
    return CommandResult(True, message, instance, data=page)

"""Thin RPC client for external conversation reads and imports."""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import replace
from typing import Any

from cli._input import _read_text_file
from cli._pagination import list_result, paging_requested
from cli._recovery import format_command, target_options
from cli.formatting import inline_text
from cli.memory_management import memory_reload_guidance
from cli.rpc_client import RpcPayload, rpc_call
from cli.server_management import CommandResult, ServerInstance


def dispatch_external(args: argparse.Namespace, instance: ServerInstance) -> CommandResult:
    action = args.command
    method = {"import-session": "external.import_session", "import-memory": "memory.import"}.get(
        action, "external." + action
    )
    params: dict[str, Any] = {}
    for name, target in (
        ("source", "source"),
        ("path", "path"),
        ("session", "source_session_id"),
        ("limit", "limit"),
        ("offset", "offset"),
        ("query", "query"),
        ("char_offset", "char_offset"),
        ("agent", "agent_id"),
        ("project", "project_id"),
        ("scope", "scope"),
        ("expected_digest", "expected_digest"),
    ):
        if getattr(args, name, None) is not None and not (action == "sources" and name == "limit"):
            params[target] = getattr(args, name)
    if action == "import-session" and (args.workspace or args.working_project is not None):
        params["working_project_id"] = args.working_project
    if action == "import-memory" and args.entries_file is not None:
        try:
            reviewed = _read_text_file(args.entries_file)
            params["entries"] = [
                fact.strip() for fact in re.split(r"\n\s*\n", reviewed) if fact.strip()
            ]
        except (OSError, UnicodeError, ValueError) as exc:
            message = f"Cannot read reviewed entries: {exc}. Nothing was imported."
            return CommandResult(
                ok=False,
                refused=True,
                message=json.dumps(
                    {"ok": False, "error": {"code": "invalid_entries_file", "message": message}}
                )
                if args.json
                else message,
                instance=instance,
            )
    fetch_all = action in {"list", "show", "memories"} and args.all
    if fetch_all and (params.get("offset") or params.get("char_offset")):
        message = (
            "--all starts at the beginning. Omit --offset and --char-offset to read every item."
        )
        return CommandResult(ok=False, instance=instance, refused=True, message=message)
    response = rpc_call(instance, method, params)
    if response.ok and fetch_all:
        response = _read_all_pages(instance, method, params, response)
    if not response.ok:
        if args.json:
            return CommandResult(
                ok=False,
                message=json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": response.failure.code if response.failure else "request_failed",
                            "message": response.message,
                        },
                    },
                    ensure_ascii=True,
                ),
                instance=instance,
                failure=response.failure,
            )
        return response.to_command_result()
    data = response.data
    if action == "sources" and paging_requested():
        items = data.get("items")
        if not isinstance(items, list):
            return CommandResult(
                ok=False, instance=instance, message="The server omitted the external source list."
            )
        total = len(items)
        result = list_result(
            instance,
            items,
            lambda rows: "\n".join(
                [f"sources: {len(rows)} of {total} items.", *_source_rows(rows)]
            ),
            project=lambda rows: {**data, "items": rows},
        )
        if args.json and result.ok:
            return replace(result, message=json.dumps(result.data, ensure_ascii=True))
        return result
    if args.json:
        return CommandResult(
            ok=True, message=json.dumps(data, ensure_ascii=True), instance=instance
        )
    if action == "import-session":
        lines = [
            f"Session with imported history from {inline_text(data['source'])}.",
            f"imported_entries: {data['entry_count']}",
            f"agent: {inline_text(data['agent_id'])}",
            f"session: {inline_text(data['session_id'])}",
        ]
    elif action == "import-memory":
        lines = [
            f"{len(data['entries'])} reviewed Memory entries are present in the destination.",
            *(f"  {entry['id']}: {inline_text(entry['content'])}" for entry in data["entries"]),
        ]
    else:
        items = data.get("items", [])
        lines = [f"{action}: {len(items)} of {data.get('total', len(items))} items."]
        if "path" in data:
            lines.append(f"source_path: {inline_text(data['path'])}")
        if action in {"sources", "list"}:
            lines.extend(_source_rows(items))
        else:
            for item in items:
                label = f"[{item['ordinal']}] {item['role']}" if action == "show" else item["path"]
                if action == "show" and item.get("kind", "message") != "message":
                    label += f" kind={item['kind']}"
                lines.append("  " + inline_text(label))
                if action == "memories" and item.get("digest"):
                    lines.append("    digest: " + inline_text(item["digest"]))
                lines.extend("    " + inline_text(line) for line in item["content"].splitlines())
        next_offset = data.get("next_offset")
        if next_offset is not None:
            next_char = data.get("next_char_offset", 0)
            if (
                type(next_offset) is not int
                or type(next_char) is not int
                or next_char < 0
                or (next_offset, next_char)
                <= (params.get("offset", 0), params.get("char_offset", 0))
                or action not in {"list", "show", "memories"}
            ):
                return CommandResult(
                    ok=False,
                    instance=instance,
                    message="The server returned an invalid external history continuation.",
                )
            tokens = ["vbot", "external", action, args.source]
            if action == "show":
                tokens.append(args.session)
            for flag, value in (
                ("--path", args.path),
                ("--query", getattr(args, "query", None)),
                ("--limit", args.limit),
                ("--offset", next_offset),
            ):
                if value is not None:
                    tokens.extend([flag, str(value)])
            if action in {"show", "memories"}:
                tokens.extend(["--char-offset", str(next_char)])
            command = format_command((*tokens, *target_options(instance)))
            if len(command) <= 2000 and inline_text(command) == command:
                lines.append("Next: " + command)
            else:
                continuation = f"Continue this command with --offset {next_offset}"
                if action in {"show", "memories"}:
                    continuation += f" --char-offset {next_char}"
                lines.append(continuation)
    if action == "import-session":
        lines.append(
            "Next: "
            + format_command(
                (
                    "vbot",
                    "session",
                    "show",
                    data["session_id"],
                    "--agent",
                    data["agent_id"],
                    *target_options(instance),
                )
            )
        )
    if action == "import-memory":
        lines.append("Original saved: " + inline_text(data["saved_source_path"]))
    lines.extend("Note: " + inline_text(warning) for warning in data.get("warnings", []))
    if action == "import-memory" and data.get("refresh_required") is True:
        project = args.project is not None
        lines.extend(
            memory_reload_guidance(instance, args.project if project else args.agent, project)
        )
    return CommandResult(ok=True, message="\n".join(lines), instance=instance)


def _source_rows(items: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in items:
        title = inline_text(item.get("title", item.get("name", "")))
        lines.append(f"  {inline_text(item['id'])}  {title}")
        lines.append(f"    path: {inline_text(item['path'])}")
        if item.get("cwd"):
            lines.append(f"    working_directory: {inline_text(item['cwd'])}")
    return lines


def _read_all_pages(
    instance: ServerInstance, method: str, params: dict[str, Any], first: RpcPayload
) -> RpcPayload:
    """Join pages at their row and character offsets before exposing complete records."""
    page = first
    rows: list[dict[str, Any]] = []
    identity_fields = {
        "external.list": ("id", "path"),
        "external.show": ("ordinal",),
        "external.memories": ("path",),
    }[method]
    seen: set[tuple[Any, ...]] = set()
    fragments: list[str] = []
    characters_read = 0
    warnings: dict[str, None] = {}
    position = (0, 0)
    revision = first.data.get("revision")
    check_revision = method in {"external.list", "external.show"}
    if (
        check_revision
        and first.data.get("next_offset") is not None
        and not (isinstance(revision, str) and revision)
    ):
        subject = "Session list" if method == "external.list" else "Session"
        return RpcPayload(
            instance=instance,
            ok=False,
            message=(
                f"The server did not identify the external {subject} revision. "
                "Update the server before reading multiple pages with --all."
            ),
        )
    invalid = RpcPayload(
        instance=instance,
        ok=False,
        message=(
            "The external source changed or returned an inconsistent continuation. "
            "Read the source again."
        ),
    )

    def finish_entry() -> bool:
        if fragments:
            if characters_read != rows[-1].get("characters"):
                return False
            rows[-1]["content"] = "".join(fragments)
        return True

    while True:
        data = page.data
        items = data.get("items")
        if (
            not isinstance(items, list)
            or type(data.get("total")) is not int
            or data.get("total") != first.data.get("total")
            or (check_revision and data.get("revision") != revision)
        ):
            return invalid
        for index, row in enumerate(items):
            if not isinstance(row, dict) or (
                "char_offset" in params and not isinstance(row.get("content"), str)
            ):
                return invalid
            if index == 0 and position[1]:
                if (
                    not fragments
                    or row.get("char_offset") != position[1]
                    or any(
                        rows[-1].get(k) != row.get(k)
                        for k in ("ordinal", "role", "path", "characters", "digest")
                    )
                ):
                    return invalid
                fragments.append(row["content"])
                characters_read += len(row["content"])
            else:
                if not finish_entry() or row.get("char_offset", 0) != 0:
                    return invalid
                identity = tuple(row.get(field) for field in identity_fields)
                if any(type(value) not in (str, int) for value in identity) or identity in seen:
                    return invalid
                seen.add(identity)
                rows.append(dict(row))
                fragments = [row["content"]] if "char_offset" in params else []
                characters_read = len(fragments[0]) if fragments else 0
        notes = data.get("warnings", [])
        if not isinstance(notes, list) or any(not isinstance(note, str) for note in notes):
            return invalid
        warnings.update(dict.fromkeys(notes))
        next_offset = data.get("next_offset")
        if next_offset is None:
            if not finish_entry() or len(rows) != data["total"]:
                return invalid
            entire = {**first.data, "items": rows, "next_offset": None}
            if "next_char_offset" in entire:
                entire["next_char_offset"] = 0
            if "warnings" in entire or warnings:
                entire["warnings"] = list(warnings)
            return RpcPayload(ok=True, instance=instance, data=entire)
        offset = data.get("next_char_offset", 0)
        if (
            type(next_offset) is not int
            or type(offset) is not int
            or offset < 0
            or (next_offset, offset) <= position
            or next_offset != len(rows) - bool(offset)
            or (offset and offset != characters_read)
        ):
            return invalid
        position = next_offset, offset
        following = {**params, "offset": next_offset}
        if "char_offset" in params:
            following["char_offset"] = offset
        page = rpc_call(instance, method, following)
        if not page.ok:
            return page

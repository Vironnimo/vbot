"""RPC-backed Session transcript, summary and consumption output."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from typing import Any

from cli._pagination import encode_cursor
from cli._recovery import format_command, target_options
from cli.formatting import bool_text, inline_text
from cli.rpc_client import rpc_call as _rpc_call
from cli.server_management import CommandResult, ServerInstance
from cli.session_management import SESSION_CURSOR_ERROR, SESSION_TEXT_BUDGET, _session_list_failure

type JsonObject = dict[str, Any]


def session_show(
    instance: ServerInstance,
    session_id: str,
    *,
    agent_id: str | None = None,
    summary: bool = False,
    limit: int = 20,
    cursor: dict[str, object] | None = None,
    run_id: str | None = None,
    entry: int | None = None,
    offset: int | None = None,
    all_pages: bool = False,
    json_output: bool = False,
) -> CommandResult:
    if offset is not None and entry is None:
        return _session_list_failure(
            CommandResult(False, "--offset requires --entry <seq>.", instance, refused=True),
            json_output,
        )
    params: JsonObject = {"session_id": session_id, "summary": summary, "limit": limit}
    for key, value in (
        ("agent_id", agent_id),
        ("cursor", cursor),
        ("run_id", run_id),
        ("entry", entry),
    ):
        if value is not None:
            params[key] = value
    if offset:
        params["offset"] = offset
    first: JsonObject | None = None
    pages: list[list[JsonObject]] = []
    while True:
        payload = _rpc_call(instance, "session.show", params)
        if not payload.ok:
            return _session_list_failure(payload.to_command_result(), json_output)
        data = dict(payload.data)
        session = data.get("session")
        entries = data.get("entries")
        if (
            not isinstance(session, dict)
            or not isinstance(session.get("agent_address"), str)
            or not isinstance(session.get("id"), str)
            or not isinstance(entries, list)
            or any(not isinstance(row, dict) or type(row.get("seq")) is not int for row in entries)
        ):
            return _failure(
                instance, "RPC result missing Session or transcript entries", json_output
            )
        next_cursor = data.get("next_cursor")
        if next_cursor is not None:
            previous = (params.get("cursor") or {}).get("before")
            if (
                not isinstance(next_cursor, dict)
                or type(next_cursor.get("before")) is not int
                or next_cursor["before"] < 0
                or not entries
                or next_cursor["before"] != entries[0]["seq"]
                or (type(previous) is int and next_cursor["before"] >= previous)
            ):
                return _failure(instance, SESSION_CURSOR_ERROR, json_output)
        if all_pages:
            if first is None:
                first = data
            pages.append(entries)
            if next_cursor is not None:
                params = {
                    **params,
                    "agent_id": first["session"]["agent_address"],
                    "cursor": next_cursor,
                }
                continue
            # The newest page arrives first. Each page already runs oldest to newest.
            data = {
                **first,
                "entry_format": "preview",
                "next_cursor": None,
                "entries": [row for page in reversed(pages) for row in page],
            }
        if json_output:
            if next_cursor is not None:
                data["next_cursor"] = encode_cursor(next_cursor)
            return _success(instance, json.dumps({"ok": True, **data}, ensure_ascii=True))
        message = _show_text(instance, data, params)
        if all_pages or len(message) + 1 <= SESSION_TEXT_BUDGET:
            return _success(instance, message)
        if params["limit"] <= 1 or entry is not None:
            return _failure(
                instance,
                "This record exceeds the text budget; use --json for structured data",
                False,
            )
        # Repeat the same page with a smaller limit; never skip unseen entries.
        params = {**params, "limit": max(1, params["limit"] // 2)}


def session_search(
    instance: ServerInstance,
    agent_id: str,
    session_id: str,
    query: str,
    *,
    own: bool,
    after_entry: int | None,
    json_output: bool,
    limit: int | None = None,
    cursor: dict[str, object] | None = None,
    all_pages: bool = False,
) -> CommandResult:
    params: JsonObject = {
        "agent_id": agent_id,
        "session_id": session_id,
        "query": query,
        "include_inherited": not own,
    }
    base = (
        "vbot",
        "session",
        "search",
        agent_id,
        session_id,
        f"--query={query}",
        *(("--own",) if own else ()),
        *target_options(instance),
    )
    safe_next = all(inline_text(part) == part for part in base)
    paged = limit is not None or cursor is not None or all_pages
    if cursor is not None and _search_position(cursor) is None:
        return _session_list_failure(
            CommandResult(
                False, "Use the cursor returned by this Session search.", instance, refused=True
            ),
            json_output,
        )
    if paged:
        params["limit"] = limit or (200 if json_output or all_pages else 40)
    hits: list[JsonObject] = []
    while True:
        if cursor is not None:
            params = {**params, "cursor": cursor}
        payload = _rpc_call(instance, "chat.search", params)
        if not payload.ok:
            return _session_list_failure(payload.to_command_result(), json_output)
        page = payload.data.get("hits")
        complete = payload.data.get("complete")
        if (
            not isinstance(complete, bool)
            or not isinstance(page, list)
            or any(
                not isinstance(hit, dict)
                or type(hit.get("sequence")) is not int
                or not isinstance(hit.get("snippet"), str)
                for hit in page
            )
        ):
            return _failure(
                instance, "The server did not return usable Session search results.", json_output
            )
        following = payload.data.get("next_cursor")
        if paged and complete and following is not None:
            return _failure(
                instance,
                "The server returned another search cursor for a completed page.",
                json_output,
            )
        if paged and not complete:
            position = _search_position(following)
            if not isinstance(following, dict) or position is None:
                return _failure(
                    instance,
                    "The server did not return a search continuation. "
                    "Update the server to read further matches.",
                    json_output,
                )
            previous = _search_position(cursor)
            if cursor is not None and (
                previous is None
                or position >= previous
                or following["scope"] != cursor["scope"]
                or following["end"] != cursor["end"]
            ):
                return _failure(
                    instance, "The server did not advance the Session search cursor.", json_output
                )
        if paged and not json_output and not all_pages:
            lines = [
                f"Session {_text(session_id)}: {len(page)} matches on this page, newest first."
            ]
            lines.extend(_search_hit_line(hit) for hit in page)
            if following:
                token = encode_cursor(following)
                if safe_next:
                    lines.append(
                        "Next: "
                        + format_command(
                            (*base, "--limit", str(params["limit"]), "--cursor", token)
                        )
                    )
                else:
                    lines.append("Next cursor: " + token)
            message = "\n".join(lines)
            if len(message) + 1 <= SESSION_TEXT_BUDGET:
                return _success(instance, message)
            if len(page) <= 1:
                return _failure(
                    instance,
                    "This page exceeds the text budget. Use --json for the complete result.",
                    False,
                )
            # Retry the same cursor so the next cursor never skips an unseen match.
            params = {**params, "limit": max(1, len(page) // 2)}
            continue
        hits.extend(page)
        if not all_pages or complete:
            break
        cursor = following
    start = 0
    if after_entry is not None:
        for index, hit in enumerate(hits):
            if hit["sequence"] == after_entry:
                start = index + 1
                break
        else:
            return _failure(
                instance,
                f"Entry {after_entry} is absent from the current matches. "
                "Repeat the search without --after-entry.",
                json_output,
            )
    if json_output:
        report = {"ok": True, "hits": hits[start:], "complete": complete}
        if paged:
            report["next_cursor"] = encode_cursor(following) if following else None
        return _success(
            instance,
            json.dumps(report, ensure_ascii=True),
        )
    lines = [""]
    if not complete and not paged:
        lines.append(
            "Note: the server returned a partial set of matches. Narrow the query to find more."
        )
    rows = 0
    # Reserve space for the page header, target and query in the continuation.
    budget = SESSION_TEXT_BUDGET - len(format_command(base)) - 240
    size = sum(len(line) + 1 for line in lines)
    for hit in hits[start:]:
        row = _search_hit_line(hit)
        if not paged and size + len(row) + 1 > budget:
            break
        lines.append(row)
        size += len(row) + 1
        rows += 1
    shown = f" Showing {start + 1}-{start + rows}." if rows else ""
    lines[0] = f"Session {_text(session_id)}: {len(hits)} returned matches, newest first.{shown}"
    if start + rows < len(hits):
        if rows and safe_next:
            last = hits[start + rows - 1]["sequence"]
            lines.append(f"Next: {format_command((*base, '--after-entry', str(last)))}")
        else:
            lines.append("Note: use --json to read the remaining matches.")
    return _success(instance, "\n".join(lines))


def _search_hit_line(hit: JsonObject) -> str:
    return f"  [{hit['sequence']}] {_text(hit.get('role'))}: {_text(hit['snippet'])}"


def _search_position(cursor: object) -> tuple[str, int] | None:
    if not isinstance(cursor, dict):
        return None
    key, end, stamp = cursor.get("key"), cursor.get("end"), cursor.get("time")
    if (
        type(key) is not int
        or not 0 < key <= 2**63 - 1
        or type(end) is not int
        or not 0 <= end <= 2**63 - 1
        or not isinstance(stamp, str)
        or not stamp
        or not isinstance(cursor.get("scope"), str)
        or not cursor["scope"]
    ):
        return None
    return stamp, key


def session_usage(
    instance: ServerInstance,
    session_ids: Sequence[str],
    *,
    agent_id: str | None = None,
    json_output: bool = False,
) -> CommandResult:
    params: JsonObject = {"session_ids": list(session_ids)}
    if agent_id is not None:
        params["agent_id"] = agent_id
    payload = _rpc_call(instance, "statistics.session_usage", params)
    if not payload.ok:
        return _session_list_failure(payload.to_command_result(), json_output)
    data = dict(payload.data)
    rows = data.get("sessions")
    requested = set(session_ids)
    if (
        not isinstance(rows, list)
        or len(rows) != len(requested)
        or not all(isinstance(row, dict) and _valid_usage_row(row) for row in rows)
        or {row["session_id"] for row in rows} != requested
        or type(data.get("session_count")) is not int
        or data["session_count"] < len(requested)
        or not _valid_usage_totals(data.get("total"))
    ):
        return _failure(
            instance,
            "The server returned incomplete or invalid Session usage. "
            "Repeat the read and check that the CLI and server versions match.",
            json_output,
        )
    if json_output:
        return _success(instance, json.dumps({"ok": True, **data}, ensure_ascii=True))
    lines = [
        f"Usage for {len(rows)} selected Sessions; "
        f"{data['session_count']} distinct Sessions including Sub-Agents"
    ]
    lines.append(
        "Note: own Runs only; inherited history is excluded. "
        "Costs are USD; estimates are API equivalents, not subscription invoices."
    )
    for row in rows:
        lines.append(f"Session {_text(row['session_id'])} ({_text(row['agent_address'])}):")
        lines.append("  own: " + _usage_line(row["session"]))
        lines.append(f"  Sub-Agents ({row['subagent_count']}): " + _usage_line(row["subagents"]))
        lines.append("  tree total: " + _usage_line(row["total"]))
    lines.append("Combined total (each Session counted once): " + _usage_line(data["total"]))
    message = "\n".join(lines)
    if len(message) + 1 > SESSION_TEXT_BUDGET:
        return _failure(
            instance, "Usage exceeds the text budget; select fewer ids or use --json", False
        )
    return _success(instance, message)


def _show_text(instance: ServerInstance, data: JsonObject, params: JsonObject) -> str:
    session = data["session"]
    session_id = str(session["id"])
    owner = str(session["agent_address"])
    base = ("vbot", "session", "show", session_id, "--agent", owner, *target_options(instance))
    title = _text(session.get("title") or session.get("auto_title"), 160)
    mode = "summary" if data.get("summary") else "transcript"
    lines = [
        f"Session {_text(session_id)} {mode}: {title}",
        f"Agent: {_text(owner)}; activity: {_text(session.get('activity_state'))}",
    ]
    waiting = session.get("waiting_for")
    if isinstance(waiting, dict) and any(waiting.values()):
        lines.append(
            "Waiting for: " + ", ".join(f"{key}={value}" for key, value in waiting.items() if value)
        )
    if params.get("run_id"):
        lines.append(f"Run: {_text(params['run_id'])}")
    if data.get("summary"):
        for key, label in (("task", "Initial task"), ("latest_answer", "Latest Assistant text")):
            item = data.get(key)
            if isinstance(item, dict):
                lines.append(
                    f"{label} [entry {item['seq']}]: {_text(item.get('text'))}"
                    + (" ... [shortened]" if item.get("truncated") else "")
                )
    entries = data["entries"]
    if "entry" in params:
        lines.append(f"Exact entry {params['entry']}")
    elif data.get("entry_format") == "preview":
        lines.append(f"Entry previews: {len(entries)}, oldest first.")
    else:
        lines.append(
            f"Entries: {len(entries)}, chronological within this page;"
            + (" older entries available below" if data.get("next_cursor") else " no older entries")
        )
    shortened_entry = None
    last_run = None
    context_sequences = {
        data[key]["seq"] for key in ("task", "latest_answer") if isinstance(data.get(key), dict)
    }
    for item in entries:
        if data.get("summary"):
            if item.get("run_id") and item["run_id"] != last_run:
                lines.append(f"Run: {_text(item['run_id'])}")
                last_run = item["run_id"]
            heading = f"  [{item['seq']}] {_text(item.get('role'))}"
        else:
            heading = f"  [{item['seq']}] {_text(item.get('at'))} {_text(item.get('role'))}"
            if item.get("run_id"):
                heading += f" run={_text(item['run_id'])}"
        if item.get("tool"):
            heading += f" {_text(item['tool'])}: {_text(item.get('action'))}"
            if item.get("action_truncated"):
                heading += " ... [shortened]"
        if item.get("status"):
            heading += f" [{_text(item['status'])}]"
        if item.get("result_status"):
            heading += f" recorded-result={_text(item['result_status'])}"
        if item.get("command_id"):
            heading += f" command={_text(item['command_id'])}"
        if item.get("exit_code") is not None:
            heading += f" exit={_text(item['exit_code'])}"
        if item.get("error_retryable") is not None:
            heading += f" retryable={bool_text(item['error_retryable'])}"
        if item.get("error_attempts") is not None:
            heading += f" attempts={_text(item['error_attempts'])}"
        lines.append(heading)
        if item.get("error"):
            lines.append("    Error: " + _text(item["error"]))
        for change in item.get("file_changes", []):
            lines.append(
                f"    {_text(change.get('change'))}: {_text(change.get('path'))} "
                + ("... [shortened] " if change.get("path_truncated") else "")
                + f"+{change.get('added', '?')}/-{change.get('removed', '?')}"
            )
        if item.get("more_file_changes"):
            lines.append("    Note: more file changes exist; inspect the complete Tool Result.")
        if item.get("arguments"):
            lines.append(
                "    Arguments: "
                + _text(item["arguments"])
                + (" ... [shortened]" if item.get("arguments_truncated") else "")
            )
        if item.get("text") and not (data.get("summary") and item["seq"] in context_sequences):
            lines.append(
                "    " + _text(item["text"]) + (" ... [shortened]" if item.get("truncated") else "")
            )
        for call in item.get("pending_calls", []):
            if call.get("arguments_truncated") and shortened_entry is None:
                shortened_entry = item
            lines.append(
                f"    {_text(call.get('name'))} [{_text(call.get('status'))}; "
                f"no visible Result]: {_text(call.get('arguments'))}"
                + (" ... [shortened]" if call.get("arguments_truncated") else "")
            )
        if item.get("more_calls"):
            lines.append(
                "    Note: more than 20 resultless Tool declarations; "
                "use the exact transcript script for all declarations."
            )
        if shortened_entry is None and (item.get("truncated") or item.get("arguments_truncated")):
            shortened_entry = item
    if "entry" not in params and entries and (shortened_entry or data.get("summary")):
        detail = shortened_entry or next(
            (item for item in entries if item.get("tool")), entries[-1]
        )
        lines.append(
            "Note: compact/shortened content is not the complete transcript. Read an entry with: "
            + format_command((*base, "--entry", str(detail["seq"])))
        )
    children = data.get("subagents", [])
    if data.get("subagent_count", 0):
        lines.append(
            f"Sub-Agent Sessions (direct children): {len(children)} of {data['subagent_count']}"
        )
        for child in children:
            lines.append(
                f"  {_text(child['id'])} ({_text(child['agent_address'])}) "
                f"[{_text(child.get('activity_state'))}] "
                f"{_text(child.get('title') or child.get('auto_title'), 100)}"
            )
        if len(children) < data["subagent_count"]:
            lines.append(
                "More Sub-Agents: "
                + format_command(
                    (
                        "vbot",
                        "session",
                        "list",
                        "--parent",
                        session_id,
                        "--parent-agent",
                        owner,
                        *target_options(instance),
                    )
                )
            )
    if data.get("next_offset") is not None:
        lines.append(
            "Next: "
            + format_command(
                (*base, "--entry", str(params["entry"]), "--offset", str(data["next_offset"]))
            )
        )
    elif data.get("next_cursor") is not None:
        flags = (
            *(("--summary",) if data.get("summary") else ()),
            *(("--run", str(params["run_id"])) if params.get("run_id") else ()),
        )
        lines.append(
            "Next: "
            + format_command(
                (
                    *base,
                    *flags,
                    "--limit",
                    str(params["limit"]),
                    "--cursor",
                    encode_cursor(data["next_cursor"]),
                )
            )
        )
    return "\n".join(lines)


def _valid_usage_row(row: JsonObject) -> bool:
    return (
        isinstance(row.get("session_id"), str)
        and isinstance(row.get("agent_address"), str)
        and type(row.get("subagent_count")) is int
        and row["subagent_count"] >= 0
        and all(_valid_usage_totals(row.get(key)) for key in ("session", "subagents", "total"))
    )


def _valid_usage_totals(totals: object) -> bool:
    if not isinstance(totals, dict):
        return False
    for key in ("input_tokens", "output_tokens"):
        if type(totals.get(key)) is not int or totals[key] < 0:
            return False
    for key in (
        "unpriced_calls",
        "unreported_calls",
        "estimated_input_tokens",
        "estimated_output_tokens",
    ):
        if key in totals and (type(totals[key]) is not int or totals[key] < 0):
            return False
    for key in ("cost_usd", "reported_cost_usd", "estimated_cost_usd"):
        amount = totals.get(key)
        if amount is not None and (
            type(amount) not in (int, float) or not 0 <= amount <= sys.float_info.max
        ):
            return False
    return True


def _usage_line(totals: JsonObject) -> str:
    line = (
        f"input={totals['input_tokens']} tokens; "
        f"output={totals['output_tokens']} tokens; "
        f"cost={_usd(totals.get('cost_usd'))}"
    )
    line += (
        f" (reported {_usd(totals.get('reported_cost_usd'))}; "
        f"estimated {_usd(totals.get('estimated_cost_usd'))})"
    )
    for field, label in (
        ("unpriced_calls", "unpriced calls"),
        ("unreported_calls", "calls without reported tokens"),
        ("estimated_input_tokens", "estimated input tokens"),
        ("estimated_output_tokens", "estimated output tokens"),
    ):
        if totals.get(field):
            line += f"; {label}={totals[field]}"
    return line


def _usd(value: object) -> str:
    return f"${value:.6f}" if isinstance(value, (int, float)) else "unknown"


def _text(value: object, limit: int | None = None) -> str:
    text = inline_text(str(value)) if value is not None else "-"
    return text[:limit] + "..." if limit is not None and len(text) > limit else text


def _success(instance: ServerInstance, message: str) -> CommandResult:
    return CommandResult(ok=True, message=message, instance=instance)


def _failure(instance: ServerInstance, message: str, json_output: bool) -> CommandResult:
    return _session_list_failure(
        CommandResult(ok=False, message=message, instance=instance), json_output
    )

"""Swarm-owned Wiki transactions and bounded, revision-stable reads."""

from __future__ import annotations

import sqlite3
from typing import cast

from core.utils.ids import new_id
from core.utils.timestamps import utc_now_timestamp

from ._store_database import (
    SwarmDatabase,
)
from ._store_records import _assert_epoch, _assert_mutable, _participant
from ._store_values import (
    Json,
    SwarmStoreError,
    _dump,
    _hash,
    _load,
    _request_id,
)
from ._store_wiki_reads import _metadata, _page, _page_id, _page_numbers, read_wiki
from ._wiki_edit import TextEdit, apply_text_edit, held_in_place, holds_passage
from ._wiki_evidence import (
    _LINE,
    _LINE_BREAK,
    _changed_span,
    _content_excerpt,
    _line_count,
    _line_range,
    _seam,
    _shared_start,
)

MUTATIONS = {"create", "update", "delete", "restore"}
# A passage edit that finds nothing looks this many revisions back for one that held old_text.
_ORIGIN_REVISIONS = 20
# Passage edits one update applies together, each as old_text and new_text.
_MAX_EDITS = 100
_TEXT_CHARS = 200000
_FIELDS = {
    "list": {"query", "include_deleted", "cursor", "limit"},
    "read": {"page_id", "revision", "offset", "limit"},
    "history": {"page_id", "cursor", "limit"},
    "create": {"title", "content", "request_id"},
    "update": {
        "page_id",
        "title",
        "content",
        "old_text",
        "new_text",
        "edits",
        "expected_revision",
        "request_id",
    },
    "delete": {"page_id", "expected_revision", "request_id"},
    "restore": {"page_id", "revision", "expected_revision", "request_id"},
}


def _validate(arguments: Json, *, full_read: bool) -> str:
    action = arguments.get("action")
    if not isinstance(action, str) or action not in _FIELDS:
        raise SwarmStoreError("invalid_arguments", field="action")
    for field in arguments.keys() - {"action", *_FIELDS[action]}:
        raise SwarmStoreError("inapplicable_field", field=field)
    required = {"page_id"} if action not in {"list", "create"} else set()
    if action in MUTATIONS:
        required.add("request_id")
    if action == "create":
        required.update({"title", "content"})
    if action == "restore":
        required.add("revision")
    for field in required - arguments.keys():
        raise SwarmStoreError("invalid_arguments", field=field)
    for field, value in arguments.items():
        if field in {"revision", "expected_revision", "offset", "limit"}:
            minimum = 0 if field == "offset" else 1
            maximum = (
                (_TEXT_CHARS if full_read else 20000)
                if field == "limit" and action == "read"
                else 100
                if field == "limit"
                else 2**53 - 1
            )
            if type(value) is not int or not minimum <= value <= maximum:
                raise SwarmStoreError("invalid_arguments", field=field)
        elif field == "include_deleted":
            if type(value) is not bool:
                raise SwarmStoreError("invalid_arguments", field=field)
        elif field == "edits":
            if (
                not isinstance(value, list)
                or not 1 <= len(value) <= _MAX_EDITS
                or not all(map(_valid_edit, value))
            ):
                raise SwarmStoreError("invalid_arguments", field=field)
        elif (
            not isinstance(value, str)
            or (field not in {"content", "old_text", "new_text"} and not value.strip())
            or (field == "old_text" and not value)
            or len(value)
            > (
                _TEXT_CHARS
                if field in {"content", "old_text", "new_text"}
                else 240
                if field == "title"
                else 4096
            )
        ):
            raise SwarmStoreError("invalid_arguments", field=field)
    if action in MUTATIONS:
        _request_id(arguments["request_id"])
    if action == "update":
        if not {"title", "content", "old_text", "edits"}.intersection(arguments):
            raise SwarmStoreError("invalid_arguments", field="content")
        if ("old_text" in arguments) != ("new_text" in arguments) or (
            "old_text" in arguments and "content" in arguments
        ):
            raise SwarmStoreError("invalid_arguments", field="old_text")
        if "edits" in arguments and {"old_text", "new_text", "content"} & arguments.keys():
            raise SwarmStoreError("invalid_arguments", field="edits")
    return action


def _valid_edit(item: object) -> bool:
    """Whether one of an update's ``edits`` is an old_text with its new_text."""

    return (
        isinstance(item, dict)
        and item.keys() == {"old_text", "new_text"}
        and all(isinstance(value, str) and len(value) <= _TEXT_CHARS for value in item.values())
        and bool(item["old_text"])
    )


def wiki(
    db: SwarmDatabase,
    swarm_id: str,
    actor_id: str | None,
    arguments: Json,
    expected_epoch: int | None,
    full_read: bool = False,
) -> Json:
    action = _validate(arguments, full_read=full_read)
    if full_read and action == "read" and "limit" not in arguments:
        arguments = {**arguments, "limit": _TEXT_CHARS}

    def operation(connection: sqlite3.Connection) -> Json:
        swarm = connection.execute("SELECT state FROM swarms WHERE id=?", (swarm_id,)).fetchone()
        if swarm is None:
            raise SwarmStoreError("swarm_not_found")
        actor = _participant(connection, swarm_id, actor_id) if actor_id is not None else None
        if actor is not None and expected_epoch is not None:
            _assert_epoch(connection, swarm_id, expected_epoch)
        # A page number names its page exactly. The operation uses the page's ID, while
        # a continuation repeats the call as it was made.
        call = (
            {**arguments, "page_id": _page_id(connection, swarm_id, arguments["page_id"])}
            if "page_id" in arguments
            else arguments
        )
        if action in MUTATIONS:
            if actor is not None:
                _assert_mutable(connection, swarm_id)
            elif swarm["state"] in {"stopping", "deleting"}:
                raise SwarmStoreError("swarm_closed")
            return _mutate(connection, swarm_id, actor, call)
        return read_wiki(db, connection, swarm_id, call, arguments)

    if action in MUTATIONS:
        return cast(Json, db._write(operation))
    with db._read() as connection:
        return operation(connection)


def _mutate(
    connection: sqlite3.Connection, swarm_id: str, actor: sqlite3.Row | None, arguments: Json
) -> Json:
    action = arguments["action"]
    author_id = actor["id"] if actor is not None else "user"
    scope = f"wiki:{swarm_id}:{author_id}"
    payload_hash = _hash(arguments)
    replay = connection.execute(
        "SELECT payload_hash,outcome FROM requests WHERE scope=? AND request_id=?",
        (scope, arguments["request_id"]),
    ).fetchone()
    if replay is not None:
        if replay["payload_hash"] != payload_hash:
            raise SwarmStoreError("request_conflict")
        outcome = _load(replay["outcome"])
        # Outcomes saved before pages had numbers carry only the page ID.
        outcome.setdefault("number", _page_numbers(connection, swarm_id)[outcome["page_id"]])
        return {**outcome, "replayed": True}

    def finish(saved: sqlite3.Row, details: Json, *, passages: list[Json] | None = None) -> Json:
        result = {**_metadata(saved, _page_numbers(connection, swarm_id)), **details}
        # Evidence comes from the exact saved revision and stays in the receipt. Text the
        # caller wrote is evidence only where the page differs from it, so a create or
        # whole-content update reports the saved size, and a passage edit shows where
        # its text meets the page.
        if result["deleted"]:
            pass
        elif action == "restore":
            changed = (
                None
                if result.get("unchanged")
                else _changed_span(previous_content, saved["content"])
            )
            result["content_excerpt"] = _content_excerpt(saved["content"], changed)
        elif result.get("unchanged"):
            pass
        elif passages:
            seam = _seam(saved["content"], passages)
            if seam is not None:
                result["seam"] = seam
        elif action == "create" or "content" in arguments:
            result["size"] = {
                "lines": _line_count(saved["content"]),
                "chars": len(saved["content"]),
            }
        connection.execute(
            "INSERT INTO requests(scope,request_id,payload_hash,outcome) VALUES(?,?,?,?)",
            (scope, arguments["request_id"], payload_hash, _dump(result)),
        )
        return result

    now = utc_now_timestamp()
    line = None
    previous_content = ""
    notes: list[str] = []
    outcomes: list[Json] = []
    passages: list[Json] = []
    replacement_author_id = author_id
    if action == "create":
        title, content, deleted = arguments["title"], arguments["content"], 0
        duplicate = connection.execute(
            "SELECT p.id FROM wiki_pages p JOIN wiki_revisions r "
            "ON r.page_id=p.id AND r.revision=p.revision "
            "WHERE p.swarm_id=? AND r.deleted=0 AND r.title=? AND r.content=? LIMIT 1",
            (swarm_id, title, content),
        ).fetchone()
        if duplicate is not None:
            # A repeated create from a later Tool Call must not fork the page.
            return finish(_page(connection, swarm_id, duplicate["id"]), {"unchanged": True})
        while True:
            page_id = new_id("wpg")
            if (
                connection.execute("SELECT 1 FROM wiki_pages WHERE id=?", (page_id,)).fetchone()
                is None
            ):
                break
        revision = 1
        connection.execute(
            "INSERT INTO wiki_pages(id,swarm_id,revision) VALUES(?,?,?)",
            (page_id, swarm_id, revision),
        )
    else:
        page_id = arguments["page_id"]
        current = _page(connection, swarm_id, page_id)
        previous_content = current["content"]
        expected = arguments.get("expected_revision")
        edits = _passage_edits(arguments)
        # A passage edit from an older revision applies while its passage still matches.
        rebase = (
            action == "update"
            and bool(edits)
            and "title" not in arguments
            and expected is not None
            and expected < current["revision"]
        )
        source = (
            _page(connection, swarm_id, page_id, arguments["revision"])
            if action == "restore"
            else current
        )
        title = arguments.get("title", source["title"])
        content = arguments.get("content", source["content"])
        deleted = int(action == "delete")
        state = {"current_revision": current["revision"]}
        if not edits and (title, content, deleted) == (
            current["title"],
            current["content"],
            current["deleted"],
        ):
            return finish(current, {"unchanged": True})
        if expected is not None and expected != current["revision"] and not rebase:
            raise SwarmStoreError(
                "wiki_revision_conflict", details={**state, "expected_revision": expected}
            )
        if current["deleted"] and action != "restore":
            raise SwarmStoreError("wiki_deleted", details=state)
        # A title or passage change cannot make inherited content the caller's
        # own snapshot. Only a whole submitted body grants unbased replacement;
        # a peer's content edit revokes it until another based whole-body write.
        if (
            "content" in arguments
            and expected is None
            and (
                actor is None
                or current["author_id"] != author_id
                or current["replacement_author_id"] != author_id
            )
        ):
            raise SwarmStoreError("invalid_arguments", field="expected_revision", details=state)
        if "content" not in arguments:
            replacement_author_id = source["replacement_author_id"]
        if edits:
            content, outcomes, notes, misses, passages = _apply_edits(
                connection, page_id, current["revision"], content, edits
            )
            if misses:
                base = {**state, "expected_revision": expected}
                raise SwarmStoreError(
                    "wiki_revision_conflict" if rebase else "wiki_edit_conflict",
                    # Each miss of several edits names its edit's number.
                    details={
                        **base,
                        "edits": [{"edit": number, **miss} for number, miss in misses],
                        "total": len(edits),
                    }
                    if "edits" in arguments
                    else {**base, **misses[0][1]},
                )
            line = outcomes[0]["line"]
            if content == current["content"] and title == current["title"]:
                return finish(current, {"unchanged": True, "line": line})
            if content != current["content"] and replacement_author_id != author_id:
                replacement_author_id = None
        if len(content) > _TEXT_CHARS:
            raise SwarmStoreError("invalid_arguments", field="content")
        revision = current["revision"] + 1
        connection.execute("UPDATE wiki_pages SET revision=? WHERE id=?", (revision, page_id))
    connection.execute(
        "INSERT INTO "
        "wiki_revisions(swarm_id,page_id,revision,title,content,deleted,author_id,author_name,author_kind,created_at,replacement_author_id)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            swarm_id,
            page_id,
            revision,
            title,
            content,
            deleted,
            author_id,
            actor["display_name"] if actor is not None else "User",
            "participant" if actor is not None else "user",
            now,
            replacement_author_id,
        ),
    )
    result: Json = {}
    if line is not None:
        result["line"] = line
    if "old_text" in arguments and passages:
        passage = passages[0]
        # The lines old_text covered in the revision before, and those its replacement covers now.
        result["replaced"] = {
            "old": list(_line_range(previous_content, passage["before"])),
            "new": list(_line_range(content, passage["after"], ends_line=passage["ends_line"])),
        }
    if notes:
        result["notes"] = notes
    if "edits" in arguments:
        result["edits"] = outcomes
    return finish(_page(connection, swarm_id, page_id), result, passages=passages)


def _passage_edits(arguments: Json) -> list[Json]:
    """Return an update's passage edits: its ``edits``, or its one old_text."""

    if "edits" in arguments:
        return list(arguments["edits"])
    if "old_text" in arguments:
        return [{"old_text": arguments["old_text"], "new_text": arguments["new_text"]}]
    return []


def _apply_edits(
    connection: sqlite3.Connection, page_id: str, current: int, content: str, edits: list[Json]
) -> tuple[str, list[Json], list[str], list[tuple[int, Json]], list[Json]]:
    """Apply passage edits in order, each to the content the earlier ones left.

    Return that content; for each edit that applied, its number, its line in
    that content and whether it changed the page; the notes on its passages;
    each miss with its edit's number; and, for each edit that changed the page,
    its passage: what it replaced (``before``, in the content it was applied to)
    and, in the returned content, the text it wrote (``after``) and the part of
    that text that differs from the replaced passage (``changed``), its new_text,
    and whether the replaced passage ended a line. A later edit that overlaps an
    earlier one's text joins it, which then has no new_text to compare.
    """

    outcomes: list[Json] = []
    notes: list[str] = []
    misses: list[tuple[int, Json]] = []
    passages: list[Json] = []
    for number, item in enumerate(edits, 1):
        edit = _edit(connection, page_id, current, content, item["old_text"], item["new_text"])
        if not isinstance(edit, TextEdit):
            misses.append((number, edit))
            continue
        # An edit that adds or removes lines moves the lines after it.
        shift = len(_LINE_BREAK.findall(edit.content)) - len(_LINE_BREAK.findall(content))
        for outcome in outcomes:
            if outcome["line"] > edit.line:
                outcome["line"] += shift
        outcomes.append({"edit": number, "line": edit.line, "applied": edit.applied})
        if edit.before is not None and edit.after is not None:
            for passage in passages:
                joined = _overlaps(passage["after"], edit.before)
                passage["after"] = _moved(passage["after"], edit.before, edit.after)
                passage["changed"] = _moved(passage["changed"], edit.before, edit.after)
                if joined:
                    passage.update(new_text=None, between=False)
            start, end = edit.before
            old = _LINE.findall(content[start:end])
            new = _LINE.findall(edit.content[edit.after[0] : edit.after[1]])
            # Lines both share at the start and at the end are context, not change.
            same_start = _shared_start(old, new)
            same_end = _shared_start(old[same_start:][::-1], new[same_start:][::-1])
            point = edit.after[0] + sum(map(len, new[:same_start]))
            removed = old[same_start : len(old) - same_end]
            passages.append(
                {
                    "before": edit.before,
                    "after": edit.after,
                    "changed": (point, edit.after[1] - sum(map(len, new[len(new) - same_end :]))),
                    "new_text": item["new_text"],
                    "ends_line": content[end - 1] in "\r\n",
                    # The edit only removed whole lines, so no line of the page changed.
                    "between": len(new) == same_start + same_end
                    and bool(removed)
                    and removed[-1].endswith(("\n", "\r"))
                    and (point == 0 or edit.content[point - 1] in "\r\n"),
                }
            )
        content = edit.content
        notes.extend(edit.notes)
    return content, outcomes, notes, misses, passages


def _overlaps(span: tuple[int, int], replaced: tuple[int, int]) -> bool:
    """Whether replacing ``replaced`` changes text inside ``span``."""

    return replaced[0] < span[1] and replaced[1] > span[0]


def _moved(
    span: tuple[int, int], before: tuple[int, int], after: tuple[int, int]
) -> tuple[int, int]:
    """Return where text at ``span`` lies once ``before`` was replaced by the text at ``after``.

    A replacement that overlaps the span joins it: the span then covers both.
    """

    start, end = span
    shift = (after[1] - after[0]) - (before[1] - before[0])
    if before[1] <= start:
        return start + shift, end + shift
    if before[0] >= end:
        return span
    return min(start, after[0]), max(end + shift, after[1])


def _edit(
    connection: sqlite3.Connection, page_id: str, current: int, content: str, old: str, new: str
) -> TextEdit | Json:
    """Apply one passage edit to ``content``, or return why it found no single passage.

    When old_text occurs nowhere, the newest of the last revisions that held it
    explains the miss: the next revision changed that passage. If ``content``
    already holds this edit where that revision had old_text, a peer made it,
    and the edit applies as already held.
    """

    edit = apply_text_edit(content, old, new)
    if isinstance(edit, TextEdit):
        return edit
    details: Json = {
        "occurrences": edit.occurrences,
        "similar": edit.similar,
        "lines": list(edit.lines),
        "passages": [
            {"line": item.line, "text": item.text, "truncated": item.truncated}
            for item in edit.passages
        ],
        "differences": list(edit.differences),
        "different_lines": edit.different_lines,
        "span": list(edit.span) if edit.span else None,
    }
    origin = None if edit.occurrences else _origin(connection, page_id, old, current)
    if origin is not None:
        revision, before, author = origin
        line = held_in_place(before, content, old, new)
        if line is not None:
            return TextEdit(content, line, False)
        details["origin"] = {"revision": revision, "author": author}
    return details


def _origin(
    connection: sqlite3.Connection, page_id: str, old: str, current: int
) -> tuple[int, str, str] | None:
    """Return the newest recent revision that holds ``old``, its content, and who
    saved the next revision, which changed that passage."""

    if not old.strip():
        return None
    rows = connection.execute(
        "SELECT revision,content FROM wiki_revisions WHERE page_id=? AND revision>=? "
        "AND revision<? ORDER BY revision DESC",
        (page_id, max(1, current - _ORIGIN_REVISIONS), current),
    ).fetchall()
    held = next((row for row in rows if holds_passage(row["content"], old)), None)
    if held is None:
        return None
    author = connection.execute(
        "SELECT author_name FROM wiki_revisions WHERE page_id=? AND revision=?",
        (page_id, held["revision"] + 1),
    ).fetchone()
    return int(held["revision"]), str(held["content"]), str(author["author_name"])

"""Page identity, revision queries and stable paged reads in the Swarm Wiki."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from itertools import islice
from typing import cast

from ._store_database import (
    WIKI_METADATA_COLUMNS,
    WIKI_PAGE_COLUMNS,
    WIKI_REVISION_COLUMNS,
    SwarmDatabase,
    qualified,
)
from ._store_values import Json, SwarmStoreError, _dump, wiki_number, wiki_ref

# Punctuation around a search word, as in a quoted phrase or a list of terms.
_WORD_EDGE = "\"'.,;:!?()[]{}<>“”„‘’«»"


def _page_numbers(connection: sqlite3.Connection, swarm_id: str) -> dict[str, int]:
    """Number the Swarm's pages in creation order: the first page created is "w1".

    A page is never removed on its own (delete saves a revision), and a new page's
    first revision gets a higher ID than every saved revision, so a page keeps its
    number and no number is reused.
    """

    rows = connection.execute(
        "SELECT page_id FROM wiki_revisions WHERE swarm_id=? GROUP BY page_id ORDER BY MIN(id)",
        (swarm_id,),
    ).fetchall()
    return {row["page_id"]: number for number, row in enumerate(rows, 1)}


def newest_wiki_page_number(db: SwarmDatabase, swarm_id: str) -> int | None:
    """Return the number of the Swarm's newest page, or None without pages."""

    with db._read() as connection:
        count = connection.execute(
            "SELECT COUNT(DISTINCT page_id) FROM wiki_revisions WHERE swarm_id=?", (swarm_id,)
        ).fetchone()[0]
    # Numbers are dense in creation order (see _page_numbers).
    return int(count) or None


def _page_id(connection: sqlite3.Connection, swarm_id: str, reference: str) -> str:
    """Return the ID of the page ``reference`` numbers ("w3"); any other value unchanged."""

    number = wiki_number(reference)
    if number is None:
        return reference
    numbered = {value: page_id for page_id, value in _page_numbers(connection, swarm_id).items()}
    return numbered.get(number, reference)


def _page(
    connection: sqlite3.Connection, swarm_id: str, page_id: str, revision: int | None = None
) -> sqlite3.Row:
    page = connection.execute(
        f"SELECT {WIKI_PAGE_COLUMNS} FROM wiki_pages WHERE id=? AND swarm_id=?",
        (page_id, swarm_id),
    ).fetchone()
    if page is None:
        raise SwarmStoreError("wiki_page_not_found")
    row = connection.execute(
        f"SELECT {WIKI_REVISION_COLUMNS} FROM wiki_revisions WHERE page_id=? AND revision=?",
        (page_id, page["revision"] if revision is None else revision),
    ).fetchone()
    if row is None:
        raise SwarmStoreError("wiki_revision_not_found")
    return cast(sqlite3.Row, row)


def _metadata(row: sqlite3.Row, numbers: dict[str, int]) -> Json:
    label = " ".join(row["title"].split()).replace("[", "").replace("]", "")
    number = numbers[row["page_id"]]
    return {
        "page_id": row["page_id"],
        "number": number,
        "title": row["title"],
        "revision": row["revision"],
        "deleted": bool(row["deleted"]),
        "updated_at": row["created_at"],
        "author": {"id": row["author_id"], "name": row["author_name"], "kind": row["author_kind"]},
        "link": f"[{label}](#wiki/{wiki_ref(number)})",
    }


def _search(rows: list[sqlite3.Row], query: str) -> tuple[list[str], Iterator[sqlite3.Row]]:
    """Return the searched terms and the matching pages, lazily.

    A query no page contains as written finds the pages that contain all of
    its words, in title or content. More than one term means that fallback ran.
    """

    def containing(terms: list[str]) -> Iterator[sqlite3.Row]:
        # Unicode case folding happens in Python: SQLite's lower() folds ASCII
        # only, and the read connections carry no custom functions.
        for row in rows:
            title, content = row["title"].casefold(), row["content"].casefold()
            if all(term in title or term in content for term in terms):
                yield row

    phrase = [query.casefold()] if query else []
    words = query_words(query)
    if len(words) > 1 and next(containing(phrase), None) is None:
        return words, containing(words)
    return phrase, containing(phrase)


def query_words(query: str) -> list[str]:
    """Return a query's distinct casefolded words without edge punctuation.

    A query no text holds as written matches by these words instead.
    """

    words = [word.strip(_WORD_EDGE) for word in query.casefold().split()]
    return list(dict.fromkeys(filter(None, words)))


def _read(
    row: sqlite3.Row, arguments: Json, current_revision: int, numbers: dict[str, int]
) -> Json:
    offset, limit = arguments.get("offset", 0), arguments.get("limit", 20000)
    content = row["content"]
    if offset > len(content):
        raise SwarmStoreError("invalid_arguments", field="offset")
    result = {
        **_metadata(row, numbers),
        "current_revision": current_revision,
        "content": content[offset : offset + limit],
        "offset": offset,
        "total_chars": len(content),
    }
    if offset + limit < len(content):
        result["next_call"] = {
            "tool": "swarm_wiki",
            "arguments": {**arguments, "revision": row["revision"], "offset": offset + limit},
        }
    return result


def wiki_pages(db: SwarmDatabase, swarm_id: str, containing: str | None = None) -> list[Json]:
    """Return every page's ID, number, current title and deletion state, newest change first.

    With ``containing``, return only the live pages whose current content contains
    that exact text.
    """

    with db._read() as connection:
        rows = connection.execute(
            "SELECT p.id,r.title,r.deleted FROM wiki_pages p JOIN wiki_revisions r "
            "ON r.page_id=p.id AND r.revision=p.revision WHERE p.swarm_id=? "
            "AND (? IS NULL OR (r.deleted=0 AND instr(r.content,?)>0)) ORDER BY r.id DESC",
            (swarm_id, containing, containing),
        ).fetchall()
        numbers = _page_numbers(connection, swarm_id)
    return [
        {
            "page_id": row["id"],
            "number": numbers[row["id"]],
            "title": row["title"],
            "deleted": bool(row["deleted"]),
        }
        for row in rows
    ]


def wiki_contents(
    db: SwarmDatabase, swarm_id: str, page_id: str, revisions: list[int]
) -> dict[int, str]:
    """Return the complete content of the named revisions that exist."""

    with db._read() as connection:
        page_id = _page_id(connection, swarm_id, page_id)
        return _contents(connection, swarm_id, page_id, revisions)


def _contents(
    connection: sqlite3.Connection, swarm_id: str, page_id: str, revisions: list[int]
) -> dict[int, str]:
    rows = connection.execute(
        "SELECT revision,content FROM wiki_revisions WHERE swarm_id=? AND page_id=? "
        f"AND revision IN ({','.join('?' * len(revisions))})",
        (swarm_id, page_id, *revisions),
    ).fetchall()
    return {int(row["revision"]): str(row["content"]) for row in rows}


def wiki_changes(
    db: SwarmDatabase, swarm_id: str, page_id: str, since: int, until: int
) -> Json | None:
    """Return what changed in one page from revision ``since`` to revision ``until``.

    The result holds both revisions' content and the names of everyone who saved
    a revision after ``since`` up to ``until``, most recent first. None means one
    of the two revisions does not exist.
    """

    with db._read() as connection:
        page_id = _page_id(connection, swarm_id, page_id)
        contents = _contents(connection, swarm_id, page_id, [since, until])
        authors = connection.execute(
            "SELECT author_name,MAX(revision) AS latest FROM wiki_revisions "
            "WHERE swarm_id=? AND page_id=? AND revision>? AND revision<=? "
            "GROUP BY author_id,author_name ORDER BY latest DESC",
            (swarm_id, page_id, since, until),
        ).fetchall()
    if since not in contents or until not in contents:
        return None
    return {
        "before": contents[since],
        "after": contents[until],
        "authors": [str(row["author_name"]) for row in authors],
    }


def read_wiki(
    db: SwarmDatabase,
    connection: sqlite3.Connection,
    swarm_id: str,
    call: Json,
    arguments: Json,
) -> Json:
    """Read through the resolved page id, retaining the original call in continuations."""
    action = call["action"]
    numbers = _page_numbers(connection, swarm_id)
    if action == "read":
        current = _page(connection, swarm_id, call["page_id"])
        revision = call.get("revision")
        row = (
            current
            if revision is None or revision == current["revision"]
            else _page(connection, swarm_id, call["page_id"], revision)
        )
        return _read(row, arguments, current["revision"], numbers)
    if action == "history":
        _page(connection, swarm_id, call["page_id"])
    high = connection.execute(
        "SELECT COALESCE(MAX(id),0) FROM wiki_revisions WHERE swarm_id=?", (swarm_id,)
    ).fetchone()[0]
    scope = _dump(
        {
            "swarm_id": swarm_id,
            **{key: value for key, value in call.items() if key != "cursor"},
        }
    )
    offset = 0
    if call.get("cursor"):
        offset, high = db._cursor(call["cursor"], "wiki", scope, high)
    limit = call.get("limit", 20)
    terms: list[str] = []
    if action == "history":
        rows = connection.execute(
            f"SELECT {WIKI_METADATA_COLUMNS} FROM wiki_revisions "
            "WHERE swarm_id=? AND page_id=? AND id<=? ORDER BY id DESC LIMIT ? OFFSET ?",
            (swarm_id, call["page_id"], high, limit + 1, offset),
        ).fetchall()
    else:
        query = arguments.get("query", "")
        # SQLite text substr stops at an embedded NUL. Take a bounded prefix
        # in bytes instead; four UTF-8 bytes suffice for each excerpt character.
        content_column = (
            "r.content" if query else "substr(CAST(r.content AS BLOB),1,1280) AS prefix"
        )
        latest_sql = (
            f"SELECT {qualified(WIKI_METADATA_COLUMNS, 'r')},{content_column} "
            "FROM wiki_revisions r "
            "JOIN (SELECT page_id,MAX(id) AS latest FROM wiki_revisions "
            "WHERE swarm_id=? AND id<=? GROUP BY page_id) p ON r.id=p.latest "
            "WHERE (? OR r.deleted=0) ORDER BY r.id DESC"
        )
        params = (swarm_id, high, arguments.get("include_deleted", False))
        if query:
            latest = connection.execute(latest_sql, params).fetchall()
            terms, matches = _search(latest, query)
            rows = list(islice(matches, offset, offset + limit + 1))
        else:
            rows = connection.execute(
                latest_sql + " LIMIT ? OFFSET ?", (*params, limit + 1, offset)
            ).fetchall()
    entries = []
    for row in rows[:limit]:
        value = _metadata(row, numbers)
        if action == "list" and not terms:
            # Only the final UTF-8 character could be cut by the byte limit.
            value["excerpt"] = row["prefix"].decode("utf-8", errors="ignore")[:320]
        elif terms:
            content = row["content"].casefold()
            found = [index for index in map(content.find, terms) if index >= 0]
            start = min(found) if found else 0
            if found and len(content) != len(row["content"]):
                # Case folding can expand a character (for example, sharp s to ss).
                # The excerpt indexes the original content, not that folded copy.
                folded_offset = 0
                for original_offset, character in enumerate(row["content"]):
                    folded_offset += len(character.casefold())
                    if folded_offset > start:
                        start = original_offset
                        break
            start = max(0, start - 80)
            value["excerpt"] = row["content"][start : start + 320]
        entries.append(value)
    result: Json = {"entries": entries, "has_more": len(rows) > limit}
    if action == "list" and len(terms) > 1:
        result["matched"] = "words"
    if result["has_more"]:
        result["next_call"] = {
            "tool": "swarm_wiki",
            "arguments": {
                **arguments,
                "cursor": db._make_cursor("wiki", scope, high, offset + limit),
            },
        }
    return result

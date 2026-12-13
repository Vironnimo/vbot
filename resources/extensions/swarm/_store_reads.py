"""Store reads."""

# ruff: noqa: E501
# mypy: disable-error-code=no-any-return

from __future__ import annotations

import sqlite3
from difflib import get_close_matches

from ._board_view import page_chars
from ._store_database import (
    ALIASED_DISCUSSION_COLUMNS,
    ALIASED_POST_COLUMNS,
    POST_COLUMNS,
    POST_CONTEXT_COLUMNS,
    SwarmDatabase,
)
from ._store_records import (
    _budgeted_rows,
    _discussion,
    _discussion_high_water,
    _discussion_id,
    _human_posts,
    _main,
    _participant,
    _post_high_water,
    _post_id,
)
from ._store_values import (
    Json,
    Page,
    SwarmStoreError,
    _load,
    _page,
    _post,
)

# Whether a post in the reader's audience (``r``) has not reached it yet; NULL outside it.
# A post an automatic delivery skipped counts as delivered but has not been shown.
_PENDING = (
    "CASE WHEN r.post_id IS NULL THEN NULL "
    "ELSE (r.delivered_at IS NULL OR r.skipped IS NOT NULL) END AS pending"
)
# The number of the post a human-read post answers, for the Board page.
_HUMAN_REPLY_SEQUENCE = (
    "(SELECT q.sequence FROM posts q WHERE q.id=posts.reply_to) AS reply_sequence"
)

# A human Board page holds whole posts with at most this many UTF-8 bytes of
# text; its first post always fits. The page asks for about 50 posts, so the
# bound only shortens pages of long posts. Unlike the Tool's pages, human pages
# do not follow the delivery settings, which budget what Agents read.
HUMAN_PAGE_BYTES = 256 * 1024


def _list_discussions(
    db: SwarmDatabase, swarm_id: str, participant_id: str, cursor: str | None, limit: int
) -> Page:
    with db._read() as connection:
        _participant(connection, swarm_id, participant_id)
        high_water = _discussion_high_water(connection, swarm_id)
        if cursor:
            offset, frozen_high_water = db._cursor(
                cursor, "discussions", f"{swarm_id}:{participant_id}", high_water
            )
            if frozen_high_water is None:
                raise SwarmStoreError("invalid_cursor")
            high_water = frozen_high_water
        else:
            offset = 0
        rows = connection.execute(
            f"SELECT {ALIASED_DISCUSSION_COLUMNS}, EXISTS(SELECT 1 FROM memberships m WHERE m.discussion_id=d.id AND m.participant_id=?) AS joined, (SELECT COUNT(*) FROM memberships m WHERE m.discussion_id=d.id) AS member_count, "
            "(SELECT COUNT(*) FROM recipients r JOIN posts p ON p.id=r.post_id WHERE p.discussion_id=d.id AND r.participant_id=? AND r.delivered_at IS NULL) AS pending_count "
            "FROM discussions d WHERE d.swarm_id=? AND d.sequence<=? ORDER BY d.is_main DESC,d.sequence LIMIT ? OFFSET ?",
            (participant_id, participant_id, swarm_id, high_water, limit + 1, offset),
        ).fetchall()
        entries = [
            {
                "id": r["id"],
                "sequence": r["sequence"],
                "title": r["title"],
                "joined": bool(r["joined"]),
                "member_count": r["member_count"],
                "pending_count": r["pending_count"],
            }
            for r in rows
        ]
        return _page(
            entries,
            limit,
            db._make_cursor(
                "discussions", f"{swarm_id}:{participant_id}", high_water, offset + limit
            ),
        )


def _list_human_discussions(
    db: SwarmDatabase, swarm_id: str, cursor: str | None, limit: int
) -> Page:
    with db._read() as connection:
        if connection.execute("SELECT 1 FROM swarms WHERE id=?", (swarm_id,)).fetchone() is None:
            raise SwarmStoreError("swarm_not_found")
        high_water = _discussion_high_water(connection, swarm_id)
        scope = f"human:{swarm_id}"
        if cursor:
            offset, frozen_high_water = db._cursor(cursor, "human_discussions", scope, high_water)
            if frozen_high_water is None:
                raise SwarmStoreError("invalid_cursor")
            high_water = frozen_high_water
        else:
            offset = 0
        rows = connection.execute(
            f"SELECT {ALIASED_DISCUSSION_COLUMNS}, (SELECT COUNT(*) FROM memberships m WHERE m.discussion_id=d.id) AS member_count "
            "FROM discussions d WHERE d.swarm_id=? AND d.sequence<=? "
            "ORDER BY d.is_main DESC,d.sequence LIMIT ? OFFSET ?",
            (swarm_id, high_water, limit + 1, offset),
        ).fetchall()
        return _page(
            [
                {
                    "id": row["id"],
                    "sequence": row["sequence"],
                    "title": row["title"],
                    "member_count": row["member_count"],
                }
                for row in rows
            ],
            limit,
            db._make_cursor("human_discussions", scope, high_water, offset + limit),
        )


def _read_posts(
    db: SwarmDatabase,
    swarm_id: str,
    participant_id: str,
    discussion_id: str | None,
    message_id: str | None,
    cursor: str | None,
    limit: int,
    before: str | None = None,
    offset: int = 0,
    full_page: bool = False,
) -> Page:
    with db._read() as connection:
        _participant(connection, swarm_id, participant_id)
        if discussion_id is not None:
            discussion_id = _discussion_id(connection, swarm_id, discussion_id)
        if message_id is not None:
            message_id = _post_id(connection, swarm_id, message_id)
            row = connection.execute(
                f"SELECT {ALIASED_POST_COLUMNS},{POST_CONTEXT_COLUMNS},r.route_class,{_PENDING} "
                "FROM posts p JOIN discussions d ON d.id=p.discussion_id "
                "LEFT JOIN recipients r ON r.post_id=p.id AND r.participant_id=? "
                "WHERE p.id=? AND p.swarm_id=?",
                (participant_id, message_id, swarm_id),
            ).fetchone()
            if row is None:
                raise SwarmStoreError("message_not_found", field="message_id")
            return Page((_post(row),), False, None)
        before_sequence = None
        if before is not None:
            before = _post_id(connection, swarm_id, before)
            anchor = connection.execute(
                "SELECT discussion_id,sequence FROM posts WHERE id=? AND swarm_id=?",
                (before, swarm_id),
            ).fetchone()
            if anchor is None:
                raise SwarmStoreError("message_not_found", field="before")
            # Post numbers count across the Board, so a post of another discussion
            # also ends a page of the named one.
            discussion_id = discussion_id or anchor["discussion_id"]
            before_sequence = int(anchor["sequence"])
        discussion_id = discussion_id or _main(connection, swarm_id)
        _discussion(connection, swarm_id, discussion_id)
        return _post_page(
            db,
            connection,
            swarm_id,
            participant_id,
            discussion_id,
            cursor,
            limit,
            before_sequence=before_sequence,
            skip=offset,
            full_page=full_page,
        )


def _post_suggestions(db: SwarmDatabase, swarm_id: str, value: str) -> list[Json]:
    """Return posts whose IDs are close to a post reference that matched nothing."""

    with db._read() as connection:
        ids = [
            str(row[0])
            for row in connection.execute("SELECT id FROM posts WHERE swarm_id=?", (swarm_id,))
        ]
        close = get_close_matches(value.strip(), ids, n=3, cutoff=0.85)
        if not close:
            return []
        rows = connection.execute(
            "SELECT p.id,p.sequence,p.discussion_id,p.author_name,p.text,d.title AS discussion_title,"
            "d.sequence AS discussion_sequence "
            f"FROM posts p JOIN discussions d ON d.id=p.discussion_id WHERE p.swarm_id=? AND p.id IN ({','.join('?' * len(close))})",
            (swarm_id, *close),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "sequence": row["sequence"],
                "discussion_id": row["discussion_id"],
                "discussion_sequence": row["discussion_sequence"],
                "discussion_title": row["discussion_title"],
                "author_name": row["author_name"],
                "text": row["text"],
            }
            for row in rows
        ]


def _newest_post_number(db: SwarmDatabase, swarm_id: str) -> int | None:
    """Return the Board number of the Swarm's newest post, or None without posts."""

    with db._read() as connection:
        row = connection.execute(
            "SELECT MAX(sequence) FROM posts WHERE swarm_id=?", (swarm_id,)
        ).fetchone()
    return None if row[0] is None else int(row[0])


def _read_human_posts(
    db: SwarmDatabase,
    swarm_id: str,
    discussion_id: str | None,
    message_id: str | None,
    cursor: str | None,
    limit: int,
    after: int | None = None,
    before: int | None = None,
) -> Page:
    with db._read() as connection:
        if connection.execute("SELECT 1 FROM swarms WHERE id=?", (swarm_id,)).fetchone() is None:
            raise SwarmStoreError("swarm_not_found")
        if message_id is not None:
            row = connection.execute(
                f"SELECT {POST_COLUMNS},{_HUMAN_REPLY_SEQUENCE} FROM posts WHERE id=? AND swarm_id=?",
                (_post_id(connection, swarm_id, message_id), swarm_id),
            ).fetchone()
            if row is None:
                raise SwarmStoreError("message_not_found")
            return Page(tuple(_human_posts(connection, [row])), False, None)
        discussion_id = (
            _discussion_id(connection, swarm_id, discussion_id)
            if discussion_id
            else _main(connection, swarm_id)
        )
        _discussion(connection, swarm_id, discussion_id)
        if after is not None:
            return _human_posts_after(connection, swarm_id, discussion_id, after, limit)
        return _human_post_page(
            db, connection, swarm_id, discussion_id, cursor, limit, before_sequence=before
        )


def _human_rows(
    connection: sqlite3.Connection,
    swarm_id: str,
    discussion_id: str,
    condition: str,
    parameters: tuple[int, ...],
    order: str,
    limit: int,
    offset: int = 0,
) -> tuple[list[sqlite3.Row], bool]:
    """The discussion's posts matching ``condition`` that fit one human page, in
    ``order`` of their numbers, and whether more posts follow them.

    Sizes come from the record headers first (``octet_length`` reads no text), so
    only the posts the page returns are read in full.
    """
    sizes = connection.execute(
        "SELECT sequence,octet_length(text) AS size FROM posts INDEXED BY posts_discussion_page "
        f"WHERE swarm_id=? AND discussion_id=? AND {condition} "
        f"ORDER BY sequence {order} LIMIT ? OFFSET ?",
        (swarm_id, discussion_id, *parameters, limit + 1, offset),
    ).fetchall()
    count = total = 0
    for row in sizes[:limit]:
        if count and total + row["size"] > HUMAN_PAGE_BYTES:
            break
        count += 1
        total += row["size"]
    if not count:
        return [], False
    low, high = sorted((sizes[0]["sequence"], sizes[count - 1]["sequence"]))
    rows = connection.execute(
        f"SELECT {POST_COLUMNS},{_HUMAN_REPLY_SEQUENCE} FROM posts INDEXED BY posts_discussion_page "
        f"WHERE swarm_id=? AND discussion_id=? AND sequence BETWEEN ? AND ? ORDER BY sequence {order}",
        (swarm_id, discussion_id, low, high),
    ).fetchall()
    return rows, len(sizes) > count


def _human_posts_after(
    connection: sqlite3.Connection, swarm_id: str, discussion_id: str, after: int, limit: int
) -> Page:
    """The discussion's posts numbered above ``after``, oldest first, bounded like a page.

    An open page appends what changed instead of reading its newest page again; with
    ``has_more`` it repeats the read after the last returned post.
    """
    rows, more = _human_rows(
        connection, swarm_id, discussion_id, "sequence>?", (after,), "ASC", limit
    )
    return Page(tuple(_human_posts(connection, rows)), more, None)


def _post_page(
    db: SwarmDatabase,
    connection: sqlite3.Connection,
    swarm_id: str,
    participant_id: str,
    discussion_id: str,
    cursor: str | None,
    limit: int,
    *,
    before_sequence: int | None = None,
    skip: int = 0,
    full_page: bool = False,
) -> Page:
    high_water = _post_high_water(connection, swarm_id, discussion_id)
    scope = f"{swarm_id}:{participant_id}:{discussion_id}"
    if before_sequence is not None:
        # The page ends just before a known post; its cursor continues from there.
        offset, high_water = 0, min(high_water, before_sequence - 1)
    elif cursor:
        offset, frozen_high_water = db._cursor(cursor, "posts", scope, high_water)
        if frozen_high_water is None:
            raise SwarmStoreError("invalid_cursor")
        high_water = frozen_high_water
    else:
        offset = 0
    offset += skip
    batch_chars = _load(
        connection.execute(
            "SELECT delivery_json FROM swarm_settings WHERE swarm_id=?", (swarm_id,)
        ).fetchone()[0]
    )["batch_chars"]
    rows = connection.execute(
        f"SELECT {ALIASED_POST_COLUMNS},{POST_CONTEXT_COLUMNS},r.route_class,{_PENDING} "
        "FROM posts p INDEXED BY posts_discussion_page "
        "JOIN discussions d ON d.id=p.discussion_id "
        "LEFT JOIN recipients r ON r.post_id=p.id AND r.participant_id=? "
        "WHERE p.swarm_id=? AND p.discussion_id=? AND p.sequence>0 AND p.sequence<=? "
        "ORDER BY p.sequence DESC LIMIT ? OFFSET ?",
        (participant_id, swarm_id, discussion_id, high_water, limit + 1, offset),
    ).fetchall()
    # Posts the reader has seen show compactly, so they count with that length.
    selected = (
        rows[:limit]
        if full_page
        else _budgeted_rows(
            rows, limit, batch_chars, size=lambda post: page_chars(post, participant_id)
        )
    )
    values = [_post(row) for row in reversed(selected)]
    more = len(rows) > len(selected)
    return Page(
        tuple(values),
        more,
        db._make_cursor("posts", scope, high_water, offset + len(selected)) if more else None,
    )


def _human_post_page(
    db: SwarmDatabase,
    connection: sqlite3.Connection,
    swarm_id: str,
    discussion_id: str,
    cursor: str | None,
    limit: int,
    *,
    before_sequence: int | None = None,
) -> Page:
    high_water = _post_high_water(connection, swarm_id, discussion_id)
    scope = f"human:{swarm_id}:{discussion_id}"
    if before_sequence is not None:
        # The page ends just below a known post number; its cursor continues from there.
        offset, high_water = 0, min(high_water, before_sequence - 1)
    elif cursor:
        offset, frozen_high_water = db._cursor(cursor, "human_posts", scope, high_water)
        if frozen_high_water is None:
            raise SwarmStoreError("invalid_cursor")
        high_water = frozen_high_water
    else:
        offset = 0
    rows, more = _human_rows(
        connection,
        swarm_id,
        discussion_id,
        "sequence>0 AND sequence<=?",
        (high_water,),
        "DESC",
        limit,
        offset,
    )
    return Page(
        tuple(_human_posts(connection, list(reversed(rows)))),
        more,
        db._make_cursor("human_posts", scope, high_water, offset + len(rows)) if more else None,
    )

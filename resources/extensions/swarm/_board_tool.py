"""swarm_board actions as an Agent calls them.

``prepare_board_call`` checks a normalized call and drops harmless extras.
``BoardCall`` runs one action against the Store, corrects read-only references
it can identify uniquely, explains any other failure with the exact next call,
and renders the result as readable text.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, overload

from core.sessions import TemporarySessionBinding
from core.tools import ToolContext

from . import agent_text as text
from ._board_view import (
    PAGE_LIMIT,
    Roster,
    automatic_delivery,
    call_text,
    close_discussion,
    discussion_choices,
    discussion_label,
    discussions_text,
    excerpt,
    news_text,
    outside_text,
    page_text,
    plain_mentions,
    post_block,
    post_discussion_label,
    post_suggestion,
    queued_text,
    spoken_list,
    unaddressed_mentions,
)
from ._extension_values import AgentCallError, Json, _call_request_id, _call_step_id
from ._store_values import discussion_number, discussion_ref, post_number, post_ref
from .store import Page, SwarmStoreError

if TYPE_CHECKING:
    from .extension import SwarmExtension

_FIELDS = {
    "list": {"cursor", "limit"},
    # offset (unadvertised) skips that many of the newest posts.
    "read": {"discussion_id", "message_id", "before", "cursor", "limit", "offset"},
    "post": {"discussion_id", "text", "reply_to", "recipients"},
    "create": {"title", "text", "recipients"},
    "join": {"discussion_id"},
    "leave": {"discussion_id"},
}
_REQUIRED = {
    "post": ("text",),
    "create": ("title", "text"),
    "join": ("discussion_id",),
    "leave": ("discussion_id",),
}
# Paging fields request nothing an action without pages could do.
_PAGING = frozenset({"cursor", "limit", "before", "offset"})
_REFERENCES = ("discussion_id", "message_id", "reply_to", "before")
# Tool-call markup a Model leaked into a value, such as "</invoke>" or "<｜tool▁call▁end｜>";
# no post or discussion reference contains it.
_MARKUP = re.compile(
    r"</[|｜A-Za-z]|<[|｜]|<(?:[\w-]+:)?(?:invoke|function_calls|function|parameter|tool_call)\b",
    re.IGNORECASE,
)
# Participants whose work ended; they read new posts only once the user resumes them.
_STOPPED = frozenset({"failed", "cancelled", "interrupted"})
_MAX_LIMIT = 100
_MAX_TEXT = {"text": 16000, "title": 120}


def prepare_board_call(arguments: Json) -> tuple[str, list[str]]:
    """Check a normalized call in place; return its action and notes on dropped fields."""

    action = arguments.get("action")
    if not isinstance(action, str) or action not in _FIELDS:
        raise SwarmStoreError("invalid_arguments", field="action")
    notes: list[str] = []
    for field in _REFERENCES:
        value = arguments.get(field)
        if not isinstance(value, str):
            continue
        if _MARKUP.search(value):
            kind, example = ("discussion", "d2") if field == "discussion_id" else ("post", "#42")
            raise AgentCallError(
                "invalid_arguments",
                text.REFERENCE_MARKUP.format(
                    field=field, value=_quoted(value), kind=kind, example=example
                ),
            )
        arguments[field] = value.strip().strip("\"'`[]<>").strip()
    named = None
    if action == "post" and "message_id" in arguments:
        # A post that names a post answers it, as with reply_to.
        named = message_id = arguments.pop("message_id")
        if arguments.setdefault("reply_to", message_id) != message_id:
            raise AgentCallError("invalid_arguments", text.POST_WITH_TWO_TARGETS)
    if action == "read" and "message_id" in arguments:
        if {"before", "cursor"} & arguments.keys():
            raise AgentCallError("invalid_arguments", text.MESSAGE_WITH_PAGE)
        # One exact post needs no page size or position.
        arguments.pop("limit", None)
        arguments.pop("offset", None)
    if action == "read" and "offset" in arguments:
        start = next((field for field in ("before", "cursor") if field in arguments), None)
        if start is not None:
            del arguments["offset"]
            notes.append(text.OFFSET_IGNORED.format(field=start))
    # create resolves a discussion_id against the group before deciding, and so does a
    # post with a title: a title beside an existing discussion adds nothing to the post.
    accepted = _FIELDS[action] | (
        {"discussion_id"}
        if action == "create"
        else {"title"}
        if action == "post" and "discussion_id" in arguments
        else set()
    )
    for field in sorted(arguments.keys() - {"action", *accepted}):
        users = [name for name, fields in _FIELDS.items() if field in fields]
        if field in _PAGING or not users or (action == "list" and field == "discussion_id"):
            del arguments[field]
            notes.append(text.FIELD_IGNORED.format(field=field, action=action))
            continue
        raise AgentCallError(
            "invalid_arguments",
            text.FIELD_FOR_OTHER_ACTION.format(
                action=action, field=field, actions=" or ".join(users)
            ),
        )
    for field in _REQUIRED.get(action, ()):
        value = arguments.get(field)
        if not isinstance(value, str) or not value.strip():
            if field == "text" and isinstance(named, str):
                # message_id is how read names a post, so the call may mean read.
                call = call_text({"action": "read", "message_id": named})
                raise AgentCallError(
                    "invalid_arguments", text.POST_NEEDS_TEXT_OR_READ.format(post=named, call=call)
                )
            raise AgentCallError(
                "invalid_arguments", text.BOARD_REQUIRED[field].format(action=action)
            )
    for field, value in arguments.items():
        if field == "limit":
            if type(value) is not int or value < 1:
                raise SwarmStoreError("invalid_arguments", field=field)
            if value > _MAX_LIMIT:
                arguments[field] = _MAX_LIMIT
                notes.append(text.LIMIT_CLAMPED.format(requested=value, maximum=_MAX_LIMIT))
        elif field == "offset":
            if type(value) is not int or value < 0:
                raise AgentCallError("invalid_arguments", text.OFFSET_INVALID.format(value=value))
        elif field == "title" and action == "post":
            # BoardCall.post saves the post without it once its discussion exists.
            continue
        elif field == "recipients":
            if not isinstance(value, list) or not all(
                isinstance(item, str) and item.strip() for item in value
            ):
                raise SwarmStoreError("invalid_arguments", field=field)
        elif field != "action" and (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > _MAX_TEXT.get(field, len(value))
        ):
            raise SwarmStoreError("invalid_arguments", field=field)
    if arguments.get("offset") == 0:
        del arguments["offset"]
    return action, notes


class BoardCall:
    """One swarm_board action for a bound participant."""

    def __init__(
        self,
        service: SwarmExtension,
        context: ToolContext,
        binding: TemporarySessionBinding,
        swarm: Json,
        notes: list[str],
    ) -> None:
        self.service = service
        self.store = service._store()
        self.context = context
        self.binding = binding
        self.sid = binding.group_id
        self.pid = binding.participant_id
        self.swarm = swarm
        self.main = swarm["main_discussion_id"]
        self.roster = Roster.of(swarm, binding.participant_id)
        self.notes = notes
        self.discussions_changed = False
        self.post_discussions: tuple[str, ...] = ()
        self._discussion_rows: list[Json] | None = None

    async def list(self, arguments: Json) -> Json:
        limit = arguments.get("limit", 20)
        try:
            page = await self.store.list_discussions(
                self.sid, self.pid, cursor=arguments.get("cursor"), limit=limit
            )
        except SwarmStoreError as error:
            if error.code != "invalid_cursor":
                raise
            # Listing is harmless, and a value such as "d1" is no continuation: start over.
            self.notes.append(text.LIST_CURSOR_RESTARTED.format(value=_quoted(arguments["cursor"])))
            del arguments["cursor"]
            page = await self.store.list_discussions(self.sid, self.pid, limit=limit)
        data: Json = {"user_request": self._user_request()}
        if page.has_more:
            data["more"] = text.BOARD_MORE_DISCUSSIONS.format(
                call=call_text({**arguments, "cursor": page.cursor})
            )
        # A pending count reads as a to-do; say when the posts arrive without a call.
        if automatic_delivery(self.swarm["delivery"]) and any(
            entry["pending_count"] for entry in page.entries
        ):
            data["pending"] = text.BOARD_PENDING_AUTOMATIC
        data["content"] = discussions_text(page.entries, self.main)
        return data

    async def read(self, arguments: Json) -> Json:
        query = {key: value for key, value in arguments.items() if key != "action"}
        cursor = query.get("cursor")
        if isinstance(cursor, str) and (cursor.startswith("pst_") or post_number(cursor)):
            query["before"] = query.pop("cursor")
            self.notes.append(text.CURSOR_AS_BEFORE.format(value=cursor))
        stated = query.pop("discussion_id", None) if "message_id" in query else None
        page = await self._read_page(query)
        await self.service._record_read(self.context, self.binding, page.entries)
        if "message_id" in query:
            post = page.entries[0]
            if stated is not None and not _names(
                stated, post["discussion_id"], post["discussion_sequence"]
            ):
                self.notes.append(
                    text.MESSAGE_DISCUSSION_IGNORED.format(post_id=post_ref(post["sequence"]))
                )
            return {"content": post_block(post, self.roster, self.main, with_discussion=True)}
        if page.entries:
            anchor = page.entries[0]
        elif "before" in query and "discussion_id" not in query:
            anchor = await self._post(query["before"])
        else:
            anchor = None
        if anchor is not None:
            discussion_id = anchor["discussion_id"]
            number = anchor["discussion_sequence"]
            label = post_discussion_label(anchor, self.main)
        else:
            row = await self._discussion(query.get("discussion_id") or self.main)
            discussion_id, number = row["id"], row["sequence"]
            label = discussion_label(number, row["title"], main=discussion_id == self.main)
        if "before" in query and "discussion_id" in query:
            before = await self._post(query["before"])
            if before["discussion_id"] != discussion_id:
                self.notes.append(
                    text.BEFORE_OTHER_DISCUSSION.format(
                        post_id=post_ref(before["sequence"]),
                        before_discussion=post_discussion_label(before, self.main),
                        discussion=label,
                    )
                )
        count = len(page.entries)
        if "before" in query:
            summary = (
                text.BOARD_PAGE_BEFORE.format(count=count, before=query["before"], discussion=label)
                if count
                else text.BOARD_PAGE_EMPTY_BEFORE.format(before=query["before"], discussion=label)
            )
        elif "offset" in query:
            # Callers send offset to page as elsewhere; say what it skipped and how to
            # read the newest posts, which it left out.
            newest: Json = {"action": "read"}
            if discussion_id != self.main:
                newest["discussion_id"] = discussion_ref(number)
            if "limit" in query:
                newest["limit"] = query["limit"]
            summary = (
                text.BOARD_PAGE_OFFSET.format(
                    count=count,
                    discussion=label,
                    offset=query["offset"],
                    post_id=post_ref(page.entries[-1]["sequence"]),
                    call=call_text(newest),
                )
                if count
                else text.BOARD_PAGE_EMPTY_OFFSET.format(
                    offset=query["offset"], discussion=label, call=call_text(newest)
                )
            )
        elif "cursor" in query:
            summary = text.BOARD_PAGE_OLDER.format(count=count, discussion=label)
        else:
            summary = (
                text.BOARD_PAGE_NEWEST.format(count=count, discussion=label)
                if count
                else text.BOARD_PAGE_EMPTY.format(discussion=label)
            )
        data: Json = {"page": summary}
        news = news_text(
            page.entries,
            self.pid,
            self.swarm["delivery"],
            newest=not {"before", "cursor", "offset"} & query.keys(),
        )
        if news is not None:
            data["new"] = news
        if discussion_id == self.main and not page.has_more:
            # Discussion pages omit the pinned request, which precedes the main discussion.
            data["user_request"] = self._user_request()
        if page.has_more and page.entries:
            continuation: Json = {
                "action": "read",
                "discussion_id": discussion_ref(number),
                "before": post_ref(page.entries[0]["sequence"]),
            }
            if "limit" in query:
                continuation["limit"] = query["limit"]
            data["older"] = _older(page.entries, query.get("limit", PAGE_LIMIT), continuation)
        if page.entries:
            data["content"] = page_text(
                page.entries, self.roster, self.main, full=self.context.programmatic
            )
        return data

    async def post(self, arguments: Json) -> Json:
        values = {key: value for key, value in arguments.items() if key != "action"}
        if values.pop("title", None) is not None:
            # A title names a new discussion; beside an existing one it adds nothing.
            if await self._discussion(values["discussion_id"], required=False) is None:
                raise AgentCallError(
                    "invalid_arguments",
                    text.FIELD_FOR_OTHER_ACTION.format(
                        action="post", field="title", actions="create"
                    ),
                )
            self.notes.append(text.POST_TITLE_IGNORED)
        try:
            data = await self.store.post(
                self.sid,
                self.pid,
                request_id=_call_request_id(self.context),
                expected_epoch=self.swarm["epoch"],
                step_id=_call_step_id(self.context),
                **values,
            )
        except SwarmStoreError as error:
            raise await self._write_error(error, values) from error
        if data.get("duplicate"):
            self.notes.append(text.POST_DUPLICATE.format(post_id=post_ref(data["sequence"])))
            return {
                "post_id": post_ref(data["sequence"]),
                "discussion": await self._label(data["discussion_id"]),
            }
        if not data.get("replayed"):
            self.post_discussions = (data["discussion_id"],)
        in_main = data["discussion_id"] == self.main
        long_main = in_main and len(values["text"]) > text.FULL_POST_CHARS
        addressed = data.get("addressed", [])
        states = {
            participant["id"]: participant["state"] for participant in self.swarm["participants"]
        }
        opening = data["routes"].get("main", 0) if long_main else 0
        # Outside the main discussion, a post reaches only members and addressed participants.
        outside = 0 if in_main else len(self.roster.names) - 1 - sum(data["routes"].values())
        result: Json = {
            "post_id": post_ref(data["sequence"]),
            "discussion": await self._label(data["discussion_id"]),
            "delivery": queued_text(
                data["routes"],
                [self.roster.name(pid) for pid in addressed],
                opening=opening,
                stopped=[self.roster.name(pid) for pid in addressed if states.get(pid) in _STOPPED],
                outside=outside,
                named_outside=self._named_outside(values["text"], data["discussion_id"], addressed)
                if outside
                else (),
            ),
        }
        self._note_unaddressed(values["text"], "main" if in_main else "other", opening=opening)
        if data.get("replayed"):
            result["replayed"] = text.REPLAYED
        return result

    async def create(self, arguments: Json) -> Json:
        values = {key: value for key, value in arguments.items() if key != "action"}
        stated = values.pop("discussion_id", None)
        if stated is not None:
            existing = await self._discussion(stated, required=False)
            if existing is not None and existing["id"] != self.main:
                raise AgentCallError(
                    "invalid_arguments",
                    text.CREATE_IN_DISCUSSION.format(
                        discussion_id=discussion_ref(existing["sequence"])
                    ),
                )
            if existing is None:
                self.notes.append(text.CREATE_IGNORES_ID.format(value=stated))
        data = await self.store.create_discussion(
            self.sid,
            self.pid,
            request_id=_call_request_id(self.context),
            expected_epoch=self.swarm["epoch"],
            **values,
        )
        if not data.get("replayed"):
            self.discussions_changed = True
            self.post_discussions = (data["discussion_id"], self.main)
        self._discussion_rows = None
        created = await self._discussion(data["discussion_id"])
        opening = await self._post(data["opening_post_id"])
        result: Json = {
            "discussion_id": discussion_ref(created["sequence"]),
            "opening_post_id": post_ref(opening["sequence"]),
            "status": text.BOARD_CREATED,
        }
        # Only the participants its opening addresses receive it; the others see the
        # announcement in the main discussion.
        addressed = opening.get("recipients") or []
        outside = len(self.roster.names) - 1 - len(addressed)
        if outside > 0:
            result["delivery"] = outside_text(
                outside, self._named_outside(values["text"], data["discussion_id"], addressed)
            )
        self._note_unaddressed(values["text"], "other")
        if data.get("replayed"):
            result["replayed"] = text.REPLAYED
        return result

    async def join(self, arguments: Json) -> Json:
        try:
            data = await self.store.join_discussion(
                self.sid, self.pid, arguments["discussion_id"], expected_epoch=self.swarm["epoch"]
            )
        except SwarmStoreError as error:
            raise await self._write_error(error, arguments) from error
        self.discussions_changed = not data["already"]
        recent = data["recent"]
        await self.service._record_read(self.context, self.binding, recent["entries"])
        row = await self._discussion(data["discussion_id"])
        result: Json = {
            "discussion": discussion_label(
                row["sequence"], row["title"], main=row["id"] == self.main
            ),
            "status": text.BOARD_ALREADY_JOINED if data["already"] else text.BOARD_JOINED,
        }
        if recent["has_more"] and recent["entries"]:
            result["older"] = _older(
                recent["entries"],
                PAGE_LIMIT,
                {
                    "action": "read",
                    "discussion_id": discussion_ref(row["sequence"]),
                    "before": post_ref(recent["entries"][0]["sequence"]),
                },
            )
        if recent["entries"]:
            result["content"] = page_text(
                recent["entries"], self.roster, self.main, full=self.context.programmatic
            )
        return result

    async def leave(self, arguments: Json) -> Json:
        try:
            data = await self.store.leave_discussion(
                self.sid, self.pid, arguments["discussion_id"], expected_epoch=self.swarm["epoch"]
            )
        except SwarmStoreError as error:
            raise await self._write_error(error, arguments) from error
        self.discussions_changed = not data["already"]
        return {
            "discussion": await self._label(data["discussion_id"]),
            "status": text.BOARD_ALREADY_LEFT if data["already"] else text.BOARD_LEFT,
        }

    async def _read_page(self, query: Json) -> Page:
        # Each correction replaces one reference; three attempts cover all of them.
        for _ in range(3):
            try:
                return await self.store.read_posts(
                    self.sid, self.pid, full_page=self.context.programmatic, **query
                )
            except SwarmStoreError as error:
                await self._correct_read(error, query)
        return await self.store.read_posts(
            self.sid, self.pid, full_page=self.context.programmatic, **query
        )

    async def _correct_read(self, error: SwarmStoreError, query: Json) -> None:
        """Replace a unique read-only reference match in ``query``, or raise the explanation."""

        if error.code == "message_not_found" and error.field in {"message_id", "before"}:
            value = query[error.field]
            number = post_number(value)
            newest = None if number is None else await self.store.newest_post_number(self.sid)
            if number is not None and newest is not None and number > newest:
                if error.field == "before":
                    # Every post is older than a number not given yet.
                    del query["before"]
                    self.notes.append(
                        text.BEFORE_PAST_NEWEST.format(value=value, newest=post_ref(newest))
                    )
                    return
                raise AgentCallError(
                    "message_not_found",
                    text.MESSAGE_PAST_NEWEST.format(
                        field=error.field, value=value, newest=post_ref(newest)
                    ),
                ) from error
            candidates = await self.store.post_suggestions(self.sid, value)
            if len(candidates) == 1:
                candidate = candidates[0]
                self.notes.append(
                    text.POST_CLOSE_MATCH.format(
                        field=error.field, value=value, post_id=post_ref(candidate["sequence"])
                    )
                )
                query[error.field] = candidate["id"]
                return
            parts = [text.MESSAGE_NOT_FOUND.format(field=error.field, value=value)]
            parts.extend(post_suggestion(candidate, self.main) for candidate in candidates)
            raise AgentCallError("message_not_found", " ".join(parts)) from error
        if error.code == "discussion_not_found" and "discussion_id" in query:
            value = query["discussion_id"]
            discussions = await self._discussions()
            close = close_discussion(value, discussions)
            if close is not None:
                self.notes.append(
                    text.DISCUSSION_CLOSE_MATCH.format(
                        value=value,
                        discussion=discussion_label(
                            close["sequence"], close["title"], main=close["id"] == self.main
                        ),
                    )
                )
                query["discussion_id"] = close["id"]
                return
            raise AgentCallError(
                "discussion_not_found",
                " ".join(
                    (
                        text.DISCUSSION_NOT_FOUND.format(value=value),
                        discussion_choices(discussions, self.main),
                        text.DISCUSSION_CHOOSE,
                    )
                ),
            ) from error
        if error.code == "invalid_cursor":
            raise AgentCallError("invalid_cursor", text.READ_CURSOR_INVALID) from error
        raise error

    async def _write_error(self, error: SwarmStoreError, values: Json) -> Exception:
        """Return the explanation of a failed write; never correct a write's target."""

        if error.code == "message_not_found" and error.field == "reply_to":
            value = values["reply_to"]
            # A fully identified discussion in a post-reference field is a kind
            # mistake, not a missing post. Explain it without redirecting the write.
            discussion = await self._discussion(value, required=False)
            if discussion is not None and value.startswith("d"):
                return AgentCallError(
                    "message_not_found",
                    text.REPLY_IS_DISCUSSION.format(
                        value=_quoted(value),
                        discussion=_quoted(discussion_ref(discussion["sequence"])),
                    ),
                )
            candidates = await self.store.post_suggestions(self.sid, value)
            parts = [text.REPLY_NOT_FOUND.format(value=value)]
            parts.extend(post_suggestion(candidate, self.main) for candidate in candidates)
            parts.append(
                text.REPLY_RETRY.format(post_id=post_ref(candidates[0]["sequence"]))
                if len(candidates) == 1
                else text.REPLY_CHOOSE
            )
            return AgentCallError("message_not_found", " ".join(parts))
        if error.code == "discussion_not_found" and "discussion_id" in values:
            value = values["discussion_id"]
            discussions = await self._discussions()
            close = close_discussion(value, discussions)
            return AgentCallError(
                "discussion_not_found",
                " ".join(
                    (
                        text.DISCUSSION_NOT_FOUND.format(value=value),
                        discussion_choices(discussions, self.main),
                        text.DISCUSSION_RETRY.format(
                            discussion_id=discussion_ref(close["sequence"])
                        )
                        if close is not None
                        else text.DISCUSSION_CHOOSE,
                        text.NOTHING_CHANGED,
                    )
                ),
            )
        if error.code == "reply_discussion_mismatch":
            target = await self._post(values["reply_to"])
            return AgentCallError(
                "reply_discussion_mismatch",
                text.REPLY_DISCUSSION_CONFLICT.format(
                    post_id=post_ref(target["sequence"]),
                    reply_discussion=post_discussion_label(target, self.main),
                    discussion=await self._label(values["discussion_id"]),
                ),
            )
        return error

    def _note_unaddressed(self, value: str, where: str, *, opening: int = 0) -> None:
        """Note "@" words that addressed no one, with what readers receive instead."""

        found = unaddressed_mentions(value, self.roster)
        if found.others:
            key = ("opening_one" if opening == 1 else "opening_many") if opening else where
            parts = [
                text.MENTION_NO_ONE[key].format(mentions=spoken_list(found.others), count=opening)
            ]
            # One possessive example covers every possessive; a close name is named per word.
            possessive = [item.name for item in found.corrections if item.possessive]
            if possessive:
                parts.append(text.MENTION_CORRECTED["possessive"].format(name=possessive[0]))
            parts.extend(
                text.MENTION_CORRECTED["close"].format(written=item.written, name=item.name)
                for item in found.corrections
                if not item.possessive
            )
            if len(found.corrections) < len(found.others):
                parts.append(text.MENTION_HOW["opening" if opening else "address"])
            self.notes.append(" ".join(parts))
        if found.user:
            self.notes.append(text.MENTION_USER.format(mentions=spoken_list(found.user)))

    def _named_outside(
        self, value: str, discussion_id: str, addressed: Sequence[str]
    ) -> tuple[str, ...]:
        """Name the participants a post's text names without "@" who do not receive it."""

        members = {
            participant["id"]
            for participant in self.swarm["participants"]
            if discussion_id in participant.get("discussion_ids", ())
        }
        outside = {
            pid: name
            for pid, name in self.roster.names.items()
            if pid != self.pid and pid not in addressed and pid not in members
        }
        return tuple(outside[pid] for pid in plain_mentions(value, outside))

    def _user_request(self) -> str:
        goal = post_ref(self.swarm["goal_post_sequence"])
        return text.BOARD_USER_REQUEST.format(
            post_id=goal, call=call_text({"action": "read", "message_id": goal})
        )

    async def _discussions(self) -> Sequence[Json]:
        if self._discussion_rows is None:
            rows: list[Json] = []
            cursor = None
            while True:
                page = await self.store.list_discussions(
                    self.sid, self.pid, cursor=cursor, limit=_MAX_LIMIT
                )
                rows.extend(page.entries)
                if not page.has_more:
                    break
                cursor = page.cursor
            self._discussion_rows = rows
        return self._discussion_rows

    @overload
    async def _discussion(self, reference: str) -> Json: ...

    @overload
    async def _discussion(self, reference: str, *, required: bool) -> Json | None: ...

    async def _discussion(self, reference: str, *, required: bool = True) -> Json | None:
        """Return the discussion a stored ID or a discussion number names."""

        for row in await self._discussions():
            if _names(reference, row["id"], row["sequence"]):
                return row
        if required:
            raise SwarmStoreError("discussion_not_found")
        return None

    async def _label(self, reference: str) -> str:
        row = await self._discussion(reference)
        return discussion_label(row["sequence"], row["title"], main=row["id"] == self.main)

    async def _post(self, reference: str) -> Any:
        return (await self.store.read_posts(self.sid, self.pid, message_id=reference)).entries[0]


def _older(entries: Sequence[Json], limit: int, continuation: Json) -> str:
    """Name the call for the older posts; say when the page's size bound cut it short.

    Pages fill from the newest post, so posts the bound left out are older ones.
    """

    call = call_text(continuation)
    if len(entries) < limit:
        return text.BOARD_OLDER_CUT.format(count=len(entries), limit=limit, call=call)
    return text.BOARD_OLDER.format(call=call)


def _names(reference: str, discussion_id: str, sequence: int) -> bool:
    """Whether ``reference`` is the discussion's stored ID or its number."""

    return reference == discussion_id or discussion_number(reference) == sequence


def _quoted(value: Any) -> str:
    return json.dumps(excerpt(value) if isinstance(value, str) else value, ensure_ascii=False)


__all__ = ["BoardCall", "prepare_board_call"]

"""Durable, extension-local persistence for Swarm profiles and Board state."""

# ruff: noqa: E501
# mypy: disable-error-code=no-any-return

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, cast

from core.extensions.databases import Database
from core.runs import RunNotFoundError
from core.sessions import TemporarySessionBinding

from ._store_board import (
    _create_discussion,
    _membership,
    _post_message,
)
from ._store_database import (
    DATABASE_NAME,
    SCHEMA_SQL,
    SwarmDatabase,
)
from ._store_delivery import (
    _acknowledge_delivery,
    _claim_wake,
    _list_prepared_deliveries,
    _list_wake_intents,
    _mark_wake_admitted,
    _prepare_automatic_delivery,
    _prepare_delivery,
    _prepared_delivery,
    _unchanged_automatic_delivery,
)
from ._store_lifecycle import (
    _begin_resume,
    _begin_stop,
    _bind_execution_epoch,
    _bind_participant_session,
    _fail_startup,
    _finish_admission,
    _finish_stop,
    _participant_status,
    _reconcile_run_finished,
    _record_run_started,
    _recover_interrupted,
    _set_participant_state,
    _set_swarm_state,
)
from ._store_profiles import (
    _apply_delivery_settings,
    _begin_delete,
    _create_swarm,
    _delete_profile,
    _delete_swarm,
    _existing_swarm_ids,
    _get_profile,
    _get_swarm,
    _has_unmigrated_access,
    _list_events,
    _list_profiles,
    _list_swarms,
    _migrate_inherited_access,
    _replay_start,
    _save_profile,
)
from ._store_reads import (
    _list_discussions,
    _list_human_discussions,
    _newest_post_number,
    _post_suggestions,
    _read_human_posts,
    _read_posts,
)
from ._store_values import (
    _MAX_LIMIT,
    _PARTICIPANT_STATES,
    DeliveryReceiptLookup,
    Json,
    Page,
    SwarmStoreError,
    _delivery,
    _json_object,
    _limit,
    _recipient_ids,
    _request_id,
    _revision,
    _text,
    _validate_profile,
)

__all__ = [
    "DATABASE_NAME",
    "SCHEMA_SQL",
    "DeliveryReceiptLookup",
    "Json",
    "Page",
    "SwarmDatabase",
    "SwarmStore",
    "SwarmStoreError",
]


class SwarmStore:
    """Public asynchronous persistence API for Swarm profiles and Board facts."""

    def __init__(
        self,
        database: Database,
        *,
        lookup_delivery_receipt: DeliveryReceiptLookup | None = None,
    ) -> None:
        # The Extension host owns ``database``; closing the store never closes it.
        # Store work runs on the database's own worker pool.
        self._database = SwarmDatabase(database)
        self._lookup_delivery_receipt = lookup_delivery_receipt

    async def open(self) -> None:
        await self._run(SwarmDatabase._open)

    async def close(self) -> None:
        self._database._close()

    async def has_unmigrated_access(self) -> bool:
        return await self._run(_has_unmigrated_access)

    async def migrate_inherited_access(
        self, *, tool_access: Json, allowed_skills: list[str]
    ) -> int:
        return await self._run(_migrate_inherited_access, tool_access, allowed_skills)

    async def save_profile(
        self, profile: Mapping[str, Any], *, expected_revision: int | None
    ) -> Json:
        normalized = _validate_profile(profile)
        return await self._run(_save_profile, normalized, expected_revision, "slug" not in profile)

    async def get_profile(self, profile_id: str) -> Json:
        return await self._run(_get_profile, profile_id)

    async def list_profiles(self, *, cursor: str | None = None, limit: int = 20) -> Page:
        return await self._run(_list_profiles, cursor, _limit(limit))

    async def delete_profile(self, profile_id: str, *, expected_revision: int) -> None:
        _revision(expected_revision, "expected_revision")
        await self._run(_delete_profile, profile_id, expected_revision)

    async def create_swarm(
        self,
        profile_id: str,
        prompt: str,
        effective_configuration: Mapping[str, Any],
        *,
        request_id: str,
        expected_profile_revision: int,
    ) -> Json:
        if not isinstance(prompt, str) or not prompt.strip():
            raise SwarmStoreError("invalid_arguments", field="prompt")
        _request_id(request_id)
        _revision(expected_profile_revision, "expected_profile_revision")
        return await self._run(
            _create_swarm,
            profile_id,
            prompt,
            _json_object(effective_configuration),
            request_id,
            expected_profile_revision,
        )

    async def replay_start(
        self,
        profile_id: str,
        prompt: str,
        *,
        request_id: str,
        expected_profile_revision: int | None = None,
        working_directory: str | None = None,
    ) -> Json | None:
        """Replay an admitted Start against its retained configuration snapshot."""
        _request_id(request_id)
        if expected_profile_revision is not None:
            _revision(expected_profile_revision, "expected_profile_revision")
        return await self._run(
            _replay_start,
            profile_id,
            prompt,
            request_id,
            expected_profile_revision,
            working_directory,
        )

    async def begin_delete(self, swarm_id: str) -> bool:
        return await self._run(_begin_delete, swarm_id)

    async def delete_swarm(self, swarm_id: str) -> None:
        await self._run(_delete_swarm, swarm_id)

    async def get_swarm(self, swarm_id: str, *, include_snapshot: bool = True) -> Json:
        return await self._run(_get_swarm, swarm_id, include_snapshot)

    async def existing_swarm_ids(self, swarm_ids: Sequence[str]) -> set[str]:
        """Return which of these ids name a Swarm in this database, in any state."""
        return await self._run(_existing_swarm_ids, list(swarm_ids))

    async def apply_delivery_settings(
        self,
        swarm_id: str,
        delivery: Mapping[str, Any],
        *,
        expected_revision: int,
        request_id: str,
        actor: str,
    ) -> Json:
        _revision(expected_revision, "expected_revision")
        _request_id(request_id)
        if not isinstance(actor, str) or not actor:
            raise SwarmStoreError("invalid_arguments", field="actor")
        return await self._run(
            _apply_delivery_settings,
            swarm_id,
            _delivery(delivery),
            expected_revision,
            request_id,
            actor,
        )

    async def set_swarm_state(self, swarm_id: str, state: str) -> Json:
        if state not in {"running", "idle", "needs_attention"}:
            raise SwarmStoreError("invalid_arguments", field="state")
        return await self._run(_set_swarm_state, swarm_id, state)

    async def fail_startup(
        self,
        swarm_id: str,
        *,
        expected_epoch: int,
        request_id: str,
        kind: Literal["start", "resume"],
    ) -> Json:
        """Close a partially prepared epoch while preserving the Swarm for Resume."""
        if type(expected_epoch) is not int or expected_epoch < 0:
            raise SwarmStoreError("invalid_arguments", field="expected_epoch")
        return await self._run(_fail_startup, swarm_id, expected_epoch, request_id, kind)

    async def set_participant_state(
        self, swarm_id: str, participant_id: str, state: str, *, idle_boundary: int | None = None
    ) -> Json:
        if state not in _PARTICIPANT_STATES or (
            idle_boundary is not None and (type(idle_boundary) is not int or idle_boundary < 0)
        ):
            raise SwarmStoreError("invalid_arguments", field="state")
        return await self._run(
            _set_participant_state, swarm_id, participant_id, state, idle_boundary
        )

    async def participant_status(
        self,
        swarm_id: str,
        participant_id: str,
        *,
        cursor: str | None = None,
        limit: int = 20,
    ) -> Json:
        return await self._run(
            _participant_status,
            swarm_id,
            participant_id,
            cursor,
            _limit(limit),
        )

    async def record_run_started(
        self, swarm_id: str, participant_id: str, *, run_id: str, expected_epoch: int
    ) -> Json:
        return await self._run(
            _record_run_started, swarm_id, participant_id, run_id, expected_epoch
        )

    async def reconcile_run_finished(
        self, swarm_id: str, participant_id: str, *, run_id: str, expected_epoch: int, outcome: str
    ) -> Json:
        if outcome not in {"completed", "failed", "cancelled", "interrupted"}:
            raise SwarmStoreError("invalid_arguments", field="outcome")
        return await self._run(
            _reconcile_run_finished, swarm_id, participant_id, run_id, expected_epoch, outcome
        )

    async def recover_interrupted(self) -> list[Json]:
        """Close recoverable epochs without admitting or scheduling participant work."""
        return await self._run(_recover_interrupted)

    async def begin_stop(self, swarm_id: str, *, request_id: str, actor: str) -> Json:
        _request_id(request_id)
        if not isinstance(actor, str) or not actor:
            raise SwarmStoreError("invalid_arguments", field="actor")
        return await self._run(_begin_stop, swarm_id, request_id, actor)

    async def finish_stop(
        self, swarm_id: str, *, request_id: str, actor: str, drain_report: Mapping[str, Any]
    ) -> Json:
        _request_id(request_id)
        if not isinstance(actor, str) or not actor:
            raise SwarmStoreError("invalid_arguments", field="actor")
        return await self._run(
            _finish_stop, swarm_id, request_id, actor, _json_object(drain_report)
        )

    async def begin_resume(
        self, swarm_id: str, *, request_id: str, actor: str, participant_id: str | None = None
    ) -> Json:
        _request_id(request_id)
        if not isinstance(actor, str) or not actor:
            raise SwarmStoreError("invalid_arguments", field="actor")
        return await self._run(_begin_resume, swarm_id, request_id, actor, participant_id)

    async def finish_admission(
        self,
        swarm_id: str,
        *,
        request_id: str,
        kind: Literal["start", "resume"],
        runs: Sequence[Json],
    ) -> Json:
        """Retain the result of one admission request without replaying its effects."""
        return await self._run(_finish_admission, swarm_id, request_id, kind, list(runs))

    async def list_swarms(self, *, cursor: str | None = None, limit: int = 20) -> Page:
        return await self._run(_list_swarms, cursor, _limit(limit))

    async def list_events(
        self, swarm_id: str, *, cursor: str | None = None, limit: int = 20
    ) -> Page:
        return await self._run(_list_events, swarm_id, cursor, _limit(limit))

    async def bind_execution_epoch(
        self, swarm_id: str, *, expected_epoch: int, execution_epoch: str
    ) -> Json:
        if type(expected_epoch) is not int or expected_epoch < 0 or not execution_epoch:
            raise SwarmStoreError("invalid_arguments")
        return await self._run(_bind_execution_epoch, swarm_id, expected_epoch, execution_epoch)

    async def bind_participant_session(self, binding: TemporarySessionBinding) -> None:
        await self._run(_bind_participant_session, binding)

    async def prepare_inbox_delivery(
        self, swarm_id: str, participant_id: str, *, limit: int = 20
    ) -> Json:
        return await self._run(
            _prepare_delivery, swarm_id, participant_id, None, _limit(limit), "swarm_inbox"
        )

    async def list_prepared_deliveries(self, *, cursor: str | None = None, limit: int = 20) -> Page:
        """Return bounded unacknowledged receipts for read-only startup reconciliation."""
        return await self._run(_list_prepared_deliveries, cursor, _limit(limit))

    async def reconcile_prepared_deliveries(self) -> Json:
        """Acknowledge every saved batch whose Session already committed its receipt.

        Startup repair for a stop between a Session's receipt commit and the
        batch acknowledgment, which would otherwise deliver the posts again.
        A batch without a receipt stays pending; a batch whose receipt conflicts
        or whose Session binding is gone is counted and left unacknowledged.
        """
        # Acknowledging removes rows from the listing, so page through it first.
        receipt_ids: list[str] = []
        cursor: str | None = None
        while True:
            page = await self.list_prepared_deliveries(cursor=cursor, limit=_MAX_LIMIT)
            receipt_ids.extend(str(entry["receipt_id"]) for entry in page.entries)
            if not page.has_more:
                break
            cursor = page.cursor
        counts = {"acknowledged": 0, "conflicting": 0, "unreachable": 0}
        for receipt_id in receipt_ids:
            try:
                if await self.reconcile_delivery(receipt_id):
                    counts["acknowledged"] += 1
            except SwarmStoreError as error:
                if error.code != "receipt_conflict":
                    raise
                counts["conflicting"] += 1
            except RunNotFoundError:
                counts["unreachable"] += 1
        return counts

    async def list_wake_intents(
        self, swarm_id: str, *, cursor: str | None = None, limit: int = 20
    ) -> Page:
        return await self._run(_list_wake_intents, swarm_id, cursor, _limit(limit))

    async def claim_wake(self, swarm_id: str, participant_id: str, *, expected_epoch: int) -> Json:
        return await self._run(_claim_wake, swarm_id, participant_id, expected_epoch)

    async def mark_wake_admitted(
        self,
        swarm_id: str,
        participant_id: str,
        *,
        expected_epoch: int,
        run_id: str,
        boundary: int | None,
    ) -> Json:
        if (
            not isinstance(run_id, str)
            or not run_id
            or (boundary is not None and (type(boundary) is not int or boundary < 0))
        ):
            raise SwarmStoreError("invalid_arguments")
        return await self._run(
            _mark_wake_admitted, swarm_id, participant_id, expected_epoch, run_id, boundary
        )

    async def prepare_board_read_delivery(
        self, swarm_id: str, participant_id: str, post_ids: Sequence[str]
    ) -> Json:
        if isinstance(post_ids, (str, bytes)) or not all(
            isinstance(post_id, str) for post_id in post_ids
        ):
            raise SwarmStoreError("invalid_arguments", field="post_ids")
        return await self._run(
            _prepare_delivery,
            swarm_id,
            participant_id,
            tuple(dict.fromkeys(post_ids)),
            _MAX_LIMIT,
            "swarm_board_read",
        )

    async def prepare_automatic_delivery(
        self,
        swarm_id: str,
        participant_id: str,
        *,
        expected_epoch: int,
        admission_boundary: int | None = None,
    ) -> Json:
        if admission_boundary is not None and (
            type(admission_boundary) is not int or admission_boundary < 0
        ):
            raise SwarmStoreError("invalid_arguments", field="admission_boundary")
        if type(expected_epoch) is not int or expected_epoch < 0:
            raise SwarmStoreError("invalid_arguments", field="expected_epoch")
        return await self._prepare_automatic(
            swarm_id, participant_id, expected_epoch, admission_boundary, False
        )

    async def prepare_wake(
        self,
        swarm_id: str,
        participant_id: str,
        *,
        expected_epoch: int,
        announce: bool = True,
        wake_routes: frozenset[str] | None = None,
    ) -> Json:
        """Prepare idle delivery; explicit Resume does not announce an automatic wake.

        ``wake_routes`` narrows which pending routes announce a wake; posts by the
        user always do. ``None`` lets every route whose settings wake idle Agents.
        """
        if type(expected_epoch) is not int or expected_epoch < 0:
            raise SwarmStoreError("invalid_arguments", field="expected_epoch")
        return await self._prepare_automatic(
            swarm_id, participant_id, expected_epoch, None, True, announce, wake_routes
        )

    async def _prepare_automatic(
        self,
        swarm_id: str,
        participant_id: str,
        expected_epoch: int,
        boundary: int | None,
        wake_only: bool,
        announce: bool = True,
        wake_routes: frozenset[str] | None = None,
    ) -> Json:
        """Prepare automatic delivery; a read answers when it would write nothing.

        Why the read cannot lose a delivery: ``_unchanged_automatic_delivery``.
        """
        unchanged = await self._database.read(
            lambda connection: _unchanged_automatic_delivery(
                connection, swarm_id, participant_id, expected_epoch, boundary, wake_only, announce
            )
        )
        if unchanged is not None:
            return unchanged
        return await self._run(
            _prepare_automatic_delivery,
            swarm_id,
            participant_id,
            expected_epoch,
            boundary,
            wake_only,
            announce,
            wake_routes,
        )

    async def reconcile_delivery(self, receipt_id: str) -> bool:
        _request_id(receipt_id)
        prepared = await self._run(_prepared_delivery, receipt_id)
        if prepared is None:
            return False
        if self._lookup_delivery_receipt is None:
            raise RuntimeError("SwarmStore has no delivery receipt lookup")
        receipt = await self._lookup_delivery_receipt(
            prepared["address"],
            prepared["generation_id"],
            prepared["owner_name"],
            receipt_id,
        )
        return await self._run(_acknowledge_delivery, prepared, receipt)

    async def list_discussions(
        self, swarm_id: str, participant_id: str, *, cursor: str | None = None, limit: int = 20
    ) -> Page:
        return await self._run(_list_discussions, swarm_id, participant_id, cursor, _limit(limit))

    async def list_human_discussions(
        self, swarm_id: str, *, cursor: str | None = None, limit: int = 20
    ) -> Page:
        """List public Board discussions without creating participant delivery state."""
        return await self._run(_list_human_discussions, swarm_id, cursor, _limit(limit))

    async def read_posts(
        self,
        swarm_id: str,
        participant_id: str,
        *,
        discussion_id: str | None = None,
        message_id: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
        before: str | None = None,
        offset: int = 0,
        full_page: bool = False,
    ) -> Page:
        """Read one post, or a page of a discussion's posts ending at its newest post.

        ``before`` ends the page just below that post's number, in ``discussion_id``
        when given and otherwise in the post's own discussion; ``cursor`` continues a
        previous page; ``offset`` then skips that many more of the newest posts.
        """
        if message_id is not None and (
            discussion_id is not None
            or cursor is not None
            or limit != 20
            or before is not None
            or offset
        ):
            raise SwarmStoreError("invalid_arguments", field="message_id")
        if before is not None and cursor is not None:
            raise SwarmStoreError("invalid_arguments", field="before")
        if type(offset) is not int or offset < 0:
            raise SwarmStoreError("invalid_arguments", field="offset")
        return await self._run(
            _read_posts,
            swarm_id,
            participant_id,
            discussion_id,
            message_id,
            cursor,
            _limit(limit),
            before,
            offset,
            full_page,
        )

    async def post_suggestions(self, swarm_id: str, value: str) -> list[Json]:
        """Return posts that a post reference which matched nothing may mean."""
        return await self._run(_post_suggestions, swarm_id, value)

    async def newest_post_number(self, swarm_id: str) -> int | None:
        """Return the Board number of the newest post, or None without posts."""
        return cast(int | None, await self._run(_newest_post_number, swarm_id))

    async def read_human_posts(
        self,
        swarm_id: str,
        *,
        discussion_id: str | None = None,
        message_id: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
        after: int | None = None,
        before: int | None = None,
    ) -> Page:
        """Read public Board history without participant membership or receipts.

        A page holds whole posts, at most ``limit`` and ``HUMAN_PAGE_BYTES`` of
        text, independently of the delivery settings. With ``after`` (a post
        number), read only the discussion's posts numbered above it, oldest first;
        ``has_more`` means the read repeats after the last returned post. With
        ``before`` (a post number), the page ends just below that post, and its
        cursor continues with earlier ones.
        """
        if message_id is not None and (
            discussion_id is not None
            or cursor is not None
            or limit != 20
            or after is not None
            or before is not None
        ):
            raise SwarmStoreError("invalid_arguments", field="message_id")
        if after is not None and (type(after) is not int or after < 0 or cursor is not None):
            raise SwarmStoreError("invalid_arguments", field="after")
        if before is not None and (
            type(before) is not int or before < 1 or cursor is not None or after is not None
        ):
            raise SwarmStoreError("invalid_arguments", field="before")
        return await self._run(
            _read_human_posts,
            swarm_id,
            discussion_id,
            message_id,
            cursor,
            _limit(limit),
            after,
            before,
        )

    async def post(
        self,
        swarm_id: str,
        sender_id: str,
        *,
        text: str,
        request_id: str,
        discussion_id: str | None = None,
        reply_to: str | None = None,
        recipients: Sequence[str] = (),
        author_kind: str = "participant",
        author_name: str | None = None,
        expected_epoch: int | None = None,
        step_id: str | None = None,
    ) -> Json:
        """Persist an idempotent Board post.

        ``step_id`` names the Model response whose Tool Call requested the post: a
        second request of that step with an identical post saves nothing and returns
        the first one's outcome with ``duplicate``.
        """
        _text(text, "text", 16_000)
        _request_id(request_id)
        if author_kind not in {"participant", "user"}:
            raise SwarmStoreError("invalid_arguments", field="author_kind")
        normalized_recipients = _recipient_ids(recipients)
        return await self._run(
            _post_message,
            swarm_id,
            sender_id,
            text,
            request_id,
            discussion_id,
            reply_to,
            normalized_recipients,
            author_kind,
            author_name,
            expected_epoch,
            step_id,
        )

    async def post_human(
        self,
        swarm_id: str,
        *,
        text: str,
        request_id: str,
        discussion_id: str | None = None,
        reply_to: str | None = None,
        recipients: Sequence[str] = (),
        author_name: str = "User",
    ) -> Json:
        """Persist an idempotent user-attributed public Board post."""
        _text(text, "text", 16_000)
        _request_id(request_id)
        if not isinstance(author_name, str) or not author_name.strip() or len(author_name) > 120:
            raise SwarmStoreError("invalid_arguments", field="author_name")
        return await self._run(
            _post_message,
            swarm_id,
            "user",
            text,
            request_id,
            discussion_id,
            reply_to,
            _recipient_ids(recipients),
            "user",
            author_name.strip(),
            None,
        )

    async def create_discussion(
        self,
        swarm_id: str,
        participant_id: str,
        *,
        title: str,
        text: str,
        request_id: str,
        recipients: Sequence[str] = (),
        expected_epoch: int | None = None,
    ) -> Json:
        _text(title, "title", 120)
        _text(text, "text", 16_000)
        _request_id(request_id)
        return await self._run(
            _create_discussion,
            swarm_id,
            participant_id,
            title,
            text,
            request_id,
            _recipient_ids(recipients),
            expected_epoch,
        )

    async def join_discussion(
        self,
        swarm_id: str,
        participant_id: str,
        discussion_id: str,
        *,
        expected_epoch: int | None = None,
    ) -> Json:
        return await self._run(
            _membership, swarm_id, participant_id, discussion_id, True, expected_epoch
        )

    async def leave_discussion(
        self,
        swarm_id: str,
        participant_id: str,
        discussion_id: str,
        *,
        expected_epoch: int | None = None,
    ) -> Json:
        return await self._run(
            _membership, swarm_id, participant_id, discussion_id, False, expected_epoch
        )

    async def wiki(
        self,
        swarm_id: str,
        actor_id: str | None,
        arguments: Json,
        *,
        expected_epoch: int | None = None,
        full_read: bool = False,
    ) -> Json:
        from ._store_wiki import wiki

        return await self._run(wiki, swarm_id, actor_id, arguments, expected_epoch, full_read)

    async def wiki_pages(self, swarm_id: str, containing: str | None = None) -> list[Json]:
        """Return every Wiki page's ID, current title and deletion state.

        With ``containing``, return only the live pages whose current content
        contains that exact text.
        """
        from ._store_wiki_reads import wiki_pages

        return cast(list[Json], await self._run(wiki_pages, swarm_id, containing))

    async def newest_wiki_page_number(self, swarm_id: str) -> int | None:
        """Return the number of the newest Wiki page, or None without pages."""
        from ._store_wiki_reads import newest_wiki_page_number

        return cast(int | None, await self._run(newest_wiki_page_number, swarm_id))

    async def wiki_contents(
        self, swarm_id: str, page_id: str, revisions: list[int]
    ) -> dict[int, str]:
        """Return the complete content of existing revisions of one Wiki page."""
        from ._store_wiki_reads import wiki_contents

        return cast(dict[int, str], await self._run(wiki_contents, swarm_id, page_id, revisions))

    async def wiki_changes(
        self, swarm_id: str, page_id: str, since: int, until: int
    ) -> Json | None:
        """Return both revisions' content and who saved the revisions between them."""
        from ._store_wiki_reads import wiki_changes

        return cast(Json | None, await self._run(wiki_changes, swarm_id, page_id, since, until))

    async def _run(self, function: Callable[..., Any], *arguments: Any) -> Any:
        return await self._database.run(function, *arguments)

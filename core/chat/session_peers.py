"""Peer discovery and observation over every reachable Session and its Runs."""

from __future__ import annotations

import asyncio
import base64
import binascii
import builtins
import json
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.agents import LIBRARIAN_AGENT_ID, LIVE_BACKEND_AGENT_ID, LIVE_VOICE_AGENT_ID
from core.chat._peer_replies import PeerReplyForwarding as PeerReplyForwarding
from core.runs import MODEL_STEP_USAGE_EVENT, USER_MESSAGE_EVENT, Run
from core.sessions import (
    SessionAddress,
    SessionConversationMessage,
    SessionConversationPage,
    SessionListCursor,
    SessionListFilters,
    SessionProjectGrouping,
)
from core.sessions.errors import SessionNotFoundError

if TYPE_CHECKING:
    from core.activity import SessionActivity
    from core.runs import ChatRunManager
    from core.sessions import ChatSessionManager
    from core.tools import ToolContext

JsonObject = dict[str, Any]
_BUILTINS = (LIBRARIAN_AGENT_ID, LIVE_BACKEND_AGENT_ID, LIVE_VOICE_AGENT_ID)
# Sub-Agent Sessions answer their Parent; Cron Sessions are bounded background
# jobs without peer coordination.
_FILTERS = SessionListFilters(
    include_subagents=False,
    include_memory_reflections=False,
    include_skill_reflections=False,
    include_cron=False,
)
_MAX_SCAN = 1000


class SessionPeerError(Exception):
    """A refused peer operation with its Tool-visible recovery guidance."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class SessionPeer:
    address: SessionAddress
    generation_id: str
    id: str
    title: str
    working_project_id: str | None
    last_active_at: str


class SessionPeers:
    """Coordinate peer reads; Chat owns admitted messages and Runs own waiting work."""

    def __init__(
        self, sessions: ChatSessionManager, activity: SessionActivity, runs: ChatRunManager
    ) -> None:
        self.sessions = sessions
        self.activity = activity
        self.runs = runs

    def reference(self, address: SessionAddress, generation_id: str) -> str:
        """Represent one exact canonical address/generation, never an authority token."""
        return _encode(
            "session",
            [
                self.sessions.history_id,
                address.project_id,
                address.agent_id,
                address.session_id,
                generation_id,
            ],
        )

    def address_of(self, id: str) -> tuple[SessionAddress, str]:
        """Return the address and generation a reference names, without checking either."""
        return self._decode_reference(id)

    async def own(self, context: ToolContext) -> SessionPeer:
        address = _caller(context)
        return await self.sessions.run_async(
            self._peer, context, address, context.session_generation_id, True
        )

    async def resolve(self, context: ToolContext, id: str) -> SessionPeer:
        address, generation = self._decode_reference(id)
        return await self.sessions.run_async(self._peer, context, address, generation, False)

    def _decode_reference(self, id: str) -> tuple[SessionAddress, str]:
        value = _decode(id, "session")
        if (
            not isinstance(value, list)
            or len(value) != 5
            or value[0] != self.sessions.history_id
            or value[1] is not None
            and not isinstance(value[1], str)
            or not all(isinstance(part, str) and part for part in value[2:])
        ):
            raise _unavailable()
        return SessionAddress(value[1], value[2], value[3]), value[4]

    def _check_caller(self, context: ToolContext) -> None:
        try:
            binding = self.sessions.working_project(_caller(context))
        except SessionNotFoundError as error:
            raise _caller_unavailable() from error
        if binding.archived or binding.generation_id != context.session_generation_id:
            raise _caller_unavailable()

    def _peer(
        self,
        context: ToolContext,
        address: SessionAddress,
        generation: str | None,
        own: bool,
    ) -> SessionPeer:
        self._check_caller(context)
        unavailable = _caller_unavailable if own else _unavailable
        excluded = _caller_excluded if own else _excluded
        if not own and address == _caller(context):
            raise SessionPeerError(
                "current_session",
                "This is your Session. Use its existing conversation; "
                "use list to find another Session.",
            )
        if address.project_id is None and address.agent_id in _BUILTINS:
            raise excluded()
        # Capture the generation before reading mutable descriptors. A later
        # replacement then fails the content projection's generation check;
        # cross-Session reads never acquire the recipient's write lock while
        # Chat can hold the caller's write lease across a Tool batch.
        version = self.sessions.list_history_versions([address]).get(address)
        if version is None or generation is not None and version[0] != generation:
            raise unavailable()
        summary = self.sessions.summary(address, filters=None if own else _FILTERS)
        if summary is None:
            if not own and self.sessions.summary(address) is not None:
                raise _excluded()
            raise unavailable()
        # A Sub-Agent can join the user's chats without becoming an independent
        # peer. Older children may retain only the Parent link or only a Run kind.
        if not own and (summary.get("is_subagent_session") or summary.get("subagent_parent")):
            raise _excluded()
        try:
            binding = self.sessions.working_project(address)
        except SessionNotFoundError as error:
            raise unavailable() from error
        if binding.archived or binding.generation_id != version[0]:
            raise unavailable()
        if self.sessions.temporary_binding(address) is not None:
            raise excluded()
        descriptor = self.sessions.descriptor_sources([address]).get(address)
        if descriptor is None:
            raise unavailable()
        if descriptor.recall_visibility == "hidden" or (
            not own and descriptor.recall_visibility == "subagent"
        ):
            raise excluded()
        title = str(summary.get("title") or summary.get("auto_title") or "Untitled Session")
        return SessionPeer(
            address=address,
            generation_id=version[0],
            id=self.reference(address, version[0]),
            title=title if context.programmatic else title[:200],
            working_project_id=binding.project_id,
            last_active_at=str(summary["last_active_at"]),
        )

    async def list(
        self,
        context: ToolContext,
        *,
        cursor: str | None = None,
        limit: int = 15,
        project: str | None = None,
        full_text_bytes: int | None = None,
    ) -> JsonObject:
        await self.sessions.run_async(self._check_caller, context)
        state = self._list_cursor(cursor, project)
        # Activity owns the complete non-idle set, so old but still working
        # Sessions precede recent idle Sessions even beyond the first DB page.
        active = sorted({address for address, _ in self.activity.snapshot()}, key=_address_key)
        active.extend(
            sorted(
                {_run_address(run) for run in self.runs.active_runs()} - set(active),
                key=_address_key,
            )
        )
        active_set = set(active)
        items: builtins.list[JsonObject] = []

        async def collect(address: SessionAddress) -> None:
            nonlocal full_text_bytes
            row = await self._list_item(context, address, project, full_text_bytes)
            if row is not None:
                items.append(row)
                if full_text_bytes is not None:
                    full_text_bytes -= len(row.get("progress", "").encode("utf-8"))

        if state.get("phase") == "active":
            after = state.get("after")
            for address in sorted(active, key=_address_key):
                if after is not None and _address_key(address) <= tuple(after):
                    continue
                state["after"] = list(_address_key(address))
                await collect(address)
                if len(items) == limit:
                    return self._listed(items, project, state)
            state = {"project": project, "phase": "idle"}
        grouping = SessionProjectGrouping((project,), _BUILTINS) if project else None
        scanned = 0
        while len(items) < limit and scanned < _MAX_SCAN:
            raw_cursor = state.get("after")
            db_cursor = (
                SessionListCursor((raw_cursor[0], SessionAddress(*raw_cursor[1:])))
                if raw_cursor
                else None
            )
            page_limit = min(50, _MAX_SCAN - scanned)
            if grouping is not None:
                page = await self.sessions.run_async(
                    self.sessions.list_project_page,
                    grouping,
                    project,
                    limit=page_limit,
                    cursor=db_cursor,
                    filters=_FILTERS,
                )
            else:
                page = await self.sessions.run_async(
                    self.sessions.list_summaries_page,
                    None,
                    limit=page_limit,
                    cursor=db_cursor,
                    filters=_FILTERS,
                )
            if not page.sessions:
                return self._listed(items, project, None)
            for index, summary in enumerate(page.sessions):
                scanned += 1
                address = SessionAddress(summary["project_id"], summary["agent_id"], summary["id"])
                state["after"] = [
                    summary["last_active_at"],
                    address.project_id,
                    address.agent_id,
                    address.session_id,
                ]
                if address not in active_set:
                    await collect(address)
                if len(items) == limit:
                    more = index + 1 < len(page.sessions) or page.next_cursor is not None
                    return self._listed(items, project, state if more else None)
            if page.next_cursor is None:
                return self._listed(items, project, None)
        return self._listed(items, project, state)

    async def _list_item(
        self,
        context: ToolContext,
        address: SessionAddress,
        project: str | None,
        full_text_bytes: int | None,
    ) -> JsonObject | None:
        try:
            peer = await self.sessions.run_async(self._peer, context, address, None, False)
            if project and peer.working_project_id != project:
                return None
            page = await self._page(
                peer,
                limit=1,
                max_text_chars=300,
                include_peer_messages=False,
                include_latest_user=False,
                full_text_bytes=full_text_bytes,
            )
            result = self._identity(peer)
            result["last_active_at"] = peer.last_active_at
            if page.latest_completion_status is not None:
                result["last_run_status"] = page.latest_completion_status
            result["cursor"] = self._cursor(peer, page)
            if page.messages:
                result["progress"] = page.messages[-1].text
                result["progress_role"] = page.messages[-1].role
                if page.messages[-1].truncated:
                    result["progress_truncated"] = True
            return result
        except SessionPeerError, SessionNotFoundError:
            return None

    def _listed(
        self, items: builtins.list[JsonObject], project: str | None, state: JsonObject | None
    ) -> JsonObject:
        result: JsonObject = {"items": items}
        if state is not None:
            result["next_cursor"] = _encode("sessions", state)
        if not items:
            scope = f" in Project {project}" if project else ""
            if state is not None:
                result["content"] = (
                    f"No other reachable Sessions{scope} were found on this page. "
                    "Pass next_cursor to continue."
                )
            elif project:
                result["content"] = (
                    f"No other reachable Sessions in Project {project} were found. "
                    "Omit project to list all reachable Sessions and see their project values."
                )
            else:
                result["content"] = "No other reachable Sessions were found."
        return result

    def _list_cursor(self, cursor: str | None, project: str | None) -> JsonObject:
        if cursor is None:
            return {"project": project, "phase": "active"}
        value = _decode(cursor, "sessions")
        if (
            not isinstance(value, dict)
            or value.get("project") != project
            or value.get("phase") not in ("active", "idle")
        ):
            raise _bad_cursor("sessions")
        after = value.get("after")
        phase = value["phase"]
        size = 3 if phase == "active" else 4
        if after is not None and (
            not isinstance(after, list)
            or len(after) != size
            or not all(
                isinstance(part, str) or phase == "idle" and index == 1 and part is None
                for index, part in enumerate(after)
            )
        ):
            raise _bad_cursor("sessions")
        return value

    async def read(
        self,
        context: ToolContext,
        id: str,
        *,
        cursor: str | None = None,
        limit: int = 8,
        full_text_bytes: int | None = None,
    ) -> JsonObject:
        peer = await self.resolve(context, id)
        before = None
        if cursor is not None:
            continuation = _decode(cursor, "older")
            if (
                not isinstance(continuation, dict)
                or continuation.get("id") != id
                or not _integer(continuation.get("before"))
            ):
                raise _bad_cursor("older")
            before = continuation["before"]
        peer = await self.sessions.run_async(
            self._peer, context, peer.address, peer.generation_id, False
        )
        page = await self._page(
            peer, limit=limit, before_sequence=before, full_text_bytes=full_text_bytes
        )
        result = self._read_result(peer, page)
        if page.has_more and page.messages:
            result["next_cursor"] = _encode(
                "older", {"id": id, "before": page.messages[0].sequence}
            )
        return result

    def _identity(self, peer: SessionPeer) -> JsonObject:
        state = self.activity.state(peer.address).state
        if (
            self.runs.active_run(
                agent_id=peer.address.agent_id,
                session_id=peer.address.session_id,
                project_id=peer.address.project_id,
            )
            is not None
        ):
            state = "working"
        identity: JsonObject = {
            "id": peer.id,
            "agent_id": peer.address.agent_id,
            "title": peer.title,
            "activity": state,
        }
        if peer.working_project_id:
            identity["project"] = peer.working_project_id
        return identity

    async def _page(self, peer: SessionPeer, **kwargs: Any) -> SessionConversationPage:
        try:
            return await self.sessions.run_async(
                self.sessions.conversation_page,
                peer.address,
                expected_generation_id=peer.generation_id,
                **kwargs,
            )
        except SessionNotFoundError as error:
            raise _unavailable() from error

    def _cursor(self, peer: SessionPeer, page: SessionConversationPage) -> str:
        return _encode(
            "follow",
            {
                "id": peer.id,
                "next": page.next_sequence,
                "response": page.latest_response_sequence,
                "completion": page.latest_completion_sequence,
            },
        )

    def _read_result(self, peer: SessionPeer, page: SessionConversationPage) -> JsonObject:
        result = self._identity(peer)
        result["cursor"] = self._cursor(peer, page)
        if page.latest_user is not None:
            result["task"] = _message_data(page.latest_user)
        result["messages"] = [_message_data(message) for message in page.messages]
        if page.latest_completion_status is not None:
            result["last_run_status"] = page.latest_completion_status
        return result

    async def wait(
        self,
        context: ToolContext,
        id: str,
        *,
        cursor: str | None = None,
        timeout: int = 60,
        full_text_bytes: int | None = None,
    ) -> JsonObject:
        peer = await self.resolve(context, id)
        caller = _caller(context)
        changed = asyncio.Event()
        caller_input = asyncio.Event()
        cancelled = False
        subscriptions: builtins.list[Callable[[], None]] = []
        watchers: dict[str, asyncio.Task[None]] = {}

        def cancel() -> None:
            nonlocal cancelled
            cancelled = True
            changed.set()

        def input_queued(address: SessionAddress) -> None:
            if address == caller:
                caller_input.set()
                changed.set()

        async def observe(run: Run, after_sequence: int) -> None:
            async with aclosing(run.subscribe(after_sequence=after_sequence)) as events:
                async for event in events:
                    # The Assistant preview can arrive before the canonical
                    # append. Usage follows that append in every Model step.
                    if event.type in {MODEL_STEP_USAGE_EVENT, USER_MESSAGE_EVENT}:
                        changed.set()

        def started(run: Run) -> None:
            if _run_address(run) == peer.address and run.id not in watchers:
                watchers[run.id] = asyncio.create_task(observe(run, run.last_sequence))

        def finished(run: Run) -> None:
            if _run_address(run) == peer.address:
                changed.set()

        subscriptions.append(self.runs.add_run_started_callback(started))
        subscriptions.append(self.runs.add_run_finished_callback(finished))
        subscriptions.append(self.runs.add_input_queued_callback(input_queued))
        subscriptions.append(
            self.activity.add_changed_callback(
                lambda address, _state, _finished: (
                    changed.set() if address == peer.address else None
                )
            )
        )
        context.on_cancel(cancel)
        for run in self.runs.active_runs():
            started(run)
        try:
            initial = await self._page(peer, limit=1)
            baseline = self._follow_cursor(cursor, peer, initial)
            deadline = asyncio.get_running_loop().time() + timeout
            while True:
                changed.clear()
                if cancelled or context.is_cancelled() or context.was_cancelled_by_user():
                    raise asyncio.CancelledError
                if caller_input.is_set() or self.runs.list_queued(
                    caller.agent_id, caller.session_id, project_id=caller.project_id
                ):
                    return {
                        "status": "input_received",
                        "cursor": _encode("follow", baseline),
                        "content": (
                            "Input is waiting for your Session. "
                            "If you need that input before continuing, end this turn."
                        ),
                    }
                # Reauthorization and generation checks also cover archive/move
                # while a wait was suspended.
                peer = await self.resolve(context, id)
                page = await self._page(
                    peer,
                    limit=20,
                    after_sequence=baseline["next"],
                    include_peer_messages=False,
                    include_latest_user=False,
                    full_text_bytes=full_text_bytes,
                )
                if page.cursor_floor_sequence > baseline["next"]:
                    raise SessionPeerError(
                        "history_changed",
                        "The Session history changed. "
                        "Read the Session again and use its new cursor.",
                    )
                if (page.latest_response_sequence, page.latest_completion_sequence) != (
                    baseline["response"],
                    baseline["completion"],
                ):
                    result = self._identity(peer)
                    result["status"] = "changed"
                    result["cursor"] = self._cursor(peer, page)
                    result["messages"] = [_message_data(message) for message in page.messages]
                    completion = page.latest_completion_sequence
                    if page.has_more:
                        next_sequence = page.messages[-1].sequence + 1
                        if completion is not None and completion >= next_sequence:
                            completion = baseline["completion"]
                        result["cursor"] = _encode(
                            "follow",
                            {
                                "id": peer.id,
                                "next": next_sequence,
                                "response": page.messages[-1].sequence,
                                "completion": completion,
                            },
                        )
                        result["has_more"] = True
                        result["content"] = (
                            "More new messages are available. "
                            "Use wait with this cursor to continue."
                        )
                    if completion != baseline["completion"]:
                        result["run_status"] = page.latest_completion_status
                    return result
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return {
                        "status": "unchanged",
                        "cursor": self._cursor(peer, page),
                        "content": "No new message or completion arrived before the wait ended.",
                    }
                try:
                    await asyncio.wait_for(changed.wait(), timeout=remaining)
                except TimeoutError:
                    # Recheck the database once at the deadline so a committed
                    # result whose publication raced timeout is still returned.
                    continue
        finally:
            for remove in subscriptions:
                remove()
            for task in watchers.values():
                task.cancel()
            if watchers:
                await asyncio.gather(*watchers.values(), return_exceptions=True)

    def _follow_cursor(
        self, cursor: str | None, peer: SessionPeer, page: SessionConversationPage
    ) -> JsonObject:
        value = (
            _decode(cursor, "follow")
            if cursor is not None
            else _decode(self._cursor(peer, page), "follow")
        )
        if (
            not isinstance(value, dict)
            or value.get("id") != peer.id
            or not _integer(value.get("next"))
            or value["next"] > page.next_sequence
            or not {"response", "completion"}.issubset(value)
            or any(
                value[key] is not None and (not _integer(value[key]) or value[key] >= value["next"])
                for key in ("response", "completion")
            )
        ):
            raise _bad_cursor("follow")
        return value


def _caller(context: ToolContext) -> SessionAddress:
    return SessionAddress(context.project_id, context.agent_id, context.session_id)


def _run_address(run: Run) -> SessionAddress:
    return SessionAddress(run.project_id, run.agent_id, run.session_id)


def _address_key(address: SessionAddress) -> tuple[str, str, str]:
    return address.project_id or "", address.agent_id, address.session_id


def _message_data(message: SessionConversationMessage) -> JsonObject:
    result: JsonObject = {
        "role": message.role,
        "text": message.text,
        "timestamp": message.timestamp,
    }
    if message.sender_kind == "session":
        result["sender_kind"] = "session"
        result["source_session"] = message.sender_id
    if message.truncated:
        result["truncated"] = True
    return result


def _encode(prefix: str, value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return prefix + ":" + base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode(value: str, prefix: str) -> Any:
    if not isinstance(value, str) or len(value) > 8192 or not value.startswith(prefix + ":"):
        raise _bad_cursor(prefix) if prefix != "session" else _not_a_reference(value)
    encoded = value[len(prefix) + 1 :]
    try:
        return json.loads(
            base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        )
    except (ValueError, UnicodeError, binascii.Error) as error:
        raise (_bad_cursor(prefix) if prefix != "session" else _not_a_reference(value)) from error


def _integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _bad_cursor(prefix: str) -> SessionPeerError:
    guidance = {
        "sessions": "Use next_cursor from list, or omit cursor to start with the first page.",
        "older": "Use next_cursor from read for this Session, or omit cursor for recent messages.",
        "follow": "Use cursor from this Session's list entry, read, send or wait result.",
    }
    return SessionPeerError(
        "invalid_cursor",
        f"This cursor does not match this operation or Session. {guidance[prefix]}",
    )


def _not_a_reference(value: object) -> SessionPeerError:
    # Agents pass Session ids from other Tools, such as session_search; "no longer
    # reachable" would send them looking for the Session elsewhere.
    shown = value if isinstance(value, str) and len(value) <= 80 else f"{str(value)[:80]}..."
    return SessionPeerError(
        "invalid_session_reference",
        f'id "{shown}" is not a peer_session reference. Use list to get the Session\'s id, '
        "or pass the id from a received message.",
    )


def _excluded() -> SessionPeerError:
    return SessionPeerError(
        "session_unavailable",
        "This Session is not reachable with peer_session "
        "(Sub-Agent, scheduled-job and internal Sessions are excluded). "
        "Use list to find an available Session.",
    )


def _unavailable() -> SessionPeerError:
    return SessionPeerError(
        "session_unavailable",
        "This Session is no longer reachable. Use list to find an available Session.",
    )


def _caller_unavailable() -> SessionPeerError:
    return SessionPeerError(
        "session_unavailable",
        "This Session was archived or replaced, so peer_session cannot run from it.",
    )


def _caller_excluded() -> SessionPeerError:
    return SessionPeerError(
        "session_unavailable",
        "Your Session cannot send with peer_session because it is internal or hidden "
        "from Session discovery.",
    )

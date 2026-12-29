"""Conversation navigation, history snapshots and live stream reconciliation.

The controller owns the local view catalog, reading cache and connection workers.
The Textual application provides widgets, worker scheduling and notices.
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections import OrderedDict
from itertools import batched
from typing import TYPE_CHECKING, Any

from textual.screen import ModalScreen
from textual.widgets import TextArea
from textual.worker import Worker

from cli.formatting import ssh_location
from cli.tui import agent_secrets
from cli.tui._timers import call_after
from cli.tui.activity import SessionActivity, session_mark
from cli.tui.dialogs import Picker
from cli.tui.drafts import kept_draft, readdress_saved_inputs
from cli.tui.state import Conversation, JsonObject, TimelineGapError
from cli.tui.transport import ClientError

if TYPE_CHECKING:
    from cli.tui.app import ConversationApp

_sleep = asyncio.sleep
_ACCESS_REFUSALS = frozenset({"auth_required", "access_denied"})


def _identified_rows(value: object, key: str) -> list[JsonObject]:
    if not isinstance(value, list):
        return []
    return [
        row for row in value if isinstance(row, dict) and isinstance(row.get(key), str) and row[key]
    ]


def _default_projects(agents: list[JsonObject]) -> dict[str, str | None]:
    return {row["id"]: row["root_project_id"] for row in agents if "root_project_id" in row}


class ConversationController:
    """Reconcile server reads with the selected conversation without replaying writes."""

    def __init__(
        self,
        app: ConversationApp,
        *,
        agent: str | None,
        session: str | None,
        project: str | None,
        ssh_directory: dict[str, str] | None = None,
    ) -> None:
        self.app = app
        self.initial_agent = agent
        self.initial_session = session
        self.initial_project = project
        self.initial_ssh = ssh_directory
        self.views: dict[tuple[str, str | None, bool, str | None], Conversation] = {}
        self.backstack: list[Conversation] = []
        self.roster: list[tuple[str, str]] = []
        self.agents: list[JsonObject] = []
        self.projects: list[JsonObject] = []
        self.stream: Worker[Any] | None = None
        self.stream_path: str | None = None
        self.connected = False
        self.loading_views: set[int] = set()
        self._agents_complete = False
        self.roster_loaded = False
        self.retry_bootstrap = False
        self._roster_revision = 0
        self.history_cache: OrderedDict[int, Conversation] = OrderedDict()
        self.older_loading: set[int] = set()
        self.refresh_pending = False
        self.activity = SessionActivity()

    async def bootstrap(self) -> None:
        self.retry_bootstrap = False
        if self.initial_agent and self.initial_session:
            self.app._start(self.load_roster, group="roster")
        else:
            try:
                await self.load_roster()
            except ClientError, OSError:
                self.retry_bootstrap = True
                raise
        agent = self.initial_agent
        if agent is None:
            if self.initial_ssh is not None or self.initial_project is not None:
                available = [entry for entry in self.roster if "@" not in entry[1]]
                complete = self._agents_complete
            else:
                available = self.roster
                complete = self.roster_loaded
            if complete and len(available) == 1:
                agent = available[0][1]
            else:
                title = "Choose an Agent" if complete else "Choose an Agent · partial list"
                agent = await self.app.push_screen_wait(Picker(title, available))
        if agent:
            session = self.initial_session
            if session is None and self.initial_project is None and self.initial_ssh is None:
                known = next((row for row in self.agents if row["id"] == agent), {})
                current = known.get("current_session_id")
                session = current if isinstance(current, str) and current else None
            view = Conversation(
                agent,
                session=session,
                project=self.initial_project,
                ssh_directory=self.initial_ssh,
                project_selected=self.initial_project is not None,
            )
            await self.open(view)
        self.app.query_one("#composer", TextArea).focus()

    async def _optional_read(
        self, label: str, method: str, params: JsonObject | None = None
    ) -> JsonObject | None:
        try:
            return await self.app.client.rpc(method, params)
        except (ClientError, OSError) as exc:
            if isinstance(exc, ClientError) and exc.code in _ACCESS_REFUSALS:
                raise
            self.app._notice(f"{label} unavailable. {exc}", error=True)
            return None

    async def load_roster(self) -> None:
        while not self.roster_loaded:
            revision = self._roster_revision
            agents, projects = await asyncio.gather(
                self._optional_read("Agent list", "agent.list"),
                self._optional_read("Project list", "project.list", {"include_scan": True}),
            )
            if revision == self._roster_revision and not self.roster_loaded:
                if agents is None and projects is None:
                    raise ClientError("No Agent or Project list could be loaded.")
                self._replace_roster(agents or {}, projects or {})
                return

    def invalidate_roster(self) -> None:
        self._roster_revision += 1
        self._agents_complete = False
        self.roster_loaded = False

    def _replace_roster(self, agents: JsonObject, projects: JsonObject) -> None:
        previous_agents = self.agents
        agent_rows = agents.get("agents")
        self.agents = _identified_rows(agent_rows, "id")
        self._agents_complete = (
            isinstance(agent_rows, list)
            and len(self.agents) == len(agent_rows)
            and agents.get("complete", True) is True
        )
        self.projects = []
        self.roster = []
        for row in self.agents:
            placement = row.get("placement")
            if not row.get("builtin") and (
                placement is None
                or isinstance(placement, dict)
                and placement.get("kind", "chat") == "chat"
            ):
                self.roster.append((f"{row.get('name', row['id'])} · {row['id']}", row["id"]))
        project_rows = projects.get("projects")
        teams_complete = True
        for project in _identified_rows(project_rows, "project_id"):
            scan = project.get("scan")
            scan = scan if isinstance(scan, dict) else {}
            members = scan.get("team")
            team = _identified_rows(members, "agent_id")
            if not isinstance(members, list) or len(members) != len(team):
                teams_complete = False
            self.projects.append({**project, "scan": {**scan, "team": team}})
            for member in team:
                if member.get("available", True):
                    address = f"{member['agent_id']}@{project['project_id']}"
                    self.roster.append(
                        (f"{member.get('display_name', member['agent_id'])} · {address}", address)
                    )
        self.roster_loaded = (
            self._agents_complete
            and isinstance(project_rows, list)
            and len(self.projects) == len(project_rows)
            and projects.get("incomplete", False) is False
            and teams_complete
        )
        # A resource event can reload file suggestions against the previous
        # default Project before this roster read completes.
        if _default_projects(previous_agents) != _default_projects(self.agents):
            self.app.suggestions.invalidate()
        self.app._header()

    def save_view(self) -> None:
        if self.app.conversation is not None:
            self.app.conversation.draft = kept_draft(self.app.query_one("#composer", TextArea).text)
            if self.app.transcript.view is self.app.conversation:
                self.app.transcript.remember_position()
            self.cache_history(self.app.conversation)
            self.app.submissions.changed(self.app.conversation)

    async def open(self, view: Conversation, *, remember: bool = True) -> None:
        self.save_view()
        if remember and self.app.conversation is not None and self.app.conversation.key != view.key:
            self.backstack.append(self.app.conversation)
            self.backstack = self.backstack[-100:]
        if self.stream:
            self.stream.cancel()
        self.stream, self.stream_path = None, None
        if known := self.views.get(view.key):
            view = known
        else:
            self.replace_view(view)
        self.cache_history(view)
        async with self.app._render_lock:
            self.app.conversation = view
            self.app.queue_items = []
            await self.app.transcript.clear()
        self.app.submissions.changed(view)
        self.app.query_one("#composer", TextArea).load_text(view.draft)
        self.app._header()
        if view.session or (view.uncertain and view.pending_session_id):
            self.loading_views.add(id(view))
            try:
                if view.items:
                    await self.app._render()
                else:
                    self.app.transcript.placeholder("Loading conversation…")
                self.app._header()
                await self.refresh(view)
                if self.app.conversation is view:
                    await self.app._render()
            finally:
                self.loading_views.discard(id(view))
                self.app._header()
        else:
            self.app.transcript.placeholder(
                "New conversation. The Session is created when you send its first message."
            )
        self.app.query_one("#composer", TextArea).focus()

    def cache_history(self, view: Conversation) -> None:
        """Bound reconstructible Session content; drafts and navigation stay local."""
        # At each batch boundary, "][" costs the same two bytes as the JSON separator ", ".
        encoder = json.JSONEncoder(ensure_ascii=False)
        view.cache_bytes = sum(
            len(encoder.encode(batch).encode("utf-8"))
            for batch in batched(view.items, 8, strict=False)
        ) or len(b"[]")
        self.history_cache[id(view)] = view
        self.history_cache.move_to_end(id(view))
        retained = sum(entry.cache_bytes for entry in self.history_cache.values())
        for identifier, entry in list(self.history_cache.items()):
            if len(self.history_cache) <= 8 and retained <= 16 * 1024 * 1024:
                break
            if entry is self.app.conversation or entry is view:
                continue
            retained -= entry.cache_bytes
            entry.refresh_revision += 1
            entry.release_history()
            del self.history_cache[identifier]

    async def read_timeline(self, view: Conversation, revision: int) -> Conversation | None:
        """Drain a read snapshot without publishing a partial or stale catch-up."""
        key = view.key
        candidate = copy.copy(view)
        candidate.facts = dict(view.facts)
        after = view.facts.get("next_after")
        while True:
            params = {**view.params(), "limit": 100, "child_limit": 60}
            if after:
                params["after"] = after
                # A Session, Agent or global Policy change need not append a Message.
                params["refresh_compaction_policy"] = True
            try:
                response = await self.app.client.rpc("chat.timeline", params)
            except ClientError as exc:
                if (
                    not after
                    or exc.code != "invalid_request"
                    or "refresh_compaction_policy" not in str(exc)
                ):
                    raise
                # Older servers reject the optional field. Keep incremental History usable.
                del params["refresh_compaction_policy"]
                response = await self.app.client.rpc("chat.timeline", params)
            if view.refresh_revision != revision or view.key != key or not view.available:
                return None
            candidate.page(response)
            if not response.get("has_newer"):
                return candidate
            next_after = response.get("next_after")
            if not next_after or next_after == after:
                raise ClientError("History catch-up did not advance. Reconnect to try again.")
            after = next_after

    def replace_view(self, view: Conversation) -> None:
        """Index one view per address without discarding another draft at that key."""
        previous = self.views.get(view.key)
        if previous is not None and previous is not view:
            if previous is self.app.conversation:
                self.save_view()
            self.app.submissions.keep_displaced(previous)
        self.app.submissions.recovered_drafts.pop(view.draft_id, None)
        self.views[view.key] = view

    def move_view(self, view: Conversation, agent: str, session: str) -> None:
        view.available = True
        self._readdress(view, agent, session)

    def _readdress(self, view: Conversation, agent: str, session: str | None) -> None:
        indexed = self.views.get(view.key) is view
        if indexed:
            del self.views[view.key]
        view.refresh_revision += 1
        if view.session != session:
            view.generation_id = None
        view.agent, view.session = agent, session
        if indexed:
            # A background response must leave the visible composer attached.
            if (
                self.app.conversation is not None
                and self.views.get(view.key) is self.app.conversation
            ):
                self.app.submissions.keep_displaced(view)
            else:
                self.replace_view(view)
        self.app.submissions.changed(view)

    def _accept_generation(self, view: Conversation, candidate: Conversation) -> bool:
        """Keep a draft bound to the Session first read at this address."""
        generation = candidate.facts.get("history_generation")
        if not isinstance(generation, str) or not generation:
            return True
        if view.generation_id is None:
            view.generation_id = generation
            self.app.submissions.changed(view)
            return True
        if view.generation_id == generation:
            return True
        view.refresh_revision += 1
        view.available = False
        view.facts.pop("active_run", None)
        if self.app.conversation is view:
            self.app.queue_items = []
            self.app._notice(
                "This conversation is no longer available. Choose a live Session first."
            )
        return False

    async def refresh(self, view: Conversation) -> None:
        if not view.available:
            return
        if not view.session and not await self.app.submissions.recover(view):
            return
        view.refresh_revision += 1
        revision = view.refresh_revision
        key = view.key
        captured_sequence, captured_run = view.sequence, view.stream_run
        candidate, summary, queue = await asyncio.gather(
            self.read_timeline(view, revision),
            self._optional_read("Session details", "session.get", view.params()),
            self._optional_read("Queue", "chat.queue_list", view.params()),
        )
        if candidate is None or revision != view.refresh_revision or key != view.key:
            return
        if not self._accept_generation(view, candidate):
            if self.app.conversation is view and self.stream:
                self.stream.cancel()
                self.stream, self.stream_path = None, None
            return
        response = candidate.facts
        response_sequence = candidate.sequence
        response_run = candidate.stream_run
        if (
            response_run == view.stream_run
            and isinstance(response_sequence, int)
            and response_sequence < view.sequence
        ):
            self.schedule_refresh()
            return
        if (
            response_run is None
            and captured_run == view.stream_run
            and captured_sequence != view.sequence
        ):
            self.schedule_refresh()
            return
        view.items, view.facts = candidate.items, candidate.facts
        self.cache_history(view)
        view.sequence, view.stream_run = candidate.sequence, candidate.stream_run
        view.next_before = candidate.next_before
        session = summary.get("session") if summary is not None else None
        if isinstance(session, dict):
            title = session.get("title") or session.get("auto_title")
            view.title = title if isinstance(title, str) else ""
            project = session.get("working_project_id")
            view.project = project if isinstance(project, str) else None
            ssh = session.get("ssh_directory")
            view.ssh_directory = ssh if isinstance(ssh, dict) else None
            overrides = session.get("agent_overrides")
            view.overrides = overrides if isinstance(overrides, dict) else {}
            parent = session.get("subagent_parent")
            if isinstance(parent, dict) and parent:
                view.parent = parent
            unread = session.get("local_unread_count")
            view.local_unread_count = unread if isinstance(unread, int) and unread > 0 else 0
            view.completion_read_failed = None
        self.app.submissions.changed(view)
        if self.app.conversation is not view:
            return
        if queue is not None:
            self.app.queue_items = _identified_rows(queue.get("items"), "id")
        self.app.render_dirty = True
        active = response.get("active_run") or {}
        path = active.get("timeline_url")
        if path != self.stream_path or (
            path and self.stream is not None and self.stream.is_finished
        ):
            if self.stream:
                self.stream.cancel()
            self.stream_path = path
            self.stream = (
                self.app._start(lambda: self.follow(view, path), group="timeline", exclusive=True)
                if path
                else None
            )
        self.app._header()

    async def follow(self, view: Conversation, path: str) -> None:
        delay = 0.5
        while self.app.conversation is view:
            retry_after = 0.0
            try:
                async for event in self.app.client.timeline(path):
                    if self.app.conversation is not view:
                        return
                    if view.event(event):
                        self.app.render_dirty = True
                    payload = event.get("payload", event)
                    if payload.get("terminal"):
                        self.stream_path = None
                        self.schedule_refresh()
                        return
                    delay = 0.5
            except ClientError as exc:
                self.app._notice(str(exc))
                if exc.code in _ACCESS_REFUSALS:
                    return
                retry_after = exc.retry_after or 0.0
            except TimelineGapError:
                continue
            # Read the authoritative state before opening another stream. Never resubmit.
            await _sleep(max(delay, retry_after))
            delay = min(10, delay * 2)
            try:
                view.refresh_revision += 1
                revision = view.refresh_revision
                captured_sequence, captured_run = view.sequence, view.stream_run
                candidate = await self.read_timeline(view, revision)
            except ClientError as exc:
                if exc.code in _ACCESS_REFUSALS:
                    self.app._notice(str(exc))
                    return
                if exc.retry_after is not None:
                    await _sleep(exc.retry_after)
                continue
            if self.app.conversation is not view:
                return
            if candidate is None or revision != view.refresh_revision:
                continue
            if not self._accept_generation(view, candidate):
                self.stream_path = None
                return
            if (candidate.stream_run == view.stream_run and candidate.sequence < view.sequence) or (
                candidate.stream_run is None
                and captured_run == view.stream_run
                and captured_sequence != view.sequence
            ):
                continue
            view.refresh_revision += 1
            view.items, view.facts = candidate.items, candidate.facts
            view.stream_run, view.sequence = candidate.stream_run, candidate.sequence
            view.next_before = candidate.next_before
            self.app.render_dirty = True
            active = view.facts.get("active_run") or {}
            next_path = active.get("timeline_url")
            if not isinstance(next_path, str):
                self.stream_path = None
                return
            path = next_path
            self.stream_path = path

    async def events(self) -> None:
        delay = 0.5
        refused = False
        while True:
            retry_after = 0.0
            try:
                async for event in self.app.client.events():
                    self.connected = True
                    delay = 0.5
                    refused = False
                    kind = event.get("type", "")
                    if kind == "connection_ready":
                        self.activity.connection_ready(event)
                    elif kind == "session_activity_changed":
                        self.activity.changed(
                            event.get("payload") or {}, sequence=event.get("sequence")
                        )
                    if kind == "resource_changed":
                        resource = event.get("payload") or {}
                        if resource.get("kind") in {"agents", "projects"}:
                            self.invalidate_roster()
                        await self.resource_changed(resource)
                    if (
                        kind in {"connection_ready", "connected", "connection", "state", "snapshot"}
                        or "snapshot" in kind
                    ):
                        self.invalidate_roster()
                        self.app.suggestions.invalidate()
                        self.schedule_refresh()
                        self.app._start(
                            self.app._load_requests, group="requests-read", exclusive=True
                        )
                        self.load_secret_requests()
                    elif kind == "resource_changed":
                        resource = event.get("payload") or {}
                        if resource.get("kind") in {
                            "agents",
                            "projects",
                            "models",
                            "providers",
                            "commands",
                            "skills",
                        }:
                            self.app.suggestions.invalidate()
                        if resource.get("kind") in {"agents", "projects", "settings", "models"} or (
                            resource.get("kind") in {"sessions", "queue"}
                            and self.event_targets_view(resource.get("scope") or {})
                        ):
                            self.schedule_refresh()
                        if resource.get("kind") == "extensions":
                            self.app._start(
                                self.app._load_requests, group="requests-read", exclusive=True
                            )
                        if resource.get("kind") == "agent_secrets":
                            self.load_secret_requests()
                    elif kind in {
                        "run_started",
                        "run_completed",
                        "run_failed",
                        "run_cancelled",
                        "run_interrupted",
                        "queue_changed",
                        "subagent_status_changed",
                        "command_status_changed",
                    }:
                        if self.event_targets_view(event.get("payload") or event):
                            self.schedule_refresh()
                    self.app._header()
            except ClientError as exc:
                if exc.code in _ACCESS_REFUSALS:
                    if exc.code == "auth_required" and not refused:
                        # A restarted server wrote a new local access token; the
                        # next connection reads it. A second refusal is final.
                        refused = True
                        continue
                    self.connected = False
                    self.app._header()
                    self.app._notice(f"Event connection closed. {exc}", error=True)
                    return
                self.app._notice(f"Reconnecting to {self.app.client.url} · {exc}")
                retry_after = exc.retry_after or 0.0
            except OSError as exc:
                self.app._notice(f"Reconnecting to {self.app.client.url} · {exc}")
            except Exception:
                self.app._notice(f"Event connection lost. Reconnecting to {self.app.client.url}.")
            self.connected = False
            self.app._header()
            await _sleep(max(delay, retry_after))
            delay = min(10, delay * 2)

    def load_secret_requests(self) -> None:
        """Read the pending Secret requests again; the latest read wins."""
        self.app._start(
            lambda: agent_secrets.load_requests(self.app),
            group="secret-requests-read",
            exclusive=True,
        )

    def event_targets_view(self, payload: JsonObject) -> bool:
        view = self.app.conversation
        if view is None:
            return False
        agent = payload.get("agent_id")
        session = payload.get("session_id") or payload.get("source_session_id")
        if agent is None and session is None:
            return True
        if agent and payload.get("project_id"):
            agent = f"{agent}@{payload['project_id']}"
        return (agent is None or agent == view.agent) and (
            session is None or session == view.session
        )

    def schedule_refresh(self) -> None:
        if not self.refresh_pending:
            self.refresh_pending = True
            call_after(self.app, 0.2, self.refresh_scheduled)

    async def refresh_scheduled(self) -> None:
        self.refresh_pending = False
        if self.app.conversation is None and self.retry_bootstrap and self.connected:
            self.retry_bootstrap = False
            self.app._start(self.bootstrap, group="bootstrap", exclusive=True)
        elif self.app.conversation and (
            self.app.conversation.session
            or (self.app.conversation.uncertain and self.app.conversation.pending_session_id)
        ):
            view = self.app.conversation
            self.app._start(lambda: self.refresh(view), group="refresh", exclusive=True)
        elif self.app.conversation and not self.roster_loaded:
            # A draft inherits its Agent's latest Model until its first message.
            self.app._start(self.load_roster, group="roster", exclusive=True)

    async def resource_changed(self, payload: JsonObject) -> None:
        scope = payload.get("scope") or {}
        old, new = scope.get("old_agent_id"), scope.get("new_agent_id")
        if payload.get("kind") == "agents" and old and new:
            if readdress_saved_inputs(self.app.submissions.saved_drafts, old, new):
                self.app.submissions.changed(self.app.conversation)
            views = {
                id(view): view for view in [*self.app.submissions.draft_views(), *self.backstack]
            }
            if self.app.conversation:
                views[id(self.app.conversation)] = self.app.conversation
            for view in views.values():
                if view.agent == old:
                    self._readdress(view, new, view.session)
                if (
                    view.parent
                    and view.parent.get("agent_id") == old
                    and not view.parent.get("project_id")
                ):
                    view.parent = {**view.parent, "agent_id": new}
                    self.app.submissions.changed(view)
            self.app._header()
        if payload.get("kind") != "sessions":
            return
        agent = scope.get("agent_id")
        if scope.get("project_id"):
            agent = f"{agent}@{scope['project_id']}"
        deleted = scope.get("deleted_session_id")
        moved_to = scope.get("moved_to_agent_id")
        if agent and moved_to and scope.get("session_id"):
            if readdress_saved_inputs(
                self.app.submissions.saved_drafts,
                agent,
                moved_to,
                session=scope["session_id"],
            ):
                self.app.submissions.changed(self.app.conversation)
            for view in self.app.submissions.draft_views():
                if view.submission_address != (agent, scope["session_id"]):
                    continue
                if view.session is not None:
                    self.move_view(view, moved_to, view.session)
                elif view.uncertain:
                    # Keep the proposed Session pending until admission or recovery.
                    self._readdress(view, moved_to, None)
            self.app._header()
            return
        if not agent or not deleted:
            return
        for view in list(self.views.values()):
            if view.agent != agent or view.session != deleted:
                continue
            view.refresh_revision += 1
            view.available = False
            view.facts = {key: value for key, value in view.facts.items() if key != "active_run"}
            if view.draft or view.attachments:
                self.app.submissions.saved_drafts.append(self.app.submissions.snapshot(view))
            self.app.submissions.changed(view)
            if self.app.conversation is view:
                await self.open(Conversation(agent, session=scope.get("next_session_id")))
                self.app._notice(
                    "Conversation archived. Its unsent input is retained in input history."
                )

    def completion_if_visible(self) -> None:
        view = self.app.conversation
        if view is None or (completed := self._visible_completion(view)) is None:
            return
        if completed in {
            view.completion_read,
            view.completion_read_pending,
            view.completion_read_failed,
        }:
            return
        view.completion_read_pending = completed
        self.app._start(lambda: self.mark_completion_read(view, completed), group="read-receipt")

    def _visible_completion(self, view: Conversation) -> str | None:
        """The completed Run at the focused, current rendered tail."""
        frame = getattr(self.app, "_rendered_frame", None)
        timeline = getattr(self.app, "transcript", None)
        if (
            self.app.conversation is not view
            or not view.available
            or not view.session
            or not view.local_unread_count
            or not self.app.screen_stack
            or isinstance(self.app.screen, ModalScreen)
            or not self.app.app_focus
            or timeline is None
            or not timeline.is_vertical_scroll_end
            or frame is None
            or frame[0] is not view
            or frame[1] is not view.items
        ):
            return None
        completed_row = next(
            (
                row
                for row in reversed(view.items)
                if row.get("type") == "assistant_run"
                and row.get("status") in {"completed", "failed", "cancelled", "interrupted"}
            ),
            None,
        )
        if view.facts.get("has_newer") or completed_row is None or timeline.view is not view:
            return None
        completed = completed_row.get("runId", completed_row.get("run_id"))
        children = completed_row.get("items") or []
        if children and not timeline.displays(str(children[-1]["id"])):
            return None
        return completed if isinstance(completed, str) and completed else None

    async def mark_completion_read(self, view: Conversation, run_id: str) -> None:
        key = view.key
        try:
            if self._visible_completion(view) != run_id:
                return
            await self.app.client.rpc("session.mark_read", {**view.params(), "through": run_id})
            if view.key == key:
                view.completion_read = run_id
        except ClientError:
            view.completion_read_failed = run_id
            raise
        finally:
            if view.completion_read_pending == run_id:
                view.completion_read_pending = None

    async def select_session(self) -> None:
        origin = self.app.conversation
        await self.load_roster()
        if self.app.conversation is not origin:
            return
        addresses = [address for _, address in self.roster]
        if not addresses:
            self.app._notice("No Agents are configured. Create one with vbot agent create.")
            return
        project_locations = {
            row["project_id"]: ssh_location(row.get("ssh_directory")) for row in self.projects
        }
        batches = [addresses[index : index + 100] for index in range(0, len(addresses), 100)]
        cursors: list[Any] = [None] * len(batches)
        first_page = True
        collected: list[tuple[str, Any]] = []
        while True:
            for index, addresses_batch in enumerate(batches):
                if not first_page and not cursors[index]:
                    continue
                params: JsonObject = {"agent_ids": addresses_batch, "limit": 100}
                if cursors[index]:
                    params["cursor"] = cursors[index]
                response = await self.app.client.rpc("session.list", params)
                if self.app.conversation is not origin:
                    return
                for row in response.get("sessions", []):
                    title = (
                        row.get("title")
                        or row.get("auto_title")
                        or f"Untitled · {str(row['id'])[:8]}"
                    )
                    label = f"{session_mark(row)}{title} · {row['agent_address']}"
                    project = row.get("working_project_id")
                    if project:
                        label += f" · {project}"
                    ssh = ssh_location(row.get("ssh_directory"))
                    if not ssh:
                        project_id = project or row["agent_address"].partition("@")[2]
                        ssh = project_locations.get(project_id, "")
                    if ssh:
                        label += f" · {ssh}"
                    collected.append((label, row))
                cursors[index] = response.get("next_cursor")
            first_page = False
            collected.sort(key=lambda entry: entry[1].get("last_active_at", ""), reverse=True)
            choices = collected + ([("Load older Sessions…", "older")] if any(cursors) else [])
            row = await self.app.push_screen_wait(
                Picker("Sessions · search title, Agent or Project", choices)
            )
            if self.app.conversation is not origin:
                return
            if row == "older":
                continue
            if isinstance(row, dict):
                view = Conversation(
                    row["agent_address"], session=row["id"], parent=row.get("subagent_parent")
                )
                known = self.views.get(view.key)
                if known is not None and not known.available:
                    self.replace_view(view)
                await self.open(view)
            return

    async def new(self) -> None:
        origin = self.app.conversation
        await self.load_roster()
        if self.app.conversation is not origin:
            return
        agent = await self.app.push_screen_wait(
            Picker("New conversation · choose Agent", self.roster)
        )
        if not agent or self.app.conversation is not origin:
            return
        project: str | None = None
        selected = False
        if "@" not in agent:
            choices: list[tuple[str, Any]] = [
                ("Agent's default Project", (False, None)),
                ("Agent's Workspace", (True, None)),
            ]
            choices.extend(
                (
                    f"{row['display_name']} · {row['project_id']} · "
                    f"{ssh_location(row.get('ssh_directory')) or row['cwd']}",
                    (True, row["project_id"]),
                )
                for row in self.projects
            )
            choice = await self.app.push_screen_wait(Picker("Working Project", choices))
            if choice is None or self.app.conversation is not origin:
                return
            selected, project = choice
        # A blank composer can still own a pending first send.
        candidate = Conversation(agent, project=project, project_selected=selected)
        existing = self.views.get(candidate.key)
        pending = existing is not None and (
            existing.uncertain or id(existing) in self.app.submissions.pending
        )
        if existing and (
            existing.draft or existing.attachments or existing.has_draft_settings or pending
        ):
            await self.open(existing)
            if not pending:
                self.app._notice("Resumed this Agent's unsent draft.")
        else:
            self.views.pop(candidate.key, None)
            await self.open(candidate)

    async def load_run_history(self, view: Conversation, gap: JsonObject) -> None:
        if view is None or id(view) in self.older_loading:
            # Busy with another page: the gap asks again when it next shows.
            self.app.transcript.history_failed(gap)
            return
        key, revision = view.key, view.refresh_revision
        self.older_loading.add(id(view))
        try:
            page = await self.app.client.rpc(
                "chat.timeline_children",
                {
                    **view.params(),
                    "run_id": gap["run_id"],
                    "before": gap["before"],
                    "limit": 100,
                    "history_generation": view.facts.get("history_generation"),
                },
            )
            if (
                self.app.conversation is view
                and view.key == key
                and view.refresh_revision == revision
                and view.child_page(page)
            ):
                await self.app._render()
            else:
                self.app.transcript.history_failed(gap)
        except ClientError as exc:
            if self.app.conversation is view:
                self.app.transcript.history_failed(gap)
            self.app._notice(str(exc), error=True)
        finally:
            self.older_loading.discard(id(view))

    async def load_tool_call(self, view: Conversation, item: JsonObject) -> None:
        """Read the whole call of an expanded Tool row that only previews it."""
        request = view.tool_call_request(item)
        if request is None:
            return
        key = view.key
        try:
            response = await self.app.client.rpc("chat.tool_call", request)
        except ClientError as exc:
            self.app._notice(str(exc), error=True)
            return
        if (
            self.app.conversation is view
            and view.key == key
            and view.available
            and view.facts.get("history_generation") == request["history_generation"]
            and view.tool_call(item, response)
        ):
            await self.app._render()

    async def older(self) -> None:
        view = self.app.conversation
        if not view or not view.next_before:
            self.app._notice("All available history is loaded.")
            return
        if id(view) in self.older_loading:
            return
        key, revision = view.key, view.refresh_revision
        generation = view.facts.get("history_generation")
        self.older_loading.add(id(view))
        try:
            page = await self.app.client.rpc(
                "chat.timeline",
                {**view.params(), "limit": 100, "before": view.next_before, "child_limit": 60},
            )
        finally:
            self.older_loading.discard(id(view))
        if (
            self.app.conversation is not view
            or key != view.key
            or revision != view.refresh_revision
        ):
            return
        if generation and page.get("history_generation", generation) != generation:
            self.schedule_refresh()
            return
        view.page(page, older=True)
        await self.app._render()

    async def previous(self) -> None:
        if self.backstack:
            target = self.backstack.pop()
            # Back and F11 select a particular draft, even when F2 now lists
            # another view at the same address.
            if recovered := self.app.submissions.recovered_drafts.get(target.draft_id):
                self.replace_view(recovered)
                target = recovered
            await self.open(target, remember=False)
        elif self.app.conversation and self.app.conversation.parent:
            parent = self.app.conversation.parent
            agent = parent["agent_id"]
            if parent.get("project_id"):
                agent += "@" + parent["project_id"]
            await self.open(Conversation(agent, session=parent["session_id"]), remember=False)

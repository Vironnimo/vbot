"""Composer submission and durable local draft recovery.

Pending sends, ordinary drafts and uncertain edit records keep their distinct
shapes. Checkpoints precede admission; recovery reads never replay a mutation.
"""

from __future__ import annotations

import asyncio
import copy
import uuid
from typing import TYPE_CHECKING
from urllib.parse import quote

from textual.widgets import TextArea

from cli.formatting import ssh_location
from cli.tui import agent_secrets
from cli.tui._timers import call_after
from cli.tui.dialogs import Picker, TextDialog
from cli.tui.drafts import (
    DraftStore,
    draft_record,
    kept_draft,
    restore_draft,
    saved_input_record,
    secret_command_argument,
)
from cli.tui.mentions import recheck_selection, resolve_mentions, retained_mentions
from cli.tui.rendering import pretty, terminal_label
from cli.tui.state import Conversation, JsonObject
from cli.tui.transport import ClientError
from core.utils.ids import new_id

if TYPE_CHECKING:
    from cli.tui.app import ConversationApp


class SubmissionController:
    """Own draft checkpoints, pending admission and explicit send reconciliation."""

    def __init__(
        self,
        app: ConversationApp,
        *,
        store: DraftStore | None,
        restored: dict[str, JsonObject] | None,
    ) -> None:
        self.app = app
        self.pending: set[int] = set()
        self.history: list[str] = []
        self.saved_drafts: list[JsonObject] = []
        self.draft_store = store
        self._draft_lock = asyncio.Lock()
        self._draft_save_scheduled = False
        self.recovered_drafts: dict[str, Conversation] = {}
        for identifier, record in (restored or {}).items():
            if recovery := record.get("edit_recovery"):
                self.saved_drafts.append(
                    {
                        **{
                            key: copy.deepcopy(record[key])
                            for key in (
                                "agent",
                                "session",
                                "project",
                                "project_selected",
                                "attachments",
                                "mentions",
                            )
                        },
                        **(
                            {"ssh_directory": copy.deepcopy(record["ssh_directory"])}
                            if record.get("ssh_directory")
                            else {}
                        ),
                        **recovery,
                        "text": record["draft"],
                        "draft_id": identifier,
                    }
                )
                continue
            view = restore_draft(identifier, record)
            if view.key in self.app.navigation.views:
                self.recovered_drafts[identifier] = view
            else:
                self.app.navigation.views[view.key] = view

    def draft_views(self) -> list[Conversation]:
        return [*self.app.navigation.views.values(), *self.recovered_drafts.values()]

    def keep_displaced(self, view: Conversation) -> None:
        """A pending send can still change this draft after another view takes its key."""
        if (
            id(view) in self.pending
            or view.uncertain
            or view.draft
            or view.attachments
            or view.has_draft_settings
        ):
            self.recovered_drafts[view.draft_id] = view
        else:
            self.recovered_drafts.pop(view.draft_id, None)

    def changed(self, view: Conversation | None) -> None:
        """Schedule a local draft checkpoint; neither this nor restore sends input."""
        if view is not None and self.recovered_drafts.get(view.draft_id) is view:
            self.keep_displaced(view)
        if self.draft_store is not None and not self._draft_save_scheduled:
            self._draft_save_scheduled = True
            call_after(self.app, 0.75, self.save_later)

    def save_later(self) -> None:
        self._draft_save_scheduled = False
        self.app._start(self.persist, group="draft-save")

    async def persist(self) -> None:
        if self.draft_store is None:
            return
        from core.utils.workers import finish_despite_cancel

        async with self._draft_lock:
            records = {saved["draft_id"]: saved_input_record(saved) for saved in self.saved_drafts}
            for view in self.draft_views():
                record = draft_record(view)
                if record is not None:
                    records[view.draft_id] = record
            remapped = await finish_despite_cancel(self.draft_store.save_async(records))
            for view in self.draft_views():
                view.draft_id = remapped.get(view.draft_id, view.draft_id)
            for saved in self.saved_drafts:
                saved["draft_id"] = remapped.get(saved["draft_id"], saved["draft_id"])
            self.recovered_drafts = {view.draft_id: view for view in self.recovered_drafts.values()}

    async def restore(self) -> None:
        self.app.navigation.save_view()
        choices: list[tuple[str, tuple[str, str]]] = []
        project_locations = {
            row["project_id"]: ssh_location(row.get("ssh_directory"))
            for row in self.app.navigation.projects
        }

        def label(record: JsonObject) -> str:
            parts = [record["agent"], record.get("session") or "New conversation"]
            project = record.get("project")
            if target := ssh_location(record.get("ssh_directory")):
                parts.append(target)
            elif project and (record.get("project_selected") or record.get("session")):
                parts.append(f"Project: {project}")
                if location := project_locations.get(project):
                    parts.append(location)
            elif not record.get("session") and "@" not in record["agent"]:
                parts.append("Workspace" if record.get("project_selected") else "Agent default")
            if record["attachments"]:
                parts.append(
                    ", ".join(terminal_label(item["filename"]) for item in record["attachments"])
                )
            if not record.get("session"):
                overrides = record["overrides"]
                if model := overrides.get("model"):
                    parts.append(f"Model {terminal_label(str(model))}")
                if effort := overrides.get("thinking_effort"):
                    parts.append(f"Effort {terminal_label(str(effort))}")
            if record["draft"]:
                parts.append(record["draft"][:100])
            return " · ".join(parts)

        for view in self.draft_views():
            if record := draft_record(view):
                choices.append((label(record), ("view", view.draft_id)))
        choices.extend(
            (label(saved_input_record(value)), ("saved", value["draft_id"]))
            for value in self.saved_drafts
            if value.get("operation") != "chat.edit"
        )
        if not choices:
            self.app._notice("No saved drafts on this server.")
            return
        selection = await self.app.push_screen_wait(
            Picker("Restore a local draft · nothing is sent", choices)
        )
        if selection is None:
            return
        kind, identifier = selection
        if kind == "view":
            selected_view = next(
                (value for value in self.draft_views() if value.draft_id == identifier),
                None,
            )
            if selected_view is None:
                return
            view = selected_view
        else:
            saved = next(
                (value for value in self.saved_drafts if value["draft_id"] == identifier), None
            )
            if saved is None:
                return
            view = restore_draft(identifier, saved_input_record(saved))
            self.saved_drafts.remove(saved)
        self.app.navigation.replace_view(view)
        await self.app.navigation.open(view)
        self.changed(view)

    async def recover(self, view: Conversation) -> bool:
        """Find a pre-addressed first admission through reads only, never by replay."""
        target = view.pending_session_id
        if view.session or not target or not view.uncertain or id(view) in self.pending:
            return False
        key = view.key
        params = {"agent_id": view.agent, "session_id": target}
        try:
            history = await self.app.client.rpc(
                "chat.timeline", {**params, "limit": 100, "child_limit": 60}
            )
        except ClientError as exc:
            if exc.code in {"session_not_found", "agent_not_found", "project_not_found"}:
                return False
            raise
        if view.key != key or view.pending_session_id != target or not view.uncertain:
            return False
        confirmed = bool(
            history.get("active_run")
            or history.get("runs")
            or history.get("messages")
            or history.get("items")
        )
        self.app.navigation.move_view(view, view.agent, target)
        view.pending_session_id = None
        if confirmed:
            self.accept(view, view.uncertain_submission or {})
        if self.app.conversation is view:
            async with self.app._render_lock:
                await self.app.transcript.clear()
        self.changed(view)
        self.app._notice(
            "Earlier message found in its Session; reconnected without resending."
            if confirmed
            else (
                "The proposed Session exists. "
                "Inspect the earlier Command's outcome before continuing."
            )
        )
        return True

    def accept(self, view: Conversation, original: JsonObject) -> None:
        view.uncertain = False
        view.uncertain_submission = None
        view.retry_submission = None
        same_selection = view.mentions == original.get(
            "mentions", []
        ) and view.mention_roots == original.get("mention_roots", {})
        if same_selection and view.draft == original.get("text"):
            view.draft = ""
        remaining_text = view.draft
        if self.app.conversation is view:
            composer = self.app.query_one("#composer", TextArea)
            if same_selection and composer.text == original.get("text"):
                # A programmatic submission can finish before TextArea's change
                # event reaches the saved view; the composer is authoritative.
                view.draft = ""
                composer.load_text("")
            remaining_text = composer.text
        submitted_ids = {item["attachment_id"] for item in original.get("attachments", [])}
        view.attachments = [
            item for item in view.attachments if item["attachment_id"] not in submitted_ids
        ]
        # A later draft may still deliberately refer to the same file.
        view.keep_mentions(retained_mentions(remaining_text, view.mentions))
        self.changed(view)

    def snapshot(self, view: Conversation) -> JsonObject:
        return {
            "text": view.draft,
            "attachments": copy.deepcopy(view.attachments),
            "mentions": list(view.mentions) if view.draft else [],
            "mention_roots": dict(view.mention_roots) if view.draft else {},
            "agent": view.agent,
            "session": view.session,
            "generation_id": view.generation_id,
            "project": view.project,
            "project_selected": view.project_selected,
            "overrides": copy.deepcopy(view.overrides) if view.has_draft_settings else {},
            **({"ssh_directory": view.ssh_directory} if view.ssh_directory else {}),
            "draft_id": str(uuid.uuid4()),
            "retry_submission": copy.deepcopy(view.retry_submission),
        }

    async def command_result(self, view: Conversation, result: JsonObject) -> None:
        data = result.get("data") or {}
        navigation = data.get("navigation") or {}
        if navigation.get("kind") == "open_extension_page":
            route = "/".join(
                quote(part, safe="") for part in str(navigation.get("route", "")).split("/") if part
            )
            page = f"extension:{navigation['extension']}:{navigation['page']}"
            await self.app.push_screen_wait(
                TextDialog(
                    "Open the Extension page in a browser",
                    f"{self.app.client.url}/#{page}" + (f"/{route}" if route else ""),
                    read_only=True,
                )
            )
        elif navigation.get("kind") == "new_session":
            await self.app.navigation.open(Conversation(navigation.get("agent_id", view.agent)))
        elif data.get("session_id") and (
            data["session_id"] != view.session or data.get("agent_id", view.agent) != view.agent
        ):
            if data["session_id"] == view.session:
                self.app.navigation.move_view(
                    view, data.get("agent_id", view.agent), data["session_id"]
                )
                self.app._header()
            else:
                await self.app.navigation.open(
                    Conversation(data.get("agent_id", view.agent), session=data["session_id"])
                )
        if result.get("reply"):
            await self.app.push_screen_wait(
                TextDialog("Command result", result["reply"], read_only=True)
            )

    async def send(self) -> None:
        view = self.app.conversation
        if view is None or id(view) in self.pending:
            return
        # Enter can precede TextArea.Changed after a paste. Capture the draft
        # before checking suggestions and before a checkpoint can yield to edits.
        text = self.app.query_one("#composer", TextArea).text
        draft = kept_draft(text)
        if draft != view.draft:
            view.draft = draft
            self.app.suggestions.state.dismissed = False
        if await self.app.suggestions.accept():
            return
        if not view.available and not view.uncertain:
            self.app._notice(
                "This conversation is no longer available. Choose a live Session first."
            )
            return
        secret_argument = secret_command_argument(text)
        if secret_argument == "" and view.available:
            # A bare `/secret` opens the masked form instead of sending.
            if await agent_secrets.give(self.app, view):
                composer = self.app._composer()
                if self.app.conversation is view and composer is not None and composer.text == text:
                    composer.load_text("")
            return
        if view.uncertain:
            if await self.app._guard(self.recover(view)):
                await self.app._guard(self.app.navigation.refresh(view))
                return
            original = view.uncertain_submission or {
                "text": text,
                "attachments": [],
                "mentions": [],
            }
            choices = [
                ("Return to conversation", "return"),
                ("Review the exact earlier submission", "review"),
                ("The earlier message was accepted", "accepted"),
                ("It was not accepted: restore the earlier draft", "restore"),
            ]
            original_request = original.get("request") or {}
            if original_request.get("input_id") and not str(
                original.get("text", "")
            ).lstrip().startswith("/"):
                choices.append(("Retry the exact earlier message without duplicating it", "retry"))
            if not view.session and str(original.get("text", "")).lstrip().startswith("/"):
                choices.append(("The Command completed without a Session", "sessionless"))
            choice = await self.app.push_screen_wait(
                Picker(
                    "Previous send has an unknown outcome. Inspect the Session and Queue first.",
                    choices,
                )
            )
            if self.app.conversation is not view:
                return
            if choice == "review":
                detail = pretty(original)
                new_session = original_request.get("new_session")
                if (
                    isinstance(new_session, dict)
                    and "@" not in original_request.get("agent_id", "")
                    and not new_session.get("ssh_directory")
                ):
                    # The summary omits nulls. In this request an explicit null
                    # selects the Workspace, distinct from inheriting the default.
                    if "working_project_id" not in new_session:
                        detail = f"Working Project: Agent default\n\n{detail}"
                    elif new_session["working_project_id"] is None:
                        detail = f"Working Project: Workspace (no Project)\n\n{detail}"
                await self.app.push_screen_wait(
                    TextDialog("Submission with unknown outcome", detail, read_only=True)
                )
                return
            if choice == "retry":
                await self._dispatch(view, copy.deepcopy(original), retry=True)
                return
            if choice in {"accepted", "sessionless"}:
                if choice == "accepted" and not view.session:
                    self.app._notice(
                        "The created Session is not confirmed yet. "
                        "Reconnect or select it before continuing."
                    )
                    return
                if choice == "sessionless":
                    view.pending_session_id = None
                self.accept(view, original)
                self.app._header()
                return
            if choice != "restore":
                return
            later_draft = self.snapshot(view)
            proposed = original_request.get("new_session")
            if view.session is None and isinstance(proposed, dict):
                prior_settings = proposed.get("agent_overrides", {})
                if isinstance(prior_settings, dict):
                    view.overrides = copy.deepcopy(prior_settings)
            if any(
                later_draft[key] for key in ("text", "attachments", "mentions", "overrides")
            ) and (
                (view.session is None and later_draft["overrides"] != view.overrides)
                or any(
                    later_draft[key] != original.get(key, {})
                    for key in ("text", "attachments", "mentions", "mention_roots")
                )
            ):
                self.saved_drafts.append(later_draft)
            view.draft = original["text"]
            view.attachments = original["attachments"]
            view.mentions = original["mentions"]
            view.mention_roots = dict(original.get("mention_roots", {}))
            view.uncertain = False
            view.uncertain_submission = None
            view.retry_submission = (
                copy.deepcopy(original) if original_request.get("input_id") else None
            )
            self.app.query_one("#composer", TextArea).load_text(view.draft)
            self.changed(view)
            self.app._notice("Earlier draft restored. Later draft is in input history (Alt+Up).")
            return
        if not text.strip() and not view.attachments:
            self.app._notice("Nothing to send yet · write a message, or attach a file with F8.")
            return
        if secret_argument is not None:
            await self.send_secret_command(view, text, secret_argument)
            return
        request = view.submission(text)
        if view.session is None:
            view.pending_session_id = view.pending_session_id or new_id("ses")
            request["new_session"]["session_id"] = view.pending_session_id
        selected = retained_mentions(text, view.mentions)
        roots = {path: view.mention_roots[path] for path in selected if path in view.mention_roots}
        submitted: JsonObject = {
            "text": text,
            "attachments": copy.deepcopy(view.attachments),
            "mentions": selected,
            "mention_roots": roots,
        }
        self.pending.add(id(view))
        self.changed(view)
        try:
            previous = view.retry_submission
            previous_request = (previous or {}).get("request") or {}
            implicit_project = view.uses_default_project
            previous_session = previous_request.get("new_session")
            if implicit_project and previous_session and previous_request.get("file_mentions"):
                # The file lookup pinned the displayed default for this request.
                # It is not a new draft choice. Compare the original addressing
                # and keep the exact prepared request for an unchanged retry.
                previous_session = previous_session.copy()
                previous_session.pop("working_project_id", None)
            retry = bool(
                previous
                and previous_session == request.get("new_session")
                and all(
                    previous.get(key, {}) == submitted[key]
                    for key in ("text", "attachments", "mentions", "mention_roots")
                )
                and all(
                    previous_request.get(key) == request.get(key)
                    for key in ("agent_id", "session_id", "reply_surface")
                )
            )
            if retry:
                submitted["request"] = copy.deepcopy(previous_request)
            else:
                if previous_request.get("new_session") is not None and view.session is None:
                    # Editing a recovered first message starts a different input;
                    # its proposed Session cannot belong to the earlier attempt.
                    view.pending_session_id = new_id("ses")
                    request["new_session"]["session_id"] = view.pending_session_id
                mention_params = self.app.file_params(view)
                request_agent = view.agent
                mention_paths, file_root = await resolve_mentions(
                    self.app.client,
                    mention_params,
                    text,
                    selected={path: roots.get(path) for path in selected},
                )
                if not view.available or view.agent != request_agent:
                    self.app._notice(
                        "The conversation changed while resolving files. Your draft is retained."
                    )
                    return
                if mention_paths:
                    request["file_mentions"] = mention_paths
                    if file_root:
                        request["expected_file_root"] = file_root
                    if implicit_project and "working_project_id" in mention_params:
                        request["new_session"]["working_project_id"] = mention_params[
                            "working_project_id"
                        ]
                if not text.lstrip().startswith("/"):
                    request["input_id"] = new_id("inp")
                submitted["request"] = copy.deepcopy(request)
            await self._dispatch(view, submitted, retry=retry)
        except ClientError as exc:
            if selected:
                # Reselection must see the current working tree, even without
                # a separate change event for the directory or its contents.
                self.app.suggestions.invalidate()
            self.app._notice(str(exc) + " Your draft is retained.", error=True)
            self.app.navigation.schedule_refresh()
        finally:
            self.pending.discard(id(view))

    async def _dispatch(
        self, view: Conversation, submitted: JsonObject, *, retry: bool = False
    ) -> None:
        """Checkpoint and send one immutable envelope, including an explicit retry."""
        text = submitted["text"]
        earlier_unknown = view.uncertain
        self.pending.add(id(view))
        try:
            # For an unknown outcome a receipt may already exist. The server
            # checks it before resolving files and enforces the saved root on
            # fresh admission. Older envelopes have only the local binding.
            if retry and not (earlier_unknown and submitted["request"].get("expected_file_root")):
                try:
                    await recheck_selection(self.app.client, submitted)
                except ClientError as error:
                    self.app.suggestions.invalidate()
                    suffix = (
                        " The earlier submission is still unconfirmed."
                        if earlier_unknown
                        else " Your draft is retained."
                    )
                    self.app._notice(str(error) + suffix, error=True)
                    return
            view.uncertain = True
            view.uncertain_submission = submitted
            view.retry_submission = None
            try:
                await self.persist()
            except (OSError, ValueError) as exc:
                if earlier_unknown:
                    self.app._notice(
                        f"Could not save the local draft. The retry was not sent. "
                        f"The earlier submission is still unconfirmed. {exc}",
                        error=True,
                    )
                    return
                view.uncertain = False
                view.uncertain_submission = None
                if retry:
                    view.retry_submission = submitted
                self.changed(view)
                self.app._notice(
                    f"Could not save the local draft. Your message was not sent. {exc}",
                    error=True,
                )
                return
            try:
                sent_to = view.submission_address
                result = await self.app.client.rpc("chat.stream", submitted["request"])
            except ClientError as exc:
                view.uncertain = earlier_unknown or exc.state == "unknown"
                view.uncertain_submission = submitted if view.uncertain else None
                file_conflict = exc.data.get("reason") in ("file_root_changed", "file_unavailable")
                if file_conflict:
                    self.app.suggestions.invalidate()
                if (
                    not view.uncertain
                    and (exc.state == "not_sent" or file_conflict)
                    and submitted["request"].get("input_id")
                ):
                    view.retry_submission = submitted
                self.changed(view)
                notice = str(exc) + " Your draft is retained."
                if earlier_unknown:
                    notice += " The earlier submission is still unconfirmed."
                self.app._notice(notice, error=True)
                self.app.navigation.schedule_refresh()
                return
        finally:
            self.pending.discard(id(view))
        if text and kept_draft(text):
            self.history.append(text)
            self.history = self.history[-100:]
        data = result.get("data") or {}
        if (
            result.get("command_handled")
            and data.get("command") == "model"
            and "model" in data
            and view.session is None
        ):
            # Follow the new Agent default unless a later F4 choice superseded
            # this command. A bare /model is a read and has no Model field.
            sent = submitted["request"]["new_session"].get("agent_overrides", {})
            if view.overrides.get("model") == sent.get("model"):
                view.overrides.pop("model", None)
            self.app.navigation.invalidate_roster()
            self.app.navigation.schedule_refresh()
        self.accept(view, submitted)
        await self._admitted(view, result, sent_to)

    async def send_secret_command(self, view: Conversation, text: str, argument: str) -> None:
        """Send `/secret NAME ... VALUE` alone and keep no copy of its text.

        No checkpoint precedes it, since one would carry the value to disk, and
        neither a draft nor the input history keeps it; the draft's attachments
        wait for the next message. A lost response stays unknown: sending the
        command again stores the same value once more.
        """
        # One space after the command name, which is how the server recognizes it.
        request = view.submission(f"/secret {argument}", attachments=False)
        self.pending.add(id(view))
        try:
            sent_to = view.submission_address
            result = await self.app.client.rpc("chat.stream", request)
        except ClientError as exc:
            self.app._notice(
                f"{exc} Nothing keeps a copy of the /secret command; send it again if "
                "nothing was stored.",
                error=True,
            )
            return
        finally:
            self.pending.discard(id(view))
        composer = self.app._composer()
        if self.app.conversation is view and composer is not None and composer.text == text:
            composer.load_text("")
        await self._admitted(view, result, sent_to)

    async def _admitted(
        self, view: Conversation, result: JsonObject, sent_to: tuple[str, str | None]
    ) -> None:
        """Follow an accepted submission: its new Session, Command result and history."""
        if result.get("accepted") and result.get("session_available") is False:
            view.pending_session_id = None
            if view.session == result.get("session_id"):
                view.available = False
            self.changed(view)
            self.app._notice("Earlier message was accepted; its Session is no longer available.")
            return
        # A Run names the bare Agent. Even a canonical receipt may predate
        # a rename or move delivered while the request was in flight.
        same_address = view.submission_address == sent_to
        if result.get("session_moved") is True:
            generation = result["generation_id"]
            if view.generation_id not in (None, generation):
                self.changed(view)
                return
            if same_address:
                self.app.navigation.move_view(view, result["agent_id"], result["session_id"])
                view.generation_id = generation
                view.pending_session_id = None
        if not view.available:
            self.changed(view)
            return
        receipt_agent = result.get("agent_id") if result.get("accepted") and same_address else None
        if result.get("session_id") and view.session is None:
            self.app.navigation.move_view(view, receipt_agent or view.agent, result["session_id"])
            view.pending_session_id = None
            if self.app.conversation is view:
                async with self.app._render_lock:
                    await self.app.transcript.clear()
        elif result.get("session_id") and receipt_agent and receipt_agent != view.agent:
            self.app.navigation.move_view(view, receipt_agent, result["session_id"])
        elif view.session is None:
            view.pending_session_id = None
        self.changed(view)
        if result.get("command_handled") and self.app.conversation is view:
            await self.command_result(view, result)
        else:
            self.app._notice(
                "Earlier message was already accepted"
                if result.get("accepted")
                else "Queued"
                if result.get("queued")
                else "Message accepted"
            )
        if view.session:
            await self.app._guard(self.app.navigation.refresh(view))

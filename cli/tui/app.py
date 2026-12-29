"""A conversation-first Textual accessor for the shared vBot server."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from contextlib import suppress
from time import monotonic
from typing import Any, override

from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.css.query import NoMatches
from textual.markup import escape
from textual.screen import ModalScreen
from textual.widgets import Markdown, Static, TextArea
from textual.worker import Worker

from cli.tui import activity_dialog, agent_secrets, composer, queue_actions, status
from cli.tui._timers import call_after
from cli.tui.commands import ConversationCommands
from cli.tui.completion import (
    CompletionBar,
)
from cli.tui.conversation import ConversationController
from cli.tui.dialogs import ExtensionDialog, Picker, TextDialog
from cli.tui.drafts import DraftStore, kept_draft
from cli.tui.mentions import format_mention, retained_mentions
from cli.tui.models import effective_value
from cli.tui.rendering import (
    terminal_label,
    terminal_text,
    truncated,
)
from cli.tui.state import Conversation, JsonObject
from cli.tui.status import compact_tokens as compact_tokens
from cli.tui.status import display_path as display_path
from cli.tui.status import short_model as short_model
from cli.tui.submissions import SubmissionController
from cli.tui.suggestions import ComposerSuggestions
from cli.tui.theme import DEFAULT_THEME, THEMES, VBOT_DARK, VBOT_LIGHT
from cli.tui.transcript import Transcript
from cli.tui.transport import ClientError, TerminalClient
from core.config_validation import JsonConfigValidationError

# Priority bindings that drive the suggestion popup; without it they belong to
# the focused widget (see `ConversationApp.check_action`).
_COMPLETION_ACTIONS = frozenset(
    {"completion_up", "completion_down", "completion_accept", "completion_close"}
)


# Maximum reading-column width so wide terminals stay calm and scannable.
_SHELL_MAX_WIDTH = 110


class ConversationApp(App[int]):
    """Keep navigation and drafts local; all conversation decisions use server APIs."""

    TITLE = "vBot"
    # Centered reading column (~110 cols max): calm header with hairline,
    # transcript, reserved 1-line activity zone, borderless surface composer
    # with thin left accent rail, and structured settings footer.
    CSS = """
    Screen { background: $background; align-horizontal: center; }
    #shell { width: 100%; max-width: 110; height: 1fr; background: $background; }
    #header { height: 2; padding: 0 2; border-bottom: solid $rule; background: $background; }
    #header-brand { width: auto; height: 1; margin-right: 2; color: $accent; text-style: bold; }
    #header-title { width: 1fr; height: 1; color: $foreground; text-style: bold;
                    text-overflow: ellipsis; }
    #header-dot { width: auto; height: 1; margin-left: 2; margin-right: 1; color: $success; }
    #header-dot.working { color: $accent; }
    #header-dot.waiting { color: $warning; }
    #header-dot.disconnected { color: $error; }
    #header-agent { width: auto; height: 1; color: $text-muted; }
    #timeline { height: 1fr; padding: 1 1 0 1; scrollbar-size-vertical: 1; }
    #status-bar { height: 1; padding: 0 2; background: $background; }
    #status { width: 1fr; height: 1; color: $text-muted; text-overflow: ellipsis; }
    #status.working { color: $foreground; }
    #status.alert { color: $warning; }
    #status.error { color: $error; }
    #status-hint { width: auto; height: 1; margin-left: 2; color: $text-dim; }
    #draft-info { height: auto; padding: 0 2; color: $warning; }
    #draft-info.empty { display: none; }
    #composer-dock { height: auto; min-height: 3; max-height: 12; margin: 0 1;
                     padding: 1 1 1 0; background: $surface; border-left: heavy $rule-strong; }
    #composer-dock:focus-within { border-left: heavy $accent; }
    #composer-prompt { width: 3; height: 1; padding: 0 0 0 1; color: $accent; text-style: bold; }
    #composer { width: 1fr; height: auto; min-height: 1; max-height: 10; border: none;
                padding: 0; background: transparent; }
    #composer .text-area--cursor-line { background: transparent; }
    #settings { height: 1; padding: 0 2; background: $background; }
    #settings-where { width: 1fr; height: 1; color: $text-muted; text-overflow: ellipsis; }
    #settings-model { width: auto; height: 1; color: $text-muted; }
    #settings-hint { width: auto; height: 1; margin-left: 2; color: $text-dim; }
    #settings-hint.hidden { display: none; }
    """
    BINDINGS = [
        Binding("enter", "send", "Send", priority=True),
        Binding("ctrl+s,alt+enter", "send", "Send", show=False, priority=True),
        Binding("shift+enter,ctrl+enter", "newline", "New line", show=False, priority=True),
        Binding("up", "completion_up", "Previous suggestion", show=False, priority=True),
        Binding("down", "completion_down", "Next suggestion", show=False, priority=True),
        Binding("tab", "completion_accept", "Use suggestion", show=False, priority=True),
        Binding("escape", "completion_close", "Close suggestions", show=False, priority=True),
        Binding("f2", "sessions", "Sessions", priority=True),
        Binding("ctrl+p", "sessions", "Sessions", show=False, priority=True),
        Binding("f3", "new", "New", priority=True),
        Binding("ctrl+n", "new", "New", show=False, priority=True),
        Binding("f4", "model", "Model", priority=True),
        Binding("f5", "activity", "Activity", show=False, priority=True),
        Binding("f6", "queue", "Queue", show=False, priority=True),
        Binding("f7", "requests", "Requests", show=False, priority=True),
        Binding("f8", "files", "Files", show=False, priority=True),
        Binding("f9", "commands", "Commands", show=False, priority=True),
        Binding("ctrl+x", "stop", "Stop", priority=True),
        Binding("f10", "stop_all", "Stop all", show=False, priority=True),
        Binding("f11", "conversation_actions", "Actions", show=False, priority=True),
        Binding("f12", "latest", "Latest", show=False, priority=True),
        Binding("ctrl+q", "detach", "Detach", priority=True),
        Binding("ctrl+k", "command_palette", "Commands", show=False, priority=True),
        Binding("ctrl+r", "refresh", "Reconnect", show=False, priority=True),
        Binding("ctrl+o", "older", "Older history", show=False, priority=True),
        Binding("ctrl+b", "previous_conversation", "Parent / back", show=False, priority=True),
        Binding("ctrl+f", "find", "Find in history", show=False, priority=True),
        Binding("ctrl+g", "copy", "Copy / export", show=False, priority=True),
        Binding("ctrl+space", "complete", "Complete", show=False, priority=True),
        Binding("alt+up", "input_history", "Input history", show=False, priority=True),
        Binding("f1", "help", "Help"),
    ]
    # The footer labels the docked palette key by this name, so it must match the
    # binding above; Textual's default (ctrl+p) belongs to Sessions here.
    COMMAND_PALETTE_BINDING = "ctrl+k"
    COMMANDS = App.COMMANDS | {ConversationCommands}

    # Set in `on_mount`; both widgets outlive the screen's lifetime.
    bar: CompletionBar
    transcript: Transcript

    def __init__(
        self,
        client: TerminalClient,
        *,
        agent_id: str | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        ssh_directory: dict[str, str] | None = None,
        draft_store: DraftStore | None = None,
        restored_drafts: dict[str, JsonObject] | None = None,
        setup_state: JsonObject | None = None,
        draft_error: str | None = None,
    ) -> None:
        super().__init__()
        for theme in THEMES:
            self.register_theme(theme)
        self.theme = DEFAULT_THEME
        self.client = client
        self.setup_state = setup_state
        self._draft_error = draft_error
        self.conversation: Conversation | None = None
        self.render_dirty = False
        self.rendering = False
        self.render_worker: Worker[Any] | None = None
        self.requests: list[JsonObject] = []
        # Every pending Secret request; `agent_secrets.requests_for` picks this
        # conversation's.
        self.secret_requests: list[JsonObject] = []
        self.queue_items: list[JsonObject] = []
        self.last_notice = ""
        self.notice_level = "info"
        self.notice_expires = 0.0
        self._copied_selection: object = None
        self._render_lock = asyncio.Lock()
        self.navigation = ConversationController(
            self,
            agent=agent_id,
            session=session_id,
            project=project_id,
            ssh_directory=ssh_directory,
        )
        self.submissions = SubmissionController(self, store=draft_store, restored=restored_drafts)
        self.suggestions = ComposerSuggestions(self)

    @override
    def compose(self) -> ComposeResult:
        with Vertical(id="shell"):
            with Horizontal(id="header"):
                yield Static("vBot", id="header-brand", markup=False)
                yield Static("", id="header-title", markup=False)
                yield Static("●", id="header-dot", markup=False)
                yield Static("", id="header-agent", markup=False)
            yield Transcript(id="timeline")
            with Horizontal(id="status-bar"):
                yield Static("", id="status", markup=False)
                yield Static("", id="status-hint", markup=False)
            yield Static("", id="draft-info", markup=False, classes="empty")
            yield CompletionBar(id="completion")
            with Horizontal(id="composer-dock"):
                yield Static("❯", id="composer-prompt", markup=False)
                yield TextArea(
                    placeholder="Ask anything…  (/ commands · @ files)",
                    id="composer",
                    soft_wrap=True,
                    show_line_numbers=False,
                )
            with Horizontal(id="settings"):
                yield Static("", id="settings-where", markup=False)
                yield Static("", id="settings-model", markup=False)
                yield Static("ctrl+k", id="settings-hint", markup=False)

    def on_mount(self) -> None:
        # Cached once: the suggestion popup and the read receipt reach for these on
        # every keystroke and every frame, and a CSS query per frame over a long
        # transcript is not free.
        self.bar = self.query_one(CompletionBar)
        self.transcript = self.query_one("#timeline", Transcript)
        self.transcript.placeholder("Choose an Agent or resume a Session.")
        self.set_interval(0.08, self._render_if_dirty)
        self._start(self.navigation.events, group="events", exclusive=True)
        self._start(self._bootstrap)

    async def _bootstrap(self) -> None:
        if self._draft_error:
            self._notice(self._draft_error, error=True)
        if self.setup_state == {}:
            try:
                self.setup_state = await self.client.rpc("setup.get")
            except (ClientError, OSError) as exc:
                self._notice(f"Setup status unavailable. {exc}", error=True)
        if self.setup_state and self.setup_state.get("auto_show") is True:
            from cli.tui.setup import SetupScreen

            await self.push_screen_wait(SetupScreen(self.client, self.setup_state))
        await self.navigation.bootstrap()

    def action_setup(self) -> None:
        """Reopen the shared setup without resetting its durable completion."""
        self._start(self._open_setup)

    async def _open_setup(self) -> None:
        from cli.tui.setup import SetupScreen

        await self.push_screen_wait(SetupScreen(self.client))
        self.navigation.invalidate_roster()
        await self.navigation.load_roster()
        self._header()

    @override
    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        # Priority bindings must not send the hidden composer while a form is open.
        if isinstance(self.screen, ModalScreen) and action != "detach":
            return False
        if action == "send" and self.focused is not self._composer():
            return False
        if action in _COMPLETION_ACTIONS and not self.suggestions.state.visible:
            # Without a popup these keys belong to the focused widget: the arrows
            # move the composer's cursor, Tab moves focus, Escape does nothing.
            return False
        return super().check_action(action, parameters)

    def _start(
        self,
        factory: Callable[[], Coroutine[Any, Any, Any]],
        *,
        group: str = "action",
        exclusive: bool = False,
    ) -> Worker[Any]:
        async def run() -> Any:
            return await self._guard(factory())

        return self.run_worker(run, group=group, exclusive=exclusive, exit_on_error=False)

    async def _guard(self, coroutine: Coroutine[Any, Any, Any]) -> Any:
        try:
            return await coroutine
        except (ClientError, JsonConfigValidationError, OSError) as exc:
            self._notice(str(exc), error=True)
        except Exception as exc:
            self._notice(
                f"The action failed ({type(exc).__name__}). The server can still be working.",
                error=True,
            )
            raise
        return None

    async def _load_requests(self) -> None:
        response = await self.client.rpc("extensions.requests")
        self.requests = response.get("requests", [])
        self._header()

    def _render_if_dirty(self) -> None:
        if not self.screen_stack:
            return
        self.navigation.completion_if_visible()
        view = self.conversation
        if view is not None and (
            view.facts.get("active_run") or self.navigation.activity.of(view) is not None
        ):
            # The status row's spinner and elapsed work span; the tick can outlive
            # the widgets while the app shuts down.
            with suppress(NoMatches):
                self._update_status(view)
        if (
            self.render_dirty
            and not self.rendering
            and (self.render_worker is None or self.render_worker.is_finished)
        ):
            # Textual cancels Workers before unmounting widgets on detach. A timer
            # callback awaiting nested mounts can otherwise outlive its widgets.
            self.render_worker = self._start(self._render, group="render")

    async def _render(self) -> None:
        async with self._render_lock:
            await self._render_locked()

    async def _render_locked(self) -> None:
        view = self.conversation
        if view is None:
            return
        self.rendering = True
        self.render_dirty = False
        items = view.items
        timeline = self.transcript
        previous = getattr(self, "_rendered_frame", None)
        if timeline.view is view:
            timeline.remember_position()
        try:
            if (
                not view.follow_tail
                and previous
                and previous[0] is view
                and previous[1] is not items
            ):
                view.unread_output = True
            await timeline.show(view)
            self._header()
            self._rendered_frame = (view, items)
            self.call_after_refresh(self.navigation.completion_if_visible)
        finally:
            self.rendering = False

    def _shell_width(self) -> int:
        return min(self.size.width or _SHELL_MAX_WIDTH, _SHELL_MAX_WIDTH)

    def _header(self) -> None:
        view = self.conversation
        if view is None:
            return
        # The Project belongs to the row under the composer (as in the WebUI), so
        # the header names the conversation and its Agent alone. These rows are one
        # line tall whatever they say, so full-width rows skip layout to keep
        # transcript updates cheap.
        title = view.title or "New conversation"
        width = self._shell_width()
        agent = truncated(view.agent, max(8, width // 3))
        self._show("#header-agent", agent)
        self._show(
            "#header-title",
            truncated(title, max(8, width - len(agent) - 14)),
            layout=False,
        )
        self._update_header_dot(view)
        # Footer: Project/directory left, Model + effort + context bar right,
        # quiet `ctrl+k` hint on comfortable widths.
        show_hint = width >= 72
        hint_widget = self.query_one("#settings-hint", Static)
        hint_widget.set_class(not show_hint, "hidden")
        hint_room = 8 if show_hint else 0
        location = status.where_text(self, view)
        model = effective_value(self, view, "model")
        effort = effective_value(self, view, "thinking_effort")
        context_limit = max(12, width - 16 - hint_room)
        context = status.context_display(view, width, model, effort, limit=context_limit)
        where_plain = truncated(location, max(12, width - context.cell_length - 8 - hint_room))
        self._show(
            "#settings-where",
            status.where_content(where_plain),
            layout=False,
        )
        self._show("#settings-model", context)
        self._update_status(view)
        if hasattr(self, "transcript"):
            self.transcript.set_welcome(
                subtitle=status.welcome_subtitle(view.agent, model, effort),
                location=location,
            )
        draft: list[str] = []
        if view.attachments:
            draft.append(
                "Local uploads: " + ", ".join(item["filename"] for item in view.attachments)
            )
        if view.mentions:
            files: dict[str | None, list[str]] = {}
            for path in view.mentions:
                root = view.mention_roots.get(path)
                files.setdefault(root, []).append(terminal_label(format_mention(path)))
            for root, names in files.items():
                label = f"Files from {terminal_label(root)}" if root else "Mentioned files"
                draft.append(f"{label}: {', '.join(names)}")
        info = self._show("#draft-info", " · ".join(draft))
        info.set_class(not draft, "empty")

    def _update_header_dot(self, view: Conversation) -> None:
        dot = self.query_one("#header-dot", Static)
        activity = self.navigation.activity.of(view)
        working = (activity is not None and activity.state == "working") or bool(
            view.facts.get("active_run")
        )
        waiting = activity is not None and activity.state == "waiting"
        disconnected = not self.navigation.connected
        glyph = "○" if waiting or disconnected else "●"
        self._show("#header-dot", glyph, layout=False)
        dot.set_class(disconnected, "disconnected")
        dot.set_class(working and not disconnected, "working")
        dot.set_class(waiting and not working and not disconnected, "waiting")

    def _show(
        self,
        selector: str,
        value: str | Content,
        *,
        layout: bool = True,
    ) -> Static:
        """Update one chrome row only when its content changed."""
        widget = self.query_one(selector, Static)
        if isinstance(value, str):
            value = terminal_text(value)
        # Content equality ignores styles, including a changed context warning.
        shown_key = value if isinstance(value, str) else (value.plain, value.spans)
        if getattr(widget, "_shown_text", None) != shown_key:
            widget._shown_text = shown_key  # type: ignore[attr-defined]
            widget.update(value, layout=layout)
        return widget

    def _agent_row(self, agent: str) -> JsonObject | None:
        identifier = agent.partition("@")[0]
        return next(
            (row for row in self.navigation.agents if row.get("id") == identifier),
            None,
        )

    def file_params(self, view: Conversation) -> JsonObject:
        """Use the displayed Project for both browsing and submission."""
        params = view.params(draft=True, files=True)
        if view.uses_default_project:
            row = self._agent_row(view.agent)
            if row and "root_project_id" in row:
                params["working_project_id"] = row["root_project_id"]
        return params

    def _update_status(self, view: Conversation) -> None:
        """One reserved row carries the single most urgent status without layout jump."""
        message, level = self._status_message(view)
        lead, hint = status.split_status_hint(message)
        row = self._show("#status", lead, layout=False)
        row.set_class(level == "alert", "alert")
        row.set_class(level == "error", "error")
        working = bool(lead) and level == "info" and (lead[0] in "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏○")
        row.set_class(working, "working")
        self._show("#status-hint", hint)

    def _status_message(self, view: Conversation) -> tuple[str, str]:
        if self.last_notice and monotonic() < self.notice_expires:
            return self.last_notice, self.notice_level
        if not self.navigation.connected:
            return f"Connecting to {self.client.url}…", "alert"
        if id(view) in self.navigation.loading_views:
            return "Updating conversation…" if view.items else "Loading conversation…", "info"
        if view.uncertain:
            return (
                "Send outcome unknown · Ctrl+R reloads the Session; Send offers recovery",
                "alert",
            )
        # The Agent's Run waits on the answer, so the request outranks its spinner.
        if waiting := agent_secrets.status_text(self, view):
            return waiting, "alert"
        if view.parent:
            return "Sub-Agent Session · replies go to you · Ctrl+B returns to the parent", "info"
        if work := self.navigation.activity.status(view):
            return work, "info"
        if self.queue_items:
            return f"{len(self.queue_items)} queued message(s) · F6", "info"
        if self.requests:
            return f"{len(self.requests)} Extension request(s) · F7", "info"
        return "", "info"

    def _notice(self, message: str, *, error: bool = False) -> None:
        """Show one message in one place: the status row, plus a toast when it failed."""
        message = terminal_text(message)
        self.last_notice = message
        self.notice_level = "error" if error else "info"
        delay = 10 if error else 6
        self.notice_expires = monotonic() + delay
        if error:
            self.notify(escape(message), severity="error", timeout=delay)
        self._header()
        # _status_message checks the current notice's deadline when it redraws.
        call_after(self, delay, self._header)

    def _require_conversation(self, action: str) -> Conversation | None:
        """Explain a key that cannot act yet instead of returning silently."""
        view = self.conversation
        if view is None or not view.available:
            self._notice(
                f"{action} needs an open conversation. Start one with F3 or pick one with F2."
            )
            return None
        return view

    def _require_session(self, action: str) -> Conversation | None:
        """Like `_require_conversation`, for keys that need the stored Session."""
        view = self._require_conversation(action)
        if view is None:
            return None
        if not view.session:
            self._notice(
                f"{action} needs the Session a first message creates. "
                "Send the draft, or press Ctrl+R to reload."
            )
            return None
        return view

    @on(TextArea.Changed, "#composer")
    def draft_changed(self, event: TextArea.Changed) -> None:
        self._grow_composer(event.text_area)
        self.suggestions.state.dismissed = False
        self.suggestions.refresh(event.text_area)
        if self.conversation:
            # A `/secret` command with its value stays in the composer alone.
            self.conversation.draft = kept_draft(event.text_area.text)
            # Local persistence can temporarily suppress a sensitive draft.
            # Its visible file references must keep their original binding.
            mentions = retained_mentions(event.text_area.text, self.conversation.mentions)
            if mentions != self.conversation.mentions:
                self.conversation.keep_mentions(mentions)
                self._header()
            self.submissions.changed(self.conversation)

    @on(TextArea.SelectionChanged, "#composer")
    def composer_cursor_changed(self, event: TextArea.SelectionChanged) -> None:
        self.suggestions.refresh(event.text_area)

    def _composer(self) -> TextArea | None:
        """The composer, or None while a conversation change rebuilds the screen."""
        try:
            return self.query_one("#composer", TextArea)
        except NoMatches:
            return None

    def action_completion_up(self) -> None:
        self.suggestions.move(-1)

    def action_completion_down(self) -> None:
        self.suggestions.move(1)

    async def action_completion_accept(self) -> None:
        await self.suggestions.accept()

    def action_completion_close(self) -> None:
        """Close the popup until the draft changes again, as the WebUI does."""
        self.suggestions.state.dismissed = True
        self.suggestions.close()

    def action_newline(self) -> None:
        """Shift+Enter and Ctrl+Enter break the line; Enter sends."""
        editor = self.query_one("#composer", TextArea)
        editor.replace("\n", *editor.selection, maintain_selection_offset=False)

    def _grow_composer(self, editor: TextArea) -> None:
        """Follow the draft's visual lines without keeping empty box rows."""
        visual = editor.wrapped_document.height if editor.text else 1
        wanted = max(1, min(10, visual))
        if editor.styles.height != wanted:
            editor.styles.height = wanted

    def on_resize(self, event: events.Resize) -> None:
        if self.conversation is not None:
            self._header()

    @on(Markdown.LinkClicked)
    @on(Transcript.LinkClicked)
    def link_clicked(self, event: Markdown.LinkClicked | Transcript.LinkClicked) -> None:
        self._start(
            lambda: self.push_screen_wait(
                TextDialog("Link · copy and open on your own computer", event.href, read_only=True)
            )
        )

    @work(group="send", exclusive=False, exit_on_error=False)
    async def action_send(self, completion: tuple[Conversation, str] | None = None) -> None:
        if completion is not None:
            # Check in the worker so an edit queued with Enter cannot turn
            # this completion into a Chat message.
            view, command = completion
            editor = self._composer()
            if (
                self.conversation is not view
                or editor is None
                or editor.text.rstrip() != command
                or view.attachments
            ):
                return
        await self.submissions.send()

    @work(group="navigation", exclusive=True, exit_on_error=False)
    async def action_sessions(self) -> None:
        await self._guard(self.navigation.select_session())

    @work(group="navigation", exclusive=True, exit_on_error=False)
    async def action_new(self) -> None:
        await self._guard(self.navigation.new())

    @work(group="navigation", exclusive=True, exit_on_error=False)
    async def action_previous_conversation(self) -> None:
        await self._guard(self.navigation.previous())

    @work(group="model", exclusive=True, exit_on_error=False)
    async def action_model(self) -> None:
        await self._guard(self._model())

    async def _model(self) -> None:
        from cli.tui.models import menu

        # Model and effort are also draft settings, so this works before a Session
        # exists; only a missing conversation makes the key meaningless.
        if self._require_conversation("Model settings") is None:
            return
        await menu(self)

    def action_theme_dark(self) -> None:
        self.theme = VBOT_DARK.name

    def action_theme_light(self) -> None:
        self.theme = VBOT_LIGHT.name

    @work(group="queue", exclusive=True, exit_on_error=False)
    async def action_queue(self) -> None:
        await self._guard(queue_actions.menu(self))

    @work(group="stop", exclusive=True, exit_on_error=False)
    async def action_stop(self) -> None:
        await self._guard(queue_actions.stop_run(self))

    @work(group="stop", exclusive=True, exit_on_error=False)
    async def action_stop_all(self) -> None:
        await self._guard(queue_actions.stop_all(self))

    @work(group="refresh", exclusive=True, exit_on_error=False)
    async def action_refresh(self) -> None:
        if not self.navigation.connected:
            self._start(self.navigation.events, group="events", exclusive=True)
        self.suggestions.invalidate()
        if self.conversation:
            await self._guard(self.navigation.refresh(self.conversation))
        else:
            await self._guard(self.navigation.bootstrap())

    @work(group="older", exclusive=True, exit_on_error=False)
    async def action_older(self) -> None:
        await self._guard(self.navigation.older())

    @on(Transcript.LoadOlder)
    def older_history_requested(self) -> None:
        if self.conversation and id(self.conversation) not in self.navigation.older_loading:
            self.action_older()

    @on(Transcript.LoadHistory)
    def run_history_requested(self, event: Transcript.LoadHistory) -> None:
        view = self.conversation
        if view is not None:
            self._start(
                lambda: self.navigation.load_run_history(view, event.item), group="run-history"
            )

    @on(Transcript.LoadToolCall)
    def tool_call_requested(self, event: Transcript.LoadToolCall) -> None:
        view = self.conversation
        if view is not None:
            self._start(lambda: self.navigation.load_tool_call(view, event.item), group="tool-call")

    @on(Transcript.Leave)
    def transcript_left(self) -> None:
        self.query_one("#composer", TextArea).focus()

    def on_text_selected(self, event: events.TextSelected) -> None:
        """Copy on select, as terminals do: the mouse belongs to the app here."""
        selections = self.screen.selections
        if selections is self._copied_selection:
            # A double click reports its selection along with the mouse release.
            return
        text = self.screen.get_selected_text()
        if text and text.strip():
            self._copied_selection = selections
            self.copy_to_clipboard(text)
            self._notice("Copied to the clipboard")

    @work(group="requests", exclusive=True, exit_on_error=False)
    async def action_requests(self) -> None:
        await self._guard(self._requests())

    async def _requests(self) -> None:
        await asyncio.gather(self._load_requests(), agent_secrets.load_requests(self))
        # This conversation's Secret requests come first: its Run waits on them.
        choices: list[tuple[str, Any]] = [
            (
                f"Secret · {row.get('name', '')} · {row.get('description') or 'the Agent waits'}",
                ("secret", row),
            )
            for row in agent_secrets.requests_for(self, self.conversation)
        ]
        choices += [
            (
                f"{row['extension']} · {row.get('kind', '')} · "
                f"{row.get('payload', {}).get('message', row['id'])}",
                row,
            )
            for row in self.requests
        ]
        if not choices:
            self._notice("No Secret or Extension requests are waiting.")
            return
        request = await self.push_screen_wait(Picker("Requests", choices))
        if not request:
            return
        if isinstance(request, tuple):
            await agent_secrets.answer(self, request[1])
            return
        values: JsonObject = {}
        problem = ""
        outcome_unknown = False
        while True:
            dialog = ExtensionDialog(
                request,
                values=values,
                problem=problem,
                outcome_unknown=outcome_unknown,
            )
            response = await self.push_screen_wait(dialog)
            if response is None:
                return
            try:
                await self.client.rpc(
                    "extensions.operation",
                    {
                        "name": request["extension"],
                        "operation": request["response_operation"],
                        "arguments": {"request_id": request["id"], "response": response},
                    },
                )
            except ClientError as exc:
                values = dialog.form_values
                outcome_unknown = exc.state == "unknown"
                problem = (
                    "The previous response outcome is unknown. No retry was sent; check that "
                    "this request is still pending before responding again.\n" + str(exc)
                    if outcome_unknown
                    else str(exc)
                )
                continue
            await self._load_requests()
            return

    @work(group="activity", exclusive=True, exit_on_error=False)
    async def action_activity(self) -> None:
        await self._guard(activity_dialog.menu(self))

    @work(group="completion", exclusive=True, exit_on_error=False)
    async def action_commands(self) -> None:
        await self._guard(composer.complete(self, commands=True))

    @work(group="completion", exclusive=True, exit_on_error=False)
    async def action_complete(self) -> None:
        await self._guard(composer.complete(self))

    @work(group="files", exclusive=True, exit_on_error=False)
    async def action_files(self) -> None:
        await self._guard(composer.files(self))

    @work(group="conversation-actions", exclusive=True, exit_on_error=False)
    async def action_conversation_actions(self) -> None:
        from cli.tui import actions

        await self._guard(actions.menu(self))

    def action_latest(self) -> None:
        self.transcript.scroll_to_latest()

    @work(group="find", exclusive=True, exit_on_error=False)
    async def action_find(self) -> None:
        await self._guard(composer.find(self))

    @work(group="copy", exclusive=True, exit_on_error=False)
    async def action_copy(self) -> None:
        await self._guard(composer.copy(self))

    @work(group="input-history", exclusive=True, exit_on_error=False)
    async def action_input_history(self) -> None:
        await self._guard(composer.input_history(self))

    @work(group="help", exclusive=True, exit_on_error=False)
    async def action_help(self) -> None:
        await self._guard(composer.help(self))

    @work(group="detach", exclusive=True, exit_on_error=False)
    async def action_detach(self) -> None:
        self.navigation.save_view()
        try:
            await self.submissions.persist()
        except (OSError, ValueError) as exc:
            self._notice(
                f"Drafts could not be saved: {exc}. Copy them before leaving or retry Ctrl+Q.",
                error=True,
            )
            return
        self.exit(0)

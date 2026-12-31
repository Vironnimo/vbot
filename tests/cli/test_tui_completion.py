"""Composer suggestions: what the draft offers and which key takes it."""

from __future__ import annotations

import asyncio
from typing import Any, override
from unittest.mock import ANY

import pytest
from textual import events
from textual.widgets import Static, TextArea

from cli.tui.app import ConversationApp
from cli.tui.completion import (
    CompletionBar,
    Suggestion,
    command_suggestions,
    file_suggestions,
    matching,
    model_suggestions,
    trigger_for,
)
from cli.tui.dialogs import Picker
from cli.tui.drafts import draft_record
from cli.tui.state import Conversation
from cli.tui.transport import ClientError
from tests.cli.test_tui import Server

type JsonObject = dict[str, Any]


@pytest.mark.parametrize(
    ("text", "row", "column", "expected"),
    [
        ("/he", 0, 3, ("commands", "he", 0, 3)),
        ("/", 0, 1, ("commands", "", 0, 1)),
        ("/model gp", 0, 9, ("models", "gp", 7, 9)),
        # The WebUI keeps the Model popup out of any other slash text.
        ("/modeling", 0, 9, ("commands", "modeling", 0, 9)),
        ("use @src/ap", 0, 11, ("files", "src/ap", 4, 11)),
        ("use @src/app", 0, 9, ("files", "src/", 4, 12)),
        ("use @src/app, please", 0, 9, ("files", "src/", 4, 12)),
        ("use @src/app.", 0, 9, ("files", "src/", 4, 12)),
        ('Read @"notes now', 0, 12, ("files", "notes", 5, 12)),
        ('Read @"notes and @"old file"', 0, 12, ("files", "notes", 5, 12)),
        ('Read @"notes/my file', 0, 20, ("files", "notes/my file", 5, 20)),
        ('Read @"notes/my file"', 0, 21, None),
        (r'Read @"notes/a\"b.md", now', 0, 6, ("files", "", 5, 21)),
        (r'Read @"notes/a\"b.md", now', 0, 17, ("files", 'notes/a"b', 5, 21)),
        ("look\n@src", 1, 4, ("files", "src", 0, 4)),
        ("/help again", 0, 11, None),
        ("mail@example.com", 0, 16, None),
        ("plain text", 0, 10, None),
        ("", 0, 0, None),
    ],
)
def test_trigger_for_recognizes_the_tokens_the_composer_completes(
    text: str, row: int, column: int, expected: tuple[str, str, int, int] | None
) -> None:
    trigger = trigger_for(text, row, column)

    assert (
        None if trigger is None else (trigger.kind, trigger.query, trigger.start, trigger.end)
    ) == expected


def test_matching_keeps_the_rows_that_carry_every_word() -> None:
    rows = [
        Suggestion("/model · Set the Model", "model", "command"),
        Suggestion("/help · Show the help", "help", "command"),
    ]

    assert [item.value for item in matching(rows, "")] == ["model", "help"]
    assert [item.value for item in matching(rows, "HELP")] == ["help"]
    assert [item.value for item in matching(rows, "model Set")] == ["model"]
    assert matching(rows, "model missing") == []
    commands = [
        Suggestion("/handoff · Start a new Session", "handoff", "command"),
        Suggestion("/news", "news", "skill"),
        Suggestion("/new · Start over", "new", "command"),
    ]
    assert [item.value for item in matching(commands, "NEW")] == ["new", "news", "handoff"]
    assert matching(commands, "andoff") == [commands[0]]


def test_a_command_without_an_argument_is_submitted_when_it_is_chosen() -> None:
    rows = command_suggestions(
        [
            {"name": "/help", "description": "Show it.", "type": "command", "argument": "none"},
            {"name": "model", "description": "Set it.", "type": "command", "argument": "required"},
            {"name": "debugging", "description": "A Skill.", "type": "skill"},
            # `/help` runs the command, so its namesake Skill is not offered.
            {"name": "help", "description": "A Skill.", "type": "skill", "slash": False},
        ]
    )

    assert [(row.value, row.kind, row.send) for row in rows] == [
        ("help", "command", True),
        ("model", "command", False),
        ("debugging", "skill", False),
    ]
    assert rows[0].label == "/help · Show it."


def test_models_offer_the_reference_a_model_message_needs() -> None:
    rows = model_suggestions(
        [
            {
                "id": "openai/gpt-5.2",
                "name": "GPT-5.2",
                "wire_profiles": {"api": {}, "subscription": {}},
                "available_accounts": {"subscription": ["personal"]},
            },
            {"provider_id": "groq", "model_id": "llama-4", "name": "Llama 4"},
            {"summary": "not a model"},
        ],
        current="openai/gpt-5.2::subscription:personal",
    )

    assert [(row.value, row.send) for row in rows] == [
        ("openai/gpt-5.2::subscription:personal", True),
        ("openai/gpt-5.2", True),
        ("groq/llama-4", True),
    ]
    assert matching(rows, "openai/gpt-5.2")[0].value == "openai/gpt-5.2"
    assert matching(rows, "openai/gpt-5.2::subscription:personal") == [rows[0]]


def test_files_offer_the_server_path_itself() -> None:
    assert file_suggestions(["src/app.py"]) == [Suggestion("src/app.py", "src/app.py", "file")]
    files = file_suggestions(["Plan.md", "old/plan.md", "plan.md.bak", "plan.md", "plan.md "])
    assert matching(files, "plan.md")[0].value == "plan.md"
    assert matching(files, "plan.md ")[0].value == "plan.md "


def _bar(app: ConversationApp) -> CompletionBar:
    return app.query_one(CompletionBar)


@pytest.mark.asyncio
async def test_typing_a_slash_offers_commands_and_enter_runs_the_one_shown() -> None:
    server = Server()
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        editor = app.query_one("#composer", TextArea)

        # The terminal can deliver the paste and Enter in one burst, before
        # TextArea has notified the app about the draft change.
        app.post_message(events.Paste("/hel"))
        app.post_message(events.Key("enter", "\r"))
        await pilot.pause()
        assert not server.sent.is_set()
        assert _bar(app).has_class("visible")
        assert _bar(app).options.option_count == 1

        await pilot.press("enter")
        await server.sent.wait()
        await pilot.pause()

        stream = next(params for method, params in server.calls if method == "chat.stream")
        assert stream["content"] == "/help"
        assert editor.text == ""
        assert not _bar(app).has_class("visible")

        editor.insert("/he")
        await pilot.pause()
        assert _bar(app).has_class("visible")
        await pilot.press("escape")
        app.post_message(events.Paste("l"))
        app.post_message(events.Key("enter", "\r"))
        await pilot.pause()
        assert _bar(app).has_class("visible")
        app.post_message(events.Paste("per test"))
        app.post_message(events.Key("enter", "\r"))
        await pilot.pause()
        sends = [params["content"] for method, params in server.calls if method == "chat.stream"]
        assert sends == ["/help", "/helper test"]


@pytest.mark.asyncio
async def test_a_failed_catalog_read_can_recover_on_the_next_edit() -> None:
    class RecoveringServer(Server):
        available = False

        @override
        async def rpc(self, method: str, params: JsonObject | None = None) -> JsonObject:
            if method == "chat.commands" and not self.available:
                raise ClientError("temporarily unavailable")
            return await super().rpc(method, params)

    server = RecoveringServer()
    app = ConversationApp(server, agent_id="main")
    async with app.run_test() as pilot:
        await pilot.pause()
        editor = app.query_one("#composer", TextArea)
        editor.insert("/")
        await pilot.pause()
        assert not app.suggestions.state.pending and not _bar(app).has_class("visible")
        server.available = True
        editor.insert("hel")
        await pilot.pause()
        assert [item.value for item in app.suggestions.state.suggestions] == ["help"]


@pytest.mark.asyncio
async def test_command_completion_keeps_unfinished_or_attached_drafts_unsent() -> None:
    server = Server()
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        editor = app.query_one("#composer", TextArea)

        editor.insert("/mod")
        await pilot.pause()
        assert _bar(app).options.option_count == 1

        await pilot.press("enter")
        await pilot.pause()

        assert editor.text == "/model "
        assert not server.sent.is_set()

        for text, column, completed in (
            ("/hel unfinished", 4, "/help unfinished"),
            ("/hel\nunfinished", 4, "/help\nunfinished"),
            ("/model gp unfinished", 9, "/model openai/gpt-5.2 unfinished"),
        ):
            editor.load_text(text)
            editor.cursor_location = (0, column)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert editor.text == completed
            assert not server.sent.is_set()

        assert app.conversation is not None
        app.conversation.attachments = [{"attachment_id": "pending", "filename": "draft.txt"}]
        editor.load_text("/hel")
        editor.cursor_location = (0, 4)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert editor.text == "/help"
        assert not server.sent.is_set()


@pytest.mark.asyncio
async def test_an_at_token_offers_server_files_and_enter_mentions_the_path() -> None:
    class BracketedFilename(Server):
        root = "/old"
        reads = 0

        @override
        async def rpc(self, method: str, params: JsonObject | None = None) -> JsonObject:
            if method == "files.list":
                self.reads += 1
                return {"root": self.root, "files": ["first[bold].txt", "Plan.md", "plan.md"]}
            return await super().rpc(method, params)

    server = BracketedFilename()
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        editor = app.query_one("#composer", TextArea)

        editor.insert("read @plan.md")
        await pilot.press("ctrl+space")
        assert isinstance(app.screen, Picker)
        assert app.screen.filtered[0][1] == "plan.md"
        await pilot.press("escape")
        editor.load_text("")
        editor.insert("look at @first")
        await pilot.pause()
        assert _bar(app).has_class("visible")
        assert _bar(app).options.option_count == 1
        assert "first[bold].txt" in _bar(app).options.render_line(0).text

        editor.move_cursor((0, 2))
        await pilot.pause()
        assert not _bar(app).has_class("visible")
        editor.move_cursor((0, len("look at @fir")))
        await pilot.pause()
        assert _bar(app).has_class("visible")

        await pilot.press("enter")
        await pilot.pause()

        assert editor.text == 'look at @"first[bold].txt" '
        assert app.conversation is not None and app.conversation.mentions == ["first[bold].txt"]
        assert '/old: @"first[bold].txt"' in str(app.query_one("#draft-info", Static).content)
        assert not server.sent.is_set()

        editor.load_text('look at @"old name.txt", please')
        editor.move_cursor((0, len("look at @")))
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert editor.text == 'look at @"first[bold].txt", please'
        assert editor.cursor_location == (0, len('look at @"first[bold].txt"'))
        assert not _bar(app).has_class("visible")

        # A temporarily sensitive draft stays out of storage, but removing
        # the sensitive characters must not turn a selection into plain text.
        original = editor.text
        editor.load_text(original + " sk-")
        await pilot.pause()
        assert draft_record(app.conversation) is None
        editor.load_text(original)
        await pilot.pause()
        assert app.conversation.mention_roots == {"first[bold].txt": "/old"}

        # A same-named file in another directory is not the selected one.
        server.root = "/new"
        await app.action_send().wait()
        assert not server.sent.is_set()
        assert editor.text == 'look at @"first[bold].txt", please'
        assert "working directory" in app._status_message(app.conversation)[0]
        editor.move_cursor((0, len('look at @"first')))
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert app.conversation.mention_roots == {"first[bold].txt": "/new"}

        # Even a selected file becomes plain text in an unfinished code block.
        reads = server.reads
        editor.load_text("```\n" + editor.text)
        editor.move_cursor((1, len('look at @"first')))
        await pilot.pause()
        assert not _bar(app).has_class("visible")
        assert app.conversation.mentions == []
        await app.action_send().wait()
        assert server.reads == reads
        sent = next(params for method, params in server.calls if method == "chat.stream")
        assert "file_mentions" not in sent


@pytest.mark.asyncio
async def test_draft_file_suggestions_follow_the_changed_default_project() -> None:
    class ProjectServer(Server):
        project = "one"

        @override
        async def rpc(self, method: str, params: JsonObject | None = None) -> JsonObject:
            if method == "agent.list":
                return {"agents": [{"id": "main", "root_project_id": self.project}]}
            if method == "files.list":
                assert params is not None
                project = params["working_project_id"]
                return {"root": f"/{project}", "files": [f"{project}.txt"]}
            return await super().rpc(method, params)

    server = ProjectServer()
    app = ConversationApp(server, agent_id="main")
    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one("#composer", TextArea).insert("look at @")
        await pilot.pause()
        assert [item.value for item in app.suggestions.state.suggestions] == ["one.txt"]

        server.project = "two"
        await server.bus.put({"type": "resource_changed", "payload": {"kind": "agents"}})
        await pilot.pause()
        await app.navigation.refresh_scheduled()
        await pilot.pause()
        assert [item.value for item in app.suggestions.state.suggestions] == ["two.txt"]
        await pilot.press("enter")
        assert app.conversation is not None
        assert app.conversation.mention_roots == {"two.txt": "/two"}


@pytest.mark.asyncio
@pytest.mark.parametrize("read_state", ["cached", "pending"])
@pytest.mark.parametrize("invalidation", ["models", "reconnect"])
async def test_the_model_argument_offers_models_and_choosing_one_sends_the_command(
    read_state: str, invalidation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = Server()
    app = ConversationApp(server, agent_id="main")
    release_first = asyncio.Event()
    if read_state == "cached":
        release_first.set()
    model_reads = 0
    rpc = server.rpc

    async def changing_catalog(method: str, params=None):
        nonlocal model_reads
        if method == "model.list":
            model_reads += 1
            if model_reads == 1:
                await release_first.wait()
                return {"models": [{"id": "provider/old"}]}
            return {"models": [{"id": "provider/current"}]}
        return await rpc(method, params)

    monkeypatch.setattr(server, "rpc", changing_catalog)
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        editor = app.query_one("#composer", TextArea)

        editor.insert("/model ")
        await pilot.pause()
        await pilot.pause()
        assert model_reads == 1
        assert app.suggestions.state.pending is (read_state == "pending")

        await server.bus.put(
            {"type": "connection_ready"}
            if invalidation == "reconnect"
            else {"type": "resource_changed", "payload": {"kind": "models"}}
        )
        await pilot.pause()
        assert model_reads == 2
        release_first.set()
        await pilot.pause()
        assert _bar(app).has_class("visible")
        assert [item.value for item in app.suggestions.state.suggestions] == ["provider/current"]

        await pilot.press("enter")
        await server.sent.wait()
        await pilot.pause()

        stream = next(params for method, params in server.calls if method == "chat.stream")
        assert stream["content"] == "/model provider/current"
        assert editor.text == ""


@pytest.mark.asyncio
async def test_the_arrows_walk_the_popup_and_escape_closes_it_until_the_draft_changes() -> None:
    server = Server()
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        editor = app.query_one("#composer", TextArea)

        # A wide query keeps both fixed files, so the highlight can move.
        editor.insert("@.txt")
        await pilot.pause()
        assert _bar(app).options.option_count == 2
        assert _bar(app).options.highlighted == 0

        await pilot.press("down")
        await pilot.pause()
        assert _bar(app).options.highlighted == 1

        await pilot.press("escape")
        await pilot.pause()
        assert not _bar(app).has_class("visible")

        # Any further edit offers again, as the WebUI recomputes on input.
        await pilot.press("backspace")
        await pilot.pause()
        assert _bar(app).has_class("visible")

        # Going back to the exact text that was dismissed is a new edit as well.
        editor.insert("t")
        await pilot.pause()
        assert _bar(app).has_class("visible")
        await pilot.press("escape")
        await app.navigation.open(Conversation("main", draft=editor.text))
        editor.move_cursor((0, len(editor.text)))
        await pilot.pause()
        assert _bar(app).has_class("visible")

        # Without a popup the arrows stay with the composer's cursor.
        editor.load_text("")
        editor.insert("first\nsecond")
        await pilot.pause()
        assert editor.cursor_location[0] == 1
        await pilot.press("up")
        await pilot.pause()
        assert not _bar(app).has_class("visible")
        assert editor.cursor_location[0] == 0


@pytest.mark.asyncio
async def test_explicit_completion_replaces_the_token_and_preserves_surrounding_text() -> None:
    app = ConversationApp(Server(), agent_id="main")
    async with app.run_test() as pilot:
        await pilot.pause()
        editor = app.query_one("#composer", TextArea)
        for draft, column, key, choice, completed, suffix in [
            ("/model ", 7, "f9", "help", "/model /help ", ""),
            ("/model old", 3, "f9", "model", "/model ", "old"),
            ("use @first.txt, please", 8, "ctrl+space", "later.txt", "use @later.txt", ", please"),
        ]:
            editor.load_text(draft)
            editor.move_cursor((0, column))
            await pilot.press(key)
            await pilot.pause()
            assert isinstance(app.screen, Picker)
            await app.screen.dismiss(choice)
            await pilot.pause()
            assert editor.text == completed + suffix
            assert editor.cursor_location == (0, len(completed))
        assert not _bar(app).has_class("visible")


@pytest.mark.asyncio
async def test_enter_sends_and_shift_enter_keeps_a_new_line() -> None:
    server = Server()
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        editor = app.query_one("#composer", TextArea)

        # Shift+Enter reaches the composer and inserts a line instead of sending.
        editor.insert("first!")
        await pilot.press("shift+left")
        await pilot.press("shift+enter")
        assert editor.selection.is_empty
        editor.insert("second")
        await pilot.pause()
        assert editor.text == "first\nsecond"
        assert not [method for method, _ in server.calls if method == "chat.stream"]

        # Enter sends what the composer holds, newline included.
        await pilot.press("enter")
        await pilot.pause()
        sends = [params for method, params in server.calls if method == "chat.stream"]
        assert sends == [
            {
                "agent_id": "main",
                "session_id": "session-one",
                "expected_generation_id": "one",
                "reply_surface": "tui",
                "content": "first\nsecond",
                "input_id": ANY,
            }
        ]


@pytest.mark.asyncio
async def test_the_row_under_the_composer_names_the_project_and_its_directory() -> None:
    class ProjectServer(Server):
        @override
        async def rpc(self, method: str, params: JsonObject | None = None) -> JsonObject:
            if method == "project.list":
                return {
                    "projects": [
                        {
                            "project_id": "vbot",
                            "display_name": "\x1b[31mvBot\u202e",
                            "cwd": "C:\\Development\\vBot\x1b[2J",
                        }
                    ]
                }
            if method == "agent.list":
                return {
                    "agents": [
                        {
                            "id": "main",
                            "name": "Main",
                            "current_session_id": "session-one",
                            "effective": {
                                "model": {"value": "openai/\x1b[1mgpt-5.2::api-key"},
                                "thinking_effort": {"value": "high\x1b]0;title\x07"},
                            },
                        }
                    ]
                }
            if method == "session.get":
                return {
                    "session": {
                        "id": "session-one",
                        "title": "Test conversation",
                        "working_project_id": "vbot",
                    }
                }
            return await super().rpc(method, params)

    app = ConversationApp(ProjectServer(), agent_id="main", session_id="session-one")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        await pilot.pause()

        assert str(app.query_one("#settings-where", Static).content) == "vBot · C:/Development/vBot"
        model = app.query_one("#settings-model", Static)
        assert str(model.content) == "gpt-5.2 · high"
        # Its width follows its text, so it must have been laid out to be visible.
        assert model.region.width >= len("gpt-5.2 · high")
        assert model.region.right <= app.size.width
        # The Project no longer rides in the header, where the WebUI does not show it.
        assert str(app.query_one("#header-title", Static).content) == "Test conversation"
        assert str(app.query_one("#header-agent", Static).content) == "main"

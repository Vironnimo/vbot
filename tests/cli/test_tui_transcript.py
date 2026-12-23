"""Long conversations paint only what shows and retain operator-owned state."""

from __future__ import annotations

import asyncio
import json
from typing import Any, override

import pytest
from textual.geometry import Offset
from textual.selection import Selection
from textual.widgets import TextArea

from cli.tui import _timers
from cli.tui.app import ConversationApp
from cli.tui.rendering import transcript_item_text
from cli.tui.state import Conversation, TimelineGapError
from cli.tui.transport import ClientError
from tests.cli.test_tui import Server


@pytest.mark.asyncio
async def test_provider_retry_notice_shows_the_announced_delay_while_running() -> None:
    server = Server()
    run = {
        "id": "run-retrying",
        "type": "assistant_run",
        "status": "running",
        "items": [],
        "providerRequestStatus": {
            "state": "retrying",
            "source": "provider",
            "attempt": 1,
            "max_attempts": 4,
            "delay_seconds": 15,
        },
    }
    server.items = [run]
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(100, 25)) as pilot:
        await pilot.pause()
        view = app.conversation
        assert view is not None
        transcript = app.transcript

        def shown() -> str:
            return "\n".join(transcript.render_line(y).text for y in range(transcript.size.height))

        assert "Provider retry 1/4 · announced delay 15s" in shown()
        view.items = [{**run, "providerRequestStatus": {"state": "waiting"}}]
        await app._render()
        await pilot.pause()
        assert "Provider retry" not in shown()


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "expected"), [("up", "before"), ("down", "after")])
async def test_step_navigation_starts_near_the_displayed_text(key: str, expected: str) -> None:
    server = Server()
    server.items = [
        {
            "id": "run",
            "type": "assistant_run",
            "status": "completed",
            "items": [
                {"id": "before", "type": "reasoning", "content": "First"},
                {"id": "excerpt", "type": "assistant_output", "content": "Long passage.\n\n" * 30},
                {"id": "after", "type": "tool_call", "name": "read", "status": "success"},
                {"id": "last", "type": "reasoning", "content": "Last"},
            ],
        }
    ]
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        # A search result in prose leaves the previously selected step off-screen.
        app.transcript.reveal("last")
        app.transcript.reveal("excerpt")
        app.transcript.focus()
        await pilot.press(key, "enter")
        assert app.conversation is not None
        assert app.conversation.expanded_rows == {expected}


@pytest.mark.asyncio
async def test_long_run_viewport_keeps_disclosures_and_reading_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready = asyncio.Event()
    measurement_ticks: asyncio.Queue[asyncio.Future[None]] = asyncio.Queue()

    async def delay(seconds: float) -> None:
        if seconds == 0.05:
            wakeup = asyncio.get_running_loop().create_future()
            measurement_ticks.put_nowait(wakeup)
            await wakeup
        else:
            await asyncio.sleep(seconds)

    monkeypatch.setattr(_timers, "sleep", delay)

    server = Server()
    server.items = [
        {
            "id": "long-run",
            "type": "assistant_run",
            "status": "completed",
            "items": [
                {
                    "id": f"tool-{i}",
                    "type": "tool_call",
                    "name": "read",
                    "status": "success",
                    "result": "large result\n" * 100,
                }
                for i in range(1000)
            ],
        }
    ]
    app = ConversationApp(server, agent_id="main")
    bootstrap = app.navigation.bootstrap

    async def signal_ready() -> None:
        await bootstrap()
        ready.set()

    monkeypatch.setattr(app.navigation, "bootstrap", signal_ready)
    async with app.run_test(size=(100, 35)) as pilot:
        await ready.wait()
        await pilot.pause()
        view = app.conversation
        transcript = app.transcript
        assert view is not None
        # Only the screens around the viewport are painted; the rest are heights.
        painted = [row for row in transcript._rows if row.lines is not None]
        assert len(painted) < 200
        assert transcript.displays("tool-999")
        index = transcript._index["tool-999"]
        line = transcript._offsets[index] + transcript._rows[index].gap
        text = transcript._text_line(line)
        selection = Selection(Offset(1, line), Offset(len(text), line))
        assert transcript.get_selection(selection) == (text[1:], "\n")
        assert [row for row in transcript._rows if row.lines is not None] == painted

        # Opening a step keeps its header on the same screen line.
        header = transcript._offsets[transcript._index["tool-999"]] - transcript.scroll_y
        transcript.toggle("tool-999")
        await pilot.pause()
        assert "tool-999" in view.expanded_rows
        assert transcript._offsets[transcript._index["tool-999"]] - transcript.scroll_y == header

        transcript.scroll_home(animate=False, immediate=True)
        await pilot.pause()
        anchor = transcript.reading_anchor()
        view.items = [
            *view.items,
            {
                "id": "new-output",
                "type": "message",
                "message": {"role": "assistant", "content": "New output"},
            },
        ]
        await app._render()
        await pilot.pause()
        assert transcript.reading_anchor() == anchor
        assert view.unread_output
        view.items = [
            {
                "id": "older-user",
                "type": "message",
                "message": {"role": "user", "content": "Earlier"},
            },
            *view.items,
        ]
        await app._render()
        await pilot.pause()
        assert transcript.reading_anchor() == anchor

        # Away from the tail a click on the floating control returns there,
        # which then gives its line back to the conversation.
        bottom = transcript.scrollable_content_region.height - 1
        assert "Jump to latest" in transcript.render_line(bottom).text
        await pilot.click(transcript, offset=(transcript.size.width - 8, bottom + 1))
        await pilot.pause()
        assert transcript.is_vertical_scroll_end
        assert not view.unread_output
        assert "Jump to latest" not in transcript.render_line(bottom).text

        # Disclosure state belongs to the Conversation and survives repainting.
        row = transcript._rows[transcript._index["tool-999"]]
        assert row.lines is not None and len(row.lines) > 1
        transcript.toggle("tool-999")
        assert "tool-999" not in view.expanded_rows
        assert len(row.lines) == 1

        # A delayed off-screen measurement runs and schedules the next batch.
        before = len(view.row_heights)
        async with asyncio.timeout(5):
            (await measurement_ticks.get()).set_result(None)
            await measurement_ticks.get()
        assert len(view.row_heights) > before


@pytest.mark.asyncio
async def test_cached_session_is_visible_while_its_authoritative_refresh_waits() -> None:
    blocked, release = asyncio.Event(), asyncio.Event()

    class DelayedServer(Server):
        delay = False

        @override
        async def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            if self.delay and method == "chat.timeline":
                blocked.set()
                await release.wait()
            return await super().rpc(method, params)

    server = DelayedServer()
    server.items = [
        {
            "id": "cached-text",
            "type": "message",
            "message": {"role": "assistant", "content": "Saved answer"},
        }
    ]
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        view = app.conversation
        assert view is not None
        app.query_one(TextArea).load_text("Keep this draft")
        server.delay = True
        worker = app._start(lambda: app.navigation.open(view))
        await blocked.wait()
        assert app.transcript.displays("cached-text")
        assert app.query_one(TextArea).text == "Keep this draft"
        release.set()
        await worker.wait()


def test_history_cache_evicts_content_without_losing_drafts_or_navigation() -> None:
    app = ConversationApp(Server())
    views = [
        Conversation(
            "main", session=f"s{i}", draft=f"draft-{i}", items=[{"id": str(i)}], cache_bytes=1
        )
        for i in range(12)
    ]
    views[-2].items = []
    views[-1].items = [{"id": str(i), "text": "東京 😀"} for i in range(21)]
    for view in views:
        app.navigation.views[view.key] = view
        app.navigation.cache_history(view)
        assert view.cache_bytes == len(json.dumps(view.items, ensure_ascii=False).encode("utf-8"))
    assert len(app.navigation.history_cache) == 8
    assert not views[0].items
    assert views[0].draft == "draft-0"
    assert app.navigation.views[views[0].key] is views[0]
    assert views[-1].items


def test_background_events_target_only_the_displayed_address() -> None:
    app = ConversationApp(Server())
    app.conversation = Conversation("coder@project", session="one")
    assert app.navigation.event_targets_view(
        {"agent_id": "coder", "project_id": "project", "session_id": "one"}
    )
    assert not app.navigation.event_targets_view(
        {"agent_id": "coder", "project_id": "other", "session_id": "one"}
    )
    assert not app.navigation.event_targets_view(
        {"agent_id": "coder", "project_id": "project", "session_id": "two"}
    )


def test_windowed_history_pages_and_reconnect_keep_the_loaded_prefix() -> None:
    def child(position: int) -> dict[str, Any]:
        return {
            "id": f"step-{position}",
            "type": "assistant_output",
            "content": str(position),
            "position": position,
        }

    def run(start: int, end: int) -> dict[str, Any]:
        items = [child(i) for i in range(start, end)]
        if start:
            items.insert(
                0, {"id": "gap", "type": "history_gap", "position": -1, "before": f"step-{start}"}
            )
        return {
            "id": "run",
            "run_id": "run",
            "type": "assistant_run",
            "window_start": start,
            "items": items,
        }

    view = Conversation("main", session="one")
    view.page({"history_generation": "g", "items": [run(8, 10)]})
    view.child_page(
        {
            "run_id": "run",
            "before": "step-8",
            "items": [
                {"id": "gap", "type": "history_gap", "position": -1, "before": "step-6"},
                child(6),
                child(7),
            ],
        }
    )
    view.event({"type": "timeline_snapshot", "run_id": "run", "sequence": 2, "items": [run(9, 11)]})
    assert [item["position"] for item in view.items[0]["items"]] == [-1, 6, 7, 8, 9, 10]
    view.event(
        {
            "type": "timeline_update",
            "run_id": "run",
            "sequence": 3,
            "base_sequence": 2,
            "windowed": True,
            "run": {"id": "run"},
            "children": [child(11)],
            "positions": {"step-6": 7, "step-7": 6},
        }
    )
    assert view.items[0]["items"][-1]["position"] == 11
    assert [item["id"] for item in view.items[0]["items"]][1:3] == ["step-7", "step-6"]
    assert view.items[0]["items"][0]["before"] == "step-7"
    assert not view.child_page({"run_id": "run", "before": "step-6", "items": [child(5)]})
    # A retry that drops the entire visible suffix requires a new snapshot.
    with pytest.raises(TimelineGapError):
        view.event(
            {
                "type": "timeline_update",
                "run_id": "run",
                "sequence": 4,
                "base_sequence": 3,
                "windowed": True,
                "remove_children": [f"step-{i}" for i in range(6, 12)],
            }
        )
    assert view.sequence == 3
    view.page({"history_generation": "other", "items": [run(10, 12)]})
    assert [item["position"] for item in view.items[0]["items"]] == [-1, 10, 11]

    for initial, end in ((60, 120), (60, 121), (60, 150), (70, 140)):
        for live in (False, True):
            view = Conversation("main", session="one")
            view.page({"items": [run(initial - 60, initial)]})
            snapshot = {"items": [run(end - 60, end)]}
            if live:
                view.event(
                    {"type": "timeline_snapshot", "run_id": "run", "sequence": 1, **snapshot}
                )
            else:
                view.page(snapshot)
            if end - initial > 60:
                assert view.child_page(
                    {
                        "run_id": "run",
                        "before": f"step-{end - 60}",
                        "items": [child(i) for i in range(end - 60)],
                    }
                )
            assert view.items[0]["items"] == [child(i) for i in range(end)]


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_failure", [False, True])
async def test_earlier_run_steps_load_when_their_gap_comes_into_view(
    initial_failure: bool,
) -> None:
    def step(position: int) -> dict[str, Any]:
        return {
            "id": f"step-{position}",
            "type": "tool_call",
            "name": "read",
            "status": "success",
            "position": position,
        }

    def gap(before: int) -> dict[str, Any]:
        return {
            "id": "run-gap",
            "type": "history_gap",
            "run_id": "run",
            "before": f"step-{before}",
            "position": -1,
        }

    class WindowedServer(Server):
        page_attempts = 0

        @override
        async def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            if method == "chat.timeline_children":
                self.calls.append((method, dict(params or {})))
                self.page_attempts += 1
                if initial_failure and self.page_attempts == 1:
                    raise ClientError("Temporary history failure")
                return {
                    "run_id": "run",
                    "before": (params or {})["before"],
                    "history_generation": "one",
                    "items": [step(0), step(1)],
                }
            return await super().rpc(method, params)

    server = WindowedServer()
    server.items = [
        {
            "id": "run",
            "type": "assistant_run",
            "run_id": "run",
            "status": "completed",
            "window_start": 2,
            "items": [gap(2), *(step(position) for position in range(2, 100))],
        }
    ]
    app = ConversationApp(server, agent_id="main", session_id="session-one")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        app.transcript.scroll_home(animate=False, immediate=True)
        await pilot.pause()
        if initial_failure:
            assert server.page_attempts >= 1
            app.transcript.scroll_end(animate=False, immediate=True)
            app.transcript.scroll_home(animate=False, immediate=True)
        for _ in range(10):
            await pilot.pause()
            if app.transcript.displays("step-0"):
                break
        pages = [params for method, params in server.calls if method == "chat.timeline_children"]
        assert [page["before"] for page in pages] == ["step-2"] * (2 if initial_failure else 1)
        assert app.transcript.displays("step-0")
        assert not app.transcript.displays("run-gap")


@pytest.mark.asyncio
async def test_expanding_a_previewed_tool_row_reads_its_whole_call() -> None:
    whole = "line\n" * 40

    class RawServer(Server):
        @override
        async def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            if method == "chat.tool_call":
                self.calls.append((method, dict(params or {})))
                return {
                    "run_id": "run",
                    "tool_id": "tool",
                    "history_generation": "one",
                    "arguments": {"path": "a.txt"},
                    "result": {"ok": True, "data": {"content": whole}},
                }
            return await super().rpc(method, params)

    server = RawServer()
    server.items = [
        {
            "id": "run",
            "type": "assistant_run",
            "run_id": "run",
            "status": "completed",
            "items": [
                {
                    "id": "tool",
                    "type": "tool_call",
                    "name": "read",
                    "status": "success",
                    "arguments": {"path": "a.txt"},
                    "result": {"ok": True, "data": {"content": "line…"}},
                    "rawTruncated": True,
                }
            ],
        }
    ]
    app = ConversationApp(server, agent_id="main", session_id="session-one")
    async with app.run_test(size=(100, 35)) as pilot:
        for _ in range(10):
            await pilot.pause()
            if app.transcript.displays("tool"):
                break
        assert not [call for call in server.calls if call[0] == "chat.tool_call"]
        app.transcript.toggle("tool")
        for _ in range(10):
            await pilot.pause()
            tool = app.conversation.items[0]["items"][0] if app.conversation else {}
            if tool.get("rawTruncated") is False:
                break
        reads = [params for method, params in server.calls if method == "chat.tool_call"]
        assert reads == [
            {
                "agent_id": "main",
                "session_id": "session-one",
                "run_id": "run",
                "tool_id": "tool",
                "history_generation": "one",
            }
        ]
        assert app.conversation is not None
        assert app.conversation.items[0]["items"][0]["result"]["data"]["content"] == whole
        for content in (whole, "replacement\n" * 40):
            whole = content
            await app.navigation.refresh(app.conversation)
            await app._render()
            for _ in range(10):
                await pilot.pause()
                if not app.transcript.rows["tool"].get("rawTruncated"):
                    break
            assert "tool" in app.conversation.expanded_rows
            assert app.transcript.rows["tool"]["result"]["data"]["content"] == whole


@pytest.mark.asyncio
async def test_double_and_triple_click_select_and_copy_a_word_and_its_paragraph() -> None:
    server = Server()
    server.items = [
        {
            "id": "answer",
            "type": "message",
            "message": {"role": "assistant", "content": "Open cli/tui/app.py now.\n\nNext."},
        }
    ]
    copied: list[str] = []

    class CopyingApp(ConversationApp):
        @override
        def copy_to_clipboard(self, text: str) -> None:
            copied.append(text)

    app = CopyingApp(server, agent_id="main", session_id="session-one")
    async with app.run_test(size=(100, 35)) as pilot:
        transcript = app.transcript
        for _ in range(10):
            await pilot.pause()
            if transcript.displays("answer"):
                break
        lines = range(transcript._offsets[-1])
        line = next(y for y in lines if "app.py" in transcript._text_line(y))
        x = transcript._text_line(line).index("app.py")
        offset = (x + transcript.styles.padding.left, line - round(transcript.scroll_y) + 1)

        await pilot.double_click(transcript, offset=offset)
        await pilot.pause()
        # A path stays whole; the sentence's full stop is not part of it.
        assert copied[-1] == "cli/tui/app.py"

        await pilot.triple_click(transcript, offset=offset)
        await pilot.pause()
        assert copied[-1] == "Open cli/tui/app.py now."
        assert copied.count("Open cli/tui/app.py now.") == 1


@pytest.mark.asyncio
async def test_transcript_paints_welcome_shell_preview_and_colored_diff_disclosure() -> None:
    server = Server()
    server.queued = []
    server.items = []
    app = ConversationApp(server, agent_id="main", session_id="session-one")
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause()
        assert app.conversation is not None
        app.conversation.overrides["model"] = "provider/\x1b[31mmodel-1\u202e"
        app.conversation.overrides["thinking_effort"] = "\x1b[1mhigh"
        app.conversation.ssh_directory = {"host": "build", "path": "/srv/\x1b[2Jrepo"}
        await app._render()
        empty_screen = "\n".join(
            app.transcript.render_line(y).text for y in range(app.transcript.size.height)
        )
        assert "vBot" in empty_screen
        assert "main" in empty_screen
        assert "model-1" in empty_screen and "repo" in empty_screen
        assert "\x1b" not in empty_screen and "\u202e" not in empty_screen

        app.conversation.items = [
            {
                "id": "run-1",
                "type": "assistant_run",
                "status": "completed",
                "items": [
                    {
                        "id": "shell-1",
                        "type": "tool_call",
                        "name": "run_shell",
                        "status": "success",
                        "display": {
                            "primary": [{"kind": "command", "value": "pytest"}],
                            "details": [{"type": "text", "label": "stdout", "text": "4 passed"}],
                        },
                    },
                    {
                        "id": "edit-1",
                        "type": "tool_call",
                        "name": "edit_file",
                        "status": "success",
                        "arguments": {"\x1b[31mcode": "old\n\x1b[2Jnew"},
                        "result": {
                            "status": "line one\n\x1b]0;bogus\x07line two"
                            + "\nnext" * 410
                            + "\nlast"
                        },
                        "display": {
                            "primary": [{"kind": "path", "value": "core/auth.py"}],
                            "facts": [
                                {"kind": "line_change", "change": "added", "value": 1},
                                {"kind": "line_change", "change": "removed", "value": 1},
                            ],
                            "details": [
                                {
                                    "type": "file_changes",
                                    "files": [
                                        {
                                            "change": "modified",
                                            "path": "core/auth.py",
                                            "hunks": [
                                                {
                                                    "old_start": 10,
                                                    "new_start": 10,
                                                    "lines": ["-old()", "+new()"],
                                                }
                                            ],
                                        }
                                    ],
                                }
                            ],
                        },
                    },
                ],
            }
        ]
        await app._render()
        await pilot.pause()

        shell_row = app.transcript._rows[app.transcript._index["shell-1"]]
        assert shell_row.lines is not None and len(shell_row.lines) == 2
        assert "⎿  4 passed" in shell_row.lines[1].text

        edit_row = app.transcript._rows[app.transcript._index["edit-1"]]
        assert edit_row.lines is not None and len(edit_row.lines) == 1
        assert "▸" in edit_row.lines[0].text

        app.transcript.toggle("edit-1")
        await pilot.pause()
        assert edit_row.lines is not None
        assert "▾" in edit_row.lines[0].text
        rendered = "\n".join(strip.text for strip in edit_row.lines)
        assert "-old()" in rendered and "+new()" in rendered
        assert "line two" in rendered and "code" in rendered
        assert "\x1b" not in rendered and "bogus" not in rendered
        # Header, the bounded detail body and the copy hint.
        assert len(edit_row.lines) == 402
        assert "last" not in rendered
        assert "last" in transcript_item_text(edit_row.item)
        add_strip = next(strip for strip in edit_row.lines if "+new()" in strip.text)
        del_strip = next(strip for strip in edit_row.lines if "-old()" in strip.text)
        assert any(seg.style == app.transcript._painter.style("diff-add") for seg in add_strip)
        assert any(seg.style == app.transcript._painter.style("diff-del") for seg in del_strip)

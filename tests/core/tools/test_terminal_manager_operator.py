"""Terminal manager: the operator's stream, controls, views, call names, and launch history."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import timedelta
from pathlib import Path
from threading import Event, get_ident
from typing import Any, override

import pytest

import core.tools._terminal_state as terminal_state
import core.tools.terminal_store as terminal_store
from core.event_stream import retained_event_size
from core.secrets.agent_secrets import SecretMasker
from core.tools._terminal_catalog import resolve_root_view
from core.tools._terminal_state import TerminalOwner, TerminalSessionView
from core.tools.terminal_manager import (
    TerminalClosedError,
    TerminalManager,
    TerminalManagerError,
    TerminalNotFoundError,
    TerminalProgramNotRunningError,
    TerminalRenderHost,
    TerminalStaleScreenError,
)
from tests.core.tools.terminal_manager_helpers import (
    TEST_ACTIVITY_QUIET_SECONDS,
    AdapterFactory,
    FakeClock,
    FakeTerminalAdapter,
    PendingTriggerService,
    eventually,
    owner,
    screen_shows,
    spawn,
    terminal_info,
)
from tests.core.tools.terminal_manager_helpers import clocked_manager as clocked_manager
from tests.core.tools.terminal_manager_helpers import default_shell as default_shell
from tests.core.tools.terminal_manager_helpers import terminal_manager as terminal_manager

Clocked = tuple[TerminalManager, AdapterFactory, PendingTriggerService, FakeClock]


async def _next_event(stream: Any) -> dict[str, Any]:
    return await asyncio.wait_for(anext(stream), timeout=1)


def _manager(adapter_factory: Any = None, **options: Any) -> TerminalManager:
    return TerminalManager(
        adapter_factory=adapter_factory or AdapterFactory(),
        render_host=TerminalRenderHost.in_process(),
        sweep_interval_seconds=3600,
        **options,
    )


@pytest.mark.asyncio
async def test_operator_stream_starts_with_ansi_snapshot_and_continues_in_sequence(
    terminal_manager: tuple[TerminalManager, AdapterFactory], tmp_path: Path
) -> None:
    manager, factory = terminal_manager
    started = await spawn(manager, tmp_path)
    adapter = factory.adapters[0]
    adapter.emit(
        "\x1b]0;Codex auth refactor\x07"
        + "".join(f"history-{index}\r\n" for index in range(40))
        + "\x1b[31mREADY>\x1b[0m "
    )
    await eventually(lambda: screen_shows(manager, started.terminal_id, "READY>"))

    stream = manager.watch_for_operator(started.terminal_id)
    ready = await anext(stream)
    assert ready["type"] == "terminal_ready"
    assert ready["terminal"]["owner"] == {
        "project_id": "project-a",
        "agent_id": "agent-a",
        "session_id": "session-a",
    }
    assert ready["terminal"]["title"] == "Codex auth refactor"
    assert "history-0" in ready["ansi"]
    assert "READY>" in ready["ansi"]
    assert "\x1b[2J" in ready["ansi"]

    adapter.emit("\x1b]0;Codex tests\x07next")
    event = await _next_event(stream)
    while event["type"] != "terminal_output":
        assert event["sequence"] > ready["sequence"]
        event = await _next_event(stream)
    assert event["data"].endswith("next")
    assert event["sequence"] > ready["sequence"]
    state_event = await _next_event(stream)
    assert state_event["type"] == "terminal_state"
    assert state_event["terminal"]["title"] == "Codex tests"
    await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entered", "left", "hidden"),
    [
        ("PS> ", "\x1b[?1049h\x1b[2J\x1b[Hnvim\x1b[?1049lPS> ", "nvim"),
        ("\x1b[?2004hTUI", "\x1b[?2004lPS> ", None),
    ],
    ids=["alternate-screen-exit", "bracketed-paste-off"],
)
async def test_operator_stream_refreshes_the_authoritative_screen_when_a_program_leaves_a_mode(
    clocked_manager: Clocked,
    tmp_path: Path,
    entered: str,
    left: str,
    hidden: str | None,
) -> None:
    manager, factory, _trigger, clock = clocked_manager
    started = await spawn(manager, tmp_path)
    adapter = factory.adapters[0]
    adapter.emit(entered)
    await eventually(lambda: terminal_info(manager, started.terminal_id).screen_revision > 0)
    stream = manager.watch_for_operator(started.terminal_id)
    ready = await anext(stream)

    adapter.emit(left)
    events = [await _next_event(stream)]
    while events[-1]["type"] != "terminal_output":
        events.append(await _next_event(stream))
    # Leaving the alternate screen refreshes at once, leaving bracketed paste
    # at the quiet boundary.
    await eventually(lambda: clock.sleeping)
    await clock.advance(TEST_ACTIVITY_QUIET_SECONDS)
    while events[-1]["type"] != "terminal_snapshot":
        events.append(await _next_event(stream))
    snapshot = events[-1]

    output = next(event for event in events if event["type"] == "terminal_output")
    assert snapshot["sequence"] == output["sequence"] + 1
    assert snapshot["sequence"] > ready["sequence"]
    assert "PS>" in snapshot["ansi"]
    if hidden is not None:
        assert hidden not in snapshot["ansi"]
    assert (await manager.read_for_operator(started.terminal_id))["bracketed_paste"] is False
    await stream.aclose()


@pytest.mark.asyncio
async def test_operator_stream_publishes_final_snapshot_before_terminal_state(
    terminal_manager: tuple[TerminalManager, AdapterFactory], tmp_path: Path
) -> None:
    manager, factory = terminal_manager
    started = await spawn(manager, tmp_path)
    stream = manager.watch_for_operator(started.terminal_id)
    ready = await anext(stream)

    factory.adapters[0].emit("final screen")
    await eventually(lambda: screen_shows(manager, started.terminal_id, "final screen"))
    factory.adapters[0].finish(0)
    # The socket can be busy sending its initial snapshot when the terminal ends.
    await eventually(lambda: terminal_info(manager, started.terminal_id).finished)
    events: list[dict[str, Any]] = []
    while not any(
        event["type"] == "terminal_state" and event["terminal"]["state"] == "exited"
        for event in events
    ):
        events.append(await _next_event(stream))

    snapshot_index = next(
        index for index, event in enumerate(events) if event["type"] == "terminal_snapshot"
    )
    exited_index = next(
        index
        for index, event in enumerate(events)
        if event["type"] == "terminal_state" and event["terminal"]["state"] == "exited"
    )
    assert snapshot_index < exited_index
    assert events[snapshot_index]["sequence"] > ready["sequence"]
    assert "final screen" in events[snapshot_index]["ansi"]
    await stream.aclose()


@pytest.mark.asyncio
async def test_terminal_snapshots_obey_byte_budget_and_reconnect(
    terminal_manager: tuple[TerminalManager, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(terminal_state, "TERMINAL_STREAM_BYTE_LIMIT", 50_000)
    manager, factory = terminal_manager
    started = await spawn(manager, tmp_path)
    terminal_id = started.terminal_id
    adapter = factory.adapters[0]
    adapter.emit("".join("x" * 70 + "\r\n" for _ in range(250)))
    # Each return from the alternate screen publishes a snapshot of history and screen.
    for _ in range(20):
        adapter.emit("\x1b[?1049h\x1b[?1049l")
    adapter.emit("\x1b[5n")
    await eventually(lambda: "\x1b[0n" in adapter.writes)

    # The retained replay window has no public reader.
    events = manager._sessions[terminal_id]._stream.events
    snapshots = [event for event in events if event["type"] == "terminal_snapshot"]
    assert 0 < len(snapshots) < 20
    assert sum(retained_event_size(event) for event in events) <= 50_000
    stream = manager.watch_for_operator(terminal_id)
    reconnected = await anext(stream)
    assert reconnected["sequence"] == events[-1]["sequence"]
    assert reconnected["ansi"] == snapshots[-1]["ansi"]
    await stream.aclose()


@pytest.mark.asyncio
async def test_operator_controls_same_live_session_and_changed_callbacks(
    terminal_manager: tuple[TerminalManager, AdapterFactory], tmp_path: Path
) -> None:
    manager, factory = terminal_manager
    changed: list[str] = []
    unsubscribe = manager.add_changed_callback(changed.append)
    started = await spawn(manager, tmp_path)
    terminal_id = started.terminal_id

    listed = manager.list_for_operator()
    assert [item["terminal_id"] for item in listed] == [terminal_id]
    assert changed == [terminal_id]

    result = await manager.send_operator_input(terminal_id, "hello\r")
    assert result["state"] == "working"
    assert factory.adapters[0].writes == ["hello\r"]

    resized = await manager.resize_for_operator(terminal_id, columns=90, rows=28)
    assert (resized["columns"], resized["rows"]) == (90, 28)
    assert factory.adapters[0].resizes == [(28, 90)]

    killed = await manager.kill_for_operator(terminal_id)
    assert killed["state"] == "exited"
    assert manager.list_for_operator()[0]["state"] == "exited"
    forgotten = await manager.forget_for_operator(terminal_id)
    assert forgotten["state"] == "exited"
    assert manager.list_for_operator() == []
    assert changed.count(terminal_id) >= 5
    unsubscribe()


@pytest.mark.asyncio
async def test_cancelling_an_admitted_resize_keeps_the_pty_and_renderer_in_sync(
    terminal_manager: tuple[TerminalManager, AdapterFactory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, factory = terminal_manager
    started = await spawn(manager, tmp_path)
    terminal_id = started.terminal_id
    adapter = factory.adapters[0]
    resize = adapter.resize
    entered, applied = asyncio.Event(), asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()

    def resize_pty(rows: int, columns: int) -> None:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(3)
        resize(rows, columns)
        loop.call_soon_threadsafe(applied.set)

    monkeypatch.setattr(adapter, "resize", resize_pty)
    resizing = asyncio.create_task(
        manager.resize(terminal_id, owner(), columns=90, rows=28, seconds=1)
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        view = await asyncio.wait_for(manager.snapshot(terminal_id, owner()), 1)
        assert (view["columns"], view["rows"]) == (started.columns, started.rows)
        resizing.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await resizing
    await asyncio.wait_for(applied.wait(), 2)

    current = manager.list_for_operator()[0]
    assert adapter.resizes == [(28, 90)]
    assert (current["rows"], current["columns"]) == (28, 90)
    adapter.emit("a" * 89 + "XY")
    await eventually(lambda: screen_shows(manager, terminal_id, "X\nY"))


@pytest.mark.asyncio
async def test_operator_read_preserves_binding_and_rejects_stale_guarded_input(
    terminal_manager: tuple[TerminalManager, AdapterFactory], tmp_path: Path
) -> None:
    manager, _factory = terminal_manager
    started = await manager.spawn(
        owner(), ["codex"], cwd=tmp_path, env=None, origin_run_id="run-live"
    )
    terminal_id = started.terminal_id
    read = await manager.read_for_operator(terminal_id)
    assert read["terminal"]["terminal_id"] == terminal_id
    assert terminal_info(manager, terminal_id).attachment == owner()
    # The read is no Agent observation: a later resize is no change from a screen
    # the Agent saw.
    await manager.resize_for_operator(terminal_id, columns=100, rows=30)
    assert "size_change" not in await manager.snapshot(terminal_id, owner())

    revision = read["terminal"]["screen_revision"]
    await manager.send_operator_input(terminal_id, "first", expected_screen_revision=revision)
    with pytest.raises(TerminalStaleScreenError):
        await manager.send_operator_input(terminal_id, "second", expected_screen_revision=revision)
    assert terminal_info(manager, terminal_id).attachment == owner()


@pytest.mark.asyncio
async def test_model_views_guard_secrets_split_by_the_terminal(tmp_path: Path) -> None:
    factory = AdapterFactory()
    raw = "synthetic-terminal-value"
    ref = "{{secret:TERMINAL_PRIVATE}}"
    long_value = "synthetic-length-" + "0123456789" * 120 + "-complete"

    def new_masker() -> SecretMasker:
        return SecretMasker(dict.fromkeys((raw, long_value), "[redacted]"), filter_references=True)

    masker = new_masker()
    manager = _manager(factory, output_masker=new_masker)
    manager.start()
    try:
        started = await manager.spawn(
            owner(),
            ["codex"],
            cwd=tmp_path,
            env=None,
            columns=40,
            rows=10,
            origin_run_id="run-live",
        )
        terminal_id = started.terminal_id
        factory.adapters[0].emit(
            "x" * 25
            + ref
            + "\r\n"
            + "y" * 29
            + raw
            + "\r\n"
            + "a\r\n" * 7
            + "\x1b[7mordinary\x1b[0m "
            + ref
            + " OK"
        )
        await eventually(lambda: screen_shows(manager, terminal_id, " OK"))
        ordinary = await manager.read_for_operator(terminal_id)
        page = await manager.read(terminal_id, start_line=0, lines=1)
        model = await manager.snapshot(terminal_id, owner())
        live = await manager.read_for_operator(terminal_id, live_masker=masker)
        assert "live_screen" not in ordinary
        assert "{{secret:TERMIN" in ordinary["scrollback"]["text"]
        assert "synthetic-t" in ordinary["screen"] + ordinary["scrollback"]["text"]
        assert "{{secret:TERMIN" not in page["scrollback"]["text"]
        for view in (model["screen"], live["live_screen"]):
            assert "PRIVATE}}" not in view.replace(ref, "")
            assert "synthetic-t" not in view and "erminal-value" not in view
            assert ref in view and " OK" in view
        assert live["screen"] == ordinary["screen"]
        for incomplete, ending in (("{{secret:STREAM_PRIV", "ATE}}"), (raw[:12], raw[12:])):
            factory.adapters[0].emit("\r\nready " + incomplete)
            await eventually(
                lambda incomplete=incomplete: screen_shows(manager, terminal_id, incomplete)
            )
            status = await manager.snapshot(terminal_id, owner())
            assert incomplete not in status["screen"]
            assert manager.acknowledge_screen(terminal_id, owner(), status["observation"])
            live = await manager.read_for_operator(terminal_id, live_masker=masker)
            assert live["screen"].endswith(incomplete)
            assert live["live_screen"].endswith("ready ")
            matched: list[str] = []
            assert (
                await manager.wait(
                    terminal_id,
                    owner(),
                    seconds=1,
                    pattern=re.compile(re.escape("ready " + incomplete)),
                    on_match=matched.append,
                )
                == "matched"
            )
            assert matched == ["ready "]
            suffix = " FINISHED" if incomplete == raw[:12] else " COMPLETE"
            factory.adapters[0].emit(ending + suffix)
            await eventually(lambda suffix=suffix: screen_shows(manager, terminal_id, suffix))
            delta = await manager.snapshot(terminal_id, owner(), incremental=True)
            assert delta["update"].text.endswith(suffix)
            # A complete value, never just its suffix, reaches the recipient's
            # Secret projection. Its permitted reference stays intact too.
            assert delta["update"].text == incomplete + ending + suffix
            if incomplete == raw[:12]:
                assert masker.mask(delta["update"].text) == "[redacted]" + suffix
            assert manager.acknowledge_screen(terminal_id, owner(), delta["observation"])
        factory.adapters[0].emit("\r\n" + long_value[:-9])
        await eventually(lambda: screen_shows(manager, terminal_id, "0123456789"))
        assert "0123456789" not in (await manager.snapshot(terminal_id, owner()))["screen"]

        token = "ghp_" + "0123456789abcdefghijklmnopqrstuvwxyz"
        # The first key wraps at column 40; a marked run breaks the second in
        # half. Inline color changes must not expose the fragments.
        for prefix, value, suffix in (
            ("wrapped ", token, "DONE1"),
            ("", token[:12] + "\x1b[7m" + token[12:] + "\x1b[27m", "DONE2"),
        ):
            factory.adapters[0].emit("\x1bc\x1b[31m" + prefix + value + " " + suffix)
            await eventually(lambda suffix=suffix: screen_shows(manager, terminal_id, suffix))
            captured = await manager.read(terminal_id)
            assert suffix in captured["screen"]
            assert token[:8] not in captured["screen"] and token[-8:] not in captured["screen"]
        # A complete marked key survives as one string for ToolRegistry's
        # capture step; styles on its row do not expose its extent.
        factory.adapters[0].emit("\x1bc\x1b[7m" + token + "\x1b[m DONE3")
        await eventually(lambda: screen_shows(manager, terminal_id, "DONE3"))
        captured = await manager.read(terminal_id)
        assert token in captured["screen"] and "\x1b" not in captured["screen"].split("\n")[0]
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_operator_input_expecting_a_program_writes_only_while_it_runs(
    tmp_path: Path,
) -> None:
    running: set[str] = {"codex"}
    probes: list[tuple[int, str]] = []

    def probe(pid: int, program: str) -> bool:
        probes.append((pid, program))
        return program in running

    factory = AdapterFactory()
    manager = _manager(factory, program_probe=probe)
    manager.start()
    try:
        started = await manager.spawn(
            owner(), ["pwsh"], cwd=tmp_path, env=None, origin_run_id="run-live"
        )
        terminal_id = started.terminal_id
        await manager.send_operator_input(
            terminal_id,
            "task",
            expected_program="codex",
            expected_screen_revision=started.screen_revision,
        )
        running.clear()
        with pytest.raises(TerminalProgramNotRunningError, match="codex is not running"):
            await manager.send_operator_input(terminal_id, "\r", expected_program="codex")
        # Input without an expected program never asks the process tree.
        await manager.send_operator_input(terminal_id, "dir\r")
        with pytest.raises(ValueError, match="expected_program"):
            await manager.send_operator_input(terminal_id, "x", expected_program=" ")
        assert factory.adapters[0].writes == ["task", "dir\r"]
        assert probes == [(factory.adapters[0].pid, "codex")] * 2
    finally:
        await manager.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("default_shell")
async def test_operator_reads_whether_each_terminal_still_runs_its_launch_program(
    tmp_path: Path,
) -> None:
    running: set[str] = {"codex"}

    def probe(pid: int, program: str) -> bool:
        return program in running

    manager = _manager(program_probe=probe)
    manager.start()
    try:
        codex = await manager.spawn_for_operator(command="codex", arguments=[], cwd=tmp_path)
        claude = await manager.spawn_for_operator(
            command="C:\\tools\\claude.cmd", arguments=[], cwd=tmp_path
        )
        # A plain shell has no launch program to check.
        await manager.spawn_for_operator(command=None, arguments=[], cwd=tmp_path)

        assert await manager.running_programs_for_operator() == {
            codex["terminal_id"]: True,
            claude["terminal_id"]: False,
        }
        await manager.kill_for_operator(codex["terminal_id"])
        assert await manager.running_programs_for_operator() == {claude["terminal_id"]: False}
    finally:
        await manager.aclose()


class ExitStatusFailsOnceAdapter(FakeTerminalAdapter):
    """A process whose exit status cannot be read the first time it ends."""

    def __init__(self) -> None:
        super().__init__()
        self.status_failures = 1

    @override
    def exit_code(self) -> int | None:
        if self.status_failures:
            self.status_failures -= 1
            raise OSError("exit status unavailable")
        return super().exit_code()


@pytest.mark.asyncio
async def test_operator_sees_a_confirmed_exit_when_its_status_cannot_be_read(
    tmp_path: Path,
) -> None:
    adapter = ExitStatusFailsOnceAdapter()
    manager = _manager(lambda *_args, **_kwargs: adapter)
    try:
        started = await spawn(manager, tmp_path)
        terminal_id = started.terminal_id
        adapter.finish(5)
        await eventually(lambda: terminal_info(manager, terminal_id).finished)
        result = manager.list_for_operator()[0]
        assert (result["state"], result["exit_code"]) == ("exited", None)
        assert adapter.closed
        with pytest.raises(TerminalClosedError):
            await manager.send_operator_input(terminal_id, "x")
        assert (await manager.kill_for_operator(terminal_id))["state"] == "exited"
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_finished_operator_history_expires_with_a_catalog_change(tmp_path: Path) -> None:
    manager = _manager(finished_session_ttl=timedelta(microseconds=1))
    try:
        changed: list[str] = []
        manager.add_changed_callback(changed.append)
        started = await spawn(manager, tmp_path)
        group_id = (await manager.create_group_for_operator("Work"))["group_id"]
        await manager.move_for_operator(started.terminal_id, group_id)
        await manager.kill_for_operator(started.terminal_id)
        changed.clear()

        async def expired() -> bool:
            await manager.sweep_finished()
            return manager.list_for_operator() == []

        await eventually(expired)
        assert changed == [started.terminal_id]
        assert manager.list_groups_for_operator()[0]["order"] == []
    finally:
        await manager.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("default_shell")
async def test_manual_launch_history_is_persistent_mru_and_deduplicated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_thread = get_ident()
    write = terminal_store.write_json_document

    def write_history(*args: Any, **kwargs: Any) -> str:
        assert get_ident() != owner_thread
        return write(*args, **kwargs)

    monkeypatch.setattr(terminal_store, "write_json_document", write_history)
    history_path = tmp_path / "terminals" / "launch-history.json"
    manager = _manager(launch_history_path=history_path, data_dir=tmp_path)
    manager.start()
    try:
        for command, arguments, workdir in [
            (None, ["-NoLogo"], "~/sites/docs"),
            (None, [], "~/sites/docs"),
            ("python", ["-m", "http.server", "8080"], "~/sites/docs"),
            ("codex", ["--profile", "work space"], "C:\\Development\\vBot"),
            ("python", ["-m", "http.server", "8080"], "~/sites/docs"),
        ]:
            await manager.spawn_for_operator(
                command=command, arguments=arguments, cwd=tmp_path, launch_workdir=workdir
            )

        history = manager.list_operator_launch_history()
        assert [entry["command"] for entry in history] == ["python", "codex", None, None]
        assert [entry["args"] for entry in history[2:]] == [[], ["-NoLogo"]]
        assert history[0]["args"] == ["-m", "http.server", "8080"]
        assert history[0]["workdir"] == "~/sites/docs"
        assert len(history[0]["id"]) == 64
        assert history_path.is_file()
    finally:
        await manager.aclose()

    reloaded = TerminalManager(
        launch_history_path=history_path, data_dir=tmp_path, adapter_factory=AdapterFactory()
    )
    assert reloaded.list_operator_launch_history() == history


async def _spawn_manual(
    manager: TerminalManager, tmp_path: Path, *, group_id: str | None = None
) -> str:
    result = await manager.spawn_for_operator(
        command=None, arguments=[], cwd=tmp_path, group_id=group_id
    )
    return str(result["terminal_id"])


@pytest.mark.asyncio
async def test_user_groups_are_unique_persistent_and_renamable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.DEBUG, logger="vbot")
    groups_path = tmp_path / "terminals" / "groups.json"
    manager = TerminalManager(
        groups_path=groups_path, data_dir=tmp_path, sweep_interval_seconds=3600
    )
    try:
        # Hold the physical save while the loop lists and renames its snapshot.
        loop = asyncio.get_running_loop()
        owner_thread = get_ident()
        writing = asyncio.Event()
        release = Event()
        writes: list[str] = []
        notifications: list[int] = []
        write = terminal_store.write_json_document

        def paused_write(path: Path, body: dict[str, Any], *args: Any, **kwargs: Any) -> str:
            assert get_ident() != owner_thread
            loop.call_soon_threadsafe(writing.set)
            assert release.wait(3)
            writes.append(body["groups"][0]["name"])
            return write(path, body, *args, **kwargs)

        monkeypatch.setattr(terminal_store, "write_json_document", paused_write)
        manager.add_changed_callback(lambda _id: notifications.append(get_ident()))
        creating = asyncio.create_task(manager.create_group_for_operator("Work"))
        try:
            await asyncio.wait_for(writing.wait(), 2)
            created = manager.list_groups_for_operator()[0]
            assert (created["kind"], created["terminal_count"]) == ("user", 0)
            assert not notifications
            creating.cancel()
            renaming = asyncio.create_task(
                manager.rename_group_for_operator(created["group_id"], "Dev")
            )
            await asyncio.sleep(0)
            assert manager.list_groups_for_operator()[0]["name"] == "Dev"
            assert not creating.done() and not renaming.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await creating
        renamed = await renaming
        assert writes == ["Work", "Dev"]
        assert notifications == [owner_thread, owner_thread]
        with pytest.raises(TerminalManagerError, match="already exists"):
            await manager.create_group_for_operator("dev")
        assert renamed["name"] == "Dev"
        assert groups_path.is_file()
    finally:
        await manager.aclose()
    # Group names are user text; the log names groups by their ids only.
    messages = [record.getMessage() for record in caplog.records]
    assert any(created["group_id"] in message for message in messages)
    assert not any("Work" in message or "Dev" in message for message in messages)

    reloaded = TerminalManager(
        groups_path=groups_path, data_dir=tmp_path, sweep_interval_seconds=3600
    )
    try:
        groups = reloaded.list_groups_for_operator()
        assert [(group["name"], group["kind"]) for group in groups] == [("Dev", "user")]
    finally:
        await reloaded.aclose()


def _conversations(titles: dict[str, str], parents: dict[str, str]) -> Any:
    """A Session view resolver: *parents* maps a Sub-Agent Session to its parent."""

    def resolve(scope: TerminalOwner) -> TerminalSessionView:
        return resolve_root_view(
            scope,
            lambda item: (
                TerminalOwner(item.project_id, item.agent_id, parents[item.session_id])
                if item.session_id in parents
                else None
            ),
            lambda item: titles.get(item.session_id),
        )

    return resolve


async def _spawn_agent(manager: TerminalManager, tmp_path: Path, session_id: str) -> str:
    started = await manager.spawn(
        owner(session_id),
        ["fake-tui"],
        cwd=tmp_path,
        env=None,
        columns=120,
        rows=32,
        origin_run_id="run-a",
    )
    return started.terminal_id


@pytest.mark.asyncio
async def test_terminals_show_under_their_conversation_or_the_operators_own(
    tmp_path: Path,
) -> None:
    titles = {"root": "Fix login"}
    manager = _manager(session_view=_conversations(titles, {"child": "root"}))
    manager.start()
    try:
        group = await manager.create_group_for_operator("Work")
        in_root = await _spawn_agent(manager, tmp_path, "root")
        in_child = await _spawn_agent(manager, tmp_path, "child")
        manual = await _spawn_manual(manager, tmp_path)
        grouped = await _spawn_manual(manager, tmp_path, group_id=group["group_id"])
        await manager.kill_for_operator(in_child)

        conversation = "session:project-a/agent-a/root"
        by_id = {item["terminal_id"]: item for item in manager.list_for_operator()}
        assert {terminal_id: by_id[terminal_id]["group_id"] for terminal_id in by_id} == {
            in_root: conversation,
            # A finished Terminal stays in its view.
            in_child: conversation,
            manual: "auto:manual",
            grouped: group["group_id"],
        }
        views = [
            (item["group_id"], item["kind"], item["name"], item["terminal_count"])
            for item in manager.list_groups_for_operator()
        ]
        assert views == [
            (conversation, "session", "Fix login", 2),
            (group["group_id"], "user", "Work", 1),
            ("auto:manual", "manual", None, 1),
        ]
        session_view = manager.list_groups_for_operator()[0]
        assert (session_view["live_count"], session_view["session"]["session_id"]) == (1, "root")

        titles["root"] = "Fix the login form"
        manager.forget_session_views()
        assert manager.list_groups_for_operator()[0]["name"] == "Fix the login form"
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_call_names_are_unique_first_names_that_avoid_agent_names(tmp_path: Path) -> None:
    manager = _manager(reserved_call_names=lambda: ["anna", "Coder"])
    manager.start()
    try:
        first = await _spawn_manual(manager, tmp_path)
        second = await _spawn_manual(manager, tmp_path)
        names = {item["terminal_id"]: item["call_name"] for item in manager.list_for_operator()}
        assert (names[first], names[second]) == ("Ben", "Clara")

        await manager.kill_for_operator(first)
        # A finished Terminal keeps its name until it is forgotten.
        third = await _spawn_manual(manager, tmp_path)
        await manager.forget_for_operator(first)
        fourth = await _spawn_manual(manager, tmp_path)
        names = {item["terminal_id"]: item["call_name"] for item in manager.list_for_operator()}
        assert (names[third], names[fourth]) == ("David", "Ben")
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_a_pin_moves_a_terminal_to_another_view_until_it_is_lifted(
    tmp_path: Path,
) -> None:
    manager = _manager(session_view=_conversations({}, {}))
    manager.start()
    try:
        group_id = (await manager.create_group_for_operator("Work"))["group_id"]
        terminal_id = await _spawn_agent(manager, tmp_path, "root")
        home = "session:project-a/agent-a/root"

        moved = await manager.move_for_operator(terminal_id, group_id)
        assert (moved["group_id"], moved["home_group_id"], moved["pinned"]) == (
            group_id,
            home,
            True,
        )
        assert manager.list_groups_for_operator()[0]["order"] == [terminal_id]
        other = "session:project-a/agent-a/other"
        existing = await _spawn_agent(manager, tmp_path, "other")
        assert (await manager.move_for_operator(terminal_id, other))["group_id"] == other
        assert [item["terminal_id"] for item in manager.list_for_operator()] == [
            existing,
            terminal_id,
        ]
        orders = {group["group_id"]: group["order"] for group in manager.list_groups_for_operator()}
        assert orders == {other: [existing, terminal_id], group_id: []}

        lifted = await manager.move_for_operator(terminal_id, None)
        assert (lifted["group_id"], lifted["pinned"]) == (home, False)
        orders = {group["group_id"]: group["order"] for group in manager.list_groups_for_operator()}
        assert orders[other] == [existing]
        with pytest.raises(TerminalNotFoundError):
            await manager.move_for_operator(terminal_id, "grp_missing")
        with pytest.raises(TerminalNotFoundError):
            await manager.move_for_operator(terminal_id, "auto:manual")
    finally:
        await manager.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("remove", ["unpin", "forget"])
async def test_group_order_is_persisted_and_new_terminals_append(
    tmp_path: Path, remove: str
) -> None:
    groups_path = tmp_path / "terminals" / "groups.json"
    manager = _manager(groups_path=groups_path, data_dir=tmp_path)
    manager.start()
    try:
        group_id = (await manager.create_group_for_operator("Work"))["group_id"]
        first = await _spawn_manual(manager, tmp_path, group_id=group_id)
        second = await _spawn_manual(manager, tmp_path, group_id=group_id)

        await manager.set_group_order_for_operator(group_id, [second, first])
        assert [item["terminal_id"] for item in manager.list_for_operator()] == [second, first]

        third = await _spawn_manual(manager, tmp_path, group_id=group_id)
        listed = [item["terminal_id"] for item in manager.list_for_operator()]
        assert listed == [second, first, third]

        with pytest.raises(TerminalManagerError, match="do not belong"):
            await manager.set_group_order_for_operator(group_id, ["other-terminal"])
        if remove == "unpin":
            await manager.move_for_operator(third, None)
        else:
            await manager.kill_for_operator(third)
            await manager.forget_for_operator(third)
        assert manager.list_groups_for_operator()[0]["order"] == [second, first]
    finally:
        await manager.aclose()

    reloaded = TerminalManager(
        groups_path=groups_path, data_dir=tmp_path, sweep_interval_seconds=3600
    )
    assert reloaded.list_groups_for_operator()[0]["order"] == [second, first]


@pytest.mark.asyncio
async def test_deleting_a_group_returns_its_terminals_to_their_views_and_stops_none(
    terminal_manager: tuple[TerminalManager, AdapterFactory], tmp_path: Path
) -> None:
    manager, _factory = terminal_manager
    group_id = (await manager.create_group_for_operator("Work"))["group_id"]
    first = await _spawn_manual(manager, tmp_path, group_id=group_id)
    second = await _spawn_manual(manager, tmp_path, group_id=group_id)
    outsider = await _spawn_manual(manager, tmp_path)

    result = await manager.delete_group_for_operator(group_id)
    assert result["terminals_moved"] == 2
    assert group_id not in {item["group_id"] for item in manager.list_groups_for_operator()}

    by_id = {summary["terminal_id"]: summary for summary in manager.list_for_operator()}
    assert [(by_id[item]["state"], by_id[item]["group_id"]) for item in (first, second)] == [
        ("ready", "auto:manual"),
        ("ready", "auto:manual"),
    ]
    assert by_id[outsider]["group_id"] == "auto:manual"
    with pytest.raises(TerminalNotFoundError):
        await manager.delete_group_for_operator(group_id)


@pytest.mark.asyncio
async def test_group_delete_cannot_expose_a_duplicate_after_restart(tmp_path: Path) -> None:
    path = tmp_path / "groups.json"
    group = {"id": "grp_one", "name": "Work", "created_at": "2026-01-01T00:00:00Z", "order": []}
    original = json.dumps({"format_version": 1, "groups": [group, {**group, "name": "Other"}]})
    path.write_text(original, encoding="utf-8")
    manager = _manager(groups_path=path, data_dir=tmp_path)
    try:
        with pytest.raises(TerminalManagerError):
            await manager.delete_group_for_operator("grp_one")
        assert [row["name"] for row in manager.list_groups_for_operator()] == ["Work"]
        assert path.read_text(encoding="utf-8") == original
    finally:
        await manager.aclose()

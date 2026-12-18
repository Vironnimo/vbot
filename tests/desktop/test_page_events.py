"""Live voice requests, Voice pushes, Session requests and state pushes into the page."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import pytest

from desktop.page_events import (
    MAX_PENDING_VOICE_EVENTS,
    PageEventDispatcher,
    computer_sharing_push_script,
    dictation_push_script,
    live_request_script,
    open_session_script,
    restart_request_script,
    update_push_script,
    voice_push_script,
)


class FakeWindow:
    """pywebview window double; ``block`` holds every ``evaluate_js`` until set."""

    def __init__(self, result: Any = True, *, block: threading.Event | None = None) -> None:
        self.result = result
        self.block = block
        self.scripts: list[str] = []
        self.direct_scripts: list[str] = []
        self.threads: list[threading.Thread] = []
        self.started = threading.Event()
        self.delivered = threading.Event()

    def run_js(self, script: str) -> Any:
        self.direct_scripts.append(script)
        return self.evaluate_js(script)

    def evaluate_js(self, script: str) -> Any:
        self.threads.append(threading.current_thread())
        self.started.set()
        if self.block is not None:
            assert self.block.wait(timeout=5)
        self.scripts.append(script)
        self.delivered.set()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _request_detail(script: str) -> dict[str, str]:
    start = script.index("detail: ") + len("detail: ")
    detail: dict[str, str] = json.loads(script[start : script.index("}", start) + 1])
    return detail


def _voice_detail(script: str) -> dict[str, Any]:
    start = script.index("detail: ") + len("detail: ")
    assert script.endswith("}))")
    detail: dict[str, Any] = json.loads(script[start:-3])
    return detail


# Deliveries are FIFO, so a delivered sentinel proves nothing else is still coming.
SENTINEL = {"sequence": 99, "kind": "sent"}


def _wait_until(condition: Callable[[], bool], timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.005)


@pytest.fixture
def dispatchers() -> Any:
    created: list[PageEventDispatcher] = []

    def create(**kwargs: Any) -> PageEventDispatcher:
        dispatcher = PageEventDispatcher(**kwargs)
        created.append(dispatcher)
        return dispatcher

    yield create
    for dispatcher in created:
        dispatcher.close()


# -- Scripts -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "event", "detail"),
    [
        (
            live_request_script("toggle", "hotkey"),
            "vbot-desktop-live",
            {"action": "toggle", "source": "hotkey"},
        ),
        (
            open_session_script("builder@project", "session-1"),
            "vbot-desktop-open-session",
            {"agent": "builder@project", "session": "session-1"},
        ),
        (restart_request_script("update"), "vbot-desktop-restart", {"reason": "update"}),
    ],
    ids=["live", "open-session", "restart"],
)
def test_request_scripts_dispatch_a_cancelable_event_and_report_handling(
    script: str, event: str, detail: dict[str, str]
) -> None:
    assert script.startswith(f'!window.dispatchEvent(new CustomEvent("{event}", ')
    assert "cancelable: true" in script
    assert _request_detail(script) == detail


def test_voice_script_dispatches_the_detail_as_json() -> None:
    detail = {"type": "event", "event": {"sequence": 3, "kind": "sent", "note": "</script>"}}

    script = voice_push_script(detail)

    assert script.startswith('window.dispatchEvent(new CustomEvent("vbot-desktop-voice", ')
    assert _voice_detail(script) == detail
    # A delayed command result is visible only on its server's origin.
    assert voice_push_script(detail, origin="https://one.test") == (
        'window.location.origin === "https://one.test" && ' + script
    )


# -- Live voice requests ---------------------------------------------------------


def test_live_request_is_delivered_on_a_background_thread(dispatchers: Any) -> None:
    window = FakeWindow()
    dispatcher = dispatchers()
    dispatcher.attach_window(window)

    dispatcher.request_live("start", "wakeword", origin="https://test.example")

    assert window.delivered.wait(timeout=2)
    assert window.threads[0] is not threading.current_thread()
    assert window.threads[0].name == "vbot-desktop-page-events"
    assert window.threads[0].daemon is True
    assert _request_detail(window.scripts[0]) == {"action": "start", "source": "wakeword"}


def test_live_requests_never_block_the_producer_and_drop_excess(dispatchers: Any) -> None:
    release = threading.Event()
    window = FakeWindow(block=release)
    dispatcher = dispatchers()
    dispatcher.attach_window(window)
    dispatcher.request_live("toggle", "hotkey", origin="https://test.example")
    assert window.started.wait(timeout=2)

    # The page is still busy with the first request: the producer returns at
    # once, four requests wait, and the rest are dropped.
    for _ in range(10):
        dispatcher.request_live("toggle", "hotkey", origin="https://test.example")
    dispatcher.publish_event(SENTINEL, origin="https://test.example")
    release.set()

    _wait_until(lambda: len(window.scripts) == 6)
    assert sum("vbot-desktop-live" in script for script in window.scripts) == 5
    assert _voice_detail(window.scripts[-1])["event"] == SENTINEL


def test_stale_live_requests_are_dropped(dispatchers: Any) -> None:
    now = [100.0]
    release = threading.Event()
    window = FakeWindow(block=release)
    dispatcher = dispatchers(clock=lambda: now[0])
    dispatcher.attach_window(window)
    dispatcher.request_live("start", "wakeword", origin="https://test.example")
    assert window.started.wait(timeout=2)
    dispatcher.request_live(
        "toggle", "hotkey", origin="https://test.example"
    )  # waits, then goes stale
    now[0] += 30.0
    dispatcher.request_live("start", "wakeword", origin="https://test.example")  # fresh
    release.set()

    _wait_until(lambda: len(window.scripts) == 2)
    assert [_request_detail(script) for script in window.scripts] == [
        {"action": "start", "source": "wakeword"},
        {"action": "start", "source": "wakeword"},
    ]


@pytest.mark.parametrize(("action", "source"), [("stop", "hotkey"), ("start", "button")])
def test_invalid_live_requests_are_ignored(dispatchers: Any, action: str, source: str) -> None:
    window = FakeWindow()
    dispatcher = dispatchers()
    dispatcher.attach_window(window)

    dispatcher.request_live(action, source, origin="https://test.example")
    dispatcher.publish_event(SENTINEL, origin="https://test.example")

    _wait_until(lambda: len(window.scripts) == 1)
    assert _voice_detail(window.scripts[0])["event"] == SENTINEL


def test_missing_window_and_unhandled_page_are_only_logged(
    dispatchers: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="vbot.desktop.page_events")
    without_window = dispatchers()
    without_window.request_live("start", "wakeword", origin="https://test.example")
    window = FakeWindow(result=False)
    unhandled = dispatchers()
    unhandled.attach_window(window)
    unhandled.request_live("toggle", "hotkey", origin="https://test.example")

    def logged(fragment: str) -> bool:
        return any(fragment in record.getMessage() for record in caplog.records)

    _wait_until(lambda: logged("no window is attached") and logged("not handled by the page"))


def test_page_errors_do_not_stop_delivery(dispatchers: Any) -> None:
    window = FakeWindow(result=RuntimeError("page gone"))
    dispatcher = dispatchers()
    dispatcher.attach_window(window)

    dispatcher.request_live("start", "wakeword", origin="https://test.example")
    dispatcher.publish_event({"sequence": 1, "kind": "detected"}, origin="https://test.example")
    _wait_until(lambda: len(window.scripts) == 2)
    window.result = True
    dispatcher.request_live("toggle", "hotkey", origin="https://test.example")

    _wait_until(lambda: len(window.scripts) == 3)


def test_pushes_after_close_are_ignored(dispatchers: Any) -> None:
    window = FakeWindow()
    dispatcher = dispatchers()
    dispatcher.attach_window(window)
    dispatcher.close()

    dispatcher.request_live("start", "wakeword", origin="https://test.example")
    dispatcher.request_open_session("builder", "session-1", origin="https://test.example")
    dispatcher.publish_status({"sequence": 1}, origin="https://test.example")
    dispatcher.publish_event({"sequence": 2, "kind": "detected"}, origin="https://test.example")

    # Nothing can arrive to wait for, so a short bounded wait proves no delivery thread started.
    assert not window.started.wait(timeout=0.05)
    assert window.scripts == []


# -- Session requests ----------------------------------------------------------------


def test_a_waiting_session_request_is_replaced_by_the_newest(dispatchers: Any) -> None:
    release = threading.Event()
    window = FakeWindow(block=release)
    dispatcher = dispatchers()
    dispatcher.attach_window(window)
    dispatcher.request_open_session("builder", "session-1", origin="https://test.example")
    assert window.started.wait(timeout=2)

    replaced = dispatcher.request_open_session(
        "builder", "session-2", origin="https://test.example"
    )
    dispatcher.publish_event({"sequence": 1, "kind": "detected"}, origin="https://test.example")
    newest = dispatcher.request_open_session(
        "reviewer@project", "session-3", origin="https://next.test"
    )
    dispatcher.request_open_session(
        "", "session-4", origin="https://test.example"
    )  # invalid: ignored
    release.set()

    _wait_until(lambda: len(window.scripts) == 3)
    assert not replaced.result(timeout=1)
    assert newest.result(timeout=1)
    assert window.direct_scripts == window.scripts
    assert window.scripts[0].startswith('window.location.origin === "https://test.example"')
    assert window.scripts[1].startswith('window.location.origin === "https://next.test"')
    # The waiting request keeps its place in the queue but opens the newest Session.
    assert [
        _request_detail(script) for script in window.scripts if "vbot-desktop-open" in script
    ] == [
        {"agent": "builder", "session": "session-1"},
        {"agent": "reviewer@project", "session": "session-3"},
    ]
    assert "vbot-desktop-voice" in window.scripts[-1]


@pytest.mark.parametrize("close", [False, True], ids=["deliver", "discard"])
def test_popup_delivers_only_the_latest_waiting_snapshot_until_closed(
    dispatchers: Any, close: bool
) -> None:
    release = threading.Event()
    window = FakeWindow(block=release)
    dispatcher = dispatchers()
    dispatcher.attach_window(window)
    with patch.object(threading.Thread, "start", side_effect=RuntimeError):
        dispatcher.publish_quick_chat({"version": 0}, "https://test.example")
    dispatcher.publish_quick_chat({"version": 1}, "https://test.example")
    assert window.started.wait(1)
    dispatcher.publish_quick_chat({"version": 2}, "https://test.example")
    dispatcher.publish_quick_chat({"version": 3}, "https://next.example")
    if close:
        dispatcher.close(wait=False)
    release.set()
    if close:
        window.threads[0].join(1)
        assert not window.threads[0].is_alive()
        assert len(window.direct_scripts) == 1
    else:
        _wait_until(lambda: len(window.scripts) == 2)
        assert window.direct_scripts == window.scripts
        assert window.scripts[-1].startswith('window.location.origin === "https://next.example"')
        assert '"vbot-quick-chat"' in window.scripts[-1]
        assert [_voice_detail(script)["version"] for script in window.scripts] == [1, 3]


# -- Voice pushes ------------------------------------------------------------------


def test_voice_pushes_keep_their_order(dispatchers: Any) -> None:
    window = FakeWindow()
    dispatcher = dispatchers()
    dispatcher.attach_window(window)

    dispatcher.publish_event({"sequence": 1, "kind": "detected"}, origin="https://test.example")
    dispatcher.publish_status({"sequence": 2, "state": "listening"}, origin="https://test.example")
    dispatcher.publish_event(
        {"sequence": 3, "kind": "recording_started"}, origin="https://test.example"
    )
    dispatcher.publish_event(
        {"sequence": 4, "kind": "wakeword_completed", "message": "state:on"},
        origin="https://home.test",
    )

    _wait_until(lambda: len(window.scripts) == 4)
    assert window.direct_scripts == window.scripts
    assert window.direct_scripts[-1].startswith(
        'window.location.origin === "https://home.test" && '
    )
    assert [_voice_detail(script) for script in window.scripts[:-1]] == [
        {"type": "event", "event": {"sequence": 1, "kind": "detected"}},
        {"type": "status", "status": {"sequence": 2, "state": "listening"}},
        {"type": "event", "event": {"sequence": 3, "kind": "recording_started"}},
    ]


def test_a_waiting_status_is_replaced_by_the_newest_snapshot(dispatchers: Any) -> None:
    release = threading.Event()
    window = FakeWindow(block=release)
    dispatcher = dispatchers()
    dispatcher.attach_window(window)
    dispatcher.publish_status({"sequence": 1}, origin="https://test.example")
    assert window.started.wait(timeout=2)

    dispatcher.publish_status({"sequence": 2}, origin="https://test.example")
    dispatcher.publish_event({"sequence": 3, "kind": "detected"}, origin="https://test.example")
    dispatcher.publish_status({"sequence": 4}, origin="https://next.example")
    dispatcher.publish_event(SENTINEL, origin="https://test.example")
    release.set()

    _wait_until(lambda: len(window.scripts) == 4)
    assert window.scripts[2].startswith('window.location.origin === "https://next.example"')
    assert [_voice_detail(script) for script in window.scripts] == [
        {"type": "status", "status": {"sequence": 1}},
        {"type": "event", "event": {"sequence": 3, "kind": "detected"}},
        {"type": "status", "status": {"sequence": 4}},
        {"type": "event", "event": SENTINEL},
    ]


def test_waiting_events_are_bounded_by_dropping_the_oldest(dispatchers: Any) -> None:
    release = threading.Event()
    window = FakeWindow(block=release)
    dispatcher = dispatchers()
    dispatcher.attach_window(window)
    dispatcher.publish_event({"sequence": 0, "kind": "detected"}, origin="https://test.example")
    assert window.started.wait(timeout=2)

    for sequence in range(1, MAX_PENDING_VOICE_EVENTS + 11):
        dispatcher.publish_event(
            {"sequence": sequence, "kind": "detected"}, origin="https://test.example"
        )
    dispatcher.request_live("start", "wakeword", origin="https://test.example")
    release.set()

    _wait_until(lambda: len(window.scripts) == MAX_PENDING_VOICE_EVENTS + 2)
    sequences = [
        _voice_detail(script)["event"]["sequence"]
        for script in window.scripts
        if "vbot-desktop-voice" in script
    ]
    # The first was in flight; the ten oldest waiting events were dropped.
    assert sequences == [0, *range(11, MAX_PENDING_VOICE_EVENTS + 11)]
    assert "vbot-desktop-live" in window.scripts[-1]


def test_an_unserializable_push_is_dropped_and_delivery_continues(
    dispatchers: Any, caplog: pytest.LogCaptureFixture
) -> None:
    window = FakeWindow()
    dispatcher = dispatchers()
    dispatcher.attach_window(window)

    with caplog.at_level(logging.ERROR, logger="vbot.desktop.page_events"):
        dispatcher.publish_event(
            {"sequence": 1, "kind": "detected", "bad": object()}, origin="https://test.example"
        )
        dispatcher.publish_event({"sequence": 2, "kind": "sent"}, origin="https://test.example")
        _wait_until(lambda: len(window.scripts) == 1)

    assert _voice_detail(window.scripts[0])["event"]["sequence"] == 2
    assert "not serializable" in caplog.text


def test_close_stops_the_delivery_thread(dispatchers: Any) -> None:
    window = FakeWindow()
    dispatcher = dispatchers()
    dispatcher.attach_window(window)
    dispatcher.publish_status({"sequence": 1}, origin="https://test.example")
    assert window.delivered.wait(timeout=2)
    thread = window.threads[0]

    dispatcher.close()

    assert not thread.is_alive()


# -- Update restart and dictation state -------------------------------------------

UPDATE_STATES = [
    {"pending": True, "restarting": False, "failed": False},
    {"pending": True, "restarting": True, "failed": False},
    {"pending": True, "restarting": False, "failed": True},
]


@pytest.mark.parametrize(
    ("publish", "values", "script"),
    [
        ("publish_update", UPDATE_STATES, update_push_script),
        ("publish_dictation", [True, True, False], dictation_push_script),
        (
            "publish_computer_sharing",
            [
                {"server_url": "https://one.test/", "connected": ready}
                for ready in (True, False, True)
            ],
            computer_sharing_push_script,
        ),
    ],
    ids=["update", "dictation", "computer-sharing"],
)
def test_a_state_push_keeps_only_the_newest_waiting_value(
    dispatchers: Any, publish: str, values: list[Any], script: Callable[[Any], str]
) -> None:
    release = threading.Event()
    window = FakeWindow(block=release)
    dispatcher = dispatchers()
    dispatcher.attach_window(window)
    getattr(dispatcher, publish)(values[0])
    assert window.started.wait(timeout=2)

    getattr(dispatcher, publish)(values[1])
    getattr(dispatcher, publish)(values[2])
    release.set()

    scripts = window.direct_scripts if publish == "publish_computer_sharing" else window.scripts
    _wait_until(lambda: len(scripts) == 2)
    assert scripts == [script(values[0]), script(values[2])]
    if publish == "publish_computer_sharing":
        assert all(
            text.startswith('window.location.origin === "https://one.test"') for text in scripts
        )


def test_the_dictation_script_dispatches_the_recording_state() -> None:
    assert _voice_detail(dictation_push_script(True)) == {"recording": True}
    assert '"vbot-desktop-dictation"' in dictation_push_script(False)


@pytest.mark.parametrize(
    ("result", "attached", "handled"),
    [
        (True, True, True),
        (False, True, False),
        (RuntimeError("closing"), True, False),
        (True, False, False),
    ],
    ids=["page-takes-it", "no-handler", "page-fails", "no-window"],
)
def test_a_restart_request_reports_whether_the_page_took_it(
    dispatchers: Any, result: Any, attached: bool, handled: bool
) -> None:
    window = FakeWindow(result)
    dispatcher = dispatchers()
    if attached:
        dispatcher.attach_window(window)
    answers: list[bool] = []

    if attached and handled:
        with patch.object(threading.Thread, "start", side_effect=RuntimeError):
            dispatcher.request_restart(answers.append)
        assert answers == [False]
        answers.clear()
    dispatcher.request_restart(answers.append)

    _wait_until(lambda: answers != [])
    assert answers == [handled]

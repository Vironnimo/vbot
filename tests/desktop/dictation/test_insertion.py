"""Placing dictated text: paste into the original window, otherwise leave it in the clipboard."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field

import pytest

from desktop.dictation.insertion import (
    INSERT_CANCELLED,
    INSERT_CLIPBOARD,
    INSERT_FAILED,
    INSERT_PASTED,
    MODIFIER_RELEASE_TIMEOUT_SECONDS,
    ClipboardTextInserter,
)

TARGET = 7


@dataclass
class FakeHost:
    """Win32 host double: one clipboard, one focused window, scripted key state."""

    clipboard: str = "previous"
    foreground: int = TARGET
    reachable: bool = True
    modifier_polls: int = 0
    paste_accepted: bool = True
    sequence: int = 1
    clipboard_busy: bool = False
    pastes: int = 0
    events: list[str] = field(default_factory=list)

    def foreground_window(self) -> int:
        return self.foreground

    def can_send_input_to(self, window: int) -> bool:
        return self.reachable

    def modifier_held(self) -> bool:
        if self.modifier_polls > 0:
            self.modifier_polls -= 1
            return True
        return False

    def send_paste(self) -> bool:
        self.pastes += 1
        self.events.append(f"paste:{self.clipboard}")
        return self.paste_accepted

    def clipboard_sequence(self) -> int:
        return self.sequence

    def read_clipboard_snapshot(self) -> tuple[str, int]:
        return self.clipboard, self.sequence

    def write_clipboard_text(
        self, text: str, *, expected_sequence: int | None = None
    ) -> int | None:
        if self.clipboard_busy:
            raise OSError("clipboard busy")
        if expected_sequence is not None and expected_sequence != self.sequence:
            return None
        self.clipboard = text
        self.sequence += 1
        return self.sequence


class Scheduler:
    def __init__(self) -> None:
        self.pending: list[tuple[float, Callable[[], None]]] = []

    def __call__(self, delay: float, action: Callable[[], None]) -> None:
        self.pending.append((delay, action))

    def run(self) -> None:
        for _delay, action in self.pending:
            action()


class Clock:
    def __init__(self, on_wait: Callable[[], None] | None = None) -> None:
        self.now = 0.0
        self.on_wait = on_wait

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.on_wait is not None:
            action, self.on_wait = self.on_wait, None
            action()


def _inserter(
    host: FakeHost, scheduler: Scheduler, *, on_wait: Callable[[], None] | None = None
) -> ClipboardTextInserter:
    clock = Clock(on_wait)
    return ClipboardTextInserter(host, clock=clock, sleep=clock.sleep, schedule=scheduler)


@pytest.mark.parametrize(
    "copied_at",
    [
        "never",
        "initially-empty",
        "while-waiting",
        "after-paste",
        "while-opening-for-restore",
        "two-pastes-no-copy",
        "between-pastes",
    ],
)
def test_a_paste_restores_the_previous_text_unless_something_new_was_copied(
    copied_at: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = "" if copied_at == "initially-empty" else "previous"
    host, scheduler = FakeHost(modifier_polls=3, clipboard=previous), Scheduler()
    write = host.write_clipboard_text

    def copy_during_wait() -> None:
        if copied_at == "while-waiting":
            host.write_clipboard_text("copied by the user")

    if copied_at == "while-opening-for-restore":

        def copy_before_restore(text: str, *, expected_sequence: int) -> int | None:
            if text == "previous":
                write("copied by the user")
            return write(text, expected_sequence=expected_sequence)

        monkeypatch.setattr(host, "write_clipboard_text", copy_before_restore)

    inserter = _inserter(host, scheduler, on_wait=copy_during_wait)
    assert inserter.insert("Hallo Welt", TARGET, cancel=threading.Event()) == INSERT_PASTED
    assert host.events == ["paste:Hallo Welt"]
    if copied_at in {"after-paste", "between-pastes"}:
        host.write_clipboard_text("copied by the user")
    if copied_at in {"two-pastes-no-copy", "between-pastes"}:
        assert inserter.insert("Second", TARGET, cancel=threading.Event()) == INSERT_PASTED
        assert host.events == ["paste:Hallo Welt", "paste:Second"]
        _, first_restore = scheduler.pending.pop(0)
        first_restore()
        assert host.clipboard == "Second"
    scheduler.run()

    assert host.clipboard == (
        previous
        if copied_at in {"never", "initially-empty", "two-pastes-no-copy"}
        else "copied by the user"
    )


@pytest.mark.parametrize(
    ("setup", "during_wait"),
    [
        (lambda host: setattr(host, "foreground", 9), False),
        (lambda host: setattr(host, "foreground", 0), False),
        (lambda host: setattr(host, "reachable", False), False),
        (lambda host: setattr(host, "paste_accepted", False), False),
        (
            lambda host: setattr(
                host, "modifier_polls", round(MODIFIER_RELEASE_TIMEOUT_SECONDS / 0.02) + 5
            ),
            False,
        ),
        (lambda host: setattr(host, "foreground", 9), True),
        (lambda host: setattr(host, "foreground", 0), True),
    ],
    ids=[
        "focus-moved",
        "no-focus",
        "elevated",
        "paste-refused",
        "modifier-held",
        "focus-moved-during-wait",
        "focus-lost-during-wait",
    ],
)
def test_without_a_safe_paste_the_text_stays_in_the_clipboard(
    setup: Callable[[FakeHost], None],
    during_wait: bool,
) -> None:
    host, scheduler = FakeHost(), Scheduler()
    if during_wait:
        host.modifier_polls = 1
    else:
        setup(host)

    outcome = _inserter(
        host, scheduler, on_wait=(lambda: setup(host)) if during_wait else None
    ).insert("Hallo Welt", TARGET, cancel=threading.Event())

    assert outcome == INSERT_CLIPBOARD
    assert host.clipboard == "Hallo Welt"
    assert scheduler.pending == []
    assert host.pastes <= 1  # only a refused paste was attempted
    if during_wait:
        assert host.pastes == 0


def test_a_clipboard_that_cannot_be_written_fails_the_insert() -> None:
    host = FakeHost(clipboard_busy=True)

    assert (
        _inserter(host, Scheduler()).insert("Hallo", TARGET, cancel=threading.Event())
        == INSERT_FAILED
    )
    assert host.pastes == 0


def test_a_modifier_pressed_while_publishing_the_transcript_prevents_paste(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, scheduler = FakeHost(), Scheduler()
    write = host.write_clipboard_text

    def publish(text: str, *, expected_sequence: int) -> int | None:
        host.modifier_polls = 1
        return write(text, expected_sequence=expected_sequence)

    monkeypatch.setattr(host, "write_clipboard_text", publish)
    assert (
        _inserter(host, scheduler).insert("hello", TARGET, cancel=threading.Event())
        == INSERT_CLIPBOARD
    )
    assert host.clipboard == "hello"
    assert host.pastes == 0
    assert scheduler.pending == []


@pytest.mark.parametrize(
    "copied_at", ["failed-snapshot", "before-publishing", "after-publishing", "modifier-check"]
)
def test_a_copy_around_publication_is_preserved_and_not_pasted(
    copied_at: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, scheduler = FakeHost(), Scheduler()
    write = host.write_clipboard_text

    if copied_at == "failed-snapshot":

        def busy_snapshot() -> tuple[str, int]:
            write("new copy")
            raise OSError("clipboard busy")

        monkeypatch.setattr(host, "read_clipboard_snapshot", busy_snapshot)

    def publish(text: str, *, expected_sequence: int) -> int | None:
        if copied_at == "before-publishing":
            write("new copy")
        sequence = write(text, expected_sequence=expected_sequence)
        if copied_at == "after-publishing":
            write("new copy")
        return sequence

    def modifier_held() -> bool:
        if copied_at == "modifier-check" and host.sequence > 1:
            write("new copy")
        return False

    monkeypatch.setattr(host, "write_clipboard_text", publish)
    monkeypatch.setattr(host, "modifier_held", modifier_held)
    assert (
        _inserter(host, scheduler).insert("transcript", TARGET, cancel=threading.Event())
        == INSERT_FAILED
    )
    assert host.clipboard == "new copy"
    assert host.pastes == 0
    assert scheduler.pending == []


@pytest.mark.parametrize(
    ("during", "previous"),
    [
        ("before-insert", "previous"),
        ("modifier-wait", "previous"),
        ("clipboard-read", "previous"),
        ("before-paste", "previous"),
        ("before-paste", ""),
        ("clipboard-check", "previous"),
        ("new-copy-before-paste", "previous"),
    ],
)
def test_cancellation_preserves_the_clipboard_and_never_pastes(
    during: str, previous: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, scheduler, cancel = FakeHost(clipboard=previous), Scheduler(), threading.Event()
    clock = Clock(cancel.set if during == "modifier-wait" else None)
    if during == "before-insert":
        cancel.set()
    elif during == "modifier-wait":
        host.modifier_polls = 200
    elif during == "clipboard-read":

        def read() -> tuple[str, int]:
            cancel.set()
            return host.clipboard, host.sequence

        monkeypatch.setattr(host, "read_clipboard_snapshot", read)
    elif during == "clipboard-check":

        def clipboard_sequence() -> int:
            if host.sequence > 1:
                cancel.set()
            return host.sequence

        monkeypatch.setattr(host, "clipboard_sequence", clipboard_sequence)
    else:

        def focused() -> int:
            if host.sequence > 1:
                cancel.set()
                if during == "new-copy-before-paste":
                    host.write_clipboard_text("copied by the user")
            return host.foreground

        monkeypatch.setattr(host, "foreground_window", focused)

    outcome = ClipboardTextInserter(
        host, clock=clock, sleep=clock.sleep, schedule=scheduler
    ).insert("cancelled transcript", TARGET, cancel=cancel)

    assert outcome == INSERT_CANCELLED
    assert host.pastes == 0
    assert host.clipboard == (
        "copied by the user" if during == "new-copy-before-paste" else previous
    )
    assert scheduler.pending == []
    if during in {"before-insert", "modifier-wait", "clipboard-read"}:
        assert host.sequence == 1
    assert clock.now < MODIFIER_RELEASE_TIMEOUT_SECONDS

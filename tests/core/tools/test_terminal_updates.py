"""Projection contracts at the PTY output cursor shared by Tools and notices."""

import pytest

from core.secrets._references import EMPTY_MASKER, REDACTED, SecretMasker
from core.tools._terminal_updates import TerminalUpdates
from core.tools.terminal_emulator import TerminalEmulator


def test_native_repaints_are_delivered_once_including_cursor_and_style_only_output() -> None:
    updates = TerminalUpdates()
    for data in ("\x1b[44mAlpha  \x1b[m\r\nBravo", "\x1b[2;5H\x1b[31;1m!\x1b[m", "\x1b[H"):
        start = updates.end
        updates.append(data)
        result = updates.read(start, masker=EMPTY_MASKER, running=True, limit=200)
        assert (result.text, result.start, result.end, result.omitted) == (
            data,
            start,
            start + len(data),
            False,
        )
        assert updates.read(result.end, masker=EMPTY_MASKER, running=True, limit=200).text == ""


def test_full_screen_baseline_preserves_unfinished_controls_and_protected_tails() -> None:
    masker = SecretMasker({"synthetic-secret-value": "{{secret:DEMO}}"})
    updates = TerminalUpdates()
    updates.append("Alpha\x1b[")
    at = updates.baseline(masker=masker, running=True)
    updates.append("31m!\x1b[m synthetic-")
    result = updates.read(at, masker=masker, running=True, limit=500)
    assert result.text == "\x1b[31m!\x1b[m "
    assert updates.baseline(masker=masker, running=True) == result.end
    updates.append("secret-value done")
    result = updates.read(result.end, masker=masker, running=True, limit=500)
    # Whole known values reach the usual recipient-specific masking boundary.
    assert masker.mask(result.text) == "{{secret:DEMO}} done"


def test_each_delivery_guards_keys_across_ansi_and_never_exposes_private_strings_or_conceal() -> (
    None
):
    updates = TerminalUpdates()
    key = "ghp_" + "0123456789abcdefghijklmnopqrstuvwxyz"
    updates.append("MENU\x1b[H" + key[:14])
    first = updates.read(0, masker=EMPTY_MASKER, running=True, limit=300)
    assert key[:14] not in first.text
    updates.append("\x1b[7m" + key[14:] + "\x1b[m DONE")
    second = updates.read(
        first.end, masker=EMPTY_MASKER, running=True, limit=300, capture_keys=True
    )
    assert second.text == REDACTED + " DONE"
    start = updates.end
    updates.append("\r\n" + key + "\r\n")
    captured = updates.read(start, masker=EMPTY_MASKER, running=True, limit=300, capture_keys=True)
    notice = updates.read(start, masker=EMPTY_MASKER, running=True, limit=300)
    assert key in captured.text and key not in notice.text
    start = updates.end
    updates.append("\x1b]52;c;private")
    updates.append("-clipboard\x1b\\\x1b[8mHidden\x1b7\x1b[mshown\x1b8HIDDEN\x1b[m!")
    visible = updates.read(start, masker=EMPTY_MASKER, running=True, limit=300).text
    assert "private" not in visible and "Hidden" not in visible and "HIDDEN" not in visible
    assert "shown" in visible and visible.endswith("!")


@pytest.mark.parametrize(
    "controls",
    [
        "\x1b[?47h\x1b[8m\x1b[?47l",
        "\x1b[8m\x1b[?1049h",
        "\x1b[?47h\x1b[8m\x1b[?1049l",
        "\x1b[8m\x1b[?1048;47h\x1b[m\x1b[?1047;1048l",
        "\x1b[?47h\x1b[8m\x1b7\x1b[?47l\x1b[m\x1b[?1049h\x1b8",
        "\x1b[8m\x1b[?1049h\x1b[m\x1b[?1049h\x1b[?1049l",
    ],
)
def test_updates_follow_screen_conceal_across_buffer_switches(controls: str) -> None:
    emulator = TerminalEmulator(40, 3, scrollback_lines=10)
    updates = TerminalUpdates()
    emulator.feed(controls + "value")
    for char in controls:
        updates.append(char)
    updates.append("value")
    result = updates.read(len(controls), masker=EMPTY_MASKER, running=False, limit=None)
    assert result.text == emulator.screen_text().ljust(5)


@pytest.mark.parametrize("length", [1_000, 200_000])
def test_limited_or_evicted_output_keeps_the_recent_complete_data(length: int) -> None:
    updates = TerminalUpdates()
    updates.append("Z" * length + "\x1b[32mhello\x1b[m")
    result = updates.read(0, masker=EMPTY_MASKER, running=True, limit=16)
    assert result.omitted and result.end == updates.end
    assert result.text.endswith("\x1b[32mhello\x1b[m") and len(result.text) <= 16
    result = updates.read(result.end, masker=EMPTY_MASKER, running=True, limit=16)
    assert result.text == "" and not result.omitted


def test_fixed_notice_boundaries_follow_output_sequence_and_never_split_an_escape() -> None:
    updates = TerminalUpdates()
    updates.append("abc\x1b[")
    end = updates.end
    updates.append("44mnext")
    notice = updates.read(0, end=end, masker=EMPTY_MASKER, running=True, limit=200)
    assert notice.text == "abc" and notice.end == 3
    result = updates.read(notice.end, masker=EMPTY_MASKER, running=True, limit=200)
    assert result.text == "\x1b[44mnext"


def test_nonsequential_write_that_assembles_a_key_uses_protected_status() -> None:
    key = "ghp_" + "0123456789abcdefghijklmnopqrstuvwxyz"
    updates = TerminalUpdates()
    updates.append(key[:12] + "\x1b[2;1HOther instructions!\x1b[1;13H" + key[12:] + " ")
    result = updates.read(0, masker=EMPTY_MASKER, running=True, limit=200, capture_keys=True)
    assert result.omitted and key[:12] not in result.text and key[12:] not in result.text

    updates = TerminalUpdates()
    updates.append("\x1b\x1b[8mHidden\x1b[mshown")
    result = updates.read(0, masker=EMPTY_MASKER, running=True, limit=200)
    assert "Hidden" not in result.text and result.text.endswith("shown")
    updates.append(" task-name")
    assert (
        updates.read(result.end, masker=EMPTY_MASKER, running=True, limit=200).text == " task-name"
    )

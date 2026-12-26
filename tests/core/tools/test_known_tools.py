"""New Tools: which Tools wait for the user's decision, and how a choice changes a policy."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.tools.availability import TOOL_CONSTRAINT_LIVE_CALL, ToolAccess
from core.tools.known_tools import KnownTools, preserve_earlier_access, with_tool_choice


def _tool(name: str, **fields: Any) -> SimpleNamespace:
    return SimpleNamespace(name=name, **fields)


class _Recorder:
    def __init__(self) -> None:
        self.migrated: list[list[str]] = []
        self.changes = 0

    def known(self, data_dir: Path) -> KnownTools:
        return KnownTools(
            data_dir,
            migrate=lambda names: self.migrated.append(list(names)),
            changed=self._changed,
        )

    def _changed(self) -> None:
        self.changes += 1


def test_first_run_knows_every_tool_and_later_tools_wait_until_acknowledged(
    tmp_path: Path,
) -> None:
    recorder = _Recorder()
    first = recorder.known(tmp_path)
    first.observe(
        [
            _tool("read"),
            _tool("computer", legacy_opt_in=True),
            _tool("helper", internal=True, legacy_opt_in=True),
        ]
    )
    # The first run offers nothing; only the Tools that needed a grant migrate.
    assert recorder.migrated == [["computer"]]
    assert first.pending(["read", "computer"]) == ()
    assert recorder.changes == 0

    first.flush()
    later = recorder.known(tmp_path)
    later.observe(
        [
            _tool("read"),
            _tool("weather", legacy_opt_in=True),
            _tool("speak", constraints=(TOOL_CONSTRAINT_LIVE_CALL,)),
            _tool("grant", session_scoped=True),
        ]
    )
    # Live Tools and Tools of a Session grant are not chosen per Agent.
    assert later.pending(["weather", "speak", "grant"]) == ("weather",)
    assert recorder.migrated == [["computer"]]
    assert recorder.changes == 1
    # A withdrawn Tool stays pending even if a stale acknowledgement arrives.
    later.observe([_tool("read")])
    assert later.pending([]) == ()
    assert later.acknowledge(["weather"]) is False
    assert recorder.changes == 2
    later.observe([_tool("weather")])
    assert later.pending(["weather"]) == ("weather",)
    assert recorder.changes == 3

    assert later.acknowledge(["weather"]) is True
    assert later.acknowledge(["weather"]) is False
    later.observe([_tool("weather")])
    assert recorder.changes == 4
    assert recorder.known(tmp_path).pending(["weather"]) == ()


@pytest.mark.parametrize("deny_stat", [False, True], ids=["invalid-document", "unavailable-file"])
def test_unreadable_known_tools_offer_and_migrate_nothing(
    tmp_path: Path,
    deny_access: Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
    deny_stat: bool,
) -> None:
    damaged = json.dumps({"format_version": 1, "known": "read"})
    (tmp_path / "known_tools.json").write_text(damaged, encoding="utf-8")
    if deny_stat:
        deny_access(tmp_path / "known_tools.json")
    recorder = _Recorder()
    known = recorder.known(tmp_path)
    known.observe([_tool("read"), _tool("computer", legacy_opt_in=True)])

    assert known.pending(["read", "computer"]) == ()
    assert recorder.migrated == []
    assert recorder.changes == 0
    known.flush()
    monkeypatch.undo()
    # The damaged file stays for the user to repair.
    assert (tmp_path / "known_tools.json").read_text(encoding="utf-8") == damaged


@pytest.mark.parametrize(
    ("access", "enabled", "expected"),
    [
        pytest.param(ToolAccess(), False, ToolAccess(denied=("new",)), id="all-off-denies"),
        pytest.param(ToolAccess(denied=("new", "x")), True, ToolAccess(denied=("x",)), id="all-on"),
        pytest.param(
            ToolAccess(mode="selected", allowed=("read",)),
            True,
            ToolAccess(mode="selected", allowed=("read", "new")),
            id="selection-on-adds",
        ),
        pytest.param(
            ToolAccess(mode="selected", allowed=("read", "new")),
            False,
            ToolAccess(mode="selected", allowed=("read",)),
            id="selection-off-removes",
        ),
        pytest.param(
            ToolAccess(mode="none"),
            True,
            ToolAccess(mode="selected", allowed=("new",)),
            id="none-on-selects",
        ),
        pytest.param(ToolAccess(mode="none"), False, ToolAccess(mode="none"), id="none-off"),
    ],
)
def test_a_choice_turns_one_tool_on_or_off_and_keeps_the_rest(
    access: ToolAccess, enabled: bool, expected: ToolAccess
) -> None:
    assert with_tool_choice(access, "new", enabled) == expected


@pytest.mark.parametrize(
    ("access", "expected"),
    [
        pytest.param(ToolAccess(), ToolAccess(denied=("a", "b")), id="all-denies-ungranted"),
        pytest.param(
            ToolAccess(granted=("a",), denied=("b",)),
            ToolAccess(granted=("a",), denied=("b",)),
            id="granted-or-denied-unchanged",
        ),
        pytest.param(
            ToolAccess(mode="selected", allowed=("read",)),
            ToolAccess(mode="selected", allowed=("read",)),
            id="selection-unchanged",
        ),
    ],
)
def test_earlier_access_keeps_all_mode_without_the_tools_it_never_granted(
    access: ToolAccess, expected: ToolAccess
) -> None:
    assert preserve_earlier_access(access, ["a", "b"]) == expected

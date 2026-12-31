"""Memory history: recorded revisions, external edits, past states and reverts."""

import errno
import json
import logging
import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import core.memory._files as memory_module
from core.memory import (
    MemoryError,
    MemoryFileError,
    MemoryRevertError,
    MemoryRevertIncompleteError,
    MemoryScope,
    MemoryService,
    MemoryWriter,
)
from core.memory._history import MemoryHistory
from core.tools.file_state import FileRead
from core.utils import atomic as atomic_module

_TOOL = MemoryWriter(
    agent_id="coder", actor="tool", session_id="s-1", run_id="r-1", run_kind="user"
)
_RPC = MemoryWriter(agent_id="coder", actor="rpc")


@pytest.fixture
def agents_root(tmp_path: Path) -> Path:
    (tmp_path / "agents" / "coder").mkdir(parents=True)
    return tmp_path / "agents"


@pytest.fixture
def workspace(agents_root: Path) -> Path:
    return agents_root / "coder" / "workspace"


@pytest.fixture
def service(agents_root: Path) -> MemoryService:
    return MemoryService(history_root=agents_root)


def _changes(revision_data: dict[str, object]) -> list[tuple[object, ...]]:
    changes = revision_data["changes"]
    assert isinstance(changes, list)
    return [(change["op"], change.get("previous"), change["text"]) for change in changes]


def test_project_memory_is_shared_across_writers_with_an_independent_history(
    tmp_path: Path, agents_root: Path, workspace: Path
) -> None:
    projects_root = tmp_path / "projects"
    anchor = projects_root / "demo"
    anchor.mkdir(parents=True)
    service = MemoryService(history_root=agents_root, project_history_root=projects_root)
    first = MemoryWriter(agent_id="coder", project_id="demo", actor="tool", run_id="r-1")
    second = MemoryWriter(agent_id="reviewer", project_id="demo", actor="tool", run_id="r-2")
    service.add_entry(workspace, "agent", "Personal preference.", writer=_TOOL)
    added = service.add_entry(
        anchor, "project", "Discuss design before implementing.", writer=first
    )
    replaced = service.replace_matching(
        anchor, "project", "Discuss design", "Agree on design before implementing.", writer=second
    )

    revisions = service.history(anchor, project_id="demo")
    assert [(r.id, r.scope, r.agent_id, r.run_id) for r in revisions] == [
        (1, "project", "coder", "r-1"),
        (2, "project", "reviewer", "r-2"),
    ]
    assert (added.revision, replaced.revision) == (1, 2)
    assert service.entries_at(anchor, revision_id=1, project_id="demo") == {
        "project": ["Discuss design before implementing."]
    }
    assert service.compare(anchor, None, 1, project_id="demo")["project"][0].op == "replaced"
    assert service.check_revert(anchor, [2], writer=first) == ("project",)
    reverted = service.revert(anchor, [2], writer=first)
    assert reverted.changed == ("project",)
    assert service.entries_at(anchor, project_id="demo") == {
        "project": ["Discuss design before implementing."]
    }
    assert service.entries_at(workspace, "coder") == {"user": [], "agent": ["Personal preference."]}
    assert len(service.recorded_revisions("coder")) == 1
    assert len(service.recorded_revisions(project_id="demo")) == 3
    assert not (anchor / "USER.md").exists()
    assert (anchor / "memory-history.jsonl").is_file()

    reads: list[FileRead] = []
    rendered = service.read_prompt_scopes(
        anchor, ("project",), memory_tool=None, on_read=reads.append
    )
    assert "Discuss design before implementing." in rendered
    assert "Personal preference." not in rendered
    assert "/3000 chars used" in rendered
    assert [path for path, _stamp in reads] == [(anchor / "MEMORY.md").resolve()]
    assert service.read_prompt_scopes(anchor, (), memory_tool=None) == ""


def test_changes_are_recorded_with_their_writer_and_replay_to_every_state(
    service: MemoryService, workspace: Path, agents_root: Path
) -> None:
    service.add_entry(workspace, "agent", "Uses pytest.", writer=_TOOL)
    service.add_entry(workspace, "user", "Prefers German.", writer=_RPC)
    service.replace_matching(workspace, "agent", "pytest", "Uses pytest with xdist.", writer=_TOOL)
    service.remove_matching(workspace, "user", "German", writer=_TOOL)
    service.add_entry(workspace, "agent", "Uses pytest with xdist.", writer=_TOOL)  # no change

    revisions = service.history(workspace, "coder")

    assert [(r.id, r.scope, r.kind, r.actor) for r in revisions] == [
        (1, "agent", "edit", "tool"),
        (2, "user", "edit", "rpc"),
        (3, "agent", "edit", "tool"),
        (4, "user", "edit", "tool"),
    ]
    assert (revisions[0].session_id, revisions[0].run_id, revisions[0].run_kind) == (
        "s-1",
        "r-1",
        "user",
    )
    assert revisions[1].run_kind is None
    assert [_changes(r.to_dict()) for r in revisions] == [
        [("added", None, "Uses pytest.")],
        [("added", None, "Prefers German.")],
        [("replaced", "Uses pytest.", "Uses pytest with xdist.")],
        [("removed", None, "Prefers German.")],
    ]
    assert service.entries_at(workspace, "coder", 2) == {
        "user": ["Prefers German."],
        "agent": ["Uses pytest."],
    }
    assert service.entries_at(workspace, "coder", None) == {
        "user": [],
        "agent": ["Uses pytest with xdist."],
    }
    # One JSON object per revision beside the Agent's Workspace, outside it.
    lines = (agents_root / "coder" / "memory-history.jsonl").read_text(encoding="utf-8")
    assert [json.loads(line)["id"] for line in lines.splitlines()] == [1, 2, 3, 4]
    assert [json.loads(line).get("run_kind") for line in lines.splitlines()] == [
        "user",
        None,
        "user",
        "user",
    ]


def test_reused_numbers_preserve_chronological_state_and_provable_reverts(
    service: MemoryService, workspace: Path, agents_root: Path
) -> None:
    service.add_entry(workspace, "agent", "original", writer=_RPC)
    service.remove_entry(workspace, "agent", 1, writer=_RPC)
    service.revert(workspace, [2], writer=_RPC)
    service.add_entry(workspace, "agent", "second", writer=_RPC)
    service.add_entry(workspace, "agent", "third", writer=_RPC)
    path = agents_root / "coder" / "memory-history.jsonl"
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    # The old revert of 2 predates the later row numbered 2.
    for row, number in zip(rows, (10, 2, 3, 2, 1), strict=True):
        row["id"] = number
    original = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    path.write_bytes(original)
    assert service.entries_at(workspace, "coder", 1)["agent"] == ["original", "second", "third"]
    assert service.entries_at(workspace, "coder", 3)["agent"] == ["original"]
    assert [c.text for c in service.compare(workspace, "coder", 3, 1)["agent"]] == [
        "second",
        "third",
    ]
    with pytest.raises(MemoryError):
        service.entries_at(workspace, "coder", 2)
    with pytest.raises(MemoryError):
        service.compare(workspace, "coder", 1, 2)
    with pytest.raises(MemoryError):
        service.revert(workspace, [1, 2], writer=_RPC)
    assert path.read_bytes() == original
    # The occurrence restored by the old revert still belongs to the initial edit.
    undo = service.revert(workspace, [10], writer=_RPC)
    assert [r.id for r in undo.revisions] == [11]
    assert path.read_bytes().startswith(original)
    assert service.entries_at(workspace, "coder")["agent"] == ["second", "third"]


def test_unresolved_revert_links_protect_their_scope_and_order(
    service: MemoryService, workspace: Path, agents_root: Path
) -> None:
    service.add_entry(workspace, "user", "other scope", writer=_RPC)
    service.add_entry(workspace, "agent", "x", writer=_RPC)
    service.remove_entry(workspace, "agent", 1, writer=_RPC)
    service.add_entry(workspace, "agent", "x", writer=_RPC)
    service.add_entry(workspace, "agent", "original", writer=_RPC)
    service.add_entry(workspace, "agent", "a", writer=_RPC)
    service.add_entry(workspace, "agent", "b", writer=_RPC)
    service.revert(workspace, [7], writer=_RPC)
    service.add_entry(workspace, "agent", "new", writer=_RPC)
    path = agents_root / "coder" / "memory-history.jsonl"
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    rows[5]["id"] = 7
    # The two additions of "a" are genuinely indistinguishable in the old
    # revert. None of its possible parents touched "original" or "x".
    rows[6]["changes"][0]["text"] = rows[7]["changes"][0]["text"] = "a"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    with pytest.raises(MemoryError):
        service.check_revert(workspace, [8], writer=_RPC)
    assert not service.revert(workspace, [3], writer=_RPC).changed
    assert service.revert(workspace, [1, 5, 9], writer=_RPC).changed
    assert service.entries_at(workspace, "coder") == {"agent": ["x", "a"], "user": []}


def test_edits_outside_the_service_are_recorded_when_next_noticed(
    service: MemoryService, workspace: Path
) -> None:
    workspace.mkdir()
    memory_file = workspace / "MEMORY.md"
    memory_file.write_text("- Existing fact.\n", encoding="utf-8")
    os.utime(memory_file, (1_700_000_000, 1_700_000_000))

    service.add_entry(workspace, "agent", "Added by the Tool.", writer=_TOOL)
    memory_file.write_text("- Existing fact, edited by hand.\n- Added by the Tool.\n", "utf-8")
    # A guessed or stale revision number cannot target the as-yet unseen edit.
    for attempt in (service.check_revert, service.revert):
        with pytest.raises(MemoryError):
            attempt(workspace, [3], writer=_RPC)
    revisions = service.history(workspace, "coder")

    assert [(r.kind, r.actor) for r in revisions] == [
        ("baseline", "external"),
        ("edit", "tool"),
        ("external", "external"),
    ]
    # The history starts with the entries that already existed, dated by the file.
    assert revisions[0].at.startswith("2023-11-14T22:13:20")
    assert _changes(revisions[0].to_dict()) == [("added", None, "Existing fact.")]
    assert _changes(revisions[2].to_dict()) == [
        ("replaced", "Existing fact.", "Existing fact, edited by hand.")
    ]
    assert service.history(workspace, "coder") == revisions


@pytest.mark.parametrize("in_place", [False, True])
def test_history_reads_a_replacement_file_with_preserved_metadata(
    service: MemoryService, workspace: Path, agents_root: Path, in_place: bool
) -> None:
    service.add_entry(workspace, "agent", "One fact.", writer=_TOOL)
    log = agents_root / "coder" / "memory-history.jsonl"
    assert service.recorded_revisions("coder")[0].actor == "tool"
    status = log.stat()
    restored = log if in_place else log.with_suffix(".restore")
    # Restore both files from a different, valid one-revision history.
    other = agents_root / "other"
    other.mkdir()
    service.add_entry(
        other, "agent", "New fact.", writer=replace(_TOOL, agent_id="other", run_id="r-2")
    )
    data = (other / log.name).read_bytes()
    assert len(data) == status.st_size
    restored.write_bytes(data)
    os.utime(restored, ns=(status.st_atime_ns, status.st_mtime_ns))
    if not in_place:
        os.replace(restored, log)
    (workspace / "MEMORY.md").write_bytes((other / "MEMORY.md").read_bytes())
    revision = service.recorded_revisions("coder")[0]
    assert (revision.changes[0].text, revision.run_id) == ("New fact.", "r-2")
    assert len(service.history(workspace, "coder")) == 1
    assert log.read_bytes() == data


@pytest.mark.parametrize(
    ("setup", "revert", "expected"),
    [
        pytest.param(
            [("add", "A"), ("add", "B"), ("add", "C"), ("remove", "B")],
            [4],
            ["A", "B", "C"],
            id="removed-entry-returns-to-its-position",
        ),
        pytest.param(
            [("add", "A"), ("replace", "A", "A2")], [2], ["A"], id="replaced-entry-text-returns"
        ),
        pytest.param(
            [("add", "A"), ("replace", "A", "A2"), ("revert", "2")],
            [2, 3],
            ["A"],
            id="undoing-a-revert-reactivates-its-selected-parent",
        ),
        pytest.param([("add", "A"), ("add", "B")], [1], ["B"], id="added-entry-is-removed"),
        pytest.param(
            [("add", "A"), ("replace", "A", "A2"), ("remove", "A2")],
            [2, 3],
            ["A"],
            id="several-revisions-newest-first",
        ),
        pytest.param([("add", "A"), ("remove", "A")], [1], [], id="already-undone-needs-nothing"),
        pytest.param(
            [("add", "A"), ("add", "B"), ("remove-index", "1"), ("replace-index", "1", "A")],
            [3],
            ["A", "A"],
            id="a-renamed-neighbor-does-not-replace-a-removed-fact",
        ),
        pytest.param(
            [("add", "A"), ("remove-index", "1"), ("add", "B"), ("replace-index", "1", "A")],
            [2],
            ["A", "A"],
            id="a-new-fact-renamed-later-does-not-replace-a-removed-fact",
        ),
        pytest.param(
            [("add", "A"), ("remove-index", "1"), ("add", "A")],
            [2],
            ["A"],
            id="explicitly-readded-fact-already-satisfies-a-removal",
        ),
        pytest.param(
            [("add", "A"), ("add", "B"), ("external", "A", "A"), ("remove-index", "1")],
            [3],
            ["B"],
            id="rpc-removal-keeps-the-other-duplicate-addressable",
        ),
        pytest.param(
            [("add", "A"), ("add", "B"), ("external", "A", "A"), ("remove", "A")],
            [1],
            ["A"],
            id="matched-removal-keeps-the-surviving-duplicate",
        ),
        pytest.param(
            [
                ("add", "A"),
                ("add", "B"),
                ("add", "C"),
                ("external", "A", "B", "A"),
                ("remove-index", "1"),
                ("replace-index", "2", "D"),
            ],
            [1],
            ["B", "D"],
            id="a-later-replacement-of-another-copy-does-not-conflict",
        ),
        pytest.param(
            [("add", "A"), ("replace", "A", "A2"), ("add", "A")],
            [2],
            ["A", "A"],
            id="replacement-restores-entry-even-if-text-exists-elsewhere",
        ),
        pytest.param(
            [("external", "A", "B"), ("external", "B", "A")],
            [2],
            ["A", "B"],
            id="reordered-entries-return-to-their-positions",
        ),
        pytest.param(
            [
                ("external", "A", "B", "C", "D"),
                ("external", "C", "D", "A", "B"),
                ("add", "Unrelated"),
            ],
            [2],
            ["A", "B", "C", "D", "Unrelated"],
            id="rotation-preserves-later-unrelated-entry",
        ),
        pytest.param(
            [("external", "A", "A", "B"), ("external", "A", "B")],
            [2],
            ["A", "A", "B"],
            id="removing-a-duplicate-restores-its-occurrence",
        ),
        pytest.param(
            [("external", "A", "B", "A", "B", "A"), ("replace-index", "2", "C")],
            [2],
            ["A", "B", "A", "B", "A"],
            id="rpc-replacement-among-duplicates-replays-and-reverts",
        ),
        pytest.param(
            [("external", "A", "B", "C", "D"), ("external", "D", "A2", "B", "C")],
            [2],
            ["A", "B", "C", "D"],
            id="replacement-positions-account-for-moved-entries",
        ),
        pytest.param(
            [
                ("external", "A", "C", "B"),
                ("external", "A", "C", "C"),
                ("external", "X", "A", "C", "C"),
            ],
            [2],
            ["X", "A", "C", "B"],
            id="replacement-among-duplicates-after-unrelated-prefix-addition",
        ),
        pytest.param(
            [("add", "A"), ("external", "A", "A", "A"), ("external", "A", "X", "A", "A")],
            [2],
            ["A", "X"],
            id="undo-duplicate-additions-after-unrelated-middle-insertion",
        ),
        pytest.param(
            [
                ("external", "A", "C", "B"),
                ("external", "A", "C", "C"),
                ("external", "C", "C"),
            ],
            [2],
            ["C", "B"],
            id="replacement-among-duplicates-after-unrelated-prefix-removal",
        ),
        pytest.param(
            [("external", "A", "B"), ("external", "B", "A"), ("external", "X", "B", "A")],
            [2],
            ["X", "A", "B"],
            id="reorder-preserves-later-prefix-insertion",
        ),
        pytest.param(
            [
                ("external", "A", "C", "B"),
                ("external", "A", "C", "C"),
                ("remove-index", "3"),
                ("external", "X", "A", "C"),
            ],
            [2, 3],
            ["X", "A", "C", "B"],
            id="several-reverts-rebase-restored-duplicate-occurrence",
        ),
        pytest.param(
            [("external", "C"), ("external", "C", "C"), ("remove-index", "2")],
            [2],
            ["C"],
            id="already-removed-addition-leaves-identical-survivor-alone",
        ),
        pytest.param(
            [
                ("external", "A", "B"),
                ("replace-index", "2", "C"),
                ("remove-index", "2"),
                ("revert", "3"),
            ],
            [2],
            ["A", "B"],
            id="separate-undo-restores-replacement-after-restored-removal",
        ),
        pytest.param(
            [("external", "A"), ("add", "B"), ("remove-index", "2"), ("revert", "3")],
            [2],
            ["A"],
            id="separate-undo-removes-addition-after-restored-removal",
        ),
        pytest.param(
            [
                ("external", "A", "C", "B"),
                ("external", "A", "C", "C"),
                ("remove-index", "3"),
                ("revert", "3"),
                ("external", "X", "A", "C", "C"),
            ],
            [2],
            ["X", "A", "C", "B"],
            id="separate-undo-retains-duplicate-identity-through-restore-and-prefix",
        ),
        pytest.param(
            [
                ("external", "A"),
                ("remove-index", "1"),
                ("revert", "2"),
                ("replace-index", "1", "B"),
            ],
            [2],
            ["B"],
            id="already-restored-removal-does-not-duplicate-later-replacement",
        ),
    ],
)
def test_revert_takes_back_the_named_revisions(
    service: MemoryService,
    workspace: Path,
    setup: list[tuple[str, ...]],
    revert: list[int],
    expected: list[str],
) -> None:
    for step in setup:
        if step[0] == "add":
            service.add_entry(workspace, "agent", step[1], writer=_TOOL)
        elif step[0] == "replace":
            service.replace_matching(workspace, "agent", step[1], step[2], writer=_TOOL)
        elif step[0] == "replace-index":
            service.replace_entry(workspace, "agent", int(step[1]), step[2], writer=_RPC)
        elif step[0] == "remove-index":
            service.remove_entry(workspace, "agent", int(step[1]), writer=_RPC)
        elif step[0] == "revert":
            service.revert(workspace, [int(item) for item in step[1:]], writer=_RPC)
        elif step[0] == "external":
            workspace.mkdir(exist_ok=True)
            (workspace / "MEMORY.md").write_text(
                "".join(f"- {entry}\n" for entry in step[1:]), encoding="utf-8"
            )
            service.history(workspace, "coder")
        else:
            service.remove_matching(workspace, "agent", step[1], writer=_TOOL)

    # Reload the persisted log, as after a restart: a cached state must not hide
    # a replay failure or cause a spurious external revision on the next read.
    recorded = service.recorded_revisions("coder")
    before = [entry.content for entry in service.list_entries(workspace, "agent")]
    assert service.entries_at(workspace, "coder", None)["agent"] == before
    assert service.history(workspace, "coder") == recorded
    reverted = service.revert(workspace, revert, writer=_RPC)

    assert service.entries_at(workspace, "coder", None)["agent"] == expected
    assert [entry.content for entry in service.list_entries(workspace, "agent")] == expected
    if expected == before:
        assert not reverted.revisions
    if reverted.revisions:
        service.revert(workspace, [r.id for r in reverted.revisions], writer=_RPC)
        assert service.entries_at(workspace, "coder", None)["agent"] == before


def test_revert_is_recorded_and_can_itself_be_reverted(
    service: MemoryService, workspace: Path
) -> None:
    service.add_entry(workspace, "agent", "Keep me.", writer=_TOOL)
    service.remove_matching(workspace, "agent", "Keep me.", writer=_TOOL)

    [reverted] = service.revert(workspace, [2], writer=_RPC).revisions
    service.revert(workspace, [reverted.id], writer=_RPC)

    assert (reverted.id, reverted.kind, reverted.reverts) == (3, "revert", (2,))
    assert _changes(reverted.to_dict()) == [("added", None, "Keep me.")]
    assert service.entries_at(workspace, "coder", None)["agent"] == []
    assert service.revert(workspace, [2, 4], writer=_RPC).changed == ("agent",)


def test_edits_and_reverts_must_leave_the_file_readable_even_when_shortening_text(
    service: MemoryService, workspace: Path
) -> None:
    service.add_entry(workspace, "agent", "😀", writer=_TOOL)
    service.replace_entry(workspace, "agent", 1, "ab", writer=_RPC)
    # A hand edit fills the file. Restoring one character in place of two
    # would now exceed the byte limit even though the character count drops.
    memory_file = workspace / "MEMORY.md"
    original = b"- ab\n- " + b"x" * (128 * 1024 - 8) + b"\n"
    memory_file.write_bytes(original)
    revisions = service.history(workspace, "coder")

    with pytest.raises(MemoryFileError, match="128 KiB"):
        service.replace_matching(workspace, "agent", "ab", "😀", writer=_TOOL)
    for attempt in (service.check_revert, service.revert):
        with pytest.raises(MemoryFileError, match="128 KiB"):
            attempt(workspace, [2], writer=_RPC)

    assert memory_file.read_bytes() == original
    assert service.history(workspace, "coder") == revisions
    assert not (workspace.parent / "memory-revert.json").exists()
    # A shorter replacement that still fits exactly is allowed.
    service.replace_entry(workspace, "agent", 1, "é", writer=_RPC)
    assert service.list_entries(workspace, "agent")[0].content == "é"
    assert memory_file.stat().st_size == len(original)


def test_revert_refuses_to_overwrite_later_changes_and_changes_nothing(
    service: MemoryService, workspace: Path
) -> None:
    workspace.mkdir()
    (workspace / "MEMORY.md").write_text("- Baseline.\n", encoding="utf-8")
    service.add_entry(workspace, "agent", "Old wording.", writer=_TOOL)
    service.add_entry(workspace, "agent", "Unrelated.", writer=_TOOL)
    service.replace_matching(workspace, "agent", "Old wording", "New wording.", writer=_TOOL)
    service.replace_matching(workspace, "agent", "New wording", "Newest wording.", writer=_TOOL)
    before = (workspace / "MEMORY.md").read_text(encoding="utf-8")

    # The check refuses exactly like the revert would, before it writes.
    for attempt in (service.check_revert, service.revert):
        with pytest.raises(MemoryRevertError) as conflict:
            attempt(workspace, [3, 4], writer=_RPC)

        assert [(c.revision, c.text, c.later) for c in conflict.value.conflicts] == [
            (4, "New wording.", (5,))
        ]
        assert "revision 5 changed it since" in str(conflict.value)
    assert (workspace / "MEMORY.md").read_text(encoding="utf-8") == before
    with pytest.raises(MemoryError, match="Memory baseline"):
        service.revert(workspace, [1], writer=_RPC)
    with pytest.raises(MemoryError, match="revision 9 does not exist; revisions run from 1 to 5"):
        service.revert(workspace, [9], writer=_RPC)

    assert service.check_revert(workspace, [2, 4, 5], writer=_RPC) == ("agent",)
    assert (workspace / "MEMORY.md").read_text(encoding="utf-8") == before
    assert len(service.recorded_revisions("coder")) == 5
    service.revert(workspace, [2, 4, 5], writer=_RPC)

    assert service.entries_at(workspace, "coder", None)["agent"] == ["Baseline.", "Unrelated."]


@pytest.mark.parametrize("later_action", ["remove", "replace"])
def test_revert_does_not_confuse_a_changed_occurrence_with_an_identical_survivor(
    service: MemoryService, workspace: Path, later_action: str
) -> None:
    workspace.mkdir()
    memory_file = workspace / "MEMORY.md"
    memory_file.write_text("- A\n- C\n- B\n", encoding="utf-8")
    service.history(workspace, "coder")
    memory_file.write_text("- A\n- C\n- C\n", encoding="utf-8")
    replacement = service.history(workspace, "coder")[-1]
    if later_action == "remove":
        service.remove_entry(workspace, "agent", 3, writer=_RPC)
    else:
        service.replace_entry(workspace, "agent", 3, "D", writer=_RPC)
    before = memory_file.read_bytes()
    revisions = service.recorded_revisions("coder")

    with pytest.raises(MemoryRevertError) as error:
        service.revert(workspace, [replacement.id], writer=_RPC)

    assert [
        (conflict.revision, conflict.text, conflict.later) for conflict in error.value.conflicts
    ] == [(2, "C", (3,))]
    assert memory_file.read_bytes() == before
    assert service.recorded_revisions("coder") == revisions


def test_revert_refuses_two_changes_resolving_to_the_same_occurrence(
    service: MemoryService, workspace: Path
) -> None:
    for text in ("first", "second", "unrelated"):
        service.add_entry(workspace, "agent", text, writer=_RPC)
    path = workspace.parent / "memory-history.jsonl"
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    rows[1]["changes"] *= 2
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    before = (workspace / "MEMORY.md").read_bytes()

    for attempt in (service.check_revert, service.revert):
        with pytest.raises(MemoryRevertError):
            attempt(workspace, [2], writer=_RPC)
    assert (workspace / "MEMORY.md").read_bytes() == before


@pytest.mark.parametrize("failure_stage", ["before_write", "after_replace"])
def test_a_revert_whose_write_fails_changes_nothing(
    service: MemoryService,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    service.add_entry(workspace, "user", "Prefers German.", writer=_TOOL)
    service.add_entry(workspace, "agent", "Uses pytest.", writer=_TOOL)
    files = _memory_files(workspace)
    revisions = service.history(workspace, "coder")

    with monkeypatch.context() as patch:
        if failure_stage == "before_write":
            _fail_writes(patch, lambda path: path.name == "MEMORY.md")
        else:
            flush = atomic_module._fsync_replace_directories
            failed = False

            def fail_after_replace(temporary: Path, target: Path) -> None:
                nonlocal failed
                if target.name == "MEMORY.md" and not failed:
                    failed = True
                    raise OSError(errno.EIO, "Directory flush failed after replacement")
                flush(temporary, target)

            patch.setattr(atomic_module, "_fsync_replace_directories", fail_after_replace)
        with pytest.raises(MemoryError) as failure:
            service.revert(workspace, [1, 2], writer=_RPC)

    assert not isinstance(failure.value, MemoryRevertIncompleteError)
    assert _memory_files(workspace) == files
    assert service.history(workspace, "coder") == revisions
    # Nothing half-done is left for a retry to trip over.
    service.revert(workspace, [1, 2], writer=_RPC)
    assert service.entries_at(workspace, "coder", None) == {"user": [], "agent": []}


@pytest.mark.parametrize("outside_edit", [False, True])
def test_a_revert_that_cannot_be_undone_names_and_records_the_scopes_it_changed(
    service: MemoryService, workspace: Path, monkeypatch: pytest.MonkeyPatch, outside_edit: bool
) -> None:
    service.add_entry(workspace, "user", "Prefers English.", writer=_TOOL)
    service.replace_entry(workspace, "user", 1, "Prefers German.", writer=_TOOL)
    service.add_entry(workspace, "agent", "Uses pytest.", writer=_TOOL)
    writes: list[Path] = []

    def fails(path: Path) -> bool:
        # Only the first write succeeds: USER.md is reverted, then writing
        # MEMORY.md and restoring USER.md fail.
        writes.append(path)
        if outside_edit:
            if path.name == "MEMORY.md":
                (workspace / "USER.md").write_bytes(b"- Later user edit.\n")
                return True
            return False
        return len(writes) > 1

    with monkeypatch.context() as patch:
        _fail_writes(patch, fails)
        with pytest.raises(MemoryRevertIncompleteError) as incomplete:
            service.revert(workspace, [2, 3], writer=_RPC)

    assert incomplete.value.changed == ("user",)
    if outside_edit:
        assert [path.name for path in writes] == ["USER.md", "MEMORY.md"]
    assert service.entries_at(workspace, "coder", None) == {
        "user": ["Later user edit."] if outside_edit else ["Prefers English."],
        "agent": ["Uses pytest."],
    }
    # The scope left reverted is recorded, so reverting again takes back only the rest.
    [recorded] = incomplete.value.revisions
    later = service.history(workspace, "coder")[3:]
    assert later[:1] == [recorded]
    assert [revision.kind for revision in later[1:]] == (["external"] if outside_edit else [])
    assert (recorded.id, recorded.scope, recorded.kind, recorded.reverts) == (
        4,
        "user",
        "revert",
        (2,),
    )
    assert service.check_revert(workspace, [2, 3], writer=_RPC) == ("agent",)
    assert service.revert(workspace, [2, 3], writer=_RPC).changed == ("agent",)
    assert not service.revert(workspace, [2, 3], writer=_RPC).changed
    assert service.entries_at(workspace, "coder", None) == {
        "user": ["Later user edit."] if outside_edit else ["Prefers English."],
        "agent": [],
    }


def _memory_files(workspace: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(workspace.iterdir())}


def _fail_writes(monkeypatch: pytest.MonkeyPatch, fails: Callable[[Path], bool]) -> None:
    """Make the Memory file writes that *fails* selects fail like a full disk."""
    write = memory_module.atomic_write_bytes

    def atomic_write_bytes(path: Path, data: bytes, **kwargs: Any) -> None:
        if fails(Path(path)):
            raise OSError(errno.ENOSPC, "No space left on device")
        write(path, data, **kwargs)

    monkeypatch.setattr(memory_module, "atomic_write_bytes", atomic_write_bytes)


def test_compare_describes_changes_between_two_states(
    service: MemoryService, workspace: Path
) -> None:
    service.add_entry(workspace, "agent", "A", writer=_TOOL)
    service.add_entry(workspace, "user", "U", writer=_TOOL)
    service.replace_matching(workspace, "agent", "A", "A2", writer=_TOOL)

    changes = service.compare(workspace, "coder", 1)

    assert [c.to_dict() for c in changes["agent"]] == [
        {"op": "replaced", "text": "A2", "index": 0, "previous": "A"}
    ]
    assert [c.to_dict() for c in changes["user"]] == [{"op": "added", "text": "U", "index": 0}]
    assert service.compare(workspace, "coder", 1, 2)["agent"] == ()


def test_memory_without_an_agent_directory_works_without_history(tmp_path: Path) -> None:
    service = MemoryService(history_root=tmp_path / "agents")
    workspace = tmp_path / "elsewhere"
    writer = MemoryWriter(agent_id="coder", actor="tool")

    service.add_entry(workspace, "agent", "Still saved.", writer=writer)

    assert [entry.content for entry in service.list_entries(workspace, "agent")] == ["Still saved."]
    assert not (tmp_path / "agents").exists()
    with pytest.raises(MemoryError, match="has no Memory history"):
        service.history(workspace, "coder")


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(b'{"v": 1, "id": "broken"}\nnot json\n', id="invalid-lines"),
        pytest.param('{"v":1,"id":2,"at":"ä'.encode()[:-1], id="torn-utf-8-sequence"),
        pytest.param(b'{"v":1,"id":2,"at":"', id="incomplete-last-line"),
        pytest.param(
            b'{"v":1,"id":2,"at":"x","scope":"agent","kind":"external","actor":"external",'
            b'"state":"s","entries":["\\ud800"]}\n',
            id="escaped-surrogate",
        ),
        pytest.param(
            b'{"v":1,"id":2,"at":"x","scope":["agent"],"kind":"edit","actor":"tool","state":"s"}\n',
            id="mistyped-field",
        ),
        pytest.param(
            b'{"v":true,"id":1,"at":"x","scope":"agent","kind":"edit","actor":"tool","state":"s"}\n',
            id="boolean-version-would-duplicate-a-revision",
        ),
    ],
)
def test_unreadable_history_lines_are_skipped(
    service: MemoryService, workspace: Path, agents_root: Path, damage: bytes
) -> None:
    service.add_entry(workspace, "agent", "A", writer=_TOOL)
    history_file = agents_root / "coder" / "memory-history.jsonl"
    with history_file.open("ab") as handle:
        handle.write(damage)

    service.add_entry(workspace, "agent", "B", writer=_TOOL)

    assert [(r.id, r.kind, r.run_id) for r in service.history(workspace, "coder")] == [
        (1, "edit", "r-1"),
        (2, "edit", "r-1"),
    ]
    # The new revision is a line of its own, so it is read back after a restart.
    last = json.loads(history_file.read_bytes().splitlines()[-1])
    assert (last["id"], last["actor"], last["run_id"]) == (2, "tool", "r-1")
    assert service.entries_at(workspace, "coder", 2)["agent"] == ["A", "B"]


@pytest.mark.parametrize("missing", [1, 2])
def test_gap_hides_unconfirmed_scope_until_its_next_verified_state(
    service: MemoryService, workspace: Path, agents_root: Path, missing: int
) -> None:
    if missing == 2:
        service.add_entry(workspace, "agent", "A", writer=_TOOL)
    service.add_entry(workspace, "agent", "B", writer=_TOOL)
    service.add_entry(workspace, "user", "C", writer=_TOOL)
    path = agents_root / "coder" / "memory-history.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    lines[missing - 1] = b"{torn revision}\n" if missing == 2 else b""
    damaged = b"".join(lines)
    path.write_bytes(damaged)

    target = missing + 1
    if missing == 2:
        assert service.entries_at(workspace, "coder", 1) == {"agent": ["A"], "user": []}
        with pytest.raises(MemoryError, match="revision 3.*agent"):
            service.compare(workspace, "coder", 1, 3)
    with pytest.raises(MemoryError, match=rf"revision {target}.*agent"):
        service.entries_at(workspace, "coder", target)
    assert path.read_bytes() == damaged
    with pytest.raises(MemoryError, match=rf"revision {target}.*agent"):
        service.compare(workspace, "coder", target)

    current = {"agent": ["A", "B"] if missing == 2 else ["B"], "user": ["C"]}
    assert service.entries_at(workspace, "coder") == current
    assert service.entries_at(workspace, "coder", target + 1) == current
    with pytest.raises(MemoryError, match=rf"revision {target}.*agent"):
        service.entries_at(workspace, "coder", target)


@pytest.mark.parametrize(
    ("numbers", "scopes", "missing", "damage"),
    [
        ((1, 4, 5, 2, 3), ("agent", "agent", "user", "user", "user"), 1, "deleted"),
        ((1, 5, 6, 2, 3), ("agent", "agent", "user", "user", "user"), 1, "deleted"),
        ((1, 4, 5, 2, 3), ("agent", "user", "agent", "user", "agent"), 1, "invalid"),
        ((5, 1, 2, 3, 4), ("agent", "agent", "user", "agent", "user"), 3, "torn"),
    ],
)
def test_later_numbers_do_not_mask_a_missing_revision_in_an_irregular_history(
    service: MemoryService,
    workspace: Path,
    agents_root: Path,
    numbers: tuple[int, ...],
    scopes: tuple[MemoryScope, ...],
    missing: int,
    damage: str,
) -> None:
    for i, scope in enumerate(scopes):
        service.add_entry(workspace, scope, str(i), writer=_TOOL)
    path = agents_root / "coder" / "memory-history.jsonl"
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    target = numbers[missing + 1]
    for row, number in zip(rows, numbers, strict=True):
        row["id"] = number
    lines = [json.dumps(row).encode() + b"\n" for row in rows]
    intact = b"".join(lines)
    path.write_bytes(intact)
    expected = {
        name: [str(i) for i, scope in enumerate(scopes[: missing + 2]) if scope == name]
        for name in ("agent", "user")
    }
    assert service.entries_at(workspace, "coder", target) == expected
    if damage == "deleted":
        assert service.entries_at(workspace, "coder", numbers[1])["user"] == []
        lines[missing] = b""
    elif damage == "torn":
        lines[missing] = b"{\n"
    else:
        lines[missing] = json.dumps({**rows[missing], "actor": False}).encode() + b"\n"
    path.write_bytes(b"".join(lines))
    with pytest.raises(MemoryError, match=rf"revision {target}.*{rows[missing]['scope']}"):
        service.entries_at(workspace, "coder", target)
    with pytest.raises(MemoryError):
        service.compare(workspace, "coder", numbers[missing - 1], target)
    path.write_bytes(intact)
    assert service.entries_at(workspace, "coder", target) == expected


def test_append_after_torn_tail_requires_fresh_evidence_for_the_other_scope(
    service: MemoryService, workspace: Path, agents_root: Path
) -> None:
    service.add_entry(workspace, "agent", "A", writer=_TOOL)
    service.add_entry(workspace, "user", "B", writer=_TOOL)
    service.add_entry(workspace, "agent", "C", writer=_TOOL)
    path = agents_root / "coder" / "memory-history.jsonl"
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    for row, number in zip(rows, (5, 1, 2), strict=True):
        row["id"] = number
    path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows) + b"{")

    service.add_entry(workspace, "user", "D", writer=_TOOL)
    with pytest.raises(MemoryError, match="revision 6.*agent"):
        service.entries_at(workspace, "coder", 6)
    current = {"agent": ["A", "C"], "user": ["B", "D"]}
    assert service.entries_at(workspace, "coder") == current
    assert service.entries_at(workspace, "coder", 7) == current


@pytest.mark.parametrize("existing", [False, True])
def test_sync_confirms_unchanged_scope_once_after_gap(
    service: MemoryService, workspace: Path, agents_root: Path, existing: bool
) -> None:
    if existing:
        service.add_entry(workspace, "user", "Preference", writer=_TOOL)
    service.add_entry(workspace, "agent", "Temporary", writer=_TOOL)
    service.remove_entry(workspace, "agent", 1, writer=_TOOL)
    path = agents_root / "coder" / "memory-history.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:-2] + lines[-1:]))
    # The removal still replays to the right Agent hash, but that does not
    # confirm the User state, including an initially empty one.
    with pytest.raises(MemoryError, match="user"):
        service.entries_at(workspace, "coder", len(lines))
    revisions = service.history(workspace, "coder")
    confirmation = revisions[-1]
    assert (confirmation.id, confirmation.scope, confirmation.kind, confirmation.changes) == (
        len(lines) + 1,
        "user",
        "baseline",
        (),
    )
    assert service.entries_at(workspace, "coder", confirmation.id) == {
        "agent": [],
        "user": ["Preference"] if existing else [],
    }
    assert service.history(workspace, "coder") == revisions


@pytest.mark.parametrize("damaged_baseline", [b"", b"{torn revision}", b'{"v": 2, "id": 1}'])
def test_history_sync_recovers_current_entries_after_a_skipped_revision(
    service: MemoryService, workspace: Path, agents_root: Path, damaged_baseline: bytes
) -> None:
    workspace.mkdir()
    memory_file = workspace / "MEMORY.md"
    memory_file.write_text("- Existing fact.\n", encoding="utf-8")
    service.add_entry(workspace, "agent", "Added fact.", writer=_TOOL)
    service.add_entry(workspace, "user", "Preference.", writer=_TOOL)
    history_file = agents_root / "coder" / "memory-history.jsonl"
    baseline, edit, other_scope = history_file.read_bytes().splitlines()
    assert json.loads(baseline)["kind"] == "baseline"
    original_history = b"\n".join((damaged_baseline, edit, other_scope, b""))
    history_file.write_bytes(original_history)
    original_memory = memory_file.read_bytes()

    revisions = service.history(workspace, "coder")

    assert [(r.id, r.kind) for r in revisions] == [(2, "edit"), (3, "edit"), (4, "external")]
    assert revisions[-1].entries == ("Existing fact.", "Added fact.")
    with pytest.raises(MemoryError, match="2"):
        service.entries_at(workspace, "coder", 2)
    # A verified change to the user scope cannot prove the Agent scope intact.
    with pytest.raises(MemoryError, match="3"):
        service.entries_at(workspace, "coder", 3)
    with pytest.raises(MemoryError, match="2"):
        service.compare(workspace, "coder", 2)
    with pytest.raises(MemoryError, match="2"):
        service.compare(workspace, "coder", 4, 2)
    assert service.entries_at(workspace, "coder", 4)["agent"] == list(revisions[-1].entries)
    assert service.entries_at(workspace, "coder") == {
        "user": ["Preference."],
        "agent": ["Existing fact.", "Added fact."],
    }
    assert service.history(workspace, "coder") == revisions
    assert history_file.read_bytes().startswith(original_history)
    assert memory_file.read_bytes() == original_memory

    # Repairing the replay preserves the actual Memory file and permits undoing
    # the readable edit without removing the fact from the skipped baseline.
    service.revert(workspace, [2], writer=_RPC)
    assert [entry.content for entry in service.list_entries(workspace, "agent")] == [
        "Existing fact."
    ]


def test_unavailable_history_is_not_restarted_as_an_empty_log(
    service: MemoryService,
    tmp_path: Path,
    agents_root: Path,
    deny_access: Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "elsewhere"
    service.add_entry(workspace, "agent", "First fact.", writer=_TOOL)
    history_file = agents_root / "coder" / "memory-history.jsonl"
    original = history_file.read_bytes()
    deny_access(history_file)

    with pytest.raises(MemoryError):
        service.history(workspace, "coder")
    added = service.add_entry(workspace, "agent", "Second fact.", writer=_TOOL)

    assert added.revision is None
    monkeypatch.undo()
    assert history_file.read_bytes() == original
    assert [(r.id, r.kind) for r in service.history(workspace, "coder")] == [
        (1, "edit"),
        (2, "external"),
    ]
    assert service.entries_at(workspace, "coder")["agent"] == ["First fact.", "Second fact."]

    # A readable Workspace can outlive an outage of the owner's directory.
    # Its unchanged file must remain editable when the history comes back.
    deny_access(agents_root)
    _, version = service.list_entries_with_version(workspace, "agent", "coder")
    monkeypatch.undo()
    changed = service.replace_entry(
        workspace, "agent", 1, "Updated fact.", writer=_RPC, expected_scope_version=version
    )
    assert changed.revision == 3
    with pytest.raises(MemoryError):
        service.remove_entry(workspace, "agent", 1, writer=_RPC, expected_scope_version=version)
    assert service.list_entries(workspace, "agent")[0].content == "Updated fact."


@pytest.mark.parametrize(
    ("stage", "error"),
    [
        ("record", MemoryError("failed to write Memory history")),
        ("record", RuntimeError("history defect")),
        ("sync", MemoryError("failed to observe the outside edit")),
    ],
    ids=["history-io-failure", "unexpected-history-error", "missed-external-edit"],
)
def test_a_failing_history_never_fails_a_change(
    service: MemoryService,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stage: str,
    error: Exception,
) -> None:
    service.add_entry(workspace, "user", "Prefers German.", writer=_TOOL)
    service.add_entry(workspace, "agent", "Uses pytest.", writer=_TOOL)
    expected = ["Uses pytest."]
    if stage == "sync":
        with (workspace / "MEMORY.md").open("a", encoding="utf-8") as handle:
            handle.write("- Uses Ruff.\n")
        expected.append("Uses Ruff.")

    def failing_record(*_args: object, **_kwargs: object) -> None:
        raise error

    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING, logger="vbot.memory"):
        patch.setattr(MemoryHistory, stage, failing_record)
        added = service.add_entry(workspace, "agent", "Deploys from main.", writer=_TOOL)

    # Ordinary edits still succeed, and their missed writes are observed later.
    assert added.revision is None
    assert [(r.id, r.scope, r.kind) for r in service.history(workspace, "coder")[2:]] == [
        (3, "agent", "external"),
    ]
    assert service.entries_at(workspace, "coder", None) == {
        "user": ["Prefers German."],
        "agent": [*expected, "Deploys from main."],
    }
    logged = [r for r in caplog.records if r.name == "vbot.memory" and r.levelno >= logging.WARNING]
    assert len(logged) == 1


@pytest.mark.parametrize("append_happened", [False, True], ids=["before-append", "after-append"])
def test_revert_resumes_history_after_its_files_are_written(
    service: MemoryService,
    workspace: Path,
    agents_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    append_happened: bool,
) -> None:
    service.add_entry(workspace, "user", "Prefers German.", writer=_TOOL)
    service.add_entry(workspace, "agent", "Uses pytest.", writer=_TOOL)
    record = MemoryHistory.record

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        if append_happened:
            record(*args, **kwargs)
        raise MemoryError("history write failed")

    with monkeypatch.context() as patch:
        patch.setattr(MemoryHistory, "record", interrupted)
        with pytest.raises(MemoryRevertIncompleteError) as failure:
            service.revert(workspace, [1, 2], writer=_RPC)
    assert failure.value.pending
    assert (workspace / "USER.md").read_bytes() == b""
    assert (workspace / "MEMORY.md").read_bytes() == b""
    reopened = MemoryService(history_root=agents_root)
    assert [r.kind for r in reopened.history(workspace, "coder")] == ["edit", "edit"]
    with pytest.raises(MemoryError):
        reopened.add_entry(workspace, "agent", "A new fact.", writer=_RPC)

    (workspace / "MEMORY.md").write_bytes(b"- Later user edit.\n")
    retry = reopened.revert(workspace, [2, 1], writer=MemoryWriter(agent_id="coder"))
    assert [(r.id, r.scope, r.reverts, r.actor) for r in retry.revisions] == [
        (3, "user", (1,), "rpc"),
        (4, "agent", (2,), "rpc"),
    ]
    assert [(r.id, r.kind) for r in reopened.history(workspace, "coder")] == [
        (1, "edit"),
        (2, "edit"),
        (3, "revert"),
        (4, "revert"),
        (5, "external"),
    ]
    assert (workspace / "MEMORY.md").read_bytes() == b"- Later user edit.\n"


@pytest.mark.parametrize("replaced_file", [False, True], ids=["owner-renamed", "file-replaced"])
def test_revert_witnesses_after_an_interrupted_file_write(
    service: MemoryService,
    workspace: Path,
    agents_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    replaced_file: bool,
) -> None:
    service.add_entry(workspace, "user", "Prefers German.", writer=_TOOL)
    service.add_entry(workspace, "agent", "Uses pytest.", writer=_TOOL)
    write = memory_module.atomic_write_bytes

    class Interrupted(BaseException):
        pass

    def interrupted(path: Path, data: bytes) -> None:
        if path.name == "MEMORY.md":
            raise Interrupted
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(memory_module, "atomic_write_bytes", interrupted)
        with pytest.raises(Interrupted):
            service.revert(workspace, [1, 2], writer=_RPC)
    assert (workspace / "USER.md").read_bytes() == b""
    original_agent = workspace / "MEMORY.md"
    original_bytes = original_agent.read_bytes()
    if replaced_file:
        replacement = workspace / "replacement"
        replacement.write_bytes(original_bytes)
        replacement.replace(original_agent)
        with pytest.raises(MemoryError):
            service.revert(workspace, [1, 2], writer=_RPC)
        assert original_agent.read_bytes() == original_bytes
        assert (workspace / "USER.md").read_bytes() == b""
        return

    renamed_home = agents_root / "renamed"
    workspace.parent.rename(renamed_home)
    new_owner = MemoryWriter(agent_id="renamed", actor="rpc")
    reopened = MemoryService(history_root=agents_root)
    result = reopened.revert(renamed_home / "workspace", [1, 2], writer=new_owner)
    assert result.changed == ("user", "agent")
    assert [r.reverts for r in result.revisions] == [(1,), (2,)]
    assert reopened.entries_at(renamed_home / "workspace", "renamed") == {
        "user": [],
        "agent": [],
    }

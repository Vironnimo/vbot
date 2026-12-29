"""Contracts of a writable Skill home's history, archive, pins and background rules."""

from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from core.skills import _authoring_archive as archive_module
from core.skills import _history as history_module
from core.skills import _revert as revert_module
from core.skills._history import SkillHistory
from core.skills.authoring import (
    HUMAN_WRITER,
    SkillAuthoringError,
    SkillAuthoringService,
    SkillProtectedError,
    SkillRevertConflictError,
    SkillRevertIncompleteError,
    SkillWriter,
)
from tests.directory_links import link_directory

AGENT = SkillWriter(actor="agent", session_id="s-1", run_id="r-1", run_kind="user")
REFLECTION = SkillWriter(actor="reflection", session_id="s-2", run_id="r-2", run_kind="reflection")


def skill_document(name: str = "demo", body: str = "# Demo\n", author: str | None = None) -> str:
    metadata = f"metadata:\n  vbot:\n    author: {author}\n" if author else ""
    return f"---\nname: {name}\ndescription: Do a demo task.\n{metadata}---\n\n{body}"


@pytest.fixture
def service() -> SkillAuthoringService:
    return SkillAuthoringService()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "skills"


def history_lines(root: Path) -> list[dict[str, Any]]:
    content = (root.parent / "skill-history.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in content.splitlines()]


def summary(service: SkillAuthoringService, root: Path, name: str | None = None) -> list[tuple]:
    return [
        (revision.id, revision.skill, revision.kind, revision.actor)
        for revision in service.history(root, name)
    ]


@pytest.mark.parametrize("subject_created_at", [None, "2026-10-29T12:00:00.000001Z"])
@pytest.mark.parametrize(
    "base_writer", [AGENT, SkillWriter(actor="extension")], ids=["agent", "extension"]
)
def test_every_write_records_its_writer_and_files(
    service: SkillAuthoringService,
    root: Path,
    subject_created_at: str | None,
    base_writer: SkillWriter,
) -> None:
    writer = replace(base_writer, subject_created_at=subject_created_at)
    service.create(root, "demo", skill_document(), writer=writer)
    service.write_file(root, "demo", "references/notes.md", "notes\r\n", writer=writer)
    service.rewrite(root, "demo", "SKILL.md", lambda text: text + "More.\n", writer=HUMAN_WRITER)
    result = service.remove_file(root, "demo", "references/notes.md", writer=HUMAN_WRITER)

    assert result.revision == 4
    assert summary(service, root) == [
        (4, "demo", "change", "human"),
        (3, "demo", "change", "human"),
        (2, "demo", "change", writer.actor),
        (1, "demo", "create", writer.actor),
    ]
    assert summary(service, root, "demo")[:1] == [(4, "demo", "change", "human")]
    assert len(service.history(root, limit=2)) == 2
    first, second, *_ = history_lines(root)
    assert (first.get("session_id"), first.get("run_id"), first.get("run_kind")) == (
        writer.session_id,
        writer.run_id,
        writer.run_kind,
    )
    assert first.get("subject_created_at") == second.get("subject_created_at") == subject_created_at
    assert "subject_created_at" not in history_lines(root)[2]
    # Decode the durable format from a different path, without the writer's cache.
    reopened = root.parent / "reopened" / "skills"
    reopened.parent.mkdir()
    shutil.copyfile(root.parent / "skill-history.jsonl", reopened.parent / "skill-history.jsonl")
    loaded = SkillHistory(reopened).revisions()
    assert loaded[0].actor == loaded[0].origin == writer.actor
    assert [revision.subject_created_at for revision in loaded] == [
        subject_created_at,
        subject_created_at,
        None,
        None,
    ]
    assert "subject_created_at" not in loaded[0].to_dict()
    # A file change records the hash before, the hash after and the exact text after.
    [created] = second["files"]
    assert (created["path"], created["change"], created["before"]) == (
        "references/notes.md",
        "created",
        None,
    )
    assert created["text"] == "notes\n"
    removed = history_lines(root)[3]["files"][0]
    assert (removed["change"], removed["before"], removed["after"]) == (
        "deleted",
        created["after"],
        None,
    )
    record = service.record(root, "demo")
    assert record is not None
    assert (record.origin, record.pinned, record.changed_by) == (writer.actor, False, "human")
    assert record.created_at == first["at"]


@pytest.mark.parametrize(
    ("author", "origin"),
    [("agent", "agent"), ("human", "human"), (None, "human")],
    ids=["agent-author", "human-author", "no-author"],
)
def test_a_skill_found_without_history_gets_a_baseline(
    service: SkillAuthoringService, root: Path, author: str | None, origin: str
) -> None:
    package = root / "found"
    package.mkdir(parents=True)
    (package / "SKILL.md").write_text(skill_document("found", author=author), encoding="utf-8")

    records = service.records(root)

    assert records["found"].origin == origin
    assert summary(service, root) == [(1, "found", "baseline", "external")]
    # Origin stays fixed at creation; a later human edit does not change it.
    service.edit(root, "found", skill_document("found"), writer=HUMAN_WRITER)
    assert service.records(root)["found"].origin == origin


@pytest.mark.parametrize(
    ("folder", "observe_home_first"), [("folder", False), ("my.package", True)]
)
def test_history_finds_a_removed_skill_by_its_last_declaration(
    service: SkillAuthoringService, root: Path, folder: str, observe_home_first: bool
) -> None:
    package = root / folder
    package.mkdir(parents=True)
    (package / "SKILL.md").write_text(skill_document("declared"), encoding="utf-8")
    assert folder in service.records(root)
    assert service.history(root) == service.history(root, "declared")
    assert [r.kind for r in service.history(root)] == ["baseline"]
    package.rename(root.parent / "removed")
    if observe_home_first:
        service.history(root)
    removed, baseline = service.history(root, "declared")
    assert (removed.kind, removed.skill, removed.live) == ("external", "declared", False)
    assert removed.package_name == baseline.package_name == folder
    assert service.history(root) == [removed, baseline]
    assert service.history(root, "declared", before=removed.id) == [baseline]
    assert service.records(root) == {}


def test_unusable_declaration_cannot_break_history_on_removal(
    service: SkillAuthoringService, root: Path
) -> None:
    package = root / "folder"
    package.mkdir(parents=True)
    (package / "SKILL.md").write_text('---\nname: "\\uD800"\n---\n', encoding="utf-8")
    service.records(root)
    package.rename(root.parent / "removed")
    removed, baseline = service.history(root)
    assert removed.skill == baseline.skill == "folder"
    assert removed.live is False


def test_changes_outside_vbot_are_recorded_before_the_next_write(
    service: SkillAuthoringService, root: Path
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    (root / "demo" / "SKILL.md").write_text(skill_document(body="Edited by hand.\n"))
    (root / "demo" / "assets").mkdir()
    (root / "demo" / "assets" / "logo.bin").write_bytes(b"\xff\x00")

    service.write_file(root, "demo", "references/a.md", "a\n", writer=AGENT)

    assert summary(service, root) == [
        (3, "demo", "change", "agent"),
        (2, "demo", "external", "external"),
        (1, "demo", "create", "agent"),
    ]
    external = history_lines(root)[1]["files"]
    assert [(item["path"], item["change"], "text" in item) for item in external] == [
        ("SKILL.md", "updated", True),
        # Binary content is recorded by its hash only.
        ("assets/logo.bin", "created", False),
    ]

    shutil.rmtree(root / "demo")

    removed = service.history(root, "demo")[0].to_dict()
    assert (removed["kind"], removed["actor"], removed["live"]) == ("external", "external", False)
    assert {item["change"] for item in removed["files"]} == {"deleted"}


@pytest.mark.parametrize("denied_entry", ["SKILL.md", "references", "references/guide.md"])
def test_history_and_revert_do_not_treat_unreadable_files_as_deleted(
    service: SkillAuthoringService,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    deny_access: Callable[[Path], None],
    denied_entry: str,
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    changed = service.write_file(root, "demo", "references/guide.md", "Guide.", writer=AGENT)
    before = service.recorded_revisions(root)
    assert changed.revision is not None
    deny_access(root / "demo" / denied_entry)

    with pytest.raises(SkillAuthoringError):
        service.history(root)
    with pytest.raises(SkillAuthoringError):
        service.check_revert(root, [changed.revision], writer=HUMAN_WRITER)
    assert service.recorded_revisions(root) == before

    monkeypatch.undo()
    assert service.history(root) == list(reversed(before))
    assert changed.path.read_text(encoding="utf-8") == "Guide."


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(b'{"v": 1, "id": "broken"}\nnot json\n', id="invalid-lines"),
        pytest.param(b'{"v":1,"id":2,"at":"', id="incomplete-last-line"),
    ],
)
def test_unreadable_history_lines_are_skipped(
    service: SkillAuthoringService,
    root: Path,
    damage: bytes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    with (root.parent / "skill-history.jsonl").open("ab") as handle:
        handle.write(damage)
    SkillHistory._logs.clear()

    with caplog.at_level(logging.WARNING, logger="vbot.skills.history"):
        service.write_file(root, "demo", "references/a.md", "a\n", writer=AGENT)
        SkillHistory._logs.clear()
        assert summary(service, root) == [
            (2, "demo", "change", "agent"),
            (1, "demo", "create", "agent"),
        ]

    assert any("unreadable Skill history lines" in record.message for record in caplog.records)


def test_history_sees_a_replacement_that_kept_the_old_file_metadata(
    service: SkillAuthoringService, root: Path
) -> None:
    service.create(root, "demo", skill_document(), writer=HUMAN_WRITER)
    assert service.recorded_revisions(root)[0].actor == "human"
    log = root.parent / "skill-history.jsonl"
    original = log.stat()
    replacement = log.with_suffix(".replacement")
    replacement.write_bytes(log.read_bytes().replace(b'"actor":"human"', b'"actor":"agent"'))
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    replacement.replace(log)

    assert service.recorded_revisions(root)[0].actor == "agent"


def test_a_failing_history_never_fails_an_attended_write(
    service: SkillAuthoringService, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.create(root, "demo", skill_document(author="agent"), writer=AGENT)

    def failing(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(SkillHistory, "append", failing)
        patch.setattr(SkillHistory, "observe", failing)
        written = service.write_file(root, "demo", "references/a.md", "a\n", writer=AGENT)
        # A background writer cannot know whether the user pinned it, so it is refused.
        with pytest.raises(SkillProtectedError) as refused:
            service.write_file(root, "demo", "references/b.md", "b\n", writer=REFLECTION)

    assert written.revision is None
    assert (root / "demo" / "references" / "a.md").is_file()
    assert refused.value.reason == "unknown"
    # The missed change is noticed as an external one.
    assert summary(service, root)[0] == (2, "demo", "external", "external")


def test_background_writers_leave_pinned_skills_alone(
    service: SkillAuthoringService, root: Path
) -> None:
    service.create(root, "demo", skill_document(), writer=HUMAN_WRITER)
    service.set_pinned(root, "demo", True, writer=HUMAN_WRITER)
    before = (root / "demo" / "SKILL.md").read_bytes()
    # The same rule answers ahead of a write, so a background list can mark it.
    assert service.background_protection(root) == {"demo": "pinned"}

    for action in (
        lambda: service.edit(root, "demo", skill_document(body="x\n"), writer=REFLECTION),
        lambda: service.write_file(root, "demo", "references/a.md", "a", writer=REFLECTION),
        lambda: service.delete(root, "demo", writer=REFLECTION),
    ):
        with pytest.raises(SkillProtectedError) as refused:
            action()
        assert refused.value.reason == "pinned"

    assert (root / "demo" / "SKILL.md").read_bytes() == before
    # Attended Agents are not limited by pins.
    service.write_file(root, "demo", "references/a.md", "a\n", writer=AGENT)

    # A hand edit of the declared name cannot evade the package's existing pin.
    document = root / "demo" / "SKILL.md"
    document.write_text(skill_document(name="renamed"), encoding="utf-8")
    before = document.read_bytes()
    for protected_action in (
        lambda: service.check_writable(root, "renamed", writer=REFLECTION),
        lambda: service.delete(root, "renamed", writer=REFLECTION),
    ):
        with pytest.raises(SkillProtectedError) as refused:
            protected_action()
        assert refused.value.reason == "pinned"
    assert document.read_bytes() == before


def test_background_writers_refuse_a_package_undo_cannot_address(
    service: SkillAuthoringService, root: Path
) -> None:
    package = root / " package"
    package.mkdir(parents=True)
    document = package / "SKILL.md"
    document.write_text(skill_document(), encoding="utf-8")
    with pytest.raises(SkillAuthoringError):
        service.delete(root, "demo", writer=REFLECTION)
    assert document.read_text(encoding="utf-8") == skill_document()
    assert not service.archived(root)


def test_background_writers_change_unpinned_skills_whoever_created_them(
    service: SkillAuthoringService, root: Path
) -> None:
    service.create(root, "user-made", skill_document("user-made"), writer=HUMAN_WRITER)
    service.create(root, "agent-made", skill_document("agent-made"), writer=AGENT)
    service.create(root, "learned", skill_document("learned"), writer=REFLECTION)
    assert service.background_protection(root) == {}

    service.edit(root, "user-made", skill_document("user-made", body="New.\n"), writer=REFLECTION)
    service.edit(root, "agent-made", skill_document("agent-made", body="New.\n"), writer=REFLECTION)
    service.delete(root, "agent-made", writer=REFLECTION, absorbed_into="learned")

    record = service.record(root, "learned")
    assert record is not None and record.origin == "reflection"
    [archived] = service.archived(root)
    assert (archived.name, archived.reason, archived.absorbed_into, archived.archived_by) == (
        "agent-made",
        "absorbed",
        "learned",
        "reflection",
    )


@pytest.mark.parametrize(
    "writer", [AGENT, SkillWriter(actor="extension")], ids=["agent", "extension"]
)
def test_pins_are_recorded_and_only_people_pin(
    service: SkillAuthoringService,
    root: Path,
    writer: SkillWriter,
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)

    pinned = service.set_pinned(root, "demo", True, writer=HUMAN_WRITER)
    unchanged = service.set_pinned(root, "demo", True, writer=HUMAN_WRITER)

    assert (pinned.revision, unchanged.revision) == (2, None)
    assert service.records(root)["demo"].pinned is True
    with pytest.raises(SkillAuthoringError, match="Only a person"):
        service.set_pinned(root, "demo", False, writer=writer)
    if writer.actor == "extension":
        for attempt in (service.check_revert, service.revert):
            with pytest.raises(
                SkillAuthoringError, match="Extension writers cannot change Skill pins"
            ):
                attempt(root, [int(pinned.revision or 0)], writer=writer)
        assert service.records(root)["demo"].pinned is True
    service.set_pinned(root, "demo", False, writer=HUMAN_WRITER)
    assert summary(service, root)[:2] == [
        (3, "demo", "unpin", "human"),
        (2, "demo", "pin", "human"),
    ]
    if writer.actor == "extension":
        # A revert of a human revert is still a pin mutation, not a loophole.
        [reverted] = service.revert(root, [3], writer=HUMAN_WRITER)
        for attempt in (service.check_revert, service.revert):
            with pytest.raises(
                SkillAuthoringError, match="Extension writers cannot change Skill pins"
            ):
                attempt(root, [reverted.id], writer=writer)


@pytest.mark.parametrize("existing_folder", ["demo", "other-folder"])
def test_archived_skills_are_restored_with_their_provenance_or_purged(
    service: SkillAuthoringService, root: Path, existing_folder: str
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    service.set_pinned(root, "demo", True, writer=HUMAN_WRITER)
    first = service.delete(root, "demo", writer=HUMAN_WRITER)
    # An unfamiliar reason does not make the rest of the archive record unreadable.
    log = root.parent / "skill-history.jsonl"
    log.write_bytes(log.read_bytes().replace(b'"reason":"deleted"', b'"reason":"future"'))
    assert service.archived(root)[0].reason is None
    service.create(root, "demo", skill_document(body="Second.\n"), writer=HUMAN_WRITER)
    live = root / existing_folder
    if live != root / "demo":
        (root / "demo").rename(live)
    previous_history = history_lines(root)

    with pytest.raises(SkillAuthoringError):
        service.restore(root, str(first.archive_id), writer=HUMAN_WRITER)
    assert "Second." in (live / "SKILL.md").read_text(encoding="utf-8")
    assert (first.path / "SKILL.md").is_file()
    assert history_lines(root) == previous_history
    if live != root / "demo":
        live.rename(root / "demo")

    second = service.delete(root, "demo", writer=HUMAN_WRITER)
    # Only the exact entry name counts: a case variant opens it on Windows but
    # names no archive the history knows.
    with pytest.raises(SkillAuthoringError, match="not found"):
        service.restore(root, str(first.archive_id).upper(), writer=HUMAN_WRITER)
    restored = service.restore(root, str(first.archive_id), writer=HUMAN_WRITER)

    assert restored.name == "demo"
    assert "Second." not in (root / "demo" / "SKILL.md").read_text(encoding="utf-8")
    record = service.record(root, "demo")
    assert record is not None and (record.origin, record.pinned) == ("agent", True)
    assert [entry.archive_id for entry in service.archived(root)] == [second.archive_id]

    purged = service.purge(root, str(second.archive_id))

    assert (purged.name, service.archived(root)) == ("demo", [])
    with pytest.raises(SkillAuthoringError, match="not found"):
        service.restore(root, str(second.archive_id), writer=HUMAN_WRITER)
    with pytest.raises(SkillAuthoringError, match="Illegal archive id"):
        service.purge(root, "../skills")
    # On Windows "C:.." joins the archive as its parent, the home's data directory.
    with pytest.raises(SkillAuthoringError, match="not found"):
        service.purge(root, f"{root.drive or 'C:'}..")
    assert (root / "demo" / "SKILL.md").is_file()


@pytest.mark.parametrize("declaration", [None, "occupied"], ids=["missing-document", "renamed"])
def test_restore_checks_the_archived_document_before_admitting_a_move(
    service: SkillAuthoringService, root: Path, declaration: str | None
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    service.create(root, "occupied", skill_document("occupied"), writer=AGENT)
    deleted = service.delete(root, "demo", writer=HUMAN_WRITER)
    document = deleted.path / "SKILL.md"
    if declaration is None:
        document.unlink()
    else:
        document.write_text(skill_document(declaration), encoding="utf-8")
    previous_history = history_lines(root)

    with pytest.raises(SkillAuthoringError):
        service.restore(root, str(deleted.archive_id), writer=HUMAN_WRITER)
    assert not (root.parent / "skill-restore.json").exists()
    assert deleted.revision is not None
    for attempt in (service.check_revert, service.revert):
        with pytest.raises(SkillAuthoringError) as error:
            attempt(root, [deleted.revision], writer=HUMAN_WRITER)
        assert not isinstance(error.value, SkillRevertIncompleteError)
    assert not (root / "demo").exists()
    assert deleted.path.is_dir()
    assert history_lines(root) == previous_history


def test_restore_keeps_the_archive_while_its_history_cannot_be_read(
    service: SkillAuthoringService, root: Path, monkeypatch: pytest.MonkeyPatch, deny_access
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    service.set_pinned(root, "demo", True, writer=HUMAN_WRITER)
    deleted = service.delete(root, "demo", writer=HUMAN_WRITER)
    archive_id = str(deleted.archive_id)
    original = history_lines(root)
    deny_access(root.parent / "skill-history.jsonl")

    with pytest.raises(SkillAuthoringError):
        service.restore(root, archive_id, writer=HUMAN_WRITER)
    assert deleted.path.is_dir()
    assert not (root / "demo").exists()

    monkeypatch.undo()
    assert history_lines(root) == original
    service.restore(root, archive_id, writer=HUMAN_WRITER)
    record = service.record(root, "demo")
    assert record is not None and (record.origin, record.pinned) == ("agent", True)


def test_pin_and_history_follow_the_package_after_a_declared_rename(
    service: SkillAuthoringService, root: Path
) -> None:
    folder = root / "package"
    document = folder / "SKILL.md"
    folder.mkdir(parents=True)
    document.write_text(skill_document("former", author="agent"), encoding="utf-8")
    first_pin = service.set_pinned(root, "package", True, writer=HUMAN_WRITER)
    original = service.records(root)["package"]
    assert all("package" not in line for line in history_lines(root))

    document.write_text(skill_document("renamed", author="agent"), encoding="utf-8")
    assert service.record(root, "renamed") == original
    service.set_pinned(root, "renamed", False, writer=HUMAN_WRITER)
    service.set_pinned(root, "renamed", True, writer=HUMAN_WRITER)
    archived = service.delete(root, "renamed", writer=HUMAN_WRITER)
    assert service.archived(root)[0].name == "renamed"
    history = service.history(root, "renamed")
    assert first_pin.revision in {revision.id for revision in history}
    archive_revision = history[0]
    assert archive_revision.id == archived.revision
    assert archive_revision.to_dict()["skill"] == "renamed"
    assert "package" not in archive_revision.to_dict()
    assert [item.path for item in archive_revision.files] == ["SKILL.md"]

    # A new package using either the former declaration or the same folder
    # starts independently; the archived package keeps its original pin.
    service.create(root, "former", skill_document("former"), writer=HUMAN_WRITER)
    service.create(root, "package", skill_document("package"), writer=HUMAN_WRITER)
    assert not any(record.pinned for record in service.records(root).values())
    assert first_pin.revision not in {r.id for r in service.history(root, "former")}
    with pytest.raises(SkillAuthoringError):
        service.restore(root, str(archived.archive_id), writer=HUMAN_WRITER)
    assert (archived.path / "SKILL.md").is_file()
    service.delete(root, "package", writer=HUMAN_WRITER)

    recovered = SkillAuthoringService()
    restored = recovered.restore(root, str(archived.archive_id), writer=HUMAN_WRITER)
    assert (restored.name, restored.path) == ("renamed", folder)
    assert root / "former" != restored.path
    record = recovered.records(root)["package"]
    assert (record.origin, record.created_at, record.pinned) == (
        original.origin,
        original.created_at,
        True,
    )
    with pytest.raises(SkillProtectedError):
        recovered.check_writable(root, "renamed", writer=REFLECTION)
    # A folder of the same spelling as the live declaration is ambiguous.
    conflicting = root / "renamed"
    conflicting.mkdir()
    (conflicting / "SKILL.md").write_text(skill_document("different"), encoding="utf-8")
    assert recovered.record(root, "renamed") is None
    with pytest.raises(SkillAuthoringError):
        recovered.history(root, "renamed")
    with pytest.raises(SkillAuthoringError):
        recovered.set_pinned(root, "renamed", False, writer=HUMAN_WRITER)
    assert recovered.records(root)["package"].pinned
    assert not recovered.records(root)["renamed"].pinned


@pytest.mark.parametrize(
    ("failure", "name"),
    [
        ("before-append", "demo"),
        ("during-history-sync", "demo"),
        ("after-move", "demo"),
        ("after-move", "renamed"),
    ],
)
def test_restore_retry_keeps_provenance_and_pin_without_recording_twice(
    service: SkillAuthoringService,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    name: str,
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    service.write_file(root, "demo", "references/guide.md", "Guide", writer=AGENT)
    service.set_pinned(root, "demo", True, writer=HUMAN_WRITER)
    original = service.records(root)["demo"]
    destination = root / "demo"
    if name != "demo":
        (destination / "SKILL.md").write_text(skill_document(name), encoding="utf-8")
    deleted = service.delete(root, name, writer=HUMAN_WRITER)
    archive_id = str(deleted.archive_id)
    append, sync_directory = SkillHistory.append, archive_module.sync_directory

    def fail_sync(_descriptor: int) -> None:
        raise OSError("history fsync failed")

    def append_restore(history: SkillHistory, **fields: Any) -> history_module.SkillRevision:
        if fields.get("kind") != "restore":
            return append(history, **fields)
        if failure == "before-append":
            raise OSError("history is read-only")
        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", fail_sync)
            return append(history, **fields)

    def sync_after_move(path: Path) -> None:
        if path == root and destination.exists():
            raise OSError("directory sync failed")
        sync_directory(path)

    with monkeypatch.context() as patch:
        if failure == "after-move":
            patch.setattr(archive_module, "sync_directory", sync_after_move)
        else:
            patch.setattr(SkillHistory, "append", append_restore)
        with pytest.raises(SkillAuthoringError, match="Retry restoring archive"):
            service.restore(root, archive_id, writer=AGENT)
    assert destination.is_dir() == (failure == "after-move")
    assert deleted.path.is_dir() == (failure != "after-move")

    # Reopen the service, including the case where an append reached disk even
    # though its fsync failed. Listing and history leave the pending restore intact.
    reopened = SkillAuthoringService()
    assert [entry.archive_id for entry in reopened.archived(root)] == [archive_id]
    assert all(revision.kind != "restore" for revision in reopened.history(root, name))
    assert all(revision.kind != "restore" for revision in reopened.recorded_revisions(root))
    with pytest.raises(SkillAuthoringError, match="Retry restoring archive"):
        reopened.purge(root, archive_id)
    if failure == "after-move":
        with pytest.raises(SkillAuthoringError, match="pending restore"):
            reopened.set_pinned(root, "demo", False, writer=HUMAN_WRITER)
    else:
        with pytest.raises(SkillAuthoringError, match="pending restore"):
            reopened.create(root, "demo", skill_document(), writer=HUMAN_WRITER)
    reopened.create(root, "unrelated", skill_document("unrelated"), writer=HUMAN_WRITER)

    restored = reopened.restore(root, archive_id, writer=HUMAN_WRITER)
    [revision] = [r for r in reopened.history(root, name) if r.kind == "restore"]
    assert [r for r in reopened.recorded_revisions(root) if r.kind == "restore"] == [revision]
    assert revision.id == restored.revision
    assert (revision.actor, revision.run_id) == (AGENT.actor, AGENT.run_id)
    assert "restore_transaction" not in revision.to_dict()
    assert {change.path for change in restored.changes} == {"SKILL.md", "references/guide.md"}
    record = reopened.records(root)["demo"]
    assert (record.origin, record.created_at, record.pinned) == (
        original.origin,
        original.created_at,
        True,
    )
    assert reopened.archived(root) == []
    with pytest.raises(SkillProtectedError, match="pinned"):
        reopened.check_writable(root, name, writer=REFLECTION)


def test_pending_restore_leaves_an_outside_destination_and_replaced_archive_untouched(
    service: SkillAuthoringService, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    deleted = service.delete(root, "demo", writer=HUMAN_WRITER)
    archive_id = str(deleted.archive_id)
    rename = Path.rename

    def lock_archive(path: Path, destination: Path) -> Path:
        if path == deleted.path:
            raise PermissionError("package in use")
        return rename(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", lock_archive)
        with pytest.raises(SkillAuthoringError, match="Retry restoring archive"):
            service.restore(root, archive_id, writer=HUMAN_WRITER)

    other = root / "another-folder"
    other.mkdir()
    document = other / "SKILL.md"
    document.write_text(skill_document(body="Outside copy"), encoding="utf-8")
    with pytest.raises(SkillAuthoringError, match="appeared during the restore"):
        service.restore(root, archive_id, writer=HUMAN_WRITER)
    assert "Outside copy" in document.read_text(encoding="utf-8")
    other.rename(root.parent / "outside")

    held = deleted.path.rename(root.parent / "held")
    deleted.path.mkdir()
    (deleted.path / "SKILL.md").write_text(skill_document(body="Replacement"), encoding="utf-8")
    with pytest.raises(SkillAuthoringError, match="changed or is missing"):
        service.restore(root, archive_id, writer=HUMAN_WRITER)
    assert not (root / "demo").exists()
    deleted.path.rename(root.parent / "replacement")
    held.rename(deleted.path)
    service.restore(root, archive_id, writer=HUMAN_WRITER)
    assert "Replacement" not in (root / "demo" / "SKILL.md").read_text(encoding="utf-8")


def test_publish_moves_a_skill_into_another_home_with_its_provenance(
    service: SkillAuthoringService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "agent" / "skills"
    target = tmp_path / "global" / "skills"
    service.create(source, "demo", skill_document(), writer=REFLECTION)
    service.write_file(source, "demo", "references/notes.md", "notes", writer=AGENT)
    service.create(target, "taken", skill_document("taken"), writer=HUMAN_WRITER)
    service.create(source, "taken", skill_document("taken"), writer=AGENT)

    with pytest.raises(SkillAuthoringError, match="already exists"):
        service.publish(source, target, "taken", writer=AGENT)
    renamed_folder = (target / "taken").rename(target / "renamed-taken")
    with pytest.raises(SkillAuthoringError, match="already exists"):
        service.publish(source, target, "taken", writer=AGENT)
    assert (source / "taken" / "SKILL.md").is_file()
    assert (renamed_folder / "SKILL.md").is_file()
    assert not (target / "taken").exists()

    rename = Path.rename
    remove_tree = shutil.rmtree
    original_document = (source / "demo" / "SKILL.md").read_bytes()
    external_change: str | None = None
    displaced = tmp_path / "externally-moved-publication"

    def refuse_source_archive(path: Path, destination: Path) -> Path:
        if path == source / "demo":
            if external_change == "edited":
                (target / "demo" / "references" / "notes.md").write_text("external edit")
            elif external_change == "replaced":
                rename(target / "demo", displaced)
                shutil.copytree(displaced, target / "demo")
            raise PermissionError("source is locked")
        return rename(path, destination)

    def refuse_copy_cleanup(path: Path, **kwargs: Any) -> None:
        if path == target / "demo":
            if cleanup_mode == "partial":
                (path / "SKILL.md").unlink()
            raise PermissionError("copy is locked")
        remove_tree(path, **kwargs)

    for cleanup_mode in ("complete", "blocked", "partial"):
        cleanup_fails = cleanup_mode != "complete"
        with monkeypatch.context() as patch:
            patch.setattr(Path, "rename", refuse_source_archive)
            if cleanup_fails:
                patch.setattr(shutil, "rmtree", refuse_copy_cleanup)
            with pytest.raises(SkillAuthoringError if cleanup_fails else PermissionError):
                service.publish(source, target, "demo", writer=AGENT)
        assert (source / "demo" / "SKILL.md").read_bytes() == original_document
        assert (source / "demo" / "references" / "notes.md").read_text() == "notes"
        assert (target / "demo").exists() is cleanup_fails
        assert not any(item.skill == "demo" for item in service.recorded_revisions(target))
        assert service.archived(source) == []
        if cleanup_mode == "partial":
            assert not (target / "demo" / "SKILL.md").exists()
            assert (target / "demo" / "references" / "notes.md").read_text() == "notes"
            with pytest.raises(SkillAuthoringError):
                service.delete(target, "demo", writer=HUMAN_WRITER)
        if cleanup_fails:
            remove_tree(target / "demo")

    for external_change in ("edited", "replaced"):
        with monkeypatch.context() as patch:
            patch.setattr(Path, "rename", refuse_source_archive)
            with pytest.raises(SkillAuthoringError) as failure:
                service.publish(source, target, "demo", writer=AGENT)
        assert (source / "demo" / "SKILL.md").read_bytes() == original_document
        assert (source / "demo" / "references" / "notes.md").read_text() == "notes"
        assert (target / "demo" / "SKILL.md").read_bytes() == original_document
        assert (target / "demo" / "references" / "notes.md").read_text() == (
            "external edit" if external_change == "edited" else "notes"
        )
        assert (target / "demo").as_posix() in str(failure.value)
        assert not any(item.skill == "demo" for item in service.recorded_revisions(target))
        assert service.archived(source) == []
        remove_tree(target / "demo")
        if external_change == "replaced":
            remove_tree(displaced)

    external_change = None
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "private.md"
    outside_file.write_text("outside content", encoding="utf-8")
    link_directory(source / "demo" / "assets", outside)
    published = service.publish(source, target, "demo", writer=AGENT)

    assert (published.operation, published.path) == ("publish", target / "demo" / "SKILL.md")
    assert (target / "demo" / "references" / "notes.md").read_text(encoding="utf-8") == "notes"
    assert (target / "demo" / "assets").resolve() == outside.resolve()
    assert [change.path for change in published.changes] == [
        "SKILL.md",
        "references/notes.md",
    ]
    assert outside_file.read_text(encoding="utf-8") == "outside content"
    # The target's history starts with a create by the publisher; the package
    # keeps the origin it had in the source home.
    [revision] = service.history(target, "demo")
    assert (revision.kind, revision.actor) == ("create", "agent")
    assert [file.path for file in revision.files] == ["SKILL.md", "references/notes.md"]
    record = service.record(target, "demo")
    assert record is not None and record.origin == "reflection"
    assert (source / "taken").is_dir() and not (source / "demo").exists()
    [entry] = service.archived(source)
    assert (entry.archive_id, entry.reason) == (published.archive_id, "published")

    service.restore(source, str(entry.archive_id), writer=HUMAN_WRITER)

    assert (source / "demo" / "SKILL.md").is_file() and (target / "demo" / "SKILL.md").is_file()


@pytest.mark.parametrize(
    ("absorbed_into", "match"),
    [("demo", "cannot absorb itself"), ("missing", "Skill 'missing' not found")],
)
def test_absorbed_into_names_another_skill_of_the_home(
    service: SkillAuthoringService, root: Path, absorbed_into: str, match: str
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)

    with pytest.raises(SkillAuthoringError, match=match):
        service.delete(root, "demo", writer=AGENT, absorbed_into=absorbed_into)

    assert (root / "demo" / "SKILL.md").is_file()


def test_archived_skill_finds_an_absorbed_name_after_its_files_are_purged(
    service: SkillAuthoringService, root: Path
) -> None:
    service.create(root, "old", skill_document("old"), writer=AGENT)
    service.create(root, "new", skill_document("new"), writer=AGENT)
    archived = service.delete(root, "old", writer=AGENT, absorbed_into="new")
    service.purge(root, str(archived.archive_id))

    entry = service.archived_skill(root, "old")

    assert entry is not None
    assert (entry.absorbed_into, entry.available) == ("new", False)
    assert service.archived_skill(root, "never") is None


def test_archived_skill_follows_later_merges_to_the_skill_holding_it(
    service: SkillAuthoringService, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def at(day: int) -> None:
        stamp = f"2026-09-{day:02d}T08:00:00.000000Z"
        monkeypatch.setattr(history_module, "utc_now_timestamp", lambda: stamp)

    for name in ("notes", "tips", "guide"):
        service.create(root, name, skill_document(name), writer=AGENT)
    at(10)
    service.delete(root, "notes", writer=AGENT, absorbed_into="tips")
    at(11)
    service.delete(root, "tips", writer=AGENT, absorbed_into="guide")

    entry = service.archived_skill(root, "notes")

    assert entry is not None
    assert (entry.absorbed_into, entry.holder, entry.holder_since) == (
        "tips",
        "guide",
        "2026-09-11T08:00:00.000000Z",
    )
    # Merges that end at a deleted Skill, or lead back to one they passed, hold nothing.
    service.delete(root, "guide", writer=AGENT)
    dead_end = service.archived_skill(root, "notes")
    assert dead_end is not None and dead_end.holder is None
    service.create(root, "notes", skill_document("notes"), writer=AGENT)
    service.create(root, "tips", skill_document("tips"), writer=AGENT)
    at(12)
    service.delete(root, "tips", writer=AGENT, absorbed_into="notes")
    at(1)
    service.delete(root, "notes", writer=AGENT)
    looping = [service.archived_skill(root, name) for name in ("notes", "tips")]
    assert [(entry.absorbed_into, entry.holder) for entry in looping if entry] == [
        ("tips", None),
        ("notes", None),
    ]


def test_linked_package_keeps_a_distinct_name_without_inheriting_target_history(
    service: SkillAuthoringService, root: Path
) -> None:
    previous = root / "previous"
    previous.mkdir(parents=True)
    (previous / "SKILL.md").write_text(skill_document("guide"), encoding="utf-8")
    archived = service.delete(root, "guide", writer=HUMAN_WRITER)
    assert archived.revision is not None

    # A document without a declared name loads once under each folder's name.
    target = root / "guide"
    target.mkdir()
    (target / "SKILL.md").write_text("---\ndescription: Demo.\n---\nGuide.\n", encoding="utf-8")
    service.create(root, "notes", skill_document("notes"), writer=HUMAN_WRITER)
    service.delete(root, "notes", writer=HUMAN_WRITER, absorbed_into="guide")
    link_directory(root / "other", target)

    assert service.record(root, "other") is None
    assert service.history(root, "other") == []
    with pytest.raises(SkillAuthoringError):
        service.set_pinned(root, "other", True, writer=HUMAN_WRITER)
    assert not service.records(root)["guide"].pinned
    entry = service.archived_skill(root, "notes")
    assert entry is not None and entry.holder == "guide"

    # Both names still count when checking a restore before it starts.
    for attempt in (service.check_revert, service.revert):
        with pytest.raises(SkillAuthoringError):
            attempt(root, [archived.revision], writer=HUMAN_WRITER)
        assert not (root.parent / "skill-revert.json").exists()


@pytest.mark.parametrize("folder", ["original", "other.package"])
def test_archived_holder_follows_the_original_package_when_its_name_is_reused(
    service: SkillAuthoringService, root: Path, folder: str
) -> None:
    for name in ("notes", "guide"):
        service.create(root, name, skill_document(name), writer=HUMAN_WRITER)
    # A merge target written outside vBot has no history yet.
    target = root / folder
    target.mkdir()
    document = target / "SKILL.md"
    document.write_text(skill_document("original"), encoding="utf-8")
    service.delete(root, "notes", writer=HUMAN_WRITER, absorbed_into="original")

    document.write_text(skill_document("renamed"), encoding="utf-8")
    SkillHistory._logs.clear()
    reopened = SkillAuthoringService()
    entry = reopened.archived_skill(root, "notes")
    assert entry is not None and (entry.absorbed_into, entry.holder) == ("original", "renamed")
    moved = reopened.delete(root, "renamed", writer=HUMAN_WRITER, absorbed_into="guide")
    reopened.purge(root, str(moved.archive_id))
    reopened.create(root, "original", skill_document("original"), writer=HUMAN_WRITER)

    SkillHistory._logs.clear()
    entry = reopened.archived_skill(root, "notes")
    assert entry is not None and entry.holder == "guide"
    removed = reopened.delete(root, "guide", writer=HUMAN_WRITER)
    entry = reopened.archived_skill(root, "notes")
    assert entry is not None and entry.holder is None
    reopened.restore(root, str(removed.archive_id), writer=HUMAN_WRITER)
    entry = reopened.archived_skill(root, "notes")
    assert entry is not None and entry.holder == "guide"


def test_legacy_archive_without_target_history_does_not_guess_a_holder(
    service: SkillAuthoringService, root: Path
) -> None:
    service.create(root, "notes", skill_document("notes"), writer=HUMAN_WRITER)
    service.create(root, "guide", skill_document("guide"), writer=HUMAN_WRITER)
    service.delete(root, "notes", writer=HUMAN_WRITER, absorbed_into="guide")
    history = root.parent / "skill-history.jsonl"
    # An old merge may have archived the source without observing the target.
    history.write_text(
        "".join(
            json.dumps(line) + "\n" for line in history_lines(root) if line["skill"] != "guide"
        ),
        encoding="utf-8",
    )

    entry = service.archived_skill(root, "notes")
    assert entry is not None and (entry.absorbed_into, entry.holder) == ("guide", None)
    assert (root / "guide" / "SKILL.md").is_file()


def test_support_file_history_uses_the_spelling_on_disk(
    service: SkillAuthoringService, root: Path
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    path = "references/Notes/Guide.md"
    alias = path.lower()
    service.write_file(root, "demo", path, "original", writer=AGENT)
    if not (root / "demo" / alias).is_file():
        pytest.skip("case-sensitive filesystem")
    updated = service.write_file(root, "demo", alias, "edited", writer=AGENT)
    patched = service.rewrite(root, "demo", alias, str.upper, writer=AGENT)
    removed = service.remove_file(root, "demo", alias, writer=AGENT)
    assert [updated.revision, patched.revision, removed.revision] == [3, 4, 5]
    assert [(r.actor, r.files[0].path, r.files[0].change) for r in service.history(root)[:3]] == [
        ("agent", path, "deleted"),
        ("agent", path, "updated"),
        ("agent", path, "updated"),
    ]
    service.revert(root, [3, 4, 5], writer=HUMAN_WRITER)
    assert (root / "demo" / path).read_bytes() == b"original"
    assert service.history(root)[0].kind == "revert"


def test_document_history_uses_the_spelling_on_disk(
    service: SkillAuthoringService, root: Path
) -> None:
    path = root / "demo" / "skill.md"
    path.parent.mkdir(parents=True)
    original = skill_document().encode()
    path.write_bytes(original)
    if not (path.parent / "SKILL.md").is_file():
        pytest.skip("case-sensitive filesystem")
    service.edit(root, "demo", skill_document(body="First"), writer=AGENT)
    service.rewrite(root, "demo", "SKILL.md", lambda s: s.replace("First", "Second"), writer=AGENT)
    assert [(r.kind, r.files[0].path, r.files[0].change) for r in service.history(root)] == [
        ("change", "skill.md", "updated"),
        ("change", "skill.md", "updated"),
        ("baseline", "skill.md", "created"),
    ]
    service.revert(root, [2, 3], writer=HUMAN_WRITER)
    assert path.read_bytes() == original
    assert service.history(root)[0].kind == "revert"


def test_revert_returns_files_to_their_earlier_text(
    service: SkillAuthoringService, root: Path
) -> None:
    notes = root / "demo" / "references" / "a.md"
    service.create(root, "demo", skill_document(), writer=AGENT)
    service.write_file(root, "demo", "references/a.md", "one\n", writer=HUMAN_WRITER)
    notes.write_bytes(b"one\r\n")
    service.write_file(root, "demo", "references/a.md", "two\n", writer=AGENT)
    service.write_file(root, "demo", "references/b.md", "b\n", writer=AGENT)
    assert [revision.kind for revision in service.history(root)][:3] == [
        "change",
        "change",
        "external",
    ]

    [reverted] = service.revert(root, [4], writer=HUMAN_WRITER)

    # The exact earlier bytes come back, CRLF included.
    assert notes.read_bytes() == b"one\r\n"
    assert (reverted.kind, reverted.reverts, reverted.actor) == ("revert", (4,), "human")
    # A revert is a revision of its own and can be reverted.
    service.revert(root, [reverted.id], writer=HUMAN_WRITER)
    assert notes.read_bytes() == b"two\r\n"
    # Reverting the creation of a file removes it.
    service.revert(root, [5], writer=HUMAN_WRITER)
    assert not (root / "demo" / "references" / "b.md").exists()


@pytest.mark.parametrize("interrupted_at", ["sync", "rmdir"])
def test_grouped_revert_simulates_file_and_directory_replacements(
    service: SkillAuthoringService, root: Path, monkeypatch: pytest.MonkeyPatch, interrupted_at: str
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    name = "references/index"
    path = root / "demo" / name
    service.write_file(root, "demo", name, "original", writer=AGENT)
    service.remove_file(root, "demo", name, writer=AGENT)
    service.write_file(root, "demo", f"{name}/part/entries.md", "entries", writer=AGENT)
    # Even an untracked empty folder prevents the parent from being pruned.
    extra = path / "extra"
    extra.mkdir()
    for attempt in (service.check_revert, service.revert):
        with pytest.raises(SkillAuthoringError) as error:
            attempt(root, [3, 4], writer=HUMAN_WRITER)
        assert not isinstance(error.value, SkillRevertIncompleteError)
        assert (path / "part/entries.md").is_file()
    extra.rmdir()
    service.check_revert(root, [3, 4], writer=HUMAN_WRITER)

    # Stop after pruning part/ but before pruning index/ or advancing the cursor.
    original = revert_module.sync_directory if interrupted_at == "sync" else Path.rmdir

    def interrupt(directory: Path) -> None:
        if directory == path:
            raise PermissionError("simulated directory failure")
        original(directory)

    with monkeypatch.context() as patch:
        if interrupted_at == "sync":
            patch.setattr(revert_module, "sync_directory", interrupt)
        else:
            patch.setattr(Path, "rmdir", interrupt)
        with pytest.raises(SkillRevertIncompleteError):
            service.revert(root, [3, 4], writer=HUMAN_WRITER)
    assert path.is_dir() and not list(path.iterdir())
    restored = SkillAuthoringService().revert(root, [3, 4], writer=HUMAN_WRITER)
    assert path.read_bytes() == b"original"
    service.revert(root, [r.id for r in restored], writer=HUMAN_WRITER)
    assert (path / "part/entries.md").read_bytes() == b"entries"
    assert service.history(root)[0].kind == "revert"


def test_replay_of_one_external_revision_replacing_a_directory(
    service: SkillAuthoringService, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    service.write_file(root, "demo", "references/index", "before", writer=AGENT)
    path = root / "demo/references/index"
    path.unlink()
    path.mkdir()
    (path / "entry").write_bytes(b"outside")
    external = service.history(root)[0]

    def interrupt(*_args: object) -> None:
        raise OSError("cursor unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(revert_module, "write_cursor", interrupt)
        with pytest.raises(SkillRevertIncompleteError):
            service.revert(root, [external.id], writer=HUMAN_WRITER)
    assert path.read_bytes() == b"before"
    [restored] = service.revert(root, [external.id], writer=HUMAN_WRITER)
    service.revert(root, [restored.id], writer=HUMAN_WRITER)
    assert (path / "entry").read_bytes() == b"outside"


@pytest.mark.parametrize("outside_change", [None, "edit", "remove"])
def test_retry_resumes_a_partial_revert_and_keeps_newer_outside_changes(
    service: SkillAuthoringService,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    outside_change: str | None,
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    service.write_file(root, "demo", "references/first.md", "first before\n", writer=AGENT)
    service.write_file(root, "demo", "references/second.md", "second before\n", writer=AGENT)
    first = service.write_file(root, "demo", "references/first.md", "first after\n", writer=AGENT)
    second = service.write_file(
        root, "demo", "references/second.md", "second after\n", writer=AGENT
    )
    second_path = root / "demo" / "references" / "second.md"
    write = revert_module.atomic_write_bytes

    def fail_second_write(path: Path, data: bytes) -> None:
        if path.name == "first.md":
            if outside_change == "edit":
                second_path.write_bytes(b"Later user edit.\n")
            elif outside_change == "remove":
                second_path.unlink()
            raise OSError("controlled second-step failure")
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(revert_module, "atomic_write_bytes", fail_second_write)
        with pytest.raises(SkillRevertIncompleteError) as error:
            service.revert(
                root, [int(first.revision or 0), int(second.revision or 0)], writer=HUMAN_WRITER
            )

    assert (root / "demo" / "references" / "first.md").read_bytes() == b"first after\n"
    assert error.value.skill_names == ("demo",)
    if outside_change is None:
        assert second_path.read_bytes() == b"second before\n"
    elif outside_change == "edit":
        assert second_path.read_bytes() == b"Later user edit.\n"
    else:
        assert not second_path.exists()

    reopened = SkillAuthoringService()
    assert reopened.history(root)[0].id == second.revision
    restored = reopened.revert(root, error.value.revision_ids, writer=HUMAN_WRITER)
    assert [revision.reverts for revision in restored] == [(second.revision,), (first.revision,)]
    assert (root / "demo" / "references" / "first.md").read_bytes() == b"first before\n"
    if outside_change == "edit":
        assert second_path.read_bytes() == b"Later user edit.\n"
    elif outside_change == "remove":
        assert not second_path.exists()
    else:
        assert second_path.read_bytes() == b"second before\n"
        assert reopened.history(root)[0].actor == ("external" if outside_change else "human")


@pytest.mark.parametrize(
    ("interrupted_at", "name"),
    [("move-cursor", "demo"), ("history-fsync", "demo"), ("move-cursor", "renamed")],
)
def test_revert_resumes_a_pinned_archive_and_multiple_revisions(
    service: SkillAuthoringService,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    interrupted_at: str,
    name: str,
) -> None:
    service.create(root, "review", skill_document("review"), writer=AGENT)
    edited = service.edit(root, "review", skill_document("review", body="Later.\n"), writer=AGENT)
    service.create(root, "demo", skill_document(), writer=AGENT)
    service.set_pinned(root, "demo", True, writer=HUMAN_WRITER)
    original = service.records(root)["demo"]
    if name != "demo":
        (root / "demo" / "SKILL.md").write_text(skill_document(name), encoding="utf-8")
    archived = service.delete(root, name, writer=HUMAN_WRITER)
    targets = [int(edited.revision or 0), int(archived.revision or 0)]
    append = SkillHistory.append

    def interrupt_cursor(*_args: object) -> None:
        raise OSError("progress storage unavailable")

    def fail_sync(_descriptor: int) -> None:
        raise OSError("history fsync failed")

    def interrupt_append(history: SkillHistory, **fields: Any) -> history_module.SkillRevision:
        if fields.get("reverts") == (edited.revision,):
            with monkeypatch.context() as patch:
                patch.setattr(os, "fsync", fail_sync)
                return append(history, **fields)
        return append(history, **fields)

    with monkeypatch.context() as patch:
        if interrupted_at == "move-cursor":
            patch.setattr(revert_module, "write_cursor", interrupt_cursor)
        else:
            patch.setattr(SkillHistory, "append", interrupt_append)
        with pytest.raises(SkillRevertIncompleteError):
            service.revert(root, targets, writer=HUMAN_WRITER)

    assert (root / "demo" / "SKILL.md").is_file()
    assert not archived.path.exists()
    reopened = SkillAuthoringService()
    assert all(revision.kind != "revert" for revision in reopened.recorded_revisions(root))
    assert reopened.background_protection(root)["demo"] == "unknown"
    with pytest.raises(SkillAuthoringError, match="pending"):
        reopened.set_pinned(root, "demo", False, writer=HUMAN_WRITER)
    with pytest.raises(SkillRevertIncompleteError) as error:
        reopened.revert(root, targets[:1], writer=HUMAN_WRITER)
    assert error.value.revision_ids == tuple(reversed(targets))

    restored = reopened.revert(root, targets, writer=AGENT)
    assert [revision.reverts for revision in restored] == [(archived.revision,), (edited.revision,)]
    assert all(revision.actor == "human" for revision in restored)
    assert "Later." not in (root / "review" / "SKILL.md").read_text(encoding="utf-8")
    record = reopened.records(root)["demo"]
    assert (record.created_at, record.origin, record.pinned) == (
        original.created_at,
        original.origin,
        True,
    )
    assert {revision.id for revision in reopened.history(root) if revision.kind == "revert"} == {
        revision.id for revision in restored
    }


@pytest.mark.parametrize("archive", [False, True])
def test_revert_does_not_adopt_an_unrecorded_edit_as_the_file_to_delete(
    service: SkillAuthoringService, root: Path, monkeypatch: pytest.MonkeyPatch, archive: bool
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    relative = "references/a.md"
    created = service.write_file(root, "demo", relative, "first", writer=AGENT)
    assert created.revision is not None
    targets = [created.revision]
    if archive:
        deleted = service.delete(root, "demo", writer=HUMAN_WRITER)
        assert deleted.revision is not None
        targets.append(deleted.revision)
        path = deleted.path / relative
        path.write_bytes(b"outside edit")
    else:
        path = created.path
        observe = SkillHistory.observe

        def edit_after_observation(
            history: SkillHistory, skill: str, package: Path | None
        ) -> history_module.SkillRecord | None:
            record = observe(history, skill, package)
            path.write_bytes(b"outside edit")
            return record

        monkeypatch.setattr(SkillHistory, "observe", edit_after_observation)
    with pytest.raises(SkillAuthoringError) as error:
        service.revert(root, targets, writer=HUMAN_WRITER)
    assert not isinstance(error.value, SkillRevertIncompleteError)
    assert path.read_bytes() == b"outside edit"
    assert not (root.parent / "skill-revert.json").exists()
    if archive:
        service.revert(root, targets[-1:], writer=HUMAN_WRITER)
        assert created.path.read_bytes() == b"outside edit"


def test_revert_does_not_replace_a_file_created_during_restore(
    service: SkillAuthoringService, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    path = service.write_file(root, "demo", "references/a.md", "first", writer=AGENT).path
    removed = service.remove_file(root, "demo", "references/a.md", writer=AGENT)
    assert removed.revision is not None
    write = revert_module.atomic_write_bytes

    def outside_write(target: Path, data: bytes, **kwargs: Any) -> None:
        target.write_bytes(b"outside edit")
        write(target, data, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(revert_module, "atomic_write_bytes", outside_write)
        with pytest.raises(SkillRevertIncompleteError) as error:
            service.revert(root, [removed.revision], writer=HUMAN_WRITER)
    assert path.read_bytes() == b"outside edit"
    # A later redirect still leaves the same revert pending.
    outside = path.parent.rename(root.parent / "outside")
    link_directory(path.parent, outside)
    with pytest.raises(SkillRevertIncompleteError) as retry:
        service.revert(root, error.value.revision_ids, writer=HUMAN_WRITER)
    assert retry.value.revision_ids == error.value.revision_ids
    path.parent.rename(root.parent / "redirect")
    outside.rename(path.parent)
    path.unlink()
    service.revert(root, error.value.revision_ids, writer=HUMAN_WRITER)
    assert path.read_bytes() == b"first"


def test_revert_refuses_to_overwrite_a_later_change_and_changes_nothing(
    service: SkillAuthoringService, root: Path
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    service.create(root, "other", skill_document("other"), writer=AGENT)
    service.write_file(root, "other", "references/a.md", "first\n", writer=AGENT)
    service.write_file(root, "demo", "references/a.md", "first\n", writer=AGENT)
    service.write_file(root, "demo", "references/a.md", "second\n", writer=AGENT)
    before = len(service.history(root))

    # The check refuses exactly like the revert would, before it writes.
    for attempt in (service.check_revert, service.revert):
        with pytest.raises(SkillRevertConflictError) as conflict:
            attempt(root, [3, 4], writer=HUMAN_WRITER)

        assert (conflict.value.revision, conflict.value.later) == (4, 5)
        assert "revision 5" in str(conflict.value)
    assert (root / "other" / "references" / "a.md").is_file()
    assert len(service.history(root)) == before
    # A later revision named as related (such as an earlier revert of the same
    # change) does not block.
    service.check_revert(root, [3, 4], writer=HUMAN_WRITER, related=[5])
    assert len(service.recorded_revisions(root)) == before
    # Reverting the later change together with it succeeds.
    service.revert(root, [3, 4, 5], writer=HUMAN_WRITER)
    assert not (root / "demo" / "references").exists()
    assert not (root / "other" / "references").exists()


@pytest.mark.parametrize("before, after", [("demo", "other"), ("other", "demo")])
def test_grouped_revert_accounts_for_names_claimed_or_released_by_document_edits(
    service: SkillAuthoringService,
    root: Path,
    before: str,
    after: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    deleted = service.delete(root, "demo", writer=HUMAN_WRITER)
    document = root / "other-folder" / "SKILL.md"
    document.parent.mkdir()
    document.write_text(skill_document(before), encoding="utf-8")
    service.records(root)
    document.write_text(skill_document(after), encoding="utf-8")
    rename = service.history(root)[0]
    assert rename.kind == "external" and deleted.revision is not None
    targets = [deleted.revision, rename.id]

    if before == "demo":
        for attempt in (service.check_revert, service.revert):
            with pytest.raises(SkillAuthoringError) as error:
                attempt(root, targets, writer=HUMAN_WRITER)
            assert not isinstance(error.value, SkillRevertIncompleteError)
        assert document.read_text(encoding="utf-8") == skill_document(after)
        assert deleted.path.is_dir()
        assert not (root.parent / "skill-revert.json").exists()
    else:
        service.check_revert(root, targets, writer=HUMAN_WRITER)
        # A name free during planning can be taken while the revert is pending.
        original = revert_module.atomic_write_bytes

        def interrupt(path: Path, data: bytes) -> None:
            if path == document:
                raise PermissionError("document locked")
            original(path, data)

        with monkeypatch.context() as patch:
            patch.setattr(revert_module, "atomic_write_bytes", interrupt)
            with pytest.raises(SkillRevertIncompleteError):
                service.revert(root, targets, writer=HUMAN_WRITER)
        outside = root / "outside" / "SKILL.md"
        outside.parent.mkdir()
        outside.write_text(skill_document(before), encoding="utf-8")
        with pytest.raises(SkillRevertIncompleteError):
            service.revert(root, targets, writer=HUMAN_WRITER)
        assert document.read_text(encoding="utf-8") == skill_document(after)
        assert deleted.path.is_dir()
        outside.unlink()
        service.revert(root, targets, writer=HUMAN_WRITER)
        assert document.read_text(encoding="utf-8") == skill_document(before)
        assert (root / "demo" / "SKILL.md").is_file()
        assert not deleted.path.exists()


def test_revert_moves_skills_between_the_home_and_the_archive_and_flips_pins(
    service: SkillAuthoringService, root: Path
) -> None:
    service.create(root, "demo", skill_document(), writer=AGENT)
    pinned = service.set_pinned(root, "demo", True, writer=HUMAN_WRITER)
    service.revert(root, [int(pinned.revision or 0)], writer=HUMAN_WRITER)
    assert service.records(root)["demo"].pinned is False
    deleted = service.delete(root, "demo", writer=HUMAN_WRITER)

    alias = root / "other-folder"
    alias.mkdir()
    (alias / "SKILL.md").write_text(skill_document(body="Live copy.\n"), encoding="utf-8")
    previous_history = history_lines(root)
    for attempt in (service.check_revert, service.revert):
        with pytest.raises(SkillAuthoringError):
            attempt(root, [int(deleted.revision or 0)], writer=HUMAN_WRITER)
    assert "Live copy." in (alias / "SKILL.md").read_text(encoding="utf-8")
    assert (deleted.path / "SKILL.md").is_file()
    assert history_lines(root) == previous_history
    (alias / "SKILL.md").unlink()
    alias.rmdir()

    [restored] = service.revert(root, [int(deleted.revision or 0)], writer=HUMAN_WRITER)

    record = service.record(root, "demo")
    assert record is not None and (record.origin, record.pinned) == ("agent", False)
    assert service.archived(root) == []
    # Neither an occupied archive slot nor an unreadable leftover cursor
    # may strand the whole home behind a pending revert.
    for occupied in (deleted.path, root.parent / "skill-revert-progress.json"):
        occupied.write_bytes(b"outside")
        for attempt in (service.check_revert, service.revert):
            with pytest.raises(SkillAuthoringError):
                attempt(root, [restored.id], writer=HUMAN_WRITER)
        assert occupied.read_bytes() == b"outside"
        assert not (root.parent / "skill-revert.json").exists()
        occupied.unlink()

    # Undoing the creation would discard every later change, so it names the first.
    with pytest.raises(SkillRevertConflictError) as conflict:
        service.revert(root, [1], writer=HUMAN_WRITER)
    assert conflict.value.later == 2
    # Reverting it with every later revision undoes them newest first.
    service.revert(root, [revision.id for revision in service.history(root)], writer=HUMAN_WRITER)
    assert not (root / "demo").exists()
    assert [entry.reason for entry in service.archived(root)] == ["deleted"]


def test_revert_refuses_what_the_history_cannot_restore(
    service: SkillAuthoringService, root: Path
) -> None:
    package = root / "found"
    (package / "assets").mkdir(parents=True)
    (package / "SKILL.md").write_text(skill_document("found"), encoding="utf-8")
    (package / "assets" / "data.bin").write_bytes(b"\xff\x00")
    service.records(root)
    (package / "assets" / "data.bin").write_bytes(b"\xff\x01")
    service.edit(root, "found", skill_document("found", body="x\n"), writer=HUMAN_WRITER)

    with pytest.raises(SkillAuthoringError, match="first recorded state"):
        service.revert(root, [1], writer=HUMAN_WRITER)
    with pytest.raises(SkillAuthoringError, match="no earlier text of assets/data.bin"):
        service.revert(root, [2], writer=HUMAN_WRITER)
    with pytest.raises(SkillAuthoringError, match="does not exist"):
        service.revert(root, [99], writer=HUMAN_WRITER)
    # A document replacement once recorded as creation on a case-insensitive
    # filesystem cannot be undone by deleting the package's only document.
    [document] = service.history(root)[0].files
    mistaken = SkillHistory(root).append(
        skill="found",
        kind="change",
        actor="human",
        files=[replace(document, change="created", before=None)],
    )
    with pytest.raises(SkillAuthoringError):
        service.revert(root, [mistaken.id], writer=HUMAN_WRITER)
    assert (package / "SKILL.md").is_file()
    # Names from a hand-edited history never reach outside the home, also not a
    # drive-relative "C:..", which joins as the parent directory on Windows.
    unsafe: tuple[tuple[dict[str, Any], str], ...] = (
        (
            {
                "skill": "found",
                "files": [{"path": "assets/C:../../SKILL.md", "change": "deleted", "before": "0"}],
            },
            "unsafe file path",
        ),
        ({"skill": "C:.."}, "unsafe Skill name"),
        ({"skill": "found", "package": "C:.."}, "unsafe Skill name"),
        (
            {"skill": "ghost", "kind": "archive", "live": False, "archive_id": "C:.."},
            "unsafe archive",
        ),
    )
    for revision_id, (fields, problem) in enumerate(unsafe, start=len(service.history(root)) + 1):
        line: dict[str, Any] = {"v": 1, "id": revision_id, "at": "2026-01-01T00:00:00.000000Z"}
        line |= {"kind": "change", "actor": "human", "files": [], **fields}
        with (root.parent / "skill-history.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")
        with pytest.raises(SkillAuthoringError, match=problem):
            service.revert(root, [revision_id], writer=HUMAN_WRITER)
    assert (root / "found" / "SKILL.md").is_file()

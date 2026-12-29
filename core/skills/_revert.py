"""Revert of recorded Skill revisions inside the Skill authoring owner.

A revert plans every inverse before touching the packages. Its durable intent
lets the same request finish the package changes and the history after an
interruption. A revision cannot be reverted while a later revision outside
the request changed the same part of that Skill: one of its files, its pin, or
its presence in the home. Revisions the caller names as related (such as earlier
reverts of the same change) never block. Each reverted revision records one
``revert`` revision.
"""

from __future__ import annotations

import errno
import hashlib
import stat
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from uuid import uuid4

from core.skills._authoring_documents import _archived_name, _projected_name, _scanned_folder
from core.skills._history import (
    FileState,
    SkillHistory,
    SkillRevision,
    declared_origin,
    diff_states,
    existing_package,
    file_state,
    package_state,
)
from core.skills._packages import excluded, is_redirect
from core.skills._revert_journal import (
    PackageIdentity,
    RevertAction,
    RevertJournal,
    RevertStep,
    finish_journal,
    read_cursor,
    read_journal,
    write_cursor,
    write_journal,
)
from core.skills.skills import SKILL_FILENAME, SkillRegistry
from core.utils.atomic import atomic_write_bytes, sync_directory
from core.utils.file_status import exists_strict, is_dir_strict, is_link_status, stat_or_none
from core.utils.ids import is_reserved_name, new_id
from core.utils.timestamps import utc_now_timestamp


class RevertError(ValueError):
    """A revert that cannot run; nothing was changed."""


class RevertConflictError(RevertError):
    """A later revision changed the same part of the Skill."""

    def __init__(self, revision: int, later: int, skill: str) -> None:
        super().__init__(
            f"Revision {revision} cannot be reverted: revision {later} later changed the "
            f"same part of Skill '{skill}'. Revert revision {later} together with it."
        )
        self.revision = revision
        self.later = later
        self.skill = skill


class RevertIncompleteError(RevertError):
    """A revert stopped and retains its plan for a retry.

    ``skills`` names the Skills whose packages may be left part-way.
    """

    def __init__(self, message: str, skills: Sequence[str], revisions: Sequence[int]) -> None:
        super().__init__(message)
        self.skills = tuple(skills)
        self.revisions = tuple(revisions)


@dataclass(frozen=True)
class RevertActor:
    actor: str
    session_id: str | None = None
    run_id: str | None = None
    run_kind: str | None = None
    subject_created_at: str | None = None


@dataclass
class _Step:
    target: SkillRevision
    action: RevertAction
    archive_id: str | None = None
    reason: str | None = None
    absorbed_into: str | None = None
    writes: dict[str, str | None] = field(default_factory=dict)
    pinned: bool | None = None
    origin: str | None = None
    created_at: str | None = None

    @property
    def skill(self) -> str:
        return self.target.skill

    @property
    def package_name(self) -> str:
        return self.target.package_name


@dataclass
class _PackageSnapshot:
    source: Path
    identity: PackageIdentity
    expected: dict[str, str]
    writes: dict[str, FileState | None] = field(default_factory=dict)
    # Only open directories touched by the plan. Include untracked entries:
    # even a link or an empty subdirectory prevents rmdir from pruning a parent.
    children: dict[Path, dict[Path, str]] = field(default_factory=dict)

    def _entries(self, directory: Path) -> dict[Path, str]:
        if directory not in self.children:
            if self.writes.get(directory.relative_to(self.source).as_posix()) is not None:
                raise RevertError(f"A file occupies the Skill directory path: {directory}")
            self.children[directory] = {child: child.name for child in directory.iterdir()}
        return self.children[directory]

    def replace_file(self, relative: str, new: FileState | None, revision: int) -> FileState | None:
        """Simulate mkdir and empty-parent cleanup as well as file contents."""
        target = _package_path(self.source, relative, revision)
        parent = self.source
        for part in target.parent.relative_to(self.source).parts:
            entries = self._entries(parent)
            child = parent / part
            if child not in entries:
                if new is None:
                    return None
                entries[child] = part
                self.children[child] = {}
            elif entries[child] != part:
                raise RevertError(f"Revision {revision} names an ambiguous path: {relative}")
            parent = child
        entries = self._entries(parent)
        old = None
        if target in entries:
            if entries[target] != target.name or target in self.children:
                raise RevertError(f"A different entry occupies the Skill file path: {relative}")
            old = self.writes[relative] if relative in self.writes else file_state(target)
        self.writes[relative] = new
        if new is not None:
            entries[target] = target.name
        elif old is not None:
            del entries[target]
            while parent != self.source and not self.children[parent]:
                del self.children[parent]
                del self.children[parent.parent][parent]
                parent = parent.parent
        return old

    def files(self) -> dict[str, FileState]:
        files = package_state(self.source)
        for path, state in self.writes.items():
            if state is None:
                files.pop(path, None)
            else:
                files[path] = state
        return files


def check_revert(
    history: SkillHistory,
    root: Path,
    revision_ids: Sequence[int],
    *,
    related: Collection[int] = (),
    allow_pin_changes: bool = True,
) -> None:
    """Check that :func:`revert_revisions` would run now; change no package.

    Raises what the revert raises before changing anything. Outside changes of
    the named Skills are recorded first. The caller holds the authoring write lock.
    """
    journal = read_journal(root)
    if journal is not None:
        _check_retry(journal, revision_ids, allow_pin_changes)
    else:
        steps = _plan(history, root, revision_ids, related, allow_pin_changes=allow_pin_changes)
        _prepare(history, steps, RevertActor("human"))


def revert_revisions(
    history: SkillHistory,
    root: Path,
    revision_ids: Sequence[int],
    actor: RevertActor,
    *,
    related: Collection[int] = (),
    allow_pin_changes: bool = True,
) -> list[SkillRevision]:
    """Revert the named revisions, or finish their already admitted plan."""
    journal = read_journal(root)
    new_plan = journal is None
    if journal is None:
        steps = _plan(history, root, revision_ids, related, allow_pin_changes=allow_pin_changes)
        journal = _prepare(history, steps, actor)
    else:
        _check_retry(journal, revision_ids, allow_pin_changes)
    try:
        if new_plan:
            write_journal(root, journal)
        return _finish(history, root, journal)
    except (OSError, RevertError) as error:
        if new_plan:
            saved = read_journal(root)
            if saved is None:
                raise RevertError(f"The Skill revert could not be saved. {error}") from error
            journal = saved
        ids = ", ".join(str(revision) for revision in journal.revisions)
        raise RevertIncompleteError(
            f"The Skill revert is pending. Resolve the error and retry revisions {ids}. {error}",
            sorted({step.revision.skill for step in journal.steps}),
            journal.revisions,
        ) from error


def _check_retry(
    journal: RevertJournal, revision_ids: Sequence[int], allow_pin_changes: bool
) -> None:
    if tuple(sorted(set(revision_ids), reverse=True)) != journal.revisions:
        ids = ", ".join(str(revision) for revision in journal.revisions)
        raise RevertIncompleteError(
            f"A Skill revert is pending. Retry revisions {ids} together.",
            sorted({step.revision.skill for step in journal.steps}),
            journal.revisions,
        )
    if not allow_pin_changes and any(step.action == "pin" for step in journal.steps):
        raise RevertError("Extension writers cannot change Skill pins through revision reverts.")


def _plan(
    history: SkillHistory,
    root: Path,
    revision_ids: Sequence[int],
    related: Collection[int],
    *,
    allow_pin_changes: bool,
) -> list[_Step]:
    """Check the named revisions and plan their inverses, newest first."""
    if not revision_ids:
        raise RevertError("Name at least one revision to revert.")
    targets: list[SkillRevision] = []
    for revision_id in sorted(set(revision_ids), reverse=True):
        revision = history.revision(revision_id)
        if revision is None:
            raise RevertError(f"Revision {revision_id} does not exist in this Skill home.")
        targets.append(revision)
    for target in targets:
        _skill_path(root, target.skill)
    for package_name in {target.package_name for target in targets}:
        _skill_path(root, package_name)
        history.observe(package_name, live_package(root, package_name))
    _check_conflicts(history, targets, related)
    steps = [_inverse(history, root, target) for target in targets]
    if not allow_pin_changes and any(step.action == "pin" for step in steps):
        raise RevertError("Extension writers cannot change Skill pins through revision reverts.")
    _simulate(root, history.archive_root, steps)
    return steps


def live_package(root: Path, skill: str) -> Path | None:
    """Return the live package directory of *skill* in *root*, if any."""
    return existing_package(root / skill)


def _live_after(step: _Step) -> bool | None:
    if step.action == "archive":
        return False
    if step.action == "restore":
        return True
    return None


def _overlaps(revision: SkillRevision, later: SkillRevision) -> bool:
    if revision.moves or later.moves:
        return True
    if revision.pinned is not None and later.pinned is not None:
        return True
    return bool({item.path for item in revision.files} & {item.path for item in later.files})


def _check_conflicts(
    history: SkillHistory, targets: list[SkillRevision], related: Collection[int]
) -> None:
    requested = {target.id for target in targets} | set(related)
    revisions = history.revisions()
    for target in targets:
        if target.kind == "baseline":
            raise RevertError(
                f"Revision {target.id} is the first recorded state of Skill "
                f"'{target.skill}'; there is nothing earlier to return to."
            )
        for later in revisions:
            if (
                later.id > target.id
                and later.id not in requested
                and later.package_name == target.package_name
                and _overlaps(target, later)
            ):
                raise RevertConflictError(target.id, later.id, target.skill)


def _inverse(history: SkillHistory, root: Path, target: SkillRevision) -> _Step:
    if target.archive_id is not None and not _is_entry_name(target.archive_id):
        raise RevertError(f"Revision {target.id} names an unsafe archive id: {target.archive_id!r}")
    if target.live is False:
        if target.archive_id is None:
            raise RevertError(
                f"Revision {target.id} cannot be reverted: Skill '{target.skill}' was "
                "removed outside vBot, so no archived package exists."
            )
        info = history.archive(target.archive_id)
        if info is None:
            return _Step(target, "restore", archive_id=target.archive_id)
        return _Step(
            target,
            "restore",
            archive_id=target.archive_id,
            pinned=info.pinned,
            origin=info.origin,
            created_at=info.created_at,
        )
    if target.live is True:
        if target.archive_id is None:
            raise RevertError(f"Revision {target.id} cannot be reverted.")
        info = history.archive(target.archive_id)
        return _Step(
            target,
            "archive",
            archive_id=target.archive_id,
            reason=info.reason if info is not None and info.reason else "deleted",
            absorbed_into=info.absorbed_into if info is not None else None,
        )
    if target.kind == "create":
        return _Step(target, "archive", reason="deleted")
    if target.pinned is not None and not target.files:
        return _Step(target, "pin", pinned=not target.pinned)
    writes: dict[str, str | None] = {}
    for record in target.files:
        _package_path(root / target.package_name, record.path, target.id)
        if record.before is None:
            writes[record.path] = None
            continue
        text = history.text(target.package_name, record.path, record.before)
        if text is None:
            raise RevertError(
                f"Revision {target.id} cannot be reverted: the history holds no earlier "
                f"text of {record.path} (it is not UTF-8 text or is larger than 1 MiB)."
            )
        writes[record.path] = text
    if not writes:
        raise RevertError(f"Revision {target.id} changed nothing that can be reverted.")
    return _Step(target, "content", writes=writes)


def _simulate(root: Path, archive_root: Path, steps: list[_Step]) -> None:
    """Check every step against the state the earlier steps leave."""
    names = {step.package_name for step in steps}
    live = {name: live_package(root, name) is not None for name in names}
    occupied = {name: exists_strict(root / name, follow_symlinks=False) for name in names}
    # Include duplicate declarations too; archiving their first-loaded package
    # leaves the other declaration active. Invalid packages retain their folder
    # name here, which is already an occupied restoration destination.
    package_names = {
        _scanned_folder(root, diagnostic): diagnostic.name
        for diagnostic in SkillRegistry.load(root).diagnostics()
    }
    archived: dict[str, bool] = {}
    archived_names: dict[str, str] = {}

    def has_archive(archive_id: str) -> bool:
        if archive_id not in archived:
            # The same path can be a source or a destination. Only a missing
            # entry is free; reject other entries before recording an intent.
            _identity(archive_root)
            archived[archive_id] = _identity(archive_root / archive_id) is not None
        return archived[archive_id]

    for step in steps:
        target = step.target
        package_name = step.package_name
        destination = root / package_name
        if step.action == "restore":
            assert step.archive_id is not None
            if not has_archive(step.archive_id):
                raise RevertError(
                    f"Revision {target.id} cannot be reverted: the archived package of "
                    f"Skill '{step.skill}' was permanently deleted."
                )
            declared = archived_names.pop(step.archive_id, None)
            if declared is None:
                declared = _archived_name(archive_root / step.archive_id, destination)
            if declared is None:
                raise RevertError(
                    f"Archived Skill '{step.skill}' has no readable {SKILL_FILENAME}."
                )
            for name in (step.skill, declared):
                if occupied[package_name] or name in package_names.values():
                    raise RevertError(
                        f"Revision {target.id} cannot be reverted: a Skill named "
                        f"'{name}' exists. Delete or rename it first."
                    )
            archived[step.archive_id] = False
            live[package_name] = occupied[package_name] = True
            package_names[destination] = declared
            continue
        if not live[package_name]:
            raise RevertError(
                f"Revision {target.id} cannot be reverted: Skill '{step.skill}' is not "
                "in this home."
            )
        if step.action == "archive":
            if step.archive_id is not None and has_archive(step.archive_id):
                raise RevertError(
                    f"Revision {target.id} cannot be reverted: archive {step.archive_id} is in use."
                )
            if step.archive_id is not None:
                archived[step.archive_id] = True
                archived_names[step.archive_id] = package_names.get(destination, step.skill)
            live[package_name] = occupied[package_name] = False
            package_names.pop(destination, None)
        elif step.action == "content":
            documents = [
                text
                for path, text in step.writes.items()
                if destination / path == destination / SKILL_FILENAME
            ]
            if not documents:
                continue
            text = next((text for text in documents if text is not None), None)
            if text is None:
                raise RevertError(
                    f"Revision {target.id} cannot be reverted without removing {SKILL_FILENAME}."
                )
            # Undoing an outside edit can free a name for a later restore,
            # or claim it. Check this before the durable plan is admitted.
            declared = _projected_name(destination, text)
            if package_names.get(destination) != declared and declared in package_names.values():
                raise RevertError(
                    f"Revision {target.id} cannot be reverted: a Skill named "
                    f"'{declared}' exists. Delete or rename it first."
                )
            package_names[destination] = declared


def _prepare(history: SkillHistory, steps: list[_Step], actor: RevertActor) -> RevertJournal:
    """Capture package identities, file witnesses and history for the whole redo plan."""
    root, archive_root = history.home, history.archive_root
    transaction = uuid4().hex
    at = utc_now_timestamp()
    packages: dict[Path, _PackageSnapshot] = {}
    reserved = {step.archive_id for step in steps}
    prepared: list[RevertStep] = []
    for step in steps:
        live = root / step.package_name
        source = live
        destination = live
        if step.action in ("archive", "restore"):
            _identity(archive_root)
            if step.archive_id is None:
                step.archive_id = new_id(
                    step.skill,
                    claim=lambda candidate: (
                        candidate not in reserved
                        and not exists_strict(archive_root / candidate, follow_symlinks=False)
                    ),
                )
                reserved.add(step.archive_id)
            archived = archive_root / step.archive_id
            if step.action == "archive":
                destination = archived
            else:
                source = archived

        snapshot = packages.get(source)
        if snapshot is None:
            identity = _identity(source)
            if identity is None:
                raise OSError(f"Skill package is missing: {source}")
            if step.action == "restore":
                # An edit in the archive survives a restore. A later step in
                # this plan must not overwrite it as part of an older change.
                expected = {
                    item.path: item.before for item in step.target.files if item.before is not None
                }
            else:
                observed = history.files(step.package_name)
                if observed is None:
                    raise RevertError(f"Skill package is missing: {source}")
                expected = observed
            snapshot = packages[source] = _PackageSnapshot(source, identity, expected)

        if step.action == "archive":
            if _digests(snapshot.files()) != snapshot.expected:
                raise RevertError(f"The Skill package files changed during the revert: {source}")
            records, texts = diff_states(snapshot.expected, {})
        elif step.action == "restore":
            records, texts = diff_states({}, snapshot.files())
            if step.origin is None:
                step.origin = declared_origin(snapshot.source)
                step.pinned = False
        else:
            before, after = _prepare_content(snapshot, step)
            records, texts = diff_states(_digests(before), after)
        if source != destination:
            packages.pop(source)
            packages[destination] = snapshot
        prepared.append(
            RevertStep(
                step.action,
                snapshot.identity,
                SkillRevision(
                    id=step.target.id,
                    at=at,
                    skill=step.skill,
                    kind="revert",
                    actor=actor.actor,
                    files=tuple(replace(record, stored=record.path in texts) for record in records),
                    session_id=actor.session_id,
                    run_id=actor.run_id,
                    run_kind=actor.run_kind,
                    subject_created_at=actor.subject_created_at,
                    origin=step.origin,
                    created_at=step.created_at,
                    pinned=step.pinned,
                    live=_live_after(step),
                    reason=step.reason if step.action == "archive" else None,
                    absorbed_into=step.absorbed_into if step.action == "archive" else None,
                    archive_id=step.archive_id,
                    reverts=(step.target.id,),
                    revert_transaction=transaction,
                    package=step.target.package,
                ),
                texts,
            )
        )
    journal = RevertJournal(transaction, tuple(prepared))
    # A stale cursor can survive an earlier cleanup. An unreadable one
    # would strand a new intent before even its first step could start.
    read_cursor(root, journal)
    return journal


def _prepare_content(
    snapshot: _PackageSnapshot, step: _Step
) -> tuple[dict[str, FileState], dict[str, FileState]]:
    before: dict[str, FileState] = {}
    after: dict[str, FileState] = {}
    # One outside revision can replace a directory by a file or vice versa.
    for relative, text in sorted(step.writes.items(), key=lambda item: item[1] is not None):
        new = None if text is None else FileState(hashlib.sha256(text.encode()).hexdigest(), text)
        old = snapshot.replace_file(relative, new, step.target.id)
        # Do not take an edit since observation as the witness for overwriting it.
        if (old.digest if old is not None else None) != snapshot.expected.get(relative):
            raise RevertError(
                f"The Skill file changed during the revert: {snapshot.source / relative}"
            )
        if old is not None:
            before[relative] = old
        if new is not None:
            after[relative] = new
            snapshot.expected[relative] = new.digest
        else:
            snapshot.expected.pop(relative, None)
    return before, after


def _finish(history: SkillHistory, root: Path, journal: RevertJournal) -> list[SkillRevision]:
    sync_directory(root.parent)
    cursor = read_cursor(root, journal)
    for index, step in enumerate(journal.steps[cursor:], start=cursor):
        _apply_step(root, history.archive_root, step)
        write_cursor(root, journal, index + 1)

    # A package can be moved several times in one plan. Verify its final
    # position before committing a lineage to it, including after a restart.
    final_paths = {
        step.identity: _step_paths(root, history.archive_root, step)[1] for step in journal.steps
    }
    for identity, path in final_paths.items():
        if _identity(path) != identity:
            raise OSError(f"The reverted package changed or is missing: {path}")

    recorded = []
    for step in journal.steps:
        entry = step.revision
        recorded.append(
            history.append(
                skill=entry.skill,
                kind=entry.kind,
                actor=entry.actor,
                files=entry.files,
                texts=step.texts,
                session_id=entry.session_id,
                run_id=entry.run_id,
                run_kind=entry.run_kind,
                subject_created_at=entry.subject_created_at,
                origin=entry.origin,
                created_at=entry.created_at,
                pinned=entry.pinned,
                live=entry.live,
                reason=entry.reason,
                absorbed_into=entry.absorbed_into,
                archive_id=entry.archive_id,
                reverts=entry.reverts,
                revert_transaction=journal.transaction,
                package=entry.package,
            )
        )
    sync_directory(root.parent)
    finish_journal(root)
    return recorded


def _step_paths(root: Path, archive_root: Path, step: RevertStep) -> tuple[Path, Path]:
    live = _skill_path(root, step.revision.package_name)
    if step.action in ("archive", "restore"):
        archive_id = step.revision.archive_id
        if archive_id is None or not _is_entry_name(archive_id):
            raise OSError("The pending Skill revert has an invalid archive path.")
        _identity(archive_root)
        archive = archive_root / archive_id
        return (live, archive) if step.action == "archive" else (archive, live)
    return live, live


def _identity(path: Path) -> PackageIdentity | None:
    status = stat_or_none(path, follow_symlinks=False)
    if status is None:
        return None
    if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
        raise OSError(f"Expected a Skill package directory: {path}")
    return status.st_dev, status.st_ino


def _apply_step(root: Path, archive_root: Path, step: RevertStep) -> None:
    source, destination = _step_paths(root, archive_root, step)
    source_identity = _identity(source)
    if source != destination:
        existing = _identity(destination)
        if source_identity == step.identity and existing is None:
            expected = {
                record.path: digest
                for record in step.revision.files
                if (digest := record.before if step.action == "archive" else record.after)
                is not None
            }
            if _digests(package_state(source)) != expected:
                raise OSError(f"The Skill package files changed during the revert: {source}")
            if step.action == "restore":
                declared = _archived_name(source, destination)
                if declared is None:
                    raise OSError(
                        f"Archived Skill '{step.revision.skill}' has no readable {SKILL_FILENAME}."
                    )
                for diagnostic in SkillRegistry.load(root).diagnostics():
                    if diagnostic.name in (step.revision.skill, declared):
                        raise OSError(f"A Skill named '{diagnostic.name}' exists in this home.")
            destination.parent.mkdir(exist_ok=True)
            source.rename(destination)
        elif source_identity is not None or existing != step.identity:
            raise OSError(f"The package moved or the destination is occupied: {source}")
        for directory in (source.parent, destination.parent, root.parent):
            sync_directory(directory)
        return
    if source_identity != step.identity:
        raise OSError(f"The Skill package changed or is missing: {source}")
    for record in sorted(step.revision.files, key=lambda item: item.after is not None):
        target = _package_path(source, record.path, step.revision.id)
        if record.after is None:
            # On replay a replacement directory (or an ancestor file) may
            # already occupy the old path. Never unlink a different spelling.
            status = stat_or_none(target, follow_symlinks=False)
            if status is not None and (
                stat.S_ISDIR(status.st_mode) or target.resolve().parts != target.parts
            ):
                continue
            state = file_state(target) if status is not None else None
        else:
            state = file_state(target)
        digest = state.digest if state is not None else None
        if digest != record.after:
            if digest != record.before:
                raise OSError(f"The Skill file changed during the revert: {target}")
            if record.after is None:
                target.unlink()
            else:
                text = step.texts[record.path]
                data = text.encode()
                if hashlib.sha256(data).hexdigest() != record.after:
                    raise OSError(f"The pending text is invalid for {target}")
                if target == source / SKILL_FILENAME:
                    # A different package may have claimed this name since
                    # planning. Preserve pre-existing duplicates on body edits.
                    declared = _projected_name(source, text)
                    owners = {
                        _scanned_folder(root, item)
                        for item in SkillRegistry.load(root).diagnostics()
                        if item.name == declared
                    }
                    if owners and source not in owners:
                        raise OSError(f"A Skill named '{declared}' exists in this home.")
                target.parent.mkdir(parents=True, exist_ok=True)
                if record.before is None:
                    atomic_write_bytes(target, data, replace_existing=False)
                else:
                    atomic_write_bytes(target, data)
        if record.after is None:
            _remove_empty_parents(target.parent, source)
        for directory in target.parents:
            if is_dir_strict(directory):
                sync_directory(directory)
            if directory == source:
                break


def _remove_empty_parents(directory: Path, package: Path) -> None:
    while directory != package and package in directory.parents:
        # A retry can start between two rmdir calls. Walk past missing
        # parents, but stop at a file already restored by this same step.
        status = stat_or_none(directory, follow_symlinks=False)
        if status is not None:
            if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
                return
            try:
                directory.rmdir()
            except OSError as error:
                if error.errno in (errno.ENOTEMPTY, errno.EEXIST):
                    return
                raise
            sync_directory(directory.parent)
        directory = directory.parent


def _digests(states: dict[str, FileState]) -> dict[str, str]:
    return {path: state.digest for path, state in states.items()}


def _skill_path(root: Path, skill: str) -> Path:
    if not is_revertible_name(skill):
        raise RevertError(f"The history names an unsafe Skill name: {skill!r}")
    return root / skill


def is_revertible_name(name: str) -> bool:
    """A declared name or package folder that Undo can safely address."""
    return _is_entry_name(name) and name == name.strip() and not is_reserved_name(name)


def _is_entry_name(name: str) -> bool:
    """Whether *name* joins a directory as exactly one entry of that name.

    The history is a file in the data directory, so its names are checked like
    any input: on Windows a drive-relative name ("C:..") joins as the parent.
    """
    return bool(name) and name not in {".", ".."} and not any(char in name for char in "/\\:\x00")


def _package_path(package: Path, path: str, revision: int) -> Path:
    parts = PurePosixPath(path).parts
    if (
        not parts
        or path.startswith("/")
        or "\\" in path
        or not all(_is_entry_name(part) for part in parts)
        or excluded(path)
    ):
        raise RevertError(f"Revision {revision} names an unsafe file path: {path!r}")
    candidate = package
    for part in parts:
        candidate /= part
        try:
            redirect = is_redirect(candidate)
        except FileNotFoundError, NotADirectoryError:
            redirect = False
        if redirect:
            raise RevertError(f"Revision {revision} names a file behind a link: {path!r}")
    return candidate

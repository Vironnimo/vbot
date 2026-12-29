"""Skill revision reads, pins, background protection and coordinated revert."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.skills._authoring_documents import _scanned_folder, _validate_skill_name
from core.skills._authoring_types import (
    SkillAuthoringError,
    SkillProtectedError,
    SkillProtection,
    SkillRevertConflictError,
    SkillRevertIncompleteError,
    SkillWriter,
    SkillWriteResult,
)
from core.skills._history import (
    SKILL_ACTORS,
    SkillHistory,
    SkillRecord,
    SkillRevision,
    SkillRevisionKind,
    existing_package,
)
from core.skills._restore_journal import read_intent, require_idle
from core.skills._revert import (
    RevertActor,
    RevertConflictError,
    RevertError,
    RevertIncompleteError,
    _is_entry_name,
    check_revert,
    is_revertible_name,
    revert_revisions,
)
from core.skills._revert_journal import read_journal, require_revert_idle, revert_pending
from core.skills.skills import SkillRegistry
from core.utils.ids import has_id_entry
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.skills.authoring import SkillAuthoringService


class SkillRevisions:
    def __init__(self, owner: SkillAuthoringService) -> None:
        self._owner = owner

    def set_pinned(
        self, target_root: Path, skill_name: str, pinned: bool, *, writer: SkillWriter
    ) -> SkillWriteResult:
        """Pin or unpin a Skill; background writers never change a pinned Skill.

        Only a person pins. The pin lives in the Skill history, so a history that
        cannot be written fails the call. Setting the current state records nothing.
        """
        with self._owner._write_lock:
            _check_writer(writer)
            if writer.actor != "human":
                raise SkillAuthoringError("Only a person can pin or unpin a Skill.")
            root = self._owner._writable_root(target_root)
            package = _named_package(root, skill_name)
            if package is None:
                raise SkillAuthoringError(f"Skill '{skill_name}' not found.")
            folder = package.name
            skill_dir = self._owner._existing_skill_dir(target_root, folder)
            history = SkillHistory(skill_dir.parent)
            require_revert_idle(history.home)
            require_idle(history.home, skill_name, folder)
            revision: int | None = None
            try:
                record = history.observe(skill_name, skill_dir)
                if record is None or record.pinned != pinned:
                    revision = history.append(
                        skill=skill_name,
                        kind="pin" if pinned else "unpin",
                        actor=writer.actor,
                        session_id=writer.session_id,
                        run_id=writer.run_id,
                        run_kind=writer.run_kind,
                        subject_created_at=writer.subject_created_at,
                        pinned=pinned,
                        package=folder,
                    ).id
            except OSError as error:
                raise SkillAuthoringError(
                    f"The Skill history cannot be written: {error}"
                ) from error
            return SkillWriteResult(
                name=skill_name,
                operation="pin" if pinned else "unpin",
                path=skill_dir,
                revision=revision,
            )

    def records(self, target_root: Path) -> dict[str, SkillRecord]:
        """Return origin, pin and change records of every Skill in a writable home.

        A Skill the history does not know yet gets its ``baseline`` revision. An
        unreadable history yields no records.
        """
        with self._owner._write_lock:
            root = self._owner._resolve(target_root)
            history = SkillHistory(root)
            records: dict[str, SkillRecord] = {}
            try:
                if revert_pending(root):
                    return {}
                intent = read_intent(root)
                known = history.records()
                for package in _live_packages(root):
                    record = known.get(package.name)
                    if intent is not None and package.name == intent.package_name:
                        if not intent.matches(package):
                            continue
                    elif record is None:
                        record = history.observe(package.name, package)
                    if record is not None:
                        records[package.name] = record
            except (OSError, SkillAuthoringError) as error:
                _LOGGER.warning("Skill history of %s cannot be read: %s", root, error)
                return {}
            return records

    def background_protection(self, target_root: Path) -> dict[str, SkillProtection]:
        """Return why background writers may not change each protected Skill of a home.

        A pinned Skill is ``pinned``; Skills a background writer may change are
        absent. When the history cannot be read, every Skill of the home is
        ``unknown``, as a write would be.
        """
        records = self.records(target_root)
        with self._owner._write_lock:
            names = [package.name for package in _live_packages(self._owner._resolve(target_root))]
        protection: dict[str, SkillProtection] = {}
        for name in names:
            record = records.get(name)
            if record is None:
                protection[name] = "unknown"
            elif record.pinned:
                protection[name] = "pinned"
        return protection

    def record(self, target_root: Path, skill_name: str) -> SkillRecord | None:
        """Return the record of one Skill in a writable home, if it exists there."""
        with self._owner._write_lock:
            root = self._owner._resolve(target_root)
            history = SkillHistory(root)
            try:
                package = _named_package(root, skill_name)
                if package is None:
                    return None
                if revert_pending(root):
                    return None
                intent = read_intent(root)
                if intent is not None and intent.package_name == package.name:
                    return history.record(package.name) if intent.matches(package) else None
                return history.record(package.name) or history.observe(skill_name, package)
            except (OSError, SkillAuthoringError) as error:
                _LOGGER.warning("Skill history of %s cannot be read: %s", root, error)
                return None

    def history(
        self,
        target_root: Path,
        skill_name: str | None = None,
        *,
        limit: int = 50,
        before: int | None = None,
    ) -> list[SkillRevision]:
        """Return a home's revisions, or one Skill's, newest first.

        Changes made outside vBot since the last write are recorded first.
        """

        def page(revisions: list[SkillRevision]) -> list[SkillRevision]:
            if before is not None:
                revisions = [revision for revision in revisions if revision.id < before]
            return list(reversed(revisions))[: max(limit, 0)]

        with self._owner._write_lock:
            root = self._owner._resolve(target_root)
            history = SkillHistory(root)
            try:
                folder = None
                package = None
                if skill_name is not None:
                    package = _named_package(root, skill_name)
                    if package is not None:
                        folder = package.name
                    else:
                        folder = history.last_package(skill_name) or skill_name
                if revert_pending(root):
                    revisions, _ = _settled_revisions(history, package=folder)
                    return page(revisions)
                intent = read_intent(root)
                if folder is not None and skill_name is not None:
                    if intent is None or intent.package_name != folder:
                        if package is not None:
                            history.observe(skill_name, package)
                        elif _live_package(root, folder) is None:
                            history.observe(folder, None)
                else:
                    names = {package.name for package in _live_packages(root)}
                    names |= set(history.records())
                    if intent is not None:
                        names.discard(intent.package_name)
                    for name in sorted(names):
                        history.observe(name, _live_package(root, name))
                revisions, _ = _settled_revisions(history, package=folder)
            except OSError as error:
                raise SkillAuthoringError(f"The Skill history cannot be read: {error}") from error
            return page(revisions)

    def recorded_history(self, target_root: Path) -> tuple[list[SkillRevision], int]:
        """Read settled revisions and the skipped line count without observing outside writes."""
        with self._owner._write_lock:
            history = SkillHistory(self._owner._resolve(target_root))
            try:
                return _settled_revisions(history)
            except OSError as error:
                raise SkillAuthoringError(f"The Skill history cannot be read: {error}") from error

    def check_revert(
        self,
        target_root: Path,
        revision_ids: Sequence[int],
        *,
        writer: SkillWriter,
        related: Collection[int] = (),
    ) -> None:
        """Check that :meth:`revert` would succeed now; change no package.

        Raises what the revert raises before changing anything. Outside changes
        of the named Skills are recorded first, as every history read does.
        """
        with self._owner._write_lock:
            history = self._revert_history(target_root, writer)
            with _revert_errors():
                check_revert(
                    history,
                    history.home,
                    revision_ids,
                    related=related,
                    allow_pin_changes=writer.actor != "extension",
                )

    def revert(
        self,
        target_root: Path,
        revision_ids: Sequence[int],
        *,
        writer: SkillWriter,
        related: Collection[int] = (),
    ) -> list[SkillRevision]:
        """Undo the named revisions, or resume their pending revert."""
        with self._owner._write_lock:
            history = self._revert_history(target_root, writer)
            with _revert_errors():
                return revert_revisions(
                    history,
                    history.home,
                    revision_ids,
                    RevertActor(
                        writer.actor,
                        writer.session_id,
                        writer.run_id,
                        writer.run_kind,
                        writer.subject_created_at,
                    ),
                    related=related,
                    allow_pin_changes=writer.actor != "extension",
                )

    def _revert_history(self, target_root: Path, writer: SkillWriter) -> SkillHistory:
        _check_writer(writer)
        if writer.background:
            raise SkillAuthoringError("Background writers cannot revert Skill revisions.")
        root = self._owner._writable_root(target_root)
        require_idle(root)
        return SkillHistory(root)

    def _observe(
        self,
        history: SkillHistory,
        skill_name: str,
        skill_dir: Path | None,
        writer: SkillWriter,
    ) -> None:
        """Record outside changes before a write; enforce the background rules.

        A history failure only logs, except for a background writer changing an
        existing Skill: it cannot know whether the user pinned the Skill, and the
        change could not be recorded for undo, so it is refused.
        """
        require_revert_idle(history.home)
        folder = skill_dir.name if skill_dir is not None else skill_name
        require_idle(history.home, skill_name, folder)
        if writer.background and not (
            is_revertible_name(skill_name) and is_revertible_name(folder)
        ):
            raise SkillAuthoringError(
                f"Nothing changed. Undo cannot restore Skill '{skill_name}' in folder '{folder}'. "
                "Leave this Skill for the user to maintain."
            )
        try:
            record = history.observe(skill_name, skill_dir)
            pinned = record is not None and record.pinned
            if writer.background and skill_dir is not None and skill_dir.name != skill_name:
                # Old history may name a displaced pinned folder by this
                # declaration. Do not assume an outside move makes it writable.
                other = history.record(skill_name)
                ambiguous_pin = other is not None and other.pinned
            else:
                ambiguous_pin = False
        except Exception as error:
            if writer.background and skill_dir is not None:
                raise SkillProtectedError(skill_name, "unknown") from error
            _LOGGER.warning("Skill history of '%s' not updated: %s", skill_name, error)
            return
        if writer.background and pinned:
            raise SkillProtectedError(skill_name, "pinned")
        if ambiguous_pin:
            raise SkillProtectedError(skill_name, "unknown")

    def _commit(
        self,
        history: SkillHistory,
        skill_name: str,
        skill_dir: Path | None,
        writer: SkillWriter,
        kind: SkillRevisionKind,
        *,
        paths: Iterable[str] | None = None,
        package: str | None = None,
        **fields: Any,
    ) -> int | None:
        """Record one revision of a completed write; a failure only logs."""
        try:
            if skill_dir is not None:
                package = skill_dir.name
            files, texts = history.changes(package or skill_name, skill_dir, paths)
            if kind == "change" and not files:
                return None
            return history.append(
                skill=skill_name,
                kind=kind,
                actor=writer.actor,
                files=files,
                texts=texts,
                session_id=writer.session_id,
                session_generation_id=writer.session_generation_id if kind == "create" else None,
                run_id=writer.run_id,
                run_kind=writer.run_kind,
                subject_created_at=writer.subject_created_at,
                package=package,
                **fields,
            ).id
        except Exception as error:
            _LOGGER.warning("Skill history of '%s' not recorded: %s", skill_name, error)
            return None


def _settled_revisions(
    history: SkillHistory, *, package: str | None = None
) -> tuple[list[SkillRevision], int]:
    journal = read_journal(history.home)
    restore = read_intent(history.home)
    revisions, skipped = history.read_revisions(package=package)
    if journal is None and restore is None:
        return revisions, skipped
    return [
        revision
        for revision in revisions
        if (journal is None or revision.revert_transaction != journal.transaction)
        and (restore is None or revision.restore_transaction != restore.transaction)
    ], skipped


@contextmanager
def _revert_errors() -> Iterator[None]:
    """Report a refused or failed revert as the authoring service's errors."""
    try:
        yield
    except RevertConflictError as conflict:
        raise SkillRevertConflictError(
            str(conflict),
            revision=conflict.revision,
            later=conflict.later,
            skill_name=conflict.skill,
        ) from conflict
    except RevertIncompleteError as incomplete:
        raise SkillRevertIncompleteError(
            str(incomplete), skill_names=incomplete.skills, revision_ids=incomplete.revisions
        ) from incomplete
    except RevertError as error:
        raise SkillAuthoringError(str(error)) from error
    except OSError as error:
        raise SkillAuthoringError(f"Could not prepare the Skill revert. {error}") from error


def _check_writer(writer: SkillWriter) -> None:
    if not isinstance(writer, SkillWriter) or writer.actor not in SKILL_ACTORS:
        raise SkillAuthoringError(f"Unknown Skill writer: {writer!r}")


def _live_package(root: Path, folder: str) -> Path | None:
    """A package folder from disk or history need not be a valid Skill trigger."""
    if not _is_entry_name(folder):
        return None
    return existing_package(root / folder)


def _named_package(root: Path, name: str) -> Path | None:
    """Resolve a folder or declared name without confusing two packages."""
    # A physical folder can contain dots or spaces outside the trigger syntax.
    if not isinstance(name, str) or not _is_entry_name(name) or not name.strip():
        _validate_skill_name(name)
    matches = {
        folder
        for item in SkillRegistry.load(root).diagnostics()
        if item.name == name
        and (folder := _scanned_folder(root, item)).parent == root
        and existing_package(folder) is not None
    }
    if has_id_entry(root, name) and (package := _live_package(root, name)) is not None:
        matches.add(package)
    if len(matches) > 1:
        raise SkillAuthoringError(f"More than one package matches Skill '{name}'.")
    return next(iter(matches), None)


def _live_packages(root: Path) -> list[Path]:
    try:
        names = sorted(entry.name for entry in root.iterdir())
    except OSError:
        return []
    packages: list[Path] = []
    for name in names:
        try:
            if (package := _live_package(root, name)) is not None:
                packages.append(package)
        except OSError:
            # This list discovers names. History verifies every recorded name
            # separately before inferring that its package has disappeared.
            continue
    return packages


_LOGGER = get_logger("skills.authoring")

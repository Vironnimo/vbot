"""Append-only revision history of one writable Skill home.

Each writable home (an Identity Agent's ``agents/<id>/skills/`` or the global
``<data_dir>/skills/``) has one JSON Lines file beside it, ``skill-history.jsonl``,
outside every scan root. Every line is one revision of one Skill with a
sequential id. A revision lists the package files it changed: the change kind,
a SHA-256 of the bytes before and after, and the text after the change when it
is UTF-8 text of at most 1 MiB. The text before a change is never stored again:
it is the stored text of an earlier revision with that hash, so a history holds
each written version of a file once.

``baseline`` records a Skill found without history (its whole package, origin
from ``metadata.vbot.author``); ``external`` records files changed outside the
Skill write owner, noticed before the next write or history read of that Skill.
An ``archive`` revision of a Skill merged into another one lists what was planned
to move with it (``followed``): its shares and the automations that triggered it.
A line that is not a readable revision (a torn write, a hand edit) is skipped
with a warning; an append after a last line without its newline starts a new
line, so the fragment stays separate and the new revision stays readable.

Callers hold the authoring write lock; the history file has its own lock,
always taken last. The parsed log is cached per file and validated by size and
modification time; stored texts stay on disk and are read back by line offset.
"""

from __future__ import annotations

import hashlib
import os
import stat
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from core.skills._history_codec import (
    ARCHIVE_REASONS as ARCHIVE_REASONS,
)
from core.skills._history_codec import (
    BACKGROUND_ACTORS as BACKGROUND_ACTORS,
)
from core.skills._history_codec import (
    EXTERNAL_ACTOR,
    SkillFileChangeKind,
    SkillFileRecord,
    SkillReference,
    SkillRevision,
    SkillRevisionKind,
    _parse_revision,
    encode_revision,
    stored_text,
)
from core.skills._history_codec import (
    SKILL_ACTORS as SKILL_ACTORS,
)
from core.skills._history_codec import (
    SkillActor as SkillActor,
)
from core.skills._history_codec import (
    SkillArchiveReason as SkillArchiveReason,
)
from core.skills._history_codec import (
    SkillReferenceKind as SkillReferenceKind,
)
from core.skills._history_lineage import RevisionLog, SkillArchiveInfo, SkillRecord
from core.skills._packages import excluded
from core.skills.requirements import REQUIREMENTS_METADATA_KEY
from core.skills.skill_validator import (
    SKILL_NAME_TRIGGER_PATTERN,
    parse_skill_front_matter,
    split_skill_document,
)
from core.utils.file_status import is_link_status, stat_or_none
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp, utc_now_timestamp

_LOGGER = get_logger("skills.history")

HISTORY_FILE_NAME = "skill-history.jsonl"
SKILL_DOCUMENT = "SKILL.md"
# ``metadata.vbot.author`` of a written ``SKILL.md``: ``human`` or ``agent``.
PROVENANCE_AUTHOR_KEY = "author"
ARCHIVE_DIR_NAME = "skill-archive"
# Text larger than this (or not UTF-8) is recorded by hash only.
MAX_STORED_TEXT_BYTES = 1024 * 1024


class SkillHistoryError(OSError):
    """The history file cannot be read or written."""


@dataclass(frozen=True)
class FileState:
    """One package file as found on disk."""

    digest: str
    text: str | None


class SkillHistory:
    """The revision history of one writable Skill home (``<home>/../skill-history.jsonl``)."""

    _locks: ClassVar[dict[str, threading.RLock]] = {}
    _locks_guard: ClassVar[threading.Lock] = threading.Lock()
    _logs: ClassVar[dict[str, RevisionLog]] = {}

    def __init__(self, home: Path) -> None:
        self.home = Path(home)
        self.path = self.home.parent / HISTORY_FILE_NAME
        self.archive_root = self.home.parent / ARCHIVE_DIR_NAME
        self._key = os.path.normcase(os.path.abspath(self.path))

    # -- reading ---------------------------------------------------------------

    def revisions(
        self, skill: str | None = None, *, package: str | None = None
    ) -> list[SkillRevision]:
        """Return revisions by package or recorded Skill name, oldest first."""
        revisions, _ = self.read_revisions(skill, package=package)
        return revisions

    def read_revisions(
        self, skill: str | None = None, *, package: str | None = None
    ) -> tuple[list[SkillRevision], int]:
        """Return readable revisions and the number of skipped lines in the same log."""
        with self._lock():
            log = self._load()
            if package is not None:
                return [r for r in log.revisions if r.package_name == package], log.skipped
            return [r for r in log.revisions if skill is None or r.skill == skill], log.skipped

    def revision(self, revision_id: int) -> SkillRevision | None:
        with self._lock():
            return self._load().by_id.get(revision_id)

    def last_package(self, skill: str) -> str | None:
        """Resolve a missing package, including histories recorded by folder alone."""
        with self._lock():
            log = self._load()
            checked: set[str] = set()
            for revision in reversed(log.revisions):
                folder = revision.package_name
                if revision.skill == skill or folder == skill:
                    return folder
                if folder in checked:
                    continue
                for file in revision.files:
                    if Path(file.path) == Path(SKILL_DOCUMENT) and file.after is not None:
                        checked.add(folder)
                        if revision.package is None and file.stored:
                            text = self._stored_text(log, revision.id, file.path)
                            if _document_name(text) == skill:
                                return folder
                        break
            return None

    def record(self, skill: str) -> SkillRecord | None:
        """Return the record of *skill* while the history knows it as live."""
        with self._lock():
            log = self._load()
            lineage = log.lineages.get(skill)
            return log.record(skill, lineage) if lineage is not None and lineage.live else None

    def records(self) -> dict[str, SkillRecord]:
        with self._lock():
            log = self._load()
            return {
                name: log.record(name, lineage)
                for name, lineage in log.lineages.items()
                if lineage.live
            }

    def files(self, skill: str) -> dict[str, str] | None:
        """Return the recorded file digests of a live *skill*, or ``None``."""
        with self._lock():
            lineage = self._load().lineages.get(skill)
            return dict(lineage.files) if lineage is not None and lineage.live else None

    def archive(self, archive_id: str) -> SkillArchiveInfo | None:
        with self._lock():
            return self._load().archives.get(archive_id)

    def archives(self) -> list[SkillArchiveInfo]:
        with self._lock():
            return list(self._load().archives.values())

    def live_lineage_ids(self) -> dict[str, int]:
        """The start revision of each live package; restores resume their old lineage."""
        with self._lock():
            return {
                name: lineage.id for name, lineage in self._load().lineages.items() if lineage.live
            }

    def text(self, skill: str, path: str, digest: str) -> str | None:
        """Return the stored text of *path* whose bytes hash to *digest*, if any.

        Any revision of *skill* that stored that file version serves; the text is
        read back from its line on disk.
        """
        with self._lock():
            log = self._load()
            for revision in reversed(log.revisions):
                if revision.package_name != skill:
                    continue
                for record in revision.files:
                    if record.path == path and record.after == digest and record.stored:
                        text = self._stored_text(log, revision.id, path)
                        if text is not None and _digest(text.encode("utf-8")) == digest:
                            return text
            return None

    # -- writing ---------------------------------------------------------------

    def observe(self, skill: str, package: Path | None) -> SkillRecord | None:
        """Bring the history up to the package on disk; return the live record.

        A package the history does not know as live starts a ``baseline`` lineage
        whose origin is ``agent`` when its ``SKILL.md`` declares
        ``metadata.vbot.author: agent`` and ``human`` otherwise; files that differ
        from the recorded state become one ``external`` revision; a recorded live
        Skill whose package is gone ends with an ``external`` revision that is
        not live.
        """
        package_name = package.name if package is not None else skill
        with self._lock():
            log = self._load()
            lineage = log.lineages.get(package_name)
            if package is None:
                if lineage is not None and lineage.live:
                    removed, _ = diff_states(lineage.files, {})
                    text = next(
                        (
                            self.text(package_name, path, digest)
                            for path, digest in lineage.files.items()
                            if Path(path) == Path(SKILL_DOCUMENT)
                        ),
                        None,
                    )
                    self._append(
                        log,
                        skill=_document_name(text) or skill,
                        package=package_name,
                        kind="external",
                        actor=EXTERNAL_ACTOR,
                        files=removed,
                        texts={},
                        live=False,
                    )
                return None
            found = package_state(package)
            if lineage is None or not lineage.live:
                records, texts = diff_states({}, found)
                self._append(
                    log,
                    skill=skill,
                    package=package_name,
                    kind="baseline",
                    actor=EXTERNAL_ACTOR,
                    files=records,
                    texts=texts,
                    at=_modified_at(package),
                    origin=declared_origin(package),
                )
            else:
                records, texts = diff_states(lineage.files, found)
                if records:
                    self._append(
                        log,
                        skill=skill,
                        package=package_name,
                        kind="external",
                        actor=EXTERNAL_ACTOR,
                        files=records,
                        texts=texts,
                        at=_modified_at(package),
                    )
            lineage = log.lineages[package_name]
            return log.record(package_name, lineage)

    def append(
        self,
        *,
        skill: str,
        kind: SkillRevisionKind,
        actor: str,
        files: Iterable[SkillFileRecord] = (),
        texts: Mapping[str, str] | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        run_kind: str | None = None,
        subject_created_at: str | None = None,
        session_generation_id: str | None = None,
        origin: str | None = None,
        created_at: str | None = None,
        pinned: bool | None = None,
        live: bool | None = None,
        reason: str | None = None,
        absorbed_into: str | None = None,
        absorbed_into_package: str | None = None,
        archive_id: str | None = None,
        reverts: Iterable[int] = (),
        followed: Iterable[SkillReference] = (),
        restore_transaction: str | None = None,
        revert_transaction: str | None = None,
        package: str | None = None,
    ) -> SkillRevision:
        """Append one revision; ``texts`` maps a file path to its stored text after."""
        with self._lock():
            log = self._load()
            reverted = tuple(reverts)
            if restore_transaction is not None or revert_transaction is not None:
                for revision in reversed(log.revisions):
                    if (
                        restore_transaction is not None
                        and revision.restore_transaction == restore_transaction
                    ) or (
                        revert_transaction is not None
                        and revision.revert_transaction == revert_transaction
                        and revision.reverts == reverted
                    ):
                        # A previous append can have reached the file despite a failed fsync.
                        with self.path.open("r+b") as handle:
                            os.fsync(handle.fileno())
                        return revision
            return self._append(
                log,
                skill=skill,
                kind=kind,
                actor=actor,
                files=tuple(files),
                texts=dict(texts or {}),
                session_id=session_id,
                run_id=run_id,
                run_kind=run_kind,
                subject_created_at=subject_created_at,
                session_generation_id=session_generation_id,
                origin=origin,
                created_at=created_at,
                pinned=pinned,
                live=live,
                reason=reason,
                absorbed_into=absorbed_into,
                absorbed_into_package=absorbed_into_package,
                archive_id=archive_id,
                reverts=reverted,
                followed=tuple(followed),
                restore_transaction=restore_transaction,
                revert_transaction=revert_transaction,
                package=package,
            )

    def changes(
        self, skill: str, package: Path | None, paths: Iterable[str] | None = None
    ) -> tuple[list[SkillFileRecord], dict[str, str]]:
        """Describe how *package* differs from the recorded state of *skill*.

        With *paths*, only those package files are compared.
        """
        with self._lock():
            lineage = self._load().lineages.get(skill)
            known = dict(lineage.files) if lineage is not None and lineage.live else {}
            if paths is None:
                found = package_state(package) if package is not None else {}
            else:
                selected = set(paths)
                known = {path: digest for path, digest in known.items() if path in selected}
                found = {}
                for path in selected:
                    state = file_state(package / path) if package is not None else None
                    if state is not None:
                        found[path] = state
            return diff_states(known, found)

    # -- internals ---------------------------------------------------------------

    def _lock(self) -> threading.RLock:
        with self._locks_guard:
            return self._locks.setdefault(self._key, threading.RLock())

    def _load(self) -> RevisionLog:
        signature = _signature(self.path)
        cached = self._logs.get(self._key)
        if cached is not None and cached.signature == signature:
            return cached
        log = RevisionLog(signature=signature)
        if signature is not None:
            try:
                content = self.path.read_bytes()
            except OSError as exc:
                raise SkillHistoryError(f"failed to read Skill history {self.path}: {exc}") from exc
            start = 0
            for line in content.split(b"\n"):
                end = start + len(line)
                if line.strip():
                    revision = _parse_revision(line)
                    if revision is None or revision.id in log.by_id:
                        log.skipped += 1
                    else:
                        log.advance(revision, (start, end))
                start = end + 1
            if log.skipped:
                _LOGGER.warning(
                    "Skipped %d unreadable Skill history lines in %s", log.skipped, self.path
                )
        self._logs[self._key] = log
        return log

    def _append(
        self,
        log: RevisionLog,
        *,
        skill: str,
        kind: SkillRevisionKind,
        actor: str,
        files: Sequence[SkillFileRecord],
        texts: dict[str, str],
        at: str | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        run_kind: str | None = None,
        subject_created_at: str | None = None,
        session_generation_id: str | None = None,
        origin: str | None = None,
        created_at: str | None = None,
        pinned: bool | None = None,
        live: bool | None = None,
        reason: str | None = None,
        absorbed_into: str | None = None,
        absorbed_into_package: str | None = None,
        archive_id: str | None = None,
        reverts: tuple[int, ...] = (),
        followed: tuple[SkillReference, ...] = (),
        restore_transaction: str | None = None,
        revert_transaction: str | None = None,
        package: str | None = None,
    ) -> SkillRevision:
        stored = tuple(
            SkillFileRecord(
                record.path,
                record.change,
                record.before,
                record.after,
                stored=record.after is not None and record.path in texts,
            )
            for record in files
        )
        revision = SkillRevision(
            id=max(log.by_id, default=0) + 1,
            at=at or utc_now_timestamp(),
            skill=skill,
            kind=kind,
            actor=actor,
            files=stored,
            session_id=session_id,
            run_id=run_id,
            run_kind=run_kind,
            subject_created_at=subject_created_at,
            session_generation_id=session_generation_id,
            origin=origin,
            created_at=created_at,
            pinned=pinned,
            live=live,
            reason=reason,
            absorbed_into=absorbed_into,
            absorbed_into_package=(
                absorbed_into_package if absorbed_into_package != absorbed_into else None
            ),
            archive_id=archive_id,
            reverts=reverts,
            followed=followed,
            restore_transaction=restore_transaction,
            revert_transaction=revert_transaction,
            package=package if package != skill else None,
        )
        line = encode_revision(revision, texts)
        data = line + b"\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a+b") as handle:
                end = handle.seek(0, os.SEEK_END)
                if end:
                    handle.seek(end - 1)
                    if handle.read(1) != b"\n":
                        # A torn last line stays its own (skipped) line instead of
                        # swallowing this revision.
                        data = b"\n" + data
                        end += 1
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise SkillHistoryError(f"failed to write Skill history {self.path}: {exc}") from exc
        log.advance(revision, (end, end + len(line)))
        log.signature = _signature(self.path)
        return revision

    def _stored_text(self, log: RevisionLog, revision_id: int, path: str) -> str | None:
        span = log.spans.get(revision_id)
        if span is None:
            return None
        start, end = span
        try:
            with self.path.open("rb") as handle:
                handle.seek(start)
                line = handle.read(end - start)
        except OSError, ValueError, RecursionError:
            return None
        return stored_text(line, path)


def existing_package(package: Path) -> Path | None:
    """Identify an ordinary Skill package. An unavailable entry fails the check."""
    status = stat_or_none(package, follow_symlinks=False)
    if status is None or is_link_status(status) or not stat.S_ISDIR(status.st_mode):
        return None
    document = stat_or_none(package / SKILL_DOCUMENT, follow_symlinks=False)
    if document is None or is_link_status(document) or not stat.S_ISREG(document.st_mode):
        return None
    return package


def package_files(package: Path) -> dict[str, Path]:
    """Return a package's regular files by POSIX path relative to it.

    Links (Windows junctions included) are neither entered nor recorded;
    generated and VCS directories and the install receipt are skipped.
    """
    files: dict[str, Path] = {}
    pending = [package]
    while pending:
        for path in pending.pop().iterdir():
            relative = path.relative_to(package).as_posix()
            if excluded(relative):
                continue
            status = stat_or_none(path, follow_symlinks=False)
            if status is None or is_link_status(status):
                continue
            if stat.S_ISDIR(status.st_mode):
                pending.append(path)
            elif stat.S_ISREG(status.st_mode):
                files[relative] = path
    return files


def package_state(package: Path) -> dict[str, FileState]:
    """Return the digest, and the text when storable, of every package file."""
    state: dict[str, FileState] = {}
    for relative, path in package_files(package).items():
        if (file := file_state(path)) is not None:
            state[relative] = file
    return state


def file_state(path: Path) -> FileState | None:
    """Return one file's state, or ``None`` when it is absent."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    return FileState(_digest(data), _storable_text(data))


def document_fields(skill_file: Path) -> dict[str, Any]:
    """Return the front matter fields of a ``SKILL.md``, or ``{}`` when unreadable."""
    try:
        data = skill_file.read_bytes()
        if len(data) > MAX_STORED_TEXT_BYTES:
            return {}
        return _document_fields(data.decode("utf-8"))
    except OSError, UnicodeDecodeError:
        return {}


def _document_fields(text: str) -> dict[str, Any]:
    front_matter, _, _ = split_skill_document(text)
    fields, _ = parse_skill_front_matter(front_matter)
    return fields if isinstance(fields, dict) else {}


def _document_name(text: str | None) -> str | None:
    name = _document_fields(text).get("name") if text else None
    if isinstance(name, str) and SKILL_NAME_TRIGGER_PATTERN.fullmatch(name.strip()):
        return name.strip()
    return None


def declared_origin(package: Path) -> str:
    """Return ``agent`` when ``SKILL.md`` declares an Agent author, else ``human``."""
    metadata = document_fields(package / SKILL_DOCUMENT).get("metadata")
    vbot = metadata.get(REQUIREMENTS_METADATA_KEY) if isinstance(metadata, dict) else None
    author = vbot.get(PROVENANCE_AUTHOR_KEY) if isinstance(vbot, dict) else None
    return "agent" if author == "agent" else "human"


def diff_states(
    known: Mapping[str, str], found: Mapping[str, FileState]
) -> tuple[list[SkillFileRecord], dict[str, str]]:
    records: list[SkillFileRecord] = []
    texts: dict[str, str] = {}
    for path in sorted(set(known) | set(found)):
        before = known.get(path)
        current = found.get(path)
        after = current.digest if current is not None else None
        if before == after:
            continue
        change: SkillFileChangeKind = (
            "created" if before is None else "deleted" if after is None else "updated"
        )
        records.append(SkillFileRecord(path, change, before, after))
        if current is not None and current.text is not None:
            texts[path] = current.text
    return records, texts


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _storable_text(data: bytes) -> str | None:
    if len(data) > MAX_STORED_TEXT_BYTES:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _signature(path: Path) -> tuple[int, int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SkillHistoryError(f"failed to read Skill history {path}: {exc}") from exc
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _modified_at(package: Path) -> str:
    """Date a noticed state by its newest file, falling back to now."""
    try:
        newest = max(
            (path.stat().st_mtime for path in package_files(package).values()), default=None
        )
    except OSError:
        newest = None
    if newest is None:
        return utc_now_timestamp()
    return format_canonical_timestamp(datetime.fromtimestamp(newest, tz=UTC))

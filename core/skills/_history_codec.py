"""Skill revision records and their JSON Lines representation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

_FORMAT_VERSION = 1

SkillActor = Literal["human", "agent", "reflection", "librarian", "extension"]
SkillRevisionKind = Literal[
    "baseline", "create", "change", "external", "archive", "restore", "revert", "pin", "unpin"
]
SkillFileChangeKind = Literal["created", "updated", "deleted"]
# ``published``: the Skill moved into another home, such as a private Skill made global.
SkillArchiveReason = Literal["deleted", "absorbed", "inactive", "published"]

SKILL_ACTORS: tuple[SkillActor, ...] = ("human", "agent", "reflection", "librarian", "extension")
# Actors that write without a person attending: they never change a Skill the
# user pinned.
BACKGROUND_ACTORS: frozenset[str] = frozenset({"reflection", "librarian"})
ARCHIVE_REASONS: tuple[SkillArchiveReason, ...] = ("deleted", "absorbed", "inactive", "published")
# ``baseline`` and ``external`` revisions are written by nobody vBot knows.
EXTERNAL_ACTOR = "external"

_KINDS = frozenset(
    {"baseline", "create", "change", "external", "archive", "restore", "revert", "pin", "unpin"}
)
SkillReferenceKind = Literal["shared", "automation", "bootstrap", "cron", "calendar", "agent"]
# Agent-access failures are response-only references, never stored in ``followed``.
_REFERENCE_KINDS = frozenset({"shared", "automation", "bootstrap", "cron", "calendar"})
_ACTORS = frozenset({*SKILL_ACTORS, EXTERNAL_ACTOR})
_CHANGES = frozenset({"created", "updated", "deleted"})
_REASONS = frozenset(ARCHIVE_REASONS)


@dataclass(frozen=True)
class SkillFileRecord:
    """One package file a revision changed.

    ``before``/``after`` are SHA-256 digests of the bytes (``None`` for an absent
    side); ``stored`` says the line holds the text after the change.
    """

    path: str
    change: SkillFileChangeKind
    before: str | None
    after: str | None
    stored: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "change": self.change}


@dataclass(frozen=True)
class SkillReference:
    """Something outside a Skill's package that names the Skill.

    ``shared`` is the share with one receiver Agent (``id`` its Agent id,
    ``name`` its name). ``automation`` names an Automation that triggers the Skill
    (``id`` the job id, ``name`` the job name). Older records use ``bootstrap``
    or ``cron``. ``calendar`` is the Calendar action of earlier vBot versions
    (``id`` the action id, ``name`` the event title), kept readable as history.
    ``agent`` names an Agent whose access could not follow a merge; it is only
    a failure result, never a persisted ``followed`` entry.
    """

    kind: SkillReferenceKind
    id: str
    name: str

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "id": self.id, "name": self.name}


@dataclass(frozen=True)
class SkillRevision:
    """One recorded change of one Skill in one home.

    ``actor`` is ``human``, ``agent``, ``reflection``, ``librarian``, ``extension`` or
    ``external`` (baseline and external revisions). ``live`` is set when the
    revision moved the Skill into or out of the home; ``archive_id`` names the
    archived package involved. ``origin``/``created_at``/``pinned`` carry a
    Skill's provenance where a revision starts or restores it. ``followed``
    lists, on the archive revision of a Skill merged into ``absorbed_into``,
    what was planned to move with it. The merge's Tool result reports failures;
    the history does not confirm those moves.
    """

    id: int
    at: str
    skill: str
    kind: SkillRevisionKind
    actor: str
    files: tuple[SkillFileRecord, ...] = ()
    session_id: str | None = None
    run_id: str | None = None
    run_kind: str | None = None
    subject_created_at: str | None = None
    session_generation_id: str | None = None
    origin: str | None = None
    created_at: str | None = None
    pinned: bool | None = None
    live: bool | None = None
    reason: str | None = None
    absorbed_into: str | None = None
    archive_id: str | None = None
    reverts: tuple[int, ...] = ()
    followed: tuple[SkillReference, ...] = ()
    restore_transaction: str | None = None
    revert_transaction: str | None = None
    package: str | None = None
    absorbed_into_package: str | None = None

    @property
    def package_name(self) -> str:
        """The package directory, which stays stable across frontmatter edits."""
        return self.package if self.package is not None else self.skill

    @property
    def attended(self) -> bool:
        """Whether a person, attended Agent, or outside edit made this revision."""
        return self.actor in {"human", "agent", EXTERNAL_ACTOR}

    @property
    def moves(self) -> bool:
        """Whether the revision started, ended or moved the Skill's live package."""
        return self.kind in ("baseline", "create") or self.live is not None

    def to_dict(self) -> dict[str, Any]:
        """Return the public projection: no file texts or hashes.

        ``live`` appears only on a revision that moved the Skill into (true) or
        out of (false) the home.
        """
        data: dict[str, Any] = {
            "id": self.id,
            "at": self.at,
            "skill": self.skill,
            "kind": self.kind,
            "actor": self.actor,
            "files": [record.to_dict() for record in self.files],
        }
        for key in (
            "session_id",
            "run_id",
            "run_kind",
            "origin",
            "pinned",
            "live",
            "reason",
            "absorbed_into",
            "archive_id",
        ):
            value = getattr(self, key)
            if value is not None:
                data[key] = value
        if self.reverts:
            data["reverts"] = list(self.reverts)
        if self.followed:
            data["followed"] = [reference.to_dict() for reference in self.followed]
        return data


def _line(revision: SkillRevision, texts: Mapping[str, str]) -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    for record in revision.files:
        item: dict[str, Any] = {
            "path": record.path,
            "change": record.change,
            "before": record.before,
            "after": record.after,
        }
        if record.stored:
            item["text"] = texts[record.path]
        files.append(item)
    data: dict[str, Any] = {
        "v": _FORMAT_VERSION,
        "id": revision.id,
        "at": revision.at,
        "skill": revision.skill,
        "kind": revision.kind,
        "actor": revision.actor,
        "files": files,
    }
    for key in (
        "session_id",
        "run_id",
        "run_kind",
        "subject_created_at",
        "session_generation_id",
        "restore_transaction",
        "revert_transaction",
        "origin",
        "created_at",
        "pinned",
        "live",
        "reason",
        "absorbed_into",
        "archive_id",
        "package",
        "absorbed_into_package",
    ):
        value = getattr(revision, key)
        if value is not None:
            data[key] = value
    if revision.reverts:
        data["reverts"] = list(revision.reverts)
    if revision.followed:
        data["followed"] = [reference.to_dict() for reference in revision.followed]
    return data


def encode_revision(revision: SkillRevision, texts: Mapping[str, str]) -> bytes:
    line = json.dumps(_line(revision, texts), ensure_ascii=False, separators=(",", ":"))
    return line.encode("utf-8")


def stored_text(line: bytes, path: str) -> str | None:
    """Read one file from a revision without retaining text in the replayed log."""
    try:
        data = json.loads(line.decode("utf-8"))
    except ValueError, RecursionError:
        return None
    for item in data.get("files", []) if isinstance(data, dict) else []:
        if isinstance(item, dict) and item.get("path") == path:
            text = item.get("text")
            return text if isinstance(text, str) else None
    return None


def _parse_revision(line: bytes) -> SkillRevision | None:
    """Parse one history line, or ``None`` when it is not a readable revision.

    Bytes that are not UTF-8, invalid JSON, another format version, an unknown
    kind or actor, or a missing or mistyped field all make a line unreadable.
    """
    try:
        data = json.loads(line.decode("utf-8"))
        if not isinstance(data, dict) or data.get("v") != _FORMAT_VERSION:
            return None
        # A new archive reason must not hide the package's lineage or pin.
        reason = _optional_text(data.get("reason"))
        return SkillRevision(
            id=_integer(data["id"]),
            at=_text(data["at"]),
            skill=_text(data["skill"]),
            kind=_member(data["kind"], _KINDS),
            actor=_member(data["actor"], _ACTORS),
            files=tuple(_parse_file(item) for item in _array(data.get("files", []))),
            session_id=_optional_text(data.get("session_id")),
            run_id=_optional_text(data.get("run_id")),
            run_kind=_optional_text(data.get("run_kind")),
            session_generation_id=_optional_text(data.get("session_generation_id")),
            subject_created_at=_optional_text(data.get("subject_created_at")),
            restore_transaction=_optional_text(data.get("restore_transaction")),
            revert_transaction=_optional_text(data.get("revert_transaction")),
            origin=_optional_member(data.get("origin"), frozenset(SKILL_ACTORS)),
            created_at=_optional_text(data.get("created_at")),
            pinned=_optional_bool(data.get("pinned")),
            live=_optional_bool(data.get("live")),
            reason=reason if reason in _REASONS else None,
            absorbed_into=_optional_text(data.get("absorbed_into")),
            absorbed_into_package=_optional_text(data.get("absorbed_into_package")),
            archive_id=_optional_text(data.get("archive_id")),
            reverts=tuple(_integer(item) for item in _array(data.get("reverts", []))),
            followed=tuple(_parse_reference(item) for item in _array(data.get("followed", []))),
            package=_optional_text(data.get("package")),
        )
    # ValueError includes undecodable bytes and invalid JSON; RecursionError is
    # deeply nested JSON.
    except KeyError, TypeError, ValueError, RecursionError:
        return None


def _parse_reference(data: Any) -> SkillReference:
    if not isinstance(data, dict):
        raise ValueError("malformed Skill reference")
    return SkillReference(
        kind=_member(data["kind"], _REFERENCE_KINDS),
        id=_text(data["id"]),
        name=_text(data["name"]),
    )


def _parse_file(data: Any) -> SkillFileRecord:
    if not isinstance(data, dict):
        raise ValueError("malformed Skill file change")
    text = data.get("text")
    if text is not None and not isinstance(text, str):
        raise ValueError("malformed Skill file text")
    return SkillFileRecord(
        path=_text(data["path"]),
        change=_member(data["change"], _CHANGES),
        before=_optional_text(data.get("before")),
        after=_optional_text(data.get("after")),
        stored=text is not None,
    )


def _member(value: Any, allowed: frozenset[str]) -> Any:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError("unexpected value")
    return value


def _optional_member(value: Any, allowed: frozenset[str]) -> Any:
    return None if value is None else _member(value, allowed)


def _array(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError("expected a list")
    return value


def _integer(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("expected an integer")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("expected a string")
    return value


def _optional_text(value: Any) -> str | None:
    return None if value is None else _text(value)


def _optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError("expected a boolean")
    return value

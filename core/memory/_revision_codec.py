"""Memory revision records and their append-only JSON Lines representation."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from core.memory.memory import MemoryScope


_FORMAT_VERSION = 1

MemoryChangeOp = Literal["added", "removed", "replaced"]
MemoryRevisionKind = Literal["baseline", "edit", "external", "revert"]
_CHANGE_OPS = frozenset({"added", "removed", "replaced"})
_REVISION_KINDS = frozenset({"baseline", "edit", "external", "revert"})
_SCOPES = frozenset({"agent", "user", "project"})


@dataclass(frozen=True)
class MemoryChange:
    """One changed entry: ``text`` is the added, removed or new text.

    ``previous`` is a replaced entry's old text. ``index`` is the entry's
    position: before the change for removed and replaced entries, after it for
    added ones.
    """

    op: MemoryChangeOp
    text: str
    index: int
    previous: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"op": self.op, "text": self.text, "index": self.index}
        if self.previous is not None:
            data["previous"] = self.previous
        return data


@dataclass(frozen=True)
class MemoryRevision:
    """One recorded change of one Memory scope.

    ``actor`` names who changed it (``tool``, ``rpc``, ``internal``, or
    ``external`` for a change outside the service); ``session_id``/``run_id``
    name the Run of a Tool change and ``run_kind`` its Run kind (such as
    ``user`` or ``memory_reflection``). ``entries`` holds the complete state of a
    ``baseline`` or ``external`` revision; ``reverts`` the revisions a
    ``revert`` took back.
    """

    id: int
    at: str
    scope: MemoryScope
    kind: MemoryRevisionKind
    actor: str
    state: str
    changes: tuple[MemoryChange, ...] = ()
    entries: tuple[str, ...] | None = None
    session_id: str | None = None
    run_id: str | None = None
    run_kind: str | None = None
    reverts: tuple[int, ...] = ()
    agent_id: str | None = None
    revert_transaction: str | None = None
    # Stable only within this in-memory replay of the owner's readable rows.
    position: int = field(default=0, repr=False, compare=False)
    skipped_before: bool = field(default=False, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "at": self.at,
            "scope": self.scope,
            "kind": self.kind,
            "actor": self.actor,
            "changes": [change.to_dict() for change in self.changes],
        }
        if self.entries is not None:
            data["entries"] = list(self.entries)
        if self.session_id is not None:
            data["session_id"] = self.session_id
        if self.run_id is not None:
            data["run_id"] = self.run_id
        if self.run_kind is not None:
            data["run_kind"] = self.run_kind
        if self.reverts:
            data["reverts"] = list(self.reverts)
        if self.agent_id is not None:
            data["agent_id"] = self.agent_id
        return data


def append_revision(path: Path, revision: MemoryRevision) -> None:
    revert_transaction = revision.revert_transaction
    payload = {"v": _FORMAT_VERSION, **revision.to_dict(), "state": revision.state}
    if revert_transaction is not None:
        payload["revert_transaction"] = revert_transaction
    line = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    data = (line + "\n").encode("utf-8")
    try:
        with path.open("a+b") as handle:
            end = handle.seek(0, os.SEEK_END)
            if end:
                handle.seek(end - 1)
                if handle.read(1) != b"\n":
                    # A torn last line stays its own (skipped) line instead of
                    # swallowing this revision.
                    data = b"\n" + data
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        from core.memory.memory import MemoryError

        raise MemoryError(f"failed to write Memory history {path}: {exc}") from exc


def _parse_revision(line: bytes, position: int, *, skipped_before: bool) -> MemoryRevision | None:
    """Return the revision one history line records, or ``None`` for any other line.

    Bytes that are not UTF-8, text that is not JSON, another format version and
    a missing or mistyped field all make a line unreadable; the history skips it.
    """
    try:
        data = json.loads(line.decode("utf-8"))
        if not isinstance(data, dict) or _integer(data.get("v")) != _FORMAT_VERSION:
            return None
        entries = data.get("entries")
        return MemoryRevision(
            id=_integer(data["id"]),
            position=position,
            skipped_before=skipped_before,
            at=_text(data["at"]),
            scope=_member(data["scope"], _SCOPES),
            kind=_member(data["kind"], _REVISION_KINDS),
            actor=_text(data["actor"]),
            state=_text(data["state"]),
            changes=tuple(_parse_change(item) for item in _array(data.get("changes", []))),
            entries=None if entries is None else tuple(_text(item) for item in _array(entries)),
            session_id=_optional_text(data.get("session_id")),
            run_id=_optional_text(data.get("run_id")),
            run_kind=_optional_text(data.get("run_kind")),
            reverts=tuple(_integer(item) for item in _array(data.get("reverts", []))),
            agent_id=_optional_text(data.get("agent_id")),
            revert_transaction=_optional_text(data.get("revert_transaction")),
        )
    # ValueError includes undecodable bytes and invalid JSON; RecursionError is
    # deeply nested JSON.
    except KeyError, TypeError, ValueError, RecursionError:
        return None


def _parse_change(data: Any) -> MemoryChange:
    if not isinstance(data, dict):
        raise ValueError("malformed Memory change")
    return MemoryChange(
        op=_member(data.get("op"), _CHANGE_OPS),
        text=_text(data["text"]),
        index=_integer(data["index"]),
        previous=_optional_text(data.get("previous")),
    )


def _member(value: Any, allowed: frozenset[str]) -> Any:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError("unexpected value")
    return value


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
        raise ValueError("expected text")
    # JSON escapes can construct a surrogate that was never valid UTF-8.
    value.encode("utf-8")
    return value


def _optional_text(value: Any) -> str | None:
    return None if value is None else _text(value)

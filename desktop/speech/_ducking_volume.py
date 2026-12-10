"""Worker-owned Windows mixer changes and their shared crash journal."""

from __future__ import annotations

import json
import logging
import math
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TypeGuard

if TYPE_CHECKING:
    from desktop.speech.ducking import AppSession, SessionBackend

logger = logging.getLogger("vbot.desktop.speech.ducking")

# Core Audio returns the float written by the caller, up to float32 rounding.
_VOLUME_EPSILON = 1e-5
_STEP_SECONDS = 0.03


@dataclass
class _Entry:
    identifier: str
    original: float
    goal: float
    applied: float
    # A crash can interrupt a ramp after a write but before the final checkpoint.
    # Only the values on that ramp could then have been ours.
    ramp: tuple[float, ...] = ()

    legacy: bool = False

    def matches(self, volume: float) -> bool:
        if self.legacy:
            return self.goal - _VOLUME_EPSILON <= volume <= self.original + _VOLUME_EPSILON
        return abs(volume - self.applied) <= _VOLUME_EPSILON or any(
            abs(volume - v) <= _VOLUME_EPSILON for v in self.ramp
        )


def _level(value: object) -> TypeGuard[float]:
    return isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value <= 1


def _load(path: Path) -> dict[str, _Entry]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        logger.warning("Discarded a malformed audio ducking journal")
        return {}
    if not isinstance(raw, dict) or not isinstance(raw.get("sessions"), list):
        return {}
    entries: dict[str, _Entry] = {}
    for item in raw["sessions"]:
        if not isinstance(item, dict):
            continue
        instance, identifier = item.get("instance"), item.get("identifier")
        original, goal = item.get("original"), item.get("goal")
        applied = item.get("applied", goal)
        if not isinstance(instance, str) or not instance or not isinstance(identifier, str):
            continue
        if not (_level(original) and _level(goal) and _level(applied) and goal < original):
            continue
        ramp = item.get("ramp", [])
        if not isinstance(ramp, list) or not all(_level(v) for v in ramp):
            continue
        entries[instance] = _Entry(
            identifier, original, goal, applied, tuple(ramp), "applied" not in item
        )
    return entries


def _save(path: Path, entries: dict[str, _Entry]) -> None:
    if not entries:
        path.unlink(missing_ok=True)
        return
    sessions = [
        {
            "instance": instance,
            "identifier": entry.identifier,
            "original": entry.original,
            "goal": entry.goal,
            **({} if entry.legacy else {"applied": entry.applied}),
            "ramp": entry.ramp,
        }
        for instance, entry in entries.items()
    ]
    # Publish the recovery data before touching a persistent Windows slider.
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=path.parent,
        delete_on_close=False,
        prefix=f".{path.name}.",
        suffix=".tmp",
    ) as temporary_file:
        json.dump({"version": 1, "sessions": sessions}, temporary_file)
        temporary_file.close()
        Path(temporary_file.name).replace(path)


class MixerChanges:
    """One Desktop has the mixer lock. Never forget a write until it is undone."""

    def __init__(self, backend: SessionBackend, journal: Path) -> None:
        self._backend = backend
        self._journal = journal
        self._pending = _load(journal)
        self._active: dict[str, _Entry] = {}

    def recover(self) -> bool:
        """Retry missing or failed restores, including after app or Desktop restart."""
        if not self._pending:
            return False
        current = {s.instance: s for s in self._backend.sessions()}
        # Instance IDs change on restart. Never use a sibling's volume when more
        # than one instance might own an app's remembered setting.
        candidates: dict[str, list[AppSession]] = {}
        for candidate in current.values():
            if candidate.identifier and candidate.instance not in self._pending:
                candidates.setdefault(candidate.identifier, []).append(candidate)
        missing = [e.identifier for k, e in self._pending.items() if k not in current]
        restore: dict[str, float] = {}
        keys: dict[str, str] = {}
        before = len(self._pending)
        for instance, entry in list(self._pending.items()):
            session = current.get(instance)
            if session is None:
                matches = candidates.get(entry.identifier, [])
                if len(matches) != 1 or missing.count(entry.identifier) != 1:
                    continue
                session = matches[0]
            if not entry.matches(session.volume) or math.isclose(
                session.volume, entry.original, abs_tol=_VOLUME_EPSILON
            ):
                # Already restored, or someone else took ownership of this slider.
                del self._pending[instance]
                continue
            restore[session.instance] = entry.original
            keys[session.instance] = instance
        if restore:
            for written in self._backend.set_volumes(restore):
                del self._pending[keys[written]]
        if len(self._pending) != before:
            _save(self._journal, self._pending)
        return bool(self._pending)

    def begin(self, level: float) -> None:
        """Keep unresolved original levels across subsequent recordings."""
        blocked = {e.identifier for e in self._pending.values() if e.identifier}
        for session in self._backend.sessions():
            instance = session.instance
            volume = session.volume
            saved = self._pending.get(instance)
            if saved is not None:
                # When the previous owner closed during our recording, inherit
                # its original and goal without a brief restore or a second cut.
                if saved.matches(volume):
                    self._active[instance] = _Entry(
                        saved.identifier, saved.original, saved.goal, volume
                    )
                    del self._pending[instance]
            elif (
                session.identifier
                and session.identifier not in blocked
                and volume > _VOLUME_EPSILON
            ):
                self._active[instance] = _Entry(session.identifier, volume, volume * level, volume)

    def ramp(
        self,
        *,
        down: bool,
        seconds: float,
        interrupted: Callable[[float], bool],
    ) -> bool:
        """Return False on a change of direction. Call only while owning the mixer."""
        if (
            not self._active
            or down
            and all(abs(e.applied - e.goal) <= _VOLUME_EPSILON for e in self._active.values())
        ):
            return True
        steps = max(1, round(seconds / _STEP_SECONDS))
        for entry in self._active.values():
            end = entry.goal if down else entry.original
            entry.ramp = tuple(
                entry.applied + (end - entry.applied) * i / steps for i in range(1, steps + 1)
            )
        try:
            _save(self._journal, self._pending | self._active)
        except OSError:
            if down:
                raise
            # We cannot log intermediate levels. A single jump either restores
            # the original or leaves the previously recorded value recoverable.
            logger.warning("Could not checkpoint the audio restore", exc_info=True)
            steps = 1
            for entry in self._active.values():
                entry.ramp = (entry.original,)
        for step in range(steps):
            if interrupted(_STEP_SECONDS if step else 0.0):
                return False
            current = {s.instance: s.volume for s in self._backend.sessions()}
            targets: dict[str, float] = {}
            for instance, entry in list(self._active.items()):
                volume = current.get(instance)
                if volume is None:
                    self._defer(instance)
                elif abs(volume - entry.applied) > _VOLUME_EPSILON:
                    del self._active[instance]
                else:
                    targets[instance] = entry.ramp[step]
            if not targets:
                break
            written = self._backend.set_volumes(targets)
            for instance, target in targets.items():
                if instance in written:
                    self._active[instance].applied = target
                else:
                    self._defer(instance)
            if not self._active:
                break
        for entry in self._active.values():
            entry.ramp = ()
        if not down:
            self._active.clear()
        _save(self._journal, self._pending | self._active)
        return True

    def _defer(self, instance: str) -> None:
        entry = self._active.pop(instance)
        if abs(entry.applied - entry.original) > _VOLUME_EPSILON:
            entry.ramp = ()
            self._pending[instance] = entry

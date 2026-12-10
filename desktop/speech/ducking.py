"""Audio ducking: other apps play quieter while the Desktop records speech.

While a short recording runs (a Voice command after its wake phrase, a Desktop
dictation take, a Chat microphone recording in the Desktop page), every other
app's audio session plays at ``level`` (default 25 %) of its own volume, and
returns to it once the last recording ends. vBot's own sessions (the cues)
keep their level, and so does the endpoint master volume: Live voice and
continuous wake phrase listening never duck.

:class:`AudioDucking` owns:

- the stored ``audio_ducking`` settings section ``{enabled, level}``
  (tolerant parsing, strict changes);
- the holds: :meth:`AudioDucking.hold` returns a release, and other apps stay
  ducked while any hold is open; :meth:`AudioDucking.set_page_recording` is
  the page's single hold;
- one worker thread (``vbot-audio-ducking``) that does every Core Audio call,
  so callers on the capture or detection path never wait for it. It ramps the
  volumes briefly instead of jumping;
- restoration: a session whose volume was changed meanwhile (by the user or
  the app) is left alone; a journal file beside the settings records the
  original volumes while ducked, so a Desktop that ended while ducked restores
  them on its next start.

Only Windows has a backend (``_ducking_windows.py``); elsewhere ducking is
unsupported and holds do nothing.
"""

from __future__ import annotations

import json
import logging
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from desktop import settings as desktop_settings

logger = logging.getLogger("vbot.desktop.speech.ducking")

AUDIO_DUCKING_KEY = "audio_ducking"
ERROR_AUDIO_DUCKING_CONFIG_INVALID = "audio_ducking_config_invalid"
JOURNAL_FILE_NAME = "audio-ducking.json"

DEFAULT_LEVEL = 0.25
MIN_LEVEL = 0.1
MAX_LEVEL = 0.5
DUCK_SECONDS = 0.15
RESTORE_SECONDS = 0.4
STEP_SECONDS = 0.03
_STOP_JOIN_SECONDS = 2.0
# Volumes read back as written; a larger difference is someone else's change.
_TOLERANCE = 0.02
_JOURNAL_VERSION = 1

_KEY_ENABLED = "enabled"
_KEY_LEVEL = "level"
_CHANGE_KEYS = frozenset((_KEY_ENABLED, _KEY_LEVEL))


@dataclass(frozen=True)
class AppSession:
    """One other app's audio session and its current volume (0..1).

    ``instance`` identifies this session while it exists; ``identifier`` the
    app's sessions across restarts, which share the volume Windows remembers.
    """

    instance: str
    identifier: str
    volume: float


class SessionBackend(Protocol):
    """Lists and sets other apps' session volumes; used on one thread only."""

    def open(self) -> None: ...

    def close(self) -> None: ...

    def sessions(self) -> list[AppSession]: ...

    def set_volumes(self, volumes: Mapping[str, float]) -> None: ...


class AudioDuckingConfigError(ValueError):
    """An invalid ducking change; ``field`` names the offending key."""

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field
        self.error_code = ERROR_AUDIO_DUCKING_CONFIG_INVALID


@dataclass(frozen=True)
class AudioDuckingSettings:
    """Whether recordings duck other apps, and the share of volume they keep."""

    enabled: bool = True
    level: float = DEFAULT_LEVEL

    def to_dict(self) -> dict[str, Any]:
        """Return the stored ``{enabled, level}`` form."""
        return {_KEY_ENABLED: self.enabled, _KEY_LEVEL: self.level}


def _valid_level(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    level = round(float(value), 2)
    return level if MIN_LEVEL <= level <= MAX_LEVEL else None


def parse_audio_ducking_settings(raw: object) -> AudioDuckingSettings:
    """Build the settings from the stored section; each malformed field falls back."""
    section = raw if isinstance(raw, Mapping) else {}
    enabled = section.get(_KEY_ENABLED)
    level = _valid_level(section.get(_KEY_LEVEL))
    return AudioDuckingSettings(
        enabled=enabled if isinstance(enabled, bool) else True,
        level=level if level is not None else DEFAULT_LEVEL,
    )


def apply_audio_ducking_changes(raw: object, changes: object) -> dict[str, Any]:
    """Validate one partial change (``enabled``, ``level``) and return the new section.

    Any invalid part rejects the whole change; unknown stored keys are kept.
    """
    if not isinstance(changes, Mapping):
        raise AudioDuckingConfigError("Audio ducking changes must be an object")
    for key in changes:
        if key not in _CHANGE_KEYS:
            raise AudioDuckingConfigError(f"Unknown audio ducking setting: {key}", field=str(key))
    section = dict(raw) if isinstance(raw, Mapping) else {}
    if _KEY_ENABLED in changes:
        if not isinstance(changes[_KEY_ENABLED], bool):
            raise AudioDuckingConfigError(
                "Audio ducking must be enabled or disabled with true or false", field=_KEY_ENABLED
            )
        section[_KEY_ENABLED] = changes[_KEY_ENABLED]
    if _KEY_LEVEL in changes:
        level = _valid_level(changes[_KEY_LEVEL])
        if level is None:
            raise AudioDuckingConfigError(
                f"The level must be a number from {MIN_LEVEL} to {MAX_LEVEL}", field=_KEY_LEVEL
            )
        section[_KEY_LEVEL] = level
    return section


@dataclass
class _Ducked:
    """A session this ducking lowered: its own volume, the ducked one, and the last written."""

    identifier: str
    original: float
    goal: float
    applied: float


_DEFAULT_BACKEND: Any = object()


class AudioDucking:
    """Lowers other apps' audio while any recording holds it; see the module docstring.

    Every public method is thread-safe and returns without waiting for Core
    Audio. ``backend`` is a test seam (``None``: unsupported); ``duck_seconds``
    and ``restore_seconds`` are the ramp lengths.
    """

    def __init__(
        self,
        *,
        settings_path: Path | None,
        backend: SessionBackend | None = _DEFAULT_BACKEND,
        duck_seconds: float = DUCK_SECONDS,
        restore_seconds: float = RESTORE_SECONDS,
    ) -> None:
        if backend is _DEFAULT_BACKEND:
            from desktop.speech._ducking_windows import default_sessions

            backend = default_sessions()
        self._backend: SessionBackend | None = backend
        self._settings_path = settings_path
        self._journal_path = (
            settings_path.parent / JOURNAL_FILE_NAME if settings_path is not None else None
        )
        self._duck_seconds = duck_seconds
        self._restore_seconds = restore_seconds
        self._mutation_lock = threading.Lock()
        self._condition = threading.Condition()
        self._settings = parse_audio_ducking_settings(
            desktop_settings.read_section(AUDIO_DUCKING_KEY, settings_path)
        )
        self._holders = 0
        self._page_release: Callable[[], None] | None = None
        # A failed duck skips the rest of the current holds instead of retrying.
        self._suspended = False
        self._closing = False
        self._worker: threading.Thread | None = None
        # Worker-only state: the lowered sessions (None: nothing lowered), and
        # whether they reached their ducked volume.
        self._entries: dict[str, _Ducked] | None = None
        self._at_goal = False

    @property
    def supported(self) -> bool:
        """Whether this platform can duck other apps."""
        return self._backend is not None

    def status(self) -> dict[str, Any]:
        """Return ``{supported, enabled, level}`` for the WebUI."""
        with self._condition:
            settings = self._settings
        return {"supported": self.supported, **settings.to_dict()}

    def update(self, changes: object) -> dict[str, Any]:
        """Validate, persist and apply one partial change; returns the status.

        Turning ducking off while other apps are ducked restores them at once;
        a new level applies from the next recording.
        """
        with self._mutation_lock:
            section = desktop_settings.update_section(
                AUDIO_DUCKING_KEY,
                lambda raw: apply_audio_ducking_changes(raw, changes),
                self._settings_path,
            )
            updated = parse_audio_ducking_settings(section)
            with self._condition:
                if updated != self._settings:
                    logger.info(
                        "Audio ducking changed (enabled=%s, level=%.2f)",
                        updated.enabled,
                        updated.level,
                    )
                self._settings = updated
                if self._holders:
                    self._ensure_worker_locked()
                self._condition.notify_all()
        return self.status()

    def start(self) -> None:
        """Restore volumes a previous Desktop left ducked (call once at startup)."""
        if self._journal_path is None or not self._journal_path.exists():
            return
        with self._condition:
            self._ensure_worker_locked(recover=True)

    def hold(self) -> Callable[[], None]:
        """Duck other apps until the returned (idempotent) release is called."""
        with self._condition:
            if self._closing:
                return lambda: None
            self._holders += 1
            self._ensure_worker_locked()
            self._condition.notify_all()
        released = False

        def release() -> None:
            nonlocal released
            with self._condition:
                if released:
                    return
                released = True
                self._holders -= 1
                if self._holders == 0:
                    self._suspended = False
                self._condition.notify_all()

        return release

    def set_page_recording(self, recording: bool) -> None:
        """Hold while the loaded page records; a new document ends its hold."""
        with self._condition:
            release, self._page_release = self._page_release, None
        if recording:
            new_release = self.hold()
            with self._condition:
                self._page_release = new_release
        if release is not None:
            release()

    def close(self) -> None:
        """Restore other apps at once and end the worker (final)."""
        with self._condition:
            self._closing = True
            self._condition.notify_all()
            worker = self._worker
        if worker is not None:
            worker.join(_STOP_JOIN_SECONDS)
            if worker.is_alive():
                logger.warning("Audio ducking did not finish restoring in time")

    # -- Worker ------------------------------------------------------------------

    def _wanted_locked(self) -> bool:
        return (
            self._holders > 0
            and self._settings.enabled
            and not self._suspended
            and not self._closing
        )

    def _ensure_worker_locked(self, *, recover: bool = False) -> None:
        if self._backend is None or self._worker is not None or self._closing:
            return
        if not recover and not self._settings.enabled:
            return
        self._worker = threading.Thread(
            target=self._run, args=(self._backend,), name="vbot-audio-ducking", daemon=True
        )
        self._worker.start()

    def _run(self, backend: SessionBackend) -> None:
        try:
            backend.open()
        except Exception:
            logger.warning("Audio ducking is unavailable", exc_info=True)
            return
        try:
            self._recover(backend)
            while True:
                with self._condition:
                    while True:
                        wanted = self._wanted_locked()
                        if wanted and (self._entries is None or not self._at_goal):
                            break
                        if not wanted and self._entries is not None:
                            break
                        if self._closing:
                            return
                        self._condition.wait()
                try:
                    if wanted:
                        self._duck(backend)
                    else:
                        self._restore(backend)
                except Exception:
                    logger.warning("Audio ducking failed", exc_info=True)
                    self._abandon(backend)
        finally:
            try:
                backend.close()
            except Exception:
                logger.warning("Audio ducking could not release Core Audio", exc_info=True)

    def _duck(self, backend: SessionBackend) -> None:
        if self._entries is None:
            with self._condition:
                level = self._settings.level
            self._entries = {
                session.instance: _Ducked(
                    session.identifier, session.volume, session.volume * level, session.volume
                )
                for session in backend.sessions()
                if session.volume > _TOLERANCE  # nothing to lower
            }
            self._write_journal()
            logger.debug("Ducking %d app sessions to %.2f", len(self._entries), level)
        self._at_goal = self._ramp(backend, toward_goal=True, seconds=self._duck_seconds)

    def _restore(self, backend: SessionBackend) -> None:
        self._at_goal = False
        with self._condition:
            seconds = 0.0 if self._closing else self._restore_seconds
        if self._ramp(backend, toward_goal=False, seconds=seconds):
            self._entries = None
            self._remove_journal()
            logger.debug("Restored the ducked app sessions")

    def _ramp(self, backend: SessionBackend, *, toward_goal: bool, seconds: float) -> bool:
        """Move every entry toward its goal or original; ``False`` when interrupted."""
        entries = self._entries
        assert entries is not None
        steps = max(1, round(seconds / STEP_SECONDS))
        starts = {instance: entry.applied for instance, entry in entries.items()}
        for step in range(1, steps + 1):
            with self._condition:
                if self._wanted_locked() != toward_goal:
                    return False
            if not entries:
                return True
            current = {session.instance: session.volume for session in backend.sessions()}
            targets: dict[str, float] = {}
            for instance, entry in list(entries.items()):
                volume = current.get(instance)
                if volume is None or abs(volume - entry.applied) > _TOLERANCE:
                    # Gone, or changed by the user or the app: theirs from now on.
                    del entries[instance]
                    continue
                end = entry.goal if toward_goal else entry.original
                entry.applied = starts[instance] + (end - starts[instance]) * step / steps
                targets[instance] = entry.applied
            backend.set_volumes(targets)
            if step < steps:
                with self._condition:
                    self._condition.wait(STEP_SECONDS)
        return True

    def _abandon(self, backend: SessionBackend) -> None:
        """After a failure: put back what can be put back, and skip the current holds."""
        entries, self._entries = self._entries, None
        self._at_goal = False
        with self._condition:
            self._suspended = self._holders > 0
        if not entries:
            self._remove_journal()
            return
        try:
            backend.set_volumes({instance: entry.original for instance, entry in entries.items()})
        except Exception:
            # The journal stays; the next start tries again.
            logger.warning("Ducked app volumes could not be restored", exc_info=True)
            return
        self._remove_journal()

    # -- Journal -----------------------------------------------------------------

    def _write_journal(self) -> None:
        if self._journal_path is None or not self._entries:
            return
        document = {
            "version": _JOURNAL_VERSION,
            "sessions": [
                {
                    "instance": instance,
                    "identifier": entry.identifier,
                    "original": entry.original,
                    "goal": entry.goal,
                }
                for instance, entry in self._entries.items()
            ],
        }
        path = self._journal_path
        try:
            # A crash mid-write leaves the previous journal or none, never half of one.
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=path.parent,
                delete_on_close=False,
                prefix=f".{path.name}.",
                suffix=".tmp",
            ) as temporary_file:
                temporary_file.write(json.dumps(document, indent=2) + "\n")
                temporary_file.close()
                Path(temporary_file.name).replace(path)
        except OSError:
            logger.warning("The audio ducking journal could not be written", exc_info=True)

    def _remove_journal(self) -> None:
        if self._journal_path is None:
            return
        try:
            self._journal_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("The audio ducking journal could not be removed", exc_info=True)

    def _recover(self, backend: SessionBackend) -> None:
        """Restore what a previous Desktop left ducked, then forget the journal.

        A session counts as still ducked when its volume lies between the ducked
        and the original volume (a ramp may have been cut off). Sessions of an
        app that restarted meanwhile match by the app's identifier, since
        Windows gives them the remembered volume.
        """
        if self._journal_path is None:
            return
        try:
            raw = json.loads(self._journal_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except OSError, ValueError:
            logger.warning("The audio ducking journal is unreadable; it is discarded")
            self._remove_journal()
            return
        recorded = raw.get("sessions") if isinstance(raw, dict) else None
        by_instance: dict[str, tuple[float, float]] = {}
        by_identifier: dict[str, tuple[float, float]] = {}
        for item in recorded if isinstance(recorded, list) else []:
            if not isinstance(item, dict):
                continue
            original, goal = item.get("original"), item.get("goal")
            if not isinstance(original, int | float) or not isinstance(goal, int | float):
                continue
            volumes = (float(original), float(goal))
            if isinstance(item.get("instance"), str):
                by_instance[item["instance"]] = volumes
            if isinstance(item.get("identifier"), str) and item["identifier"]:
                by_identifier[item["identifier"]] = volumes
        targets: dict[str, float] = {}
        for session in backend.sessions():
            found = by_instance.get(session.instance) or by_identifier.get(session.identifier)
            if found is None:
                continue
            original, goal = found
            if goal - _TOLERANCE <= session.volume < original - _TOLERANCE:
                targets[session.instance] = original
        if targets:
            backend.set_volumes(targets)
            logger.info("Restored %d app volumes a previous Desktop left ducked", len(targets))
        self._remove_journal()

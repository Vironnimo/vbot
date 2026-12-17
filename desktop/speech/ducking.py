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
  the app) is left alone; a per-user journal shared by the Desktops records the
  original volumes while ducked, so a Desktop that ended while ducked restores
  them on its next start.

Only Windows has a backend (``_ducking_windows.py``); elsewhere ducking is
unsupported and holds do nothing.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from core.utils.file_status import exists_strict
from desktop import settings as desktop_settings
from desktop.speech._ducking_ownership import DuckingOwnership, default_ducking_directory
from desktop.speech._ducking_volume import MixerChanges

logger = logging.getLogger("vbot.desktop.speech.ducking")

AUDIO_DUCKING_KEY = "audio_ducking"
ERROR_AUDIO_DUCKING_CONFIG_INVALID = "audio_ducking_config_invalid"
JOURNAL_FILE_NAME = "audio-ducking.json"

DEFAULT_LEVEL = 0.25
MIN_LEVEL = 0.1
MAX_LEVEL = 0.5
DUCK_SECONDS = 0.15
RESTORE_SECONDS = 0.4
_STOP_JOIN_SECONDS = 2.0
_OWNER_POLL = 0.05
_RECOVERY_POLL = 5.0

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

    def set_volumes(self, volumes: Mapping[str, float]) -> set[str]: ...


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
    level = round(value, 2)
    return float(level) if MIN_LEVEL <= level <= MAX_LEVEL else None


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
        self._journal_path = default_ducking_directory() / JOURNAL_FILE_NAME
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
        self._generation = 0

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

    def _recovery_pending(self) -> bool:
        try:
            return exists_strict(self._journal_path)
        except OSError:
            # A temporarily locked directory is not evidence of a clean mixer.
            # Let the worker retry under the mixer lock.
            return True

    def start(self) -> None:
        """Restore volumes a previous Desktop left ducked (call once at startup)."""
        if not self.supported or not self._recovery_pending():
            return
        with self._condition:
            self._ensure_worker_locked(recover=True)

    def hold(self) -> Callable[[], None]:
        """Duck other apps until the returned (idempotent) release is called."""
        with self._condition:
            if self._closing:
                return lambda: None
            if not self._holders:
                self._generation += 1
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

    def set_page_recording(
        self, recording: bool, *, current: Callable[[], bool] | None = None
    ) -> None:
        """Validate the document and change its one hold atomically with page teardown."""
        with self._condition:
            if current is not None and not current():
                return
            if recording:
                if (
                    self._page_release is None
                    and self.supported
                    and self._settings.enabled
                    and not self._closing
                ):
                    self._page_release = self.hold()
            elif self._page_release is not None:
                self._page_release()
                self._page_release = None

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
        worker = threading.Thread(
            target=self._run, args=(self._backend,), name="vbot-audio-ducking", daemon=True
        )
        try:
            worker.start()
        except RuntimeError:
            # Ducking is optional. Keep the recording usable and let the next
            # hold try again, without retaining an unstarted thread for close.
            logger.exception("Audio ducking worker could not start")
            return
        self._worker = worker

    def _run(self, backend: SessionBackend) -> None:
        # The thread survives temporary COM failures. A later hold opens a fresh
        # enumerator, even if the audio service was down at the first attempt.
        owner = DuckingOwnership(self._journal_path.parent)
        retry = self._recovery_pending()
        failure = False
        try:
            while True:
                with self._condition:
                    wanted = self._wanted_locked()
                    generation = self._generation
                    if self._closing and not retry:
                        return
                try:
                    owner.set_interested(wanted)
                    if wanted or retry:
                        if owner.try_acquire():
                            try:
                                retry = self._control(backend, owner)
                                if failure:
                                    logger.info("Audio ducking recovered")
                                    failure = False
                            finally:
                                owner.release()
                        else:
                            # Recheck the journal on withdrawal too. An exiting
                            # owner may be handing us the last restore.
                            retry = wanted or self._recovery_pending()
                except Exception:
                    if not failure:
                        logger.warning("Audio ducking was unavailable", exc_info=True)
                        failure = True
                    with self._condition:
                        if self._generation == generation:
                            self._suspended = self._holders > 0
                    retry = self._recovery_pending()
                    owner.close()
                with self._condition:
                    if self._closing:
                        return
                    if self._generation != generation or wanted != self._wanted_locked():
                        continue
                    # No periodic wakeups while idle with a clean journal. A
                    # disconnected device can return after the last recording.
                    delay = _OWNER_POLL if wanted else _RECOVERY_POLL if retry else None
                    self._condition.wait(delay)
        finally:
            owner.close()
            # A peer can withdraw between our last check and releasing the
            # mixer. Whichever of us exits last must pick up that restore.
            try:
                if self._recovery_pending() and not owner.has_interest() and owner.try_acquire():
                    self._control(backend, owner)
            except Exception:
                logger.warning("Pending app volumes could not be restored at exit", exc_info=True)
            finally:
                owner.close()

    def _control(self, backend: SessionBackend, owner: DuckingOwnership) -> bool:
        """Operate on the shared journal and mixer only under exclusive ownership."""
        backend.open()
        try:
            changes = MixerChanges(backend, self._journal_path)
            with self._condition:
                wanted = self._wanted_locked()
                level = self._settings.level
            if not wanted:
                owner.set_interested(False)
                if owner.has_interest():
                    return self._recovery_pending()
                return changes.recover()
            changes.begin(level)
            try:
                if not self._recording(changes, owner):
                    return False
            except Exception:
                # A backend call may have changed some sliders before failing.
                # Re-read the write-ahead record instead of guessing which ones.
                MixerChanges(backend, self._journal_path).recover()
                raise
            return changes.recover()
        finally:
            backend.close()

    def _recording(self, changes: MixerChanges, owner: DuckingOwnership) -> bool:
        """Return False when a peer inherits the journal during shutdown."""

        # The local recording may end halfway through either ramp while another
        # Desktop is still recording. Use the same decision at every step.
        def wanted(delay: float = 0.0) -> bool:
            with self._condition:
                if delay and not self._closing:
                    self._condition.wait(delay)
                local = self._wanted_locked()
                closing = self._closing
            owner.set_interested(local)
            return local or (not closing and owner.has_interest())

        while True:
            if changes.ramp(
                down=True, seconds=self._duck_seconds, interrupted=lambda delay: not wanted(delay)
            ):
                # Sleep indefinitely for a local recording. Only a foreign hold
                # needs polling once no recording in this Desktop remains.
                while True:
                    with self._condition:
                        self._condition.wait_for(lambda: not self._wanted_locked())
                    if not wanted():
                        break
                    with self._condition:
                        self._condition.wait_for(
                            lambda: self._wanted_locked() or self._closing, timeout=_OWNER_POLL
                        )
            with self._condition:
                closing = self._closing
            if closing and owner.has_interest():
                return False
            seconds = 0.0 if closing else self._restore_seconds
            if changes.ramp(down=False, seconds=seconds, interrupted=wanted):
                return True

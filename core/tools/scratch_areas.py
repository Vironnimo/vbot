"""Temporary working trees shared by a Session and its Sub-Agent descendants."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import re
import stat
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from itertools import chain
from pathlib import Path
from threading import Event, Lock, RLock
from weakref import WeakValueDictionary

from core.runs import RunInterruptedError
from core.sessions import SessionAddress
from core.storage.layout import DataDirectoryLayout
from core.tools._scratch_owners import LegacyScratchOwners
from core.utils.atomic import atomic_write_text
from core.utils.directory_identity import directory_identity
from core.utils.errors import VBotError
from core.utils.file_status import is_link_status, stat_or_none
from core.utils.ids import is_safe_id, new_id
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.tree_move import remove_tree
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools

SCRATCH_RETENTION = timedelta(days=7)
SCRATCH_SWEEP_INTERVAL_SECONDS = 3600.0
_LOGGER = get_logger("tools.scratch_areas")
_TRASH = re.compile(r"\.trash-[0-9a-f]{32}\Z")
_INCARNATION = re.compile(r"[0-9a-f]{32}\Z")
_SUB_FOLDER = re.compile(r"sub[1-9][0-9]*\Z")
_RETIRE_PREFIX = ".retire-"


class ScratchUnavailableError(VBotError):
    """Scratch setup failed; callers can continue without the optional folder."""


class _ScratchSweepError(VBotError):
    """Keep a late worker failure safe to log while preserving its public error."""

    def __init__(self, error: Exception) -> None:
        super().__init__("Scratch sweep failed")
        self.error = error


@dataclass(frozen=True, slots=True)
class ScratchFolder:
    """One participant's current folder and the shared area around it."""

    own: Path
    area: Path
    tmp: Path
    recreated: bool
    incarnation: str


class ScratchAreas:
    """Own Scratch placement, activity, retention and archive cleanup.

    ``identity`` returns the live Session's globally unique generation id, or
    ``None`` for a missing Session. Public Session ids are not globally unique.
    Generations survive Agent rename and takeover; reusing an address starts a
    different generation. Ancestors are ordered nearest first. A missing Parent
    ends the live tree, so its surviving descendants start a fresh area.

    Busy addresses are snapshotted by the async caller on the Event Loop. Session
    lookups and every filesystem operation run on workers. Root resolution is
    intentionally uncached: archives, restores and address reuse change it.
    """

    def __init__(
        self,
        data_dir: str | Path,
        *,
        identity: Callable[[SessionAddress], str | None],
        ancestors: Callable[[SessionAddress], Sequence[SessionAddress]],
        busy_sessions: Callable[[], Iterable[SessionAddress]],
        clock: Callable[[], float] = time.time,
        sweep_interval_seconds: float = SCRATCH_SWEEP_INTERVAL_SECONDS,
    ) -> None:
        if sweep_interval_seconds <= 0:
            raise ValueError("Scratch sweep interval must be positive")
        self._layout = DataDirectoryLayout(Path(data_dir).absolute())
        self.root = self._layout.scratch_temporary
        self.state_root = self._layout.scratch_state_temporary
        self._identity = identity
        self._ancestors = ancestors
        self._busy_sessions = busy_sessions
        self._clock = clock
        self._sweep_interval_seconds = sweep_interval_seconds
        self._locks: WeakValueDictionary[str, RLock] = WeakValueDictionary()
        self._locks_guard = Lock()
        self._sweep_lock = Lock()
        self._state_root_lock = Lock()
        self._names_lock = RLock()
        self._claims: WeakValueDictionary[str, RLock] = WeakValueDictionary()
        self._maintenance = BoundedWorkerPool(
            name="scratch_maintenance", max_workers=1, daemon=True
        )
        self._area_names: dict[str, str] = {}
        self._area_roots: dict[str, str] = {}
        self._legacy = LegacyScratchOwners(self.state_root, _recorded_owner)
        self._root_workers = OwnerWorkerPools[str](name="scratch-areas", max_workers=1)
        self._lookup_workers = OwnerWorkerPools[SessionAddress](
            name="scratch_lookup", max_workers=1
        )
        self._activity_lock = Lock()
        self._activity_epoch = 0
        self._admissions: dict[SessionAddress, int] = {}
        self._active_sweeps = 0
        self._unavailable = LoggedConditions()
        self._stopping = Event()
        self._sweeper_task: asyncio.Task[None] | None = None

    async def folder_for(self, address: SessionAddress) -> ScratchFolder:
        """Ensure this Session's own folder and process temp child, recording activity."""
        try:
            resolved = await self._lookup_workers.for_owner(address).run(
                self._resolve_folder, address
            )
            folder = await self._root_workers.for_owner(resolved[1]).run(
                self._checked_folder_for, address, resolved
            )
        except RunInterruptedError, ScratchUnavailableError:
            raise
        except Exception as error:
            raise self._unavailable_error(address, error) from error
        if self._unavailable.ended(address):
            _LOGGER.info("Scratch folder available again")
        return folder

    def _resolve_folder(self, address: SessionAddress) -> tuple[str, str]:
        try:
            resolved = self._resolve(address)
            if resolved is None:
                raise ValueError("Scratch folder requires a live Session")
            return resolved
        except RunInterruptedError:
            raise
        except Exception as error:
            raise self._unavailable_error(address, error) from error

    def _checked_folder_for(
        self, address: SessionAddress, resolved: tuple[str, str]
    ) -> ScratchFolder:
        # Classify inside the worker too: after caller cancellation its failure
        # is observed by the pool, whose VBotError path logs only the safe type.
        try:
            return self._folder_for(resolved)
        except RunInterruptedError:
            raise
        except Exception as error:
            raise self._unavailable_error(address, error) from error

    def _unavailable_error(
        self, address: SessionAddress, error: Exception
    ) -> ScratchUnavailableError:
        if self._unavailable.started(address, type(error).__name__):
            _LOGGER.warning("Scratch folder unavailable (error=%s)", type(error).__name__)
        return ScratchUnavailableError("Scratch folder is temporarily unavailable")

    async def roots_for_archive(self, addresses: Iterable[SessionAddress]) -> tuple[str, ...]:
        """Capture live tree roots before archive commits, without touching files.

        Pass the returned immutable generation ids to ``remove_areas`` only after
        the archive succeeded, when live Session lookup is no longer possible.
        """
        matches = await asyncio.gather(
            *(
                self._lookup_workers.for_owner(address).run(self._resolve, address)
                for address in set(addresses)
            )
        )
        return tuple(sorted({match[0] for match in matches if match and match[0] == match[1]}))

    async def remove_areas(self, root_ids: Iterable[str]) -> None:
        """Retire captured roots immediately; failed removals retry at the next sweep."""
        roots = tuple(dict.fromkeys(root_ids))
        for root_id in roots:
            _validate_id(root_id)
        await asyncio.gather(
            *(self._root_workers.for_owner(root).run(self._remove_areas, (root,)) for root in roots)
        )

    async def remove_area_of(self, addresses: Iterable[SessionAddress]) -> None:
        """Remove only the areas of live tree roots among ``addresses``."""
        await self.remove_areas(await self.roots_for_archive(addresses))

    async def sweep(self) -> int:
        """Remove expired areas and crash leftovers; return the number removed."""
        return await self._run_sweep(None)

    async def _run_sweep(self, stopping: Event | None) -> int:
        busy, epoch = self._activity_snapshot()
        try:
            return await self._maintenance.run(self._checked_sweep, busy, stopping, epoch)
        except _ScratchSweepError as error:
            raise error.error from None
        finally:
            self._finish_activity_snapshot()

    def _checked_sweep(
        self, busy: tuple[SessionAddress, ...], stopping: Event | None, activity_epoch: int
    ) -> int:
        try:
            return self._sweep(busy, stopping, activity_epoch)
        except RunInterruptedError:
            raise
        except Exception as error:
            raise _ScratchSweepError(error) from error

    def record_run_start(self, address: SessionAddress) -> None:
        """Protect the admitted Session's tree from an older sweep snapshot.

        Runtime calls this synchronously from the Run manager's start callback.
        The counter lock never covers filesystem work or Session lookups.
        """
        with self._activity_lock:
            self._activity_epoch += 1
            if self._active_sweeps:
                self._admissions[address] = self._activity_epoch

    def _activity_snapshot(self) -> tuple[tuple[SessionAddress, ...], int]:
        # Called on the Event Loop without yielding, so admission cannot occur
        # between the busy snapshot and its epoch.
        busy = tuple(self._busy_sessions())
        with self._activity_lock:
            self._active_sweeps += 1
            return busy, self._activity_epoch

    def _finish_activity_snapshot(self) -> None:
        with self._activity_lock:
            self._active_sweeps -= 1
            if not self._active_sweeps:
                self._admissions.clear()

    def _admitted_since(self, root_id: str, epoch: int) -> bool:
        # One finite snapshot, never a retry loop waiting for a quiet server.
        # The snapshot after rename is retirement's decision boundary: later
        # starts wait for the area lock and receive a fresh folder if needed.
        with self._activity_lock:
            addresses = tuple(
                address for address, revision in self._admissions.items() if revision > epoch
            )
        for address in addresses:
            resolved = self._resolve(address)
            if resolved is not None and resolved[1] == root_id:
                return True
        return False

    def start(self) -> None:
        """Schedule an immediate sweep and then hourly sweeps."""
        if self._sweeper_task is not None and not self._sweeper_task.done():
            return
        self._stopping.clear()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            busy, epoch = self._activity_snapshot()
            try:
                self._sweep(busy, None, epoch)
            finally:
                self._finish_activity_snapshot()
            return
        self._sweeper_task = loop.create_task(self._sweep_loop(), name="scratch-areas-sweep")

    def stop(self) -> None:
        """Request cleanup to stop; ``aclose`` also waits for any worker to finish."""
        self._stopping.set()
        if self._sweeper_task is not None:
            self._sweeper_task.cancel()

    async def aclose(self) -> None:
        """Stop and settle periodic cleanup, including an already-started worker."""
        self.stop()
        if self._sweeper_task is not None:
            await asyncio.gather(self._sweeper_task, return_exceptions=True)
            self._sweeper_task = None

    def _resolve(self, address: SessionAddress) -> tuple[str, str] | None:
        own_id = self._identity(address)
        if own_id is None:
            return None
        _validate_id(own_id)
        root_id = own_id
        for ancestor in self._ancestors(address):
            ancestor_id = self._identity(ancestor)
            if ancestor_id is None:
                break
            _validate_id(ancestor_id)
            root_id = ancestor_id
        return own_id, root_id

    def _area_lock(self, root_id: str) -> RLock:
        with self._locks_guard:
            return self._locks.setdefault(root_id, RLock())

    def _root_directories(self) -> tuple[Path, ...]:
        return (self._layout.artifacts, self._layout.temporary, self.root)

    def _ensure_root(self) -> None:
        # The configured data root may itself be a user-selected link. Everything
        # below that trusted root must remain a real directory, never an Agent's link.
        self._layout.root.mkdir(parents=True, exist_ok=True)
        for directory in self._root_directories():
            _ensure_directory(directory)

    def _state_directory(self, root_id: str) -> Path:
        self._ensure_state_root()
        directory = self.state_root / root_id
        _repair_directory(directory, within=self.state_root)
        return directory

    def _ensure_state_root(self) -> None:
        # Every root shares this directory. Serialize the complete inspect /
        # discard / recreate repair so a delayed caller cannot discard another
        # root's freshly written bookkeeping or pending archive retirement.
        status = stat_or_none(self.state_root, follow_symlinks=False)
        if status is not None and not is_link_status(status) and stat.S_ISDIR(status.st_mode):
            return
        with self._state_root_lock:
            _repair_directory(self.state_root, within=self._layout.temporary)

    def _has_root(self) -> bool:
        for directory in self._root_directories():
            status = stat_or_none(directory, follow_symlinks=False)
            if status is None:
                return False
            _require_directory(directory, status)
        return True

    def _pointer(self, root_id: str) -> Path:
        return self.state_root / f".area-{root_id}"

    def _remember(self, root_id: str, name: str) -> None:
        # The pointer speeds up future lookups. The area's own record remains
        # authoritative even when the optional reverse pointer cannot be saved.
        with contextlib.suppress(OSError):
            _save_state_text(self._pointer(root_id), name, within=self.state_root)
        with self._names_lock:
            self._area_names[root_id] = name
            self._area_roots[name] = root_id

    def _area_name(self, root_id: str, *, create: bool = False) -> str | None:
        with self._names_lock:
            name = self._area_names.get(root_id)
        if name is not None:
            _save_state_text(
                self._state_directory(name) / ".owner", root_id, within=self.state_root
            )
            self._remember(root_id, name)
            return name
        self._ensure_state_root()
        indexed = None
        with contextlib.suppress(OSError):
            indexed = _read_state_text(self._pointer(root_id))
        if (
            indexed is not None
            and indexed.startswith("sc_")
            and is_safe_id(indexed)
            and self._legacy.read(indexed, indexed=True) == root_id
        ):
            self._remember(root_id, indexed)
            return indexed
        # A root already owns its generation's area lock throughout lookup and creation.
        legacy_paths = (
            self.root / root_id,
            self.state_root / root_id,
            self.root / f"{_RETIRE_PREFIX}{root_id}",
        )
        if any(stat_or_none(path, follow_symlinks=False) is not None for path in legacy_paths):
            return root_id
        # Only older short-name trees need discovery. Validate the matching
        # record again because archive or sweep may have retired the snapshot.
        matches = [
            candidate
            for candidate in self._legacy.matching(root_id)
            if self._legacy.read(candidate) == root_id
        ]
        if len(matches) > 1:
            raise OSError(errno.EINVAL, "Scratch ownership is ambiguous")
        if matches:
            self._remember(root_id, matches[0])
            return matches[0]
        if not create:
            return None

        def claim(candidate: str) -> bool:
            # A sweep may list the directory as soon as mkdir succeeds. Wait on
            # this particular name until its ownership is published or rolled back.
            with self._claim_lock(candidate):
                if stat_or_none(self.state_root / candidate, follow_symlinks=False) is not None:
                    return False
                try:
                    (self.root / candidate).mkdir()
                except FileExistsError:
                    return False
                _save_state_text(
                    self._state_directory(candidate) / ".owner", root_id, within=self.state_root
                )
                self._remember(root_id, candidate)
                return True

        return new_id("sc", claim=claim)

    def _claim_lock(self, name: str) -> RLock:
        with self._locks_guard:
            return self._claims.setdefault(name, RLock())

    def _root_for_area(self, name: str) -> str:
        with self._claim_lock(name):
            with self._names_lock:
                cached = self._area_roots.get(name)
            if cached is not None:
                return cached
            if name.startswith("sc_"):
                return self._legacy.read(name) or name
            return name

    def _forget_area(self, name: str, root_id: str) -> None:
        with self._names_lock:
            self._area_roots.pop(name, None)
            if self._area_names.get(root_id) == name:
                self._area_names.pop(root_id)
        pointer = self._pointer(root_id)
        with contextlib.suppress(OSError):
            if _read_state_text(pointer) == name:
                _remove_disposable(pointer, within=self.state_root)

    def _participant_name(self, area: Path, root_id: str, own_id: str) -> str:
        if area.name == root_id:
            return own_id
        if own_id == root_id:
            return "main"
        marker = self._state_directory(area.name) / ".participants"
        text = _read_state_text(marker)
        try:
            participants = json.loads(text) if text is not None else {}
        except ValueError:
            participants = {}
        if not (
            isinstance(participants, dict)
            and all(
                is_safe_id(key) and isinstance(value, str) and _SUB_FOLDER.fullmatch(value)
                for key, value in participants.items()
            )
            and len(set(participants.values())) == len(participants)
        ):
            participants = {}
        if own_id in participants:
            return str(participants[own_id])
        # A missing/damaged mapping must never assign another participant's
        # surviving directory. Reserve the actual folder before publishing it.
        used = set(participants.values())
        index = 1
        while True:
            name = f"sub{index}"
            index += 1
            if name in used:
                continue
            try:
                (area / name).mkdir()
            except FileExistsError:
                continue
            break
        participants[own_id] = name
        _save_state_text(marker, json.dumps(participants, sort_keys=True), within=self.state_root)
        return name

    def _folder_for(self, resolved: tuple[str, str]) -> ScratchFolder:
        own_id, root_id = resolved
        trash = None
        with self._area_lock(root_id):
            self._ensure_root()
            area_name = self._area_name(root_id, create=True)
            assert area_name is not None
            area = self.root / area_name
            # A restored Session must never adopt files whose archive removal
            # Windows delayed because a process still had one of them open.
            if self._pending_retirement(area):
                trash = self._retire_archived(area)
                area_name = self._area_name(root_id, create=True)
                assert area_name is not None
                area = self.root / area_name
            _repair_directory(area, within=self.root)
            own = area / self._participant_name(area, root_id, own_id)
            recreated = _repair_directory(own, within=self.root)
            tmp = own / "tmp"
            tmp_recreated = _repair_directory(tmp, within=self.root)
            incarnation, new_incarnation = self._incarnation_for(
                area.name, own.name, own, tmp, force_new=recreated or tmp_recreated
            )
            # A normal short-name lookup already checked the owner under this root's
            # lock. A sweep entering through _touch must check the owner itself.
            self._touch_activity(self._state_directory(area.name))
            folder = ScratchFolder(own, area, tmp, recreated or new_incarnation, incarnation)
        if trash is not None:
            try:
                self._discard(trash)
            except OSError as error:
                _warn(root_id, error)
        return folder

    def _touch(self, area: Path) -> None:
        directory = self._state_directory(area.name)
        with self._names_lock:
            root_id = self._area_roots.get(area.name)
        if root_id is not None:
            _save_state_text(directory / ".owner", root_id, within=self.state_root)
        self._touch_activity(directory)

    def _touch_activity(self, directory: Path) -> None:
        marker = directory / ".activity"
        _repair_regular_file(marker, within=self.state_root)
        now = self._clock()
        if os.utime in os.supports_follow_symlinks:
            os.utime(marker, (now, now), follow_symlinks=False)
        else:
            # Windows has neither descriptor nor no-follow utime support. The
            # marker was just verified as a regular file under this area's lock.
            os.utime(marker, (now, now))

    def _incarnation_for(
        self, root_id: str, own_id: str, own: Path, tmp: Path, *, force_new: bool
    ) -> tuple[str, bool]:
        marker = self._state_directory(root_id) / f"{own_id}.incarnation"
        identity = f"{_directory_identity(own)} {_directory_identity(tmp)}"
        status = stat_or_none(marker, follow_symlinks=False)
        if (
            not force_new
            and status is not None
            and not is_link_status(status)
            and stat.S_ISREG(status.st_mode)
            and status.st_size < 1024
        ):
            try:
                token, recorded_identity = marker.read_text(encoding="ascii").splitlines()
            except UnicodeError, ValueError:
                pass
            else:
                if _INCARNATION.fullmatch(token) and recorded_identity == identity:
                    return token, False
        token = uuid.uuid4().hex
        _replace_state_file(marker, f"{token}\n{identity}\n", within=self.state_root)
        return token, True

    def _last_activity(self, area: Path) -> float:
        marker = self._state_directory(area.name) / ".activity"
        status = stat_or_none(marker, follow_symlinks=False)
        if (
            status is None
            or is_link_status(status)
            or not stat.S_ISREG(status.st_mode)
            or status.st_mtime > self._clock()
        ):
            # Existing Scratch areas may predate external bookkeeping. Never
            # infer old activity from their directory time or Agent-owned files:
            # adopt missing/damaged state with one full retention grace interval.
            self._touch(area)
            return self._clock()
        return status.st_mtime

    def _retire(self, area: Path, *, activity_epoch: int | None = None) -> Path | None:
        root_id = self._root_for_area(area.name)
        if activity_epoch is not None and self._admitted_since(root_id, activity_epoch):
            self._touch(area)
            return None
        if stat_or_none(area, follow_symlinks=False) is None:
            return None
        trash = self.root / f".trash-{uuid.uuid4().hex}"
        area.rename(trash)
        if activity_epoch is not None:
            try:
                admitted = self._admitted_since(root_id, activity_epoch)
            except BaseException:
                trash.rename(area)
                raise
            if admitted:
                # The caller still holds this area's lock: folder_for cannot
                # create a replacement before the original is back in place.
                # Admission never waits for either rename on the Event Loop.
                trash.rename(area)
                self._touch(area)
                return None
        _remove_disposable(self.state_root / area.name, within=self.state_root)
        self._forget_area(area.name, root_id)
        return trash

    def _discard(self, path: Path) -> None:
        # Shared tree removal handles symbolic links, junctions and read-only
        # files, and verifies the resolved target stays inside this Scratch root.
        remove_tree(path, within=self.root)

    def _pending_retirement(self, area: Path) -> bool:
        marker = self._state_directory(area.name) / ".retire"
        # Preserve cleanup intent written by the earlier layout, without ever
        # treating Agent-owned markers inside an announced area as system state.
        legacy = self.root / f"{_RETIRE_PREFIX}{area.name}"
        if stat_or_none(legacy, follow_symlinks=False) is not None:
            _repair_regular_file(marker, within=self.state_root)
            _remove_disposable(legacy, within=self.root)
        status = stat_or_none(marker, follow_symlinks=False)
        if status is None:
            return False
        # Presence is the retirement intent even if the disposable marker was
        # replaced with a directory or link. Repair the entry, never its target.
        _repair_regular_file(marker, within=self.state_root)
        return True

    def _retire_archived(self, area: Path) -> Path | None:
        # This marker survives a failed rename as well as a process restart. It
        # is outside the area because an open descendant can block its rename.
        # Clear it before allowing any replacement area to be created.
        root_id = self._root_for_area(area.name)
        marker = self._state_directory(area.name) / ".retire"
        _repair_regular_file(marker, within=self.state_root)
        trash = self._retire(area)
        _remove_disposable(self.state_root / area.name, within=self.state_root)
        self._forget_area(area.name, root_id)
        return trash

    def _remove_areas(self, roots: tuple[str, ...]) -> None:
        for root_id in roots:
            try:
                with self._area_lock(root_id):
                    if not self._has_root():
                        continue
                    area_name = self._area_name(root_id)
                    if area_name is None:
                        continue
                    trash = self._retire_archived(self.root / area_name)
                if trash is not None:
                    self._discard(trash)
                    _LOGGER.debug("Scratch area removed (root=%s reason=archive)", root_id)
            except OSError as error:
                _warn(root_id, error)

    def _sweep(
        self, busy: tuple[SessionAddress, ...], stopping: Event | None, activity_epoch: int
    ) -> int:
        with self._sweep_lock:
            return self._sweep_locked(busy, stopping, activity_epoch)

    def _sweep_locked(
        self, busy: tuple[SessionAddress, ...], stopping: Event | None, activity_epoch: int
    ) -> int:
        # Resolve the entire snapshot before any deletion. A Session-store failure
        # must never turn an unknown busy tree into an apparently inactive one.
        busy_roots: set[str] = set()
        for address in busy:
            resolved = self._resolve(address)
            if resolved is not None:
                busy_roots.add(resolved[1])
        try:
            if not self._has_root():
                return 0
            with os.scandir(self.root) as listing:
                names = [entry.name for entry in listing]
            self._ensure_state_root()
            with os.scandir(self.state_root) as listing:
                state_names = [entry.name for entry in listing if is_safe_id(entry.name)]
            self._legacy.prefetch(state_names)
            names.extend(state_names)
        except OSError as error:
            _warn(None, error)
            return 0
        removed = 0
        visited: set[str] = set()
        deferred: list[str] = []
        cutoff = self._clock() - SCRATCH_RETENTION.total_seconds()
        for index, name in enumerate(chain(names, deferred)):
            if stopping is not None and stopping.is_set():
                break
            retry = index >= len(names)
            try:
                candidate = self.root / name
                if _TRASH.fullmatch(name):
                    self._discard(candidate)
                    removed += 1
                    continue
                area_name = name.removeprefix(_RETIRE_PREFIX)
                if not is_safe_id(area_name) or (not retry and area_name in visited):
                    continue
                visited.add(area_name)
                candidate = self.root / area_name
                try:
                    root_id = self._root_for_area(area_name)
                except BlockingIOError as error:
                    # Let the cold inventory progress while other areas are swept.
                    # Retry only the lookup, never a partially completed removal.
                    if retry or error.errno != errno.EAGAIN:
                        raise
                    deferred.append(name)
                    continue
                with self._area_lock(root_id):
                    if self._pending_retirement(candidate):
                        trash = self._retire_archived(candidate)
                    else:
                        status = stat_or_none(candidate, follow_symlinks=False)
                        if status is None:
                            _remove_disposable(self.state_root / area_name, within=self.state_root)
                            self._forget_area(area_name, root_id)
                            continue
                        if root_id in busy_roots:
                            _require_directory(candidate, status)
                            self._touch(candidate)
                            continue
                        if self._last_activity(candidate) >= cutoff:
                            continue
                        trash = self._retire(candidate, activity_epoch=activity_epoch)
                if trash is not None:
                    self._discard(trash)
                    removed += 1
                    _LOGGER.debug("Scratch area removed (root=%s reason=cleanup)", root_id)
            except OSError as error:
                root_id = name.removeprefix(_RETIRE_PREFIX)
                _warn(root_id if is_safe_id(root_id) else None, error)
        if removed:
            _LOGGER.info("Scratch areas removed (count=%d)", removed)
        return removed

    async def _sweep_loop(self) -> None:
        try:
            while not self._stopping.is_set():
                try:
                    await self._run_sweep(self._stopping)
                except OSError as error:
                    _warn(None, error)
                except VBotError as error:
                    _LOGGER.warning("Scratch sweep failed (error=%s)", type(error).__name__)
                except Exception as error:
                    # Keep periodic cleanup alive after a transient lookup failure.
                    # Its exception text/traceback can expose filenames inside areas.
                    _LOGGER.error("Scratch sweep failed (error=%s)", type(error).__name__)
                await asyncio.sleep(self._sweep_interval_seconds)
        except asyncio.CancelledError:
            return


def _validate_id(identifier: str) -> None:
    if not is_safe_id(identifier):
        raise ValueError("Scratch Session identity must be a safe filesystem basename")


def _require_directory(path: Path, status: os.stat_result) -> None:
    if is_link_status(status) or not stat.S_ISDIR(status.st_mode):
        raise OSError(errno.ENOTDIR, "Scratch path is not a real directory", str(path))


def _ensure_directory(path: Path) -> bool:
    status = stat_or_none(path, follow_symlinks=False)
    created = status is None
    if created:
        try:
            path.mkdir()
        except FileExistsError:
            created = False
        status = path.lstat()
    assert status is not None
    _require_directory(path, status)
    return created


def _remove_disposable(path: Path, *, within: Path) -> None:
    try:
        remove_tree(path, within=within)
    except PermissionError:
        # Windows junctions are directory links: unlink refuses them, but rmdir
        # removes the link itself. Recheck after the shared containment check and
        # never apply this fallback to an ordinary directory or a followed target.
        status = stat_or_none(path, follow_symlinks=False)
        if status is None or not is_link_status(status) or not stat.S_ISDIR(status.st_mode):
            raise
        path.rmdir()


def _repair_directory(path: Path, *, within: Path) -> bool:
    status = stat_or_none(path, follow_symlinks=False)
    if status is not None:
        if not is_link_status(status) and stat.S_ISDIR(status.st_mode):
            return False
        _remove_disposable(path, within=within)
    return _ensure_directory(path)


def _repair_regular_file(path: Path, *, within: Path) -> None:
    status = stat_or_none(path, follow_symlinks=False)
    if status is not None and not is_link_status(status) and stat.S_ISREG(status.st_mode):
        return
    _replace_state_file(path, "", within=within)


def _replace_state_file(path: Path, text: str, *, within: Path) -> None:
    _remove_disposable(path, within=within)
    with path.open("x", encoding="ascii", newline="\n") as stream:
        stream.write(text)


def _recorded_owner(directory: Path) -> str | None:
    status = stat_or_none(directory, follow_symlinks=False)
    if status is None or is_link_status(status) or not stat.S_ISDIR(status.st_mode):
        return None
    owner = _read_state_text(directory / ".owner")
    return owner if is_safe_id(owner) else None


def _read_state_text(path: Path) -> str | None:
    status = stat_or_none(path, follow_symlinks=False)
    if (
        status is None
        or is_link_status(status)
        or not stat.S_ISREG(status.st_mode)
        or status.st_size > 1024 * 1024
    ):
        return None
    try:
        return path.read_text(encoding="ascii")
    except UnicodeError:
        return None


def _save_state_text(path: Path, text: str, *, within: Path) -> None:
    if _read_state_text(path) == text:
        return
    status = stat_or_none(path, follow_symlinks=False)
    if status is not None and (is_link_status(status) or not stat.S_ISREG(status.st_mode)):
        _remove_disposable(path, within=within)
    atomic_write_text(path, text, encoding="ascii")


def _directory_identity(path: Path) -> str:
    status = path.lstat()
    _require_directory(path, status)
    # Birth time prevents file-id reuse where available. Neither ordinary file
    # writes nor directory-entry edits change these values, unlike ctime/mtime.
    device, inode, birthtime = directory_identity(path, status)
    return f"{device}:{inode}:{birthtime if birthtime is not None else 0}"


def _warn(root_id: str | None, error: OSError) -> None:
    # Exception text can contain an Agent-created filename; log only safe facts.
    _LOGGER.warning(
        "Scratch cleanup failed (root=%s error=%s errno=%s)",
        root_id or "unknown",
        type(error).__name__,
        error.errno,
    )


__all__ = [
    "SCRATCH_RETENTION",
    "SCRATCH_SWEEP_INTERVAL_SECONDS",
    "ScratchAreas",
    "ScratchFolder",
    "ScratchUnavailableError",
]

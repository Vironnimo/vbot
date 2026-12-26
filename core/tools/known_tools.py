"""The Tools this instance has already offered the user, and the new ones it has not.

An Agent whose Tool policy covers all Tools has every Tool, a new one too. When a
Tool appears that the user never saw - a built-in Tool of an update, an installed
or enabled Extension, an added MCP connection - it waits as a new Tool until the
user decides which Agents keep it (tools/access-policy.md -> New Tools). The first
process that runs with this file absent records every Tool it sees as known, and
for a Tool that needed an explicit grant before All mode covered every Tool it
asks the caller to preserve the earlier access (``migrate``).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import RLock
from typing import Any

from core.config_validation import (
    JsonConfigValidationError,
    JsonDiagnostic,
    JsonValidationReport,
    add_error,
    error_diagnostic,
    load_validated_json_file,
    validate_json_file,
)
from core.json_documents import (
    JsonDocumentFormat,
    json_document,
    validate_format_version,
    warn_unknown_fields,
    write_json_document,
)
from core.tools.availability import (
    TOOL_ACCESS_MODE_ALL,
    TOOL_ACCESS_MODE_NONE,
    TOOL_ACCESS_MODE_SELECTED,
    TOOL_ACTIVATION_CONFIGURABLE,
    TOOL_CONSTRAINT_LIVE_CALL,
    ToolAccess,
)
from core.utils.logging import get_logger
from core.utils.workers import OrderedWorker

_LOGGER = get_logger("tools.known")
_SHAPE = json_document({"known", "pending", "completed_migrations"})


def _validate(data: Any) -> list[JsonDiagnostic]:
    if not isinstance(data, dict):
        return [error_diagnostic("$", "Expected a JSON object")]
    diagnostics: list[JsonDiagnostic] = []
    if not validate_format_version(diagnostics, data, 1):
        return diagnostics
    warn_unknown_fields(diagnostics, "$", data, _SHAPE)
    for field, subject in (
        ("known", "Tool names"),
        ("pending", "Tool names"),
        ("completed_migrations", "migration names"),
    ):
        value = data.get(field, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            add_error(diagnostics, f"$.{field}", f"Expected a list of {subject}")
    return diagnostics


_FORMAT = JsonDocumentFormat("Known Tools", 1, _SHAPE, _validate)


def validate_known_tools_file(path: Path) -> JsonValidationReport:
    return validate_json_file(path, _validate, missing_ok=True)


def offered_tool(tool: Any) -> bool:
    """Return whether the user chooses this Tool per Agent, so a new one is offered."""
    return (
        not getattr(tool, "internal", False)
        and getattr(tool, "catalog_visible", True)
        and not getattr(tool, "session_scoped", False)
        and not getattr(tool, "deferred", False)
        and getattr(tool, "activation", TOOL_ACTIVATION_CONFIGURABLE)
        == TOOL_ACTIVATION_CONFIGURABLE
        and TOOL_CONSTRAINT_LIVE_CALL not in tuple(getattr(tool, "constraints", ()))
    )


def tool_access_has(access: ToolAccess, name: str) -> bool:
    """Return whether the policy itself gives the Tool ``name``."""
    if access.mode == TOOL_ACCESS_MODE_NONE or name in access.denied:
        return False
    return access.mode == TOOL_ACCESS_MODE_ALL or name in access.allowed


def with_tool_choice(access: ToolAccess, name: str, enabled: bool) -> ToolAccess:
    """Return the policy with the Tool ``name`` on or off, changing nothing else.

    In All mode, off is a denial; in a selection, on adds the name. A policy
    without Tools that gets one becomes a selection of it.
    """
    if tool_access_has(access, name) == enabled:
        return access
    denied = tuple(item for item in access.denied if item != name)
    if access.mode == TOOL_ACCESS_MODE_ALL:
        return replace(access, denied=denied if enabled else (*access.denied, name))
    if not enabled:
        return replace(access, allowed=tuple(item for item in access.allowed if item != name))
    allowed = access.allowed if access.mode == TOOL_ACCESS_MODE_SELECTED else ()
    return replace(access, mode=TOOL_ACCESS_MODE_SELECTED, allowed=(*allowed, name), denied=denied)


def preserve_earlier_access(access: ToolAccess, names: Sequence[str]) -> ToolAccess:
    """Deny an All-mode policy the Tools among ``names`` it had not granted.

    Before All mode covered every Tool, such a policy got them only with an
    explicit grant; this keeps that access unchanged.
    """
    if access.mode != TOOL_ACCESS_MODE_ALL:
        return access
    missing = [name for name in names if name not in access.granted and name not in access.denied]
    if not missing:
        return access
    return replace(access, denied=(*access.denied, *missing))


class KnownTools:
    """Persist the offered Tools and collect the new ones of one data directory."""

    def __init__(
        self,
        data_dir: Path,
        *,
        migrate: Callable[[Sequence[str]], None],
        changed: Callable[[], None] | None = None,
    ) -> None:
        self.path = data_dir / "known_tools.json"
        self._lock = RLock()
        self._migrate = migrate
        self._changed = changed
        self._writer = OrderedWorker(name="known-tools")
        self._write_queued = False
        self._dirty = False
        self._damaged = False
        try:
            data = load_validated_json_file(self.path, _validate, missing_ok=True)
        except (JsonConfigValidationError, OSError) as error:
            _LOGGER.warning("The known Tools could not be read; no Tool is offered: %s", error)
            self._damaged = True
            data = None
        self._baseline = data is None
        self._known: set[str] = set((data or {}).get("known", []))
        self._pending: list[str] = list(dict.fromkeys((data or {}).get("pending", [])))
        # A withdrawal ends this particular offer even if the name returns during a save.
        self._visible = {name: object() for name in self._pending}
        self._completed_migrations: set[str] = set((data or {}).get("completed_migrations", []))

    def set_changed(self, changed: Callable[[], None] | None) -> None:
        """Install the callback told when the new Tools change."""
        self._changed = changed

    def migrate_once(self, name: str, migrate: Callable[[], None]) -> None:
        """Apply an idempotent policy migration during startup before observing Tools."""
        self._writer.call(partial(self._run_migration, name, migrate))

    def _run_migration(self, name: str, migrate: Callable[[], None]) -> None:
        with self._lock:
            if name in self._completed_migrations:
                return
        migrate()
        if self._damaged:
            return
        with self._lock:
            self._completed_migrations.add(name)
            self._dirty = True
        # On the first run, save the marker with the initial Tool observation.
        # A file containing only the marker would end baselining after a crash.
        if not self._baseline:
            self._save_observation()

    def observe(self, tools: Iterable[Any]) -> None:
        """Record the Tools now registered; new ones wait for the user's decision."""
        if self._damaged:
            return
        offered = [tool for tool in tools if offered_tool(tool)]
        with self._lock:
            unseen = [
                tool
                for tool in offered
                if tool.name not in self._known and tool.name not in self._pending
            ]
            if self._baseline:
                legacy = [tool.name for tool in unseen if getattr(tool, "legacy_opt_in", False)]
                if legacy:
                    self._migrate(legacy)
                self._known.update(tool.name for tool in unseen)
            else:
                self._pending.extend(tool.name for tool in unseen)
            if unseen:
                self._dirty = True
                if not self._write_queued:
                    # At most one running observation and one queued successor.
                    self._writer.hand_off(self._save_observation, limit=2)
                    self._write_queued = True
            visible = set(self._pending).intersection(tool.name for tool in offered)
            changed = visible != self._visible.keys()
            if changed:
                self._visible = {name: self._visible.get(name) or object() for name in visible}
        if unseen and not self._baseline:
            _LOGGER.info("New Tools offered (tools=%s)", ",".join(tool.name for tool in unseen))
        if changed and self._changed is not None:
            self._changed()

    def pending(self, registered: Iterable[str]) -> tuple[str, ...]:
        """Return the new Tools that are still registered, in the order they came."""
        present = set(registered)
        with self._lock:
            return tuple(name for name in self._pending if name in present)

    def apply_selection(
        self,
        names: Sequence[str],
        apply: Callable[[Callable[[], tuple[str, ...]]], None] | None = None,
    ) -> bool:
        """Keep a decision valid only for continuously visible offers.

        The caller publishes its combined changes after all Agent writes. The
        store lock protects snapshots only, never the caller's file operations.
        """
        with self._lock:
            selected = {name: self._visible[name] for name in names if name in self._visible}

        def current() -> tuple[str, ...]:
            with self._lock:
                return tuple(
                    name for name, offer in selected.items() if self._visible.get(name) is offer
                )

        if apply is not None:
            apply(current)
        return self._writer.call(partial(self._persist, current))

    def acknowledge(self, names: Sequence[str]) -> bool:
        """Mark the Tools ``names`` as offered; return whether that changed anything."""
        changed = self.apply_selection(names)
        if changed and self._changed is not None:
            self._changed()
        return changed

    def flush(self) -> None:
        """Settle registration writes before releasing the data directory."""
        self._writer.call(self._persist)

    async def aflush(self) -> None:
        await self._writer.call_async(self._persist)

    def _save_observation(self) -> None:
        # All observations during one write share the next queued write.
        with self._lock:
            self._write_queued = False
        try:
            self._persist()
        except (JsonConfigValidationError, OSError) as error:
            _LOGGER.warning("The known Tools could not be saved: %s", error)

    def _persist(self, acknowledge: Callable[[], tuple[str, ...]] | None = None) -> bool:
        # Only the ordered worker writes. Registry callbacks can still record a
        # Tool while the snapshot is being written, including during an acknowledgement.
        with self._lock:
            done = set(acknowledge()) if acknowledge is not None else set()
            if not self._dirty and not done:
                return False
            known = sorted(self._known | done)
            pending = [name for name in self._pending if name not in done]
            completed_migrations = sorted(self._completed_migrations)
            self._dirty = False
        try:
            body = {"known": known, "pending": pending}
            if completed_migrations:
                body["completed_migrations"] = completed_migrations
            write_json_document(self.path, body, _FORMAT)
        except Exception:
            with self._lock:
                self._dirty = True
            raise
        if done:
            with self._lock:
                self._known.update(done)
                for name in done:
                    self._visible.pop(name, None)
                self._pending = [name for name in self._pending if name not in done]
        return bool(done)

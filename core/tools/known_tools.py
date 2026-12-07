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
from pathlib import Path
from threading import RLock
from typing import Any

from core.config_validation import (
    JsonConfigValidationError,
    JsonDiagnostic,
    add_error,
    error_diagnostic,
    load_validated_json_file,
)
from core.json_documents import (
    JsonDocumentFormat,
    JsonDocumentWriteError,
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

_LOGGER = get_logger("tools.known")
_SHAPE = json_document({"known", "pending"})


def _validate(data: Any) -> list[JsonDiagnostic]:
    if not isinstance(data, dict):
        return [error_diagnostic("$", "Expected a JSON object")]
    diagnostics: list[JsonDiagnostic] = []
    if not validate_format_version(diagnostics, data, 1):
        return diagnostics
    warn_unknown_fields(diagnostics, "$", data, _SHAPE)
    for field in ("known", "pending"):
        value = data.get(field, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            add_error(diagnostics, f"$.{field}", "Expected a list of Tool names")
    return diagnostics


_FORMAT = JsonDocumentFormat("Known Tools", 1, _SHAPE, _validate)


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
        # The first process without the file records what it sees as known;
        # only then may it preserve earlier access, never after a damaged file.
        self._baseline = not self.path.exists()
        self._migrating = self._baseline
        # A damaged file is left for the user to repair; nothing is saved over it.
        self._damaged = False
        self._known: set[str] = set()
        self._pending: list[str] = []
        if not self._baseline:
            data = self._read()
            self._known = set(data.get("known", []))
            self._pending = list(dict.fromkeys(data.get("pending", [])))

    def set_changed(self, changed: Callable[[], None] | None) -> None:
        """Install the callback told when the new Tools change."""
        self._changed = changed

    def observe(self, tools: Iterable[Any]) -> None:
        """Record the Tools now registered; new ones wait for the user's decision."""
        offered = [tool for tool in tools if offered_tool(tool)]
        with self._lock:
            unseen = [
                tool
                for tool in offered
                if tool.name not in self._known and tool.name not in self._pending
            ]
            if not unseen:
                return
            if self._baseline:
                legacy = [tool.name for tool in unseen if getattr(tool, "legacy_opt_in", False)]
                if legacy and self._migrating:
                    self._migrate(legacy)
                self._known.update(tool.name for tool in unseen)
            else:
                self._pending.extend(tool.name for tool in unseen)
            self._write()
        if not self._baseline:
            _LOGGER.info("New Tools offered (tools=%s)", ",".join(tool.name for tool in unseen))
            if self._changed is not None:
                self._changed()

    def pending(self, registered: Iterable[str]) -> tuple[str, ...]:
        """Return the new Tools that are still registered, in the order they came."""
        present = set(registered)
        with self._lock:
            return tuple(name for name in self._pending if name in present)

    def acknowledge(self, names: Sequence[str]) -> bool:
        """Mark the Tools ``names`` as offered; return whether that changed anything."""
        with self._lock:
            done = set(names) & set(self._pending)
            if not done:
                return False
            self._pending = [name for name in self._pending if name not in done]
            self._known.update(done)
            self._write()
        if self._changed is not None:
            self._changed()
        return True

    def _read(self) -> dict[str, Any]:
        try:
            data: dict[str, Any] = load_validated_json_file(
                self.path, _validate, missing_ok=True, missing_default={}
            )
        except (JsonConfigValidationError, OSError) as error:
            # Unreadable state offers nothing rather than everything.
            _LOGGER.warning("The known Tools could not be read; no Tool is offered: %s", error)
            self._baseline = True
            self._damaged = True
            return {}
        return data

    def _write(self) -> None:
        if self._damaged:
            return
        try:
            write_json_document(
                self.path,
                {"known": sorted(self._known), "pending": list(self._pending)},
                _FORMAT,
            )
        except (JsonConfigValidationError, JsonDocumentWriteError, OSError) as error:
            _LOGGER.warning("The known Tools could not be saved: %s", error)

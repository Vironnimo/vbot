"""What an Agent needs from a saved application operation, without another update check."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from cli.application.packages import version_label
from cli.application.state import ApplicationError, Installation, Operation, contained, read_json
from cli.application.update_checkpoints import snapshot_state
from core.chat.wire_shaping import quote_external_value as quote
from core.utils import changelog

_MAX_CHANGES = 6000
_REVISION = re.compile("[0-9a-f]{40}")


def _manifest(root: Path) -> dict[str, Any]:
    return read_json(contained(root, "release.json"), limit=32 * 1024**2)


def agent_status(
    install: Installation, operation: Operation | None, checked: dict[str, Any] | None
) -> str:
    """Keep the age of an offer distinct from the version on disk."""
    root = install.version()
    try:
        version = version_label(_manifest(root))
    except ApplicationError:
        version = root.name
    lines = [
        f"Installed: {quote(version)} ({install.install_shape}, channel {install.channel})",
        f"Installation: {install.root.as_posix()}",
    ]
    if checked and checked["checked_at"]:
        offer = checked["available"]
        details = "no newer build was offered then"
        if offer:
            details = f"{quote(offer['label'])} was offered"
            if offer["ready"]:
                details += " and is prepared to install"
        lines.append(f"Last successful check at {checked['checked_at']}: {details}.")
    else:
        lines.append("No successful update check is recorded for this build.")
    if checked and checked["error"]:
        lines.append(f"Last check failed: {quote(checked['error'])}")
    if checked and checked["notes"]:
        lines.extend(
            _bounded(
                "Offered release notes",
                _release_lines(checked["notes"]),
                "See `vbot application status --json`.",
            )
        )
    if operation:
        lines.append(
            f"Last operation: {operation.phase}. Saved details: `vbot update status {operation.id}`"
        )
    return "\n".join(lines)


def _subjects(root: Path, base: str, tip: str) -> list[str] | None:
    """The commits reachable from tip but not base, including merged branches."""
    graph = read_json(contained(root, "app/build-history.json"))
    if base not in graph or tip not in graph:
        return None
    for sha, row in graph.items():
        if not (
            _REVISION.fullmatch(sha)
            and isinstance(row, list)
            and len(row) == 2
            and isinstance(row[0], list)
            and all(isinstance(p, str) and _REVISION.fullmatch(p) for p in row[0])
            and isinstance(row[1], str)
        ):
            return None

    def ancestors(start: str, exclude: set[str]) -> set[str]:
        found: set[str] = set()
        todo = [start]
        while todo:
            current = todo.pop()
            if current not in exclude and current not in found:
                found.add(current)
                if current in graph:
                    todo.extend(graph[current][0])
        return found

    before = ancestors(base, set())
    added = ancestors(tip, before)
    # A missing side branch or a divergent base cannot prove an exact range.
    if not added or not added.issubset(graph) or not any(base in graph[sha][0] for sha in added):
        return None
    return [
        f"{sha[:8]} {subject}"
        for sha, (parents, subject) in graph.items()
        if sha in added and len(parents) <= 1
    ]


def _changes(install: Installation, operation: Operation) -> list[str]:
    """Never attribute a whole stable release to an incremental main build."""
    unavailable = "Exact changes between these builds are unavailable."
    if not operation.previous_version or not operation.candidate_version:
        return [unavailable]
    try:
        old = install.version(operation.previous_version)
        new = install.version(operation.candidate_version)
        previous, target = _manifest(old), _manifest(new)
        if previous.get("channel") == target.get("channel") == "release":
            lower, upper = (changelog.version_key(m["version"]) for m in (previous, target))
            if lower < upper:
                notes = [
                    r
                    for r in changelog.bundled(contained(new, "app/changelog"))
                    if lower < changelog.version_key(r["version"]) <= upper
                ]
                if notes and notes[0]["version"] == target["version"]:
                    return _bounded(
                        "Bundled release notes",
                        _release_lines(notes),
                        "Read full notes with `vbot application changelog <version>`.",
                    )
        base, tip = previous["revision"], target["revision"]
        if not _REVISION.fullmatch(base) or not _REVISION.fullmatch(tip):
            return [unavailable]
    except ApplicationError, KeyError, TypeError, ValueError, OSError:
        return [unavailable]
    for root, start, end, label in (
        (new, base, tip, "Included commit subjects"),
        (old, tip, base, "Removed commit subjects"),
    ):
        try:
            subjects = _subjects(root, start, end)
        except ApplicationError, OSError:
            continue
        if subjects:
            compare = f"https://github.com/Vironnimo/vbot/compare/{start}...{end}"
            return _bounded(label, subjects, f"Full comparison: {compare}")
    if not operation.local_package:
        unavailable += f" Compare: https://github.com/Vironnimo/vbot/compare/{base}...{tip}"
    return [unavailable]


def _release_lines(notes: list[changelog.Release]) -> list[str]:
    lines = []
    for release in notes:
        lines.append(f"v{release['version']}")
        lines.extend(line for line in release["markdown"].splitlines() if line.strip())
    return lines


def _bounded(label: str, items: list[str], more: str) -> list[str]:
    lines = [f"{label} (quoted package content):"]
    remaining = _MAX_CHANGES
    for item in items:
        line = quote(item)
        if len(line) > remaining:
            if len(lines) == 1:
                # Even a single oversized paragraph stays quoted and bounded.
                lines.append(quote(item[: (_MAX_CHANGES - 2) // 6]))
            lines.append(f"Changes truncated. {more}")
            break
        lines.append(line)
        remaining -= len(line) + 1
    return lines


def agent_report(install: Installation, operation: Operation) -> str:
    """Describe the saved outcome separately from the active pointer and snapshot."""
    action = "rollback" if operation.rollback else "update"
    changed = (
        operation.phase == "completed"
        and operation.candidate_version is not None
        and operation.previous_version != operation.candidate_version
    )
    restart = " (server restarted)" if changed and operation.server_was_running else ""
    lines = [f"vBot {action}: {operation.phase}{restart}"]
    previous = operation.previous_label or operation.previous_version
    target = operation.target_label or operation.candidate_version or operation.release_version
    if previous:
        lines.append(f"Previous: {quote(previous)}")
    if target and target != previous:
        lines.append(f"Target: {quote(target)}")
    try:
        active = install.version().name
    except ApplicationError:
        active = None
    lines.append(f"Active build: {active or 'unknown'}. Configured channel: {install.channel}.")
    if operation.release_version:
        lines.append(f"Requested release: {quote(operation.release_version)}")
    if operation.local_package and not operation.rollback:
        lines.append("Source: local or prepared package.")
    duration = operation.duration() if operation.terminal else None
    if duration:
        lines.append(f"Duration: {duration}")
    if operation.data_snapshot:
        state = snapshot_state(install, operation)
        label = f" ({state})" if state else ""
        lines.append(f"Pre-operation data snapshot: {operation.data_snapshot}{label}")
        if state == "pending_verification":
            lines.append("The snapshot has its own background verification.")
        elif state == "verification_failed":
            lines.append("Snapshot verification failed. Do not rely on this copy for recovery.")
    if operation.restore_snapshot:
        lines.append(
            f"Requested data restore: {operation.restore_snapshot}. "
            f"Restore started: {operation.data_restore_started}."
        )
    for label, detail in (("message", operation.message), ("error", operation.error)):
        if detail:
            clipped = " (truncated)" if len(detail) > 2000 else ""
            lines.append(f"Updater {label}{clipped}: {quote(detail[:2000])}")
    if operation.phase == "prepared":
        lines.append(f"Activation command: `vbot update activate {operation.id}`")
    lines.append(f"Saved details: `vbot update status {operation.id} --json`")
    if changed:
        lines.extend(_changes(install, operation))
    return "\n".join(lines)

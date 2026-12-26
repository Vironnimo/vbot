"""Local data-directory targeting, maintenance contract and structured CLI results."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import asdict
from typing import Any, Protocol

from cli._pagination import list_result
from cli._server_target import is_loopback_target
from cli.server_management import (
    CommandResult,
    ServerInstance,
)
from core.access.config import is_loopback_host
from core.database import (
    DatabaseError,
)
from core.utils.errors import StorageError

_LOCAL_ONLY_MESSAGE = (
    "This data-store command reads the local data directory. Run it on the "
    "server machine with a loopback target and the matching --data-dir."
)


def _is_local_data_target(instance: ServerInstance) -> bool:
    """Allow explicit loopback hosts and wildcard binds probed on loopback, never DNS aliases."""

    # A wildcard bind (--host) connects on loopback. A wildcard in a
    # server URL names that origin directly and cannot select local data.
    return is_loopback_target(instance) and (
        is_loopback_host(instance.host) or instance.host in {"0.0.0.0", "::", "[::]"}
    )


class _RunOffline(Protocol):
    """Apply one prepared change under exclusive access and restore prior server state."""

    def __call__(
        self,
        instance: ServerInstance,
        change: Callable[[], tuple[str, dict[str, Any]]],
        *,
        action: str,
        subject: str,
        done: str,
    ) -> CommandResult: ...


def data_store_compact(instance: ServerInstance, name: str, confirm: bool) -> CommandResult:
    """Enable ongoing reclamation on the local, stopped Session database."""
    if not _is_local_data_target(instance):
        return CommandResult(
            ok=False,
            message="Run compaction on the server computer with the matching --data-dir.",
            instance=instance,
            refused=True,
        )
    if name != "sessions" or not confirm:
        return CommandResult(
            ok=False,
            message=(
                "To compact the offline Session database, run "
                "vbot data-store compact sessions --yes"
            ),
            instance=instance,
            refused=True,
        )
    from core.sessions import compact_session_database
    from core.sessions._space_reclaim import clear_update_compaction

    try:
        compacted = compact_session_database(instance.data_dir)
    except (OSError, ValueError, DatabaseError, StorageError) as exc:
        return CommandResult(ok=False, message=str(exc), instance=instance)
    clear_update_compaction(instance.data_dir)
    if compacted.compacted:
        message = (
            f"Compacted sessions.db from {compacted.bytes_before:,} to "
            f"{compacted.bytes_after:,} bytes. Ongoing space reclamation is enabled."
        )
    else:
        message = "sessions.db has ongoing space reclamation enabled and no whole pages to reclaim."
    return CommandResult(
        ok=True, message=message, data={"database": name, **asdict(compacted)}, instance=instance
    )


def _json_list(
    instance: ServerInstance, key: str, items: list[Any], context: Mapping[str, Any] | None = None
) -> CommandResult:
    def project(page: list[Any]) -> dict[str, Any]:
        return {**(context or {}), key: page}

    return list_result(
        instance, items, lambda page: _dump(project(page)), project=project, json_text=True
    )


def _json_result(instance: ServerInstance, data: Any) -> CommandResult:
    return CommandResult(ok=True, message=_dump(data), data=data, instance=instance)


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)

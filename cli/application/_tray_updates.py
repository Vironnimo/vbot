"""Tray update observations, deduplicated notices and cached status rows."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from cli.application import operations, preparation
from cli.application.activity import ActivityJournal
from cli.application.availability import Availability
from cli.application.notifications import Notifier
from cli.application.state import ApplicationError, Installation, Operation, load_installation
from core.utils.timestamps import canonical_timestamp, parse_timestamp

_FAILED_UPDATE_PHASES = frozenset({"failed", "rolled_back", "needs_attention"})
#: At most one notice of a newer version per day: the main channel publishes
#: every green commit.
_AVAILABLE_NOTICE_INTERVAL = timedelta(days=1)


class TrayUpdates:
    """Publish readiness without blocking status polls on journal writes or toasts."""

    def __init__(
        self, install: Installation, journal: ActivityJournal, version: Callable[[], str]
    ) -> None:
        self._install = install
        self._journal = journal
        self._version = version
        self._source_label: str | None = None
        self._progress_id: str | None = None
        self._progress_key: tuple[str, str | None] | None = None
        self._progress_announced = ""
        self._progress_history = False
        self._observed = False
        self._last_update = ""
        # The newest update check; written by the controller's availability
        # thread and the check action, read by the once-per-second state poll.
        self._availability: tuple[Availability | None, bool, bool] = (None, False, False)
        # Serialize observers' announcements. The poll reads the published tuple
        # directly, even while one observer is writing the journal or showing a toast.
        self._availability_notice_lock = threading.Lock()

    def invalidate_source(self) -> None:
        self._source_label = None

    def observe_availability(
        self, result: Availability | None, notifier: Notifier | None, *, requested: bool
    ) -> bool:
        newer = result.available if result is not None else None
        pending = newer is not None and preparation.pending(self._install, newer.version_id)
        ready = newer is not None and preparation.ready(self._install, newer.version_id)
        preparing = pending and not ready
        with self._availability_notice_lock:
            self._availability = (result, ready, preparing)
            if newer is None or result is None:
                if requested and notifier is not None:
                    notifier.up_to_date(self._version())
                return False
            if ready:
                self._announce_ready(result, newer.version_id, notifier, requested=requested)
            elif requested and notifier is not None:
                notifier.update_found(result.offered_label, preparing=preparing)
        return preparing

    def _announce_ready(
        self, result: Availability, version_id: str, notifier: Notifier | None, *, requested: bool
    ) -> None:
        ref = f"ready:{version_id}"
        journal = self._journal
        if not requested and (journal.has(ref) or self._announced_recently()):
            return
        journal.record(
            "update_available", f"vBot {result.offered_label} is ready to update", ref=ref
        )
        if notifier is not None:
            notifier.update_ready(result.offered_label, requested=requested)

    def _announced_recently(self) -> bool:
        since = datetime.now(UTC) - _AVAILABLE_NOTICE_INTERVAL
        for entry in self._journal.entries():
            if entry.kind != "update_available" or not entry.ref.startswith("ready:"):
                continue
            try:
                if parse_timestamp(entry.at) > since:
                    return True
            except ValueError:
                continue
        return False

    def current_availability(
        self, active_version_id: str
    ) -> tuple[Availability | None, bool, bool]:
        """The newest check, if it was made for the active version.

        Compare the cached active id without reading another file.
        """

        result, ready, preparing = self._availability
        if result is None or result.active_version_id != active_version_id:
            return None, False, False
        return result, ready, preparing

    def _availability_row(
        self, result: Availability | None, *, ready: bool, preparing: bool
    ) -> str:
        if result is None:
            return "Not checked yet"
        if result.available is not None:
            if ready:
                text = f"vBot {result.offered_label} is ready to update"
            elif preparing:
                text = f"Preparing vBot {result.offered_label}"
            else:
                text = f"vBot {result.offered_label} is published"
        elif result.checked_at:
            text = "This is the newest version"
        else:
            return f"Check failed ({_local_time(result.attempted_at)}): {result.error}"
        text += f" (checked {_local_time(result.checked_at)})"
        if result.error:
            text += "; the last check failed"
        return text

    def observe_update(
        self, operation: Operation | None, notifier: Notifier | None, *, successor_release: bool
    ) -> None:
        """Record update milestones and results in the activity history.

        Entries name their operation, so a tray that restarts after the update,
        or starts after one ran without a tray, records each milestone once.
        """

        first, self._observed = not self._observed, True
        if operation is None:
            return
        journal = self._journal
        if operation.id != self._progress_id:
            self._progress_id, self._progress_key = operation.id, None
            self._progress_announced = ""
            # An update already finished when the tray started is only history.
            self._progress_history = first and operation.terminal
            if not operation.terminal:
                journal.record("update_started", "Update started", ref=f"{operation.id}:started")
        key = (operation.phase, operation.target_label)
        if key == self._progress_key:
            return
        self._progress_key = key
        before, target = operation.previous_label, operation.target_label
        if operation.terminal:
            summary = operations.result_summary(self._install, operation)
            self._last_update = f"{summary} ({_local_time(operation.updated_at)})"
            self._source_label = None
            failed = operation.phase in _FAILED_UPDATE_PHASES
            if failed:
                reason = f"Reason: {operation.error}" if operation.error else ""
                text = " ".join(part for part in (summary, operation.message, reason) if part)
            elif operation.phase == "completed" and target and before and before != target:
                text = f"{summary} ({before} -> {target})"
            else:
                text = summary
            journal.record(
                "update_failed" if failed else "update_finished",
                text,
                level="error" if failed else "info",
                ref=operation.id,
                at=_canonical_or_empty(operation.updated_at),
            )
            successor_will_notify = operation.phase == "completed" and successor_release
            if not self._progress_history and notifier is not None and not successor_will_notify:
                notifier.update_finished(operation, summary)
            return
        if target and target != self._progress_announced:
            self._progress_announced = target
            journal.record(
                "update_target",
                f"Updating vBot: {before} -> {target}"
                if before and before != target
                else f"Target version: {target}",
                ref=f"{operation.id}:target",
            )

    def details(
        self,
        server_url: str,
        checked: Availability | None,
        *,
        ready: bool,
        preparing: bool,
    ) -> tuple[tuple[str, str], ...]:
        rows: list[tuple[str, str]] = []
        if self._install.owns_server:
            rows.append(("Server", server_url))
            rows.append(("Data", str(self._install.server_data_directory or "")))
        else:
            rows.append(("Server", server_url or "No Desktop server selected"))
        rows.append(("Updates from", self._update_source()))
        rows.append(
            ("Newest version", self._availability_row(checked, ready=ready, preparing=preparing))
        )
        if self._last_update:
            rows.append(("Last update", self._last_update))
        rows.append(("Installed in", str(self._install.root)))
        return tuple(rows)

    def _update_source(self) -> str:
        if self._source_label is None:
            # `vbot application channel` rewrites the record while the tray runs.
            try:
                channel = load_installation(self._install.root).channel
            except ApplicationError as error:
                self._source_label = f"Unreadable installation record: {error}"
            else:
                self._source_label = {
                    "release": "Published releases",
                    "main": "Newest main builds",
                }[channel]
        return self._source_label


def _canonical_or_empty(value: str) -> str:
    """The canonical form of a recorded timestamp; empty records the entry as of now."""

    try:
        return canonical_timestamp(value)
    except ValueError:
        return ""


def _local_time(value: str) -> str:
    try:
        moment = datetime.fromisoformat(value).astimezone()
    except ValueError:
        return value
    return moment.strftime("%Y-%m-%d %H:%M")

"""Cron catalog reads, schedule projections, delivery bindings and publication."""

from __future__ import annotations

import asyncio
import dataclasses
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from datetime import datetime, tzinfo
from functools import partial
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any

from core.automation import _cron_events as _events
from core.automation import _cron_schedule as _schedule
from core.automation import _cron_timing as _timing
from core.automation._cron_binding import CronEventBinding
from core.automation._cron_delivery import (
    ChatDelivery,
    CronFailureAlert,
)
from core.automation._cron_email import CronEmails
from core.automation._cron_execution import CronExecution
from core.automation._cron_inbox import CronInbox, InboxCounts
from core.automation._cron_jobs import (
    MAX_CONCURRENT_CRON_RUNS,
    MAX_PROJECTED_OCCURRENCES_PER_JOB,
    OWNED_SCHEDULE_TYPES,
    TERMINAL_CRON_JOB_STATUSES,
    CronDelivery,
    CronDurabilityError,
    CronJob,
    CronJobNotFoundError,
    CronJobValidationError,
    CronStorageError,
    CronWatch,
    EventEdge,
    ParsedSchedule,
    _as_utc,
    _resolve_timezone,
)
from core.automation._cron_notification_model import (
    ALERT_MAX_CHARS,
    AlertKind,
    CronAlert,
    CronNotification,
)
from core.automation._cron_notifications import CronNotifications
from core.automation._cron_projection import CronPreview, CronProjection
from core.automation._cron_scheduler import CronScheduler
from core.automation._cron_watch import WatchChecks
from core.automation._cron_watcher import FIRST_CHECK_WAIT_SECONDS, CronWatcher
from core.automation._cron_webhooks import (
    CronWebhooks,
    WebhookReach,
    WebhookReceipt,
    WebhookStatus,
)
from core.automation.inputs import ProgramTasks
from core.calendar import BoundJob, CalendarProjection, CalendarStorageError
from core.json_documents import has_retained_id
from core.permissions import PermissionCeiling, PermissionRefusal
from core.sessions import (
    AGENT_DEFAULT_PROJECT,
    SessionAddress,
    SessionNotFoundError,
    WorkingProjectChoice,
)
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp, named_timezone
from core.utils.workers import OrderedWorker, settle_before_cancelling

if TYPE_CHECKING:
    from core.calendar import CalendarEvent
    from core.channels import InboundMail
    from core.runs import Run, RunContinuationSource, RunKind
    from core.secrets import SecretStore
    from core.sessions import ChatSessionManager

_ONCE_FIRE_CLAIMS_DIR_NAME = "once-fire-claims"


EventCalendar = _events.EventCalendar


_LOGGER = get_logger("automation.cron")
# Who caused a mutation when the caller does not say (direct in-process callers).
_DEFAULT_ACTOR = "internal"

# Every jobs.json and fire-claim write runs here in submission order. Job fires
# and edits await their writes off the Event Loop; the blocking saves of a
# service that is not started yet still land after everything submitted earlier.
_CRON_WRITER = OrderedWorker(name="cron")


class CronCatalog(ABC):
    """Detached reads and ordered publication of the live Cron catalog.

    CronService provides the disk operations and attaches the scheduler, delivery
    and event services before the first catalog read.
    """

    _scheduler: CronScheduler
    _event_binding: CronEventBinding
    _execution: CronExecution
    _webhooks: CronWebhooks
    _emails: CronEmails
    _watcher: CronWatcher
    _notifications: CronNotifications
    tasks: ProgramTasks

    def __init__(
        self,
        data_root: str | Path,
        tz: str | tzinfo | None,
        calendar: EventCalendar | None,
        sessions: ChatSessionManager | None,
    ) -> None:
        self._writer = _CRON_WRITER
        self._sessions = sessions
        self._calendar = calendar
        # Delivers Run answers and failure alerts to Channel chats once wired.
        self._chats: ChatDelivery | None = None
        self._mail_reference_lock: asyncio.Lock | None = None
        # Runs the checks of watching jobs once wired.
        self._watch_checks: WatchChecks | None = None
        self._data_root = Path(data_root).expanduser()
        self._cron_dir = self._data_root / "cron"
        self._jobs_path = self._cron_dir / "jobs.json"
        self._once_fire_claims_dir = self._cron_dir / _ONCE_FIRE_CLAIMS_DIR_NAME
        self._jobs: dict[str, CronJob] = {}
        self._invalid_job_entries: list[Any] = []
        self._storage_load_error: CronStorageError | None = None
        self._retry_load_after = 0.0
        self._jobs_loaded = False
        self._job_tasks: dict[str, asyncio.Task[None]] = {}
        self._executing_jobs: set[str] = set()
        self._pending_restarts: set[str] = set()
        self._run_slots = asyncio.Semaphore(MAX_CONCURRENT_CRON_RUNS)
        self._changed_callbacks: set[Callable[[], None]] = set()
        self._failure_alert_callbacks: set[Callable[[CronFailureAlert], None]] = set()
        self._timezone = _resolve_timezone(tz)
        self._timezone_changed = asyncio.Event()
        # Replaced and set on every calendar change: event jobs recompute their occurrences.
        self._calendar_changed = asyncio.Event()
        self._started = False
        self._edits = asyncio.Lock()
        self._pending_edit: asyncio.Event | None = None

    @abstractmethod
    def _load_jobs(self) -> tuple[dict[str, CronJob], list[Any]]:
        """Read the stored jobs and retain rejected entries verbatim."""

    @abstractmethod
    def _write_jobs(self, jobs: list[Any]) -> None:
        """Write an ordered snapshot, preserving unknown fields."""

    def set_chat_delivery(
        self, chats: ChatDelivery | None, *, reference_lock: asyncio.Lock | None = None
    ) -> None:
        """Wire the Channels that deliver jobs' answers and alerts to chats.

        Without it, a job cannot be set to deliver to a chat, and a stored chat
        delivery logs a warning instead of sending.
        """
        self._chats = chats
        if reference_lock is not None:
            self._mail_reference_lock = reference_lock

    def set_watch_checks(self, checks: WatchChecks | None) -> None:
        """Wire what runs the checks of watching jobs.

        Without it, a job cannot be set to watch, and a stored watch fails its
        checks.
        """
        self._watch_checks = checks

    def set_webhook_secrets(self, store: SecretStore | None) -> None:
        """Wire the Secret Store that keeps the secrets of webhook jobs.

        Without it, a job cannot get a webhook schedule, and requests to a
        stored webhook job are refused.
        """
        self._webhooks.set_secret_store(store)
        self.tasks.store = store

    def bind_webhook_url(self, base_url: str | None, reach: WebhookReach | None) -> None:
        """Tell the service the address its webhook URLs start with, and who reaches it.

        ``base_url`` is a scheme and authority such as ``https://vbot.example.com``;
        None while no server serves the webhooks.
        """
        self._webhooks.bind_url(base_url, reach)
        self.tasks.bind_url(base_url, reach)

    def webhook_status(self, job: CronJob) -> WebhookStatus | None:
        """The URL and the received requests of a webhook job; None for any other job."""
        if job.schedule_type == "task":
            return self.tasks.status(job)
        if job.schedule_type != "webhook":
            return None
        return self._webhooks.status(job)

    async def webhook_secret(self, job_id: str, *, owner: str | None = None) -> str:
        """The secret a webhook job's requests prove.

        Raises ``CronJobNotFoundError``, ``CronJobValidationError`` for a job
        without a webhook schedule, and ``CronStorageError`` when the secret
        cannot be read or none is stored (rotating creates a new one).
        ``owner`` names the Extension whose job it is; None for the user's jobs.
        """
        await self.load_projection()
        job = self._owned_job(job_id, owner)
        if job.schedule_type == "task":
            await self.tasks.check_binding(job)
            return await self.tasks.secret(job)
        self._webhook_job(job_id, owner=owner)
        secret = await self._webhooks.secret(job_id)
        if secret is None:
            raise CronStorageError(
                f"Cron job {job_id} has no webhook secret stored; rotate it to create a new one"
            )
        return secret

    async def rotate_webhook_secret(
        self, job_id: str, *, actor: str = _DEFAULT_ACTOR, owner: str | None = None
    ) -> str:
        """Replace a webhook job's secret; requests proving the old one are refused from now on."""
        async with self._edits:
            job = self.get_job(job_id, owner=owner)
            if job.schedule_type == "task":
                await self.tasks.check_binding(job)
                secret = await settle_before_cancelling(self.tasks.issue(job))
            else:
                self._webhook_job(job_id, owner=owner)
                secret = await settle_before_cancelling(self._webhooks.rotate_secret(job_id))
        _LOGGER.info("Cron webhook secret rotated (job=%s actor=%s)", job_id, actor)
        return secret

    async def receive_webhook(
        self, job_id: str, headers: list[tuple[str, str]], body: bytes
    ) -> WebhookReceipt:
        """Accept one request to a webhook job's URL for the job's next Run.

        ``headers`` are the request's header pairs with lowercase names and
        ``body`` its raw body of at most ``WEBHOOK_BODY_MAX_BYTES``. This returns
        ``accepted`` for a stored request, duplicate signed body or setup ping.
        An unknown, inactive or non-webhook job and a wrong secret are all
        ``refused``. A new authenticated request that cannot be decoded returns
        ``invalid_encoding``, a storage failure ``unavailable``.
        """
        await self.load_projection()
        return await self._webhooks.receive(job_id, headers, body)

    async def accept_mail(self, mail: InboundMail) -> None:
        """Store a mail for every active email job of its Channel whose filters match.

        Returns once each such job holds it durably; raises ``CronStorageError``
        when it could not be stored, so the Channel hands it over again. A job
        takes each ``message_id`` at most once.
        """
        if self._mail_reference_lock is None:
            await self._emails.accept_mail(mail)
        else:
            # A rename moves Channels before Cron jobs. New mail waits for the
            # complete owner transition; an old adapter can cancel while waiting.
            async with self._mail_reference_lock:
                await self._emails.accept_mail(mail)

    def email_status(self, job: CronJob) -> InboxCounts | None:
        """The mails an email job received and keeps for its next Run; None for any other job."""
        if job.schedule_type != "email":
            return None
        return self._emails.counts(job.id)

    def _inbox_of(self, job: CronJob) -> CronInbox[Any]:
        """Where the webhook requests or mails of a job that runs on arrivals wait."""
        return self._emails if job.schedule_type == "email" else self._webhooks

    def _webhook_job(self, job_id: str, *, owner: str | None = None) -> CronJob:
        self._ensure_jobs_loaded()
        job = self._owned_job(job_id, owner)
        if job.schedule_type != "webhook":
            raise CronJobValidationError(
                f"Cron job {job_id} has no webhook: its schedule is not 'webhook'"
            )
        return job

    def add_changed_callback(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Subscribe to persisted Cron changes and return an unsubscribe function."""
        self._changed_callbacks.add(callback)

        def unsubscribe() -> None:
            self._changed_callbacks.discard(callback)

        return unsubscribe

    def add_failure_alert_callback(
        self, callback: Callable[[CronFailureAlert], None]
    ) -> Callable[[], None]:
        """Subscribe to the alerts no Run reports and return an unsubscribe function.

        A job that delivers to vBot raises one at the second failure of a streak
        and when it stops, for failures no failed Run reports: failed checks and
        Runs that could not start. A chat delivery raises one when a message's
        delivery is uncertain or its Channel is gone. Each alert is stored on its
        job as ``unread_alert`` before it is raised. The callback runs on the
        Event Loop.
        """
        self._failure_alert_callbacks.add(callback)

        def unsubscribe() -> None:
            self._failure_alert_callbacks.discard(callback)

        return unsubscribe

    async def set_calendar_reminders(
        self,
        event: CalendarEvent,
        minutes: tuple[int, ...],
        *,
        actor: str,
        prepare: Callable[[str, bool], Awaitable[None]] | None = None,
        **job_fields: Any,
    ) -> None:
        """Replace only Calendar's own notifications, retaining jobs for unchanged offsets."""
        await self._event_binding.set_reminders(event, minutes, actor, prepare, **job_fields)

    def list_jobs(self, *, event_id: str | None = None, owner: str | None = None) -> list[CronJob]:
        """List persisted cron jobs in created order; with ``event_id``, that event's jobs.

        Without ``owner`` these are the user's jobs; with it, the jobs of that
        Extension. Neither sees the other's.
        """
        # Extensions reconcile this inventory against durable work and delivery receipts.
        self._ensure_jobs_loaded(allow_degraded=owner is None)
        if event_id is not None:
            self._event_binding._require_event(event_id)
        ordered = sorted(self._jobs.values(), key=lambda value: (value.created_at, value.id))
        return [
            self._clone_job(job)
            for job in ordered
            if not job.system_owned
            and _owner_name(job) == owner
            and (event_id is None or (job.schedule_type == "event" and job.event_id == event_id))
        ]

    def get_job(self, job_id: str, *, owner: str | None = None) -> CronJob:
        """Get one cron job by id; ``owner`` names the Extension whose job it is."""
        self._ensure_jobs_loaded()
        return self._clone_job(self._owned_job(job_id, owner))

    def reference_jobs(self) -> list[CronJob]:
        """Include vBot-owned startup work and refuse checks on an unreadable catalog."""
        self._ensure_jobs_loaded()
        return [self._clone_job(job) for job in self._jobs.values() if job.owner is None]

    def can_retry_run(
        self, address: SessionAddress, schedule_id: str, approval_scope: str | None
    ) -> bool:
        """Check the captured configuration against the live, in-memory catalog.

        A continuation uses the original Session even for jobs that normally
        create a new one. The digest identifies a configuration, never authority.
        """
        job = self._jobs.get(schedule_id)
        return (
            approval_scope is not None
            and job is not None
            and job.owner is None
            and not job.system_owned
            and (job.agent_id, job.project_id) == (address.agent_id, address.project_id)
            and job.session_id in (None, address.session_id)
            and approval_scope == job.approval_scope()
        )

    async def retry_run(
        self,
        address: SessionAddress,
        *,
        run_id: str,
        run_kind: RunKind,
        source: RunContinuationSource,
        message: str,
    ) -> Run:
        """Continue one failed Automation Run without consuming another fire."""
        await self.load_projection(allow_degraded=False)
        return await self._execution.retry_run(
            address, run_id=run_id, run_kind=run_kind, source=source, message=message
        )

    async def session_for_run(self, job: CronJob) -> str | None:
        if job.session_rule != "same" or job.same_session_id is None:
            return job.session_id
        if self._sessions is not None:
            address = SessionAddress(job.project_id, job.agent_id, job.same_session_id)
            (generation,) = self._sessions.live_generations().lookup([address])
            if generation is None or generation != job.same_session_generation:
                return None
        return job.same_session_id

    async def remember_run_session(
        self, job: CronJob, session_id: str | None, generation_id: str | None = None
    ) -> None:
        """Bind only the configuration whose admission created this Session."""
        live = self._jobs.get(job.id)
        if (
            job.session_rule != "same"
            or not session_id
            or live is None
            or live.session_rule != "same"
            or live.ssh_target != job.ssh_target
            or (live.agent_id, live.project_id, live.working_project_id, live.schedule_type)
            != (job.agent_id, job.project_id, job.working_project_id, job.schedule_type)
        ):
            return
        generation = None
        if self._sessions is not None:
            address = SessionAddress(live.project_id, live.agent_id, session_id)
            (generation,) = self._sessions.live_generations().lookup([address])
            if generation is None or generation_id not in (None, generation):
                return
        if (live.same_session_id, live.same_session_generation) == (session_id, generation):
            return
        live.same_session_generation = generation
        live.same_session_id = session_id
        await settle_before_cancelling(self._save_checkpoint())

    def list_all_owned_jobs(self) -> list[CronJob]:
        """Every Extension's jobs, for cleaning up after removed Extensions."""
        self._ensure_jobs_loaded(allow_degraded=True)
        return [self._clone_job(job) for job in self._jobs.values() if job.owner is not None]

    def _owned_job(self, job_id: str, owner: str | None) -> CronJob:
        """The live job ``job_id`` when it belongs to ``owner`` (None: the user)."""
        job = self._jobs.get(job_id)
        if job is None or job.system_owned or _owner_name(job) != owner:
            raise CronJobNotFoundError(f"Cron job not found: {job_id}")
        return job

    def parse_owned_schedule(self, schedule: str) -> ParsedSchedule:
        """Parse a schedule an Extension trigger may use; raise CronJobValidationError otherwise."""
        parsed = self.parse_schedule(schedule)
        if parsed.schedule_type not in OWNED_SCHEDULE_TYPES:
            raise CronJobValidationError(
                "a trigger runs on a cron expression, every <duration>, in <duration>, "
                "an ISO instant or webhook"
            )
        return parsed

    def system_timezone_name(self) -> str:
        """Return the configured canonical IANA timezone name."""
        return str(self._timezone)

    def set_timezone(self, timezone_name: str) -> None:
        """Apply a new application timezone and wake wall-clock schedules."""
        timezone = _resolve_timezone(timezone_name)
        if timezone == self._timezone:
            return
        previous_event = self._timezone_changed
        self._timezone = timezone
        self._timezone_changed = asyncio.Event()
        previous_event.set()
        self._notify_changed()

    def parse_schedule(
        self, schedule: str, *, reference_time: datetime | None = None
    ) -> ParsedSchedule:
        """Parse a schedule in the current application timezone."""
        return _schedule.parse_schedule(
            self._timezone, reference_time or _timing._utc_now(), schedule
        )

    @staticmethod
    def parse_event_time(event_time: str) -> tuple[EventEdge, int]:
        """The edge and signed offset in minutes of an event time such as ``start - 30m``.

        An event time is ``start`` or ``end``, optionally + or - a duration of
        at most 31 days.
        """
        return _events.parse_event_time(event_time)

    @staticmethod
    def parse_event_schedule(event_id: str, event_time: str) -> ParsedSchedule:
        """The schedule of a job that runs at every occurrence of ``event_id`` at ``event_time``."""
        edge, offset = _events.parse_event_time(event_time)
        return ParsedSchedule(
            schedule_type="event",
            event_id=event_id,
            event_edge=edge,
            event_offset_minutes=offset,
        )

    @staticmethod
    def format_schedule(job: CronJob) -> str:
        """Return the canonical schedule string for one job."""
        return _schedule.format_schedule(job)

    def next_fire_at(self, job: CronJob, *, reference_time: datetime | None = None) -> str | None:
        """Project the next fire in the current application timezone.

        An event job's next fire is its next occurrence's due time after the
        reference time; None when no occurrence lies ahead or its event is gone.
        """
        reference = reference_time or _timing._utc_now()
        if job.once_fire_held:
            return None
        if job.schedule_type != "event":
            return _schedule.next_fire_at(self._timezone, reference, job)
        if job.status != "active":
            return None
        event = self._event_binding._bound_event(job)
        if event is None or self._calendar is None:
            return None
        due = _events.next_due(self._calendar, event, job, _as_utc(reference))
        return None if due is None else due.due_at.isoformat()

    def ready_for_reminder_conversion(self, job: CronJob) -> bool:
        """Do not rebind a trigger while it owes or is already executing a fire."""
        if job.schedule_type == "once" and job.status == "paused":
            job = dataclasses.replace(job, status="active")
        return (
            not job.once_fire_held
            and job.id not in self._executing_jobs
            and _schedule.owed_fire(self._timezone, _timing._utc_now(), job) is None
        )

    def bound_event(self, job: CronJob) -> CalendarEvent | None:
        """The calendar event an event job runs at; None when it is gone or cannot be read."""
        return self._event_binding._bound_event(job)

    def can_fire(self, job: CronJob, *, now: datetime | None = None) -> bool:
        """Whether a job that is not terminal history can still start a Run.

        An event job can no longer fire once no occurrence of its event is owed
        or ahead, for example after a one-time event has passed, or when its
        event is gone; such a job is history until the event moves later. While
        the calendar cannot be read, an event job counts as able to fire.
        """
        if job.status in TERMINAL_CRON_JOB_STATUSES:
            return False
        if job.schedule_type != "event":
            return True
        try:
            event = self._event_binding._event_of(job, include_pending=True)
        except CalendarStorageError:
            return True
        if event is None:
            return False
        return self._event_binding._event_job_can_fire(job, event, now or _timing._utc_now())

    def references_project(self, job: CronJob, project_id: str) -> bool:
        """Whether the job's explicit target or pinned Session works in a Project.

        A legacy fresh-Session job has no stable Project binding. A pinned
        Identity Session does, independently of its Agent's current default.
        The caller runs these Session reads on the Session database's pool.
        """
        if job.owner is not None:
            return False
        if job.project_id is not None:
            return job.project_id == project_id
        if job.session_id is not None and self._sessions is not None:
            try:
                binding = self._sessions.working_project(
                    SessionAddress(None, job.agent_id, job.session_id)
                )
            except SessionNotFoundError:
                return False
            return binding.project_id == project_id
        return job.working_project_id == project_id

    async def load_projection(self, *, allow_degraded: bool = True) -> None:
        """Load the catalog off the Event Loop or join an initial catalog read in progress."""
        startup = self._scheduler._startup
        if self._needs_catalog_read() or (startup is not None and not startup.done()):
            async with self._edits:
                if self._needs_catalog_read():
                    try:
                        jobs, invalid = await self._writer.call_async(self._load_jobs)
                    except CronStorageError as error:
                        self._degrade_invalid_storage(error)
                    else:
                        await self._publish_catalog(jobs, invalid)

        if not allow_degraded:
            self._ensure_jobs_loaded()

    def _needs_catalog_read(self) -> bool:
        # A running scheduler owns recovery, including once-claim reconciliation.
        return not self._jobs_loaded or (
            self._scheduler._startup is None
            and self._storage_load_error is not None
            and monotonic() >= self._retry_load_after
        )

    @property
    def catalog_incomplete(self) -> bool:
        """Whether a listing can have omitted jobs because the catalog was not fully readable."""
        self._ensure_jobs_loaded(allow_degraded=True)
        return self._storage_load_error is not None or bool(self._invalid_job_entries)

    async def wait_for_startup_catalog(self) -> None:
        """Wait for scheduler recovery before using the catalog for admission."""
        startup = self._scheduler._startup
        if startup is not None:
            await asyncio.shield(startup)
        recovery = self._scheduler._catalog_retry
        if recovery is not None:
            await asyncio.shield(recovery)
        await self.load_projection(allow_degraded=False)

    def projection(self) -> CronProjection:
        """Detach scheduled jobs and their bound event records from the live owner."""
        incomplete = self.catalog_incomplete
        jobs = tuple(
            self._clone_job(job)
            for job in self._jobs.values()
            if job.owner is None
            and not job.system_owned
            and job.schedule_type not in {"task", "startup"}
        )
        events = []
        for job in jobs:
            if job.schedule_type != "event" or job.status != "active":
                continue
            try:
                event = self._event_binding._event_of(job)
            except CalendarStorageError:
                incomplete = True
                break
            if event is not None:
                events.append(event)
        calendar_zone = (
            self._calendar.system_timezone_name()
            if self._calendar is not None
            else str(self._timezone)
        )
        return CronProjection(
            jobs,
            self._timezone,
            _timing._utc_now(),
            CalendarProjection(events, named_timezone(calendar_zone)),
            incomplete=incomplete,
        )

    def project_occurrences(
        self,
        window_start_utc: datetime,
        window_end_utc: datetime,
        *,
        max_per_job: int = MAX_PROJECTED_OCCURRENCES_PER_JOB,
    ) -> CronPreview:
        """Project committed schedules without mutating scheduler state."""
        return self.projection().project_occurrences(
            window_start_utc, window_end_utc, max_per_job=max_per_job
        )

    def retarget_notifications(self, agent_id: str, new_agent_id: str) -> tuple[str, ...]:
        """Move every retained chat notification of ``agent_id`` to ``new_agent_id``.

        One step of an Identity Agent rename, after its jobs moved: an Agent
        rename moves the Agent's Channels, so messages waiting for them follow,
        also those of jobs the rename does not retarget (completed history, or a
        job edited to another Agent since). Returns the ids of the changed jobs.
        For a service that is not started: blocking, like :meth:`retarget_agent`.
        """
        if self._scheduler._startup is not None:
            raise RuntimeError("Retarget the notifications of a started Cron service on its loop")
        self._ensure_jobs_loaded()
        before = self._move_notifications(agent_id, new_agent_id)
        if before:
            try:
                warning = self._save_jobs()
            except Exception:
                self._restore_notifications(before)
                raise
            self._notify_changed()
            if warning is not None:
                raise CronDurabilityError(*before, result=tuple(before)) from warning
        return tuple(before)

    async def retarget_notifications_async(
        self, agent_id: str, new_agent_id: str
    ) -> tuple[str, ...]:
        """:meth:`retarget_notifications` for a started service, on its Event Loop."""
        async with self._edits:
            self._ensure_jobs_loaded()
            before = self._move_notifications(agent_id, new_agent_id)
            if before:
                warning = await settle_before_cancelling(
                    self._save_edit(lambda: self._restore_notifications(before))
                )
                if warning is not None:
                    raise CronDurabilityError(*before, result=tuple(before)) from warning
        return tuple(before)

    def _move_notifications(
        self, agent_id: str, new_agent_id: str
    ) -> dict[str, tuple[CronNotification, ...]]:
        """Point notifications of ``agent_id`` at ``new_agent_id``.

        Returns the earlier notifications of each job it changed.
        """
        before: dict[str, tuple[CronNotification, ...]] = {}
        for job in self._jobs.values():
            if not any(item.agent_id == agent_id for item in job.notifications):
                continue
            before[job.id] = job.notifications
            job.notifications = tuple(
                dataclasses.replace(item, agent_id=new_agent_id)
                if item.agent_id == agent_id
                else item
                for item in job.notifications
            )
        return before

    def _restore_notifications(self, before: dict[str, tuple[CronNotification, ...]]) -> None:
        for job_id, notifications in before.items():
            job = self._jobs.get(job_id)
            if job is not None:
                job.notifications = notifications

    async def acknowledge_alert(
        self, job_id: str, *, actor: str = _DEFAULT_ACTOR, expected_at: str | None = None
    ) -> CronJob:
        """Mark a job's unread alert as read; a job without one stays as it is."""
        async with self._edits:
            self._ensure_jobs_loaded()
            job = self._jobs.get(job_id)
            if job is None:
                raise CronJobNotFoundError(f"Cron job not found: {job_id}")
            alert = job.unread_alert
            if alert is not None and (expected_at is None or alert.at == expected_at):
                job.unread_alert = None

                def undo() -> None:
                    if job.unread_alert is None:
                        job.unread_alert = alert

                warning = await settle_before_cancelling(self._save_edit(undo))
                _LOGGER.info("Cron job alert acknowledged (job=%s actor=%s)", job_id, actor)
                if warning is not None:
                    raise CronDurabilityError(job_id, result=self._clone_job(job)) from warning
            return self._clone_job(job)

    async def _record_alert(
        self, job_id: str, message: str, *, kind: AlertKind = "failure"
    ) -> bool:
        """Store an alert no Run reports on its job as unread, then raise it to subscribers.

        A later alert replaces an unread earlier one. The alert is raised even
        when the job file cannot be written, so the tray still shows it.
        """
        job = self._jobs.get(job_id)
        if job is None:
            return False
        job.unread_alert = CronAlert(
            message=message[:ALERT_MAX_CHARS],
            at=format_canonical_timestamp(_timing._utc_now()),
            kind=kind,
        )
        saved = await self._execution._save_terminal(job)
        if job.notification_policy == "muted":
            return saved
        self._raise_failure_alert(
            CronFailureAlert(
                job_id=job.id,
                name=job.name,
                agent_id=job.agent_id,
                project_id=job.project_id,
                message=message,
            )
        )
        return saved

    async def watch_refusal(
        self,
        watch: CronWatch,
        *,
        agent_id: str,
        project_id: str | None,
        permission_ceiling: dict[str, Any] | None,
        working_project_id: WorkingProjectChoice = AGENT_DEFAULT_PROJECT,
        session_id: str | None = None,
    ) -> PermissionRefusal | None:
        """Whether a job's stored-form *permission_ceiling* refuses *watch*.

        None when it allows it, when there is no ceiling, or when this process
        runs no checks (``set_watch_checks``), so a check would not run anyway.
        """
        if permission_ceiling is None or self._watch_checks is None:
            return None
        return await self._watch_checks.permission_refusal(
            watch,
            agent_id=agent_id,
            project_id=project_id,
            working_project_id=working_project_id,
            session_id=session_id,
            ceiling=PermissionCeiling.from_ceiling_dict(permission_ceiling),
        )

    async def await_first_check(self, job_id: str) -> bool:
        """Wait for the first check of a watch just set on the job to record its outcome.

        True once no first check of the job is pending: it recorded
        ``last_checked_at`` (and ``last_check_error`` when it failed), or none
        ran because the job is paused. False when it still runs after
        ``FIRST_CHECK_WAIT_SECONDS``; the wait never stops it.
        """
        return await self._watcher.wait_for_first_check(job_id, FIRST_CHECK_WAIT_SECONDS)

    async def retry_delivery(self, job_id: str, *, delivery: CronDelivery | None = None) -> int:
        """Retry retained notifications, including an explicitly checked uncertain send."""
        return await self._notifications.retry(job_id, delivery)

    def _check_deletion_id(self, job_id: str) -> None:
        if has_retained_id(self._invalid_job_entries, job_id):
            raise CronStorageError(
                f"Cron job {job_id} has a duplicate ID in {self._jobs_path}. "
                "Repair the duplicate before deleting the job."
            )

    def _save_jobs(self) -> CronDurabilityError | None:
        """Persist the jobs, blocking until this and every earlier write landed.

        Only for offline callers and worker threads: on a running Event Loop the wait
        would block the loop for as long as a data snapshot holds the file.
        """
        try:
            self._writer.call(partial(self._write_jobs, self._jobs_snapshot()))
        except CronDurabilityError as error:
            return error
        return None

    async def _save_jobs_async(self) -> None:
        """Snapshot before yielding. Propagate errors including unconfirmed publication."""
        await self._writer.call_async(partial(self._write_jobs, self._jobs_snapshot()))

    async def _save_checkpoint(self) -> None:
        """Never queue a snapshot containing an edit that can still be rolled back."""
        while self._pending_edit is not None:
            await self._pending_edit.wait()
        await self._save_jobs_async()

    def _save_edit(self, undo: Callable[[], object]) -> Awaitable[CronDurabilityError | None]:
        """Reserve publication in the same loop turn as the in-memory edit.

        The caller holds _edits. A checkpoint can run before settle_before_cancelling
        starts its task, so install the barrier before returning the awaitable.
        """
        assert self._pending_edit is None
        self._pending_edit = asyncio.Event()
        return self._commit_edit(undo)

    async def _commit_edit(self, undo: Callable[[], object]) -> CronDurabilityError | None:
        """Roll back only unpublished edits. Report uncertainty after completing side effects."""
        warning = None
        try:
            await self._save_jobs_async()
        except CronDurabilityError as error:
            warning = error
        except Exception:
            undo()
            raise
        finally:
            assert self._pending_edit is not None
            self._pending_edit.set()
            self._pending_edit = None
        self._notify_changed()
        return warning

    def _jobs_snapshot(self) -> list[Any]:
        return self._serialize_jobs(self._jobs, self._invalid_job_entries)

    @staticmethod
    def _serialize_jobs(jobs: dict[str, CronJob], invalid: list[Any]) -> list[Any]:
        return [
            job.to_dict() for job in sorted(jobs.values(), key=lambda item: item.created_at)
        ] + list(invalid)

    def _notify_changed(self) -> None:
        for callback in tuple(self._changed_callbacks):
            try:
                callback()
            except Exception as error:
                _LOGGER.error(
                    "Cron change callback failed: %s",
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )

    def _raise_failure_alert(self, alert: CronFailureAlert) -> None:
        for callback in tuple(self._failure_alert_callbacks):
            try:
                callback(alert)
            except Exception as error:
                _LOGGER.error(
                    "Cron failure alert callback failed: %s",
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )

    def _ensure_jobs_loaded(self, *, allow_degraded: bool = False) -> None:
        if self._jobs_loaded:
            if self._storage_load_error is not None and not allow_degraded:
                raise type(self._storage_load_error)(str(self._storage_load_error))
            return
        if self._scheduler._startup is not None:
            # Reference checks must not mistake an in-flight catalog for an empty one.
            raise CronStorageError("Cron storage is still loading")
        try:
            jobs, invalid = self._load_jobs()
        except CronStorageError as error:
            self._degrade_invalid_storage(error)
            if not allow_degraded:
                raise
        else:
            if self._sessions is not None and (sources := self._schedule_sources(jobs)):
                self._sessions.notifications.adopt_schedule_runs(sources)
            self._install_catalog(jobs, invalid)

    @staticmethod
    def _schedule_sources(
        jobs: dict[str, CronJob],
    ) -> list[tuple[str, str, str | None, str, str]]:
        return [
            (job.id, job.agent_id, job.project_id, job.last_run_id, job.notification_policy)
            for job in jobs.values()
            if job.last_run_id
        ]

    async def _publish_catalog(self, jobs: dict[str, CronJob], invalid: list[Any]) -> None:
        """Attach legacy Run history before readers or job tasks see this catalog."""
        if self._sessions is not None and (sources := self._schedule_sources(jobs)):
            await self._sessions.run_async(
                self._sessions.notifications.adopt_schedule_runs, sources
            )
        self._install_catalog(jobs, invalid)

    def _install_catalog(self, jobs: dict[str, CronJob], invalid: list[Any]) -> None:
        self._jobs, self._invalid_job_entries = jobs, invalid
        self._storage_load_error = None
        self._jobs_loaded = True

    def _degrade_invalid_storage(self, error: CronStorageError) -> None:
        """Keep Runtime available while preventing writes over unreadable Cron data."""
        self._jobs = {}
        self._invalid_job_entries = []
        self._storage_load_error = error
        self._retry_load_after = monotonic() + 30
        self._jobs_loaded = True
        _LOGGER.error("Cron storage is invalid; scheduling is disabled: %s", error)

    # -- jobs bound to calendar events ------------------------------------------------------

    def has_persisted_event_binding(self, event_id: str, job_id: str | None = None) -> bool:
        """Resolve a staged Calendar write against the durable Automation catalog."""
        return self._event_binding.has_persisted_event_binding(event_id, job_id)

    async def check_event_change(self, before: CalendarEvent, after: CalendarEvent) -> None:
        """Refuse an event change that would revive jobs into a target that is gone.

        A job that can no longer fire is history, so removing its Agent,
        Project or selected Session did not check it. When the change (for
        example, moving a past one-time event later) lets such a job fire
        again, its target is checked like a new job's; a target that exists but
        cannot run now is allowed, because it can recover. The Agent and
        Session reads run on the Session pool, and only for revived jobs.

        Raises:
            EventJobTargetMissingError: naming each revived job and what it misses.
        """
        return await self._event_binding.check_event_change(before, after)

    async def event_deleted(self, event_id: str, *, actor: str) -> tuple[BoundJob, ...]:
        """Delete the jobs bound to a deleted calendar event; return what was deleted."""
        return await self._event_binding.event_deleted(event_id, actor=actor)

    @staticmethod
    def _clone_job(job: CronJob) -> CronJob:
        clone = CronJob.from_dict(job.to_dict())
        clone._delivery_agent = job._delivery_agent
        clone.once_fire_held = job.once_fire_held
        return clone


def _owner_name(job: CronJob) -> str | None:
    return None if job.owner is None else job.owner.extension

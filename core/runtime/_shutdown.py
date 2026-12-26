"""Dependency-ordered Runtime shutdown shared by ``stop()``, ``aclose()`` and failed starts.

Every step runs even when an earlier one fails: a failed step is logged with
its name and traceback while logging is still open, and shutdown continues.
Service references are cleared and logging is closed in every case. Only then
is a single failure re-raised unchanged, or several as one ``ExceptionGroup``.
A child operation's cancellation is a local step failure. Cancellation of the
shutdown task itself and other control-flow exceptions propagate after release.
A failed start runs the same synchronous steps for whatever it had built, but
only logs their failures: the startup error is the one its caller re-raises.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from core.debug import drain_debug_traces
from core.utils.logging import get_logger
from core.utils.workers import OwnerWorkerPools

if TYPE_CHECKING:
    from core.runtime.runtime import Runtime

_LOGGER = get_logger("core")
_SHUTDOWN_WORKERS = OwnerWorkerPools[str](name="runtime-shutdown", max_workers=1)


@dataclass(frozen=True, slots=True)
class _Step:
    """One named shutdown step; an operation is ``None`` where that variant skips it."""

    name: str
    stop: Callable[[], object] | None
    aclose: Callable[[], object] | None
    requires_clean_drain: bool = False


def run_shutdown(runtime: Runtime) -> None:
    """Run every synchronous shutdown step, release the Runtime, then report failures."""
    _raise_failures(_run_synchronous_steps(runtime, failed_startup=False))


def clean_up_failed_startup(runtime: Runtime) -> None:
    """Release what a failed start built through the synchronous shutdown steps.

    Step failures are logged with their step but not raised, so the caller
    re-raises the startup error unchanged.
    """
    _run_synchronous_steps(runtime, failed_startup=True)


def _run_synchronous_steps(
    runtime: Runtime, *, failed_startup: bool
) -> list[tuple[str, Exception]]:
    # Synchronous shutdown cannot drain admitted Extension work, so it withdraws
    # readiness before its first step.
    runtime._started = False
    failures: list[tuple[str, Exception]] = []
    try:
        for step in _steps(runtime, asynchronous=False, failed_startup=failed_startup):
            if step.stop is None:
                continue
            try:
                step.stop()
            except (Exception, asyncio.CancelledError) as error:
                _record_failure(failures, step.name, error)
    finally:
        _release(runtime, failures)
    return failures


async def run_shutdown_async(runtime: Runtime) -> None:
    """Run every asynchronous shutdown step, release the Runtime, then report failures."""
    closing = asyncio.current_task()
    failures: list[tuple[str, Exception]] = []
    try:
        for step in _steps(runtime, asynchronous=True):
            if step.aclose is None or (step.requires_clean_drain and failures):
                continue
            try:
                result = step.aclose()
                if inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError as error:
                if closing is not None and closing.cancelling():
                    raise
                _record_failure(failures, step.name, error)
            except Exception as error:
                _record_failure(failures, step.name, error)
    finally:
        _release(runtime, failures)
    _raise_failures(failures)


def _close_extensions(runtime: Runtime) -> Iterator[_Step]:
    extensions = runtime._extensions
    if runtime._extension_runtime is not None:
        yield _Step(
            "extensions",
            None if extensions is None else extensions.fire_shutdown_blocking,
            runtime._extension_runtime.aclose,
        )
    elif extensions is not None:
        yield _Step("extensions", extensions.fire_shutdown_blocking, extensions.fire_shutdown)
    if (host := runtime._extension_host_factory) is not None:
        yield _Step("extension_services", host.close_services, host.close_services)
        yield _Step("extension_databases", host.databases.close, host.databases.aclose)


def _steps(
    runtime: Runtime, *, asynchronous: bool, failed_startup: bool = False
) -> Iterator[_Step]:
    """Yield every shutdown step in dependency order, each just before it runs.

    Producers stop before the work they feed drains. Active Runs drain before
    command shutdown can wake them, Extension registrations retire, readiness is
    withdrawn and the Decision, Speech and Provider services they call close. Tracked
    processes and terminals end before the temporary files they may use are swept, and
    the databases close last. Draining admitted Extension work, Runs, Sub-Agent activity
    files and handed-off Debug traces needs the Event Loop, so those steps have no
    synchronous operation.
    """
    if not failed_startup:
        yield _Step("shutdown_log", runtime._log_shutdown, runtime._log_shutdown)
    if not asynchronous:
        yield from _close_extensions(runtime)
    elif runtime._extension_runtime is not None:
        # Drain an admitted reload while its refresh callbacks still have live services.
        yield _Step("extension_quiesce", None, runtime._extension_runtime.quiesce)
    elif runtime._extensions is not None:
        yield _Step("extension_quiesce", None, runtime._extensions.quiesce_all)
    if (provider_usage := runtime._provider_usage) is not None:
        # A sample reads Provider credentials through the Runtime; stop the
        # sampler while they are readable.
        yield _Step("provider_usage_sampler", provider_usage.stop, provider_usage.astop)
    if (dispatcher := runtime._command_dispatcher) is not None:
        yield _Step("agent_takeovers", None, dispatcher.close_takeover_recovery)
    if (subagents := runtime._subagent_coordinator) is not None:
        # Before the Runs it follows are cancelled; completed answers survive via
        # subagent_answer_handoffs.
        yield _Step("subagent_forwarding", None, subagents.close_forwarding)
    if (peer_replies := runtime._peer_replies) is not None:
        # Before triggers close; an answer not yet forwarded stays readable in its Session.
        yield _Step("peer_replies", None, peer_replies.close)
    if (activity := runtime._session_activity) is not None:
        # Before the work it follows ends, so shutdown publishes no finished work.
        yield _Step("session_activity", None, activity.aclose)

    if (channels := runtime._channel_service) is not None:
        yield _Step("channels", channels.stop, channels.aclose)
    if (cron := runtime._cron_service) is not None:
        yield _Step("cron", cron.stop, cron.aclose)
    if (auto_resume := runtime._auto_resume) is not None:
        yield _Step("auto_resume", auto_resume.stop, auto_resume.aclose)
    if (archive := runtime._archive) is not None:
        # A purge in progress ends before its next Session; the next start continues it.
        yield _Step("archive_retention", archive.stop, archive.aclose)
    if (sessions := runtime._chat_sessions) is not None:
        yield _Step("session_space_reclaim", None, sessions.stop_space_reclaim)
    if (known_tools := runtime._known_tools) is not None:
        yield _Step("known_tools", known_tools.flush, known_tools.aflush)
    if (config_backups := runtime._config_backups) is not None:
        # The last check backs up a configuration changed since the previous one.
        yield _Step("config_backups", config_backups.stop, config_backups.aclose)
    if (video := runtime._video) is not None and video.recovery is not None:
        yield _Step("video collection", None, video.recovery.close)
    if (triggers := runtime._trigger_service) is not None:
        yield _Step("completion_workers", None, triggers.stop_completion_workers)
    if (goals := runtime._goal_service) is not None:
        # Before Runs drain, so the Runs shutdown cancels start no automatic turn.
        yield _Step("goals", None, goals.aclose)
    if (reflection := runtime._reflection_service) is not None:
        yield _Step("reflection", None, reflection.aclose)
    if (librarian := runtime._librarian_service) is not None:
        # A pass in progress stops; its consolidation Run ends with the Runs below.
        yield _Step("librarian", librarian.stop, librarian.aclose)
    if (titles := runtime._session_title_service) is not None:
        yield _Step("session_titles", None, titles.aclose)
    if (runs := runtime._chat_run_manager) is not None:
        yield _Step("chat_runs", None, runs.aclose)
    if (commands := runtime._command_manager) is not None:
        # Keep accepting background results until the last command has stopped.
        yield _Step("commands", None, commands.shutdown)
    if triggers is not None:
        yield _Step("triggers", None, triggers.aclose)
    if asynchronous:
        yield from _close_extensions(runtime)
    yield _Step("readiness", None, partial(_withdraw_readiness, runtime))
    if (subagents := runtime._subagent_coordinator) is not None:
        # Every Run has ended; each Sub-Agent activity file records its outcome.
        yield _Step("subagent_activity", None, subagents.drain_activity)
    if (video := runtime._video) is not None:
        # Every Run has ended; a video job its cancel left running logs its id.
        yield _Step("video", None, video.aclose)

    if (speech := runtime._speech) is not None:
        yield _Step("speech", speech.close, speech.aclose)
    if provider_usage is not None:
        yield _Step("provider_usage", provider_usage.close, provider_usage.aclose)
    if (provider_runtime := runtime._provider_runtime) is not None:
        yield _Step(
            "provider_catalogs",
            provider_runtime.cancel_catalog_refreshes,
            provider_runtime.shutdown_catalog_refreshes,
        )
        # Every Provider call has ended; close the connections kept for the next Run.
        yield _Step(
            "provider_transports",
            provider_runtime.abort_transports,
            provider_runtime.aclose_transports,
        )
    if (token_store := runtime._token_store) is not None:
        yield _Step("provider_tokens", token_store.close, token_store.close)
    # Every Provider call has ended; persist the Debug traces they handed off.
    yield _Step("debug_traces", None, drain_debug_traces)
    if provider_runtime is not None:
        # Every Provider call has ended; write the wire facts they taught.
        close_observations = provider_runtime.close_wire_observations
        yield _Step(
            "wire_observations",
            close_observations,
            partial(_SHUTDOWN_WORKERS.for_owner("wire-observations").run, close_observations),
        )
    if (performance := runtime._performance) is not None:
        yield _Step("performance", performance.stop, performance.aclose)
    if (portals := runtime._portals) is not None:
        yield _Step("portals", portals.stop, portals.aclose)
    if (commands := runtime._command_manager) is not None:
        yield _Step("command_processes", commands.close, commands.aclose)
    if (terminals := runtime._terminal_manager) is not None:
        yield _Step("terminals", terminals.stop, terminals.aclose)
    if (computers := runtime._computers) is not None:
        yield _Step("computers", computers.close, computers.aclose)
    if (checker := runtime._command_checker) is not None:
        # The PowerShell analysis helper ends with the server's Job on a
        # synchronous stop; an asynchronous one stops it after the last check.
        yield _Step("command_analysis", None, checker.aclose)
    if (page_browser := runtime._page_browser) is not None:
        yield _Step("page_browser", page_browser.close, page_browser.aclose)
    if (web_http := runtime._web_http_transports) is not None:
        yield _Step("web_http_transports", web_http.abort, web_http.aclose)
    if (keep_awake := runtime._keep_awake) is not None:
        yield _Step("keep_awake", keep_awake.close, keep_awake.close)
    if (scratch := runtime._scratch_areas) is not None:
        yield _Step("scratch_areas", scratch.stop, scratch.aclose)
    if (storage := runtime._storage) is not None:
        temporary_files = storage.temporary_files
        yield _Step("temporary_files", temporary_files.stop, temporary_files.aclose)

    if channels is not None:
        yield _Step("channel_state", channels.close, channels.close)
    if (recall := runtime._recall) is not None:
        yield _Step("recall", recall.close, recall.aclose)
    if (embeddings := runtime._embeddings) is not None:
        # After Recall: its indexer may still be waiting for an embedding.
        yield _Step("embeddings", embeddings.close, embeddings.aclose)
    if (statistics := runtime._statistics_index) is not None:
        # A running Statistics read holds the index lock; aclose waits on its pool.
        yield _Step("statistics_index", statistics.close, statistics.aclose)
    if (usage := runtime._usage_recorder) is not None:
        yield _Step("model_usage", usage.close, usage.aclose)
    if (projects := runtime._projects) is not None:
        yield _Step(
            "projects",
            projects.close,
            partial(_SHUTDOWN_WORKERS.for_owner("projects").run, projects.close),
        )
    if (sessions := runtime._chat_sessions) is not None:
        if (attachments := runtime._attachment_store) is not None:
            # Only async shutdown has drained admission, Runs and producers.
            # A failed earlier drain may still own in-flight attachment reads.
            yield _Step(
                "attachment_collection",
                None,
                partial(sessions.run_async, attachments.collect_session_orphans, sessions),
                requires_clean_drain=True,
            )
        yield _Step("sessions", sessions.close, sessions.close)


def _withdraw_readiness(runtime: Runtime) -> None:
    runtime._started = False


def _record_failure(
    failures: list[tuple[str, Exception]], step: str, error: Exception | asyncio.CancelledError
) -> None:
    failures.append((step, _step_exception(step, error)))
    try:
        _LOGGER.error("Runtime shutdown step failed (step=%s)", step, exc_info=error)
    except (Exception, asyncio.CancelledError) as logging_error:
        # A failing handler cannot prevent later services from closing.
        failures.append(("logging", _step_exception("logging", logging_error)))


def _step_exception(step: str, error: Exception | asyncio.CancelledError) -> Exception:
    if isinstance(error, asyncio.CancelledError):
        failure = RuntimeError(f"Runtime shutdown step was cancelled: {step}")
        failure.__cause__ = error
        return failure
    return error


def _release(runtime: Runtime, failures: list[tuple[str, Exception]]) -> None:
    """Clear service references and close logging, also after cancellation."""
    runtime._clear_service_references()
    try:
        runtime._close_log_manager()
    except (Exception, asyncio.CancelledError) as error:
        _record_failure(failures, "logging", error)


def _raise_failures(failures: Sequence[tuple[str, Exception]]) -> None:
    if len(failures) == 1:
        raise failures[0][1]
    if failures:
        steps = ",".join(step for step, _ in failures)
        raise ExceptionGroup(
            f"Runtime shutdown failed (steps={steps})", [error for _, error in failures]
        )

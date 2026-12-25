"""Application state, core event bridges and lifespan cleanup."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, cast
from weakref import WeakValueDictionary

from core.runs import ChatRunManager
from core.sessions import SessionAddress
from core.tools.command_manager import CommandNotFoundError
from core.utils.log_viewer import LogViewer
from core.utils.workers import cancel_and_wait
from server._bind import ServerBindState
from server._http_dependencies import FastAPIType
from server.access import bound_principal
from server.activity import ActivityMonitor
from server.clients import ClientRegistry
from server.events import (
    ACTIVITY_STATUS_EVENT,
    CRON_FAILURE_ALERT_EVENT,
    EXTENSION_NOTIFICATION_EVENT,
    PROVIDER_USAGE_OBSERVED_EVENT,
    RESOURCE_KIND_APPLICATION,
    RESOURCE_KIND_ARCHIVE,
    RESOURCE_KIND_CALENDAR,
    RESOURCE_KIND_COMPUTERS,
    RESOURCE_KIND_CRON,
    RESOURCE_KIND_EXTENSIONS,
    RESOURCE_KIND_MODELS,
    RESOURCE_KIND_NEW_TOOLS,
    RESOURCE_KIND_PORTALS,
    RESOURCE_KIND_PROVIDERS,
    RESOURCE_KIND_QUEUE,
    RESOURCE_KIND_SKILLS,
    RESOURCE_KIND_TERMINALS,
    ServerEventBus,
)
from server.extension_services import bind_application_services
from server.file_delivery import FileDelivery
from server.live._context import LIVE_OUTPUT_MASKER
from server.live.registry import LiveCallRegistry
from server.rpc.dispatcher import dispatch_method
from server.rpc.event_bridge import (
    bridge_run_to_event_bus,
    publish_command_status_changed,
    publish_recall_index_status,
    publish_resource_changed,
    publish_session_activity_changed,
    publish_session_changed,
    session_activity_service,
    session_resource_scope,
)
from server.rpc.methods import METHODS
from server.rpc.statistics_methods import statistics_service
from server.update_availability import (
    UpdateAvailabilityWatch,
    continuation_prompt,
    owning_installation,
)

if TYPE_CHECKING:
    from core.runtime import Runtime
    from core.secrets.agent_secrets import SecretMasker


JsonObject = dict[str, Any]

# Bounds ending Live calls at shutdown; each call also bounds its own close.
LIVE_CALLS_SHUTDOWN_TIMEOUT_SECONDS = 10.0


def _initialize_app_state(
    app: FastAPIType,
    runtime: Runtime,
    *,
    server_bind: ServerBindState,
    server_hosts: Callable[[], tuple[str, ...]] | None = None,
    log_viewer: LogViewer,
    file_delivery: FileDelivery,
) -> None:
    app.state.runtime = runtime
    app.state.chat_runs = runtime.chat_run_manager
    app.state.event_bus = ServerEventBus()
    runtime.set_extension_notification_publisher(
        lambda notification: app.state.event_bus.publish(EXTENSION_NOTIFICATION_EVENT, notification)
    )
    runtime.set_extension_change_publisher(
        lambda owner, resource, ids, revision: publish_resource_changed(
            app.state,
            RESOURCE_KIND_EXTENSIONS,
            scope={
                "owner": owner,
                "resource": resource,
                "ids": list(ids),
                "revision": revision,
            },
        )
    )
    runtime.set_new_tools_publisher(
        lambda: publish_resource_changed(app.state, RESOURCE_KIND_NEW_TOOLS)
    )
    app.state.usage_unsubscribe = runtime.provider_usage.subscribe_observations(
        lambda observation: app.state.event_bus.publish(PROVIDER_USAGE_OBSERVED_EVENT, observation)
    )
    app.state.client_registry = ClientRegistry()
    app.state.file_delivery = file_delivery
    app.state.bridged_runs = WeakValueDictionary()
    # Bridges still publishing, per Session: activity changes wait for them.
    app.state.run_event_bridges = {}
    app.state.session_activity_publications = {}
    app.state.approvals_bridge_unsubscribe = _app_chat_runs(
        app.state
    ).add_approvals_changed_callback(
        lambda snapshot: app.state.event_bus.publish("permissions_approvals", snapshot)
    )
    app.state.run_event_bridge_unsubscribe = _register_run_event_bridge(app.state)
    app.state.session_activity_bridge_unsubscribe = _register_session_activity_bridge(app.state)
    app.state.session_title_bridge_unsubscribe = _register_session_title_bridge(app.state)
    app.state.session_completion_read_bridge_unsubscribe = _register_session_completion_read_bridge(
        app.state
    )
    app.state.cron_change_bridge_unsubscribe = _register_cron_change_bridge(app.state)
    app.state.calendar_change_bridge_unsubscribe = _register_calendar_change_bridge(app.state)
    app.state.archive_change_bridge_unsubscribe = _register_archive_change_bridge(app.state)
    app.state.skill_change_bridge_unsubscribe = _register_skill_change_bridge(app.state)
    app.state.model_catalog_change_bridge_unsubscribe = _register_model_catalog_change_bridge(
        app.state
    )
    app.state.external_status_change_bridge_unsubscribe = (
        app.state.runtime.add_external_status_changed_callback(
            lambda: publish_resource_changed(app.state, RESOURCE_KIND_PROVIDERS)
        )
    )
    app.state.terminal_change_bridge_unsubscribe = _register_terminal_change_bridge(app.state)
    app.state.computer_change_bridge_unsubscribe = _register_computer_change_bridge(app.state)
    app.state.portal_change_bridge_unsubscribe = _register_portal_change_bridge(app.state)
    app.state.command_status_bridge_unsubscribe = _register_command_status_bridge(app.state)
    app.state.activity = ActivityMonitor(
        runtime,
        lambda activities: app.state.event_bus.publish(
            ACTIVITY_STATUS_EVENT, {"activities": activities}
        ),
    )
    install = owning_installation(Path(runtime.storage.data_dir))
    if install is not None:

        async def update_result(job: Any) -> str:
            prompt = await continuation_prompt(install, job)
            return runtime.agent_secrets.masker.mask(prompt)

        runtime.cron_service.startup.bind_system_continuation(update_result)
    app.state.update_availability = UpdateAvailabilityWatch(
        install,
        lambda: publish_resource_changed(app.state, RESOURCE_KIND_APPLICATION),
    )
    app.state.recall_index_status_bridge_unsubscribe = _register_recall_index_status_bridge(
        app.state
    )
    app.state.chat_loop = runtime.chat_loop
    app.state.command_dispatcher = runtime.command_dispatcher
    app.state.log_viewer = log_viewer
    # One lock for every reference check and reference edit, shared with the
    # Tools and commands that select Sessions for automations.
    app.state.agent_delete_lock = runtime.automation_references.lock
    app.state.server_bind = dict(server_bind)
    runtime.set_server_port(
        server_bind["listen_port"], listen_host=server_bind["listen_host"], own_hosts=server_hosts
    )
    app.state.live_calls = _build_live_call_registry(app.state)
    app.state.extension_services_unbind = bind_application_services(app.state, METHODS)


def _build_live_call_registry(state: Any) -> LiveCallRegistry:
    """Live calls run their Tools through the canonical RPC handlers.

    They act for no principal, even when a request's own task runs them.
    """

    def output_masker() -> SecretMasker:
        return cast("SecretMasker", state.runtime.agent_secrets.masker)

    async def dispatch(method: str, params: JsonObject) -> JsonObject:
        # The Run feed reads outside Tool executions. Other RPCs, including
        # those starting work asynchronously, keep their own output contracts.
        with (
            bound_principal(None),
            LIVE_OUTPUT_MASKER.set(
                output_masker if method in {"chat.run_result", "terminal.read"} else None
            ),
        ):
            return await dispatch_method(state, method, params, METHODS)

    return LiveCallRegistry(events=state.event_bus, rpc=dispatch, output_masker=output_masker)


async def _shutdown_live_calls(state: Any, logger: logging.Logger) -> None:
    """End Live calls before the runtime their Tools and providers rely on closes."""
    try:
        await asyncio.wait_for(state.live_calls.aclose(), LIVE_CALLS_SHUTDOWN_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning("Timed out while ending Live calls")


def _register_run_event_bridge(state: Any) -> Callable[[], None]:
    runs = _app_chat_runs(state)
    unbind_runs = runs.add_run_started_callback(lambda run: bridge_run_to_event_bus(state, run))
    unbind_queue = runs.add_queue_changed_callback(
        lambda address: publish_resource_changed(
            state, RESOURCE_KIND_QUEUE, scope=session_resource_scope(address)
        ),
        owner_changes_only=True,
    )

    def unsubscribe() -> None:
        unbind_queue()
        unbind_runs()

    return unsubscribe


def _start_statistics_warmup(state: Any) -> asyncio.Task[None]:
    """Reconcile the Statistics index in the background."""
    return asyncio.create_task(
        _warm_statistics_index(statistics_service(state)), name="statistics-warmup"
    )


def _start_speech_preload(runtime: Any) -> None:
    """Start loading the local speech models whose bindings ask to be loaded at startup."""
    runtime.speech.preload_configured()


async def _warm_statistics_index(service: Any) -> None:
    try:
        await service.warm_index_async()
    except Exception:
        logging.getLogger("vbot.server.app").warning(
            "Statistics index warmup failed",
            exc_info=True,
        )


def _unregister_run_event_bridge(state: Any) -> None:
    approvals_unsubscribe = state.approvals_bridge_unsubscribe
    if approvals_unsubscribe is not None:
        approvals_unsubscribe()
    state.approvals_bridge_unsubscribe = None
    unsubscribe = state.run_event_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.run_event_bridge_unsubscribe = None


def _register_session_activity_bridge(state: Any) -> Any:
    """Publish each Session activity change after the Run events that caused it."""
    activity = session_activity_service(state)
    if activity is None:
        return None
    return activity.add_changed_callback(
        lambda address, current, finished: publish_session_activity_changed(
            state, address, current, finished
        )
    )


def _unregister_session_activity_bridge(state: Any) -> None:
    unsubscribe = getattr(state, "session_activity_bridge_unsubscribe", None)
    if unsubscribe is not None:
        unsubscribe()
    state.session_activity_bridge_unsubscribe = None
    for pending in getattr(state, "session_activity_publications", {}).values():
        for task in pending:
            task.cancel()


def _register_session_title_bridge(state: Any) -> Any:
    """Publish Session changes the Runtime makes on its own: titles, goals and plans."""

    def publish(address: SessionAddress) -> None:
        publish_session_changed(state, address)

    def publish_goal(address: SessionAddress, history: bool) -> None:
        # ``history``: the change appended a goal row outside a Run, which an
        # accessor showing the conversation reads from the History.
        extra = {"history": "appended"} if history else {}
        publish_session_changed(state, address, **extra)

    unsubscribers = [state.runtime.chat_sessions.add_title_changed_callback(publish)]
    try:
        goals = state.runtime.goals
    except AttributeError, RuntimeError:
        goals = None  # A Runtime without goals, such as a test double.
    if goals is not None:
        unsubscribers.append(goals.add_changed_callback(publish_goal))
    try:
        plans = state.runtime.plans
    except AttributeError, RuntimeError:
        plans = None  # A Runtime without plans, such as a test double.
    if plans is not None:
        unsubscribers.append(plans.add_changed_callback(publish))

    def unsubscribe() -> None:
        for remove in unsubscribers:
            remove()

    return unsubscribe


def _unregister_session_title_bridge(state: Any) -> None:
    unsubscribe = state.session_title_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.session_title_bridge_unsubscribe = None


def _register_session_completion_read_bridge(state: Any) -> Any:
    # The tray uses each acknowledged Run id to suppress or dismiss its toast.
    # A read Run's approval request that a restart dropped has been seen, too;
    # reads can commit on a database worker, and the Run manager lives on the loop.
    loop = asyncio.get_running_loop()
    runs = _app_chat_runs(state)

    def read(address: Any, run_id: str) -> None:
        publish_session_changed(state, address, read_run_id=run_id)
        loop.call_soon_threadsafe(runs.forget_unanswered_approval, run_id)

    return state.runtime.chat_sessions.add_completion_read_callback(read)


def _unregister_session_completion_read_bridge(state: Any) -> None:
    unsubscribe = state.session_completion_read_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.session_completion_read_bridge_unsubscribe = None


def _register_cron_change_bridge(state: Any) -> Any:
    """Publish Cron changes, and the failure alerts of jobs that deliver to vBot."""
    cron_service = state.runtime.cron_service

    def publish_failure_alert(alert: Any) -> None:
        state.event_bus.publish(
            CRON_FAILURE_ALERT_EVENT,
            {
                "job_id": alert.job_id,
                "name": alert.name,
                "agent_id": alert.agent_id,
                "project_id": alert.project_id,
                "message": alert.message,
            },
        )

    unsubscribers = [
        cron_service.add_changed_callback(
            lambda: publish_resource_changed(state, RESOURCE_KIND_CRON)
        ),
        cron_service.add_failure_alert_callback(publish_failure_alert),
    ]

    def unsubscribe() -> None:
        for remove in unsubscribers:
            remove()

    return unsubscribe


def _unregister_cron_change_bridge(state: Any) -> None:
    unsubscribe = state.cron_change_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.cron_change_bridge_unsubscribe = None


def _register_calendar_change_bridge(state: Any) -> Any:
    return state.runtime.calendar_service.add_changed_callback(
        lambda: publish_resource_changed(state, RESOURCE_KIND_CALENDAR)
    )


def _unregister_calendar_change_bridge(state: Any) -> None:
    unsubscribe = state.calendar_change_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.calendar_change_bridge_unsubscribe = None


def _register_archive_change_bridge(state: Any) -> Any:
    """Publish every archive entry change, including ones no RPC request made."""
    return state.runtime.archive.add_changed_callback(
        lambda: publish_resource_changed(state, RESOURCE_KIND_ARCHIVE)
    )


def _unregister_archive_change_bridge(state: Any) -> None:
    unsubscribe = state.archive_change_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.archive_change_bridge_unsubscribe = None


def _register_skill_change_bridge(state: Any) -> Any:
    """Publish Skill changes an Agent makes through its Skill authoring Tool."""
    return state.runtime.add_skill_changed_callback(
        lambda: publish_resource_changed(state, RESOURCE_KIND_SKILLS)
    )


def _unregister_skill_change_bridge(state: Any) -> None:
    unsubscribe = state.skill_change_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.skill_change_bridge_unsubscribe = None


def _register_model_catalog_change_bridge(state: Any) -> Any:
    """Publish automatic catalog changes and successful startup restores."""
    return state.runtime.add_model_catalog_changed_callback(
        lambda: publish_resource_changed(state, RESOURCE_KIND_MODELS)
    )


def _unregister_model_catalog_change_bridge(state: Any) -> None:
    unsubscribe = state.model_catalog_change_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.model_catalog_change_bridge_unsubscribe = None


def _unregister_external_status_change_bridge(state: Any) -> None:
    unsubscribe = state.external_status_change_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.external_status_change_bridge_unsubscribe = None


def _register_terminal_change_bridge(state: Any) -> Any:
    return state.runtime.terminal_manager.add_changed_callback(
        lambda terminal_id: publish_resource_changed(
            state, RESOURCE_KIND_TERMINALS, scope={"terminal_id": terminal_id}
        )
    )


def _register_computer_change_bridge(state: Any) -> Any:
    def changed(_computer_id: str, event: str, _data: dict[str, Any]) -> None:
        if event in {
            "connected",
            "disconnected",
            "removed",
            "capabilities_changed",
            "phone_agents_changed",
        }:
            publish_resource_changed(state, RESOURCE_KIND_COMPUTERS)

    return state.runtime.computers.subscribe(changed)


def _unregister_computer_change_bridge(state: Any) -> None:
    unsubscribe = state.computer_change_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.computer_change_bridge_unsubscribe = None


def _unregister_terminal_change_bridge(state: Any) -> None:
    unsubscribe = state.terminal_change_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.terminal_change_bridge_unsubscribe = None


def _register_portal_change_bridge(state: Any) -> Any:
    return state.runtime.portals.subscribe(
        lambda address: publish_resource_changed(
            state, RESOURCE_KIND_PORTALS, scope=session_resource_scope(address)
        )
    )


def _unregister_portal_change_bridge(state: Any) -> None:
    unsubscribe = state.portal_change_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.portal_change_bridge_unsubscribe = None


def _register_command_status_bridge(state: Any) -> Any:
    """Publish each new state of a background command, once per change.

    The state is the command's status and the processes it left running
    after its shell exited. The manager reports a command as it moves to
    the background, so ``running`` reaches accessors before the shell call's
    result that hands it off.
    """
    commands = state.runtime.command_manager
    published: dict[str, tuple[str, tuple[str, ...]]] = {}

    def forward(command_id: str) -> None:
        try:
            report = commands.report(command_id)
        except CommandNotFoundError:
            report = None
        if report is None or not report.background:
            published.pop(command_id, None)
            return
        processes = tuple(f"{process.name} (pid {process.pid})" for process in report.still_running)
        current = (report.status, processes)
        if published.get(command_id) != current:
            published[command_id] = current
            publish_command_status_changed(
                state,
                command_id,
                session_id=report.owner.session_id,
                status=report.status,
                still_running=bool(processes),
                processes=list(processes),
                processes_observed_at=monotonic(),
            )

    return commands.add_changed_callback(forward)


def _unregister_command_status_bridge(state: Any) -> None:
    unsubscribe = state.command_status_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.command_status_bridge_unsubscribe = None


def _register_recall_index_status_bridge(state: Any) -> Any:
    def forward(status: Any) -> None:
        state.activity.set_recall_status(status.to_dict())
        publish_recall_index_status(state, status)

    return state.runtime.recall.add_index_status_listener(forward)


def _unregister_recall_index_status_bridge(state: Any) -> None:
    unsubscribe = state.recall_index_status_bridge_unsubscribe
    if unsubscribe is not None:
        unsubscribe()
    state.recall_index_status_bridge_unsubscribe = None


def _app_chat_runs(state: Any) -> ChatRunManager:
    return cast(ChatRunManager, state.chat_runs)


async def _shutdown_local_catalog_refresh(
    task: asyncio.Task[Any] | None, logger: logging.Logger
) -> None:
    """Cancel the startup catalog-refresh task so shutdown never leaves it orphaned."""
    if task is None:
        return
    try:
        await cancel_and_wait(task)
    except Exception:
        logger.warning("Local model catalog refresh failed during shutdown", exc_info=True)


async def _shutdown_statistics_warmup(task: asyncio.Task[None] | None) -> None:
    """Cancel the optional derived-index warmup during server shutdown."""
    if task is None:
        return
    await cancel_and_wait(task)


async def _shutdown_log_viewer(log_viewer: LogViewer, logger: logging.Logger) -> None:
    try:
        await asyncio.wait_for(log_viewer.aclose(), timeout=1)
    except TimeoutError:
        logger.warning("Timed out while shutting down log viewer")


async def _fire_extension_startup(runtime: Any) -> None:
    fire = getattr(runtime, "fire_extension_startup", None)
    if callable(fire):
        await fire()


async def _shutdown_runtime(runtime: Any) -> bool:
    """Shut the Runtime down; return whether every shutdown step succeeded.

    The Runtime logs each failed step with its name and traceback, so the failure
    is not raised again: uvicorn would log the same traceback a second time.
    """
    aclose = getattr(runtime, "aclose", None)
    try:
        if callable(aclose):
            await aclose()
        else:
            runtime.stop()
    except Exception:
        return False
    return True


async def _shutdown_model_list_refreshes(runtime: Any) -> None:
    """Drain refresh tasks spawned by timed-out model.list requests."""
    await runtime.shutdown_catalog_refreshes()


async def _shutdown_device_flow_engine(engine: Any, logger: logging.Logger) -> None:
    if engine is None:
        return
    aclose = getattr(engine, "aclose", None)
    if not callable(aclose):
        return
    try:
        await asyncio.wait_for(aclose(), timeout=1)
    except TimeoutError:
        logger.warning("Timed out while shutting down OAuth device flow engine")

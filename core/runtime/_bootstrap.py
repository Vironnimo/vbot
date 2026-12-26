"""Construct the service graph inside the Runtime lifecycle owner."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from core.agents.agents import AgentStore
from core.attachments import AttachmentStore
from core.channels import ChannelConfig
from core.channels.himalaya import mailbox_channels
from core.chat import ChatLoop
from core.database import (
    DatabaseError,
    canonical_database_path,
    remove_interrupted_staging,
    retire_core_databases,
)
from core.debug import SpeechDebugStore, protect_retained_debug_artifacts
from core.model_tasks import (
    EmbeddingService,
    ImageService,
    LocalEmbeddingExecutor,
    LocalSpeechExecutor,
    LocalTaskTargetRegistry,
    MusicService,
    SpeechService,
    TaskModelService,
    VideoService,
)
from core.model_tasks.decisions import DecisionService
from core.model_tasks.live import LiveVoiceService
from core.models.models import ModelRegistry
from core.projects.conversion import convert_project_documents
from core.providers.account_catalogs import AccountCatalogs
from core.providers.credentials import ProviderCredentialResolver
from core.providers.providers import ProviderRegistry
from core.providers.runtime import ProviderRuntime
from core.providers.token_store import TokenStore
from core.providers.usage import ProviderUsageService
from core.runtime._bootstrap_chat import bootstrap_chat
from core.runtime._bootstrap_producers import bootstrap_producers
from core.runtime._bootstrap_services import (
    _agent_default_project,
    authorize_recovered_video,
)
from core.runtime._bootstrap_tools import (
    complete_tool_catalog,
    register_builtin_tools,
    register_skill_tools,
)
from core.runtime._configuration import (
    _positive_size_setting,
    _provider_connection_enabled_overrides,
    _resolve_resources_path,
)
from core.runtime._extension_wiring import configure_extensions
from core.runtime._prompt_blocks import _loaded_extension_names
from core.runtime._setup import observe_setup
from core.runtime._shutdown import clean_up_failed_startup
from core.runtime.databases import RETIRED_CANONICAL_DATABASES
from core.runtime.keep_awake import KeepAwakeController
from core.secrets import settle_plaintext_credentials
from core.secrets.agent_secrets import AgentSecrets
from core.secrets.requests import SecretRequests
from core.sessions import ChatSessionManager, SessionAddress
from core.settings.paths import (
    DEFAULT_ATTACHMENT_MAX_SIZE_BYTES,
    DEFAULT_SPEECH_UPLOAD_MAX_SIZE_BYTES,
)
from core.settings.settings import effective_timezone_name
from core.skills.policy import SkillPolicyService
from core.skills.runtime import load_global_skill_registry
from core.statistics import StatisticsIndex
from core.storage.storage import StorageManager
from core.tools import UpdateHandoffs
from core.tools.live import LiveToolHosts
from core.tools.update_plan import SessionPlans
from core.usage import UsageRecorder
from core.utils.version import detect_build_identity

if TYPE_CHECKING:
    from core.runtime.runtime import Runtime


@contextmanager
def bootstrap(
    runtime: Runtime, *, defer_background: bool = False
) -> Iterator[Callable[[], None] | None]:
    """Build the graph around the blocking Channel open, with one failure guard.

    The caller runs the yielded operation inline or on the Runtime pool before
    bootstrap continues. An already started Runtime has no work left.
    """
    runtime._ensure_not_starting()
    runtime._ensure_not_closing()
    if runtime._started:
        runtime._open_log_manager().get_logger("core").debug("Runtime already started — skipping")
        yield None
        return

    runtime._close_task = None
    runtime._starting = True
    try:
        yield from _bootstrap_graph(runtime, defer_background=defer_background)
    finally:
        # A competing start or stop must also stay out of failed-start cleanup.
        runtime._starting = False


def _bootstrap_graph(runtime: Runtime, *, defer_background: bool) -> Iterator[Callable[[], None]]:
    skill_worker: ThreadPoolExecutor | None = None
    try:
        runtime._started_at = datetime.now(UTC)
        runtime._startup_id = str(uuid4())
        runtime._build = build = detect_build_identity()
        resources_path = _resolve_resources_path(runtime.config)

        runtime._storage = StorageManager(config=runtime._config, resources_dir=resources_path)
        storage = runtime._storage
        if storage is None:
            raise RuntimeError("Storage service not available")
        runtime._storage.ensure_directories()
        runtime.logger = runtime._open_log_manager().get_logger("core")
        runtime.logger.debug("Runtime startup initiated")
        protect_retained_debug_artifacts(runtime._storage.data_dir)
        try:
            remove_interrupted_staging(runtime._storage.data_dir)
        except DatabaseError as exc:
            runtime.logger.warning(
                "Staging left by interrupted data-store operations stays until the next start: %s",
                exc,
            )
        # An update's verification start imports plaintext credential files into
        # the Secret Store without touching them, failing the verification when
        # that fails; the first normal start after activation deletes them.
        settle_plaintext_credentials(
            runtime._storage.secrets,
            mode="normal" if runtime.safe_startup_mode is None else runtime.safe_startup_mode,
        )
        if runtime.safe_startup_mode is None:
            # Not in an update's verification start: its rollback needs every
            # database still registered as the pre-update snapshot recorded it.
            try:
                retire_core_databases(runtime._storage.data_dir, RETIRED_CANONICAL_DATABASES)
            except DatabaseError as exc:
                runtime.logger.warning(
                    "Retired databases stay registered until the next start: %s", exc
                )
        settings = runtime._storage.load_settings()
        timezone_name = effective_timezone_name(settings)
        attachment_max_size_bytes = _positive_size_setting(
            runtime.logger,
            settings,
            key="attachment_max_size_bytes",
            default=DEFAULT_ATTACHMENT_MAX_SIZE_BYTES,
        )
        runtime._speech_upload_max_size_bytes = _positive_size_setting(
            runtime.logger,
            settings,
            key="speech_upload_max_size_bytes",
            default=DEFAULT_SPEECH_UPLOAD_MAX_SIZE_BYTES,
        )
        # Keep-awake is applied as soon as Settings are usable so an enabled
        # server holds its power request for the whole lifetime of the process.
        runtime._keep_awake = KeepAwakeController(runtime.logger)
        runtime._keep_awake.set_enabled(settings.get("keep_awake") is True)
        runtime._attachment_store = AttachmentStore(
            runtime._storage.data_dir,
            max_size_bytes=attachment_max_size_bytes,
        )
        data_dir_credentials = runtime._storage.load_environment()
        runtime._fallback_environment = dict(data_dir_credentials)
        custom_providers = runtime._storage.load_custom_providers_settings()

        runtime._providers = ProviderRegistry.load(
            resources_path,
            custom_providers=custom_providers,
            tolerate_invalid=True,
        )
        runtime._token_store = TokenStore(runtime._storage.secrets)

        def session_secrets_reserved(address: SessionAddress) -> bool:
            sessions = runtime._chat_sessions
            return sessions is not None and sessions.archive_ledger.session_secrets_reserved(
                address
            )

        runtime._agent_secrets = AgentSecrets(
            runtime._storage.secrets,
            clock=lambda: datetime.now(UTC),
            credential_names=lambda: tuple(runtime._fallback_environment),
            session_secrets_reserved=session_secrets_reserved,
        )
        runtime._agent_secrets.reload()
        runtime._agent_secrets.set_system_values(data_dir_credentials)
        runtime._secret_requests = SecretRequests(
            runtime._agent_secrets, clock=lambda: datetime.now(UTC)
        )
        runtime._provider_credentials = ProviderCredentialResolver(
            runtime._providers,
            fallback_credentials=data_dir_credentials,
            account_catalogs=AccountCatalogs(
                runtime._storage.layout.artifacts / "provider-model-access"
            ),
            token_store=runtime._token_store,
            enabled_overrides_loader=lambda: _provider_connection_enabled_overrides(
                runtime._storage, runtime.logger
            ),
        )

        # Opens the canonical provider-usage.db in every startup mode, so an
        # update's verification start checks it; only normal startup samples.
        runtime._provider_usage = ProviderUsageService(
            runtime,
            data_root=runtime._storage.data_dir,
            secret_store=runtime._storage.secrets,
            require_history=runtime.safe_startup_mode is not None,
            claude_usage=lambda: (
                runtime._provider_runtime.current_claude_usage()
                if runtime._provider_runtime is not None
                else (None, ())
            ),
        )
        runtime._models = ModelRegistry.load(
            resources_path,
            runtime_models_dir=runtime._storage.layout.models,
            custom_providers=custom_providers,
        )
        # Sessions are a canonical service: it opens and verifies one database
        # before any Agent lifecycle operation can create or validate a Session.
        # Partial startup must close every Session resource in reverse order so a
        # failed start does not leak descriptors or leave a half-open database.
        runtime._chat_sessions = ChatSessionManager(
            runtime._storage.data_dir,
            store_path=runtime._storage.layout.sessions_db_path,
            secrets=runtime._storage.secrets,
            maintain_search=runtime.safe_startup_mode != "verification",
        )
        runtime._agent_secrets.bind_session_generations(runtime._chat_sessions.live_generations())
        runtime._session_plans = SessionPlans(runtime._chat_sessions)
        if runtime.safe_startup_mode == "verification":
            # Only live Project documents are covered by the update's snapshot.
            # An archive may keep an older document until the user restores it.
            from core.automation.conversion import convert_automation_documents

            convert_project_documents(runtime._storage.data_dir)
            convert_automation_documents(runtime._storage.data_dir, sessions=runtime._chat_sessions)
        runtime._attachment_store.collect_session_orphans(runtime._chat_sessions)
        runtime._usage_recorder = UsageRecorder(
            canonical_database_path(runtime._storage.data_dir, "model_usage"),
            pricing_lookup=runtime._models.pricing_for,
            session_source=runtime._chat_sessions,
            allow_unavailable=runtime.safe_startup_mode != "verification",
        )
        runtime._provider_runtime = ProviderRuntime(
            providers=runtime._providers,
            models=runtime._models,
            credentials=runtime._provider_credentials,
            token_store=runtime._token_store,
            storage=runtime._storage,
            resources_path=resources_path,
            logger=runtime.logger,
            custom_providers=custom_providers,
        )
        local_speech = LocalSpeechExecutor(engines_dir=runtime._storage.layout.speech_engines)
        local_embeddings = LocalEmbeddingExecutor(
            engines_dir=runtime._storage.layout.embedding_engines
        )
        runtime._model_tasks = TaskModelService(
            runtime._providers,
            runtime._models,
            runtime._provider_credentials,
            runtime._storage,
            wire_profile_resolver=runtime.wire_profile,
            local_targets=LocalTaskTargetRegistry(
                [*local_speech.targets.descriptors(), *local_embeddings.targets.descriptors()]
            ),
        )
        runtime._speech = SpeechService(
            runtime._model_tasks,
            runtime,
            runtime._storage.data_dir,
            local_executor=local_speech,
            transcription_audio_getter=runtime._storage.load_speech_settings,
            max_input_bytes=runtime._speech_upload_max_size_bytes,
            usage_recorder=runtime._usage_recorder,
            debug_recordings=SpeechDebugStore(
                runtime._storage.data_dir, runtime._storage.load_debug_settings
            ),
        )
        runtime._image = ImageService(
            runtime._model_tasks,
            runtime,
            max_input_bytes=runtime._attachment_store.max_size_bytes,
            usage_recorder=runtime._usage_recorder,
        )
        from core.model_tasks.video_recovery import VideoRecovery

        video_recovery = VideoRecovery(
            runtime,
            partial(authorize_recovered_video, runtime),
            usage_recorder=runtime._usage_recorder,
        )
        runtime._video = VideoService(
            runtime._model_tasks,
            runtime,
            usage_recorder=runtime._usage_recorder,
            recovery=video_recovery,
        )
        runtime._music = MusicService(
            runtime._model_tasks, runtime, usage_recorder=runtime._usage_recorder
        )
        runtime._embeddings = EmbeddingService(
            runtime._model_tasks,
            runtime,
            usage_recorder=runtime._usage_recorder,
            local_executor=local_embeddings,
            secret_masker=lambda: runtime.agent_secrets.masker,
        )
        runtime._decisions = DecisionService(
            runtime._model_tasks, runtime, usage_recorder=runtime._usage_recorder
        )
        # The running Live call each Session's Live Tool calls reach.
        runtime._live_tool_hosts = LiveToolHosts()
        runtime._live_voice = LiveVoiceService(
            runtime._model_tasks,
            runtime,
            hosts=runtime._live_tool_hosts,
            usage_recorder=runtime._usage_recorder,
        )
        # Retained Usage enters the ledger before any Agent lifecycle work or
        # accessor can delete history. It resumes from its persisted cursor, so a
        # normal start reads only entries written since the previous import.
        runtime._usage_recorder.prepare_session_history(
            runtime._chat_sessions, strict=runtime.safe_startup_mode == "verification"
        )
        # One owner of the disposable Statistics index for every reader (RPC
        # reports and Extension group usage); it holds no open resources.
        runtime._statistics_index = StatisticsIndex(runtime._storage.data_dir)
        runtime._agents = AgentStore(
            runtime._storage.data_dir,
            template_dir=resources_path / "workspace-templates",
            defaults_provider=lambda: storage.load_defaults().get("agent", {}),
            sessions=runtime._chat_sessions,
            snapshot_barrier=runtime._snapshot_barrier,
            id_references=partial(_secret_grant_references, runtime._agent_secrets),
        )
        # A Session of an Identity Agent whose creator names no working Project
        # (Channels, Automation, wake word) works in the Agent's default Project.
        runtime._chat_sessions.set_agent_default_project(
            partial(_agent_default_project, runtime._agents)
        )
        # An Identity Agent rename interrupted by the last process ends before any
        # roster read or bootstrap Agent: its Agent-owned half first, its references
        # once their owners exist and before any of them starts.
        pending_rename = runtime._agents.recover_rename()
        # Shell update handoffs are claimable only by this server process; files
        # claimed by earlier processes are retained for one update's lifetime.
        runtime._update_handoffs = UpdateHandoffs(runtime._storage.data_dir)
        runtime._update_handoffs.remove_expired_files()
        register_builtin_tools(runtime)
        configure_extensions(runtime, resources_path, settings)
        # Skills load after extensions: a loaded extension may bundle its own skills
        # under ``<extension>/skills/``, which ``_global_roots`` folds into the
        # global pool, so the extension layer must be in place first.
        runtime._skill_policy = SkillPolicyService(runtime._storage, agents=runtime._agents)
        # Prepare and verify the immutable Skill package alongside the remaining
        # service construction; its filesystem must settle before publication.
        skill_worker = ThreadPoolExecutor(1, thread_name_prefix="startup-skills")
        loading_skills = skill_worker.submit(
            load_global_skill_registry,
            storage=runtime._storage,
            resources_path=resources_path,
            settings=settings,
            fallback_environment=data_dir_credentials,
            extensions=runtime._extensions,
            disabled_packages=runtime._skill_policy.load().disabled_packages,
            logger=runtime.logger,
            reset_documentation_cache=True,
        )
        register_skill_tools(runtime, resources_path)

        def mailboxes(agent_id: str) -> tuple[ChannelConfig, ...]:
            service = runtime._channel_service
            return mailbox_channels(service.list_channels(), agent_id) if service else ()

        fresh_instance = bootstrap_chat(
            runtime, resources_path, loading_skills, mailboxes, ChatLoop
        )
        yield from bootstrap_producers(runtime, settings, timezone_name, pending_rename)
        complete_tool_catalog(
            runtime, build=build, fresh_instance=fresh_instance, mailboxes=mailboxes
        )

        runtime._startup_summary = _summarize_startup(runtime)
        runtime._started = True
        observe_setup(runtime, actor="startup")
        # Measurement only observes; safe modes are measured like normal serving.
        runtime._start_performance_service()
        if runtime.safe_startup_mode is None and runtime._operational_producers == "enabled":
            runtime._start_provider_usage_service()
            runtime._start_recall_indexing()
            runtime._start_archive_retention()
            runtime._chat_sessions.start_space_reclaim()
            runtime._start_scratch_areas()
            runtime._start_librarian()
        if not defer_background:
            runtime.start_background()
        runtime.logger.debug("Runtime started (%s)", runtime._startup_summary.describe())
        if runtime.safe_startup_mode is None and runtime._operational_producers == "enabled":
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                # Install accepted inputs before Cron/Channel tasks receive their first turn.
                assert runtime._chat_loop is not None
                assert runtime._auto_resume is not None
                assert runtime._subagent_coordinator is not None
                runtime._chat_loop.prepare_accessor_inputs()
                runtime._auto_resume.coordinate_answer_recovery(
                    runtime._subagent_coordinator.start_answer_recovery
                )
    except asyncio.CancelledError as cancellation:
        startup_error: BaseException = cancellation
    except Exception as error:
        _log_startup_failure(runtime)
        startup_error = error
    else:
        return
    finally:
        if skill_worker is not None:
            skill_worker.shutdown(wait=True)
    # Outside the handler, a failed cleanup step's log entry does not repeat the
    # startup traceback as its context.
    clean_up_failed_startup(runtime)
    raise startup_error


def _log_startup_failure(runtime: Runtime) -> None:
    """Record a failed startup with its traceback before cleanup closes logging.

    Mark the reported exception so the server's uvicorn log proxy does not
    repeat its traceback after cleanup restores the host logging pipeline.
    A missing data root is never created just to hold the log.
    """
    if not runtime._data_dir.exists():
        return
    with suppress(Exception):
        runtime._open_log_manager().get_logger("core").exception("Runtime startup failed")
        error = sys.exception()
        if error is not None:
            object.__setattr__(error, "_vbot_startup_failure_logged", True)


@dataclass(frozen=True)
class RuntimeStartupSummary:
    """What a Runtime served when its startup finished."""

    tools: int
    skills: int
    usable_providers: int
    providers: int
    usable_connections: int
    connections: int
    extensions: int
    keep_awake: bool

    def describe(self) -> str:
        """Return the summary as ``key=value`` log fields."""
        return (
            f"tools={self.tools} skills={self.skills}"
            f" providers={self.usable_providers}/{self.providers}"
            f" connections={self.usable_connections}/{self.connections}"
            f" extensions={self.extensions} keep_awake={'on' if self.keep_awake else 'off'}"
        )


def _summarize_startup(runtime: Runtime) -> RuntimeStartupSummary:
    providers = runtime._providers
    provider_credentials = runtime._provider_credentials
    provider_ids: list[str] = []
    usable_provider_count = 0
    total_connection_count = 0
    usable_connection_count = 0

    if providers is not None and provider_credentials is not None:
        provider_credentials = provider_credentials.snapshot_connection_settings()
        provider_ids = providers.list_ids()
        for provider_id in provider_ids:
            provider_is_usable = False
            for connection in providers.get(provider_id).connections:
                total_connection_count += 1
                if provider_credentials.is_usable(provider_id, f"{provider_id}:{connection.id}"):
                    usable_connection_count += 1
                    provider_is_usable = True
            if provider_is_usable:
                usable_provider_count += 1

    return RuntimeStartupSummary(
        tools=len(runtime._tools.list_tools()) if runtime._tools is not None else 0,
        skills=len(runtime._skills.list_all()) if runtime._skills is not None else 0,
        usable_providers=usable_provider_count,
        providers=len(provider_ids),
        usable_connections=usable_connection_count,
        connections=total_connection_count,
        extensions=len(_loaded_extension_names(runtime._extensions)),
        keep_awake=runtime._keep_awake is not None and runtime._keep_awake.active,
    )


class _LoopService(Protocol):
    def start(self) -> object: ...


def start_event_loop_service(service: _LoopService | None, unavailable: str) -> None:
    """Start one producer only when bootstrap runs inside a serving Event Loop."""
    if service is None:
        raise RuntimeError(unavailable)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    service.start()


def _secret_grant_references(secrets: AgentSecrets, agent_id: str) -> tuple[str, ...]:
    """The Agent Secret grants a new Identity Agent ``agent_id`` would inherit."""
    return tuple(f"secret:{secret.name}" for secret in secrets.naming_identity_agent(agent_id))

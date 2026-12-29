"""Runtime start, stop, close, failed-start cleanup, logging, and lifetime-owned services."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from collections.abc import AsyncIterator
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override
from unittest.mock import AsyncMock, Mock

import pytest

import core.runtime._bootstrap as bootstrap_module
import core.runtime._bootstrap_services as bootstrap_services
import core.runtime._shutdown as shutdown_module
from core.automation import CronService
from core.automation import _cron_claims as cron_claims
from core.automation.cron import CronStorageError
from core.chat import ChatMessage
from core.database import DatabaseUnavailableError, canonical_database_path, create_data_snapshot
from core.debug import DebugTraceStore
from core.debug import store as debug_store
from core.model_tasks import SpeechService
from core.performance import PerformanceService
from core.performance.performance import reset_for_tests
from core.projects import PROJECT_FORMAT_VERSION
from core.providers.accounts import ConnectionRef
from core.providers.errors import ProviderError, ProviderStreamingUnsupportedError
from core.providers.providers import ProviderRegistry
from core.providers.usage import ProviderUsageService
from core.runs import Run, RunStatus
from core.runtime._recall import RecallIntegration
from core.runtime.databases import canonical_database_specs
from core.runtime.keep_awake import KeepAwakeController
from core.runtime.runtime import Runtime
from core.sessions import SESSION_GOAL_META_KEY, ChatSessionManager, SessionAddress
from core.statistics.index import StatisticsIndex
from core.storage.layout import DataDirectoryLayout
from core.storage.storage import StorageManager
from core.storage.temp_files import TemporaryFileManager
from core.tools._command_checkpoint import CommandCheckpoints
from core.tools.command_manager import CommandManager
from core.tools.terminal_manager import TerminalManager, TerminalManagerError
from core.tools.update_handoff import HANDOFF_DIRECTORY, UPDATE_HANDOFF_FILE_RETENTION
from core.usage import UsageRecorder
from core.utils.config import Config
from tests.core.sessions.history_fixtures import seed_history
from tests.core.usage.usage_test_support import read_ledger

# Service accessors that exist only while the Runtime is started.
_STARTED_SERVICES = (
    "storage",
    "agents",
    "provider_credentials",
    "providers",
    "models",
    "tools",
    "update_handoffs",
    "terminal_manager",
    "command_manager",
    "scratch_areas",
    "skills",
    "chat_sessions",
    "system_prompts",
    "embeddings",
    "live_voice",
    "speech",
    "cron_service",
    "provider_usage",
    "performance",
)


def _assert_not_started(runtime: Runtime) -> None:
    for name in _STARTED_SERVICES:
        with pytest.raises(RuntimeError, match="Runtime not started"):
            getattr(runtime, name)


def test_runtime_rejects_unknown_safe_startup_modes(config: Config) -> None:
    with pytest.raises(ValueError, match="safe_startup_mode must be verification, test, or None"):
        Runtime(config, safe_startup_mode="production")  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "isolated", [False, True], ids=["verification", "catalog-without-producers"]
)
async def test_startup_policy_keeps_catalog_loading_separate_from_producers(
    config: Config, monkeypatch: pytest.MonkeyPatch, isolated: bool
) -> None:
    from core.extensions import ExtensionRegistry

    if isolated:
        monkeypatch.setenv("HASS_TOKEN", "test-catalog-only-token")
    else:
        monkeypatch.setattr(
            ExtensionRegistry,
            "load",
            Mock(side_effect=AssertionError("safe startup must not load executable extensions")),
        )
    recovery = AsyncMock()
    monkeypatch.setattr(CommandCheckpoints, "recover", recovery)
    # Both safe modes suppress Extension loading and command recovery.
    runtime = Runtime(
        config,
        safe_startup_mode=None if isolated else "verification",
        operational_producers="disabled" if isolated else "enabled",
    )
    if isolated:
        monkeypatch.setattr(
            runtime, "_start_terminal_manager", Mock(side_effect=AssertionError("terminal"))
        )
        monkeypatch.setattr(CommandManager, "start", Mock(side_effect=AssertionError("commands")))
        monkeypatch.setattr(
            TemporaryFileManager, "start", Mock(side_effect=AssertionError("temporary files"))
        )
    for name in (
        "_start_channel_service",
        "_start_cron_service",
        "_start_provider_usage_service",
        "_start_archive_retention",
        "_start_scratch_areas",
        "_start_config_backups",
        "_start_recall_indexing",
        "_start_librarian",
    ):
        monkeypatch.setattr(runtime, name, Mock(side_effect=AssertionError(name)))
    monkeypatch.setattr(
        ChatSessionManager, "start_space_reclaim", Mock(side_effect=AssertionError("space reclaim"))
    )

    reset_for_tests()
    runtime.start()
    try:
        extensions = runtime.extensions
        assert extensions is not None
        assert extensions.diagnostics() == []
        if isolated:
            names = {tool.name for tool in runtime.tools.list_tools()}
            assert {
                "ha_list_entities",
                "ha_get_state",
                "ha_list_services",
                "ha_call_service",
            } <= names
            assert any(
                block["id"] == "extension:mcp_guidance"
                for block in runtime.system_prompts.list_blocks()
            )
            runtime.activate_bootstrap()
            assert runtime.cron_service.startup._activation_task is None
        # The passive performance monitor still observes the Event Loop.
        performance = runtime.performance
        assert performance.monitoring
    finally:
        await runtime.aclose()
        reset_for_tests()
    assert not performance.monitoring
    recovery.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_verification_leaves_restart_recovery_for_the_serving_runtime(
    initialized_runtime_config: Config,
) -> None:
    config = initialized_runtime_config
    sessions = ChatSessionManager(config.data_dir, maintain_search=False)
    try:
        goal = sessions.create(
            "main", metadata={SESSION_GOAL_META_KEY: {"objective": "finish", "status": "active"}}
        )
        goal.start_run("run_goal").append(ChatMessage.user("finish"))
        waiting = sessions.create("main")
        run = Run(run_id="run_waiting", agent_id="main", session_id=waiting.id)
        waiting.start_run(run.id)
        await sessions.record_approval_wait(
            run,
            "approval_waiting",
            {"tool_call_id": "call", "tool_name": "bash", "requirements": [], "ancestors": []},
        )
    finally:
        sessions.close()

    verification = Runtime(config, safe_startup_mode="verification")
    verification.start()
    await verification.aclose()

    runtime = Runtime(config)
    runtime.start()
    try:
        metadata = runtime.chat_sessions.get_metadata(goal.address)
        assert metadata[SESSION_GOAL_META_KEY]["status"] == "active"
        unanswered = runtime.chat_run_manager.approvals_snapshot()["unanswered"]
        assert [request["id"] for request in unanswered] == ["approval_waiting"]
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_start_modes_split_staging_cleanup_conversion_and_database_release(
    config: Config,
) -> None:
    from core.database import (
        create_update_snapshot,
        open_database,
        read_marker,
        restore_update_snapshot,
        snapshot_root,
        write_bootstrap_marker,
    )
    from core.runtime.databases import RETIRED_CANONICAL_DATABASES
    from core.sessions import (
        ARCHIVE_KIND_PROJECT,
        ARCHIVE_TREE_PROJECT,
        ArchiveScope,
        ArchiveTree,
    )
    from tests.core.database.database_test_support import notes_spec

    data_dir = config.data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    write_bootstrap_marker(data_dir)
    for name in RETIRED_CANONICAL_DATABASES:
        open_database(notes_spec(data_dir, name=name)).close()
    killed = snapshot_root(data_dir) / ".20260101T000000Z-deadbeef.4242.partial"

    def registered() -> set[str]:
        marker = read_marker(data_dir)
        assert marker is not None
        return set(marker.databases)

    def older_project(project_id: str) -> Path:
        path = data_dir / "projects" / project_id / "project.json"
        path.parent.mkdir(parents=True)
        document = {"format_version": 1, "project_id": project_id, "cwd": str(data_dir)}
        path.write_text(json.dumps({**document, "allowed_tools": []}), encoding="utf-8")
        return path

    def version(path: Path) -> object:
        return json.loads(path.read_text(encoding="utf-8"))["format_version"]

    converted = older_project("converted")
    sessions = ChatSessionManager(data_dir)
    try:

        def trees(entry_id: str) -> tuple[ArchiveTree, ...]:
            return (ArchiveTree(f"archive/entries/{entry_id}/project", ARCHIVE_TREE_PROJECT),)

        ledger = sessions.archive_ledger
        entry = ledger.begin(
            ARCHIVE_KIND_PROJECT,
            subject_id="archived",
            project_id="archived",
            facts={"payload_format": 1},
            trees=trees,
        )
        ledger.commit_scope(entry.entry_key, ArchiveScope(project_id="archived"))
        archived = data_dir / trees(entry.entry_id)[0].path / "project.json"
        archived.parent.parent.mkdir(parents=True)
        older_project("archived").parent.rename(archived.parent)
    finally:
        sessions.close()
    archived_bytes = archived.read_bytes()
    snapshot = create_update_snapshot(data_dir, operation_id="verification-test")
    assert snapshot is not None
    killed.mkdir(parents=True)
    # An update's verification start keeps them: its rollback needs every registration.
    # It converts older live documents; what a killed snapshot left goes at every start.
    verification = Runtime(config, safe_startup_mode="verification")
    verification.start()
    await verification.aclose()
    assert not killed.exists()
    assert set(RETIRED_CANONICAL_DATABASES) <= registered()
    assert version(converted) == PROJECT_FORMAT_VERSION
    assert archived.read_bytes() == archived_bytes
    restore_update_snapshot(data_dir, snapshot)
    assert version(converted) == 1
    assert archived.read_bytes() == archived_bytes

    # Normal startup never converts.
    unconverted = older_project("unconverted")
    runtime = Runtime(config)
    runtime.start()
    await runtime.aclose()
    assert not set(RETIRED_CANONICAL_DATABASES) & registered()
    assert version(unconverted) == 1
    for name in RETIRED_CANONICAL_DATABASES:
        assert not canonical_database_path(data_dir, name).exists()


@pytest.mark.asyncio
async def test_runtime_runs_persist_through_the_shared_manager_without_data_snapshots(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.database import snapshots

    def reject_snapshot(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("normal Runtime operation must not create a data snapshot")

    monkeypatch.setattr(snapshots, "create_data_snapshot", reject_snapshot)
    # Run persistence must not depend on how the chat loops are constructed.
    monkeypatch.setattr(bootstrap_module, "ChatLoop", Mock())
    runtime = Runtime(config)
    runtime.start()
    try:
        session = runtime.chat_sessions.create("main")
        session.append(ChatMessage.user("normal Runtime write"))

        async def execute(run: Run) -> ChatMessage:
            answer = ChatMessage.assistant(model="test", content="persisted")
            await session.for_run(run.id).append_async(answer)
            return answer

        run = await runtime.chat_run_manager.start(session.address, execute)
        await run.wait()

        assert run.events[-1].payload["history_persisted"] is True
        result = session.load_run_result(run_id=run.id)
        assert result is not None
        assert result.assistant is not None
        assert result.assistant.content == "persisted"
        summary = session.find_run_summary(run_id=run.id)
        assert summary is not None
        assert summary.status == "completed"
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_runtime_registers_local_speech_and_closes_its_executor(config: Config) -> None:
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    speech = runtime.speech
    try:
        targets = runtime.model_tasks.list_targets("speech_to_text")
        assert {target.id for target in targets if target.kind == "local"} == {
            "local/qwen3-asr-1.7b",
            "local/qwen3-asr-0.6b",
            "local/parakeet",
            "local/nemotron3.5-asr",
        }
        tts = runtime.model_tasks.list_targets("text_to_speech")
        assert {target.id for target in tts if target.kind == "local"} == {
            "local/qwen3-tts-1.7b",
            "local/qwen3-tts-0.6b",
            "local/chatterbox",
        }
        assert (
            speech.local_setup_for("local/chatterbox").directory
            == runtime.storage.layout.speech_engines / "chatterbox"
        )
        runtime.model_tasks.update(
            {"speech_to_text": {"target": "local/parakeet", "options": {"device": "cpu"}}}
        )
        assert runtime.model_tasks.binding_for("speech_to_text").target == "local/parakeet"
        assert not any(model["loaded"] for model in speech.local_memory_status()["models"])
    finally:
        await runtime.aclose()
    assert speech._local_executor._closed  # noqa: SLF001 - no public closed state.


def test_runtime_start_is_idempotent_and_restart_rebuilds_services(config: Config) -> None:
    # Stopping a Runtime that never started is a no-op.
    Runtime(config).stop()

    runtime = Runtime(config)
    runtime.start()
    started = {
        name: getattr(runtime, name) for name in ("providers", "models", "storage", "agents")
    }
    runtime.start()
    assert {name: getattr(runtime, name) for name in started} == started
    # Started outside an Event Loop, the performance monitor stays off.
    assert not runtime.performance.monitoring
    runtime.agents.create("coder", "Coder Agent")
    asyncio.run(runtime.archive.archive_agent("main"))

    runtime.stop()
    _assert_not_started(runtime)
    runtime.stop()
    # Closing an already stopped Runtime is safe too; it can still start again.
    asyncio.run(runtime.aclose())
    _assert_not_started(runtime)

    runtime.start()
    try:
        assert runtime.storage is not started["storage"]
        assert "openai" in runtime.providers.list_ids()
        # Persisted Agents survive a restart; no default main Agent is added.
        agents = runtime.agents.list()
        assert [agent.id for agent in agents] == ["coder"]
    finally:
        runtime.stop()


def test_service_access_requires_a_started_runtime_and_is_read_only(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = Runtime(config)

    _assert_not_started(runtime)
    assert runtime.extensions is None
    for call in (
        lambda: runtime.get_adapter(ConnectionRef("openai", "openai:api-key")),
        lambda: runtime.get_model("openai", "gpt-5.2"),
        lambda: runtime.has_provider_credentials("openai"),
        lambda: runtime.get_provider_credentials("openai"),
    ):
        with pytest.raises(RuntimeError):
            call()
    monkeypatch.setattr(runtime, "_started", True)
    with pytest.raises(RuntimeError, match="Provider registry not available"):
        _ = runtime.providers
    with pytest.raises(AttributeError, match="has no setter"):
        runtime.providers = object()  # type: ignore[misc]
    runtime.stop()
    with pytest.raises(RuntimeError, match="Runtime not started"):
        _ = runtime.providers


def test_runtime_start_removes_only_expired_update_handoff_tickets(config: Config) -> None:
    tickets = config.data_dir / HANDOFF_DIRECTORY
    tickets.mkdir(parents=True)
    expired = tickets / "expired.json"
    recent = tickets / "recent.json"
    for path in (expired, recent):
        path.write_text("{}", encoding="utf-8")
    old = time.time() - UPDATE_HANDOFF_FILE_RETENTION.total_seconds() - 60
    os.utime(expired, (old, old))
    runtime = Runtime(config, safe_startup_mode="test")

    runtime.start()
    runtime.stop()

    assert not expired.exists()
    assert recent.exists()


def _clear_provider_credential_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave exactly one API-key Connection usable so the inventory counts are exact."""
    resources_path = Path(__file__).resolve().parents[3] / "resources"
    provider_registry = ProviderRegistry.load(resources_path)
    seeded_credential_key: str | None = None
    for provider_id in provider_registry.list_ids():
        for connection in provider_registry.get(provider_id).connections:
            credential_key = connection.auth.credential_key
            if not credential_key:
                continue
            monkeypatch.delenv(credential_key, raising=False)
            if seeded_credential_key is None and connection.type == "api_key":
                seeded_credential_key = credential_key
    assert seeded_credential_key is not None
    monkeypatch.setenv(seeded_credential_key, "test-startup-credential")


def _expected_provider_counts(runtime: Runtime) -> tuple[int, int, int, int]:
    provider_ids = runtime.providers.list_ids()
    usable_provider_count = 0
    total_connection_count = 0
    usable_connection_count = 0
    for provider_id in provider_ids:
        provider_is_usable = False
        for connection in runtime.providers.get(provider_id).connections:
            total_connection_count += 1
            if runtime.provider_credentials.is_usable(
                provider_id, f"{provider_id}:{connection.id}"
            ):
                usable_connection_count += 1
                provider_is_usable = True
        usable_provider_count += provider_is_usable
    assert 0 < usable_connection_count < total_connection_count
    return (
        usable_provider_count,
        len(provider_ids),
        usable_connection_count,
        total_connection_count,
    )


def test_runtime_summarizes_its_startup_and_logs_to_the_managed_daily_file(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_provider_credential_environment(monkeypatch)
    # An explicit data directory wins over another instance's, as for Storage.
    monkeypatch.setenv("VBOT_DATA_DIR", str(tmp_path / "other-instance"))
    config = Config(data_dir=config.data_dir)
    broken_skill_dir = config.data_dir / "extra-skills" / "broken"
    broken_skill_dir.mkdir(parents=True)
    broken_skill_dir.joinpath("SKILL.md").write_text(
        "---\nname: broken\ndescription: Has unsupported vBot requirements.\n"
        "metadata:\n  vbot:\n    requirements:\n      provider: missing\n---\n\n# Broken\n",
        encoding="utf-8",
    )
    config.data_dir.joinpath("settings.json").write_text(
        json.dumps(
            {"format_version": 1, "skill_directories": [str(config.data_dir / "extra-skills")]}
        ),
        encoding="utf-8",
    )
    runtime = Runtime(config)

    runtime.start()
    assert isinstance(runtime.logger, logging.Logger)
    summary = runtime.startup_summary
    # The server's start line reports these counts.
    assert (
        summary.usable_providers,
        summary.providers,
        summary.usable_connections,
        summary.connections,
    ) == _expected_provider_counts(runtime)
    assert (summary.tools, summary.skills) == (
        len(runtime.tools.list_tools()),
        len(runtime.skills.list_all()),
    )
    runtime.stop()

    log_files = list((config.data_dir / "logs").iterdir())
    assert len(log_files) == 1
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}\.log", log_files[0].name)
    contents = log_files[0].read_text(encoding="utf-8")
    assert "[WARN] vbot.core - Loaded skills with " in contents
    assert " invalid skill directories; see vbot.skills warnings for details" in contents


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "method"),
    [
        # Before the Runtime logger exists; nothing else has started yet.
        (StorageManager, "ensure_directories"),
        # With logging, keep-awake, speech, and host process owners started.
        (Runtime, "_start_terminal_manager"),
        # The last startup step, after the performance monitor began.
        (Runtime, "_start_provider_usage_service"),
    ],
)
async def test_failed_start_logs_once_releases_started_resources_and_can_retry(
    config: Config, monkeypatch: pytest.MonkeyPatch, owner: type, method: str
) -> None:
    released: list[str] = []
    performance_threads: list[threading.Thread | None] = []
    # One cleanup step fails once; the later steps still release their resources.
    cleanup_failures = {"keep_awake": OSError("cleanup sentinel")}

    def record(target: type, name: str, label: str) -> None:
        original = getattr(target, name)

        def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            released.append(label)
            if isinstance(self, PerformanceService):
                performance_threads.append(self._monitor._thread)  # noqa: SLF001
            result = original(self, *args, **kwargs)
            if label in cleanup_failures:
                raise cleanup_failures.pop(label)
            return result

        monkeypatch.setattr(target, name, wrapper)

    record(TemporaryFileManager, "stop", "temporary_files")
    record(KeepAwakeController, "close", "keep_awake")
    record(SpeechService, "close", "speech")
    record(TerminalManager, "stop", "terminal_manager")
    record(CommandManager, "close", "command_manager")
    record(PerformanceService, "stop", "performance")
    record(RecallIntegration, "close", "recall")
    record(StatisticsIndex, "close", "statistics_index")
    failure = RuntimeError("startup sentinel")
    runtime = Runtime(config)

    def clean_up(failed: Runtime) -> None:
        with pytest.raises(RuntimeError, match="Runtime is starting"):
            failed.stop()
        shutdown_module.clean_up_failed_startup(failed)

    with monkeypatch.context() as patch:
        patch.setattr(bootstrap_module, "clean_up_failed_startup", clean_up)
        patch.setattr(owner, method, Mock(side_effect=failure))
        with pytest.raises(RuntimeError) as caught:
            runtime.start()
    cleanup_failures.clear()

    assert caught.value is failure
    _assert_not_started(runtime)
    started = {"temporary_files", "keep_awake", "speech"}
    started |= {"recall", "statistics_index"}
    expected = {
        "ensure_directories": set(),
        "_start_terminal_manager": started,
        "_start_provider_usage_service": started
        | {"terminal_manager", "command_manager", "performance"},
    }[method]
    assert expected <= set(released)
    if "performance" in expected:
        assert performance_threads and all(
            thread is not None and not thread.is_alive() for thread in performance_threads
        )
    log_file = next((config.data_dir / "logs").iterdir())
    logging.getLogger("vbot.core").warning("written after cleanup")
    contents = log_file.read_text(encoding="utf-8")
    assert contents.count("[ERROR] vbot.core - Runtime startup failed") == 1
    assert contents.count("RuntimeError: startup sentinel") == 1
    # A failing cleanup step is logged with its step but never replaces the startup error.
    cleanup_failed = int("keep_awake" in expected)
    assert contents.count("Runtime shutdown step failed (step=keep_awake)") == cleanup_failed
    assert contents.count("OSError: cleanup sentinel") == cleanup_failed
    assert contents.count("Traceback (most recent call last):") == 1 + cleanup_failed
    # Cleanup closed the managed handlers after the failure was recorded.
    assert "written after cleanup" not in contents

    if method == "_start_provider_usage_service":
        # The same Runtime can retry, even after its last startup step failed.
        runtime.start()
        try:
            assert runtime.agents.list()
        finally:
            await runtime.aclose()


def test_runtime_failed_start_never_creates_a_missing_data_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Config(data_dir=tmp_path / "fresh")
    monkeypatch.setattr(
        StorageManager, "ensure_directories", Mock(side_effect=RuntimeError("startup sentinel"))
    )

    with pytest.raises(RuntimeError, match="startup sentinel"):
        Runtime(config).start()

    # A root created only for the log would lack the Session bootstrap marker.
    assert not config.data_dir.exists()


def test_runtime_start_survives_corrupt_optional_configuration(
    tmp_path: Path, config: Config
) -> None:
    resources_dir = tmp_path / "resources"
    providers_dir = resources_dir / "providers"
    models_dir = resources_dir / "models"
    providers_dir.mkdir(parents=True)
    models_dir.mkdir(parents=True)
    providers_dir.joinpath("broken.json").write_text('{"id":', encoding="utf-8")
    models_dir.joinpath("broken.json").write_text('{"provider_id":', encoding="utf-8")
    models_dir.joinpath("healthy.json").write_text(
        json.dumps(
            {
                "provider_id": "healthy",
                "models": {
                    "model-a": {
                        "name": "Healthy Model",
                        "capabilities": {
                            "vision": False,
                            "tools": True,
                            "json_mode": False,
                            "reasoning": {"supported": False},
                        },
                        "context_window": 32000,
                        "max_output_tokens": 4096,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    config.data_dir.joinpath(".env").write_bytes(b"\xff")
    config._data["RESOURCES_PATH"] = str(resources_dir)  # noqa: SLF001
    runtime = Runtime(config)

    runtime.start()
    try:
        assert runtime.models.get("healthy", "model-a").name == "Healthy Model"
        assert runtime.providers.list_ids() == []
        assert runtime.agents.list()
    finally:
        runtime.stop()


@pytest.mark.asyncio
async def test_loop_started_runtime_survives_corrupt_agent_and_automation_state(
    config: Config,
) -> None:
    data_dir = config.data_dir
    seed_cron = CronService(cast(Any, SimpleNamespace()), data_dir)
    once = await seed_cron.create_job(
        agent_id="main",
        prompt="Once prompt",
        schedule_type="once",
        run_at="2099-01-01T00:00:00+00:00",
    )
    claim_path = cron_claims.path_for(seed_cron._once_fire_claims_dir, once.id)  # noqa: SLF001
    claim_path.parent.mkdir(parents=True, exist_ok=True)
    claim_path.write_text("{", encoding="utf-8")
    (data_dir / "agents" / "main").mkdir(parents=True)
    (data_dir / "agents" / "main" / "agent.json").write_text(
        json.dumps({"name": "Missing id"}), encoding="utf-8"
    )
    (data_dir / "settings.json").write_text(
        json.dumps({"format_version": 1, "compaction": {"enabled": "yes"}}), encoding="utf-8"
    )
    runtime = Runtime(config)

    runtime.start()
    try:
        # The serving lifespan activates Bootstrap; a degraded store skips it.
        runtime.activate_bootstrap()
        assert [agent.id for agent in runtime.agents.list()] == ["main-2"]
        # Only the once job with the unreadable claim is held; Cron stays available.
        await runtime.cron_service.start()
        assert [job.id for job in runtime.cron_service.list_jobs()] == [once.id]
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_loop_started_runtime_leaves_a_corrupt_cron_store_untouched(
    config: Config,
) -> None:
    jobs_path = config.data_dir / "cron" / "jobs.json"
    jobs_path.parent.mkdir(parents=True)
    jobs_path.write_text("{", encoding="utf-8")
    runtime = Runtime(config)

    runtime.start()
    try:
        assert [agent.id for agent in runtime.agents.list()] == ["main"]
        await runtime.cron_service.start()
        assert runtime.cron_service.list_jobs() == []
        async with runtime.automation_references.lock:
            with pytest.raises(CronStorageError):
                await runtime.archive.archive_agent("main")
            with pytest.raises(CronStorageError):
                await runtime.rename_agent("main", "other")
        assert [agent.id for agent in runtime.agents.list()] == ["main"]
        assert not (config.data_dir / "agents" / "rename-pending.json").exists()
    finally:
        await runtime.aclose()
    assert jobs_path.read_text(encoding="utf-8") == "{"


@pytest.mark.asyncio
async def test_runtime_loads_and_reloads_custom_provider_settings_in_place(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = StorageManager(config.data_dir)
    settings = {
        "name": "Local AI",
        "adapter": "openai_compatible",
        "base_url": "http://127.0.0.1:8080/v1",
        "auth": "none",
        "models": {"chat-model": {"capabilities": {}}},
    }
    storage.save_custom_provider_settings("local-ai", settings)
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        retire = Mock(wraps=runtime._provider_operations().retire_http_transports)
        monkeypatch.setattr(runtime._provider_operations(), "retire_http_transports", retire)
        providers = runtime.providers
        models = runtime.models
        assert providers.get("local-ai").custom is True
        assert models.get("local-ai", "chat-model").name == "chat-model"

        storage.save_custom_provider_settings(
            "local-ai",
            {
                **settings,
                "name": "Renamed",
                "models": {"chat-model": {"name": "Renamed Model", "capabilities": {}}},
            },
        )
        runtime.reload_custom_providers()

        assert runtime.providers is providers
        assert runtime.models is models
        assert providers.get("local-ai").name == "Renamed"
        assert models.get("local-ai", "chat-model").name == "Renamed Model"
        retire.assert_called_once_with()

        # Once the Provider is live, neither cancellation of the publisher nor
        # cancellation of a later waiter may strand its Models and wire profiles.
        storage.save_custom_provider_settings("local-ai", settings)
        entered, release = asyncio.Event(), asyncio.Event()
        reload_models = models.reload_async

        async def held_reload(*args: Any, **kwargs: Any) -> bool:
            entered.set()
            await release.wait()
            return await reload_models(*args, **kwargs)

        monkeypatch.setattr(models, "reload_async", held_reload)
        publishing = asyncio.create_task(runtime.reload_custom_providers_async())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert providers.get("local-ai").name == "Local AI"
            waiting = asyncio.create_task(runtime.reload_custom_providers_async(), eager_start=True)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            publishing.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await publishing
        finally:
            release.set()
            await asyncio.gather(publishing, return_exceptions=True)
        assert models.get("local-ai", "chat-model").name == "chat-model"
        assert retire.call_count == 2

        # A synchronous read that outlives its Runtime cannot revive a deleted
        # Provider in the replacement registries.
        loop = asyncio.get_running_loop()
        reading, resume = asyncio.Event(), threading.Event()

        def held_read() -> dict[str, dict[str, Any]]:
            snapshot = storage.load_custom_providers_settings()
            loop.call_soon_threadsafe(reading.set)
            assert resume.wait(timeout=10)
            return snapshot

        monkeypatch.setattr(runtime.storage, "load_custom_providers_settings", held_read)
        stale = asyncio.create_task(asyncio.to_thread(runtime.reload_custom_providers))
        try:
            await asyncio.wait_for(reading.wait(), 5)
            runtime.stop()
            storage.delete_custom_provider_settings("local-ai")
            runtime.start()
        finally:
            resume.set()
            await stale
        assert "local-ai" not in runtime.providers.list_ids()
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_loop_started_runtime_owns_background_services_until_aclose(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Sample the Run gauges at once instead of on the one-second production cadence.
    monkeypatch.setattr(
        bootstrap_services,
        "PerformanceService",
        partial(PerformanceService, sample_interval_s=0.0, monitor_interval_s=0.01),
    )
    reset_for_tests()
    runtime = Runtime(config)
    runtime.start()
    try:
        terminal_lifecycle = runtime.terminal_manager._lifecycle  # noqa: SLF001
        temporary_files = runtime.storage.temporary_files
        scratch_areas = runtime.scratch_areas
        command_sweeper = runtime.command_manager._sweeper  # noqa: SLF001
        sweepers = [
            manager._sweeper_task  # noqa: SLF001 - lifecycle resource under test.
            for manager in (terminal_lifecycle, temporary_files, scratch_areas)
        ] + [command_sweeper]
        assert all(task is not None and not task.done() for task in sweepers)
        assert isinstance(runtime.cron_service, CronService)
        provider_usage = runtime.provider_usage
        assert isinstance(provider_usage, ProviderUsageService)
        database = provider_usage.history_database
        assert database is not None
        assert database.path == canonical_database_path(config.data_dir, "provider_usage")
        assert database in runtime.canonical_databases()

        performance = runtime.performance
        watchdog = performance._monitor._thread  # noqa: SLF001 - lifecycle resource under test.
        assert performance.monitoring
        performance.start_recording()
        while "runs.queued" not in (await performance.snapshot())["gauges"]:
            await asyncio.sleep(0.01)
        recording = await performance.stop_recording()
        gauges = (await performance.snapshot())["gauges"]
    finally:
        await runtime.aclose()
        reset_for_tests()

    assert Path(recording["trace_path"]).parent == DataDirectoryLayout(config.data_dir).performance
    assert gauges["runs.active"] == 0 and gauges["runs.queued"] == 0
    assert not performance.monitoring
    assert watchdog is not None and not watchdog.is_alive()
    assert terminal_lifecycle._sweeper_task is None  # noqa: SLF001
    assert command_sweeper is not None and command_sweeper.done()
    assert temporary_files._sweeper_task is None  # noqa: SLF001
    assert scratch_areas._sweeper_task is None  # noqa: SLF001
    assert database.is_closed()
    assert runtime.canonical_databases() == ()
    _assert_not_started(runtime)

    # A deferred ready callback cannot resurrect the backup schedule after close.
    backups = Mock()
    monkeypatch.setattr(runtime, "_start_config_backups", backups)
    runtime.start_background()
    backups.assert_not_called()


@pytest.mark.asyncio
async def test_aclose_cancels_work_and_persists_handed_off_traces(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = Runtime(config)
    runtime.start()
    run_started = asyncio.Event()
    background_started = asyncio.Event()
    background_count = 0

    async def execute(_run: Run) -> str:
        run_started.set()
        await asyncio.Event().wait()
        return "unreachable"

    async def background_work() -> None:
        nonlocal background_count
        background_count += 1
        if background_count == 2:
            background_started.set()
        await asyncio.Event().wait()

    run = await runtime.chat_run_manager.start(
        SessionAddress(project_id=None, agent_id="main", session_id="shutdown-tracked"), execute
    )
    title_task = asyncio.create_task(background_work())
    reflection_task = asyncio.create_task(background_work())
    title_service = runtime._session_title_service  # noqa: SLF001
    reflection_service = runtime._reflection_service  # noqa: SLF001
    assert title_service is not None and reflection_service is not None
    title_service._background_tasks.add(title_task)  # noqa: SLF001
    reflection_service._background_tasks.add(reflection_task)  # noqa: SLF001
    await run_started.wait()
    await background_started.wait()

    # Hand off a Debug trace whose file write stays blocked until aclose drains traces.
    store = DebugTraceStore(runtime.storage.data_dir, trace_limit=10)
    trace_id = "00000000000040008000000000000001"
    trace_path = store.get_data_dir() / "traces" / f"{trace_id}.json"
    write_entered = threading.Event()
    release_write = threading.Event()
    write = debug_store.atomic_write_text

    def blocked_write(path: Path, text: str, **options: Any) -> None:
        write_entered.set()
        release_write.wait(timeout=10)
        write(path, text, **options)

    drain_entered = asyncio.Event()
    trace_written_when_drained: list[bool] = []
    drain = shutdown_module.drain_debug_traces

    async def observed_drain() -> None:
        drain_entered.set()
        await drain()
        trace_written_when_drained.append(trace_path.is_file())

    monkeypatch.setattr(debug_store, "atomic_write_text", blocked_write)
    monkeypatch.setattr(shutdown_module, "drain_debug_traces", observed_drain)
    assert store.save_trace_in_background(
        trace_id,
        lambda: {
            "trace_id": trace_id,
            "type": "provider_request",
            "timestamp": "2026-12-01T10:00:00Z",
        },
    )
    try:
        assert await asyncio.to_thread(write_entered.wait, 5)
        closing = asyncio.create_task(runtime.aclose())
        await drain_entered.wait()
        # A synchronous stop cannot join the drain or close its live databases.
        with pytest.raises(RuntimeError, match="Runtime is closing"):
            runtime.stop()
        assert runtime.canonical_databases()
    finally:
        release_write.set()
        await runtime.aclose()
    await closing

    assert trace_written_when_drained == [True]
    assert run.status == RunStatus.CANCELLED
    assert title_task.cancelled()
    assert reflection_task.cancelled()
    assert runtime.chat_runs is None


@pytest.mark.asyncio
async def test_shutdown_keeps_shell_review_live_until_runs_cancel(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.chat import ChatMessage
    from tests.core.extensions.extension_test_support import tool_context
    from tests.core.runtime.runtime_test_support import write_extension

    write_extension(
        config.data_dir,
        "reviewer",
        "def register(api):\n"
        "    def review(context, *, request): raise AssertionError('inactive reviewer ran')\n"
        "    api.register_shell_reviewer(review, active=lambda: False)\n",
    )
    runtime = Runtime(config)
    runtime.start()
    runs = runtime.chat_run_manager
    session = runtime.chat_sessions.create("main")
    registry = runtime.extensions
    assert registry is not None
    reviewer = registry.registration_identity("reviewer")
    draining = asyncio.Event()
    reviewed = asyncio.Event()
    decisions: list[bool] = []

    async def review(command: str) -> bool:
        return await registry.review_shell(
            tool_context("bash", config.data_dir),
            {"command": command},
            command=command,
            shell="bash",
            cwd=config.data_dir,
            environment={},
        )

    async def execute(run: Run) -> str:
        try:
            await session.for_run(run.id).append_async(ChatMessage.user("continue"))
            await draining.wait()
            # Both calls reach the review gate during shutdown, before Run cancellation.
            decisions.extend(await asyncio.gather(review("pwd"), review("ls")))
        finally:
            reviewed.set()
        try:
            await asyncio.Event().wait()
        finally:
            _ = runtime.system_prompts
            assert registry.is_registration_current(reviewer)
        return "unreachable"

    drain_runs = runs.aclose

    async def drain_after_review() -> None:
        draining.set()
        await reviewed.wait()
        await drain_runs()

    monkeypatch.setattr(runs, "aclose", drain_after_review)
    run = await runs.start(session.address, execute)
    await runtime.aclose()
    assert decisions == [True, True]
    assert run.status == RunStatus.CANCELLED
    assert run.cancel_reason == "shutdown"
    assert not registry.is_registration_current(reviewer)
    sessions = ChatSessionManager(config.data_dir, maintain_search=False)
    try:
        snapshot = sessions.claim_auto_resume_candidates(enabled=True, max_age_seconds=1800)
        assert [c.run_id for c in snapshot.candidates] == [run.id]
    finally:
        sessions.close()


@pytest.mark.asyncio
async def test_runtime_shutdown_stops_subagent_forwarding_before_cancelling_runs(
    config: Config, caplog: pytest.LogCaptureFixture
) -> None:
    from core.runs import RunAdmission, RunKind
    from core.subagents.links import link_session

    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        parent = runtime.chat_sessions.create("main", session_id="parent-shutdown")
        child = runtime.chat_sessions.create("main", session_id="child-shutdown")
        parent_address = SessionAddress(project_id=None, agent_id="main", session_id=parent.id)
        child_address = SessionAddress(project_id=None, agent_id="main", session_id=child.id)
        link_session(
            runtime.chat_sessions,
            child_address,
            subagent_id="sa_shutdown",
            parent=parent_address,
            run_id="run_parent",
            tool_call_id=None,
            tool_call_index=None,
        )
        run_started = asyncio.Event()

        async def execute(_run: Any) -> str:
            run_started.set()
            await asyncio.Event().wait()
            return "unreachable"

        run = await runtime.chat_run_manager.start(
            child_address,
            execute,
            admission=RunAdmission(
                run_kind=RunKind.SUBAGENT,
                expected_session_generation_id=child.generation_id,
            ),
        )
        await run_started.wait()
        coordinator = runtime._subagent_coordinator  # noqa: SLF001
        assert coordinator is not None
        activity_path: str | None = None
        for _ in range(100):
            children = await coordinator.subagents(parent_address)
            activity_path = next(
                (state.activity_file for state in children if state.session == child_address), None
            )
            if activity_path is not None:
                break
            await asyncio.sleep(0.01)
        assert activity_path is not None

        with caplog.at_level(logging.WARNING, logger="vbot.subagents"):
            await runtime.aclose()
    finally:
        await runtime.aclose()

    assert run.status == RunStatus.CANCELLED
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "cancelled" in Path(activity_path).read_text(encoding="utf-8").lower()


@pytest.mark.parametrize("async_close", [False, True])
def test_shutdown_callbacks_cannot_restart_or_close_the_same_runtime(
    config: Config, monkeypatch: pytest.MonkeyPatch, async_close: bool
) -> None:
    runtime = Runtime(config)
    released = Mock()

    def close() -> None:
        with pytest.raises(RuntimeError):
            runtime.stop()
        with pytest.raises(RuntimeError):
            runtime.start()
        with pytest.raises(RuntimeError):
            asyncio.run(runtime.aclose())

    async def aclose() -> None:
        with pytest.raises(RuntimeError):
            await runtime.aclose()

    monkeypatch.setattr(runtime, "_speech", SimpleNamespace(close=close, aclose=aclose))
    monkeypatch.setattr(runtime, "_keep_awake", SimpleNamespace(close=released))
    monkeypatch.setattr(shutdown_module, "drain_debug_traces", AsyncMock())
    if async_close:
        asyncio.run(runtime.aclose())
    else:
        runtime.stop()
    released.assert_called_once_with()
    runtime.stop()


# Every shutdown step in dependency order, named after the recording services below.
_ASYNC_SHUTDOWN = (
    "extension_runtime.quiesce",
    "provider_usage.astop",
    "subagent_activity.close_forwarding",
    "session_activity.aclose",
    "channels.aclose",
    "cron.aclose",
    "archive_retention.aclose",
    "session_space_reclaim.aclose",
    "video_collection.aclose",
    "triggers.stop_completion_workers",
    "reflection.aclose",
    "librarian.aclose",
    "session_titles.aclose",
    "chat_runs.aclose",
    "commands.shutdown",
    "triggers.aclose",
    "extension_runtime.aclose",
    "extension_services.close",
    "extension_databases.aclose",
    "subagent_activity.drain_activity",
    "video.aclose",
    "speech.aclose",
    "provider_usage.aclose",
    "provider_runtime.shutdown_catalog_refreshes",
    "provider_runtime.aclose_transports",
    "provider_tokens.close",
    "debug_traces.aclose",
    "provider_runtime.close_wire_observations",
    "performance.aclose",
    "commands.aclose",
    "terminals.aclose",
    "computers.aclose",
    "keep_awake.close",
    "scratch_areas.aclose",
    "temporary_files.aclose",
    "channels.close",
    "recall.aclose",
    "statistics_index.aclose",
    "model_usage.aclose",
    "projects.close",
    "sessions.close",
    "logging.close",
)
# Synchronous shutdown closes Extensions immediately and skips asynchronous drains.
_SYNC_SHUTDOWN = (
    "extensions.fire_shutdown_blocking",
    "extension_services.close",
    "extension_databases.close",
    "provider_usage.stop",
    "channels.stop",
    "cron.stop",
    "archive_retention.stop",
    "librarian.stop",
    "speech.close",
    "provider_usage.close",
    "provider_runtime.cancel_catalog_refreshes",
    "provider_runtime.abort_transports",
    "provider_tokens.close",
    "provider_runtime.close_wire_observations",
    "performance.stop",
    "commands.close",
    "terminals.stop",
    "computers.close",
    "keep_awake.close",
    "scratch_areas.stop",
    "temporary_files.stop",
    "channels.close",
    "recall.close",
    "statistics_index.close",
    "model_usage.close",
    "projects.close",
    "sessions.close",
    "logging.close",
)


def _recording_service(
    label: str, *, events: list[object], failures: dict[str, BaseException]
) -> SimpleNamespace:
    """A fake service whose shutdown calls record themselves; a failing one raises."""

    def call(method: str) -> None:
        events.append(f"{label}.{method}")
        if label in failures:
            raise failures[label]

    async def acall(method: str) -> None:
        call(method)

    return SimpleNamespace(
        stop=partial(call, "stop"),
        close=partial(call, "close"),
        fire_shutdown_blocking=partial(call, "fire_shutdown_blocking"),
        aclose=partial(acall, "aclose"),
        quiesce=partial(acall, "quiesce"),
        stop_completion_workers=partial(acall, "stop_completion_workers"),
        astop=partial(acall, "astop"),
        fire_shutdown=partial(acall, "fire_shutdown"),
        close_forwarding=partial(acall, "close_forwarding"),
        drain_activity=partial(acall, "drain_activity"),
        shutdown=partial(acall, "shutdown"),
        cancel_catalog_refreshes=partial(call, "cancel_catalog_refreshes"),
        shutdown_catalog_refreshes=partial(acall, "shutdown_catalog_refreshes"),
        abort_transports=partial(call, "abort_transports"),
        aclose_transports=partial(acall, "aclose_transports"),
        close_wire_observations=partial(call, "close_wire_observations"),
    )


class _ShutdownFailureLog(logging.Handler):
    """Record each logged shutdown failure as ``(step, error)`` among the service calls."""

    def __init__(self, events: list[object]) -> None:
        super().__init__(logging.ERROR)
        self._events = events

    @override
    def emit(self, record: logging.LogRecord) -> None:
        error = record.exc_info[1] if record.exc_info else None
        self._events.append((*cast(tuple[object, ...], record.args), error))


@pytest.mark.asyncio
@pytest.mark.parametrize("async_close", [False, True])
@pytest.mark.parametrize(
    "failing",
    [
        {"speech": RuntimeError},
        {"terminals": TerminalManagerError},
        {
            "extension_services": RuntimeError,
            "extension_databases": OSError,
            "terminals": TerminalManagerError,
        },
        {"speech": asyncio.CancelledError},
        {"logging": asyncio.CancelledError},
        {"shutdown_log": OSError},
    ],
    ids=[
        "one-early-step",
        "terminal-trees",
        "several-steps",
        "cancelled-step",
        "cancelled-logging",
        "shutdown-log",
    ],
)
async def test_runtime_shutdown_runs_every_step_before_reporting_failures(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    async_close: bool,
    failing: dict[str, type[BaseException]],
) -> None:
    failures = {label: error_type(f"{label} failed") for label, error_type in failing.items()}
    events: list[object] = []
    service = partial(_recording_service, events=events, failures=failures)
    runtime = Runtime(config)
    if "shutdown_log" in failures:
        runtime.logger = Mock(debug=Mock(side_effect=failures["shutdown_log"]))
    fakes: dict[str, object] = {
        "_token_store": service("provider_tokens"),
        "_extension_host_factory": SimpleNamespace(
            databases=service("extension_databases"),
            close_services=service("extension_services").close,
        ),
        "_storage": SimpleNamespace(temporary_files=service("temporary_files")),
    }
    for attribute, label in (
        ("_extension_runtime", "extension_runtime"),
        ("_extensions", "extensions"),
        ("_session_activity", "session_activity"),
        ("_channel_service", "channels"),
        ("_cron_service", "cron"),
        ("_archive", "archive_retention"),
        ("_trigger_service", "triggers"),
        ("_reflection_service", "reflection"),
        ("_librarian_service", "librarian"),
        ("_session_title_service", "session_titles"),
        ("_chat_run_manager", "chat_runs"),
        ("_subagent_coordinator", "subagent_activity"),
        ("_video", "video"),
        ("_speech", "speech"),
        ("_provider_usage", "provider_usage"),
        ("_provider_runtime", "provider_runtime"),
        ("_performance", "performance"),
        ("_command_manager", "commands"),
        ("_terminal_manager", "terminals"),
        ("_computers", "computers"),
        ("_keep_awake", "keep_awake"),
        ("_scratch_areas", "scratch_areas"),
        ("_recall", "recall"),
        ("_statistics_index", "statistics_index"),
        ("_usage_recorder", "model_usage"),
        ("_projects", "projects"),
        ("_chat_sessions", "sessions"),
        ("_log_manager", "logging"),
    ):
        service_stub = service(label)
        if attribute == "_video":
            service_stub.recovery = SimpleNamespace(close=service("video_collection").aclose)
        if attribute == "_chat_sessions":
            service_stub.stop_space_reclaim = service("session_space_reclaim").aclose
        fakes[attribute] = service_stub
    for attribute, fake in fakes.items():
        setattr(runtime, attribute, fake)
    monkeypatch.setattr(shutdown_module, "drain_debug_traces", service("debug_traces").aclose)
    errors = [failure for failure in failures.values() if isinstance(failure, Exception)]
    raised_type = (
        ExceptionGroup if len(failures) > 1 else (type(errors[0]) if errors else RuntimeError)
    )
    failure_log = _ShutdownFailureLog(events)
    core_logger = logging.getLogger("vbot.core")
    core_logger.addHandler(failure_log)
    try:
        with pytest.raises(raised_type) as raised:
            if async_close:
                await runtime.aclose()
            else:
                runtime.stop()
    finally:
        core_logger.removeHandler(failure_log)

    # An already-cancelled child is a failed step too. Independent services still close.
    expected: list[object] = []
    if "shutdown_log" in failures:
        expected.append(("shutdown_log", failures["shutdown_log"]))
    for call in _ASYNC_SHUTDOWN if async_close else _SYNC_SHUTDOWN:
        expected.append(call)
        failure = failures.get(label := call.partition(".")[0])
        if failure is not None:
            expected.append((label, failure))
    assert events == expected
    if not errors:
        assert raised.value.__cause__ is next(iter(failures.values()))
    elif len(errors) == 1:
        assert raised.value is errors[0]
    else:
        assert isinstance(raised.value, ExceptionGroup)
        assert list(raised.value.exceptions) == errors
    _assert_not_started(runtime)
    assert runtime.canonical_databases() == ()

    events.clear()
    if async_close:
        # A later close reports the same outcome without running any step again.
        with pytest.raises(type(raised.value)) as again:
            await runtime.aclose()
        assert again.value is raised.value
    else:
        runtime.stop()
    assert events == []


@pytest.mark.asyncio
async def test_runtime_imports_history_and_registers_canonical_accounting(config: Config) -> None:
    specs = {spec.name: spec for spec in canonical_database_specs(config.data_dir)}
    assert specs["provider_usage"].path == config.data_dir / "provider-usage.db"
    assert specs["provider_usage"].profile == "canonical"
    verified_specs = {
        spec.name: spec for spec in canonical_database_specs(config.data_dir, verify_search=True)
    }
    assert specs.keys() == verified_specs.keys()
    assert specs["sessions"].path == config.data_dir / "sessions.db"
    assert specs["channels"].path == config.data_dir / "channels.db"
    assert all(verified_specs[name].path == spec.path for name, spec in specs.items())
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        session = runtime.chat_sessions.create("legacy")
        seed_history(
            session,
            [ChatMessage.assistant(model="p/m", content="legacy", usage={"input_tokens": 6})],
        )
        await runtime.chat_sessions.archive(session.address)
    finally:
        await runtime.aclose()
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    recorder = runtime.usage_recorder
    try:
        records = read_ledger(recorder)[1]
        assert len(records) == 1
        assert records[0].usage["input_tokens"] == 6
        assert recorder.database in runtime.canonical_databases()
        assert specs["model_usage"].path == recorder.database.path
        assert specs["model_usage"].profile == "canonical"
    finally:
        await runtime.aclose()
    assert recorder.database.is_closed()
    assert runtime.canonical_databases() == ()


@pytest.mark.asyncio
async def test_runtime_preserves_accounting_evidence_while_usage_is_unavailable(
    config: Config,
) -> None:
    path = config.data_dir / "model-usage.db"
    UsageRecorder(path).close()
    offline = path.rename(path.with_suffix(".offline"))
    with pytest.raises(DatabaseUnavailableError):
        Runtime(config, safe_startup_mode="verification").start()

    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        session = runtime.chat_sessions.create("main")
        seed_history(
            session,
            [ChatMessage.assistant(model="p/m", content="legacy", usage={"input_tokens": 6})],
        )
        with pytest.raises(DatabaseUnavailableError):
            await runtime.usage_recorder.start(kind="chat", model="p/m")
        with pytest.raises(DatabaseUnavailableError):
            runtime.chat_sessions.delete(session.address)
        assert runtime.chat_sessions.exists(session.address)
        handles = runtime.canonical_databases()
        assert {handle.name for handle in handles} >= {"sessions", "channels"}
        assert (
            create_data_snapshot(
                config.data_dir, databases=handles, reason="test", barrier=runtime.snapshot_barrier
            )
            is None
        )
        assert not path.exists()
    finally:
        await runtime.aclose()
    offline.rename(path)
    runtime.start()
    try:
        runtime.chat_sessions.delete(session.address)
        assert [
            record.usage["input_tokens"] for record in read_ledger(runtime.usage_recorder)[1]
        ] == [6]
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_extension_sampling_records_usage_before_returning(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    recorder = runtime.usage_recorder
    shutdown = SimpleNamespace(begins_mid_call=False, fails_after_usage=False)
    tool_delta: dict[str, Any] = {}
    try:
        private_value = "test-owned-sampling-value"
        sampling_secret = runtime.agent_secrets.create(
            name="SAMPLING",
            kind="token",
            values={"value": private_value},
            actor="user",
            agents=["agent"],
        )

        async def stream(*_args: object, **_kwargs: object) -> AsyncIterator[dict[str, object]]:
            assert private_value not in repr((_args, _kwargs))
            assert "UNAVAILABLE_KEY" not in repr((_args, _kwargs))
            if shutdown.begins_mid_call:
                runtime._started = False  # noqa: SLF001 - shutdown begins mid-call.
            yield {"type": "content_delta", "text": "sample"}
            yield {"type": "usage", "input_tokens": 10, "output_tokens": 2}
            if shutdown.fails_after_usage:
                raise ProviderError("stream dropped", retryable=True)
            if tool_delta:
                yield tool_delta
            yield {"type": "finish", "reason": "tool_calls" if tool_delta else "stop"}

        request_contexts: list[dict[str, Any]] = []

        def request_context_kwargs(**kwargs: Any) -> dict[str, Any]:
            request_contexts.append(kwargs)
            return {}

        adapter = SimpleNamespace(
            stream=stream,
            request_context_kwargs=request_context_kwargs,
            aclose=AsyncMock(),
        )
        monkeypatch.setattr(runtime, "get_adapter", lambda _: adapter)
        monkeypatch.setattr(
            runtime, "_extension_tool_agent", lambda _: SimpleNamespace(temperature=0)
        )
        monkeypatch.setattr(
            "core.chat.model_resolution.resolve_agent_model_target",
            lambda *args: ("p", "m", "p:api"),
        )
        context = SimpleNamespace(
            agent_id="agent",
            session_id="session",
            subagent_session=False,
            project_id=None,
            run_id="run",
            execution_owner=SimpleNamespace(extension="fixture", group_id="group"),
        )
        # A request that fails keeps the Usage reported before it failed.
        shutdown.fails_after_usage = True
        with pytest.raises(ProviderError):
            await runtime._sample_extension(  # noqa: SLF001 - Extension sampling seam.
                context, {"messages": [], "max_tokens": 100}
            )
        record = read_ledger(recorder)[1][-1]
        assert (record.status, record.usage["input_tokens"]) == ("failed", 10)
        shutdown.fails_after_usage = False
        tool_delta.update(
            type="tool_call_delta", name_delta="sample_tool", id="t", arguments_delta="{}"
        )
        sample_request = {
            "messages": [{"role": "user", "content": private_value}],
            "max_tokens": 100,
            "tools": [{"name": "sample_tool", "description": private_value}],
            "stop_sequences": [private_value, "{{secret:UNAVAILABLE_KEY}}"],
        }
        # External sampling clients can execute every returned call, even a
        # native proposal whose name coincides with an advertised sampling Tool.
        tool_delta["rejection"] = {
            "code": "tool_unavailable",
            "message": "Blocked",
            "fingerprint": "hash",
        }
        with pytest.raises(ProviderError, match="unavailable Tool"):
            await runtime._sample_extension(context, sample_request)
        assert read_ledger(recorder)[1][-1].status == "failed"
        del tool_delta["rejection"]
        restrictions: list[dict[str, Any]] = [{"tools": []}, {"tool_choice": "none"}]
        for restriction in restrictions:
            with pytest.raises(ProviderError, match="unavailable Tool"):
                await runtime._sample_extension(context, {**sample_request, **restriction})
        # The second call withdraws readiness mid-call, as a beginning shutdown does.
        for begins_mid_call in (False, True):
            shutdown.begins_mid_call = begins_mid_call
            result = await runtime._sample_extension(  # noqa: SLF001 - Extension sampling seam.
                context, sample_request
            )
            assert result["model"] == "p/m"
            assert result["tool_calls"][0]["name"] == "sample_tool"
            record = read_ledger(recorder)[1][-1]
            assert record.kind == "extension_sampling"
            assert record.usage["input_tokens"] == 10
            assert record.run_id == "run"
            assert record.owner_name == "fixture"
        assert len(read_ledger(recorder)[1]) == 6
        assert adapter.aclose.await_count == 6
        assert (
            request_contexts
            == [
                {
                    "agent_id": "agent",
                    "session_id": "session",
                    "project_id": None,
                    "request_kind": "utility",
                }
            ]
            * 6
        )

        async def refused(*args: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
            assert "{{secret:SAMPLING}}" in repr((args, kwargs))
            runtime.agent_secrets.delete(sampling_secret.id, actor="user")
            raise ProviderStreamingUnsupportedError("no stream")
            yield  # pragma: no cover - make this a refused stream

        async def completed(*args: Any, **kwargs: Any) -> dict[str, Any]:
            assert "SAMPLING" not in repr((args, kwargs))
            assert private_value not in repr((args, kwargs))
            return {"content": "{{secret:SAMPLING}}"}

        adapter.stream = refused
        runtime._started = True  # Restore the test shutdown flag for a fresh request.
        adapter.send = completed
        adapter.normalize_response = lambda response, **_: response
        shutdown.begins_mid_call = False
        response = await runtime._sample_extension(context, sample_request)
        assert response["content"] == "[redacted]"
    finally:
        await runtime.aclose()

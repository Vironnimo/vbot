"""Settings changes refresh the complete live Runtime graph."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from core.runtime import Runtime, SettingsChangeEffects
from core.sessions import ArchiveEntryFilter
from core.utils.config import Config
from tests.core.runtime.runtime_test_support import (
    CAPABILITY_EXT_SOURCE,
    dispatch_tool,
    write_extension,
    write_settings,
    write_skill,
)


def test_extension_change_also_applies_recall_and_skill_changes(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_extension(config.data_dir, "capabilities_ext", CAPABILITY_EXT_SOURCE)
    write_settings(
        config.data_dir,
        {"extensions": {"disabled": []}, "recall": {"backend": "ext_recall"}},
    )
    runtime = Runtime(config)
    runtime.start()
    try:
        recall_reload = Mock(wraps=runtime.reload_recall_backend)
        monkeypatch.setattr(runtime, "reload_recall_backend", recall_reload)

        def change(*, enable: bool) -> None:
            """Disable (surgical path) or re-enable (full reload) the Extension."""
            previous = runtime.storage.load_settings()
            skill_root = tmp_path / f"skills-enable-{enable}"
            write_skill(skill_root, f"new-skill-{enable}", "Test newly configured directory.")
            runtime.storage.update_settings_sections(
                {
                    "extensions": {"disabled": [] if enable else ["capabilities_ext"]},
                    "recall": {"backend": "ext_recall" if enable else "sqlite_fts"},
                    "skills": {"directories": [str(skill_root)]},
                }
            )
            recall_reload.reset_mock()

            effects = asyncio.run(
                runtime.apply_settings_change(previous, runtime.storage.load_settings())
            )

            assert effects == SettingsChangeEffects(commands_changed=True, skills_changed=True)
            assert (runtime.recall_backend.__class__.__name__ == "ExtBackend") is enable
            assert ("ext_echo" in {tool.name for tool in runtime.tools.list_tools()}) is enable
            skills = {skill.name for skill in runtime.skills_for(None).list_all()}
            assert f"new-skill-{enable}" in skills
            # The full Extension reload uses its injected Recall callback; only
            # surgical disable needs the independent Settings-driven refresh.
            assert recall_reload.call_count == (0 if enable else 1)

        change(enable=False)
        change(enable=True)
    finally:
        runtime.stop()


_NO_EFFECTS: dict[str, Any] = {
    "extension_reloads": 0,
    "disabled_changes": [],
    "skills_reloads": 0,
    "recall_reloads": 0,
    "keep_awake_reloads": 0,
    "timezone_reloads": 0,
    "speech_preloads": [],
    "transcription_binding_changes": 0,
    "embedding_binding_changes": 0,
    "retention_changes": 0,
    "config_changes": [],
    "commands_changed": False,
    "skills_changed": False,
    "agents_changed": False,
    "setup_observations": 0,
}
_SKILLS: dict[str, Any] = {"skill_directories": ["~/extra-skills"]}
_RECALL: dict[str, Any] = {"recall": {"backend": "sqlite_fts"}}


def _extensions(*disabled: str, config: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"extensions": {"disabled": list(disabled), "config": config or {}}}


@pytest.mark.parametrize(
    ("previous", "current", "refresh_sections", "expected"),
    [
        pytest.param({}, {}, (), {}, id="unchanged"),
        pytest.param(
            {**_extensions(" one ", "one"), "extension_directories": None},
            {**_extensions("one"), "extension_directories": []},
            (),
            {},
            id="same-effective-extension-settings",
        ),
        pytest.param({}, {"web_search": {"provider": "searxng"}}, (), {}, id="unrelated"),
        pytest.param(
            {},
            {"extension_directories": ["~/extra-extensions"]},
            (),
            {"extension_reloads": 1, "commands_changed": True, "skills_changed": True},
            id="extension-directories",
        ),
        pytest.param(
            {},
            _SKILLS,
            (),
            {"skills_reloads": 1, "skills_changed": True},
            id="skill-directories",
        ),
        # An explicit section save refreshes even when its values are unchanged.
        pytest.param(
            {}, {}, ("skills",), {"skills_reloads": 1, "skills_changed": True}, id="skills-resave"
        ),
        pytest.param({}, _RECALL, (), {"recall_reloads": 1}, id="recall"),
        pytest.param({}, {}, ("recall",), {"recall_reloads": 1}, id="recall-resave"),
        # Disabling takes the surgical path, which refreshes Skills itself but
        # not an independently changed Recall selection.
        pytest.param(
            {},
            _extensions(" one "),
            (),
            {"disabled_changes": [{"one"}], "commands_changed": True, "skills_changed": True},
            id="disable",
        ),
        pytest.param(
            {},
            {**_extensions("one"), **_SKILLS, **_RECALL},
            (),
            {
                "disabled_changes": [{"one"}],
                "recall_reloads": 1,
                "commands_changed": True,
                "skills_changed": True,
            },
            id="disable-with-skills-and-recall",
        ),
        # Enabling any name rebuilds the whole Extension layer, which applies
        # the complete disabled set and refreshes Skills and Recall itself.
        pytest.param(
            _extensions("one"),
            _extensions(),
            (),
            {"extension_reloads": 1, "commands_changed": True, "skills_changed": True},
            id="enable",
        ),
        pytest.param(
            _extensions("one"),
            {**_extensions("two"), **_SKILLS, **_RECALL},
            ("skills", "recall"),
            {"extension_reloads": 1, "commands_changed": True, "skills_changed": True},
            id="enable-and-disable-with-skills-and-recall",
        ),
        # Live config readers see the write, and idle owners receive a callback.
        pytest.param(
            _extensions("one"),
            _extensions("one", config={"two": {"url": "http://y"}}),
            (),
            {"config_changes": [("two", {}, {"url": "http://y"})]},
            id="config-only",
        ),
        pytest.param(
            _extensions(config={"two": {"options": [1]}}),
            _extensions(config={"two": {"options": [True]}}),
            (),
            {"config_changes": [("two", {"options": [1]}, {"options": [True]})]},
            id="config-number-to-boolean",
        ),
        pytest.param(
            _extensions(config={"two": {"options": [1]}}),
            _extensions(config={"two": {"options": [1.0]}}),
            (),
            {},
            id="config-same-numeric-value",
        ),
        # Raw Settings accept null as the default empty disabled set.
        pytest.param({"extensions": {"disabled": None}}, _extensions(), (), {}, id="null-disabled"),
        pytest.param({}, {"keep_awake": True}, (), {"keep_awake_reloads": 1}, id="keep-awake"),
        pytest.param(
            {}, {"timezone": "America/New_York"}, (), {"timezone_reloads": 1}, id="timezone"
        ),
        # A changed speech binding may ask for its local model to preload; an
        # unchanged one is not loaded again.
        pytest.param(
            {"model_tasks": {"speech_to_text": {"target": "local/parakeet"}}},
            {
                "model_tasks": {
                    "speech_to_text": {"target": "local/parakeet"},
                    "text_to_speech": {"target": "local/chatterbox"},
                }
            },
            (),
            {"speech_preloads": [["text_to_speech"]]},
            id="speech-binding",
        ),
        *[
            pytest.param(
                {"model_tasks": {"speech_to_text": {"target": "local/parakeet"}}},
                {"model_tasks": {"speech_to_text": binding}} if binding else {},
                (),
                {
                    "transcription_binding_changes": 1,
                    "speech_preloads": [["speech_to_text"]],
                },
                id=f"stt-{name}",
            )
            for name, binding in (
                ("local-switch", {"target": "local/nemotron3.5-asr"}),
                ("provider-switch", {"target": "openrouter/whisper"}),
                ("clear", None),
            )
        ],
        # A new embedding binding is indexed for without waiting for the backoff.
        pytest.param(
            {},
            {"model_tasks": {"text_embedding": {"target": "openrouter/embed"}}},
            (),
            {"embedding_binding_changes": 1},
            id="text-embedding-binding",
        ),
        *[
            pytest.param(
                {"model_tasks": {task: {"target": "local/model", "options": {"value": 1}}}},
                {"model_tasks": {task: {"target": "local/model", "options": {"value": True}}}},
                (),
                effects,
                id=f"{task}-option-number-to-boolean",
            )
            for task, effects in (
                ("text_embedding", {"embedding_binding_changes": 1}),
                (
                    "speech_to_text",
                    {
                        "transcription_binding_changes": 1,
                        "speech_preloads": [["speech_to_text"]],
                    },
                ),
            )
        ],
        # Shared Agent defaults, the default Permission Rules among them, are
        # read on every resolve; accessors showing an Agent read it again.
        pytest.param(
            {"defaults": {"agent": {"model": "openai/gpt-5.2"}}},
            {
                "defaults": {
                    "agent": {"model": "openai/gpt-5.2", "permission_rules": {"write": "scratch"}}
                }
            },
            (),
            {"agents_changed": True, "setup_observations": 1},
            id="agent-defaults",
        ),
        # A changed retention period wakes the archive's retention sweep.
        pytest.param(
            {}, {"archive": {"retention_days": 14}}, (), {"retention_changes": 1}, id="retention"
        ),
    ],
)
def test_settings_changes_refresh_only_their_live_services(
    monkeypatch: pytest.MonkeyPatch,
    previous: dict[str, Any],
    current: dict[str, Any],
    refresh_sections: tuple[str, ...],
    expected: dict[str, Any],
) -> None:
    # This decision table replaces every live service below. Exercise the public
    # coordinator against that wiring without starting unrelated databases.
    shared_runtime = Mock(spec=Runtime)
    shared_runtime._startup_id = "settings-fixture"
    shared_runtime._started = True
    shared_runtime.extensions.records.return_value = []
    shared_runtime.extensions.fire_config_change = AsyncMock()
    shared_runtime.chat_sessions.run_async = AsyncMock()
    extension_reload = AsyncMock()
    disabled_change = AsyncMock()
    skills_reload = AsyncMock()
    recall_reload = Mock()
    keep_awake_reload = Mock()
    timezone_reload = Mock()
    speech_preload = Mock()
    transcription_change = Mock()
    binding_change = Mock()
    retention_change = Mock()
    monkeypatch.setattr(shared_runtime, "reload_extensions", extension_reload)
    monkeypatch.setattr(shared_runtime, "apply_extension_disabled_change", disabled_change)
    monkeypatch.setattr(shared_runtime, "reload_skills_async", skills_reload)
    monkeypatch.setattr(shared_runtime, "reload_recall_backend", recall_reload)
    monkeypatch.setattr(shared_runtime, "reload_keep_awake", keep_awake_reload)
    monkeypatch.setattr(shared_runtime, "reload_timezone", timezone_reload)
    monkeypatch.setattr(shared_runtime.speech, "preload_configured", speech_preload)
    monkeypatch.setattr(
        shared_runtime.speech, "transcription_binding_changed", transcription_change
    )
    monkeypatch.setattr(shared_runtime.recall, "embedding_binding_changed", binding_change)
    monkeypatch.setattr(shared_runtime.archive, "retention_changed", retention_change)

    effects = asyncio.run(
        Runtime.apply_settings_change(
            shared_runtime, previous, current, refresh_sections=refresh_sections
        )
    )

    assert {
        "extension_reloads": extension_reload.await_count,
        "disabled_changes": [call.args[0] for call in disabled_change.await_args_list],
        "skills_reloads": skills_reload.await_count,
        "recall_reloads": recall_reload.call_count,
        "keep_awake_reloads": keep_awake_reload.call_count,
        "timezone_reloads": timezone_reload.call_count,
        "speech_preloads": [list(call.args[0]) for call in speech_preload.call_args_list],
        "transcription_binding_changes": transcription_change.call_count,
        "embedding_binding_changes": binding_change.call_count,
        "retention_changes": retention_change.call_count,
        "config_changes": [
            call.args for call in shared_runtime.extensions.fire_config_change.await_args_list
        ],
        "commands_changed": effects.commands_changed,
        "skills_changed": effects.skills_changed,
        "agents_changed": effects.agents_changed,
        "setup_observations": shared_runtime.chat_sessions.run_async.await_count,
    } == {**_NO_EFFECTS, **expected}


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["before_swap", "after_swap", "after_disable"])
async def test_failed_extension_refresh_reports_published_catalogs_and_stays_retryable(
    phase: str,
) -> None:
    runtime = Mock(spec=Runtime)
    runtime._startup_id = "settings-fixture"
    runtime._started = True
    owner = SimpleNamespace(name="one", status="loaded")
    runtime.extensions.records.return_value = [owner]
    failure = RuntimeError("Extension refresh failed")

    async def fail(*_args: Any) -> None:
        if phase == "after_swap":
            runtime.extensions = Mock()
        elif phase == "after_disable":
            owner.status = "disabled"
        raise failure

    disabling = phase == "after_disable"
    previous, current = (
        (_extensions(), _extensions("one")) if disabling else (_extensions("one"), _extensions())
    )
    runtime.apply_extension_disabled_change = AsyncMock(side_effect=fail)
    runtime.reload_extensions = AsyncMock(side_effect=fail)
    effects = await Runtime.apply_settings_change(runtime, previous, current)
    published = phase != "before_swap"
    assert effects == SettingsChangeEffects(
        commands_changed=published, skills_changed=published, error=failure
    )

    # Re-saving the unchanged disabled set must still repair the failed refresh.
    runtime.reload_extensions = AsyncMock()
    retry = await Runtime.apply_settings_change(
        runtime, current, current, refresh_sections=("extensions.disabled",)
    )
    runtime.reload_extensions.assert_awaited_once()
    assert retry == SettingsChangeEffects(commands_changed=True, skills_changed=True)


@pytest.mark.asyncio
async def test_settings_apply_stops_after_provider_reload_crosses_restart() -> None:
    runtime = Mock(spec=Runtime)
    runtime._startup_id = "initial"
    runtime._started = True
    runtime.reload_skills_async = AsyncMock()

    async def retire_provider(_path: str) -> None:
        runtime._startup_id = "replacement"

    runtime._provider_operations().apply_claude_configuration = AsyncMock(
        side_effect=retire_provider
    )
    effects = await Runtime.apply_settings_change(
        runtime,
        {},
        {**_SKILLS, "providers": {"claude_agent": {"executable_path": "new-path"}}},
    )
    assert effects == SettingsChangeEffects()
    runtime.reload_skills_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_settings_apply_stops_extension_callbacks_when_runtime_closes() -> None:
    runtime = Mock(spec=Runtime)
    runtime._startup_id = "initial"
    runtime._started = True

    async def configure_extension(*_args: Any) -> None:
        runtime._started = False

    callback = AsyncMock(side_effect=configure_extension)
    runtime.extensions.fire_config_change = callback
    effects = await Runtime.apply_settings_change(
        runtime, {}, _extensions(config={"one": {"enabled": True}, "two": {"enabled": True}})
    )
    assert effects == SettingsChangeEffects()
    callback.assert_awaited_once_with("one", {}, {"enabled": True})


@pytest.mark.asyncio
async def test_settings_apply_discards_catalog_effects_after_restart_during_setup() -> None:
    runtime = Mock(spec=Runtime)
    runtime._startup_id = "initial"
    runtime._started = True
    runtime.extensions = None

    async def observe_setup(*_args: Any, **_kwargs: Any) -> None:
        runtime._startup_id = "replacement"

    runtime.chat_sessions.run_async = AsyncMock(side_effect=observe_setup)
    effects = await Runtime.apply_settings_change(
        runtime, {}, {"defaults": {"agent": {"model": "openai/gpt-5.2"}}}
    )
    assert effects == SettingsChangeEffects()


def test_archive_retention_never_falls_back_to_the_default_period(runtime: Runtime) -> None:
    def listed() -> tuple[int | None, bool]:
        page = asyncio.run(runtime.archive.list(ArchiveEntryFilter()))
        return page.retention_days, page.retention_unknown

    write_settings(runtime.storage.data_dir, {"archive": {"retention_days": 14}})
    assert listed() == (14, False)
    # A damaged file would read as the default 30 days, which may be shorter.
    runtime.storage.settings_path.write_text('{"archive": ', encoding="utf-8")
    assert runtime.storage.load_archive_settings() == {"retention_days": 30}
    assert listed() == (None, True)


def test_session_search_periods_follow_the_current_timezone_setting(config: Config) -> None:
    write_settings(config.data_dir, {"timezone": "Asia/Tokyo"})
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    try:
        arguments = {"query": "needle", "period": "2026-07-01T09:00/2026-07-01T10:00"}

        def search_period() -> str:
            result = dispatch_tool(
                runtime, "session_search", config.data_dir, dict(arguments), agent_id="main"
            )
            assert result["ok"] is True
            period = result["data"]["period"]
            assert isinstance(period, str)
            return period

        before = search_period()
        runtime.storage.update_settings_sections({"server": {"timezone": "America/New_York"}})
        after = search_period()

        assert before == "2026-07-01T09:00:00+09:00/2026-07-01T10:00:00+09:00 (Asia/Tokyo)"
        assert after == "2026-07-01T09:00:00-04:00/2026-07-01T10:00:00-04:00 (America/New_York)"
    finally:
        runtime.stop()

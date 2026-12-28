"""Settings read RPCs: ``settings.get``, ``get_raw``, ``catalog`` and ``get_path``.

Writes (``settings.update`` and ``settings.patch``) live in
``test_settings_methods_update.py``.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.extensions import SettingsFieldDeclaration
from core.secrets import CREDENTIALS
from core.settings.agent_defaults import effective_agent_defaults
from core.settings.paths import (
    DEFAULT_ATTACHMENT_MAX_SIZE_BYTES,
    DEFAULT_SPEECH_UPLOAD_MAX_SIZE_BYTES,
)
from core.tools.web_fetch import LocalBrowser
from server.rpc import settings_methods
from tests.server.rpc_test_support import (
    JsonObject,
    StubAdapter,
    _no_models_dev_fetch,
    make_state,
    openrouter_provider,
    rpc_error,
    rpc_result,
)

__all__ = ["_no_models_dev_fetch"]

_SETTINGS_LOGGER = "vbot.server.rpc.settings"


def _copilot_device_flow_provider() -> SimpleNamespace:
    return SimpleNamespace(
        id="github-copilot",
        name="GitHub Copilot",
        base_url="https://api.githubcopilot.com",
        models_endpoint=None,
        connections=[
            SimpleNamespace(
                id="oauth",
                type="oauth",
                label="Sign in with GitHub",
                auth=SimpleNamespace(credential_key=""),
                oauth=SimpleNamespace(flow="device"),
                auto_refresh=False,
            )
        ],
    )


@pytest.mark.asyncio
async def test_settings_get_returns_normalized_settings_payload_without_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-secret")
    monkeypatch.setenv("BRAVE_API_KEY", "brave-live-secret")
    monkeypatch.setattr(
        settings_methods,
        "find_local_browser",
        lambda: LocalBrowser("Microsoft Edge", "C:/Edge/msedge.exe"),
    )
    for key in (
        "ANTHROPIC_API_KEY",
        "OPENAI_OAUTH_TOKEN",
        "OLLAMA_API_KEY",
        "OPENROUTER_API_KEY",
        "TAVILY_API_KEY",
        "EXA_API_KEY",
        "SERPER_API_KEY",
        "FIRECRAWL_API_KEY",
        "PERPLEXITY_API_KEY",
        "PARALLEL_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    state = make_state(tmp_path, StubAdapter())
    # Blank data-directory entries are present but not set.
    state.runtime.storage.secrets.set_entry(CREDENTIALS, "TAVILY_API_KEY", "")
    state.runtime.storage.secrets.set_entry(CREDENTIALS, "EXA_API_KEY", "  ")
    state.runtime.providers.add(_copilot_device_flow_provider())
    state.runtime.providers.add(openrouter_provider())
    state.runtime.providers.get("openai").connections[1].models_endpoint = "/models"
    state.runtime.models._models["github-copilot"] = []
    state.runtime.models._models["openrouter"] = []
    state.server_bind = {
        "listen_host": "0.0.0.0",
        "listen_port": 9001,
        "port_source": "settings.server_port",
    }

    loop_thread = threading.get_ident()
    load_settings = state.runtime.storage.load_settings

    reads = 0

    def worker_settings() -> JsonObject:
        nonlocal reads
        reads += 1
        assert threading.get_ident() != loop_thread
        return dict(load_settings())

    monkeypatch.setattr(state.runtime.storage, "load_settings", worker_settings)
    result = await rpc_result(state, "settings.get")
    assert reads == 1

    compact = await rpc_result(state, "settings.get", include_timezones=False)
    timezones = await rpc_result(state, "settings.timezones")
    assert reads == 2  # The timezone catalog does not read Settings.
    assert compact == {
        **result,
        "general": {
            key: value for key, value in result["general"].items() if key != "available_timezones"
        },
    }

    timezone = result["general"].pop("timezone")
    available_timezones = result["general"].pop("available_timezones")
    assert timezones == {"timezones": available_timezones}
    assert timezone in available_timezones
    assert "Europe/Berlin" in available_timezones
    assert result == {
        "general": {
            "server": {
                "listen_host": "0.0.0.0",
                "listen_port": 9001,
                "port_source": "settings.server_port",
            },
            "data_directory": str(tmp_path),
            "build": {
                "version": "0.4.4",
                "revision": "a" * 40,
                "branch": "main",
                "release": False,
            },
            "keep_awake": False,
            "resume_interrupted_runs": True,
        },
        "providers": {
            "items": [
                {
                    "id": "anthropic",
                    "name": "Anthropic",
                    "base_url": "https://api.anthropic.com/v1",
                    "models_endpoint": None,
                    "connections": [
                        {
                            "id": "anthropic:api-key",
                            "type": "api_key",
                            "label": "API Key",
                            "configured": False,
                            "enabled": True,
                            "usable": False,
                            "model_probe_available": False,
                            "accounts": [],
                            "credential_key": "ANTHROPIC_API_KEY",
                        }
                    ],
                    "credentials_configured": False,
                    "status": "missing_credentials",
                    "model_count": 1,
                    "kind": "remote",
                    "editable": False,
                },
                {
                    "id": "github-copilot",
                    "name": "GitHub Copilot",
                    "base_url": "https://api.githubcopilot.com",
                    "models_endpoint": None,
                    "connections": [
                        {
                            "id": "github-copilot:oauth",
                            "type": "oauth",
                            "label": "Sign in with GitHub",
                            "configured": False,
                            "enabled": True,
                            "usable": False,
                            "model_probe_available": False,
                            "accounts": [],
                            # A device-flow OAuth Connection can be signed in from Settings.
                            "connectable": True,
                        }
                    ],
                    "credentials_configured": False,
                    "status": "missing_credentials",
                    "model_count": 0,
                    "kind": "remote",
                    "editable": False,
                },
                {
                    "id": "ollama",
                    "name": "Ollama",
                    "base_url": "",
                    "models_endpoint": None,
                    "connections": [
                        {
                            "id": "ollama:api-key",
                            "type": "api_key",
                            "label": "API Key",
                            "configured": False,
                            "enabled": True,
                            "usable": False,
                            "model_probe_available": False,
                            "accounts": [],
                            "credential_key": "OLLAMA_API_KEY",
                        }
                    ],
                    "credentials_configured": False,
                    "status": "missing_credentials",
                    "model_count": 1,
                    "kind": "local",
                    "editable": False,
                },
                {
                    "id": "openai",
                    "name": "OpenAI",
                    "base_url": "https://api.openai.com/v1",
                    "models_endpoint": None,
                    "connections": [
                        {
                            "id": "openai:oauth",
                            "type": "oauth",
                            "label": "OAuth",
                            "configured": False,
                            "enabled": True,
                            "usable": False,
                            "model_probe_available": False,
                            "accounts": [],
                            "connectable": False,
                        },
                        {
                            "id": "openai:api-key",
                            "type": "api_key",
                            "label": "API Key",
                            "configured": True,
                            "enabled": True,
                            "usable": True,
                            "model_probe_available": True,
                            "accounts": [
                                {
                                    "id": "default",
                                    "usable": True,
                                    "source": "process_env",
                                    "credential_key": "OPENAI_API_KEY",
                                }
                            ],
                            "credential_key": "OPENAI_API_KEY",
                        },
                    ],
                    "credentials_configured": True,
                    "status": "configured",
                    "model_count": 2,
                    "kind": "remote",
                    "editable": False,
                },
                {
                    "id": "openrouter",
                    "name": "OpenRouter",
                    "base_url": "https://openrouter.ai/api/v1",
                    # The endpoint enables the Settings refresh button.
                    "models_endpoint": "/models",
                    "connections": [
                        {
                            "id": "openrouter:api-key",
                            "type": "api_key",
                            "label": "API Key",
                            "configured": False,
                            "enabled": True,
                            "usable": False,
                            "model_probe_available": True,
                            "accounts": [],
                            "credential_key": "OPENROUTER_API_KEY",
                        }
                    ],
                    "credentials_configured": False,
                    "status": "missing_credentials",
                    "model_count": 0,
                    "kind": "remote",
                    "editable": False,
                    "routing": {
                        "default": {
                            "mode": "automatic",
                            "providers": [],
                            "blocked": [],
                            "allow_fallbacks": True,
                        },
                        "models": {},
                    },
                },
            ],
            "custom_endpoints": {"supported": True, "items": []},
        },
        "appearance": {
            "language": "en",
            "available_languages": ["en"],
            "chat_width": "comfortable",
            "chat_working_mode": "normal",
            "ui_layout": None,
        },
        "defaults": {"agent": effective_agent_defaults({})},
        "subagents": {
            "max_subagent_depth": 2,
            "max_active_subagents": 10,
            "max_active_subagents_total": 50,
        },
        "compaction": {
            "enabled": True,
            "trigger": {"type": "context_ratio", "threshold": 0.8},
            "strategy": {
                "type": "summary_tail",
                "tail_tokens": 15000,
                "summary_model": None,
            },
        },
        "recall": {
            "backend": "sqlite_fts",
            "available_backends": ["hybrid", "sqlite_fts", "vector"],
        },
        "web_fetch": {
            "provider": "direct",
            "mode": "fallback",
            "browser": True,
            "available_providers": ["direct", "firecrawl", "tavily", "exa", "parallel"],
            "local_browser": "Microsoft Edge",
            "services": [
                {
                    "id": "firecrawl",
                    "api_key_env": "FIRECRAWL_API_KEY",
                    "configured": False,
                    "source": None,
                    "pricing_url": "https://www.firecrawl.dev/pricing",
                },
                {
                    "id": "tavily",
                    "api_key_env": "TAVILY_API_KEY",
                    "configured": False,
                    "source": "data_dir",
                    "pricing_url": "https://docs.tavily.com/documentation/api-credits",
                },
                {
                    "id": "exa",
                    "api_key_env": "EXA_API_KEY",
                    "configured": False,
                    "source": "data_dir",
                    "pricing_url": "https://exa.ai/pricing",
                },
                {
                    "id": "parallel",
                    "api_key_env": "PARALLEL_API_KEY",
                    "configured": False,
                    "source": None,
                    "pricing_url": "https://docs.parallel.ai/getting-started/pricing",
                },
            ],
        },
        "web_search": {
            "provider": "brave",
            "fallback_provider": "none",
            "available_providers": [
                "brave",
                "duckduckgo",
                "exa",
                "firecrawl",
                "perplexity",
                "searxng",
                "serper",
                "tavily",
            ],
            "default_count": 12,
            "searxng": {"base_url": "http://localhost:8888"},
            # Keyed providers only: SearXNG and DuckDuckGo need no key.
            "services": [
                {
                    "id": "brave",
                    "api_key_env": "BRAVE_API_KEY",
                    "configured": True,
                    "source": "process_environment",
                },
                {
                    "id": "tavily",
                    "api_key_env": "TAVILY_API_KEY",
                    "configured": False,
                    "source": "data_dir",
                },
                {
                    "id": "exa",
                    "api_key_env": "EXA_API_KEY",
                    "configured": False,
                    "source": "data_dir",
                },
                {
                    "id": "serper",
                    "api_key_env": "SERPER_API_KEY",
                    "configured": False,
                    "source": None,
                },
                {
                    "id": "firecrawl",
                    "api_key_env": "FIRECRAWL_API_KEY",
                    "configured": False,
                    "source": None,
                },
                {
                    "id": "perplexity",
                    "api_key_env": "PERPLEXITY_API_KEY",
                    "configured": False,
                    "source": None,
                },
            ],
        },
        "debug": {
            "enabled": False,
            "trace_limit": 50,
            "speech_recording_limit": 10,
            "trace_count": 0,
        },
        "archive": {"retention_days": 30},
        "permissions": {"refuse_approvals": False},
        "reflection": {
            "enabled": True,
            "memory_turn_interval": 10,
            "skill_model_step_interval": 10,
        },
        "librarian": {
            "enabled": True,
            "interval_days": 7,
            "archive_after_days": 90,
            "consolidate": True,
        },
        "speech": {
            "transcription_audio": {
                "profile": "compatibility",
                "format": "wav",
                "sample_rate_hz": 16_000,
            }
        },
        "model_tasks": {},
        "live_assistant": {"agent_id": "", "session_mode": "fixed"},
        "session_titles": {"enabled": False, "model": ""},
        "notifications": {
            "approval_required": True,
            "run_completed": True,
            "run_failed": True,
            "automation_failed": True,
            "update_result": True,
            "update_available": True,
            "server_stopped": True,
            "extension_notification": True,
        },
        "local_models": {"context_windows": {}},
        "skills": {
            "default_directory": str(tmp_path / "skills"),
            "directories": [],
        },
    }
    assert "sk-live-secret" not in str(result)
    assert "brave-live-secret" not in str(result)
    # Retired settings are not returned: token counts and the live voice opt-in.
    assert "show_token_counts" not in str(result)
    assert "live_voice" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "warns"),
    [(FileNotFoundError("no traces yet"), False), (RuntimeError("store corrupt"), True)],
    ids=["missing-store", "unexpected-failure"],
)
async def test_settings_get_reports_zero_traces_when_the_trace_store_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    warns: bool,
) -> None:
    """A missing store is expected and silent; anything else warns with a traceback."""

    def failing_store(**_kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(settings_methods, "DebugTraceStore", failing_store)
    state = make_state(tmp_path, StubAdapter())

    with caplog.at_level(logging.WARNING, logger=_SETTINGS_LOGGER):
        result = await rpc_result(state, "settings.get")

    assert result["debug"]["trace_count"] == 0
    warnings = [record for record in caplog.records if record.name == _SETTINGS_LOGGER]
    assert len(warnings) == (1 if warns else 0)
    assert all(record.exc_info is not None for record in warnings)


@pytest.mark.asyncio
async def test_settings_get_raw_returns_raw_settings_payload(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.storage.save_settings({"server_port": 9001, "debug": {"trace_limit": 20}})

    result = await rpc_result(state, "settings.get_raw")

    assert result == {"settings": {"server_port": 9001, "debug": {"trace_limit": 20}}}


@pytest.mark.asyncio
async def test_settings_catalog_exposes_public_paths_and_lifecycle(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    await rpc_result(
        state,
        "settings.patch",
        operations=[
            {"op": "set", "path": "compaction.trigger.type", "value": "input_tokens"},
            {"op": "set", "path": "notifications.approval_required", "value": False},
        ],
    )

    result = await rpc_result(state, "settings.catalog")

    entries = {entry["path"]: entry for entry in result["settings"]}
    provider = entries["web_search.provider"]
    assert provider["value"] == "brave"
    assert provider["source"] == "default"
    assert provider["allowed_values"] == [
        "brave",
        "duckduckgo",
        "exa",
        "firecrawl",
        "perplexity",
        "searxng",
        "serper",
        "tavily",
    ]
    assert provider["application"] == "live"
    assert entries["notifications.approval_required"]["value"] is False
    assert "value" not in entries["compaction.trigger.threshold"]
    assert "default" not in entries["compaction.trigger.threshold"]
    assert entries["compaction.trigger.tokens"]["default"] == 100_000
    assert entries['model_tasks["text_to_speech"].fallbacks']["value"] == []
    assert 'model_tasks["text_embedding"].fallbacks' not in entries
    routing = entries["providers.openrouter.routing.default"]
    assert routing["default"] == routing["value"]
    for field, value in routing["default"].items():
        assert entries[f"providers.openrouter.routing.default.{field}"]["default"] == value


@pytest.mark.asyncio
async def test_settings_catalog_lists_a_patched_quoted_dynamic_path(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    path = 'local_models.context_windows["ollama/qwen2.5:7b"]'

    await rpc_result(
        state, "settings.patch", operations=[{"op": "set", "path": path, "value": 32768}]
    )
    result = await rpc_result(state, "settings.catalog", prefix=path)

    assert state.runtime.storage.load_local_models_settings() == {
        "context_windows": {"ollama/qwen2.5:7b": 32768}
    }
    assert result["settings"] == [
        {
            "path": path,
            "template": 'local_models.context_windows["<model>"]',
            "type": "integer",
            "description": "Effective context window override for one local Model.",
            "application": "live",
            "nullable": False,
            "unsettable": True,
            "has_default": False,
            "minimum": 1,
            "exclusive_minimum": False,
            "configured": True,
            "source": "configured",
            "restart_required": False,
            "value": 32768,
            "configured_value": 32768,
        }
    ]


@pytest.mark.asyncio
async def test_settings_get_path_returns_effective_value_and_details(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())

    result = await rpc_result(state, "settings.get_path", path="web_search.provider")

    setting = result["setting"]
    assert setting["value"] == "brave"
    assert setting["default"] == "brave"
    assert setting["configured"] is False
    assert setting["source"] == "default"
    assert setting["restart_required"] is False

    # Compare next-start values with the active values, preserving the raw spelling.
    state.runtime.storage.save_settings(
        {
            "server_port": "8420",
            "attachment_max_size_bytes": None,
            "speech_upload_max_size_bytes": None,
        }
    )
    state.runtime.attachment_store = SimpleNamespace(
        max_size_bytes=DEFAULT_ATTACHMENT_MAX_SIZE_BYTES
    )
    state.runtime.speech_upload_max_size_bytes = DEFAULT_SPEECH_UPLOAD_MAX_SIZE_BYTES
    for path, raw in (
        ("server.port", "8420"),
        ("attachments.max_size_bytes", None),
        ("speech.upload_max_size_bytes", None),
    ):
        setting = (await rpc_result(state, "settings.get_path", path=path))["setting"]
        assert setting["configured_value"] == raw
        assert setting["restart_required"] is False
        assert "pending_value" not in setting

    state.runtime.speech_upload_max_size_bytes = 1024
    setting = (await rpc_result(state, "settings.get_path", path="speech.upload_max_size_bytes"))[
        "setting"
    ]
    assert setting["restart_required"] is True
    assert setting["pending_value"] == DEFAULT_SPEECH_UPLOAD_MAX_SIZE_BYTES
    catalog = await rpc_result(state, "settings.catalog", prefix="speech.upload_max_size_bytes")
    assert catalog["settings"] == [setting]


@pytest.mark.asyncio
async def test_settings_resolve_runtime_defaults_before_requiring_a_value(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    schema = [
        SettingsFieldDeclaration("enabled", "toggle", "Enabled", default=False),
        SettingsFieldDeclaration("description", "textarea", "Description"),
        SettingsFieldDeclaration("token", "secret", "Token", env_key="EXAMPLE_TOKEN"),
    ]
    record = SimpleNamespace(name="example", declarations=SimpleNamespace(settings_schema=schema))
    state.runtime.extensions = SimpleNamespace(records=lambda: [record])
    state.runtime.providers.get("ollama").connections.append(
        SimpleNamespace(id="local", type="none")
    )
    catalog = await rpc_result(state, "settings.catalog")
    entries = {entry["path"]: entry for entry in catalog["settings"]}
    for path, default, source in (
        ('providers.connections["openai:api-key"]', True, "provider_default"),
        ('providers.connections["ollama:local"]', False, "provider_default"),
        ('extensions.config["example"]["enabled"]', False, "default"),
    ):
        setting = (await rpc_result(state, "settings.get_path", path=path))["setting"]
        assert setting == entries[path]
        assert setting["value"] is setting["default"] is default
        assert setting["configured"] is False
        assert setting["source"] == source

    state.runtime.storage.save_settings({"providers": {"connections": {"ollama:local": True}}})
    overridden = await rpc_result(
        state, "settings.get_path", path='providers.connections["ollama:local"]'
    )
    assert overridden["setting"]["value"] is True
    assert overridden["setting"]["default"] is False
    assert overridden["setting"]["source"] == "configured"

    text = 'extensions.config["example"]["description"]'
    assert entries[text]["type"] == "string"
    assert "value" not in entries[text]
    token = 'extensions.config["example"]["token"]'
    assert token not in entries
    for path in (text, token):
        error = await rpc_error(state, "settings.get_path", path=path)
        assert error["code"] == "invalid_request"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "named"),
    [
        ("settings.get", {"extra": True}, "extra"),
        ("settings.catalog", {"prefix": 5}, "prefix"),
        ("settings.get_path", {"path": "providers.connections"}, "providers.connections"),
        (
            "settings.get_path",
            {"path": "web_search.provider", "allow_missing": "yes"},
            "allow_missing",
        ),
    ],
)
async def test_malformed_settings_reads_are_rejected(
    tmp_path: Path, method: str, params: JsonObject, named: str
) -> None:
    state = make_state(tmp_path, StubAdapter())

    error = await rpc_error(state, method, **params)

    assert error["code"] == "invalid_request"
    assert named in error["message"]

"""Runtime startup of configured Channels and their messaging Tools."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest

from core.agents.agents import AgentStore
from core.channels import ChannelService
from core.runtime._configuration import _resolve_resources_path
from core.runtime.runtime import Runtime
from core.tools.availability import TOOL_CONSTRAINT_IDENTITY_AGENT
from core.utils.config import Config
from tests.core.channels.channels_test_support import BlockingAdapter


def _write_channel(
    data_dir: Path, channel_id: str, agent_id: str, token_env_var: str, **fields: object
) -> None:
    channel_dir = data_dir / "channels" / channel_id
    channel_dir.mkdir(parents=True, exist_ok=True)
    channel_dir.joinpath("channel.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "id": channel_id,
                "platform": "telegram",
                "agent_id": agent_id,
                "dm_scope": "per_conversation",
                "allowed_chat_ids": [12345],
                "token_env_var": token_env_var,
                "enabled": True,
                **fields,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _write_email_channel(config: Config) -> None:
    _write_channel(
        config.data_dir,
        "mail-assistant",
        "assistant",
        "MAIL_TEST_NOT_CONFIGURED",
        platform="email",
        allowed_chat_ids=["user@example.test"],
        email={
            "address": "bot@example.test",
            "imap_host": "imap.example.test",
            "smtp_host": "smtp.example.test",
        },
    )


def _seed_assistant_channel(config: Config, *, platform: str = "telegram") -> None:
    AgentStore(
        config.data_dir,
        template_dir=_resolve_resources_path(config) / "workspace-templates",
    ).create("assistant", "Assistant")
    if platform == "email":
        _write_email_channel(config)
    else:
        _write_channel(
            config.data_dir,
            "tg-assistant",
            "assistant",
            "TELEGRAM_BOT_TOKEN_TG_ASSISTANT",
            platform=platform,
        )


@pytest.mark.asyncio
async def test_runtime_start_survives_channels_that_cannot_start(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_assistant_channel(config)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN_TG_ASSISTANT", raising=False)
    _write_channel(config.data_dir, "tg-orphan", "missing-agent", "TELEGRAM_BOT_TOKEN_TG_ORPHAN")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_TG_ORPHAN", "test-token")
    runtime = Runtime(config)

    runtime.start()
    try:
        channels = runtime.channel_service
        assert channels.has_active_channels() is False
        for channel_id, reason in (
            ("tg-assistant", "TELEGRAM_BOT_TOKEN_TG_ASSISTANT"),
            ("tg-orphan", "missing-agent"),
        ):
            assert channels.is_failed(channel_id) is True
            assert reason in (channels.failure_reason(channel_id) or "")
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_runtime_start_runs_enabled_channel_adapters_until_stop(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_assistant_channel(config)
    _write_email_channel(config)
    _write_channel(
        config.data_dir, "dc-assistant", "assistant", "DISCORD_TEST_TOKEN", platform="discord"
    )
    adapter = BlockingAdapter()
    email_adapter = BlockingAdapter()
    discord_adapter = BlockingAdapter()
    adapters = {"telegram": adapter, "email": email_adapter, "discord": discord_adapter}
    monkeypatch.setattr(
        ChannelService,
        "_create_adapter",
        lambda _service, cfg, **_kwargs: adapters[cfg.platform],
    )
    runtime = Runtime(config)

    runtime.start()
    try:
        await asyncio.wait_for(adapter.started.wait(), timeout=5)
        await asyncio.wait_for(email_adapter.started.wait(), timeout=5)
        await asyncio.wait_for(discord_adapter.started.wait(), timeout=5)
        telegram = runtime.tools.get("telegram")
        channel_send = runtime.tools.get("channel_send")
        service = runtime.channel_service
        assert service.has_active_channels() is True
        loop_thread = threading.get_ident()
        validations = []
        validate = service._validate_agent_exists

        def checked(agent_id: str) -> None:
            validations.append(threading.get_ident())
            validate(agent_id)

        monkeypatch.setattr(service, "_validate_agent_exists", checked)
        await service.enable_channel("tg-assistant")
        assert runtime.tools.get("telegram") is telegram
        await service.disable_channel("tg-assistant")
        assert "telegram" not in {entry.name for entry in runtime.tools.list_tools()}
        assert runtime.tools.get("channel_send") is channel_send
        await service.disable_channel("dc-assistant")
        assert service.is_running("mail-assistant")
        assert "channel_send" not in [entry.name for entry in runtime.tools.list_tools()]
        await service.enable_channel("tg-assistant")
        assert runtime.tools.get("telegram") is not telegram
        assert "channel_send" not in {entry.name for entry in runtime.tools.list_tools()}
        assert validations and loop_thread not in validations
    finally:
        await runtime.aclose()
    assert adapter.stopped.is_set()
    assert email_adapter.stopped.is_set()


@pytest.mark.parametrize(
    ("platform", "offered"),
    [("telegram", {"telegram"}), ("discord", {"channel_send"}), ("email", set())],
)
def test_runtime_messaging_tools_follow_enabled_channel_platforms(
    config: Config, platform: str, offered: set[str]
) -> None:
    _seed_assistant_channel(config, platform=platform)
    runtime = Runtime(config)

    runtime.start()
    try:
        tools = {tool.name for tool in runtime.tools.list_tools()}
        assert tools & {"telegram", "channel_send"} == offered
        assert runtime.channel_service.enabled_channel_platforms() == {platform}
        assert runtime.channel_service.has_active_channels() is False
    finally:
        runtime.stop()


def test_runtime_telegram_is_a_separate_tool_access_choice(config: Config) -> None:
    _seed_assistant_channel(config)
    runtime = Runtime(config)
    runtime.start()
    try:
        assert TOOL_CONSTRAINT_IDENTITY_AGENT in runtime.tools.get("telegram").constraints
        for policy, visible in (
            ({"mode": "selected", "allowed": ["channel_send"]}, False),
            ({"mode": "selected", "allowed": ["telegram"]}, True),
            ({"mode": "all", "denied": ["telegram"]}, False),
        ):
            agent = runtime.agents.update("assistant", tool_access=policy)
            definitions = runtime.system_prompts.provider_tool_definitions(agent)
            assert ("telegram" in {item["name"] for item in definitions}) is visible
    finally:
        runtime.stop()

"""Channel RPCs: configuration, managed credentials, status, access and WhatsApp pairing.

Linking a Session to a Channel is a Session RPC (``test_session_methods.py``).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call

import pytest

from core.channels import ChannelConfig, ChannelConfigError, ChannelNotFoundError, DeniedChatFacts
from core.channels.config import EmailSettings
from server.access import bound_principal
from server.access._principal import HOST
from server.events import ServerEventBus
from server.rpc import secret_methods
from tests.core.channels.channels_test_support import make_service
from tests.server.rpc_test_support import resource_changes, rpc_error, rpc_result

JsonObject = dict[str, Any]
_CHANNELS_CHANGED = {"kind": "channels"}
_SKILLS_CHANGED = {"kind": "skills"}
#: A credential write changes the Secret Store's part of the data store status.
_DATA_STORE_CHANGED = {"kind": "data_store"}
_TOKEN_KEY = "TELEGRAM_BOT_TOKEN_TG_ASSISTANT"
_MANAGED_KEY = "VBOT_CHANNEL_TOKEN__74672D6D61696E"  # managed key of the id "tg-main"
_TELEGRAM = {
    "id": "tg-assistant",
    "platform": "telegram",
    "agent_id": "assistant",
    "token_env_var": _TOKEN_KEY,
}
_EMAIL = {
    "address": "bot@example.com",
    "imap_host": "imap.example.com",
    "smtp_host": "smtp.example.com",
}


class _CredentialStorage:
    def __init__(self) -> None:
        self.credentials: dict[str, str] = {}
        self.loop_thread = threading.get_ident()
        self.vault_threads: list[int] = []

    def load_environment(self) -> dict[str, str]:
        self.vault_threads.append(threading.get_ident())
        return dict(self.credentials)

    def set_data_dir_credential(self, key: str, value: str) -> bool:
        self.vault_threads.append(threading.get_ident())
        changed = self.credentials.get(key) != value
        self.credentials[key] = value
        return changed

    def remove_data_dir_credential(self, key: str) -> bool:
        self.vault_threads.append(threading.get_ident())
        return self.credentials.pop(key, None) is not None


def _channel_config(
    *, channel_id: str = "tg-assistant", enabled: bool = True, **changes: Any
) -> ChannelConfig:
    fields: JsonObject = {
        "id": channel_id,
        "platform": "telegram",
        "agent_id": "assistant",
        "dm_scope": "per_conversation",
        "allowed_chat_ids": [],
        "token_env_var": _TOKEN_KEY,
        "enabled": enabled,
    }
    return ChannelConfig(**{**fields, **changes})


def _channel_service(*configs: ChannelConfig) -> Mock:
    """A ChannelService double whose config reads and changes are awaitable like the real ones."""
    service = Mock()
    for name in (
        "create_channel",
        "update_channel",
        "delete_channel",
        "enable_channel",
        "disable_channel",
        "restart_channel",
        "refresh_tool_registration",
    ):
        setattr(service, name, AsyncMock())
    saved = {config.id: config for config in configs}

    def get_channel(channel_id: str) -> ChannelConfig:
        if channel_id not in saved:
            raise ChannelNotFoundError(f"Channel not found: {channel_id}")
        return saved[channel_id]

    service.get_channel = AsyncMock(side_effect=get_channel)
    service.list_channels_async = AsyncMock(return_value=list(configs))
    service.is_running.return_value = True
    service.is_failed.return_value = False
    service.failure_reason.return_value = None
    service.denied_chats_async = AsyncMock(return_value=[])
    service.platform_catalog.return_value = [
        {"id": "matrix", "label": "Matrix", "settings_schema": {"type": "object"}}
    ]
    return service


def _state(
    channel_service: Mock | None = None,
    *,
    process_credentials: dict[str, str] | None = None,
) -> SimpleNamespace:
    storage = _CredentialStorage()
    process_values = dict(process_credentials or {})
    # What live credential resolution sees: data-dir values arrive only on reload.
    live: dict[str, str] = {}

    def reload_environment_credentials() -> None:
        live.clear()
        live.update(storage.credentials)

    def resolve_environment_credential(key: str) -> str:
        return process_values.get(key, live.get(key, ""))

    def environment_credential_source(key: str) -> str | None:
        if key in process_values:
            return "process_environment"
        return "data_dir" if key in live else None

    agents = Mock()
    agents.get.return_value = SimpleNamespace(id="assistant")
    runtime = SimpleNamespace(
        channel_service=channel_service if channel_service is not None else _channel_service(),
        reload_environment_credentials=reload_environment_credentials,
        reload_environment_credentials_async=AsyncMock(side_effect=reload_environment_credentials),
        resolve_environment_credential=resolve_environment_credential,
        environment_credential_source=environment_credential_source,
        storage=storage,
        live_credentials=live,
        agents=agents,
    )
    return SimpleNamespace(
        runtime=runtime, event_bus=ServerEventBus(), agent_delete_lock=asyncio.Lock()
    )


# ---------------------------------------------------------------------------
# channel.list / channel.create
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_list_returns_serialized_channels() -> None:
    config = _channel_config(platform="whatsapp", token_env_var="")
    service = _channel_service(config)
    service.connection_status.return_value = {"connected": False}

    result = await rpc_result(_state(service), "channel.list")

    assert result == {
        "channels": [
            {
                **config.to_dict(),
                "enabled": True,
                "running": True,
                "failed": False,
                "failure_reason": None,
                "denied_chats": [],
                "connected": False,
            }
        ],
        "platforms": service.platform_catalog.return_value,
    }
    service.get_channel.assert_not_awaited()
    service.channel_access.assert_not_called()
    service.whatsapp_status.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "expected"),
    [
        (
            {**_TELEGRAM, "observe_unaddressed": True},
            _channel_config(observe_unaddressed=True),
        ),
        (
            {**_TELEGRAM, "id": "dc-assistant", "platform": "discord", "token_env_var": "DC_KEY"},
            _channel_config(channel_id="dc-assistant", platform="discord", token_env_var="DC_KEY"),
        ),
        (
            {
                **_TELEGRAM,
                "id": "mail",
                "platform": "email",
                "token_env_var": "MAIL_KEY",
                "allowed_chat_ids": ["Me@Example.com"],
                "email": {**_EMAIL, "mailbox_access": True},
            },
            _channel_config(
                channel_id="mail",
                platform="email",
                token_env_var="MAIL_KEY",
                allowed_chat_ids=["me@example.com"],
                email=EmailSettings.from_dict({**_EMAIL, "mailbox_access": True}),
            ),
        ),
        (
            {
                "id": "matrix",
                "platform": "matrix",
                "agent_id": "assistant",
                "token_env_var": "",
                "settings": {"homeserver": "https://chat.example"},
            },
            _channel_config(
                channel_id="matrix",
                platform="matrix",
                token_env_var="",
                settings={"homeserver": "https://chat.example"},
            ),
        ),
    ],
    ids=["telegram", "discord", "email", "extension"],
)
async def test_channel_create_saves_the_config(params: JsonObject, expected: ChannelConfig) -> None:
    state = _state()
    service = state.runtime.channel_service

    result = await rpc_result(state, "channel.create", **params)

    [created] = service.create_channel.call_args.args
    assert isinstance(created, ChannelConfig)
    assert created.to_dict() == expected.to_dict()
    assert result == {
        **expected.to_dict(),
        **(
            {"telegram_grants_basis": expected.telegram_grants_basis}
            if expected.platform == "telegram"
            else {}
        ),
        **(
            {"mailbox_grant_basis": expected.mailbox_grant_basis}
            if expected.email is not None
            else {}
        ),
    }
    state.runtime.agents.get.assert_called_once_with("assistant")
    events = (
        [_CHANNELS_CHANGED, _SKILLS_CHANGED]
        if expected.platform == "email"
        else [_CHANNELS_CHANGED]
    )
    assert resource_changes(state) == events


@pytest.mark.asyncio
async def test_channel_create_with_managed_token_stores_secret_without_returning_it() -> None:
    state = _state()

    result = await rpc_result(
        state,
        "channel.create",
        id="tg-main",
        platform="telegram",
        agent_id="assistant",
        token="super-secret-token",
    )

    assert "super-secret-token" not in repr(result)
    assert result["token_env_var"] == _MANAGED_KEY
    assert result["credential"] == {
        "key": _MANAGED_KEY,
        "saved": True,
        "changed": True,
        "effective_source": "data_dir",
        "applied": True,
    }
    assert (result["running"], result["failed"]) == (True, False)
    assert state.runtime.storage.credentials == {_MANAGED_KEY: "super-secret-token"}
    assert state.runtime.live_credentials == {_MANAGED_KEY: "super-secret-token"}
    assert state.runtime.storage.vault_threads
    assert state.runtime.storage.loop_thread not in state.runtime.storage.vault_threads
    state.runtime.reload_environment_credentials_async.assert_awaited_once_with()
    [created] = state.runtime.channel_service.create_channel.call_args.args
    assert created.token_env_var == _MANAGED_KEY
    assert resource_changes(state) == [_CHANNELS_CHANGED, _DATA_STORE_CHANGED]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {"id": "tg-main", "platform": "telegram", "token": "private-bot-token"},
        # Slack's bot and app tokens are written and rolled back together.
        {
            "id": "slack",
            "platform": "slack",
            "token": "private-bot-token",
            "app_token": "private-app-token",
        },
    ],
    ids=["telegram", "slack"],
)
async def test_failed_channel_create_restores_every_managed_credential(params: JsonObject) -> None:
    service = _channel_service()
    service.create_channel.side_effect = ChannelConfigError("cannot create")
    state = _state(service)
    state.runtime.storage.credentials["UNRELATED"] = "keep"

    error = await rpc_error(state, "channel.create", agent_id="assistant", **params)

    assert error["code"] == "channel_config_error"
    assert "private" not in str(error)
    assert state.runtime.storage.credentials == {"UNRELATED": "keep"}
    assert state.runtime.live_credentials == {"UNRELATED": "keep"}
    assert resource_changes(state) == []


@pytest.mark.asyncio
async def test_whatsapp_creation_needs_no_token_and_pairing_uses_dedicated_rpc() -> None:
    service = _channel_service()
    service.pair_whatsapp = AsyncMock(return_value={"state": "pairing", "qr_image": "private-qr"})
    state = _state(service)

    created = await rpc_result(
        state,
        "channel.create",
        id="wa",
        platform="whatsapp",
        agent_id="assistant",
        allowed_chat_ids=["self"],
        enabled=False,
    )
    paired = await rpc_result(state, "channel.whatsapp.pair", id="wa", reset=True)

    assert created["token_env_var"] == ""
    assert not state.runtime.storage.credentials
    assert paired == {"state": "pairing", "qr_image": "private-qr"}
    service.pair_whatsapp.assert_awaited_once_with("wa", reset=True)
    service.select_whatsapp_account = AsyncMock(return_value={"state": "connected"})
    params = {"id": "wa", "choice": "transfer", "confirmation": "pair-a"}
    for invalid in ({"choice": "auto"}, {"confirmation": None}):
        error = await rpc_error(state, "channel.whatsapp.account", **(params | invalid))
        assert error["code"] == "invalid_request"
    selected = await rpc_result(state, "channel.whatsapp.account", **params)
    assert selected == {"state": "connected"}
    service.select_whatsapp_account.assert_awaited_once_with(
        "wa", choice="transfer", confirmation="pair-a"
    )
    assert resource_changes(state) == [_CHANNELS_CHANGED] * 3


# ---------------------------------------------------------------------------
# channel.update / delete / enable / disable
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "updates", "validates_agent"),
    [
        (
            {
                "dm_scope": "main",
                "allowed_chat_ids": [12345, -100],
                "enabled": False,
                "observe_unaddressed": True,
            },
            {
                "dm_scope": "main",
                "allowed_chat_ids": ["12345", "-100"],
                "enabled": False,
                "observe_unaddressed": True,
            },
            False,
        ),
        # A new Agent must exist before the Channel is re-pointed to it.
        ({"agent_id": "assistant"}, {"agent_id": "assistant"}, True),
    ],
    ids=["fields", "agent"],
)
async def test_channel_update_saves_normalized_fields(
    params: JsonObject, updates: JsonObject, validates_agent: bool
) -> None:
    saved = _channel_config(dm_scope="main", allowed_chat_ids=["12345", "-100"], enabled=False)
    state = _state(_channel_service(saved))

    result = await rpc_result(state, "channel.update", id="tg-assistant", **params)

    assert result == {**saved.to_dict(), "telegram_grants_basis": saved.telegram_grants_basis}
    state.runtime.channel_service.update_channel.assert_called_once_with("tg-assistant", **updates)
    assert state.runtime.agents.get.called is validates_agent
    assert resource_changes(state) == [_CHANNELS_CHANGED]


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
async def test_mailbox_grant_basis_follows_the_saved_account(tmp_path: Path) -> None:
    service = make_service(tmp_path, known_agent_ids={"assistant", "other"})
    state = _state()
    state.runtime.channel_service = service
    config = _channel_config(
        channel_id="mail", enabled=False, platform="email", email=EmailSettings.from_dict(_EMAIL)
    )
    try:
        await service.create_channel(config)
        [shown] = (await rpc_result(state, "channel.list"))["channels"]
        basis = shown["mailbox_grant_basis"]
        assert len(basis) == 64 and "mailbox_grant_basis" not in config.to_dict()
        reviewed = (await rpc_result(state, "channel.status", id="mail"))["access_review_basis"]
        assert reviewed == config.access_review_basis

        await service.update_channel("mail", agent_id="other")
        for method, fields in (
            ("channel.enable", {}),
            ("channel.update", {"enabled": True}),
            ("channel.update", {"email": {"mailbox_access": True}}),
        ):
            error = await rpc_error(
                state, method, id="mail", access_review_basis=reviewed, **fields
            )
            assert "Channel access changed" in error["message"]
        error = await rpc_error(
            state,
            "channel.update",
            id="mail",
            email={"mailbox_access": True},
            mailbox_grant_basis=basis,
        )
        assert error["code"] == "channel_mailbox_grant_conflict"
        assert resource_changes(state) == []
        [shown] = (await rpc_result(state, "channel.list"))["channels"]
        assert shown["email"]["mailbox_access"] is False
        assert shown["mailbox_grant_basis"] != basis

        await service.update_channel("mail", email={"folders": ["INBOX", "Archive"]})
        updated = await rpc_result(
            state,
            "channel.update",
            id="mail",
            email={"mailbox_access": True},
            mailbox_grant_basis=shown["mailbox_grant_basis"],
        )
        assert updated["email"]["mailbox_access"] is True
        assert updated["mailbox_grant_basis"] == shown["mailbox_grant_basis"]
    finally:
        service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("basis", "patch"),
    [
        ("invalid", {"email": {"mailbox_access": True}}),
        ("a" * 64, {"email": {"mailbox_access": False}}),
        ("a" * 64, {"allowed_chat_ids": ["me@example.com"]}),
    ],
)
async def test_mailbox_grant_basis_requires_positive_grant(basis: str, patch: JsonObject) -> None:
    service = _channel_service()
    state = _state(service)

    error = await rpc_error(state, "channel.update", id="mail", mailbox_grant_basis=basis, **patch)

    assert error["code"] == "invalid_request"
    service.update_channel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
@pytest.mark.parametrize(
    ("method", "patch"),
    [("channel.enable", {}), ("channel.update", {"enabled": True})],
)
async def test_unreviewed_channel_activation_refuses_a_concurrent_mailbox_grant(
    tmp_path: Path, method: str, patch: JsonObject
) -> None:
    service = make_service(tmp_path)
    state = _state()
    state.runtime.channel_service = service
    config = _channel_config(
        channel_id="mail", enabled=False, platform="email", email=EmailSettings.from_dict(_EMAIL)
    )
    try:
        await service.create_channel(config)
        preflight = await rpc_result(state, "channel.status", id="mail")
        assert preflight["mailbox_access"] is False
        await service.update_channel("mail", email={"mailbox_access": True})

        error = await rpc_error(state, method, id="mail", require_no_mailbox_access=True, **patch)

        assert error["code"] == "channel_mailbox_grant_conflict"
        saved = await service.get_channel("mail")
        assert saved.enabled is False
        assert saved.email is not None and saved.email.mailbox_access is True
        assert resource_changes(state) == []
    finally:
        service.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
async def test_telegram_grant_updates_check_operator_and_reviewed_channel(tmp_path: Path) -> None:
    service = make_service(tmp_path, known_agent_ids={"assistant", "helper"})
    state = _state()
    state.runtime.channel_service = service
    config = _channel_config(
        allowed_chat_ids=["1", "2"], enabled=False, telegram_grants={"helper": ["2"]}
    )
    try:
        with bound_principal(HOST):
            created = await rpc_result(state, "channel.create", **config.to_dict())
        assert created["telegram_grants"] == {"helper": ["2"]}
        channel_id = config.id
        [shown] = (await rpc_result(state, "channel.list"))["channels"]
        basis = shown["telegram_grants_basis"]
        assert basis == created["telegram_grants_basis"]
        grants = {"helper": ["1"]}
        with bound_principal(HOST, agent_cli=True):
            error = await rpc_error(
                state,
                "channel.update",
                id=channel_id,
                telegram_grants=grants,
                telegram_grants_basis=basis,
            )
        assert error["code"] == "access_denied"

        with bound_principal(HOST):
            result = await rpc_result(
                state,
                "channel.update",
                id=channel_id,
                telegram_grants=grants,
                telegram_grants_basis=basis,
            )
            assert result["telegram_grants"] == grants
            assert result["telegram_grants_basis"] != basis
            for stale in ({"telegram_grants_basis": basis}, {}):
                error = await rpc_error(
                    state, "channel.update", id=channel_id, telegram_grants={}, **stale
                )
                assert error["code"] == "channel_telegram_grants_conflict"

        status = await rpc_result(state, "channel.status", id=channel_id)
        assert status["has_telegram_grants"] is True
        await service.update_channel(channel_id, telegram_grants={})
        for method, fields in (("channel.enable", {}), ("channel.update", {"enabled": True})):
            error = await rpc_error(
                state,
                method,
                id=channel_id,
                access_review_basis=status["access_review_basis"],
                **fields,
            )
            assert "Channel access changed" in error["message"]
        await service.update_channel(channel_id, telegram_grants=grants)
        error = await rpc_error(
            state, "channel.enable", id=channel_id, require_no_mailbox_access=True
        )
        assert error["code"] == "channel_telegram_grants_conflict"
        saved = await service.get_channel(channel_id)
        assert saved.telegram_grants == grants and saved.enabled is False
    finally:
        service.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
async def test_unreviewed_binding_update_refuses_a_concurrent_telegram_switch(
    tmp_path: Path,
) -> None:
    service = make_service(tmp_path, known_agent_ids={"assistant", "other"})
    state = _state()
    state.runtime.channel_service = service
    config = _channel_config(platform="discord", enabled=False)
    try:
        await service.create_channel(config)
        status = await rpc_result(state, "channel.status", id=config.id)
        assert status["platform"] == "discord"
        await service.update_channel(config.id, platform="telegram")

        error = await rpc_error(
            state, "channel.update", id=config.id, agent_id="other", require_no_mailbox_access=True
        )

        assert error["code"] == "channel_telegram_grants_conflict"
        assert (await service.get_channel(config.id)).agent_id == "assistant"
        assert resource_changes(state) == []
    finally:
        service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("was_granted", "grant", "skills_changed"),
    [(False, True, True), (True, False, True), (True, True, False)],
    ids=["grant", "revoke", "unchanged"],
)
async def test_channel_update_refreshes_skills_when_mailbox_access_changes(
    was_granted: bool, grant: bool, skills_changed: bool
) -> None:
    email = EmailSettings.from_dict({**_EMAIL, "mailbox_access": was_granted})
    before = _channel_config(platform="email", email=email)
    after = replace(before, email=replace(email, mailbox_access=grant))
    service = _channel_service(before)
    service.get_channel.side_effect = [before, after]
    state = _state(service)

    await rpc_result(state, "channel.update", id=before.id, email={"mailbox_access": grant})

    events = [_CHANNELS_CHANGED, _SKILLS_CHANGED] if skills_changed else [_CHANNELS_CHANGED]
    assert resource_changes(state) == events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "service_method"),
    [
        ("channel.delete", "delete_channel"),
        ("channel.enable", "enable_channel"),
        ("channel.disable", "disable_channel"),
    ],
)
@pytest.mark.parametrize("mailbox_access", [False, True], ids=["telegram", "mailbox"])
async def test_channel_lifecycle_methods_call_service(
    method: str, service_method: str, mailbox_access: bool
) -> None:
    email = EmailSettings.from_dict({**_EMAIL, "mailbox_access": True}) if mailbox_access else None
    before = _channel_config(
        enabled=method != "channel.enable", platform="email" if email else "telegram", email=email
    )
    config = replace(before, enabled=method != "channel.disable")
    service = _channel_service(before)
    service.get_channel.side_effect = [before, config]
    state = _state(service)

    result = await rpc_result(state, method, id="tg-assistant")

    if method == "channel.delete":
        assert result == {"ok": True}
    else:
        expected = config.to_dict()
        if mailbox_access:
            expected["mailbox_grant_basis"] = config.mailbox_grant_basis
        else:
            expected["telegram_grants_basis"] = config.telegram_grants_basis
        assert result == expected
    getattr(state.runtime.channel_service, service_method).assert_called_once_with("tg-assistant")
    events = [_CHANNELS_CHANGED, _SKILLS_CHANGED] if mailbox_access else [_CHANNELS_CHANGED]
    assert resource_changes(state) == events


# ---------------------------------------------------------------------------
# channel.set_token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("process_override", [False, True])
async def test_channel_set_token_saves_the_credential_and_restarts_only_when_it_applies(
    caplog: pytest.LogCaptureFixture, process_override: bool
) -> None:
    state = _state(
        _channel_service(_channel_config()),
        process_credentials={_TOKEN_KEY: "process-token"} if process_override else None,
    )
    service = state.runtime.channel_service
    service.restart_channel.return_value = True
    caplog.set_level(logging.INFO, logger="vbot.server.rpc.channels")

    result = await rpc_result(state, "channel.set_token", id="tg-assistant", token="rotated-secret")

    # A process environment value keeps precedence: the saved fallback does not
    # change the effective token, so the adapter is not restarted.
    assert result == {
        "id": "tg-assistant",
        "token_env_var": _TOKEN_KEY,
        "credential": {
            "key": _TOKEN_KEY,
            "saved": True,
            "changed": True,
            "effective_source": "process_environment" if process_override else "data_dir",
            "applied": not process_override,
        },
        "adapter_restart_requested": not process_override,
        "enabled": True,
        "running": True,
        "failed": False,
        "failure_reason": None,
    }
    assert state.runtime.storage.credentials == {_TOKEN_KEY: "rotated-secret"}
    assert state.runtime.live_credentials == {_TOKEN_KEY: "rotated-secret"}
    assert service.restart_channel.await_args_list == (
        [] if process_override else [call("tg-assistant")]
    )
    assert resource_changes(state) == [_CHANNELS_CHANGED, _DATA_STORE_CHANGED]
    assert all("rotated-secret" not in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent_update", [None, "credential", "channel"])
async def test_channel_set_token_rolls_back_credential_when_restart_fails(
    concurrent_update: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _channel_config()
    service = _channel_service(config)
    restarting, release = asyncio.Event(), asyncio.Event()

    async def restart(_channel_id: str) -> bool:
        if service.restart_channel.await_count == 1:
            restarting.set()
            await release.wait()
            raise ChannelConfigError("restart failed")
        return True

    service.restart_channel.side_effect = restart
    state = _state(service)
    state.runtime.storage.credentials[config.token_env_var] = "old-token"
    state.runtime.reload_environment_credentials()

    mutation = asyncio.create_task(
        rpc_error(state, "channel.set_token", id="tg-assistant", token="new-token")
    )
    await restarting.wait()
    replacement: asyncio.Task[JsonObject] | None = None
    try:
        if concurrent_update:
            # Execute the in-memory credential double inline, so an unprotected
            # secrets.set deterministically completes before the failed rotation.
            monkeypatch.setattr(
                secret_methods._SECRET_WORKERS,
                "run",
                AsyncMock(side_effect=lambda function, *args: function(*args)),
            )
            replacing = asyncio.Event()

            async def replace_credential() -> JsonObject:
                replacing.set()
                if concurrent_update == "channel":
                    return await rpc_result(
                        state, "channel.update", id="tg-assistant", token_env_var="OTHER_SLOT"
                    )
                return await rpc_result(
                    state, "secrets.set", name=_TOKEN_KEY, value="independent-update"
                )

            replacement = asyncio.create_task(replace_credential())
            await replacing.wait()
            assert not replacement.done()
    finally:
        release.set()
        error = await mutation
        if replacement is not None:
            await replacement

    assert error["code"] == "channel_config_error"
    expected = "independent-update" if concurrent_update == "credential" else "old-token"
    assert state.runtime.storage.credentials == {_TOKEN_KEY: expected}
    assert state.runtime.live_credentials == {_TOKEN_KEY: expected}
    # The adapter is restarted again on the restored token.
    assert service.restart_channel.await_count == 2
    assert (
        resource_changes(state)
        == {
            None: [],
            "credential": [_DATA_STORE_CHANGED, {"kind": "providers"}],
            "channel": [_CHANNELS_CHANGED],
        }[concurrent_update]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "set_token"])
async def test_channel_credential_mutations_settle_before_cancellation(operation: str) -> None:
    service = _channel_service(_channel_config())
    state = _state(service)
    entered, release = asyncio.Event(), asyncio.Event()
    finished = False

    async def complete(_target: Any) -> bool:
        nonlocal finished
        entered.set()
        await release.wait()
        finished = True
        return True

    if operation == "create":
        service.create_channel.side_effect = complete
        params = {"id": "tg-main", "platform": "telegram", "agent_id": "assistant"}
        key = _MANAGED_KEY
    else:
        service.restart_channel.side_effect = complete
        params = {"id": "tg-assistant"}
        key = _TOKEN_KEY
    mutation = asyncio.create_task(rpc_result(state, f"channel.{operation}", token="new", **params))
    await entered.wait()
    mutation.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await mutation

    assert finished
    assert state.runtime.storage.credentials == {key: "new"}
    assert state.runtime.live_credentials == {key: "new"}
    assert resource_changes(state) == [_CHANNELS_CHANGED, _DATA_STORE_CHANGED]


# ---------------------------------------------------------------------------
# channel.status / access
# ---------------------------------------------------------------------------


_DENIED_CHAT = DeniedChatFacts(
    chat_id="99999",
    kind="direct",
    display_name="Julian B.",
    last_seen_at="2026-07-05T12:00:00+00:00",
    count=3,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("running", "failure_reason", "denied", "denied_chats", "mailbox_access"),
    [
        (
            True,
            None,
            [_DENIED_CHAT],
            [
                {
                    "chat_id": "99999",
                    "kind": "direct",
                    "display_name": "Julian B.",
                    "last_seen_at": "2026-07-05T12:00:00+00:00",
                    "count": 3,
                }
            ],
            None,
        ),
        (False, "Unknown agent_id: missing-agent", [], [], None),
        (True, None, [], [], True),
    ],
    ids=["running-with-denied-chats", "failed", "email-with-mailbox-access"],
)
async def test_channel_status_reports_health_and_denied_chats(
    running: bool,
    failure_reason: str | None,
    denied: list[DeniedChatFacts],
    denied_chats: list[JsonObject],
    mailbox_access: bool | None,
) -> None:
    config = (
        _channel_config()
        if mailbox_access is None
        else _channel_config(
            platform="email",
            email=EmailSettings.from_dict({**_EMAIL, "mailbox_access": mailbox_access}),
        )
    )
    service = _channel_service(config)
    service.connection_status.return_value = {}
    service.is_running.return_value = running
    service.is_failed.return_value = not running
    service.failure_reason.return_value = failure_reason
    service.denied_chats_async.return_value = denied

    result = await rpc_result(_state(service), "channel.status", id="tg-assistant")

    assert result == {
        "id": "tg-assistant",
        "platform": config.platform,
        "enabled": True,
        "running": running,
        "failed": not running,
        "failure_reason": failure_reason,
        "denied_chats": denied_chats,
        "access_review_basis": config.access_review_basis,
        **({} if mailbox_access is None else {"mailbox_access": mailbox_access}),
    }
    # The status of one Channel reads only that Channel's config.
    service.get_channel.assert_awaited_once_with("tg-assistant")
    service.list_channels_async.assert_not_awaited()
    service.denied_chats_async.assert_awaited_once_with("tg-assistant")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "service_method", "service_args"),
    [
        ("channel.access.get", {"id": "tg-assistant"}, "channel_access", ("tg-assistant",)),
        (
            "channel.member_tools.set",
            {"id": "tg-assistant", "policy": {"mode": "none"}},
            "set_channel_member_tools",
            ("tg-assistant", {"mode": "none"}, None),
        ),
        (
            "channel.member_tools.set",
            {"id": "tg-assistant", "access_scope_id": "-100", "policy": None},
            "set_channel_member_tools",
            ("tg-assistant", None, "-100"),
        ),
        (
            "channel.identity.set",
            {"id": "tg-assistant", "user_id": "50"},
            "set_channel_self_user_id",
            ("tg-assistant", "50"),
        ),
        (
            "channel.admin.grant",
            {"id": "tg-assistant", "access_scope_id": "-100", "user_id": "51"},
            "grant_channel_group_admin",
            ("tg-assistant", "-100", "51"),
        ),
        (
            "channel.admin.revoke",
            {"id": "tg-assistant", "access_scope_id": "-100", "user_id": "51"},
            "revoke_channel_group_admin",
            ("tg-assistant", "-100", "51"),
        ),
    ],
)
async def test_channel_access_methods_return_saved_state_without_runtime_reload(
    method: str,
    params: JsonObject,
    service_method: str,
    service_args: tuple[Any, ...],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    saved = {
        "channel_id": "tg-assistant",
        "self_user_id": "50",
        "groups": [{"access_scope_id": "-100", "admin_user_ids": ["50", "51"], "participants": []}],
    }
    service = _channel_service()
    setattr(service, service_method, AsyncMock(return_value=saved))
    state = _state(service)

    result = await rpc_result(state, method, **params)

    assert result == saved
    getattr(service, service_method).assert_awaited_once_with(*service_args)
    # Platform user and group ids stay in the saved state; logs name only the channel.
    external_ids = [str(value) for key, value in params.items() if key != "id"]
    messages = [record.getMessage() for record in caplog.records]
    assert not [value for value in external_ids for message in messages if value in message]


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "failure", "code", "named"),
    [
        (
            "channel.create",
            {**_TELEGRAM, "owner_user_ids": ["50"]},
            None,
            "invalid_request",
            "owner_user_ids",
        ),
        (
            "channel.update",
            {"id": "tg-assistant", "owner_user_ids": ["50"]},
            None,
            "invalid_request",
            "owner_user_ids",
        ),
        # A Channel takes exactly one token source.
        (
            "channel.create",
            {**_TELEGRAM, "token": "secret"},
            None,
            "invalid_request",
            "token",
        ),
        (
            "channel.create",
            {
                "id": "slack",
                "platform": "slack",
                "agent_id": "assistant",
                "token_env_var": "SAME",
                "app_token_env_var": "SAME",
            },
            None,
            "channel_config_error",
            "",
        ),
        (
            "channel.create",
            {**_TELEGRAM, "platform": "../matrix"},
            None,
            "invalid_request",
            "platform",
        ),
        (
            "channel.update",
            {"id": "tg-assistant", "dm_scope": "unsupported"},
            None,
            "invalid_request",
            "dm_scope",
        ),
        (
            "channel.create",
            {**_TELEGRAM, "agent_id": "missing"},
            "unknown_agent",
            "channel_config_error",
            "missing",
        ),
        (
            "channel.update",
            {"id": "tg-assistant", "agent_id": "missing"},
            "unknown_agent",
            "channel_config_error",
            "missing",
        ),
        (
            "channel.create",
            _TELEGRAM,
            ("create_channel", ChannelConfigError("Channel already exists: tg-assistant")),
            "channel_already_exists",
            "tg-assistant",
        ),
        (
            "channel.update",
            {"id": "tg-assistant", "enabled": False},
            ("update_channel", ChannelConfigError("invalid channel config")),
            "channel_config_error",
            "",
        ),
        (
            "channel.status",
            {"id": "missing-channel"},
            None,
            "channel_not_found",
            "missing-channel",
        ),
        # A config that fails to load is reported as such, not as a missing Channel.
        (
            "channel.status",
            {"id": "tg-broken"},
            ("get_channel", ChannelConfigError("Invalid Channel config tg-broken")),
            "channel_config_error",
            "tg-broken",
        ),
        (
            "channel.set_token",
            {"id": "missing-channel", "token": "secret"},
            None,
            "channel_not_found",
            "missing-channel",
        ),
    ],
)
async def test_channel_refusals_store_and_publish_nothing(
    method: str, params: JsonObject, failure: Any, code: str, named: str
) -> None:
    state = _state()
    if failure == "unknown_agent":
        state.runtime.agents.get.side_effect = KeyError("missing")
    elif failure is not None:
        service_method, error = failure
        getattr(state.runtime.channel_service, service_method).side_effect = error

    error = await rpc_error(state, method, **params)

    assert error["code"] == code
    assert named in error["message"]
    assert state.runtime.storage.credentials == {}
    assert resource_changes(state) == []
    if failure is None:
        state.runtime.channel_service.create_channel.assert_not_called()
        state.runtime.channel_service.update_channel.assert_not_called()

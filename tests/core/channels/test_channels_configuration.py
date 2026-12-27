"""Channels: configuration values, validation and the persisted ``channel.json``."""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from core.channels import (
    ChannelConfig,
    ChannelConfigError,
    ChannelError,
    ChannelNotFoundError,
    ChannelStorage,
    channel_database_spec,
    managed_channel_token_env_var,
    validate_channel_data,
    validate_channel_document,
)
from core.channels._email_state import MailboxWatermark
from core.channels.config import EmailSettings, telegram_chats_for
from core.channels.mail import MailboxAccount
from core.channels.state import ChannelStateStore
from core.database import DatabaseFormatError, open_database
from tests.core.channels.channels_test_support import make_config, make_service

_AGENT_ID_SLUG_ERROR = "must be 1-64 characters using only letters, numbers, hyphen, or underscore"
_EMAIL = {
    "address": "bot@example.com",
    "imap_host": "imap.example.com",
    "smtp_host": "smtp.example.com",
}


@pytest.mark.parametrize(
    ("platform", "grants", "path"),
    [
        ("discord", {"other": ["1"]}, "$.telegram_grants"),
        ("telegram", {"other": []}, "$.telegram_grants.other"),
        ("telegram", {"other": ["2"]}, "$.telegram_grants.other"),
        ("telegram", {"assistant": ["1"]}, "$.telegram_grants.assistant"),
        ("telegram", {"other@project": ["1"]}, "$.telegram_grants"),
    ],
)
def test_telegram_grants_validate_the_platform_agent_and_chat_scope(
    platform: str, grants: dict[str, list[str]], path: str
) -> None:
    payload = make_config_payload(platform=platform, allowed_chat_ids=["1"], telegram_grants=grants)
    assert {item.path for item in validate_channel_data(payload) if item.severity == "error"} == {
        path
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("channel_data_directory")
async def test_telegram_grants_shrink_with_the_allowlist_and_end_on_reassignment(
    tmp_path: Path,
) -> None:
    service = make_service(tmp_path, known_agent_ids={"assistant", "other", "third"})
    config = ChannelConfig.from_dict(
        make_config_payload(
            enabled=False,
            allowed_chat_ids=["1", "2"],
            telegram_grants={"other": ["1", "2"], "third": ["2"]},
        )
    )
    try:
        await service.create_channel(config)
        saved = await service.get_channel(config.id)
        assert telegram_chats_for(saved, "other") == ("1", "2")
        assert telegram_chats_for(saved, "assistant") == ()

        await service.update_channel(config.id, allowed_chat_ids=["1"])
        await service.update_channel(config.id, allowed_chat_ids=["1", "2", "3"])
        assert (await service.get_channel(config.id)).telegram_grants == {"other": ["1"]}

        with pytest.raises(ChannelConfigError, match="Unknown agent_id: missing"):
            await service.update_channel(config.id, telegram_grants={"missing": ["1"]})
        assert (await service.get_channel(config.id)).telegram_grants == {"other": ["1"]}

        await service.update_channel(config.id, agent_id="third")
        assert (await service.get_channel(config.id)).telegram_grants == {}
        await service.update_channel(config.id, telegram_grants={"other": ["1"]})
        await service.update_channel(config.id, platform="discord")
        assert (await service.get_channel(config.id)).telegram_grants == {}

        with pytest.raises(ChannelConfigError, match="Set allowed_chat_ids for Telegram"):
            await service.update_channel(
                config.id, platform="telegram", telegram_grants={"other": ["1"]}
            )
        await service.update_channel(
            config.id, platform="telegram", allowed_chat_ids=["1"], telegram_grants={"other": ["1"]}
        )
        assert (await service.get_channel(config.id)).telegram_grants == {"other": ["1"]}
    finally:
        service.close()


def make_config_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "tg-assistant",
        "platform": "telegram",
        "agent_id": "assistant",
        "dm_scope": "per_conversation",
        "allowed_chat_ids": [],
        "token_env_var": "TELEGRAM_BOT_TOKEN_TG_ASSISTANT",
    }
    payload.update(overrides)
    return payload


def _write_channel_json(data_dir: Path, payload: dict[str, Any] | str) -> Path:
    config_dir = data_dir / "channels" / "tg-assistant"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "channel.json"
    text = payload if isinstance(payload, str) else json.dumps(payload)
    config_path.write_text(text, encoding="utf-8")
    return config_path


def test_channel_config_defaults_and_round_trips_gating_fields() -> None:
    defaults = ChannelConfig.from_dict(make_config_payload())
    assert defaults.enabled is True
    assert (defaults.response_mode, defaults.mention_patterns, defaults.observe_unaddressed) == (
        "mention",
        [],
        False,
    )

    config = ChannelConfig.from_dict(
        make_config_payload(
            response_mode="all",
            mention_patterns=["vbot", r"hey\s+bot"],
            observe_unaddressed=True,
        )
    )
    restored = ChannelConfig.from_dict(config.to_dict())

    assert restored.response_mode == "all"
    assert restored.mention_patterns == ["vbot", r"hey\s+bot"]
    assert restored.observe_unaddressed is True
    assert "owner_user_ids" not in config.to_dict()


@pytest.mark.parametrize(
    ("overrides", "path", "message"),
    [
        (
            {"id": "../bad"},
            "$.id",
            "channel_id must contain only letters, numbers, underscore, and hyphen",
        ),
        ({"agent_id": "../bad"}, "$.agent_id", _AGENT_ID_SLUG_ERROR),
        ({"agent_id": "bad/name"}, "$.agent_id", _AGENT_ID_SLUG_ERROR),
        ({"allowed_chat_ids": [True]}, "$.allowed_chat_ids[0]", None),
        ({"allowed_chat_ids": "123"}, "$.allowed_chat_ids", None),
        ({"mention_patterns": ["[invalid"]}, "$.mention_patterns[0]", None),
        ({"mention_patterns": ["a{9999999999}"]}, "$.mention_patterns[0]", None),
        ({"mention_patterns": ["  "]}, "$.mention_patterns[0]", "must be a non-empty string"),
        ({"mention_patterns": None}, "$.mention_patterns", None),
        ({"enabled": "yes"}, "$.enabled", "must be a boolean"),
        ({"observe_unaddressed": "true"}, "$.observe_unaddressed", "must be a boolean"),
        ({"platform": "../unknown"}, "$.platform", None),
        ({"platform": {}}, "$.platform", None),
        ({"settings": []}, "$.settings", None),
        ({"response_mode": "sometimes"}, "$.response_mode", "must be one of: all, mention"),
        (
            {"platform": "whatsapp", "token_env_var": "", "allowed_chat_ids": ["someone"]},
            "$.allowed_chat_ids",
            "WhatsApp supports only the self chat: use ['self'] or []",
        ),
        (
            {"platform": "whatsapp"},
            "$",
            "WhatsApp uses linked-device pairing, not tokens or a server URL",
        ),
        ({"platform": "email"}, "$.email", None),
        (
            {"platform": "email", "email": _EMAIL, "allowed_chat_ids": None},
            "$.allowed_chat_ids",
            None,
        ),
        (
            {"platform": "email", "email": {**_EMAIL, "address": "no-address"}},
            "$.email.address",
            "must be an email address",
        ),
        ({"platform": "email", "email": {**_EMAIL, "imap_port": 0}}, "$.email.imap_port", None),
        (
            {"platform": "email", "email": {**_EMAIL, "smtp_host": "smtp host"}},
            "$.email.smtp_host",
            None,
        ),
        (
            {"platform": "email", "email": {**_EMAIL, "smtp_security": "tls"}},
            "$.email.smtp_security",
            None,
        ),
        ({"platform": "email", "email": {**_EMAIL, "folders": []}}, "$.email.folders", None),
        ({"platform": "email", "email": {**_EMAIL, "folders": [" "]}}, "$.email.folders", None),
        ({"platform": "email", "email": {**_EMAIL, "folders": ["A\t"]}}, "$.email.folders", None),
        (
            {"platform": "email", "email": {**_EMAIL, "trusted_authserv_ids": ["bad; id"]}},
            "$.email.trusted_authserv_ids",
            None,
        ),
        (
            {"platform": "email", "email": {**_EMAIL, "mailbox_access": "true"}},
            "$.email.mailbox_access",
            "must be a boolean",
        ),
        (
            {"platform": "email", "email": _EMAIL, "allowed_chat_ids": ["12345"]},
            "$.allowed_chat_ids[0]",
            "must be an email address",
        ),
        ({"email": _EMAIL}, "$.email", "is only valid for the email platform"),
    ],
)
def test_channel_config_validation_agrees_across_all_entry_points(
    tmp_path: Path, overrides: dict[str, Any], path: str, message: str | None
) -> None:
    payload = make_config_payload(**overrides)

    diagnostics = [
        (item.severity, item.path, item.message) for item in validate_channel_data(payload)
    ]
    assert [(severity, where) for severity, where, _ in diagnostics] == [("error", path)]
    if message is not None:
        assert diagnostics[0][2] == message
    with pytest.raises(ChannelConfigError):
        ChannelConfig.from_dict(payload)
    storage = ChannelStorage(tmp_path)
    with pytest.raises(ChannelConfigError):
        storage.save(ChannelConfig(**payload))
    assert not (tmp_path / "channels").exists()
    # A hand-edited channel.json holding the same value fails on read.
    _write_channel_json(tmp_path, {"format_version": 1, **payload})
    with pytest.raises(ChannelConfigError):
        storage.get("tg-assistant")


def test_channel_config_validation_normalizes_accepted_values_consistently(tmp_path: Path) -> None:
    payload = make_config_payload(
        id=" tg-assistant ", agent_id=" assistant ", allowed_chat_ids=[123, " 456 "]
    )
    assert not any(item.severity == "error" for item in validate_channel_data(payload))
    config = ChannelConfig.from_dict(payload)
    storage = ChannelStorage(tmp_path)
    storage.save(ChannelConfig(**payload))
    assert storage.get("tg-assistant").to_dict() == config.to_dict()
    assert config.agent_id == "assistant"
    assert config.allowed_chat_ids == ["123", "456"]


def test_email_config_fills_its_defaults_and_round_trips(tmp_path: Path) -> None:
    payload = make_config_payload(
        platform="email",
        email={**_EMAIL, "address": " Bot@Example.com ", "smtp_port": 587},
        allowed_chat_ids=[" Me@Example.COM "],
    )
    assert not any(item.severity == "error" for item in validate_channel_data(payload))
    config = ChannelConfig.from_dict(payload)
    storage = ChannelStorage(tmp_path)
    storage.save(config)

    assert storage.get("tg-assistant") == config
    assert config.allowed_chat_ids == ["me@example.com"]
    assert config.to_dict()["email"] == {
        "address": "bot@example.com",
        "username": "bot@example.com",
        "imap_host": "imap.example.com",
        "imap_port": 993,
        "smtp_host": "smtp.example.com",
        "smtp_port": 587,
        "smtp_security": "starttls",
        "folders": ["INBOX"],
        "require_sender_authentication": True,
        "trusted_authserv_ids": [],
        "mailbox_access": False,
    }
    # An update changes the fields it names; derived defaults follow their source.
    assert config.email is not None
    trusted = EmailSettings.from_dict(
        config.email.updated({"trusted_authserv_ids": [" MX.Example.com ", "mx.example.com"]})
    )
    assert trusted.trusted_authserv_ids == ("mx.example.com",)
    folders = EmailSettings.from_dict(
        config.email.updated(
            {"folders": [" Inbox ", "Archiv", "inbox", "INBOX", "archiv", "ınbox", "Archiv\xa0"]}
        )
    )
    storage.save(replace(config, email=folders))
    saved = ChannelStorage(tmp_path).get(config.id).email
    assert saved and saved.folders == (
        " Inbox ",
        "Archiv",
        "INBOX",
        "archiv",
        "ınbox",
        "Archiv\xa0",
    )
    moved = EmailSettings.from_dict(
        config.email.updated({"address": "new@example.com", "smtp_port": 465})
    )
    assert (moved.username, moved.smtp_security, moved.imap_host) == (
        "new@example.com",
        "ssl",
        "imap.example.com",
    )
    # Leaving the email platform drops the mail account with it.
    other = replace(config, platform="telegram", email=None, allowed_chat_ids=[])
    assert "email" not in other.to_dict()


@pytest.mark.asyncio
@pytest.mark.usefixtures("channel_data_directory")
async def test_mailbox_access_follows_the_configured_agent_and_account(tmp_path: Path) -> None:
    service = make_service(tmp_path, known_agent_ids={"assistant", "other"})
    config = ChannelConfig.from_dict(
        make_config_payload(
            platform="email", enabled=False, email={**_EMAIL, "mailbox_access": True}
        )
    )
    try:
        await service.create_channel(config)
        for patch, expected in (
            (
                {
                    "allowed_chat_ids": ["me@example.com"],
                    "email": {"folders": ["INBOX", "Archive"]},
                },
                True,
            ),
            ({"agent_id": "assistant", "email": {"address": " BOT@EXAMPLE.COM "}}, True),
            ({"email": {"imap_host": "another.example.com"}}, False),
            ({"email": {"address": "another@example.com", "mailbox_access": True}}, True),
            ({"agent_id": "other"}, False),
        ):
            await service.update_channel(config.id, **patch)
            saved = await service.get_channel(config.id)
            assert saved.email is not None and saved.email.mailbox_access is expected
    finally:
        service.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
async def test_upgrade_binds_only_trustworthy_legacy_mailboxes_before_a_port_change(
    tmp_path: Path,
) -> None:
    spec = channel_database_spec(tmp_path / "channels.db")
    old_spec = replace(
        spec,
        schema_sql=spec.schema_sql.replace(
            "  account_key TEXT,\n  legacy_receipt INTEGER NOT NULL DEFAULT 0,\n", ""
        ),
        migrations=tuple(
            m for m in spec.migrations if m.name != "channels.0008_email_mailbox_accounts"
        ),
    )
    storage = ChannelStorage(tmp_path)
    settings = EmailSettings.from_dict({**_EMAIL, "imap_port": 1993})
    config = ChannelConfig(
        id="mail",
        platform="email",
        agent_id="assistant",
        token_env_var="MAIL",
        email=settings,
        enabled=True,
    )
    # Config saved in 2026, between two folders' most recent successful syncs.
    for channel_id in ("mail", "other-owner", "disabled", "bad-login"):
        storage.save(replace(config, id=channel_id, enabled=channel_id != "disabled"))
        path = tmp_path / "channels" / channel_id / "channel.json"
        if channel_id == "bad-login":
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["email"]["username"] = "\ud800"
            path.write_text(json.dumps(payload), encoding="utf-8", newline="\n")
        os.utime(path, (1767225600, 1767225600))
    owner = replace(config, agent_id="").mailbox_grant_basis
    before = "2025-12-31T23:59:59.000000Z"
    after = "2026-01-01T00:00:01.000000Z"
    account = "imap.example.com/bot@example.com"
    old = open_database(old_spec)
    try:
        old.write(
            lambda conn: conn.executemany(
                "INSERT INTO channels "
                "(channel_id, platform, conversation_agent_id, conversation_account) "
                "VALUES (?, 'email', 'assistant', ?)",
                [
                    ("mail", owner),
                    ("missing", None),
                    ("other-owner", "a" * 64),
                    ("disabled", owner),
                    ("bad-login", None),
                ],
            )
        )
        old.write(
            lambda conn: conn.executemany(
                "INSERT INTO channel_email_mailboxes "
                "(channel_id, folder, account, uid_validity, last_uid, updated_at) "
                "VALUES (?, ?, ?, 1, 7, ?)",
                [
                    ("mail", "INBOX", account, after),
                    ("mail", "Other", "imap.example.com/another", after),
                    ("mail", "Old", account, before),
                    ("missing", "INBOX", account, after),
                    ("other-owner", "INBOX", account, after),
                    # The old adapter's last write can postdate the port edit and disable.
                    ("disabled", "INBOX", account, after),
                    ("bad-login", "INBOX", account, after),
                ],
            )
        )
    finally:
        old.close()

    service = make_service(tmp_path)
    try:
        await service.update_channel("mail", enabled=False, email={"imap_port": 993})
    finally:
        service.close()
    storage.save(replace(config, id="missing"))
    os.utime(tmp_path / "channels/missing/channel.json", (1767225600, 1767225600))

    state = ChannelStateStore.open(tmp_path)
    try:
        assert state.email.watermark("mail", "INBOX") == MailboxWatermark(
            MailboxAccount.from_settings(settings), 1, 7, legacy_receipt=True
        )
        for channel, folder in (
            ("mail", "Other"),
            ("mail", "Old"),
            ("missing", "INBOX"),
            ("other-owner", "INBOX"),
            ("disabled", "INBOX"),
            ("bad-login", "INBOX"),
        ):
            assert state.email.watermark(channel, folder) == MailboxWatermark(None, 1, 7)
    finally:
        state.close()
    with pytest.raises(DatabaseFormatError):
        open_database(old_spec)


def test_channel_storage_crud_round_trip(tmp_path: Path) -> None:
    storage = ChannelStorage(tmp_path)
    initial = make_config(allowed_chat_ids=[])
    updated = replace(initial, allowed_chat_ids=["12345"], enabled=False)
    assert storage.load_all() == []

    storage.save(initial)
    loaded = storage.get(initial.id)
    listed = storage.load_all()
    assert storage.snapshot() == [initial]
    storage.save(updated)
    assert storage.cached(initial.id) == updated
    detached = storage.snapshot()
    detached[0].allowed_chat_ids.append("caller-only")
    assert storage.cached(initial.id).allowed_chat_ids == ["12345"]
    reloaded = storage.get(initial.id)
    storage.delete(initial.id)
    assert storage.snapshot() == []
    with pytest.raises(ChannelNotFoundError):
        storage.cached(initial.id)

    assert loaded.to_dict() == initial.to_dict()
    assert [item.id for item in listed] == [initial.id]
    assert reloaded.allowed_chat_ids == ["12345"]
    assert reloaded.enabled is False
    with pytest.raises(ChannelNotFoundError, match=initial.id):
        storage.get(initial.id)


@pytest.mark.asyncio
@pytest.mark.usefixtures("channel_data_directory")
async def test_channel_access_mutations_do_not_change_channel_config(tmp_path: Path) -> None:
    ChannelStorage(tmp_path).save(make_config(allowed_chat_ids=["-100"]))
    config_path = tmp_path / "channels" / "tg-assistant" / "channel.json"
    original_config = config_path.read_bytes()
    service = make_service(tmp_path)
    try:
        await service._state.snapshot_participant_access("tg-assistant", "-100", "50", "Alice")
        await service.set_channel_self_user_id("tg-assistant", "50")
        await service.grant_channel_group_admin("tg-assistant", "-100", "51")
        await service.revoke_channel_group_admin("tg-assistant", "-100", "51")
        access = await service.channel_access("tg-assistant")
    finally:
        service.close()

    assert access["self_user_id"] == "50"
    assert config_path.read_bytes() == original_config
    assert not (config_path.parent / "access.json").exists()


def test_unknown_config_fields_are_kept_when_the_channel_is_saved(tmp_path: Path) -> None:
    storage = ChannelStorage(tmp_path)
    config_path = _write_channel_json(
        tmp_path,
        {
            "format_version": 1,
            **make_config_payload(allowed_chat_ids=["-100"], owner_user_ids=[50]),
        },
    )

    config = storage.get("tg-assistant")
    assert [loaded.id for loaded in storage.load_all()] == ["tg-assistant"]
    storage.save(replace(config, enabled=False))

    rewritten = json.loads(config_path.read_text(encoding="utf-8"))
    assert rewritten["format_version"] == 1
    assert rewritten["enabled"] is False
    assert rewritten["owner_user_ids"] == [50]
    assert not (config_path.parent / "access.json").exists()


@pytest.mark.parametrize("stored", ["{", '{"format_version": 2}'])
def test_channel_config_that_fails_to_load_is_never_overwritten(
    tmp_path: Path, stored: str
) -> None:
    config_path = _write_channel_json(tmp_path, stored)

    with pytest.raises(ChannelConfigError, match="Refusing to overwrite Channel config"):
        ChannelStorage(tmp_path).save(make_config())
    assert config_path.read_text(encoding="utf-8") == stored


def test_validate_channel_document_requires_the_current_format_version() -> None:
    payload = make_config_payload()
    assert [item.path for item in validate_channel_document(payload)] == ["$.format_version"]
    assert validate_channel_document({"format_version": 1, **payload}) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_id",
    ["../agents", "..", "foo/bar", "a\\b", "/etc", ".", "tg/../x", "tg-assistant/"],
)
@pytest.mark.usefixtures("channel_data_directory")
async def test_channel_ids_with_path_components_never_reach_the_filesystem(
    tmp_path: Path, bad_id: str
) -> None:
    # A channel id is a storage path segment and delete removes its directory:
    # separators and traversal are refused before any filesystem access.
    storage = ChannelStorage(tmp_path)
    (tmp_path / "channels").mkdir()
    sibling = tmp_path / "agents"
    sibling.mkdir()
    sibling.joinpath("keep.txt").write_text("important", encoding="utf-8")
    service = make_service(tmp_path)
    try:
        with pytest.raises(ChannelConfigError):
            storage.get(bad_id)
        with pytest.raises(ChannelConfigError):
            storage.delete(bad_id)
        # The same guard holds one layer up, where channel.delete RPC enters.
        with pytest.raises(ChannelConfigError):
            await service.delete_channel(bad_id)
    finally:
        service.close()

    assert sibling.joinpath("keep.txt").read_text(encoding="utf-8") == "important"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["invalid", "unreadable-file", "unreadable-directory"])
@pytest.mark.usefixtures("channel_data_directory")
async def test_an_invalid_config_is_skipped_by_listings_and_refused_when_read_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    deny_access: Callable[[Path], None],
    failure: str,
) -> None:
    storage = ChannelStorage(tmp_path)
    storage.save(make_config("tg-valid"))
    broken_dir = tmp_path / "channels" / "tg-broken"
    broken_dir.mkdir(parents=True)
    broken_dir.joinpath("channel.json").write_text(
        json.dumps(
            {"format_version": 1, **make_config("tg-broken").to_dict(), "enabled": "not-a-bool"}
        ),
        encoding="utf-8",
    )
    service = make_service(tmp_path)
    if failure != "invalid":
        deny_access(broken_dir / "channel.json" if failure == "unreadable-file" else broken_dir)
    assert storage.platforms() == {"tg-broken": None, "tg-valid": "telegram"}
    if failure == "unreadable-directory":
        with pytest.raises(ChannelError) as undeletable:
            storage.delete("tg-broken")
        assert not isinstance(undeletable.value, ChannelNotFoundError)
    loop_thread = threading.get_ident()
    off_loop_reads: list[bool] = []

    def recorded(read: Any) -> Any:
        def call(*args: Any) -> Any:
            off_loop_reads.append(threading.get_ident() != loop_thread)
            return read(*args)

        return call

    for name in ("get", "load_all"):
        monkeypatch.setattr(service._storage, name, recorded(getattr(service._storage, name)))
    try:
        with caplog.at_level(logging.WARNING):
            listed = await service.list_channels_async()
        valid = await service.get_channel("tg-valid")
        with pytest.raises(ChannelError) as refused:
            await service.get_channel("tg-broken")
        assert not isinstance(refused.value, ChannelNotFoundError)
        with pytest.raises(ChannelNotFoundError):
            await service.get_channel("tg-missing")
        # Prompt and Tool registration read the published owner view without I/O.
        assert [config.id for config in service.list_channels()] == ["tg-valid"]
        assert service.enabled_channel_platforms() == {"telegram"}
        with pytest.raises(ChannelError) as cached_refused:
            service._storage.cached("tg-broken")
        assert not isinstance(cached_refused.value, ChannelNotFoundError)
    finally:
        service.close()

    # A listing skips one corrupt config (logged), so the rest stay loadable;
    # reading that Channel alone reports why it cannot load.
    assert [config.id for config in listed] == ["tg-valid"]
    assert any("tg-broken" in record.getMessage() for record in caplog.records)
    assert valid.to_dict() == make_config("tg-valid").to_dict()
    # Every read runs on the channels.db worker pool, never on the Event Loop.
    assert off_loop_reads == [True, True, True, True]


def test_managed_channel_token_env_var_is_safe_and_collision_free() -> None:
    assert managed_channel_token_env_var("tg-main") == "VBOT_CHANNEL_TOKEN__74672D6D61696E"
    assert managed_channel_token_env_var("a-b") != managed_channel_token_env_var("a_b")
    assert managed_channel_token_env_var("main") != managed_channel_token_env_var("MAIN")


def test_unavailable_platform_configuration_remains_readable(tmp_path: Path) -> None:
    config = ChannelConfig.from_dict(
        make_config_payload(
            platform="matrix",
            token_env_var="",
            enabled=False,
            settings={"homeserver": "https://chat.example", "rooms": ["team"]},
        )
    )
    storage = ChannelStorage(tmp_path)
    storage.save(config)
    assert storage.get(config.id) == config
    assert ChannelConfig.from_dict(config.to_dict()) == config

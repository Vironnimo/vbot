"""Channel state in channels.db: registry, access, routing, bindings, receipts, owed
replies, polling."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import core.channels._state_schema as schema_module
import core.channels.state as state_module
from core.channels import ChannelConfigError, ChannelError, ChannelNotFoundError
from core.channels._telegram_inbox import TelegramInput
from core.channels.adapter import (
    PendingReply,
    ReplyPlanFacts,
    RouteFacts,
    RunButtonBinding,
    RunButtonClaim,
)
from core.channels.state import ChannelStateStore
from core.database import (
    APPLICATION_IDS,
    DatabaseFormatError,
    DatabaseUnavailableError,
    open_database,
    write_bootstrap_marker,
)
from core.runtime.databases import canonical_database_specs
from core.utils.timestamps import format_canonical_timestamp, utc_now_timestamp
from tests.core.channels.channels_test_support import checkpoint_telegram_update

_STATE_TABLES = (
    "channel_admins",
    "channel_member_tool_policies",
    "channel_member_tools",
    "channel_participants",
    "channel_conversations",
    "channel_run_buttons",
    "channel_received",
    "channel_pending_replies",
    "channel_polling",
    "channel_telegram_inbox",
    "channel_telegram_outbound",
)

_BOT = 7001
_OTHER_BOT = 7002


def _open(data_dir: Path) -> ChannelStateStore:
    if not (data_dir / "data-store.json").exists():
        write_bootstrap_marker(data_dir)
    return ChannelStateStore.open(data_dir)


@pytest.fixture
def store(channel_data_directory: Path) -> Iterator[ChannelStateStore]:
    state = ChannelStateStore.open(channel_data_directory)
    state.reset("tg", "telegram")
    try:
        yield state
    finally:
        state.close()


def _binding(binding_id: str = "binding", *, thread_id: str | None = None) -> RunButtonBinding:
    return RunButtonBinding(
        id=binding_id,
        platform_target="-100",
        thread_id=thread_id,
        origin_session_id="origin",
        original_button_data=("run:yes", "run:no"),
        created_at=utc_now_timestamp(),
    )


def _owed(
    reply_id: str,
    owner: str,
    *,
    channel_id: str = "tg",
    created_at: str | None = None,
    run_id: str | None = None,
) -> PendingReply:
    return PendingReply(
        id=reply_id,
        reply_plan=ReplyPlanFacts(
            channel_id=channel_id,
            platform_target="-100",
            reply_to_message_id="9",
            thread_id="7",
        ),
        owner=owner,
        created_at=created_at or utc_now_timestamp(),
        route=None if run_id is None else RouteFacts(agent_id="assistant", session_id="ses"),
        run_id=run_id,
    )


def _row_counts(state: ChannelStateStore, channel_id: str) -> dict[str, int]:
    with state.database.read() as connection:
        return {
            table: int(
                connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE channel_id = ?", (channel_id,)
                ).fetchone()[0]
            )
            for table in _STATE_TABLES
        }


async def _fill(state: ChannelStateStore, channel_id: str, *, telegram: bool = True) -> None:
    await state.snapshot_participant_access(channel_id, "-100", "50", "Alice")
    await state.grant_group_admin(channel_id, "-100", "50")
    await state.set_member_tools(channel_id, {"mode": "selected", "allowed": ["read"]}, "-100")
    await state.record_received(channel_id, "-100:1")
    state.point_conversation(channel_id, f"ch-{channel_id}--100", "group", "ses_next")
    state.save_run_button_binding(channel_id, _binding())
    await checkpoint_telegram_update(state.telegram_inbox(channel_id, _BOT, "owner"), 42)
    if telegram:
        state.record_telegram_messages(
            channel_id, _BOT, "-100", "7", (18,), RouteFacts("agent", "ses", "gen")
        )
    state.owe_reply(channel_id, _owed("owed", "engine", channel_id=channel_id))


def test_channels_db_is_a_canonical_database_of_the_data_directory(tmp_path: Path) -> None:
    specs = {spec.name: spec for spec in canonical_database_specs(tmp_path)}

    assert specs["channels"].path == tmp_path / "channels.db"
    assert specs["channels"].application_id == APPLICATION_IDS["channels"] == 0x56424348


@pytest.mark.asyncio
async def test_state_writes_for_an_unregistered_channel_are_refused(
    store: ChannelStateStore,
) -> None:
    refused = [
        lambda: store.snapshot_participant_access("gone", "-100", "50", "Alice"),
        lambda: store.set_self_user_id("gone", "50"),
        lambda: store.grant_group_admin("gone", "-100", "50"),
        lambda: store.revoke_group_admin("gone", "-100", "50"),
        lambda: store.record_received("gone", "-100:1"),
        lambda: store.access_state("gone"),
    ]
    for operation in refused:
        with pytest.raises(ChannelNotFoundError, match="gone"):
            await operation()
    with pytest.raises(ChannelNotFoundError):
        store.point_conversation("gone", "ch-gone-1", "direct", "ses_next")
    with pytest.raises(ChannelNotFoundError):
        store.save_run_button_binding("gone", _binding())
    with pytest.raises(ChannelNotFoundError):
        store.telegram_inbox("gone", _BOT, "owner").receive([TelegramInput(7, None)])
    with pytest.raises(ChannelNotFoundError):
        store.owe_reply("gone", _owed("owed", "engine", channel_id="gone"))
    with pytest.raises(ChannelNotFoundError):
        store.record_telegram_messages("gone", _BOT, "-100", None, (1,), RouteFacts("agent", "s"))

    assert _row_counts(store, "gone") == dict.fromkeys(_STATE_TABLES, 0)


@pytest.mark.asyncio
async def test_unregister_deletes_every_row_of_only_that_channel(
    store: ChannelStateStore,
) -> None:
    store.reset("other", "telegram")
    await _fill(store, "tg")
    await _fill(store, "other")

    inbox = store.telegram_inbox("tg", _BOT, "owner")
    store.unregister("tg")

    assert _row_counts(store, "tg") == dict.fromkeys(_STATE_TABLES, 0)
    assert _row_counts(store, "other") == dict.fromkeys(_STATE_TABLES, 1)
    assert store.role_for("tg", "-100", "50") == "member"
    assert store.role_for("other", "-100", "50") == "admin"
    with pytest.raises(ChannelNotFoundError):
        inbox.checkpoint((42,))


@pytest.mark.asyncio
async def test_reset_gives_a_reused_channel_id_empty_state(store: ChannelStateStore) -> None:
    await _fill(store, "tg")

    store.reset("tg", "telegram")

    assert _row_counts(store, "tg") == dict.fromkeys(_STATE_TABLES, 0)
    assert await store.access_state("tg") == {
        "channel_id": "tg",
        "self_user_id": None,
        "member_tools": {"mode": "selected", "allowed": ["web_search", "web_fetch"]},
        "groups": [],
    }
    assert store.role_for("tg", "-100", "50") == "member"


def _platforms(state: ChannelStateStore) -> dict[str, str | None]:
    with state.database.read() as connection:
        return dict(connection.execute("SELECT channel_id, platform FROM channels").fetchall())


@pytest.mark.asyncio
async def test_a_platform_change_resets_state_but_keeps_the_main_conversation(
    store: ChannelStateStore,
) -> None:
    store.reset("other", "telegram")
    for channel_id in ("tg", "other"):
        await _fill(store, channel_id)
        await store.set_self_user_id(channel_id, "50")
        store.point_conversation(channel_id, f"ch-{channel_id}-main", "direct", "ses_main")

    assert store.bind_platform("tg", "telegram") is False
    assert _row_counts(store, "tg")["channel_conversations"] == 2

    assert store.bind_platform("tg", "discord") is True

    counts = _row_counts(store, "tg")
    assert counts == {**dict.fromkeys(_STATE_TABLES, 0), "channel_conversations": 1}
    assert store.active_session_id("tg", "ch-tg-main") == "ses_main"
    assert store.active_session_id("tg", "ch-tg--100") is None
    assert await store.access_state("tg") == {
        "channel_id": "tg",
        "self_user_id": None,
        "member_tools": {"mode": "selected", "allowed": ["web_search", "web_fetch"]},
        "groups": [],
    }
    assert store.role_for("tg", "-100", "50") == "member"
    assert store.load_update_offset("tg", _BOT) == 0
    assert _platforms(store) == {"tg": "discord", "other": "telegram"}
    # Another Channel keeps its state and roles.
    assert _row_counts(store, "other") == {
        **dict.fromkeys(_STATE_TABLES, 1),
        "channel_conversations": 2,
    }
    assert store.role_for("other", "-100", "50") == "admin"
    with pytest.raises(ChannelNotFoundError):
        store.bind_platform("gone", "discord")


@pytest.mark.asyncio
async def test_adopt_records_platforms_and_resets_state_recorded_for_another(
    tmp_path: Path,
) -> None:
    state = _open(tmp_path)
    try:
        state.reset("tg", "telegram")
        state.adopt({"legacy": None})
        for channel_id in ("tg", "legacy"):
            await _fill(state, channel_id, telegram=(channel_id == "tg"))
            state.point_conversation(channel_id, f"ch-{channel_id}-main", "direct", "ses_main")

        # Configured Channels on their recorded platform keep their state; a new
        # one is registered with empty state.
        assert state.adopt({"tg": "telegram", "legacy": None, "discord-main": "discord"}) == []
        assert _row_counts(state, "tg") == {
            **dict.fromkeys(_STATE_TABLES, 1),
            "channel_conversations": 2,
        }
        assert (await state.access_state("discord-main"))["groups"] == []

        # An unreadable config registers its Channel and keeps what was recorded.
        assert state.adopt({"tg": None, "legacy": None, "new": None}) == []
        assert _platforms(state) == {
            "tg": "telegram",
            "legacy": None,
            "discord-main": "discord",
            "new": None,
        }

        # A first recorded platform keeps the state; another platform resets it.
        assert state.adopt({"tg": "slack", "legacy": "slack", "new": "discord"}) == ["tg"]

        assert _platforms(state) == {
            "tg": "slack",
            "legacy": "slack",
            "discord-main": "discord",
            "new": "discord",
        }
        assert _row_counts(state, "tg") == {
            **dict.fromkeys(_STATE_TABLES, 0),
            "channel_conversations": 1,
        }
        assert state.active_session_id("tg", "ch-tg-main") == "ses_main"
        assert state.role_for("tg", "-100", "50") == "member"
        assert _row_counts(state, "legacy") == {
            **dict.fromkeys(_STATE_TABLES, 1),
            "channel_conversations": 2,
            "channel_telegram_outbound": 0,
        }
        assert state.role_for("legacy", "-100", "50") == "admin"
    finally:
        state.close()


@pytest.mark.asyncio
async def test_group_access_is_durable_and_scoped_per_group(tmp_path: Path) -> None:
    state = _open(tmp_path)
    state.reset("tg", "telegram")
    role, _ = await state.snapshot_participant_access("tg", "-100", "50", "Alice")
    assert role == "member"
    role, _ = await state.snapshot_participant_access("tg", "-100", "51", "  Bob  ")
    assert role == "member"
    role, _ = await state.snapshot_participant_access("tg", "-200", "51", "")
    assert role == "member"

    await state.set_self_user_id("tg", "50")
    await state.grant_group_admin("tg", "-100", "51")
    await state.revoke_group_admin("tg", "-100", "50")
    role, _ = await state.snapshot_participant_access("tg", "-200", "50", "Alice")
    assert role == "admin"

    assert state.role_for("tg", "-100", "50") == "admin"
    assert state.role_for("tg", "-100", "51") == "admin"
    assert state.role_for("tg", "-200", "51") == "member"
    await state.set_member_tools("tg", {"mode": "all"})
    await state.set_member_tools("tg", {"mode": "none"}, "-100")
    state.database.write(
        lambda conn: conn.execute(
            "INSERT INTO channel_member_tool_policies VALUES ('tg', '-300', 'unknown')"
        )
    )
    state.close()

    reloaded = _open(tmp_path)
    try:
        access = await reloaded.access_state("tg")
        assert access["self_user_id"] == "50"
        assert access["member_tools"] == {"mode": "all"}
        assert reloaded.member_tools_for("tg", "-100").mode == "none"
        assert reloaded.member_tools_for("tg", "-200").mode == "all"
        assert reloaded.member_tools_for("tg", "-300").mode == "none"
        with reloaded.database.read() as connection:
            assert (
                connection.execute(
                    "SELECT mode FROM channel_member_tool_policies WHERE access_scope_id = '-300'"
                ).fetchone()[0]
                == "unknown"
            )
        await reloaded.set_member_tools("tg", {"mode": "selected", "allowed": ["read"]}, "-300")
        assert reloaded.member_tools_for("tg", "-300").allowed == ("read",)
        groups = {group["access_scope_id"]: group for group in access["groups"]}
        assert groups["-100"]["admin_user_ids"] == ["50", "51"]
        assert groups["-200"]["admin_user_ids"] == ["50"]
        participants = groups["-100"]["participants"]
        assert [(item["user_id"], item["display_name"], item["role"]) for item in participants] == [
            ("50", "Alice", "admin"),
            ("51", "Bob", "admin"),
        ]
        assert [
            (item["user_id"], item["display_name"]) for item in groups["-200"]["participants"]
        ] == [
            ("50", "Alice"),
            ("51", "51"),
        ]
        for item in participants:
            assert datetime.strptime(item["last_seen_at"], "%Y-%m-%dT%H:%M:%S.%fZ")
        assert reloaded.role_for("tg", "-100", "51") == "admin"

        assert groups["-100"]["member_tools"] == {"mode": "none"}
        assert groups["-200"]["member_tools"] is None
        assert groups["-200"]["effective_member_tools"] == {"mode": "all"}
        await reloaded.set_member_tools("tg", None, "-100")
        assert reloaded.member_tools_for("tg", "-100").mode == "all"
        await reloaded.set_member_tools("tg", {"mode": "selected", "allowed": ["future_tool"]})
        assert reloaded.member_tools_for("tg", "-100").allowed == ("future_tool",)
        await reloaded.revoke_group_admin("tg", "-100", "51")
        assert reloaded.role_for("tg", "-100", "51") == "member"
    finally:
        reloaded.close()


@pytest.mark.asyncio
async def test_own_identity_must_have_been_seen(store: ChannelStateStore) -> None:
    with pytest.raises(ChannelConfigError, match="has not been seen: 50"):
        await store.set_self_user_id("tg", "50")
    with pytest.raises(ChannelConfigError, match="user_id must be a non-empty string"):
        await store.grant_group_admin("tg", "-100", "  ")


@pytest.mark.asyncio
async def test_role_checks_read_committed_access_without_storage(
    store: ChannelStateStore,
) -> None:
    await store.snapshot_participant_access("tg", "-100", "50", "Alice")
    await store.grant_group_admin("tg", "-100", "51")
    await store.set_self_user_id("tg", "50")

    store.close()

    assert store.role_for("tg", "-100", "51") == "admin"
    assert store.role_for("tg", "-200", "51") == "member"
    assert store.role_for("tg", "-200", "50") == "admin"


@pytest.mark.asyncio
async def test_async_state_work_runs_on_the_channel_pool_until_closed(tmp_path: Path) -> None:
    state = _open(tmp_path)
    state.reset("tg", "telegram")
    caller = threading.get_ident()
    writers: list[int] = []
    original_write = state.database.write

    def spy(operation, **kwargs):  # type: ignore[no-untyped-def]
        writers.append(threading.get_ident())
        return original_write(operation, **kwargs)

    def point() -> str:
        state.point_conversation("tg", "anchor", "direct", "active")
        return threading.current_thread().name

    state.database.write = spy  # type: ignore[method-assign]
    try:
        role, _ = await state.snapshot_participant_access("tg", "-100", "50", "Alice")
        assert role == "member"
    finally:
        del state.database.write
    assert writers and caller not in writers
    assert (await state.run_async(point)).startswith("vbot-db-channels")
    assert state.active_session_id("tg", "anchor") == "active"
    state.close()

    with pytest.raises(DatabaseUnavailableError):
        await state.run_async(point)


@pytest.mark.asyncio
async def test_group_access_migration_merges_groups_and_removes_old_scope(
    store: ChannelStateStore,
) -> None:
    await store.snapshot_participant_access("tg", "-100", "50", "Alice")
    await store.snapshot_participant_access("tg", "-200", "51", "Bob")
    await store.snapshot_participant_access("tg", "-200", "50", "Old Alice")
    await store.snapshot_participant_access("tg", "-100", "50", "Alice")
    await store.grant_group_admin("tg", "-100", "50")
    await store.grant_group_admin("tg", "-200", "51")
    await store.set_member_tools("tg", {"mode": "selected", "allowed": ["read"]}, "-100")
    await store.set_member_tools("tg", {"mode": "selected", "allowed": ["web_fetch"]}, "-200")

    # Earlier releases persisted the caller's raw spelling.
    store.save_run_button_binding(
        "tg", replace(_binding("old-button", thread_id="07"), platform_target="-0100")
    )
    store.reset("other", "telegram")
    store.save_run_button_binding("other", _binding("old-button", thread_id="7"))
    origin = RouteFacts("agent", "ses_from", "gen_from")
    destination = RouteFacts("agent", "ses_to", "gen_to")
    store.record_telegram_messages("tg", _BOT, "-100", "7", (22, 23), origin)
    store.record_telegram_messages("tg", _BOT, "-200", "7", (22,), destination)
    store.migrate_group_access("tg", "-100", "-200")

    claim = store.claim_run_button_binding
    assert (
        claim("tg", "old-button", platform_target="-100", thread_id="7").status == "target_mismatch"
    )
    assert (
        claim("tg", "old-button", platform_target="-200", thread_id="8").status == "target_mismatch"
    )
    assert claim("tg", "old-button", platform_target="-200", thread_id="7").status == "claimed"
    assert claim("other", "old-button", platform_target="-100", thread_id="7").status == "claimed"
    store.finish_run_button_claim("tg", "old-button")
    store.finish_run_button_claim("other", "old-button")
    lookup = store.telegram_message_origin
    assert lookup("tg", _BOT, "-100", 22, thread_id="7") == origin
    assert lookup("tg", _BOT, "-200", 22, thread_id="7") == destination
    assert lookup("tg", _BOT, "-200", 23, thread_id="7") is None

    access = await store.access_state("tg")
    assert [group["access_scope_id"] for group in access["groups"]] == ["-200"]
    group = access["groups"][0]
    assert group["admin_user_ids"] == ["50", "51"]
    assert group["member_tools"] == {"mode": "selected", "allowed": ["web_fetch"]}
    assert [
        (participant["user_id"], participant["display_name"])
        for participant in group["participants"]
    ] == [("50", "Alice"), ("51", "Bob")]
    assert store.role_for("tg", "-200", "50") == "admin"
    # Previously admitted work follows the moved group's current role.
    assert store.role_for("tg", "-100", "50") == "admin"

    store.migrate_group_access("tg", "-100", "-200")
    assert await store.access_state("tg") == access
    store.migrate_group_access("tg", "-200", "-300")
    assert store.member_tools_for("tg", "-300").allowed == ("web_fetch",)
    assert store.member_tools_for("tg", "-200").allowed == ("web_fetch",)
    assert store.member_tools_for("tg", "-100").allowed == ("web_fetch",)


def test_conversation_pointers_restore_only_their_own_navigation(
    store: ChannelStateStore,
) -> None:
    anchor = "ch-tg--100"
    assert store.active_session_id("tg", anchor) is None

    previous = store.point_conversation("tg", anchor, "group", "ses_tap")
    assert previous == (None, None)
    store.restore_conversation_pointer("tg", anchor, previous, expected_session_id="ses_tap")
    assert store.active_session_id("tg", anchor) is None

    assert store.point_conversation("tg", anchor, "group", "ses_new") == (None, None)
    previous = store.point_conversation("tg", anchor, "group", "ses_tap")
    assert previous == ("ses_new", None)
    assert store.point_conversation("tg", anchor, "group", "ses_later") == ("ses_tap", None)
    store.restore_conversation_pointer("tg", anchor, previous, expected_session_id="ses_tap")
    assert store.active_session_id("tg", anchor) == "ses_later"

    with pytest.raises(Exception, match="conversation kind"):
        store.point_conversation("tg", anchor, "channel", "ses_x")


def test_run_button_claims_are_atomic_and_consumed_rows_block_replays(
    tmp_path: Path,
) -> None:
    state = _open(tmp_path)
    state.reset("tg", "telegram")
    state.save_run_button_binding("tg", _binding())
    barrier = threading.Barrier(8)
    statuses: list[str] = []
    lock = threading.Lock()

    def claim() -> None:
        barrier.wait()
        result = state.claim_run_button_binding(
            "tg", "binding", platform_target="-100", thread_id=None
        )
        with lock:
            statuses.append(result.status)

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    state.close()

    assert sorted(statuses) == ["claimed", *["consumed"] * 7]
    reopened = _open(tmp_path)
    try:
        replay = reopened.claim_run_button_binding(
            "tg", "binding", platform_target="-100", thread_id=None
        )
        assert replay.status == "consumed"
        assert replay.binding is not None and replay.binding.consumed
        assert replay.binding.original_button_data == ("run:yes", "run:no")
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_upgrade_preserves_the_explicit_member_tool_selection(
    tmp_path: Path,
) -> None:
    write_bootstrap_marker(tmp_path)
    spec = schema_module.channel_database_spec(tmp_path / "channels.db")
    old_spec = replace(
        spec,
        migrations=tuple(
            migration
            for migration in spec.migrations
            if migration.name != "channels.0004_telegram_member_tools"
        ),
    )
    old = ChannelStateStore(open_database(old_spec))
    try:
        for channel_id, platform in (("tg", "telegram"), ("dc", "discord")):
            old.reset(channel_id, platform)
            await old.set_member_tools(
                channel_id, {"mode": "selected", "allowed": ["channel_send", "read"]}, "-100"
            )
        await old.set_member_tools("tg", {"mode": "selected", "allowed": ["read"]})
    finally:
        old.close()

    current = _open(tmp_path)
    try:
        assert current.member_tools_for("tg", "-100").allowed == ("channel_send", "read")
        assert current.member_tools_for("tg", "").allowed == ("read",)
        assert current.member_tools_for("dc", "-100").allowed == ("channel_send", "read")
    finally:
        current.close()


def test_run_button_origin_uses_the_verified_bot_and_survives_an_additive_upgrade(
    tmp_path: Path,
) -> None:
    write_bootstrap_marker(tmp_path)
    spec = schema_module.channel_database_spec(tmp_path / "channels.db")
    old_spec = replace(
        spec,
        schema_sql=spec.schema_sql.replace("  origin_agent_id TEXT,\n", "")
        .replace("  origin_generation_id TEXT,\n", "")
        .replace("  origin_agent_identity TEXT,\n", "")
        .replace("  bot_id INTEGER CHECK (bot_id IS NULL OR bot_id > 0),\n", "", 1),
        migrations=tuple(
            migration
            for migration in spec.migrations
            if migration.name != "channels.0003_telegram_outbound_routes"
        ),
    )
    legacy = _binding("legacy")
    old = ChannelStateStore(open_database(old_spec))
    try:
        old.reset("tg", "telegram")
        old.database.write(
            lambda connection: connection.execute(
                "INSERT INTO channel_run_buttons "
                "(channel_id, binding_id, platform_target, thread_id, origin_session_id, "
                "button_data_json, created_at) "
                "VALUES ('tg', 'legacy', '-100', '1', 'origin', ?, ?)",
                ('["run:yes", "run:no"]', legacy.created_at),
            )
        )
    finally:
        old.close()

    current = _open(tmp_path)
    binding = replace(
        _binding("shared"),
        origin_agent_id="reporter",
        origin_generation_id="gen_original",
        bot_id=_BOT,
        origin_agent_identity="reporter-created",
    )
    try:
        for chat, topic in (("-200", None), ("-100", "7")):
            assert (
                current.claim_run_button_binding(
                    "tg", "legacy", platform_target=chat, thread_id=topic
                ).status
                == "target_mismatch"
            )
        legacy_claim = current.claim_run_button_binding(
            "tg", "legacy", platform_target="-100", thread_id=None
        )
        assert legacy_claim.status == "claimed"
        assert legacy_claim.binding == replace(legacy, consumed=True)
        current.save_run_button_binding("tg", binding)
    finally:
        current.close()

    reopened = _open(tmp_path)
    try:
        assert (
            reopened.claim_run_button_binding(
                "tg", "legacy", platform_target="-100", thread_id=None
            ).status
            == "consumed"
        )

        def claim(bot_id: int | None) -> RunButtonClaim:
            return reopened.claim_run_button_binding(
                "tg", "shared", platform_target="-100", thread_id=None, bot_id=bot_id
            )

        assert claim(None).status == "target_mismatch"
        assert claim(_OTHER_BOT).status == "target_mismatch"
        assert claim(_BOT).binding == replace(binding, consumed=True)
    finally:
        reopened.close()
    with pytest.raises(DatabaseFormatError, match="telegram_outbound_routes"):
        open_database(old_spec)


def test_run_button_claims_check_target_and_thread_and_can_be_restored(
    store: ChannelStateStore,
) -> None:
    store.save_run_button_binding("tg", replace(_binding(thread_id="07"), platform_target="-0100"))

    def claim(target: str, thread_id: str | None) -> str:
        return store.claim_run_button_binding(
            "tg", "binding", platform_target=target, thread_id=thread_id
        ).status

    assert claim("-200", "7") == "target_mismatch"
    assert claim("-100", None) == "target_mismatch"
    assert (
        store.claim_run_button_binding(
            "other", "binding", platform_target="-100", thread_id="7"
        ).status
        == "missing"
    )
    assert claim("-100", "7") == "claimed"
    assert claim("-100", "7") == "consumed"

    assert store.restore_run_button_binding("tg", "binding") is True
    assert store.restore_run_button_binding("tg", "binding") is True
    assert claim("-100", "7") == "claimed"

    store.discard_run_button_binding("tg", "binding")
    assert claim("-100", "7") == "missing"
    assert store.restore_run_button_binding("tg", "binding") is False

    store.save_run_button_binding("tg", replace(_binding(thread_id="1"), platform_target="100"))
    assert claim("100", None) == "target_mismatch"
    assert claim("100", "1") == "claimed"
    store.discard_run_button_binding("tg", "binding")

    # SQLite's permissive numeric casts and other platforms' textual IDs
    # must never authorize a callback for a different stored destination.
    store.save_run_button_binding("tg", _binding(thread_id="7suffix"))
    assert claim("-100", "7") == "target_mismatch"
    store.reset("opaque", "other")
    store.save_run_button_binding("opaque", _binding(thread_id="07"))
    assert (
        store.claim_run_button_binding(
            "opaque", "binding", platform_target="-100", thread_id="7"
        ).status
        == "target_mismatch"
    )


def test_run_button_retention_keeps_unused_and_unfinished_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = datetime(2026, 9, 1, tzinfo=UTC)
    now = first
    monkeypatch.setattr(state_module, "utc_now_timestamp", lambda: format_canonical_timestamp(now))
    state = _open(tmp_path)
    state.reset("tg", "telegram")
    try:
        for name in ("expired", "active", "pending", "running"):
            state.save_run_button_binding("tg", _binding(name))
            assert (
                state.claim_run_button_binding(
                    "tg", name, platform_target="-100", thread_id=None
                ).status
                == "claimed"
            )
            if name != "active":
                state.finish_run_button_claim("tg", name)
        state.save_run_button_binding("tg", _binding("unused"))
        now += timedelta(microseconds=1)
        state.save_run_button_binding(
            "tg",
            replace(
                _binding("recent"),
                created_at=format_canonical_timestamp(first - timedelta(days=100)),
            ),
        )
        assert (
            state.claim_run_button_binding(
                "tg", "recent", platform_target="-100", thread_id=None
            ).status
            == "claimed"
        )
        state.finish_run_button_claim("tg", "recent")

        now = first + state_module.RUN_BUTTON_RETENTION
        state.owe_reply("tg", replace(_owed("queued", "engine"), binding_id="pending"))
        state.owe_reply("tg", replace(_owed("work", "engine"), binding_id="running"))
        state.owe_reply("tg", _owed("work", "engine", run_id="run-1"))
        replies, dropped = state.take_pending_replies("tg", "reader")
        assert dropped == 0
        assert {reply.binding_id for reply in replies} == {"pending", "running"}

        assert state.prune_run_button_bindings() == 1
        for name in ("active", "pending", "running", "recent"):
            assert (
                state.claim_run_button_binding(
                    "tg", name, platform_target="-100", thread_id=None
                ).status
                == "consumed"
            )
        # Compensation can still restore its old claim; it becomes pending again.
        assert state.restore_run_button_binding("tg", "active")
        state.finish_run_button_claim("tg", "active")
        state.settle_reply("tg", "queued")
        state.settle_reply("tg", "work")
        assert state.prune_run_button_bindings() == 2
    finally:
        state.close()

    # Expired taps remain terminal after restart; never-used and restored taps survive.
    reopened = _open(tmp_path)
    try:
        for name in ("expired", "pending", "running"):
            assert (
                reopened.claim_run_button_binding(
                    "tg", name, platform_target="-100", thread_id=None
                ).status
                == "missing"
            )
        for name in ("unused", "active"):
            assert (
                reopened.claim_run_button_binding(
                    "tg", name, platform_target="-100", thread_id=None
                ).status
                == "claimed"
            )
            reopened.finish_run_button_claim("tg", name)
    finally:
        reopened.close()


def test_owed_replies_are_sent_at_most_once_and_handed_on_by_owner(
    store: ChannelStateStore,
) -> None:
    old = format_canonical_timestamp(
        datetime.now(UTC) - timedelta(seconds=state_module.PENDING_REPLY_RETENTION_SECONDS + 60)
    )
    earlier = format_canonical_timestamp(datetime.now(UTC) - timedelta(minutes=5))
    store.owe_reply("tg", _owed("mine", "current"))
    store.owe_reply("tg", _owed("expired", "ended", created_at=old))
    store.owe_reply("tg", _owed("in-flight", "ended"))
    store.owe_reply("tg", _owed("answer", "ended", created_at=earlier))
    keyboard = {
        "buttons": [[{"label": "Retry", "data": "run:done", "future_button_field": 1}]],
        "future_keyboard_field": {"keep": True},
    }
    store.owe_reply("tg", replace(_owed("notice", "ended"), retry_keyboard=keyboard))
    # A Run's answer takes over the record of the work it answers.
    store.owe_reply("tg", _owed("answer", "ended", run_id="run-1"))

    # A claim succeeds once; a released claim can be taken again.
    assert store.claim_reply("tg", "in-flight") is True
    assert store.claim_reply("tg", "in-flight") is False
    assert store.claim_reply("tg", "notice") is True
    store.release_reply("tg", "notice")

    replies, dropped = store.take_pending_replies("tg", "current")

    # The current engine's own replies stay with it; a reply left mid-send or owed
    # too long is dropped, never sent.
    assert dropped == 2
    assert [(reply.id, reply.run_id) for reply in replies] == [
        ("answer", "run-1"),
        ("notice", None),
    ]
    answer = replies[0]
    assert answer.retry_keyboard is None
    assert replies[1].retry_keyboard == keyboard
    store.owe_reply("tg", replies[1])
    assert store.take_pending_replies("tg", "current")[0][1].retry_keyboard == keyboard
    assert answer.created_at == earlier
    assert answer.route == RouteFacts(agent_id="assistant", session_id="ses")
    assert answer.reply_plan == ReplyPlanFacts(
        channel_id="tg", platform_target="-100", reply_to_message_id="9", thread_id="7"
    )

    # The current engine relays the same Run while its recovery scan waits.
    # Only that destination is covered by the claim, even after a restart.
    store.owe_reply("tg", replace(answer, id="live", owner="current"))
    store.owe_reply(
        "tg", replace(answer, id="topic", reply_plan=replace(answer.reply_plan, thread_id="8"))
    )
    assert store.claim_reply("tg", "live")
    store.settle_reply("tg", "live")
    assert store.claim_reply("tg", "answer") is False
    assert store.claim_reply("tg", "topic")
    store.settle_reply("tg", "topic")
    assert [reply.id for reply in store.take_pending_replies("tg", "next")[0]] == [
        "mine",
        "notice",
    ]


def test_owed_replies_open_additively_from_a_database_without_retry_keyboards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending = _owed("legacy", "ended")
    with monkeypatch.context() as legacy:
        legacy.setattr(
            schema_module,
            "SCHEMA_SQL",
            schema_module.SCHEMA_SQL.replace("  retry_keyboard_json TEXT,\n", "").replace(
                "  retry_at TEXT,\n", ""
            ),
        )
        state = _open(tmp_path)
        try:
            state.reset("tg", "telegram")
            state.database.write(
                lambda connection: connection.execute(
                    "INSERT INTO channel_pending_replies "
                    "(channel_id, reply_id, platform_target, thread_id, reply_to_message_id, "
                    "owner, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("tg", pending.id, "-100", "7", "9", pending.owner, pending.created_at),
                )
            )
        finally:
            state.close()

    state = _open(tmp_path)
    try:
        assert state.take_pending_replies("tg", "next") == ([pending], 0)
        keyboard = {"buttons": [[{"label": "Retry", "data": "run:done"}]]}
        state.owe_reply("tg", replace(pending, retry_keyboard=keyboard))
        assert state.take_pending_replies("tg", "next")[0][0].retry_keyboard == keyboard
    finally:
        state.close()


@pytest.mark.asyncio
async def test_owed_run_reply_recovers_origin_generation_and_bot(store: ChannelStateStore) -> None:
    origin = RouteFacts("reporter", "ses", "gen", "reporter-created")
    reply = replace(_owed("answer", "previous", run_id="run"), route=origin, recovery_bot_id=_BOT)
    assert store.owe_reply("tg", reply)
    assert store.take_pending_replies("tg", "current") == ([reply], 0)
    assert await store.owed_run_reply_route("tg", reply.id) == origin

    # Reusing an id at another address or in a replacement Session must
    # never merge those answers with a live relay of the original Run.
    others = {
        "agent": replace(origin, agent_id="other"),
        "identity": replace(origin, agent_identity="new"),
        "session": replace(origin, session_id="other"),
        "generation": replace(origin, generation_id="new"),
        "legacy": replace(origin, generation_id=None),
    }
    for key, route in others.items():
        store.owe_reply("tg", replace(reply, id=key, route=route))
    store.owe_reply("tg", replace(reply, id="live", owner="current"))
    assert store.claim_reply("tg", "live")
    store.settle_reply("tg", "live")
    pending, dropped = store.take_pending_replies("tg", "next")
    assert not dropped
    assert {item.id: item.route for item in pending} == others


@pytest.mark.asyncio
async def test_receipts_keep_a_fifo_window_per_channel(
    store: ChannelStateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert state_module.RECEIVED_MESSAGE_WINDOW == 4096
    monkeypatch.setattr(state_module, "RECEIVED_MESSAGE_WINDOW", 3)
    store.reset("other", "telegram")
    await store.record_received("other", "keep")

    for index in range(5):
        await store.record_received("tg", f"-100:{index}")
    await store.record_received("tg", "-100:4")

    assert [await store.has_received("tg", f"-100:{index}") for index in range(5)] == [
        False,
        False,
        True,
        True,
        True,
    ]
    assert await store.has_received("other", "keep")
    assert not await store.has_received("other", "-100:4")

    store.reset("wa", "whatsapp")
    await store.record_received("wa", "self:0")
    for index in range(5):
        await store.record_received("wa", f"wa_second:{index}")
    assert await store.has_received("wa", "self:0")
    assert not await store.has_received("wa", "wa_second:0")
    assert await store.has_received("wa", "wa_second:4")


def test_telegram_message_origins_survive_restart_in_their_exact_scope(tmp_path: Path) -> None:
    original = RouteFacts("reporter", "same-session-id", "gen_original", "reporter-created")
    other = RouteFacts("assistant", "same-session-id", "gen_other")
    state = _open(tmp_path)
    try:
        state.reset("tg", "telegram")
        state.reset("other", "telegram")
        record = state.record_telegram_messages
        record("tg", _BOT, "-0100", "07", (42, 43), original)
        record("tg", _BOT, "-100", "7", (42,), other)
        record("tg", _OTHER_BOT, "-100", "7", (42,), other)
        record("tg", _BOT, "-200", None, (42,), other)
        record("other", _BOT, "-100", "7", (42,), other)
        with pytest.raises(ChannelError):
            record("tg", _BOT, "-100", None, (90, 0), original)
    finally:
        state.close()

    state = _open(tmp_path)
    try:
        lookup = state.telegram_message_origin
        assert lookup("tg", _BOT, "-100", 42, thread_id="7") == original
        assert lookup("tg", _BOT, "-0100", 43) == original
        assert lookup("tg", _BOT, "-100", 42, thread_id=None) is None
        assert lookup("tg", _BOT, "-100", 42, thread_id="8") is None
        assert lookup("tg", _OTHER_BOT, "-100", 42, thread_id="7") == other
        assert lookup("tg", _BOT, "-200", 42, thread_id=None) == other
        assert lookup("tg", _BOT, "-200", 42, thread_id="7") is None
        assert lookup("other", _BOT, "-100", 42) == other
        assert lookup("other", _BOT, "-100", 43) is None
        assert lookup("tg", _BOT, "-100", 90) is None
    finally:
        state.close()


def test_telegram_outbound_retention_spans_bots_without_evicting_other_channels(
    store: ChannelStateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert state_module.TELEGRAM_OUTBOUND_WINDOW == 4096
    monkeypatch.setattr(state_module, "TELEGRAM_OUTBOUND_WINDOW", 2)
    start = datetime(2026, 11, 1, tzinfo=UTC)
    times = iter(start + timedelta(seconds=offset) for offset in range(3))
    monkeypatch.setattr(
        state_module, "utc_now_timestamp", lambda: format_canonical_timestamp(next(times))
    )
    store.reset("other", "telegram")
    origin = RouteFacts("reporter", "ses", "gen")
    store.record_telegram_messages("other", _BOT, "-100", None, (41,), origin)
    store.record_telegram_messages("tg", _BOT, "-100", None, (41,), origin)
    store.record_telegram_messages("tg", _OTHER_BOT, "-100", None, (42, 43), origin)

    assert store.telegram_message_origin("tg", _BOT, "-100", 41) is None
    assert store.telegram_message_origin("tg", _OTHER_BOT, "-100", 42) == origin
    assert store.telegram_message_origin("tg", _OTHER_BOT, "-100", 43) == origin
    assert store.telegram_message_origin("other", _BOT, "-100", 41) == origin


def test_whatsapp_accounts_resume_separate_routes_and_transfer_only_the_confirmed_source(
    tmp_path: Path,
) -> None:
    first, second, third = "a" * 64, "b" * 64, "c" * 64
    state = _open(tmp_path)
    try:
        state.reset("wa", "whatsapp")
        route_a = state.whatsapp.connect("wa", first).route
        assert route_a and route_a != "self"
        offer_b = state.whatsapp.connect("wa", second)
        assert offer_b.route is None and offer_b.source and not offer_b.legacy
        assert state.whatsapp.active_route("wa") == route_a
        with pytest.raises(ChannelConfigError):
            state.whatsapp.choose("wa", third, offer_b.source, "transfer")
        route_b = state.whatsapp.choose("wa", second, offer_b.source, "separate").route
        assert route_b and route_b not in {"self", route_a}
    finally:
        state.close()

    state = _open(tmp_path)
    try:
        assert state.whatsapp.active_route("wa") == route_b
        assert state.whatsapp.connect("wa", second).route == route_b
        assert state.whatsapp.connect("wa", first).route == route_a
        offer_c = state.whatsapp.connect("wa", third)
        assert offer_c.source and not offer_c.legacy
        # Switching away and back to A invalidates an older transfer decision.
        assert state.whatsapp.connect("wa", second).route == route_b
        assert state.whatsapp.connect("wa", first).route == route_a
        with pytest.raises(ChannelConfigError):
            state.whatsapp.choose("wa", third, offer_c.source, "transfer")
        refreshed = state.whatsapp.connect("wa", third)
        assert refreshed.source
        assert state.whatsapp.choose("wa", third, refreshed.source, "transfer").route == route_a
        assert state.whatsapp.connect("wa", first).route is None
        assert state.whatsapp.connect("wa", second).route == route_b
        assert state.whatsapp.connect("wa", third).route == route_a
        state.unregister("wa")
        with pytest.raises(ChannelNotFoundError):
            state.whatsapp.connect("wa", second)
        state.reset("wa", "whatsapp")
        assert state.whatsapp.connect("wa", second).route not in {None, route_a, route_b}
    finally:
        state.close()


@pytest.mark.parametrize("evidence", ["registered_before_upgrade", "bridge", "database"])
def test_earlier_whatsapp_route_survives_a_separate_start_until_an_account_adopts_it(
    tmp_path: Path, evidence: str
) -> None:
    first, second = "a" * 64, "b" * 64
    write_bootstrap_marker(tmp_path)
    spec = schema_module.channel_database_spec(tmp_path / "channels.db")
    old_spec = replace(spec, migrations=spec.migrations[:1])
    if evidence == "registered_before_upgrade":
        # Even an old Channel with no pointer can have a canonical Session.
        old = ChannelStateStore(open_database(old_spec))
        try:
            old.reset("wa", "whatsapp")
            old.database.write(lambda conn: conn.execute("DROP TABLE channel_whatsapp_routes"))
        finally:
            old.close()
    state = _open(tmp_path)
    try:
        if evidence != "registered_before_upgrade":
            state.reset("wa", "whatsapp")
        if evidence == "database":
            state.point_conversation("wa", "ch-wa-self", "direct", "ses_old")
        offer = state.whatsapp.connect("wa", first, legacy_state=evidence == "bridge")
        assert offer.route is None and offer.source and offer.legacy
        assert state.whatsapp.active_route("wa") is None
        independent = state.whatsapp.choose("wa", first, offer.source, "separate")
        assert independent.route and independent.route != "self"
        remaining = state.whatsapp.connect("wa", second)
        assert remaining.legacy and remaining.source
        assert state.whatsapp.choose("wa", second, remaining.source, "transfer").route == "self"
        assert state.whatsapp.active_route("wa") == "self"
        assert state.whatsapp.connect("wa", first) == independent
        assert state.whatsapp.connect("wa", second).route == "self"
    finally:
        state.close()
    with pytest.raises(DatabaseFormatError):
        open_database(old_spec)


@pytest.mark.asyncio
async def test_polling_watermark_is_monotonic_while_fresh(store: ChannelStateStore) -> None:
    assert store.load_update_offset("tg", _BOT) == 0

    inbox = store.telegram_inbox("tg", _BOT, "owner")
    await checkpoint_telegram_update(inbox, 100)
    await checkpoint_telegram_update(inbox, 90)
    inbox.checkpoint((100,))
    assert store.load_update_offset("tg", _BOT) == 100
    with pytest.raises(ChannelError, match="update id must be a non-negative integer"):
        inbox.receive([TelegramInput(-1, None)])
    with pytest.raises(ChannelError, match="bot id must be a positive integer"):
        store.telegram_inbox("tg", 0, "owner")
    with pytest.raises(ChannelError, match="bot id must be a positive integer"):
        store.load_update_offset("tg", True)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_polling_watermark_applies_only_to_the_bot_it_names(store: ChannelStateStore) -> None:
    inbox = store.telegram_inbox("tg", _BOT, "owner")
    await checkpoint_telegram_update(inbox, 100)

    # Another bot's update ids form their own sequence: lower ids replace the mark.
    assert store.load_update_offset("tg", _OTHER_BOT) == 0
    other = store.telegram_inbox("tg", _OTHER_BOT, "owner")
    await checkpoint_telegram_update(other, 5)
    assert store.load_update_offset("tg", _OTHER_BOT) == 5
    assert store.load_update_offset("tg", _BOT) == 0

    # A watermark that names no bot applies to none.
    store.database.write(
        lambda connection: connection.execute(
            "UPDATE channel_polling SET bot_id = NULL WHERE channel_id = 'tg'"
        )
    )
    assert store.load_update_offset("tg", _OTHER_BOT) == 0
    await checkpoint_telegram_update(other, 3)
    assert store.load_update_offset("tg", _OTHER_BOT) == 3


@pytest.mark.parametrize(("age_hours", "fresh"), [(47, True), (48, False)])
@pytest.mark.asyncio
async def test_polling_watermark_expires_before_telegram_randomizes_ids(
    store: ChannelStateStore, age_hours: int, fresh: bool
) -> None:
    # Telegram may restart update ids after a week without updates; the stored
    # watermark stops applying once its 48-hour lifetime has passed.
    inbox = store.telegram_inbox("tg", _BOT, "owner")
    await checkpoint_telegram_update(inbox, 100)
    written_at = format_canonical_timestamp(datetime.now(UTC) - timedelta(hours=age_hours))
    store.database.write(
        lambda connection: connection.execute(
            "UPDATE channel_polling SET updated_at = ? WHERE channel_id = 'tg'", (written_at,)
        )
    )

    assert store.load_update_offset("tg", _BOT) == (100 if fresh else 0)
    await checkpoint_telegram_update(inbox, 5)
    assert store.load_update_offset("tg", _BOT) == (100 if fresh else 5)


@pytest.mark.asyncio
async def test_polling_watermark_survives_reopening_the_store(tmp_path: Path) -> None:
    state = _open(tmp_path)
    state.reset("tg", "telegram")
    await checkpoint_telegram_update(state.telegram_inbox("tg", _BOT, "owner"), 42)
    state.close()

    reopened = _open(tmp_path)
    try:
        assert reopened.load_update_offset("tg", _BOT) == 42
    finally:
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "policy",
    [
        {},
        {"mode": "unknown"},
        {"mode": "selected"},
        {"mode": "selected", "allowed": ["*"]},
        {"mode": "all", "allowed": []},
        {"mode": "all", "granted": ["read"]},
    ],
)
async def test_invalid_member_tool_policy_preserves_saved_access(
    store: ChannelStateStore, policy: object
) -> None:
    await store.set_member_tools("tg", {"mode": "none"})
    before = await store.access_state("tg")
    with pytest.raises(ChannelConfigError):
        await store.set_member_tools("tg", policy)
    assert await store.access_state("tg") == before
    assert store.member_tools_for("tg", "-100").mode == "none"


@pytest.mark.asyncio
async def test_channel_member_default_survives_platform_change_but_group_overrides_do_not(
    store: ChannelStateStore,
) -> None:
    await store.set_member_tools("tg", {"mode": "none"})
    await store.set_member_tools("tg", {"mode": "all"}, "-100")
    role, admitted = await store.snapshot_participant_access("tg", "-100", "50", "Alice")
    assert role == "member" and admitted.mode == "all"
    assert store.bind_platform("tg", "discord")
    access = await store.access_state("tg")
    assert access["member_tools"] == {"mode": "none"}
    assert access["groups"] == []
    assert store.member_tools_for("tg", "-100").mode == "none"

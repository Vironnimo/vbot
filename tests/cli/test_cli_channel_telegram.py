"""Telegram setup in a user's terminal and from a Run."""

from __future__ import annotations

import io
import json
import re
import sys

import pytest

from tests.cli.cli_test_support import FakeRpc, RunCli

CLI = ("channel", "telegram")
SETUP = "channel.telegram.setup"
STATUS = "channel.telegram.status"
STEP = "channel.telegram.step"
DRAFT = {"setup_id": "draft", "mode": "connect", "phase": "token"}
LINK = "https://t.me/assistant_bot?start=private"
BOT = {"id": "42", "username": "assistant_bot", "name": "Assistant"}
CONTACT = {"chat_id": "123", "name": "Eve", "kind": "direct"}


def test_agent_starts_and_resumes_setup_in_its_session_without_private_fields(
    run_cli: RunCli, rpc: FakeRpc, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VBOT_RUN_AGENT_ID", "builder")
    monkeypatch.setenv("VBOT_RUN_PROJECT_ID", "work")
    monkeypatch.setenv("VBOT_RUN_SESSION_ID", "support")
    caller = {"agent_id": "builder@work", "session_id": "support"}
    rpc.reply(SETUP, DRAFT)
    rpc.reply(
        STATUS,
        DRAFT
        | {
            "phase": "pair",
            "link": LINK,
            "confirmation": "secret",
            "token": "secret",
            "bot": BOT | {"token": "secret"},
            "managers": [BOT | {"token": "secret"}],
        },
    )
    rpc.reply(STEP, DRAFT | {"phase": "cancelled"})

    code, out, _ = run_cli(*CLI, "setup", "--agent", "assistant")
    assert code == 0 and "draft" in out and "Session" in out
    for flags in [(), ("--json",)]:
        code, out, err = run_cli(*CLI, "status", "draft", *flags)
        assert code == 0 and "pair" in out and "assistant_bot" in out
        assert LINK not in out + err and "secret" not in out + err
    assert run_cli(*CLI, "cancel", "draft")[0] == 0
    assert rpc.calls == [
        (SETUP, {"mode": "connect", "agent_id": "assistant", "caller": caller}),
        (STATUS, {"setup_id": "draft", "caller": caller}),
        (STATUS, {"setup_id": "draft", "caller": caller}),
        (STEP, {"setup_id": "draft", "action": "cancel", "caller": caller}),
    ]


def test_agent_cannot_submit_operator_steps(
    run_cli: RunCli, rpc: FakeRpc, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VBOT_RUN_AGENT_ID", "builder")
    monkeypatch.setenv("VBOT_RUN_SESSION_ID", "support")
    stdin = io.StringIO("sensitive")
    monkeypatch.setattr(sys, "stdin", stdin)
    for argv in (
        ("token", "draft"),
        ("create", "draft", "manager", "--name", "App", "--username", "app_bot"),
        ("confirm", "draft", "--confirmation", "review"),
        ("relink", "draft", "--confirmation", "review"),
        ("reset", "draft"),
    ):
        assert run_cli(*CLI, *argv)[0] == 2
    assert stdin.tell() == 0 and rpc.calls == []


def test_connect_with_hidden_token_and_choose_the_agent_at_approval(
    run_cli: RunCli, rpc: FakeRpc, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("secret\n"))
    rpc.reply(SETUP, DRAFT)
    rpc.reply(STEP, DRAFT | {"phase": "pair", "bot": BOT, "link": LINK, "token": "secret"})
    rpc.reply(
        STATUS,
        DRAFT
        | {
            "phase": "confirm",
            "bot": BOT,
            "contact": CONTACT,
            "agents": [{"id": "alice", "kind": "chat"}, {"id": "bob", "kind": "chat"}],
            "confirmation": "review",
        },
    )
    rpc.reply(STEP, DRAFT | {"phase": "done", "result": "connected", "channel_id": "chat"})

    code, out, _ = run_cli(*CLI, "setup")
    assert code == 0 and "token draft" in out
    code, out, err = run_cli(*CLI, "token", "draft", "--json")
    assert code == 0 and json.loads(out)["result"]["link"] == LINK
    assert "secret" not in out + err
    code, out, _ = run_cli(*CLI, "status", "draft")
    assert code == 0
    for value in ("assistant_bot", "Eve", "123", "alice", "bob", "--agent", "review"):
        assert value in out
    code, out, _ = run_cli(*CLI, "confirm", "draft", "--confirmation=review", "--agent", "alice")
    assert code == 0 and "chat" in out
    assert rpc.calls == [
        (SETUP, {"mode": "connect"}),
        (STEP, {"setup_id": "draft", "action": "token", "token": "secret"}),
        (STATUS, {"setup_id": "draft"}),
        (
            STEP,
            {
                "setup_id": "draft",
                "action": "confirm",
                "confirmation": "review",
                "agent_id": "alice",
            },
        ),
    ]


def test_wrong_account_gets_a_new_link_without_reentering_the_token(
    run_cli: RunCli, rpc: FakeRpc
) -> None:
    rpc.reply(
        STATUS,
        DRAFT
        | {
            "phase": "confirm",
            "bot": BOT,
            "contact": CONTACT,
            "agent_id": "assistant",
            "confirmation": "review",
        },
    )
    rpc.reply(STEP, DRAFT | {"phase": "pair", "bot": BOT, "link": LINK})
    code, out, _ = run_cli(*CLI, "status", "draft")
    assert code == 0 and "relink draft --confirmation=review" in out and "--agent" not in out
    code, out, _ = run_cli(*CLI, "relink", "draft", "--confirmation=review")
    assert code == 0 and LINK in out
    assert rpc.params(STEP) == {"setup_id": "draft", "action": "relink", "confirmation": "review"}


def test_managed_creation_requires_explicit_opt_in_to_enable_management(
    run_cli: RunCli, rpc: FakeRpc
) -> None:
    rpc.reply(SETUP, DRAFT | {"managers": [BOT | {"id": "main", "can_manage_bots": False}]})
    rpc.reply(STEP, DRAFT | {"phase": "managed", "link": LINK})
    code, out, _ = run_cli(*CLI, "setup")
    assert code == 0 and "main" in out and "--enable-management" in out
    assert run_cli(*CLI, "create", "draft", "main")[0] == 0
    assert rpc.calls[-1][1]["name"] == "vBot"
    assert re.fullmatch("vbot_[a-z0-9]+_bot", rpc.calls[-1][1]["username"])
    for options in [(), ("--enable-management",)]:
        code, out, _ = run_cli(
            *CLI, "create", "draft", "main", "--name", "App", "--username", "app_bot", *options
        )
        assert code == 0 and LINK in out and "username" in out
        assert rpc.calls[-1] == (
            STEP,
            {
                "action": "manage",
                "setup_id": "draft",
                "manager_id": "main",
                "name": "App",
                "username": "app_bot",
                **({"enable_management": True} if options else {}),
            },
        )


def test_token_rotation_and_reset_keep_the_channel(
    run_cli: RunCli, rpc: FakeRpc, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft = DRAFT | {"mode": "rotate", "channel_id": "main"}
    rpc.reply(SETUP, draft)
    rpc.reply(STEP, draft | {"phase": "rotate", "bot": BOT, "confirmation": "review"})
    rpc.reply(STEP, draft)
    monkeypatch.setattr(sys, "stdin", io.StringIO("secret\n"))
    assert run_cli(*CLI, "rotate", "main")[0] == 0
    code, out, err = run_cli(*CLI, "token", "draft")
    assert code == 0 and "assistant_bot" in out and "review" in out and "--agent" not in out
    assert "secret" not in out + err
    assert run_cli(*CLI, "reset", "draft")[0] == 0
    assert rpc.calls == [
        (SETUP, {"mode": "rotate", "id": "main"}),
        (STEP, {"setup_id": "draft", "action": "token", "token": "secret"}),
        (STEP, {"setup_id": "draft", "action": "reset"}),
    ]


def test_private_and_group_invitations_fetch_links_only_for_the_operator(
    run_cli: RunCli, rpc: FakeRpc, monkeypatch: pytest.MonkeyPatch
) -> None:
    rpc.reply(SETUP, DRAFT | {"phase": "pair", "mode": "group"})
    rpc.reply(STATUS, DRAFT | {"phase": "pair", "mode": "group", "link": LINK})
    rpc.reply(SETUP, DRAFT | {"phase": "pair", "mode": "invite"})
    code, out, _ = run_cli(*CLI, "invite", "main", "--group")
    assert code == 0 and LINK in out
    monkeypatch.setenv("VBOT_RUN_AGENT_ID", "helper")
    monkeypatch.setenv("VBOT_RUN_SESSION_ID", "session")
    code, out, _ = run_cli(*CLI, "invite", "main")
    assert code == 0 and LINK not in out
    assert rpc.calls == [
        (SETUP, {"mode": "group", "id": "main"}),
        (STATUS, {"setup_id": "draft"}),
        (
            SETUP,
            {
                "mode": "invite",
                "id": "main",
                "caller": {"agent_id": "helper", "session_id": "session"},
            },
        ),
    ]


def test_invitation_reports_the_pending_setup_if_link_lookup_fails(
    run_cli: RunCli, rpc: FakeRpc
) -> None:
    rpc.reply(SETUP, DRAFT | {"phase": "pair", "mode": "invite"})
    rpc.fail(STATUS, "internal_error", "Link unavailable.")
    code, out, err = run_cli(*CLI, "invite", "main")
    assert code == 1
    assert "draft" in out and "Link unavailable." in out
    assert "channel telegram status draft" in out + err
    assert rpc.methods == [SETUP, STATUS]


def test_chat_directory_keeps_ids_when_telegram_names_are_unavailable(
    run_cli: RunCli, rpc: FakeRpc
) -> None:
    rpc.reply(
        "channel.telegram.directory",
        {
            "id": "main",
            "bot": BOT,
            "chats": [CONTACT, {"chat_id": "-99", "kind": "group"}],
            "error": "offline",
        },
    )
    code, out, _ = run_cli(*CLI, "chats", "main")
    assert code == 0 and "Eve" in out and "-99" in out and "offline" in out
    assert rpc.params("channel.telegram.directory") == {"id": "main"}

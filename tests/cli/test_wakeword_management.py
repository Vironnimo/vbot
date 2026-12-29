"""Routes are scoped to one Desktop, one server and the actual calling Session."""

import json

import pytest

from tests.cli.cli_test_support import FakeRpc, RunCli

METHOD = "voice.wakeword_routing"


def test_list_reports_desktops_without_session_grant_instructions(
    run_cli: RunCli, rpc: FakeRpc
) -> None:
    rpc.reply(METHOD, {"computers": []})
    rpc.reply(
        METHOD,
        {
            "computers": [
                {
                    "id": "pc_home",
                    "name": "Office",
                    "online": True,
                    "shared": True,
                    "allowed": True,
                },
                {
                    "id": "pc_away",
                    "name": "Laptop",
                    "online": False,
                    "shared": False,
                    "allowed": True,
                },
            ]
        },
    )
    legacy = {"id": "pc_old", "name": "Office", "online": True, "shared": False}
    offline = {"id": "pc_off", "name": "Laptop", "online": False, "shared": True}
    disconnected = ([legacy, offline], [offline, legacy], [offline])
    for computers in disconnected:
        rpc.reply(METHOD, {"computers": computers})
    code, out, _ = run_cli("wakeword", "list")
    assert code == 0 and "0" in out and "Settings >" not in out
    code, out, _ = run_cli("wakeword", "list")
    assert code == 0
    assert all(value in out for value in ("pc_home", "pc_away", "online", "offline"))
    assert "Settings >" not in out and "allowed" not in out
    assert out.count("pc_home") == 1

    for computers in disconnected:
        code, out, _ = run_cli("wakeword", "list")
        assert code == 0 and out.count("pc_off") == 2
        assert out.count("pc_old") == int(legacy in computers)


def test_set_this_uses_the_run_and_prints_the_effective_destinations(
    run_cli: RunCli, rpc: FakeRpc, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VBOT_RUN_SESSION_ID", raising=False)
    command = ("wakeword", "set", "--session", "this", "--computer", "pc_home")
    assert run_cli(*command)[0] == 2
    for options in (("--session", "this"), ("--reset",)):
        with pytest.raises(SystemExit) as error:
            run_cli("wakeword", "set", *options, "--session-id", "new")
        assert error.value.code == 2
    assert not rpc.calls
    monkeypatch.setenv("VBOT_RUN_AGENT_ID", "main")
    monkeypatch.setenv("VBOT_RUN_SESSION_ID", "ses_fixed")
    monkeypatch.delenv("VBOT_RUN_PROJECT_ID", raising=False)
    assert run_cli(*command, "--url", "https://another.example")[0] == 2
    assert not rpc.calls
    result = {
        "computer_id": "pc_home",
        "computer_name": "Office",
        "routing": {
            "changed": True,
            "state": "off",
            "default_agent_id": "main",
            "default_session_behavior": "fixed",
            "default_session_id": "ses_fixed",
            "phrases": [
                {
                    "model_id": "builtin/hey_nabu",
                    "label": "Hey Nabu",
                    "active": True,
                    "action": {"type": "command", "agent_id": "other", "session_behavior": "new"},
                    "effective": {
                        "type": "command",
                        "agent_id": "other",
                        "session_behavior": "new",
                    },
                }
            ],
        },
    }
    rpc.reply(METHOD, result)
    code, out, _ = run_cli(*command)
    assert code == 0
    assert rpc.params(METHOD) == {
        "action": "set",
        "session": "this",
        "computer_id": "pc_home",
        "caller": {"agent_id": "main", "session_id": "ses_fixed"},
    }
    assert all(
        value in out
        for value in ("pc_home", "ses_fixed", "fixed", "builtin/hey_nabu", "other", "new", "off")
    )
    code, out, _ = run_cli("wakeword", "show", "--computer", "pc_home", "--json")
    assert code == 0 and json.loads(out)["result"] == result
    monkeypatch.delenv("VBOT_RUN_AGENT_ID")
    monkeypatch.delenv("VBOT_RUN_SESSION_ID")
    rpc.reply(METHOD, result)
    assert run_cli("wakeword", "set", "--session-id", "this")[0] == 0
    assert rpc.calls[-1] == (METHOD, {"action": "set", "session_id": "this"})


def test_wakeword_refusals_do_not_repeat_a_change(run_cli: RunCli, rpc: FakeRpc) -> None:
    rpc.fail(METHOD, "computer_connection_lost", "lost")
    code, _, err = run_cli("wakeword", "set", "--computer", "pc_home", "--session", "new")
    assert code == 1
    assert "wakeword show --computer pc_home" in err
    assert rpc.methods == [METHOD]

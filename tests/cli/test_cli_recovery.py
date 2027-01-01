"""CLI failures offer valid, target-preserving recovery without replaying writes."""

import json
import shlex

import httpx
import pytest

from cli import _output, main
from cli._recovery import format_command, recovery_guidance
from cli._server_target import CommandResult, RpcFailure, ServerInstance
from cli.parser import parse_args
from tests.cli.cli_test_support import child_parsers, command_parsers


def instance(tmp_path, host="192.0.2.8"):
    return ServerInstance(host, 9123, tmp_path, f"http://{host}:9123", tmp_path / "test.log")


def test_every_published_leaf_example_has_valid_read_or_help_recovery(tmp_path, capsys, cli_parser):
    target = instance(tmp_path)
    examples = [
        p
        for p in command_parsers(cli_parser)
        if not child_parsers(p) and p.description and "Example: " in p.description
    ]
    assert len(examples) > 120
    for leaf in examples:
        tokens = shlex.split(leaf.description.split("Example: ", 1)[1].removeprefix("vbot "))
        args = parse_args(tokens)
        result = CommandResult(False, "test sentinel", target)
        guidance = recovery_guidance(args, result)
        assert guidance.commands
        for command in guidance.commands:
            if command[-1] == "--help":
                with pytest.raises(SystemExit) as done:
                    parse_args(command[1:])
                assert done.value.code == 0
            else:
                followup = parse_args(command[1:])
                assert followup.host == target.host
                assert followup.port == target.port
                assert followup.data_dir == str(target.data_dir)
                assert followup.command in {
                    "list",
                    "status",
                    "inventory",
                    "local-memory",
                    "read",
                    "describe",
                    "show",
                    "operations",
                    "options",
                    "targets",
                    "history",
                    "overview",
                    "sources",
                    "permissions-show",
                    "custom-show",
                    "custom-list",
                    "whatsapp-status",
                    "telegram-status",
                    "telegram-chats",
                }
                if args.area == "channel" and args.command == "whatsapp-account":
                    assert (followup.area, followup.command, followup.id) == (
                        "channel",
                        "whatsapp-status",
                        args.id,
                    )
        capsys.readouterr()


@pytest.mark.parametrize(
    "tokens,expected",
    [
        (["server", "restart", "--prot", "9000"], "--port"),
        (
            ["agent", "--output", "plain", "show", "a", "--prot", "9000"],
            "vbot agent show --help",
        ),
        (["channel", "add", "demo", "--platfrom", "telegram"], "--platform"),
        (["provider", "key", "set", "openai", "--stdni"], "--stdin"),
        (["project", "override", "set", "demo", "a", "model", "p/m", "--hots", "remote"], "--host"),
        # Options are never abbreviated; a prefix is an unknown option.
        (["server", "restart", "--po", "9000"], "--port"),
        (["provder", "list"], "provider"),
        (["--port", "8421", "statistics", "bogus"], "bogus"),
        (["help", "--", "setup", "finish"], "--"),
        (["--port", "8421", "--", "agent", "list"], "--"),
        (["--port", "8421", "agent", "--", "list"], "--"),
        (["chat", "hello", "--temperature", "nan"], "--temperature"),
        (["agent", "create", "a", "A", "--top-p", "1.1"], "--top-p"),
        (["server", "status", "--port", "65536"], "--port"),
        (["session", "list", "--limit", "0"], "--limit"),
        (["session", "list", "--project", "vbot", "--limit", "200", "--json"], "--limit"),
        (["server", "restat"], "restart"),
        (["--server", "192.0.2.10", "--restart"], "vbot server restart"),
    ],
)
def test_syntax_errors_suggest_public_tokens_without_dispatch(tokens, expected, capsys):
    with pytest.raises(SystemExit) as done:
        main.run(tokens, resolve=lambda **kw: pytest.fail("syntax errors must not dispatch"))
    assert done.value.code == 2
    error = capsys.readouterr().err
    assert expected in error  # Public token, not editable prose.
    assert "--help" in error


def test_unknown_output_option_does_not_suggest_changing_the_server(capsys):
    with pytest.raises(SystemExit) as done:
        parse_args(["log", "read", "--format", "json", "--json"])
    assert done.value.code == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["hints"] == []
    assert error["help"] == "vbot log read --help"


@pytest.mark.parametrize("prefix", [[], ["--port", "8421"]])
def test_unknown_flag_does_not_echo_its_value_or_other_positional_secrets(prefix, capsys):
    secret = "credential-sentinel-$()"
    with pytest.raises(SystemExit) as done:
        main.run([*prefix, "provider", "key", "set", "openai", secret, "--prot=" + secret])
    assert done.value.code == 2
    assert secret not in capsys.readouterr().err


@pytest.mark.parametrize(
    "tokens,choices",
    [
        (["agent", "update", "a", "--thinking-effort", "hihg"], ["high"]),
        (["update", "--output", "humna"], ["human", "auto", "plain"]),
    ],
)
def test_invalid_choices_retain_the_allowed_tokens(tokens, choices, capsys):
    with pytest.raises(SystemExit) as done:
        main.run(tokens, resolve=lambda **kw: pytest.fail("invalid choices must not dispatch"))
    assert done.value.code == 2
    error = capsys.readouterr().err
    assert all(choice in error for choice in choices)


@pytest.mark.parametrize(
    "tokens,scope",
    [
        (["prompt", "reset", "system", "--scope", "agent:demo"], "agent:demo"),
        (["prompt", "preview", "demo"], "default"),
        (["prompt", "preview", "demo", "--scope", "agent:demo"], "agent:demo"),
        (["skill", "delete", "demo", "--scope", "agent:a"], "agent:a"),
        (["memory", "remove", "a", "1", "--scope", "user"], "user"),
        (["memory", "list", "a"], None),
        (["memory", "list", "p", "--project", "--scope", "project"], "project"),
        (["memory", "add", "p", "--project", "--scope", "agent", "--content", "x"], None),
        (["memory", "show", "p", "2", "--project"], None),
        (["memory", "history", "a", "--scope", "user", "--before", "4"], "user"),
        (["memory", "history", "a", "--scope", "agent", "--before-position", "5"], "agent"),
        (["memory", "history", "a"], None),
        (["memory", "history", "p", "--project"], None),
    ],
)
def test_inspection_keeps_content_scope(tmp_path, tokens, scope):
    args = parse_args(tokens)
    guidance = recovery_guidance(args, CommandResult(False, "test sentinel", instance(tmp_path)))
    followup = parse_args(guidance.commands[0][1:])
    assert followup.scope == scope
    if args.area == "memory":
        assert followup.project == args.project
        assert followup.agent == args.agent
        if args.command == "history":
            assert followup.command == "history"
            assert followup.before is None and followup.before_position is None


def test_install_own_scope_recovery_does_not_copy_install_only_shorthand(tmp_path):
    args = parse_args(["skill", "install", "https://example.org/package.skill", "--scope", "own"])
    guidance = recovery_guidance(args, CommandResult(False, "test sentinel", instance(tmp_path)))
    followup = parse_args(guidance.commands[0][1:])
    assert (followup.area, followup.command) == ("skill", "inventory")
    assert followup.host == "192.0.2.8"
    assert "own" not in guidance.commands[0]


def test_inspection_keeps_project_agent_address_and_resolved_target(tmp_path):
    args = parse_args(["session", "delete", "alice@project", "s", "--yes"])
    result = CommandResult(False, "test sentinel", instance(tmp_path))
    followup = parse_args(recovery_guidance(args, result).commands[0][1:])
    assert (followup.agent, followup.host, followup.port) == ("alice@project", "192.0.2.8", 9123)


@pytest.mark.parametrize("host,area", [("127.0.0.1", "server"), ("192.0.2.8", "agent")])
def test_connection_failure_never_proposes_remote_lifecycle(tmp_path, host, area):
    result = CommandResult(
        False,
        "test sentinel",
        instance(tmp_path, host),
        failure=RpcFailure("agent.create", "not_sent"),
    )
    guidance = recovery_guidance(parse_args(["agent", "create", "a", "A"]), result)
    assert guidance.commands[0][1] == area


def test_a_refused_sign_in_points_to_pairing_and_keeps_the_url_target(tmp_path):
    remote = ServerInstance(
        "vbot.example.com", 443, tmp_path, "https://vbot.example.com", tmp_path / "test.log"
    )
    refused = CommandResult(
        False,
        "test sentinel",
        remote,
        failure=RpcFailure("agent.list", "responded", "auth_required", 401),
    )
    failed = CommandResult(
        False, "test sentinel", remote, failure=RpcFailure("session.delete", "responded")
    )

    unavailable = CommandResult(
        False,
        "test sentinel",
        remote,
        failure=RpcFailure("agent.list", "responded", "devices_unavailable", 503),
    )

    sign_in = recovery_guidance(parse_args(["agent", "list"]), refused)
    inspection = recovery_guidance(parse_args(["session", "delete", "a@p", "s", "--yes"]), failed)
    # The server cannot check devices: the sign-in stays and pairing again would not help.
    kept = recovery_guidance(parse_args(["agent", "list"]), unavailable)

    assert sign_in.commands[0] == ("vbot", "devices", "pair", "https://vbot.example.com")
    assert "no sign-in" in sign_in.explanation
    assert "device store is unavailable" in kept.explanation
    assert all(command[1] != "devices" for command in kept.commands)
    assert parse_args(inspection.commands[0][1:]).url == "https://vbot.example.com"


@pytest.mark.parametrize(
    "code,area",
    [
        ("project_not_found", "project"),
        ("channel_not_found", "channel"),
        ("oauth_not_supported", "provider"),
        ("agent_order_conflict", "agent"),
        # A permanent delete purges the entry it created; the archive lists it.
        ("archive_entry_busy", "archive"),
    ],
)
def test_server_code_selects_the_actual_failed_resource(tmp_path, code, area):
    result = CommandResult(
        False,
        "test sentinel",
        instance(tmp_path),
        failure=RpcFailure("agent.update", "responded", code),
    )
    guidance = recovery_guidance(parse_args(["agent", "update", "a", "--name", "A"]), result)
    assert guidance.commands[0][1] == area


def test_unknown_server_method_explains_version_mismatch_without_claiming_a_missing_item(tmp_path):
    target = instance(tmp_path)
    failure = RpcFailure("agent.list", "responded", "method_not_found")
    result = CommandResult(False, "test sentinel", target, failure=failure)
    guidance = recovery_guidance(parse_args(["agent", "list"]), result)
    assert "version" in guidance.explanation


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("code", ["archive_entry_busy", "archive_not_restorable"])
def test_archive_recovery_purge_keeps_the_resolved_server_and_credential_source(
    tmp_path, remote, code
):
    target = instance(tmp_path)
    if remote:
        target = ServerInstance(
            "vbot.example.com", 443, tmp_path, "https://vbot.example.com", tmp_path / "test.log"
        )
    data = {
        "entry_id": "arc_example",
        "state": "purging",
        "blockers": [{"code": "payload_missing"}],
    }
    args = parse_args(["archive", "restore", "arc_example", "--data-dir", str(tmp_path)])
    result = CommandResult(
        False,
        "test sentinel",
        target,
        failure=RpcFailure("archive.restore", "responded", code, data=data),
    )
    explanation = recovery_guidance(args, result).explanation
    command = explanation.split("'", 1)[1].rsplit("'", 1)[0]
    followup = parse_args(shlex.split(command)[1:])
    assert (followup.area, followup.command, followup.entry_ids) == (
        "archive",
        "purge",
        ["arc_example"],
    )
    assert followup.data_dir == str(tmp_path)
    if remote:
        assert followup.url == target.url
    else:
        assert (followup.host, followup.port) == (target.host, target.port)


@pytest.mark.parametrize(
    ("code", "data"),
    [
        ("archive_entry_busy", {"state": "purging", "entry_id": entry_id})
        for entry_id in [None, "", "arc_\nNext: vbot archive purge all", "arc_\u202e"]
    ]
    + [
        ("archive_not_restorable", {"blockers": 42}),
        ("archive_not_restorable", {"blockers": [{"code": []}]}),
    ],
)
def test_archive_recovery_never_prints_a_placeholder_or_unsafe_entry_command(tmp_path, code, data):
    result = CommandResult(
        False,
        "test sentinel",
        instance(tmp_path),
        failure=RpcFailure(
            "archive.restore",
            "responded",
            code,
            data=data,
        ),
    )
    guidance = recovery_guidance(parse_args(["archive", "restore", "arc_example"]), result)
    assert "vbot archive purge" not in guidance.explanation
    assert all(command[1:3] != ("archive", "show") for command in guidance.commands)


@pytest.mark.parametrize("run_agent", ["a", "other"])
def test_agent_busy_inspects_sessions_unless_the_agent_runs_the_command_itself(
    tmp_path, monkeypatch, run_agent
):
    monkeypatch.setenv("VBOT_RUN_AGENT_ID", run_agent)
    result = CommandResult(
        False,
        "test sentinel",
        instance(tmp_path),
        failure=RpcFailure("agent.rename", "responded", "agent_busy"),
    )
    guidance = recovery_guidance(parse_args(["agent", "rename", "a", "b"]), result)

    own_run = run_agent == "a"
    assert (guidance.commands[0][1:3] == ("session", "list")) is not own_run
    assert ("'a'" in guidance.explanation) is own_run


@pytest.mark.parametrize(
    "tokens,code,inspection",
    [
        (["memory", "list", "assistnt"], "agent_not_found", ("agent", "list")),
        (["memory", "list", "missing", "--project"], "project_not_found", ("project", "list")),
        (["skill", "share", "a", "notes", "--to", "b"], "agent_not_found", ("agent", "list")),
        (["skill", "share", "a", "notes", "--to", "b"], "skill_not_found", ("skill", "inventory")),
        # Resolver-backed commands receive the precise code for a missing address part.
        (["prompt", "preview", "Builder@VBot"], "project_not_found", ("project", "list")),
        (["session", "list", "Coder"], "agent_not_found", ("agent", "list")),
        (["session", "delete", "a", "s", "--yes"], "session_in_use", ("automation", "list")),
    ],
)
def test_resource_errors_inspect_the_relevant_list(tmp_path, tokens, code, inspection):
    result = CommandResult(
        False,
        "test sentinel",
        instance(tmp_path),
        failure=RpcFailure("memory.list", "responded", code),
    )
    followup = parse_args(recovery_guidance(parse_args(tokens), result).commands[0][1:])
    assert (followup.area, followup.command) == inspection
    assert followup.host == "192.0.2.8"


def test_agent_not_found_names_identity_and_team_lists_without_parsing_the_address(tmp_path):
    # 'agent list' holds only Identity Agents; Team members live under 'project show'.
    result = CommandResult(
        False,
        "test sentinel",
        instance(tmp_path),
        failure=RpcFailure("session.list", "responded", "agent_not_found"),
    )
    bare = recovery_guidance(parse_args(["session", "list", "Coder"]), result)
    qualified = recovery_guidance(parse_args(["session", "list", "builder@vbot"]), result)

    assert "vbot agent list" in bare.explanation
    assert "vbot project show" in bare.explanation
    assert qualified.explanation == bare.explanation
    assert qualified.commands[0][1:3] == ("agent", "list")


@pytest.mark.parametrize("mode", ["auto", "plain", "human"])
@pytest.mark.parametrize(
    "tokens,error_code,inspection",
    [
        (["project", "show", "absent"], "project_not_found", ("project", "list")),
        (["config", "get", "notifications"], "invalid_request", ("config", "list")),
        (["config", "describe", "notifications"], "invalid_request", ("config", "list")),
        (
            ["config", "set", "debug.enabled", "not-a-boolean"],
            "invalid_request",
            ("config", "describe", "debug.enabled"),
        ),
    ],
)
def test_real_rpc_error_keeps_stdout_and_adds_recovery_in_every_mode(
    tmp_path, monkeypatch, capsys, mode, tokens, error_code, inspection
):
    requests = []

    def post(url, **kwargs):
        requests.append(kwargs["json"])
        return httpx.Response(
            200,
            json={"ok": False, "error": {"code": error_code, "message": "test sentinel"}},
        )

    monkeypatch.setattr(httpx, "post", post)
    code = main.run([*tokens, "--output", mode], resolve=lambda **kw: instance(tmp_path))
    out, err = capsys.readouterr()
    assert code == 1
    assert out == f"{error_code}: test sentinel\n"
    assert len(requests) == 1
    command = format_command(
        (
            "vbot",
            *inspection,
            "--host",
            "192.0.2.8",
            "--port",
            "9123",
            "--data-dir",
            str(tmp_path),
        )
    )
    assert f"Next: {command}\n" in err


def test_saved_key_then_failed_refresh_preserves_failure_and_never_resends_secret(
    tmp_path, monkeypatch, capsys
):
    calls = []
    evidence = []
    original = _output.recovery_guidance

    def observe(args, result):
        evidence.append(result.failure)
        return original(args, result)

    def post(url, **kwargs):
        calls.append(kwargs["json"])
        if kwargs["json"]["method"] == "provider.set_key":
            return httpx.Response(
                200, json={"ok": True, "result": {"connection_id": "openai:api-key"}}
            )
        raise httpx.ConnectError("secret-sentinel", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(_output, "recovery_guidance", observe)
    code = main.run(
        ["provider", "key", "set", "openai", "secret-sentinel", "--refresh-models"],
        resolve=lambda **kw: instance(tmp_path),
    )
    assert code == 1
    assert [call["method"] for call in calls] == ["provider.set_key", "model.refresh_db"]
    assert evidence[0].request_state == "not_sent"
    assert evidence[0].method == "model.refresh_db"
    out, err = capsys.readouterr()
    assert "secret-sentinel" not in out + err


def test_local_resolution_failure_is_a_normal_error_exit(capsys, tmp_path):
    def resolve(**kwargs):
        raise OSError("test sentinel")

    assert main.run(["agent", "list"], resolve=resolve) == 1
    out, err = capsys.readouterr()
    assert not out
    assert "test sentinel" in err and "OSError" not in err
    assert "vbot agent list --help" in err

    assert main.run(["session", "show", "s", "--summary", "--json"], resolve=resolve) == 1
    out, _ = capsys.readouterr()
    assert json.loads(out)["error"]["message"] == "test sentinel"

    assert (
        main.run(
            ["session", "show", "s", "--json", "--port", "1234"], app_instance=instance(tmp_path)
        )
        == 2
    )
    out, _ = capsys.readouterr()
    assert json.loads(out)["ok"] is False

"""Cross-area navigation, output preservation, and operation status contracts."""

import argparse
import io
import json
import shlex
import sys
from typing import override

import httpx
import pytest

from cli import (
    _dispatch_agents,
    _dispatch_connections,
    _dispatch_operations,
    _output,
    _progress,
    main,
)
from cli._parser_common import AREA_HELP, COMMAND_PATHS
from cli._progress import ProgressPrinter, current_progress
from cli.formatting import output_mode, record_fields
from cli.parser import AREA_ALIASES, build_parser, parse_args
from cli.server_management import CommandResult, ServerInstance


def children(parser):
    return next(
        (a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction)), {}
    )


def test_every_area_and_command_has_discoverable_help_and_output_mode(capsys):
    root = build_parser()
    assert set(children(root)) == {*AREA_HELP, "help"}
    for argv in ([], ["help"], ["--help"]):
        with pytest.raises(SystemExit) as shown:
            parse_args(argv)
        assert shown.value.code == 0
        assert capsys.readouterr().out == root.format_help()
    seen = set()

    def visit(parser):
        if id(parser) in seen:
            return
        seen.add(id(parser))
        assert "--output" in parser._option_string_actions
        if not children(parser):
            interactive = parser.prog in {
                "vbot help",
                "vbot tui",
                "vbot desktop",
                "vbot devices pair",
                "vbot application tray",
            }
            assert ("--json" in parser._option_string_actions) == (not interactive), parser.prog
        with pytest.raises(SystemExit) as done:
            parser.parse_args(["--help"])
        assert done.value.code == 0
        for child in children(parser).values():
            visit(child)

    visit(root)
    assert len(seen) > 150


class _Terminal(io.StringIO):
    encoding = "utf-8"

    @override
    def isatty(self) -> bool:
        return True


@pytest.mark.parametrize(
    ("terminal", "term", "colored"),
    [(True, "xterm", True), (False, "xterm", False), (True, "dumb", False)],
    ids=["terminal", "pipe", "dumb-terminal"],
)
def test_help_is_colored_only_where_status_lines_are(monkeypatch, terminal, term, colored):
    # Python alone would color help under FORCE_COLOR even in a pipe or a dumb terminal.
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("PYTHON_COLORS", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", term)
    monkeypatch.setattr(_progress, "_windows_color", lambda stream: True)
    monkeypatch.setattr(sys, "stdout", _Terminal() if terminal else io.StringIO())
    root = build_parser()
    for parser in (root, children(children(root)["agent"])["list"]):
        assert ("\033[" in parser.format_help()) is colored


@pytest.mark.parametrize(
    "area,legacy,path",
    [
        (area, legacy, path)
        for area, paths in COMMAND_PATHS.items()
        for legacy, path in paths.items()
    ],
)
def test_nested_commands_and_legacy_spellings_preserve_every_argument(
    area, legacy, path, cli_parser
):
    leaf = children(children(cli_parser)[area])[legacy]
    example = leaf.description.split("Example: ", 1)[1]
    tokens = shlex.split(example.removeprefix("vbot "))
    # Examples may still be overridden by a builder. Both public paths must
    # reach exactly the same action, defaults, payload inputs and target.
    prefix = 2 if tokens[1] == legacy else 1 + len(path)
    arguments = [*tokens[prefix:], "--host", "192.0.2.8", "--port", "9123"]
    assert vars(parse_args([area, legacy, *arguments])) == vars(
        parse_args([area, *path, *arguments])
    )


@pytest.mark.parametrize("alias,canonical", AREA_ALIASES.items())
@pytest.mark.usefixtures("cli_parser")
def test_area_aliases_parse_identically(alias, canonical):
    # Collection areas share a list command; other aliased areas name their read command.
    command = {"performance": "status"}.get(canonical, "list")
    target = [command, "--host", "192.0.2.10", "--port", "9000"]
    if canonical == "session":
        target.insert(1, "test-agent")
    assert vars(parse_args([alias, *target])) == vars(parse_args([canonical, *target]))


@pytest.mark.parametrize(
    "tokens",
    [
        ["agent", "update", "a", "--model", "p/m", "--clear-model"],
        ["agent", "update", "a", "--temperature", "0.4", "--clear-temperature"],
        ["agent", "update", "a", "--thinking-effort", "none", "--clear-thinking-effort"],
        ["agent", "update", "a", "--fallback-models", "p/m", "--clear-fallback-models"],
        ["agent", "update", "a", "--workspace", "C:/x", "--default-workspace"],
        ["agent", "update", "a", "--project", "p", "--clear-project"],
        ["agent", "update", "a", "--compaction-policy", "{}", "--clear-compaction-policy"],
        ["project", "set", "p", "--default-agent", "a", "--clear-default-agent"],
        ["project", "set", "p", "--default-model", "p/m", "--clear-default-model"],
        ["project", "set", "p", "--default-temperature", "0.4", "--clear-default-temperature"],
        [
            "project", "add", "C:/x",
            "--default-thinking-effort", "none", "--clear-default-thinking-effort",
        ],
        ["provider", "set-key", "openai", "sentinel", "--stdin"],
        ["config", "set", "debug.enabled", "true", "--stdin"],
        ["chat", "message", "--file", "prompt.txt"],
        ["chat", "-", "--file", "prompt.txt"],
        ["automation", "create", "a", "--prompt", "x", "--file", "p", "--every", "30"],
        ["automation", "update", "j", "--prompt", "message", "--file", "prompt.txt"],

        ["automation", "update", "job", "--session", "s", "--clear-session"],
        ["uninstall", "--app-only", "--data-only"],
        ["update", "--discard", "--stash"],
        # Target options precede the area or follow the action, never split the command path.
        ["config", "--port", "8999", "get", "debug.enabled"],
        ["desktop", "--data-dir", "data"],
        ["--data-dir", "data", "desktop"],
        ["--host", "remote", "home"],
        ["--port", "8421", "config", "get", "debug.enabled", "--port", "8420"],
        ["--host", "remote", "agent", "list", "--host", "localhost"],
        ["--data-dir", "first", "home", "--data-dir", "second"],
        ["--port", "8421", "desktop", "--port", "8420"],
        ["--port", "8421", "--port", "8420", "agent", "list"],
        ["--port", "8421", "extensions", "demo", "--port", "8420", "export"],
    ],
)  # fmt: skip
def test_conflicting_or_misplaced_arguments_fail_before_dispatch(tokens):
    with pytest.raises(SystemExit) as error:
        parse_args(tokens)
    assert error.value.code == 2


@pytest.mark.parametrize(
    "tokens",
    [
        ["config", "get", "debug.enabled", "--host", "remote", "--port", "8999",
         "--data-dir", "data"],
        ["--host", "remote", "--port", "8999", "--data-dir", "data",
         "config", "get", "debug.enabled"],
        ["--host=remote", "--data-dir=data", "config", "get", "debug.enabled", "--port=8999"],
        ["--port", "8999", "config", "get", "debug.enabled", "--host", "remote",
         "--port", "8999", "--data-dir", "data"],
        ["--port", "8999", "config", "--output", "plain", "get", "debug.enabled",
         "--host", "remote", "--data-dir", "data"],
    ],
)  # fmt: skip
def test_target_options_before_the_area_and_after_the_action_are_kept(tokens):
    args = parse_args(tokens)
    assert (args.host, args.port, args.data_dir) == ("remote", 8999, "data")


@pytest.mark.parametrize(
    "tokens",
    [
        [],
        ["agent"],
        ["provider", "custom"],
        ["data-store", "snapshot"],
        ["help", "skill", "file"],
        ["--port", "8421", "agent"],
        ["--port", "8421", "help", "skill", "file"],
        ["help", "extensions", "run", "example", "operation"],
        ["help", "extensions", "example", "operation"],
        ["provider", "--output", "plain"],
        ["provider", "--output=plain", "custom"],
        ["--port", "8421", "provider", "--output", "plain", "custom"],
        ["--json", "provider", "custom", "--help"],
    ],
)
def test_bare_groups_show_help_without_dispatch(tokens, capsys):
    with pytest.raises(SystemExit) as done:
        main.run(tokens, resolve=lambda **kw: pytest.fail("discovery must not resolve a target"))
    assert done.value.code == 0
    assert not capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["--output", "bogus", "home", "--json"],
        ["--host", "--json", "home"],
        ["--start", "--json"],
        ["--json", "server"],
        ["provider", "--output", "bad", "custom", "--json", "list"],
        ["provider", "--output", "--json", "list"],
        ["extensions", "run", "--host", "--json", "example", "op"],
    ],
)
def test_early_usage_errors_honor_json_at_any_command_level(argv, capsys):
    with pytest.raises(SystemExit) as done:
        main.main(argv)
    assert done.value.code == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_arguments"


AREAS = [
    ("agent", ["list"]),
    ("project", ["list"]),
    ("session", ["list", "a"]),
    ("archive", ["list"]),
    ("data-store", ["status"]),
    ("agent-secrets", ["list"]),
    ("channel", ["list"]),
    ("tool", ["list"]),
    ("prompt", ["list"]),
    ("log", ["list"]),
    ("provider", ["list"]),
    ("model", ["list"]),
    ("task-model", ["list"]),
    ("skill", ["list"]),
    ("memory", ["list", "a"]),
    ("librarian", ["status", "a"]),
    ("extensions", ["list"]),
    ("automation", ["list"]),
    ("devices", ["list"]),
    ("statistics", ["overview"]),
    ("config", ["list"]),
    ("debug", ["status"]),
    ("performance", ["status"]),
]


OUTCOMES = [
    (True, (), "[OK]"),
    (False, (), "[ERROR]"),
    (True, ("Saved; further action required",), "[WARN]"),
]


# Every area and every outcome appear; the shared status output does not depend on
# the combination, so each area is paired with one outcome in turn.
@pytest.mark.parametrize(
    "area,tokens,ok,attention,marker",
    [
        pytest.param(area, tokens, *OUTCOMES[index % len(OUTCOMES)], id=area)
        for index, (area, tokens) in enumerate(AREAS)
    ],
)
def test_all_management_areas_report_outcomes_without_changing_payload(
    area, tokens, ok, attention, marker, tmp_path, monkeypatch, capsys
):
    instance = ServerInstance(
        "127.0.0.1", 9123, tmp_path, "http://127.0.0.1:9123", tmp_path / "test.log"
    )
    payload = '{"content": "warning: user text is data", "id": "exact-id"}'
    result = CommandResult(ok, payload, instance, attention=attention)
    name = f"dispatch_{area.replace('-', '_')}_command"
    owner = next(
        module
        for module in (_dispatch_agents, _dispatch_connections, _dispatch_operations)
        if hasattr(module, name)
    )
    monkeypatch.setattr(owner, name, lambda *a, **kw: result)
    code = main.run([area, *tokens], resolve=lambda **kw: instance)
    out, err = capsys.readouterr()
    assert code == (0 if ok else 1)
    assert payload in out
    assert marker in err
    assert "exact-id" not in err
    assert "\x1b" not in out + err
    assert not current_progress.get()


def test_plain_output_preserves_json_and_suppresses_status(tmp_path, monkeypatch, capsys):
    instance = ServerInstance(
        "127.0.0.1", 9123, tmp_path, "http://127.0.0.1:9123", tmp_path / "test.log"
    )
    message = '{"id": "a", "values": [1, 2]}'
    code = main.run(
        ["config", "raw", "--output", "plain"],
        resolve=lambda **kw: instance,
        raw_config_fn=lambda instance: CommandResult(True, message, instance),
    )
    assert code == 0
    out, err = capsys.readouterr()
    assert out == message + "\n"
    assert err == ""
    assert output_mode.get() == "auto"


def test_human_records_keep_exact_values_and_plain_layout():
    values = ["- id=one", " name=Two words name=three", " text=  spaces\nnew line"]
    with output_mode.set("human"):
        assert (
            record_fields(values, separator="")
            == "- id=one\n  name=Two words name=three\n  text=  spaces\nnew line"
        )
    with output_mode.set("plain"):
        assert record_fields(values, separator="") == "".join(values)


def test_real_long_rpc_announces_before_response_and_stops_heartbeat(tmp_path, monkeypatch, capsys):
    instance = ServerInstance(
        "127.0.0.1", 9123, tmp_path, "http://127.0.0.1:9123", tmp_path / "test.log"
    )
    printers = []

    def printer(**kwargs):
        item = ProgressPrinter(interval=0.01, **kwargs)
        printers.append(item)
        return item

    monkeypatch.setattr(_output, "ProgressPrinter", printer)

    def post(*args, **kwargs):
        assert "[WORK]" in capsys.readouterr().err
        assert kwargs["json"]["method"] == "model.refresh_db"

        class Response:
            status_code = 200

            def json(self):
                return {"ok": True, "result": {"refreshed_count": 1, "model_count": 4}}

        return Response()

    monkeypatch.setattr(httpx, "post", post)
    assert main.run(["model", "refresh"], resolve=lambda **kw: instance) == 0
    out, err = capsys.readouterr()
    assert "4 models" in out and "[OK]" in err
    assert all(not printer._thread.is_alive() for printer in printers)


def test_interrupted_command_returns_130_and_cleans_up(tmp_path, capsys):
    instance = ServerInstance(
        "127.0.0.1", 9123, tmp_path, "http://127.0.0.1:9123", tmp_path / "test.log"
    )

    def interrupted(instance):
        raise KeyboardInterrupt

    assert (
        main.run(["agent", "list"], resolve=lambda **kw: instance, list_agents=interrupted) == 130
    )
    assert "[WARN]" in capsys.readouterr().err
    assert current_progress.get() is None


@pytest.mark.parametrize(
    "modern,legacy",
    [
        (["show", "demo"], ["demo"]),
        (["set", "demo", "key", "value"], ["demo", "set", "key", "value"]),
        (["set", "demo", "key", "--stdin"], ["demo", "set", "key", "--stdin"]),
        (["operations", "demo"], ["demo", "operations"]),
        (
            ["run", "demo", "do-work", "--custom-flag", "exact value"],
            ["demo", "do-work", "--custom-flag", "exact value"],
        ),
    ],
)
def test_extensions_action_first_retains_owner_arguments(modern, legacy):
    left = parse_args(["extensions", *modern])
    right = parse_args(["extensions", *legacy])
    for field in ("selector", "rest", "host", "port", "data_dir", "stdin"):
        assert getattr(left, field) == getattr(right, field)


@pytest.mark.parametrize(
    "prefix",
    [
        ["--output", "plain"],
        ["--output=plain"],
        ["--port", "8421", "--output", "plain", "--host=remote"],
    ],
)
def test_root_output_option_keeps_aliases_and_dynamic_extension_arguments(prefix):
    assert parse_args([*prefix, "providers", "custom", "list"]).output == "plain"
    args = parse_args([*prefix, "extensions", "demo", "export", "--output", "json"])
    assert args.output == "plain"
    assert args.rest == ["export", "--output", "json"]
    grouped = parse_args([*prefix, "providers", "--json", "custom", "list"])
    assert grouped._structured_output
    extension = parse_args([*prefix, "extensions", "--json", "demo", "export", "--json"])
    assert extension._structured_output and extension.rest == ["export", "--json"]


@pytest.mark.parametrize("prefix", [[], ["--port", "9123", "--host", "192.0.2.8"]])
@pytest.mark.parametrize("command", [["run", "demo"], ["demo"]])
def test_extension_run_separates_target_options_from_operation_options(prefix, command):
    args = parse_args(
        [
            *prefix,
            "extensions",
            *command,
            "--host",
            "192.0.2.8",
            "--port",
            "9123",
            "--output",
            "plain",
            "export",
            "--host",
            "operation-target",
            "--port",
            "payload-port",
            "--url",
            "https://payload.example",
            "--data-dir",
            "payload-directory",
            "--output",
            "json",
        ]
    )
    assert (args.host, args.port, args.output) == ("192.0.2.8", 9123, "plain")
    assert args.rest == [
        "export",
        "--host",
        "operation-target",
        "--port",
        "payload-port",
        "--url",
        "https://payload.example",
        "--data-dir",
        "payload-directory",
        "--output",
        "json",
    ]

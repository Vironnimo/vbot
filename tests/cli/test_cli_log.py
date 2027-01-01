"""Tests for the ``vbot log`` commands."""

from __future__ import annotations

import json

from tests.cli.cli_test_support import FakeRpc, RunCli


def test_log_list_prints_the_daily_files_and_the_default(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("log.list", {"files": ["2026-05-11", "2026-05-10"], "default_file": "2026-05-11"})

    code, out, _err = run_cli("log", "list")

    assert code == 0
    assert rpc.calls == [("log.list", {})]
    assert out.count("2026-05-11") == 2
    assert "2026-05-10" in out


def test_log_read_prints_every_entry_field_and_its_continuation(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    entry = {
        "timestamp": "2026-05-11 09:00:00",
        "level": "info",
        "logger_name": "vbot.server.app",
        "message": "Ready\tto run",
        "continuation": "trace line\n\tnested frame\nlast frame",
    }
    rpc.reply("log.read", {"file": "2026-05-11", "cursor": "cursor-1", "entries": [entry]})

    code, out, _err = run_cli("log", "read", "2026-05-11")

    assert code == 0
    assert rpc.calls == [("log.read", {"file": "2026-05-11"})]
    assert "- 2026-05-11 09:00:00 [info] vbot.server.app - Ready\\tto run" in out
    assert out.splitlines()[-3:] == ["  trace line", "  \\tnested frame", "  last frame"]


def test_log_read_filters_the_level_before_keeping_the_last_entries(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    entries = [
        {
            "offset": i * 10,
            "level": "error",
            "message": f"sentinel-{i}",
            "continuation": "traceback-sentinel failure",
        }
        for i in range(120)
    ]
    newest_page = [
        entries[-1],
        {"level": "info", "continuation": "traceback-sentinel failure", "message": "excluded-info"},
        {"level": "error", "message": "excluded-error"},
        {"level": "error", "message": "traceback-sentinel", "continuation": "excluded-error"},
    ]
    # The newest page holds one match; the older page completes the requested two.
    rpc.reply(
        "log.read",
        {
            "entries": newest_page,
            "file": "test.log",
            "cursor": "page-token",
            "next_before": 1190,
        },
    )
    rpc.reply("log.read", {"entries": entries[:-1], "file": "test.log", "next_before": None})

    code, out, _err = run_cli(
        "log",
        "read",
        "test.log",
        "--page-size",
        "2",
        "--level",
        "error",
        "--query",
        "TRACEBACK-sentinel ",
    )

    assert code == 0
    assert rpc.calls == [
        ("log.read", {"file": "test.log"}),
        ("log.read", {"file": "test.log", "before": 1190, "cursor": "page-token"}),
    ]
    assert "sentinel-118" in out and "sentinel-119" in out
    assert "sentinel-117" not in out and "excluded-" not in out
    assert "traceback-sentinel" in out
    assert "--cursor page-token" in out
    continuation = out.split("Next: ", 1)[1]
    assert "--before 1180" in continuation
    assert (
        "--query=TRACEBACK-sentinel" in continuation
        and "--level error" in continuation
        and "--host " in continuation
    )


def test_log_read_retains_verified_matches_and_resumes_after_a_failed_page(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    hit = {"offset": 120, "level": "error", "message": "sentinel"}
    page = {"entries": [hit], "cursor": "first", "next_before": 80}
    rpc.reply("log.read", page).fail("log.read", "internal_error", "offline")
    rpc.reply("log.read", page).fail("log.read", "internal_error", "offline")
    rpc.reply("log.read", page).fail("log.read", "invalid_request", "source changed")
    args = ("log", "read", "test.log")
    code, out, _ = run_cli(*args, "--all")
    assert code == 1 and "offline" in out and "sentinel" in out
    assert "--limit 0 --before 80 --cursor first" in out
    code, out, _ = run_cli(*args, "--level", "error", "--limit", "3", "--json")
    report = json.loads(out)
    assert code == 1 and report["error"]["code"] == "internal_error"
    result = report["result"]
    assert result["incomplete"] and result["entries"] == [hit]
    assert (result["next_before"], result["cursor"]) == (80, "first")
    assert "--level error --json --limit 2 --before 80 --cursor first" in result["next_command"]
    # The same read across a rotation cannot safely combine the two files.
    code, out, _ = run_cli(*args, "--all", "--json")
    report = json.loads(out)
    assert code == 1 and report["error"]["code"] == "invalid_request"
    assert "result" not in report


def test_log_read_resumes_at_the_oldest_shown_byte_offset_and_can_read_all(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    messages = [str(i) + "x" * 6000 for i in range(3)]
    rows = [{"offset": i * 100, "message": message} for i, message in enumerate(messages)]
    rpc.reply("log.read", {"file": "test.log", "entries": rows, "cursor": "first"})
    for options, shown in (
        ((), 3),
        (("--limit", "2", "--output", "plain"), 2),
        (("--limit", "0", "--query", "xxx"), 3),
    ):
        code, out, _ = run_cli("log", "read", "test.log", *options)
        assert code == 0 and f"showing {shown} of 3 matching entries; --limit 0 reads all" in out
        assert all(message in out for message in messages[-shown:])
        assert "Next:" not in out
    code, out, _ = run_cli("log", "read", "test.log", "--limit", "2", "--json")
    result = json.loads(out)["result"]
    assert code == 0 and result["entries"] == rows[-2:] and result["next_command"] is None
    rpc.reply("log.read", {"file": "test.log", "entries": rows[:2]})
    rpc.reply("log.read", {"file": "test.log", "entries": rows, "cursor": "first"})
    code, out, _ = run_cli("log", "read", "test.log", "--page-size", "100")
    assert code == 0 and len(out) <= 10_000 and "--before 200" in out
    assert "2xxxxx" in out and "1xxxxx" not in out
    assert "--cursor first" in out
    code, out, _ = run_cli(
        "log", "read", "test.log", "--before", "200", "--cursor", "first", "--json"
    )
    result = json.loads(out)["result"]
    assert code == 0 and result["entries"] == rows[1:2] and result["next_before"] == 100
    assert "--json" in result["next_command"]
    assert "--cursor first" in result["next_command"]
    assert rpc.calls[-1] == ("log.read", {"file": "test.log", "before": 200, "cursor": "first"})
    for all_matches in (("--all",), ("--limit", "0"), ("--all", "--limit", "0")):
        code, out, _ = run_cli("log", "read", "test.log", *all_matches, "--json")
        result = json.loads(out)["result"]
        assert code == 0 and result["entries"] == rows and result["next_before"] is None

    calls = len(rpc.calls)
    for conflict in (("--limit", "100", "--all"), ("--all", "--page-size", "1", "--json")):
        code, *_ = run_cli("log", "read", "test.log", *conflict)
        assert code == 2 and len(rpc.calls) == calls


def test_log_read_rejects_a_stalled_cursor(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("log.read", {"entries": [], "next_before": 42, "cursor": "first"})
    code, out, _ = run_cli("log", "read", "test.log", "--level", "error")
    assert code == 1 and "cursor" in out and len(rpc.calls) == 2


def test_log_read_discloses_filters_across_split_entries(rpc: FakeRpc, run_cli: RunCli) -> None:
    tail = {"offset": 68, "level": "unknown", "message": "marker", "fragment": True}
    head = {"offset": 0, "level": "error", "message": "large"}
    rpc.reply("log.read", {"entries": [tail], "next_before": 68, "cursor": "first"})
    rpc.reply("log.read", {"entries": [head], "next_before": None})
    code, out, _ = run_cli(
        "log", "read", "test.log", "--level", "error", "--query", "marker", "--json"
    )
    report = json.loads(out)
    assert code == 0 and report["warnings"] and report["result"]["fragmented"]
    assert not report["result"]["entries"]

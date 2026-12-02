"""Tests for the ``vbot log`` commands."""

from __future__ import annotations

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
    entries: list[dict[str, str]] = [
        {"level": "error", "message": f"sentinel-{i}", "continuation": "traceback-sentinel"}
        for i in range(120)
    ]
    newest_page = [
        entries[-1],
        {"level": "info", "continuation": "traceback", "message": "excluded-info"},
        {"level": "error", "message": "excluded-error"},
    ]
    # The newest page holds one match; the older page completes the requested two.
    rpc.reply(
        "log.read",
        {"entries": newest_page, "file": "test.log", "cursor": "unused-handoff", "next_before": 90},
    )
    rpc.reply("log.read", {"entries": entries[:-1], "file": "test.log", "next_before": None})

    code, out, _err = run_cli(
        "log", "read", "test.log", "--limit", "2", "--level", "error", "--query", "TRACEBACK"
    )

    assert code == 0
    assert rpc.calls == [
        ("log.read", {"file": "test.log"}),
        ("log.read", {"file": "test.log", "before": 90}),
    ]
    assert "sentinel-118" in out and "sentinel-119" in out
    assert "sentinel-117" not in out and "excluded-" not in out
    assert "traceback-sentinel" in out
    assert "unused-handoff" not in out


def test_log_read_rejects_a_stalled_cursor(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("log.read", {"entries": [], "next_before": 42})
    code, out, _ = run_cli("log", "read", "test.log", "--level", "error")
    assert code == 1 and "cursor" in out and len(rpc.calls) == 2

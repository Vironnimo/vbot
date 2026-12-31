"""Read-only CLI inspection of the server's background work and Recall index."""

from __future__ import annotations

import json

import pytest

from tests.cli.cli_test_support import FakeRpc, RunCli


def test_activity_list_pages_server_work_and_exposes_failures(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    activities: list[dict[str, object]] = [
        {
            "id": "local_setup:small",
            "state": "running",
            "phase": "download",
            "progress": {"completed": 7, "total": 58, "unit": "bytes"},
        },
        {
            "id": "recall_index",
            "state": "failed",
            "error": "index_unavailable",
            "message": "failed\ncheck files",
        },
    ]
    rpc.reply("activity.list", {"activities": activities})
    code, out, _ = run_cli("activity", "list", "--limit", "1")
    assert code == 0 and "local_setup:small" in out and "7/58 bytes" in out
    assert "activity list --limit 1 --cursor " in out and "--port 8420" in out
    cursor = out.split("--cursor ")[1].split()[0]
    code, out, _ = run_cli("activity", "list", "--offset", "1")
    assert code == 0 and "index_unavailable" in out and r"failed\ncheck files" in out
    code, out, _ = run_cli("activity", "list", "--limit", "1", "--json")
    assert code == 0 and json.loads(out) == {
        "activities": activities[:1],
        "offset": 0,
        "total": 2,
        "next_offset": 1,
        "next_cursor": cursor,
    }
    code, out, _ = run_cli("activity", "list", "--limit", "0", "--json")
    assert code == 2 and json.loads(out)["error"]["code"] == "invalid_arguments"
    assert rpc.calls == [("activity.list", {})] * 3
    code, out, _ = run_cli("activity", "list", "--limit", "1", "--offset", "0", "--all", "--json")
    assert code == 0 and json.loads(out)["activities"] == activities
    assert json.loads(out)["next_offset"] is None
    code, out, _ = run_cli("activity", "list", "--cursor", cursor, "--all", "--json")
    assert code == 2 and json.loads(out)["error"]["code"] == "invalid_arguments"
    updated = {**activities[0], "state": "completed"}
    rpc.reply("activity.list", {"activities": [activities[1], updated]})
    code, out, _ = run_cli("activity", "list", "--cursor", cursor, "--json")
    assert code == 0 and json.loads(out)["activities"] == activities[1:]
    code, out, _ = run_cli("activity", "list", "--cursor", cursor, "--json")
    assert code == 1 and json.loads(out)["error"]["code"] == "stale_cursor"


def test_recall_status_reports_actual_coverage_failure_and_retry(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    status = {
        "state": "retrying",
        "provider": "test",
        "model": "emb",
        "indexed": 81,
        "waiting": 12,
        "skipped": 4,
        "last_error": {"code": "provider_failed", "message": "A\nB"},
        "next_attempt_at": "2026-12-02T15:00:00Z",
    }
    rpc.reply("recall.status", status)
    rpc.reply("recall.status", status)
    rpc.reply("recall.status", {**status, "state": "idle", "waiting": 0})
    code, out, _ = run_cli("recall", "status")
    assert code == 0 and all(
        value in out
        for value in (
            "retrying",
            "test/emb",
            "81",
            "12",
            "4",
            "provider_failed",
            r"A\nB",
            "2026-12-02T15:00:00Z",
        )
    )
    code, out, _ = run_cli("recall", "status", "--json")
    assert code == 0 and json.loads(out) == status
    code, out, _ = run_cli("recall", "status")
    assert code == 0 and "Settings > Conversation search > Rebuild" in out
    assert rpc.methods == ["recall.status"] * 3


@pytest.mark.parametrize(("area", "verb"), [("activity", "list"), ("recall", "status")])
def test_background_reads_preserve_failures_and_refuse_missing_data(
    area: str, verb: str, rpc: FakeRpc, run_cli: RunCli
) -> None:
    method = f"{area}.{verb}"
    rpc.fail(method, "domain_error", "test refusal").reply(method, {})
    for expected in ("domain_error", "invalid_response"):
        code, out, _ = run_cli(area, verb, "--json")
        assert code == 1 and json.loads(out)["error"]["code"] == expected

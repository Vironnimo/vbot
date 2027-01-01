"""Tests for the ``vbot debug`` commands: RPC requests and printed output."""

from __future__ import annotations

import json

import pytest

from tests.cli.cli_test_support import FakeRpc, RunCli


@pytest.mark.parametrize(("enabled", "shown"), [(True, "yes"), (False, "no")])
def test_debug_status_prints_the_debug_state(
    rpc: FakeRpc, run_cli: RunCli, enabled: bool, shown: str
) -> None:
    state = {"enabled": enabled, "trace_limit": 50, "trace_count": 3, "data_directory": "C:/data"}
    rpc.reply("debug.status", state)

    code, out, _err = run_cli("debug", "status")

    assert code == 0
    assert rpc.calls == [("debug.status", {})]
    assert out.splitlines() == [
        f"enabled={shown} trace_limit=50 trace_count=3 data_directory=C:/data"
    ]


def test_debug_traces_prints_one_row_per_trace(rpc: FakeRpc, run_cli: RunCli) -> None:
    trace = {
        "trace_id": "abc123",
        "type": "model_probe",
        "timestamp": "2026-06-11T08:00:00+00:00",
        "duration_ms": 412,
        "provider_id": "openai",
        "model_id": "",
    }
    slow = {**trace, "slow_ms": 31_000}
    rpc.reply("debug.trace_list", {"traces": [trace, slow]})

    code, out, _err = run_cli("debug", "traces")

    assert code == 0
    assert rpc.calls == [("debug.trace_list", {})]
    assert out.splitlines()[1:] == [
        "- id=abc123 type=model_probe timestamp=2026-06-11T08:00:00+00:00 "
        "duration_ms=412 provider=openai model=-",
        "- id=abc123 type=model_probe timestamp=2026-06-11T08:00:00+00:00 "
        "duration_ms=412 provider=openai model=- slow_first_output_ms=31000",
    ]


def test_debug_trace_prints_the_trace_as_indented_json(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("debug.trace_get", {"trace": {"trace_id": "abc123", "type": "model_probe"}})

    code, out, _err = run_cli("debug", "trace", "abc123")

    assert code == 0
    assert rpc.calls == [("debug.trace_get", {"trace_id": "abc123"})]
    assert out.splitlines() == ["{", '  "trace_id": "abc123",', '  "type": "model_probe"', "}"]


def test_debug_clear_posts_the_clear_request(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("debug.trace_clear", {"cleared": True})

    code, out, _err = run_cli("debug", "clear")

    assert code == 0
    assert rpc.calls == [("debug.trace_clear", {})]
    assert out.strip()


def test_debug_probe_prints_the_model_preview_and_the_trace_hint(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rpc.reply(
        "debug.model_probe",
        {
            "trace_id": "abc123",
            "status_code": 200,
            "duration_ms": 412,
            "raw_response": "private-provider-response",
            "model_preview": {
                "model_count": 2,
                "models": [
                    {"id": "gpt-5.2", "name": "GPT-5.2"},
                    {"id": "gpt-4o", "name": "GPT-4o"},
                ],
            },
        },
    )

    code, out, _err = run_cli("debug", "probe", "openai", "--connection", "openai:api-key")

    assert code == 0
    assert rpc.calls == [
        ("debug.model_probe", {"provider_id": "openai", "connection_id": "openai:api-key"})
    ]
    for line in (
        "probe openai: status_code=200 duration_ms=412 trace_id=abc123",
        "model_count: 2",
        "- gpt-5.2",
        "- gpt-4o",
        "debug trace abc123",
    ):
        assert line in out
    code, out, _ = run_cli("debug", "probe", "openai", "--connection", "openai:api-key", "--json")
    assert code == 0
    result = json.loads(out)["result"]
    assert result["model_preview"]["model_count"] == 2
    assert result["trace_id"] == "abc123" and "private-provider-response" not in out
    rpc.reply(
        "debug.model_probe",
        {
            "trace_id": "probe2",
            "duration_ms": 101,
            "status_code": 401,
            "model_preview": {"error": "HTTP 401"},
        },
    )
    run_cli("debug", "probe", "openai", "--connection", "openai:api-key")
    code, out, _ = run_cli("debug", "probe", "openai", "--connection", "openai:api-key")
    assert code == 1 and "HTTP 401" in out
    assert "debug trace probe2 --host" in out


def test_debug_probe_warns_when_only_the_preview_is_available(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    preview = {"model_count": 1, "models": [{"id": "gemini-example", "name": "Example"}]}
    rpc.reply("debug.model_probe", {"trace_id": None, "status_code": 200, "model_preview": preview})
    args = ("debug", "probe", "google", "--connection", "google:api-key")
    code, out, _ = run_cli(*args)
    assert code == 0 and "gemini-example" in out and "debug trace " not in out
    code, out, _ = run_cli(*args, "--json")
    result = json.loads(out)
    assert code == 0 and result["warnings"]
    assert result["result"]["trace_id"] is None and result["result"]["model_preview"] == preview


def test_debug_speech_lists_metadata_and_shows_the_selected_recording(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    recordings = [
        {"recording_id": "two", "timestamp": "now", "error": None, "text": "private transcript"},
        {
            "recording_id": "one",
            "timestamp": "earlier",
            "error": {"message": "no audio"},
            "text": None,
        },
    ]
    rpc.reply("debug.speech_list", {"recordings": recordings})
    code, out, _ = run_cli("debug", "speech", "list", "--limit", "1")
    assert code == 0 and "two" in out and "private transcript" not in out
    assert "debug speech list --cursor " in out and "--limit 1 --host" in out
    code, out, _ = run_cli("debug", "speech", "list", "--limit", "1", "--all", "--json")
    assert code == 0 and "private transcript" not in out
    assert [r["recording_id"] for r in json.loads(out)["result"]["recordings"]] == ["two", "one"]
    code, out, _ = run_cli("debug", "speech", "show", "one")
    assert code == 0 and json.loads(out) == recordings[1]
    rpc.reply("debug.speech_list", {"recordings": recordings[:1], "unreadable_count": 1})
    code, out, _ = run_cli("debug", "speech", "show", "absent")
    assert code == 1 and "absent" in out
    code, out, _ = run_cli("debug", "speech", "list", "--all", "--json")
    report = json.loads(out)
    assert code == 0 and report["warnings"] and report["result"]["unreadable_count"] == 1
    assert [row["recording_id"] for row in report["result"]["recordings"]] == ["two"]
    code, out, _ = run_cli("debug", "speech", "show", "one", "--json")
    report = json.loads(out)
    assert code == 1 and report["result"] == {"recording_id": "one", "unreadable_count": 1}
    assert "debug speech show one --host" in report["error"]["message"]


def test_debug_speech_cursor_survives_new_recordings_but_refuses_a_lost_anchor(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rows = [{"recording_id": key} for key in ("new", "anchor", "old")]
    rpc.reply("debug.speech_list", {"recordings": rows[1:]})
    rpc.reply("debug.speech_list", {"recordings": rows})
    rpc.reply("debug.speech_list", {"recordings": rows[:1]})
    args = ("debug", "speech", "list", "--limit", "1", "--json")
    code, out, _ = run_cli(*args)
    assert code == 0
    cursor = json.loads(out)["result"]["next_cursor"]
    code, out, _ = run_cli(*args, "--cursor", cursor)
    assert code == 0 and json.loads(out)["result"]["recordings"] == rows[2:]
    code, out, _ = run_cli(*args, "--cursor", cursor)
    assert code == 1 and json.loads(out)["ok"] is False


def test_debug_speech_clear_requires_explicit_confirmation(rpc: FakeRpc, run_cli: RunCli) -> None:
    code, _, _ = run_cli("debug", "speech", "clear")
    assert code == 2 and not rpc.calls
    rpc.reply("debug.speech_clear", {"cleared": True})
    code, out, _ = run_cli("debug", "speech", "clear", "--yes")
    assert code == 0 and out.strip() and rpc.methods == ["debug.speech_clear"]


def test_debug_commands_report_the_disabled_debug_mode(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.fail("debug.trace_list", "domain_error", "debug mode is not enabled", status=200)

    code, out, err = run_cli("debug", "traces")

    assert code == 1
    assert "debug mode is not enabled" in out
    assert "rpc_method: debug.trace_list" in err
    assert "request_state: responded" in err

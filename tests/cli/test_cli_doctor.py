"""Tests for the local ``vbot doctor`` commands that validate config files in a data-dir."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from cli import main as cli_main
from cli import server_management
from cli.recovery_report import write_recovery_report
from cli.server_management import HealthProbeResult


def _doctor(capsys: pytest.CaptureFixture[str], command: str, data_dir: Path) -> tuple[int, str]:
    code = cli_main.run(["doctor", command, "--data-dir", str(data_dir)])
    return code, capsys.readouterr().out


@pytest.mark.parametrize(
    ("settings", "code", "verdict", "details"),
    [
        pytest.param(None, 0, "[OK]", ["missing (defaults will be used)"], id="missing"),
        pytest.param(
            {"format_version": 1, "server_port": 8500}, 0, "[OK]", ["valid_files: 1"], id="valid"
        ),
        pytest.param(
            {"format_version": 1, "typo": True}, 0, "[WARN]", ["$.typo"], id="usable-with-warning"
        ),
        pytest.param(
            {"format_version": 1, "server_port": 0, "typo": True},
            1,
            "[ERROR]",
            ["errors: 1", "warnings: 1", "$.typo", "$.server_port"],
            id="errors-and-warnings",
        ),
    ],
)
def test_doctor_settings_reports_the_settings_file_state(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    settings: dict[str, object] | None,
    code: int,
    verdict: str,
    details: list[str],
) -> None:
    if settings is not None:
        (tmp_path / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

    exit_code, out = _doctor(capsys, "settings", tmp_path)

    lines = out.splitlines()
    assert exit_code == code
    assert lines[1:3] == [
        f"data_dir: {tmp_path.resolve()}",
        f"file: {tmp_path.resolve() / 'settings.json'}",
    ]
    assert lines[-1].startswith(verdict)
    for detail in details:
        assert detail in out
    assert (
        lines[0]
        == f"doctor settings: {'failed' if code else 'warning' if verdict == '[WARN]' else 'ok'}"
    )
    assert not capsys.readouterr().err
    if settings is not None:
        assert json.loads((tmp_path / "settings.json").read_text()) == settings


def test_doctor_config_reports_every_config_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "settings.json").write_text(
        '{"format_version":1,"server_port":8400,"server_port":8500}', encoding="utf-8"
    )
    agent_dir = tmp_path / "agents" / "broken"
    agent_dir.mkdir(parents=True)
    agent_dir.joinpath("agent.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "id": "broken",
                "name": "Broken Agent",
                "model": "",
                "fallback_models": [],
                "temperature": 9,
                "thinking_effort": None,
                "allowed_tools": ["read_file"],
                "allowed_skills": ["*"],
                "custom_system_prompt_enabled": False,
                "created_at": "2026-05-03T12:00:00Z",
                "updated_at": "2026-05-03T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    code, out = _doctor(capsys, "config", tmp_path)

    assert code == 1
    for text in (
        f"data_dir: {tmp_path.resolve()}",
        "files_checked: 2",
        "errors: 1",
        "warnings: 2",
        "valid_files: 0",
        "$.server_port",
        "keep a single entry",
        "agents/broken/agent.json",
        "$.temperature",
        # A retired field is an unknown field: reported, kept on disk, not an error.
        "$.allowed_tools",
    ):
        assert text in out


def test_doctor_config_summarizes_a_directory_of_many_valid_documents(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "settings.json").write_text(json.dumps({"format_version": 1}), encoding="utf-8")
    attachments = tmp_path / "artifacts" / "attachments"
    attachments.mkdir(parents=True)
    for index in range(1, 7):
        attachment_id = f"att_00000000000{index}"
        sidecar = {
            "format_version": 1,
            "id": attachment_id,
            "filename": "notes.txt",
            "media_type": "text/plain",
            "size_bytes": 5 if index < 6 else -1,
            "stored_at": "2026-06-18T10:00:00+00:00",
        }
        (attachments / f"{attachment_id}.json").write_text(json.dumps(sidecar), encoding="utf-8")

    code, out = _doctor(capsys, "config", tmp_path)

    lines = out.splitlines()
    assert code == 1
    assert "files_checked: 7" in lines
    assert "valid_files: 6" in lines
    assert "artifacts/attachments/att_000000000006.json:" in lines
    assert not any(line.endswith("att_000000000001.json: valid") for line in lines)


@pytest.mark.parametrize("command", ["settings", "config"])
@pytest.mark.parametrize("kind", ["missing", "file"])
def test_doctor_rejects_invalid_data_directory_without_creating_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str, kind: str
) -> None:
    target = tmp_path / "data"
    if kind == "file":
        target.write_text("keep me", encoding="utf-8")
    code = cli_main.run(["doctor", command, "--data-dir", str(target), "--json"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert code == 1
    assert result["status"] == "failed"
    assert result["read_only"] is True
    assert result["findings"][0]["code"] == (
        "missing_data_dir" if kind == "missing" else "wrong_file_type"
    )
    assert not captured.err
    assert target.read_text() == "keep me" if kind == "file" else not target.exists()


@pytest.mark.parametrize(
    ("content", "expected_code"),
    [(b'{"format_version":1,', "invalid_json"), (b"\xffsecret-content", "invalid_encoding")],
)
def test_doctor_json_reports_parse_failures_without_exposing_contents(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: bytes, expected_code: str
) -> None:
    path = tmp_path / "settings.json"
    path.write_bytes(content)
    code = cli_main.run(["doctor", "settings", "--data-dir", str(tmp_path), "--json"])
    result = json.loads(capsys.readouterr().out)
    assert code == 1
    assert result["findings"][0]["code"] == expected_code
    assert result["findings"][0]["recommendation"]
    assert "secret-content" not in str(result)
    assert path.read_bytes() == content


def test_doctor_pages_findings_with_global_verdict_and_exact_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "settings.json"
    content = json.dumps(
        {
            "format_version": 1,
            "server_port": 0,
            **{f"unknown_{index:03}": "secret-value" for index in range(75)},
        }
    )
    path.write_text(content, encoding="utf-8")
    args = ["doctor", "settings", "--data-dir", str(tmp_path), "--limit", "100"]
    assert cli_main.run(args) == 1
    plain = capsys.readouterr().out
    assert len(plain) < 10000
    assert "Next:" in plain
    assert plain.index("$.server_port") < plain.index("$.unknown_")
    found = []
    offset = 0
    while True:
        assert cli_main.run([*args[:-2], "--limit", "20", "--json", "--offset", str(offset)]) == 1
        result = json.loads(capsys.readouterr().out)
        assert result["errors"] == 1 and result["warnings"] == 75
        assert result["total_findings"] == 76
        found.extend(result["findings"])
        if result["next_offset"] is None:
            break
        offset = result["next_offset"]
        assert str(tmp_path) in result["next_command"]
    assert len(found) == len({finding["path"] for finding in found}) == 76
    assert all(finding["code"] == "unknown_field" for finding in found[1:])
    assert all(finding["recommendation"] for finding in found)
    assert cli_main.run([*args[:-2], "--all", "--limit", "1", "--json"]) == 1
    complete = json.loads(capsys.readouterr().out)
    assert complete["findings"] == found
    assert complete["next_offset"] is None and complete["next_command"] is None
    assert cli_main.run([*args[:-2], "--all"]) == 1
    assert "findings: 1-76 of 76" in capsys.readouterr().out
    assert "secret-value" not in str(found)
    assert path.read_text() == content


def test_doctor_escapes_terminal_control_characters_but_json_keeps_exact_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key = "unknown\nNext: injected\x1b[31m"
    (tmp_path / "settings.json").write_text(json.dumps({"format_version": 1, key: "secret"}))
    args = ["doctor", "settings", "--data-dir", str(tmp_path)]
    assert cli_main.run(args) == 0
    plain = capsys.readouterr().out
    assert "\nNext: injected" not in plain
    assert "\x1b" not in plain
    assert cli_main.run([*args, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert key in result["findings"][0]["message"]


@pytest.mark.parametrize(
    "arguments",
    [
        ["--limit", "0"],
        ["--limit", "101"],
        ["--offset", "-1"],
        ["--host", "localhost"],
        ["--all", "--offset", "3"],
    ],
)
def test_doctor_rejects_invalid_options(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli_main.run(["doctor", "config", *arguments])
    assert stopped.value.code == 2


_FAILED_ATTEMPT_LOG = """\
2026-11-28 09:00:00 [ERROR] vbot.core - Provider request failed earlier
2026-11-28 09:00:01 [INFO] vbot.server - Server started (version=1.0 mode=normal)
2026-11-28 09:30:00 [INFO] vbot.server - Server stopped (reason=control uptime=30m)
2026-11-28 10:00:04 [ERROR] vbot.core - Runtime startup failed
Traceback (most recent call last):
  File "core/sessions/store.py", line 114, in __init__
core.database.errors.DatabaseCorruptError: sessions (sessions.db) cannot be opened safely
2026-11-28 10:00:05 [WARN] vbot.server - Server stopped (reason=startup_failed uptime=3s)
"""


def test_doctor_report_writes_the_failed_start_attempt_and_keeps_ten_reports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import cli.recovery_report as recovery_report

    monkeypatch.setattr(recovery_report, "write_recovery_report", write_recovery_report)
    closed = HealthProbeResult(reachable=False, is_vbot=False, error="ConnectError")
    monkeypatch.setattr(server_management, "probe_health", lambda _instance: closed)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "2026-11-28.log").write_text(_FAILED_ATTEMPT_LOG, encoding="utf-8")
    reports = tmp_path / "recovery-reports"
    reports.mkdir()
    for day in range(10, 20):
        (reports / f"202611{day}T000000Z.md").write_text("old", encoding="utf-8")
    previous = set(reports.glob("*.md"))

    code, out = _doctor(capsys, "report", tmp_path)

    lines = out.splitlines()
    [written] = set(reports.glob("*.md")) - previous
    assert code == 0
    assert lines[0] == f"Recovery report written to {written}."
    assert (
        "last_server_start: failed at 2026-11-28 10:00:05: core.database.errors."
        "DatabaseCorruptError: sessions (sessions.db) cannot be opened safely"
    ) in lines
    assert "Read the file" in lines[-1]
    # The newest ten reports stay; the oldest one gave way to the new report.
    assert len(list(reports.glob("*.md"))) == 10
    assert not (reports / "20261110T000000Z.md").exists()
    text = written.read_text(encoding="utf-8")
    sections = text.split("\n## ")
    attempt = next(section for section in sections if section.startswith("Last server start"))
    recent = next(section for section in sections if section.startswith("Recent warnings"))
    assert "## Instructions for the assistant" in text
    assert "Runtime startup failed" in attempt and "Traceback" in attempt
    # Only the newest attempt counts as the start; earlier errors are listed apart.
    assert "Provider request failed earlier" not in attempt
    assert "Provider request failed earlier" in recent
    assert any(section.startswith("Data store") for section in sections)
    assert any(section.startswith("Configuration check") for section in sections)
    instance = server_management.ServerInstance(
        host="127.0.0.1",
        port=22353,
        url="http://127.0.0.1:22353",
        data_dir=tmp_path,
        log_path=logs,
    )
    report = write_recovery_report(instance, trigger="server_start")
    commands = report.path.read_text(encoding="utf-8").split("## Commands")[1].split("## ")[0]
    for action in ("server status", "server start", "server stop", "data-store status"):
        assert f"{action} --host 127.0.0.1 --port 22353" in commands
    assert "doctor config --data-dir" in commands
    if os.name == "nt":
        assert "`& " in commands

    # Numeric suffixes must also order same-second writes after a clock rollback.
    from datetime import UTC, datetime, timedelta

    first = datetime(2026, 11, 1, tzinfo=UTC)
    issued = [
        write_recovery_report(
            instance, trigger="manual", now=first - timedelta(seconds=step // 6)
        ).path
        for step in range(12)
    ]
    assert len(set(issued)) == 12
    assert set(reports.glob("*.md")) == set(issued[-10:])


def test_recovery_report_uses_only_the_latest_attempt_across_log_sources(
    instance: server_management.ServerInstance, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cli.recovery_report as recovery_report

    data = instance.data_dir
    logs = data / "logs"
    logs.mkdir(parents=True)
    day = logs / "2026-11-28.log"
    older = logs / "2026-11-27.log"
    startup = logs / "server-startup.log"
    install = recovery_report._Installation(data, "test", "release", data)
    monkeypatch.setattr(recovery_report, "_installation", lambda _: install)
    monkeypatch.setattr(recovery_report, "_data_store", lambda _: recovery_report._Store("ok", ""))
    monkeypatch.setattr(
        recovery_report, "_configuration", lambda _: recovery_report._Configuration("ok", "")
    )
    # Rotation removed yesterday's log between listing and reading.
    monkeypatch.setattr(recovery_report, "_daily_logs", lambda _: [day, older])
    day.write_text(_FAILED_ATTEMPT_LOG, encoding="utf-8")
    report = write_recovery_report(instance, trigger="manual")
    assert "DatabaseCorruptError" in report.last_start
    assert older.name in report.path.read_text(encoding="utf-8")

    # Process output predating the daily log cannot explain its last failure.
    startup.write_text("vBot server cannot start: preflight-sentinel\n", encoding="utf-8")
    os.utime(day, (1000, 1000))
    os.utime(startup, (900, 900))
    assert "DatabaseCorruptError" in write_recovery_report(instance, trigger="update").last_start
    os.utime(startup, (1100, 1100))
    report = write_recovery_report(instance, trigger="manual")
    assert (
        "preflight-sentinel" in report.last_start
        and "DatabaseCorruptError" not in report.last_start
    )

    # A missing newest file must not make an older success look current.
    day.unlink()
    older.write_text(
        "2026-11-27 23:00:00 [INFO] vbot.server - Server started (version=1.0)\n",
        encoding="utf-8",
    )
    report = write_recovery_report(instance, trigger="manual")
    assert "2026-11-27" not in report.last_start and "preflight-sentinel" not in report.last_start
    assert day.name in report.path.read_text(encoding="utf-8")


@pytest.mark.parametrize("blocked", ["data_dir", "report"])
def test_recovery_report_falls_back_when_a_location_cannot_be_checked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    blocked: str,
) -> None:
    import tempfile
    from datetime import UTC, datetime

    from cli._server_target import ServerInstance

    moment = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
    reports = tmp_path / "recovery-reports"
    reports.mkdir()
    existing = reports / "20261128T120000Z.md"
    existing.write_text("earlier report", encoding="utf-8")
    fallback_tmp = tmp_path / "fallback-tmp"
    fallback_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(fallback_tmp))
    real_stat = os.stat
    target = os.path.abspath(tmp_path if blocked == "data_dir" else existing)

    def blocked_stat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if not isinstance(path, int) and os.path.abspath(os.fsdecode(path)) == target:  # type: ignore[arg-type]
            raise PermissionError("access denied")
        return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "stat", blocked_stat)
    instance = ServerInstance(
        host="127.0.0.1",
        port=22333,
        url="http://127.0.0.1:22333",
        data_dir=tmp_path,
        log_path=tmp_path / "logs",
    )

    report = write_recovery_report(instance, trigger="manual", now=moment)

    monkeypatch.undo()
    assert report.path != existing
    assert report.path.is_relative_to(fallback_tmp)
    assert any(
        record.name == "vbot.cli.recovery_report"
        and record.levelname == "WARNING"
        and str(tmp_path if blocked == "data_dir" else reports) in record.getMessage()
        and "access denied" in record.getMessage()
        for record in caplog.records
    )
    assert existing.read_text(encoding="utf-8") == "earlier report"
    assert report.path.read_text(encoding="utf-8").strip() != "earlier report"

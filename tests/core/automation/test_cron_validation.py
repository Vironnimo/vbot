"""Tests for Automation-owned ``cron/jobs.json`` validation."""

from __future__ import annotations

import json
from pathlib import Path

from core.automation import validate_cron_jobs_data, validate_cron_jobs_file
from tests.core.automation.cron_test_support import make_service

_AGENT_ID_SLUG_ERROR = "must be 1-64 characters using only letters, numbers, hyphen, or underscore"


def _diagnostics(data: object) -> list[tuple[str, str, str]]:
    return [
        (diagnostic.severity, diagnostic.path, diagnostic.message)
        for diagnostic in validate_cron_jobs_data(data)
    ]


def test_validate_cron_jobs_data_rejects_path_traversal_agent_id() -> None:
    diagnostics = _diagnostics(
        {
            "format_version": 2,
            "jobs": [{"id": "job-1", "agent_id": "../escape", "name": "x", "prompt": "do it"}],
        }
    )

    assert ("error", "$.jobs[0].agent_id", _AGENT_ID_SLUG_ERROR) in diagnostics


def test_validate_cron_jobs_data_accepts_missing_defaulted_metadata() -> None:
    diagnostics = _diagnostics(
        {
            "format_version": 2,
            "jobs": [
                {
                    "id": "job-1",
                    "agent_id": "main",
                    "name": "Daily",
                    "prompt": "do it",
                    "schedule_type": "cron",
                    "cron_expression": "0 9 * * *",
                }
            ],
        }
    )

    assert diagnostics == []


def test_file_diagnostics_and_loader_agree_on_schedule_requirements(tmp_path: Path) -> None:
    instant = "2030-01-01T12:00:00Z"
    interval: dict[str, object] = {
        "schedule_type": "interval",
        "interval_seconds": 60,
        "interval_anchor_at": instant,
    }
    once: dict[str, object] = {"schedule_type": "once", "run_at": instant}
    cron: dict[str, object] = {"schedule_type": "cron", "cron_expression": "0 9 * * *"}
    cases = [
        (interval, "interval_seconds", None),
        (interval, "interval_anchor_at", None),
        (interval, "interval_anchor_at", "tomorrow"),
        (once, "run_at", None),
        (once, "run_at", "tomorrow"),
        (once, "remaining_runs", 2),
        (cron, "cron_expression", None),
        (cron, "cron_expression", "0 * * *"),
        (cron, "cron_expression", "61 9 * * *"),
    ]
    path = tmp_path / "cron" / "jobs.json"
    path.parent.mkdir(exist_ok=True)
    base = {"name": "Check", "agent_id": "main", "prompt": "Check"}
    good = [
        {**base, "id": f"good{i}", **schedule} for i, schedule in enumerate((interval, once, cron))
    ]
    bad = [
        {**base, "id": f"bad{i}", **schedule, field: value}
        for i, (schedule, field, value) in enumerate(cases)
    ]
    source = json.dumps({"format_version": 2, "jobs": bad + good}).encode()
    path.write_bytes(source)
    diagnostics = validate_cron_jobs_file(path).diagnostics
    assert [(d.severity, d.path) for d in diagnostics] == [
        ("error", f"$.jobs[{i}].{field}") for i, (_, field, _) in enumerate(cases)
    ]
    service, _ = make_service(tmp_path, tz="UTC")
    assert {job.id for job in service.list_jobs()} == {item["id"] for item in good}
    assert service.projection().incomplete
    assert path.read_bytes() == source


def test_validate_cron_jobs_data_checks_delivery_watch_and_last_answer() -> None:
    base = {
        "id": "job-1",
        "agent_id": "main",
        "name": "Daily",
        "prompt": "do it",
        "schedule_type": "cron",
        "cron_expression": "0 9 * * *",
    }
    diagnostics = _diagnostics(
        {
            "format_version": 2,
            "jobs": [
                {**base, "delivery": {"kind": "chat", "channel_id": "tg-main"}},
                {**base, "id": "job-2", "delivery": {"kind": "app", "sound": True}},
                {**base, "id": "job-3", "last_result": {"text": "x" * 2001, "at": "now"}},
                {**base, "id": "job-4", "last_run_silent": "yes"},
                {**base, "id": "job-5", "watch": {"command": "ls", "url": "https://a.example"}},
                {**base, "id": "job-6", "watch": {"url": "file:///etc/hosts"}},
                {**base, "id": "job-7", "notifications": [None]},
                {**base, "id": "job-8", "permission_ceiling": {"layers": "all"}},
                {**base, "id": "job-9", "unread_alert": {"message": "Failed.", "at": "now"}},
                {**base, "id": "job-10", "dropped_notifications": -1},
            ],
        }
    )

    assert diagnostics == [
        ("error", "$.jobs[0].delivery", "delivery.platform_target must be a non-empty string"),
        ("warning", "$.jobs[1].delivery.sound", "unknown delivery field: sound"),
        (
            "error",
            "$.jobs[2].last_result",
            "last_result.text must be a non-empty string of at most 2000 characters",
        ),
        ("error", "$.jobs[3].last_run_silent", "must be a boolean"),
        ("error", "$.jobs[4].watch", "watch must name exactly one of command or url"),
        (
            "error",
            "$.jobs[5].watch",
            "watch.url must be an absolute http or https URL of at most 2048 characters",
        ),
        ("error", "$.jobs[6].notifications[0]", "notification must be an object"),
        (
            "error",
            "$.jobs[7].permission_ceiling",
            "permission_ceiling.layers must be a non-empty list.",
        ),
        ("error", "$.jobs[8].unread_alert", "unread_alert.at must be a UTC timestamp"),
        ("error", "$.jobs[9].dropped_notifications", "must be a non-negative integer"),
    ]


def test_validate_cron_jobs_data_requires_the_versioned_document() -> None:
    assert [path for _, path, _ in _diagnostics([])] == ["$"]
    assert _diagnostics({"jobs": []})[0][1] == "$.format_version"
    assert _diagnostics({"format_version": 2}) == [("error", "$.jobs", "is required")]


def test_validate_cron_jobs_data_requires_a_name_and_warns_on_unknown_fields() -> None:
    diagnostics = _diagnostics(
        {
            "format_version": 2,
            "future": True,
            "jobs": [
                {
                    "id": "job-1",
                    "agent_id": "main",
                    "prompt": "do it",
                    "schedule_type": "cron",
                    "timezone": "Europe/Paris",
                }
            ],
        }
    )

    assert diagnostics == [
        ("warning", "$.future", "unknown cron jobs field: future"),
        ("warning", "$.jobs[0].timezone", "unknown cron job field: timezone"),
        ("error", "$.jobs[0].name", "is required"),
    ]

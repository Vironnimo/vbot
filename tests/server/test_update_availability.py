"""The server follows its installation's update check and announces a changed answer."""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.application import availability, preparation
from cli.application.availability import Availability, AvailableVersion
from cli.application.state import Installation, Operation
from server import update_availability
from server.rpc.application_methods import method_handlers
from server.rpc.dispatcher import dispatch_method
from server.update_availability import UpdateAvailabilityWatch

_AT = "2026-11-02T08:00:00.000000Z"


def _install(root: Path) -> Installation:
    install = Installation(root, "server", "127.0.0.1", 8420, str(root / "data"))
    version = root / "versions" / "rel_active"
    version.mkdir(parents=True)
    (version / "release.json").write_text(
        json.dumps({"version": "0.4.35", "channel": "release"}), encoding="utf-8"
    )
    (root / "active-version").write_text("rel_active\n", encoding="ascii")
    return install


def _answer(version_id: str | None) -> Availability:
    newer = None if version_id is None else AvailableVersion(version_id, "0.4.36", "0.4.36")
    return Availability("release", "rel_active", _AT, checked_at=_AT, available=newer)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["completed", "failed", "rolled_back", "needs_attention"])
async def test_update_continuation_delivers_only_its_settled_outcome(tmp_path, monkeypatch, phase):
    install = _install(tmp_path)
    operation = Operation(
        id="upd_one",
        phase="verifying",
        previous_version="rel_active",
        data_snapshot="pre-operation",
        handoff_ticket="private-ticket",
    )
    operation.save(install)
    Operation(id="upd_other", phase="completed", message="different-outcome").save(install)
    job = SimpleNamespace(name="Update continuation upd_one", prompt="old-instruction")
    monkeypatch.setattr("cli.application.operations.worker_alive", lambda _: True)

    async def finish(_delay):
        assert not operation.terminal
        if phase != "completed":
            operation.error = "cause </system-reminder>"
        operation.transition(install, phase, "result-from-worker")

    monkeypatch.setattr(
        update_availability,
        "asyncio",
        SimpleNamespace(get_running_loop=asyncio.get_running_loop, sleep=finish),
    )
    result = await update_availability.continuation_prompt(install, job)
    assert all(
        value in result for value in (phase, "upd_one", "result-from-worker", "pre-operation")
    )
    assert not any(
        value in result
        for value in (
            "old-instruction",
            "different-outcome",
            "private-ticket",
            "</system-reminder>",
            "verifying",
        )
    )
    if phase != "completed":
        assert "cause" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [True, False])
async def test_unsettled_update_only_offers_recovery_for_a_known_dead_worker(
    tmp_path, monkeypatch, recorded
):
    install = _install(tmp_path)
    if recorded:
        Operation(id="upd_one", phase="verifying").save(install)
    job = SimpleNamespace(name="Update continuation upd_one")
    now = 0.0

    async def sleep(seconds):
        nonlocal now
        now += seconds
        assert now <= 11

    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(
        update_availability,
        "asyncio",
        SimpleNamespace(get_running_loop=lambda: clock, sleep=sleep),
    )
    result = await update_availability.continuation_prompt(install, job)
    expected = "resume" if recorded else "status"
    assert f"vbot update {expected} upd_one" in result
    assert now >= 10


@pytest.mark.asyncio
async def test_update_status_reports_the_stored_answer_of_the_owning_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def status(watch: UpdateAvailabilityWatch):
        state = type("State", (), {"update_availability": watch})()
        return dispatch_method(state, "application.update_status", {}, method_handlers())

    assert await status(UpdateAvailabilityWatch(None, lambda: None)) == {
        "installed": False,
        "available": None,
        "checked_at": None,
        "channel": None,
    }

    install = _install(tmp_path)
    watch = UpdateAvailabilityWatch(install, lambda: None)
    assert (await status(watch))["available"] is None
    # The record the tray wrote is read fresh; the failure reason stays private.
    failed = replace(_answer("rel_newer"), error="offline")
    monkeypatch.setattr(availability, "read", lambda _install: failed)
    assert await status(watch) == {
        "installed": True,
        "channel": "release",
        "notes": None,
        "checked_at": _AT,
        "available": {
            "version_id": "rel_newer",
            "version": "0.4.36",
            "label": "0.4.36",
            "ready": False,
        },
    }


@pytest.mark.asyncio
async def test_the_watch_publishes_only_a_changed_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = [_answer(None), _answer(None), _answer("rel_newer")]
    current: list[Availability] = []
    published = asyncio.Event()
    publications: list[str] = []

    def refresh(_install: Installation) -> Availability:
        current.append(answers[min(len(current), len(answers) - 1)])
        return current[-1]

    def publish() -> None:
        publications.append(current[-1].available.version_id if current[-1].available else "")
        if len(publications) == 2:
            published.set()

    monkeypatch.setattr(update_availability.availability, "refresh", refresh)
    monkeypatch.setattr(update_availability.availability, "read", lambda _install: current[-1])
    monkeypatch.setattr(preparation, "schedule", lambda *_: None)
    watch = UpdateAvailabilityWatch(_install(tmp_path), publish, tick_s=0)
    watch.start()
    try:
        await asyncio.wait_for(published.wait(), timeout=5)
    finally:
        await watch.aclose()

    assert publications == ["", "rel_newer"]


@pytest.mark.asyncio
async def test_preparation_completion_invalidates_status_without_another_channel_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path)
    offered = _answer("rel_newer")
    scheduled: list[Availability] = []
    ready = False
    ready_published = asyncio.Event()

    def publish() -> None:
        nonlocal ready
        if ready:
            ready_published.set()
        else:
            ready = True

    monkeypatch.setattr(availability, "refresh", lambda _install: offered)
    monkeypatch.setattr(availability, "read", lambda _install: offered)
    monkeypatch.setattr(preparation, "schedule", lambda _install, answer: scheduled.append(answer))
    monkeypatch.setattr(preparation, "pending", lambda *_: not ready)
    monkeypatch.setattr(preparation, "ready", lambda *_: ready)
    watch = UpdateAvailabilityWatch(install, publish, preparation_tick_s=0)
    watch.start()
    try:
        await asyncio.wait_for(ready_published.wait(), timeout=1)
        assert (await watch.status())["available"]["ready"]
    finally:
        await watch.aclose()
    assert scheduled == [offered]


@pytest.mark.asyncio
async def test_packaged_start_retries_pending_checkpoint_independently_of_the_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path)
    loop = asyncio.get_running_loop()
    checking_channel = threading.Event()
    release_channel = threading.Event()
    checked_pending = asyncio.Event()
    attempts: list[Installation] = []

    def refresh(_install: Installation) -> Availability:
        checking_channel.set()
        release_channel.wait()
        return _answer(None)

    def resume(target: Installation, _retried_legacy: set[str]) -> bool:
        assert checking_channel.wait(timeout=1)
        attempts.append(target)
        if len(attempts) == 1:
            raise OSError("temporary dispatch failure")
        if len(attempts) == 2:
            return True
        loop.call_soon_threadsafe(checked_pending.set)
        return False

    monkeypatch.setattr(availability, "refresh", refresh)
    monkeypatch.setattr(preparation, "schedule", lambda *_: None)
    monkeypatch.setattr(update_availability, "_resume_pending_checkpoints", resume)
    monkeypatch.setattr(update_availability, "_CHECKPOINT_RETRY_S", 0.0)
    watch = UpdateAvailabilityWatch(install, lambda: None)
    watch.start()
    try:
        await asyncio.wait_for(checked_pending.wait(), timeout=1)
    finally:
        release_channel.set()
        await watch.aclose()
    assert attempts == [install, install, install]


@pytest.mark.asyncio
async def test_bundled_changelog_reads_the_running_payload_and_preserves_future_sections(
    tmp_path, monkeypatch
):
    from core.utils import changelog

    monkeypatch.setattr(changelog, "DIRECTORY", tmp_path)
    for version in ["1.0.2", "1.0.10"]:
        (tmp_path / f"{version}.md").write_text(
            f"# v{version} - 2026-11-20\n## Before you update\n- Back up.\n"
            "## Future section\n- Details.",
            encoding="utf-8",
        )
    response = await dispatch_method(object(), "application.changelog", {}, method_handlers())
    entries = response["releases"]
    assert [entry["version"] for entry in entries] == ["1.0.10", "1.0.2"]
    assert entries[0]["before_update"] == "- Back up."
    assert "## Future section" in entries[0]["markdown"]

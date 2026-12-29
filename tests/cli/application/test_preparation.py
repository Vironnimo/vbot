"""Published-channel preparation and its handoff to an explicit update."""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, timedelta
from pathlib import Path

import psutil  # type: ignore[import-untyped]
import pytest

from cli.application import availability, dependencies, operations, preparation, worker
from cli.application.state import (
    ApplicationError,
    Installation,
    Operation,
    exclusive,
    load_operation,
    read_json,
    write_json,
)
from core.utils import changelog
from core.utils.server_control import process_started


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Installation:
    record = Installation(
        tmp_path, "desktop-client", None, None, None, release_public_key="configured"
    )
    record.save()
    _write_release(record, "rel_active", "1.0.0")
    (tmp_path / "active-version").write_text("rel_active\n", encoding="ascii")
    monkeypatch.setattr("cli.application.retention._running_versions", lambda _install: set())
    return record


def _write_release(install: Installation, version_id: str, version: str) -> Path:
    root = install.version(version_id)
    root.mkdir(parents=True, exist_ok=True)
    write_json(root / "release.json", {"version": version, "channel": "release"})
    return root


def _publish(
    install: Installation,
    monkeypatch: pytest.MonkeyPatch,
    version_id: str | None,
    version: str = "1.0.1",
) -> availability.Availability:
    identity = {"version_id": version_id, "version": version} if version_id else None
    monkeypatch.setattr(availability, "_check_channel", lambda *_a, **_kw: (identity, []))
    return availability.check(install)


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    requests: list[str] = []

    def spawn(_install: Installation, args: list[str], _: str) -> tuple[int, float]:
        assert args[0] == "--prepare"
        requests.append(args[1])
        return os.getpid(), process_started(psutil.Process())

    monkeypatch.setattr(preparation, "spawn_update_process", spawn)
    return requests


def _archive(install: Installation, download_id: str) -> Path:
    archive = install.root / "downloads" / download_id / "package.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"test archive")
    return archive


def test_click_during_preparation_joins_the_same_signed_candidate(
    install: Installation, spawned: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    checked = _publish(install, monkeypatch, "rel_candidate")
    clicks: list[str] = []
    downloads: list[str] = []
    verified: list[Path] = []

    def download(current: Installation, download_id: str, *, reviewed_version_id: str) -> Path:
        downloads.append(reviewed_version_id)
        assert preparation.pending(current, "rel_candidate")
        # Another observer attempts to prepare the same offer. An operator can
        # accept that offer while its existing worker is still downloading.
        preparation.schedule(current, checked)
        click = operations.request_update(current, host=True, reviewed_version_id="rel_candidate")
        assert click == operations.request_update(
            current, host=True, reviewed_version_id="rel_candidate"
        )
        clicks.append(click.id)
        assert click.phase == "queued"
        return _archive(current, download_id)

    def stage(current: Installation, path: Path, **_kwargs) -> str:
        if path.is_file():
            _write_release(current, "rel_candidate", "1.0.1")
        else:
            verified.append(path)
        return "rel_candidate"

    def spawn_click(current: Installation, operation) -> None:
        operation.worker_pid = os.getpid()
        operation.worker_created = process_started(psutil.Process())
        operation.save(current)

    monkeypatch.setattr(preparation, "download_release", download)
    monkeypatch.setattr(operations, "spawn_worker", spawn_click)
    monkeypatch.setattr(preparation, "stage_package", stage)

    def prepare_dependencies(current: Installation, _version: str) -> None:
        # A normal server lifecycle command can still take this lock while
        # the automatic worker resolves an Extension dependency recipe.
        with exclusive(current.root):
            pass

    monkeypatch.setattr(dependencies, "prepare_for_version", prepare_dependencies)
    monkeypatch.setattr(worker, "download_release", lambda *_a, **_kw: pytest.fail("redownload"))
    monkeypatch.setattr(worker, "validate_release", lambda *_a, **_kw: None)
    preparation.schedule(install, checked)
    preparation.run(install, spawned[0])

    assert len(spawned) == 1
    assert preparation.ready(install, "rel_candidate")
    assert not preparation.pending(install, "rel_candidate")
    assert install.version().name == "rel_active"
    assert list((install.root / "downloads").iterdir()) == []
    assert load_operation(install, clicks[0]).phase == "queued"

    monkeypatch.setattr(dependencies, "prepare_for_version", lambda *_a: None)
    # Previous versions wrote a disposable receipt alongside the manifest binding.
    path = install.root / "update-preparation.json"
    record = read_json(path)
    record["receipt_sha256"] = "a" * 64
    write_json(path, record)
    worker.run(install, clicks[0])

    assert downloads == ["rel_candidate"]
    assert verified == [install.version("rel_candidate")]
    assert load_operation(install, clicks[0]).phase == "completed"
    assert install.version().name == "rel_candidate"


@pytest.mark.parametrize("interruption", ["none", "worker-lost", "cleanup-busy"])
def test_newer_offer_retires_the_previous_candidate_and_empty_offer_settles(
    install: Installation,
    spawned: list[str],
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    releases = {"rel_first": "1.0.1", "rel_second": "1.0.2"}

    def download(current: Installation, download_id: str, *, reviewed_version_id: str) -> Path:
        path = _archive(current, download_id)
        path.write_text(reviewed_version_id, encoding="utf-8")
        return path

    def stage(current: Installation, path: Path, **_kwargs) -> str:
        candidate = path.read_text(encoding="utf-8")
        _write_release(current, candidate, releases[candidate])
        return candidate

    monkeypatch.setattr(preparation, "download_release", download)
    monkeypatch.setattr(preparation, "stage_package", stage)
    for candidate, version in releases.items():
        checked = _publish(install, monkeypatch, candidate, version)
        preparation.schedule(install, checked)
        preparation.run(install, spawned[-1])
        assert preparation.ready(install, candidate)
        assert ([], candidate) == availability.review(install, offered=candidate)

    assert not install.version("rel_first").exists()
    with pytest.raises(ApplicationError):
        availability.review(install, offered="rel_first")
    checked = _publish(install, monkeypatch, None)
    start = datetime.fromisoformat(checked.attempted_at)
    monkeypatch.setattr(preparation, "timestamp", lambda: checked.attempted_at)
    monkeypatch.setattr(preparation, "_utc_now", lambda: start)
    preparation.schedule(install, checked)
    if interruption == "none":
        preparation.run(install, spawned[-1])
    else:
        with monkeypatch.context() as fault:
            if interruption == "worker-lost":
                fault.setattr(preparation, "worker_identity_alive", lambda *_a: False)
            else:
                with exclusive(install.root, "retention"):
                    preparation.run(install, spawned[-1])
                assert (install.root / "staging" / "retired-versions-rel_second").is_dir()
            preparation.schedule(install, checked)
            assert len(spawned) == 3
            monkeypatch.setattr(preparation, "_utc_now", lambda: start + timedelta(hours=1))
            preparation.schedule(install, checked)
            assert len(spawned) == 4
        preparation.run(install, spawned[-1])
    dispatches = len(spawned)
    monkeypatch.setattr(preparation, "_utc_now", lambda: start + timedelta(hours=2))
    preparation.schedule(install, checked)
    assert len(spawned) == dispatches
    assert not install.version("rel_second").exists()
    assert list((install.root / "staging").glob("retired-*")) == []


@pytest.mark.parametrize("offer", ["rel_candidate", None])
def test_scheduling_failure_is_logged_once_until_a_healthy_observation(
    offer: str | None,
    install: Installation,
    spawned: list[str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    checked = _publish(install, monkeypatch, offer)
    caplog.set_level("INFO", logger="vbot.application.preparation")

    def unreadable(_root):
        raise OSError("test installation unreadable")

    with monkeypatch.context() as fault:
        fault.setattr(preparation, "load_installation", unreadable)
        preparation.schedule(install, checked)
        preparation.schedule(install, checked)
    preparation.schedule(install, checked)
    assert len(spawned) == int(offer is not None)
    with monkeypatch.context() as fault:
        fault.setattr(preparation, "load_installation", unreadable)
        preparation.schedule(install, checked)
    records = [line for line in caplog.records if line.name == "vbot.application.preparation"]
    assert [line.levelname for line in records] == ["WARNING", "INFO", "WARNING"]
    assert "test installation unreadable" in records[0].message
    assert "recovered" in records[1].message


def test_failed_preparation_is_retried_on_a_later_observation(
    install: Installation, spawned: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    checked = _publish(install, monkeypatch, "rel_candidate")
    start = datetime.fromisoformat(checked.attempted_at)
    monkeypatch.setattr(preparation, "timestamp", lambda: checked.attempted_at)
    monkeypatch.setattr(preparation, "_utc_now", lambda: start)

    def offline(*_a, **_kw):
        raise ApplicationError("test distribution is offline")

    monkeypatch.setattr(preparation, "download_release", offline)
    preparation.schedule(install, checked)
    preparation.run(install, spawned[0])
    assert not preparation.ready(install, "rel_candidate")
    assert not preparation.pending(install, "rel_candidate")
    assert operations.status(install) is None

    preparation.schedule(install, checked)
    assert len(spawned) == 1
    monkeypatch.setattr(preparation, "_utc_now", lambda: start + timedelta(hours=1))
    preparation.schedule(install, checked)
    assert len(spawned) == 2
    assert preparation.pending(install, "rel_candidate")


@pytest.mark.parametrize("failure_record_writable", [True, False])
def test_prepared_manifest_must_match_the_manifest_verified_during_download(
    install: Installation,
    spawned: list[str],
    monkeypatch: pytest.MonkeyPatch,
    failure_record_writable: bool,
) -> None:
    checked = _publish(install, monkeypatch, "rel_candidate")
    monkeypatch.setattr(
        preparation,
        "download_release",
        lambda current, download_id, **_kw: _archive(current, download_id),
    )

    def stage(current: Installation, _archive_path: Path, **_kwargs) -> str:
        return _write_release(current, "rel_candidate", "1.0.1").name

    monkeypatch.setattr(preparation, "stage_package", stage)
    preparation.schedule(install, checked)
    preparation.run(install, spawned[0])
    assert preparation.ready(install, "rel_candidate")

    write_json(install.version("rel_candidate") / "release.json", {"tampered": True})
    monkeypatch.setattr(preparation, "stage_package", lambda *_a: pytest.fail("tampered manifest"))
    if not failure_record_writable:

        def write_failed(*_args):
            raise OSError("preparation record is read-only")

        monkeypatch.setattr(preparation._Preparation, "save", write_failed)
    operation = Operation(
        "upd_candidate", previous_version="rel_active", reviewed_version_id="rel_candidate"
    )
    operation.save(install)
    worker.run(install, operation.id)

    failed = load_operation(install, operation.id)
    assert failed.phase == "failed" and "manifest changed" in (failed.error or "")
    assert not preparation.ready(install, "rel_candidate")
    assert install.version().name == "rel_active"
    assert not install.version("rel_candidate").exists()

    def download(current: Installation, download_id: str, **_kwargs) -> Path:
        assert not current.version("rel_candidate").exists()
        return _archive(current, download_id)

    monkeypatch.setattr(worker, "download_release", download)
    monkeypatch.setattr(worker, "stage_package", stage)
    monkeypatch.setattr(worker, "validate_release", lambda *_a, **_kw: None)
    retry = Operation(
        "upd_retry", previous_version="rel_active", reviewed_version_id="rel_candidate"
    )
    retry.save(install)
    worker.run(install, retry.id)
    assert load_operation(install, retry.id).phase == "completed"
    assert install.version().name == "rel_candidate"


@pytest.mark.parametrize("bundled", [True, False])
def test_review_waits_for_verified_notices_when_the_advertised_asset_failed(
    install: Installation, spawned: list[str], monkeypatch: pytest.MonkeyPatch, bundled: bool
) -> None:
    identity = {
        "version_id": "rel_candidate",
        "version": "1.0.1",
        "assets": {changelog.ASSET: "a" * 64},
    }
    monkeypatch.setattr(availability, "_check_channel", lambda *_a, **_kw: (identity, None))
    checked = availability.check(install)
    assert checked.notes is None and checked.notes_expected
    with pytest.raises(ApplicationError, match="vbot update --no-restart"):
        availability.review(install, offered="rel_candidate")
    recovered = [
        changelog.Release(
            version="1.0.1", date="2026-11-20", before_update="Save your work.", markdown=""
        )
    ]
    with monkeypatch.context() as restored:
        restored.setattr(availability, "_check_channel", lambda *_a, **_kw: (identity, recovered))
        assert availability.review(install) == (recovered, "rel_candidate")
    availability.check(install)
    with monkeypatch.context() as changed:
        changed.setattr(
            availability,
            "_check_channel",
            lambda *_a, **_kw: ({**identity, "version_id": "rel_other"}, recovered),
        )
        with pytest.raises(ApplicationError, match="offered update changed"):
            availability.review(install, offered="rel_candidate")
    availability.check(install)
    assert availability.review(install, activation=False) == ([], "rel_candidate")
    monkeypatch.setattr(
        preparation,
        "download_release",
        lambda current, download_id, **_kw: _archive(current, download_id),
    )
    warning = "Save your open work before updating."

    def stage(current: Installation, _archive_path: Path, **_kwargs) -> str:
        candidate = _write_release(current, "rel_candidate", "1.0.1")
        if not bundled:
            return candidate.name
        notes = f"# v1.0.1 - 2026-11-20\n\n## Before you update\n\n{warning}\n".encode()
        member = "app/changelog/1.0.1.md"
        (candidate / member).parent.mkdir(parents=True)
        (candidate / member).write_bytes(notes)
        write_json(
            candidate / "release.json",
            {
                "version": "1.0.1",
                "channel": "release",
                "files": {member: hashlib.sha256(notes).hexdigest()},
            },
        )
        return candidate.name

    monkeypatch.setattr(preparation, "stage_package", stage)
    preparation.schedule(install, checked)
    preparation.run(install, spawned[0])

    if not bundled:
        assert not preparation.ready(install, "rel_candidate")
        with pytest.raises(ApplicationError, match="notices could not be verified"):
            availability.review(install, offered="rel_candidate")
        return

    root = install.version("rel_candidate")
    read_json = availability.read_json

    def read_review_record(path: Path, **kwargs):
        assert path != root / "release.json"
        return read_json(path, **kwargs)

    monkeypatch.setattr(availability, "read_json", read_review_record)
    notes, offered = availability.review(install, offered="rel_candidate")
    assert offered == "rel_candidate" and warning in changelog.pre_update_text(notes)

    active_manifest = install.version() / "release.json"
    active_record = active_manifest.read_bytes()
    active_manifest.write_bytes(b"{")
    with pytest.raises(ApplicationError) as active_error:
        availability.review(install, offered=offered)
    assert not isinstance(active_error.value, preparation.PreparedCandidateError)
    assert preparation.ready(install, offered)
    active_manifest.write_bytes(active_record)

    save = preparation._Preparation.save

    def save_failed_preparation(record: preparation._Preparation, current: Installation) -> None:
        if record.phase == "failed":
            # Scheduling cannot replace the attempt while review invalidates it.
            with pytest.raises(ApplicationError), exclusive(current.root, "dispatch"):
                pytest.fail("dispatch lock is available during invalidation")
        save(record, current)

    monkeypatch.setattr(preparation._Preparation, "save", save_failed_preparation)
    path = root / "app/changelog/1.0.1.md"
    path.write_text("changed", encoding="utf-8")
    with pytest.raises(preparation.PreparedCandidateError):
        availability.review(install, offered=offered)
    assert not preparation.ready(install, offered)
    assert not install.version(offered).exists()


def test_invalidation_leaves_dispatch_available_while_waiting_and_keeps_a_new_attempt(
    install: Installation, spawned: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    checked = _publish(install, monkeypatch, "rel_candidate")
    monkeypatch.setattr(
        preparation,
        "download_release",
        lambda current, download_id, **_kw: _archive(current, download_id),
    )
    monkeypatch.setattr(
        preparation,
        "stage_package",
        lambda current, _archive_path, **_kw: (
            _write_release(current, "rel_candidate", "1.0.1").name
        ),
    )
    preparation.schedule(install, checked)
    preparation.run(install, spawned[0])
    assert preparation.ready(install, "rel_candidate")
    error = preparation.PreparedCandidateError(
        "rel_candidate", spawned[0], "test candidate failure"
    )
    newer = _publish(install, monkeypatch, "rel_new", "1.0.2")

    def exclusive_with_concurrent_dispatch(root: Path, name: str = "operation", **kwargs):
        if name in {"preparation", "operation"}:
            # A worker settling a checkpoint needs dispatch before it can
            # release either of these locks.
            with exclusive(root, "dispatch"):
                pass
        if name == "operation":
            # The scheduler can publish an attempt while holding dispatch
            # even if preparation is busy.
            preparation.schedule(install, newer)
        return exclusive(root, name, **kwargs)

    monkeypatch.setattr(preparation, "exclusive", exclusive_with_concurrent_dispatch)
    preparation.invalidate(install, error)

    assert len(spawned) == 2
    assert preparation.pending(install, "rel_new")
    assert install.version("rel_candidate").exists()

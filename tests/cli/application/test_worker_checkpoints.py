"""Deferred checkpoints guard cutover and remain owned after losing a worker."""

from __future__ import annotations

import json
import logging
import sys
from contextlib import ExitStack, contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.application import operations, state, update_checkpoints, worker
from cli.application.state import Installation, Operation, exclusive, load_operation, write_json
from core.database import (
    DatabaseCorruptError,
    DatabaseUnavailableError,
    begin_maintenance,
    update_rollback,
)
from core.database import _update_finalization as finalization
from core.database._snapshot_retention import retained_snapshot_id
from core.database._update_checkpoint import raw_update_checkpoint_path
from core.database._update_checkpoint_health import record_checkpoint_verification_failure
from core.database.snapshots import read_manifest, snapshot_root
from core.utils import atomic
from core.utils.server_control import offline_data_change
from tests.cli.application.test_worker import (
    _candidate_writes,
    _install,
    _ok,
    _patch_server_update,
    _server_data,
)
from tests.core.database.database_test_support import notes_spec, stored_bodies


@pytest.fixture
def forward_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Installation, Path, Operation]:
    install = _install(tmp_path)
    for version_id in ("rel_old", "rel_new"):
        (install.version(version_id) / "release.json").write_text(
            json.dumps({"deferred_update_checkpoint_protocol": 1}), encoding="utf-8"
        )
    data_dir = _server_data(install)
    _patch_server_update(monkeypatch, install)
    monkeypatch.setattr(
        worker.processes,
        "server_state",
        lambda _install, *, version_id=None, verification=False: (
            "running" if version_id in {None, "rel_old"} and not verification else "absent"
        ),
    )
    monkeypatch.setattr(worker, "validate_release", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(update_checkpoints, "_running_source", lambda *_args: True)
    operation = Operation(
        id="upd_deferred",
        previous_version="rel_old",
        package="release.zip",
        local_package=True,
    )
    operation.save(install)
    return install, data_dir, operation


@pytest.mark.parametrize(
    ("outcome", "snapshot_state"),
    [
        ("completed", "verified"),
        ("completed", "verification_failed"),
        ("needs_attention", "verified"),
        ("needs_attention", "pending_verification"),
    ],
)
def test_candidate_starts_after_durable_capture_and_reports_outcome_before_finalization(
    forward_update, monkeypatch: pytest.MonkeyPatch, outcome: str, snapshot_state: str
) -> None:
    install, data_dir, operation = forward_update
    guarded = False
    starts = []
    capture = update_rollback.capture_update_checkpoint
    finish = update_checkpoints.finish

    @contextmanager
    def offline(path):
        nonlocal guarded
        with offline_data_change(path):
            guarded = True
            try:
                yield
            finally:
                guarded = False

    def capture_while_offline(*args, **kwargs):
        assert guarded
        result = capture(*args, **kwargs)
        assert result is not None and result.raw
        return result

    def start(_install, *, version_id=None, verification=False, breakaway=True):
        record = load_operation(install, operation.id)
        assert record.data_snapshot is not None
        assert not guarded
        assert update_checkpoints.snapshot_state(install, record) == "pending_verification"
        starts.append((version_id, verification))
        if not verification and outcome == "needs_attention":
            if snapshot_state == "pending_verification":
                begin_maintenance(data_dir, "restore")
            return SimpleNamespace(ok=False, message="test normal startup failed")
        return _ok()

    def finalize_after_completion(current, record):
        assert load_operation(install, record.id).phase == outcome
        assert install.version().name == "rel_new"
        with exclusive(install.root, "operation"):
            pass
        if snapshot_state == "verification_failed":
            assert record.data_snapshot is not None
            refusal = DatabaseUnavailableError("test finalization failure")
            record_checkpoint_verification_failure(data_dir, record.data_snapshot, refusal)
            raise refusal
        finish(current, record)

    monkeypatch.setattr(worker, "offline_data_change", offline)
    monkeypatch.setattr(update_rollback, "capture_update_checkpoint", capture_while_offline)
    monkeypatch.setattr(worker.processes, "start", start)
    monkeypatch.setattr(update_checkpoints, "finish", finalize_after_completion)
    worker.run(install, operation.id)

    final = load_operation(install, operation.id)
    assert final.phase == outcome
    assert starts == [("rel_new", True), (None, False)]
    assert final.data_snapshot is not None
    assert update_checkpoints.snapshot_state(install, final) == snapshot_state
    assert (update_rollback.has_raw_update_checkpoint(data_dir, final.id, final.data_snapshot)) is (
        snapshot_state != "verified"
    )
    assert (read_manifest(data_dir, snapshot_root(data_dir) / final.data_snapshot) is not None) is (
        snapshot_state == "verified"
    )


@pytest.mark.parametrize("concurrent_edit", [False, True])
def test_failed_candidate_verifies_the_capture_then_checks_for_any_later_writer(
    forward_update, monkeypatch: pytest.MonkeyPatch, concurrent_edit: bool
) -> None:
    install, data_dir, operation = forward_update
    starts = []
    finalize = finalization.finalize_update_snapshot
    finalized_ids = []

    def start(_install, *, version_id=None, verification=False, breakaway=True):
        starts.append((version_id, verification))
        if version_id == "rel_new":
            _candidate_writes(data_dir)
            return SimpleNamespace(ok=False, message="test candidate failed")
        return _ok()

    def finalize_checkpoint(path, snapshot_id, *, specs=(), expected_raw_hashes=None):
        checkpoint = load_operation(install, operation.id)
        assert snapshot_id == checkpoint.data_snapshot
        assert expected_raw_hashes
        manifest = finalize(path, snapshot_id, specs=specs, expected_raw_hashes=expected_raw_hashes)
        finalized_ids.append(manifest.snapshot_id)
        if concurrent_edit:
            (data_dir / "settings.json").write_text('{"format_version": 1}\n', encoding="utf-8")
        return manifest

    monkeypatch.setattr(worker.processes, "start", start)
    monkeypatch.setattr(finalization, "finalize_update_snapshot", finalize_checkpoint)
    worker.run(install, operation.id)

    recorded = load_operation(install, operation.id)
    assert finalized_ids == [recorded.data_snapshot]
    assert install.version().name == "rel_old"
    notes = stored_bodies(notes_spec(data_dir))
    if concurrent_edit:
        assert recorded.phase == "needs_attention"
        assert starts == [("rel_new", True)]
        assert notes == ["before the update", "written by the candidate"]
    else:
        assert recorded.phase == "rolled_back"
        assert starts == [("rel_new", True), ("rel_old", True), ("rel_old", False)]
        assert notes == ["before the update"]


@pytest.mark.parametrize("damaged_record", ["verification.json", "checkpoint.json"])
def test_recovery_keeps_capture_identity_and_dispatches_with_its_source_version(
    forward_update, monkeypatch: pytest.MonkeyPatch, damaged_record: str
) -> None:
    install, data_dir, operation = forward_update
    with offline_data_change(data_dir):
        snapshot = update_rollback.capture_update_checkpoint(data_dir, operation_id=operation.id)
    assert snapshot is not None and snapshot.raw
    launched = []

    def spawn(_install, arguments, _log_name, *, version_id):
        launched.append((arguments, version_id))
        return 23456, 1.0

    monkeypatch.setattr(update_checkpoints, "spawn_update_process", spawn)
    monkeypatch.setattr(
        update_checkpoints, "worker_identity_alive", lambda pid, _started, **_kwargs: pid == 23456
    )
    retried_legacy: set[str] = set()
    # The capture was published before the operation's phase and its pointer.
    assert update_checkpoints.resume_pending_checkpoints(install, retried_legacy)
    assert launched == []
    operation.phase = "activating"
    operation.candidate_version = "rel_new"
    operation.server_was_running = True
    operation.save(install)
    record_checkpoint_verification_failure(
        data_dir, snapshot.snapshot_id, DatabaseCorruptError("bad hash")
    )
    assert not update_checkpoints.resume_pending_checkpoints(install, retried_legacy)
    assert launched == []
    record_checkpoint_verification_failure(
        data_dir, snapshot.snapshot_id, DatabaseUnavailableError("offline")
    )
    with offline_data_change(data_dir):
        other = update_rollback.capture_update_checkpoint(data_dir, operation_id="upd_other")
    assert other is not None and other.raw
    failure_path = raw_update_checkpoint_path(data_dir, other.snapshot_id) / damaged_record
    failure_path.write_text("{", encoding="utf-8")
    assert update_checkpoints.resume_pending_checkpoints(install, retried_legacy)
    assert update_checkpoints.resume_pending_checkpoints(install, retried_legacy)
    assert launched == [(["--finalize-checkpoint", operation.id], "rel_old")]
    assert not retried_legacy

    # An older retained source uses the same code for a missing database and
    # an unavailable disk. Give it one real retry on each normal startup.
    failure_path = raw_update_checkpoint_path(data_dir, snapshot.snapshot_id) / "verification.json"
    failure = json.loads(failure_path.read_text(encoding="utf-8"))
    del failure["retry"]
    failure_path.write_text(json.dumps(failure), encoding="utf-8")
    assert update_checkpoints.resume_pending_checkpoints(install, retried_legacy)
    assert not retried_legacy  # An already running worker did not use the retry.
    monkeypatch.setattr(
        update_checkpoints, "worker_identity_alive", lambda *_args, **_kwargs: False
    )
    assert update_checkpoints.resume_pending_checkpoints(install, retried_legacy)
    assert not update_checkpoints.resume_pending_checkpoints(install, retried_legacy)
    assert len(launched) == 2
    assert update_checkpoints.resume_pending_checkpoints(install, set())
    assert len(launched) == 3
    assert worker.recover_interrupted(install, operation)
    recorded = load_operation(install, operation.id)
    assert recorded.phase == "rolled_back"
    assert recorded.data_snapshot == snapshot.snapshot_id


@pytest.mark.skipif(sys.platform != "win32", reason="Windows can refuse a read during replace")
def test_startup_outlasts_a_windows_replace_before_classifying_checkpoint_damage(
    forward_update, monkeypatch: pytest.MonkeyPatch
) -> None:
    install, data_dir, operation = forward_update
    with offline_data_change(data_dir):
        snapshot = update_rollback.capture_update_checkpoint(data_dir, operation_id=operation.id)
    assert snapshot is not None and snapshot.raw
    operation.phase = "completed"
    operation.data_snapshot = snapshot.snapshot_id
    operation.save(install)
    record_checkpoint_verification_failure(
        data_dir, snapshot.snapshot_id, DatabaseCorruptError("bad hash")
    )
    failure_path = raw_update_checkpoint_path(data_dir, snapshot.snapshot_id) / "verification.json"
    open_file = Path.open
    retries: list[float] = []

    def read(path, *args, **kwargs):
        if path == failure_path and not retries:
            raise PermissionError("temporary sharing violation")
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(atomic, "_sleep", retries.append)
    monkeypatch.setattr(Path, "open", read)
    monkeypatch.setattr(
        update_checkpoints, "spawn_update_process", lambda *_args, **_kwargs: pytest.fail()
    )
    assert not update_checkpoints.resume_pending_checkpoints(install, set())
    assert len(retries) == 1


def test_snapshot_status_rejects_an_oversized_replacement_of_the_verification_record(
    forward_update, monkeypatch: pytest.MonkeyPatch
) -> None:
    install, data_dir, operation = forward_update
    with offline_data_change(data_dir):
        snapshot = update_rollback.capture_update_checkpoint(data_dir, operation_id=operation.id)
    assert snapshot is not None and snapshot.raw
    operation.data_snapshot = snapshot.snapshot_id
    record_checkpoint_verification_failure(
        data_dir, snapshot.snapshot_id, DatabaseCorruptError("bad hash")
    )
    failure_path = raw_update_checkpoint_path(data_dir, snapshot.snapshot_id) / "verification.json"
    oversized_status = failure_path.read_bytes().ljust(1025, b" ")
    open_file = Path.open

    def read(path, *args, **kwargs):
        if path == failure_path:
            return BytesIO(oversized_status)
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", read)
    assert update_checkpoints.snapshot_state(install, operation) == "unavailable"


@pytest.mark.parametrize("already_published", [False, True])
def test_version_switch_waits_for_source_process_and_releases_obsolete_claim(
    forward_update,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    already_published: bool,
) -> None:
    install, data_dir, operation = forward_update
    with offline_data_change(data_dir):
        snapshot = update_rollback.capture_update_checkpoint(data_dir, operation_id=operation.id)
    assert snapshot is not None and snapshot.raw
    operation.phase = "rolled_back"
    operation.data_snapshot = snapshot.snapshot_id
    operation.save(install)
    following = Operation(
        id="upd_next",
        previous_version="rel_old",
        package="release.zip",
        local_package=True,
    )
    following.save(install)
    detached_pid = 23456
    steps = []
    with ExitStack() as finalizer:

        def spawn(_install, arguments, _log_name, *, version_id):
            assert arguments == ["--finalize-checkpoint", operation.id]
            assert version_id == "rel_old"
            steps.append("launched")
            return detached_pid, 1.0

        def advance(_delay):
            match steps[-1]:
                case "launched":
                    update_checkpoints.finish(install, operation)
                    finalizer.enter_context(
                        exclusive(install.root, update_checkpoints.FINALIZATION_LOCK)
                    )
                    steps.append("published")
                case "published":
                    finalizer.close()
                    steps.append("lease released")
                case "lease released":
                    steps.append("worker exited")
                case _:
                    pytest.fail("the source worker already exited")

        def start(_install, *, verification=False, **_kwargs):
            assert steps[-1] == "worker exited"
            assert retained_snapshot_id(data_dir, operation.id) is None
            return (
                _ok() if verification else SimpleNamespace(ok=False, message="normal start failed")
            )

        monkeypatch.setattr(update_checkpoints, "spawn_update_process", spawn)
        monkeypatch.setattr(
            update_checkpoints,
            "worker_identity_alive",
            lambda pid, _started, **_kwargs: pid == detached_pid and steps[-1] != "worker exited",
        )
        monkeypatch.setattr(update_checkpoints, "_sleep", advance)
        monkeypatch.setattr(worker.processes, "start", start)
        if already_published:
            assert update_checkpoints.resume_pending_checkpoints(install, set())
            advance(0)
        worker.run(install, following.id)

    assert steps == ["launched", "published", "lease released", "worker exited"]
    assert load_operation(install, following.id).phase == "needs_attention"
    assert not [
        record
        for record in caplog.records
        if record.name == "vbot.application.update" and record.levelno == logging.WARNING
    ]


def test_version_switch_waits_for_finalization_without_a_worker_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path)
    now = 0.0
    with ExitStack() as finalizer:
        finalizer.enter_context(exclusive(install.root, update_checkpoints.FINALIZATION_LOCK))

        def advance(_delay: float) -> None:
            nonlocal now
            now += 6.0
            if now == 12.0:
                finalizer.close()

        clock = SimpleNamespace(monotonic=lambda: now, sleep=advance)
        monkeypatch.setattr(state, "time", clock)
        monkeypatch.setattr(update_checkpoints, "time", clock)
        with exclusive(install.root):
            update_checkpoints.settle_before_switch(install)

    assert now == 12.0


@pytest.mark.parametrize("entry", ["already_published", "switch", "startup"])
def test_historical_worker_pids_do_not_block_checkpoint_settlement(
    forward_update, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    install, data_dir, operation = forward_update
    with offline_data_change(data_dir):
        snapshot = update_rollback.capture_update_checkpoint(data_dir, operation_id=operation.id)
    assert snapshot is not None and snapshot.raw
    operation.phase = "completed"
    operation.data_snapshot = snapshot.snapshot_id
    operation.worker_pid = 516
    operation.worker_created = 1.0
    operation.save(install)
    write_json(
        install.root / "checkpoint-finalization.json",
        {"operation": "upd_older", "pid": 517, "started": 2.0},
    )
    if entry == "already_published":
        finalization.finalize_update_snapshot(data_dir, snapshot.snapshot_id)

    def protected_process(pid):
        if pid in {516, 517}:
            raise operations.psutil.AccessDenied(pid)
        assert pid == 518
        raise operations.psutil.NoSuchProcess(pid)

    launches = []
    waits: list[float] = []

    def spawn(_install, arguments, _log_name, *, version_id):
        launches.append((arguments, version_id))
        finalization.finalize_update_snapshot(data_dir, snapshot.snapshot_id)
        return 518, 3.0

    def wait(delay: float) -> None:
        assert launches and not waits
        waits.append(delay)

    monkeypatch.setattr(operations.psutil, "Process", protected_process)
    monkeypatch.setattr(update_checkpoints, "spawn_update_process", spawn)
    monkeypatch.setattr(update_checkpoints, "_sleep", wait)
    if entry == "startup":
        assert update_checkpoints.resume_pending_checkpoints(install, set())
    else:
        update_checkpoints.settle_before_switch(install)
    assert launches == (
        []
        if entry == "already_published"
        else [(["--finalize-checkpoint", operation.id], "rel_old")]
    )
    assert not update_rollback.has_raw_update_checkpoint(
        data_dir, operation.id, snapshot.snapshot_id
    )


@pytest.mark.parametrize("candidate_running", [True, False])
def test_recovery_after_switch_does_not_finalize_with_the_candidates_owner_facts(
    forward_update, monkeypatch: pytest.MonkeyPatch, candidate_running: bool
) -> None:
    install, data_dir, operation = forward_update
    operation.phase = "verifying"
    operation.candidate_version = "rel_new"
    operation.server_was_running = True
    with offline_data_change(data_dir):
        snapshot = update_rollback.capture_update_checkpoint(data_dir, operation_id=operation.id)
    assert snapshot is not None and snapshot.raw
    operation.data_snapshot = snapshot.snapshot_id
    operation.save(install)
    install.activate("rel_new")

    dispatched = []

    def spawn(_install, arguments, _log_name, *, version_id):
        dispatched.append((arguments, version_id))
        return 23456, 1.0

    monkeypatch.setattr(update_checkpoints, "_running_source", lambda *_args: False)
    monkeypatch.setattr(
        update_checkpoints, "finish", lambda *_args: pytest.fail("candidate facts must not run")
    )
    monkeypatch.setattr(update_checkpoints, "spawn_update_process", spawn)
    monkeypatch.setattr(
        worker.processes,
        "server_state",
        lambda *_args, **_kwargs: "running" if candidate_running else "absent",
    )
    worker.run(install, operation.id)
    assert load_operation(install, operation.id).phase == (
        "completed" if candidate_running else "needs_attention"
    )
    assert dispatched == [(["--finalize-checkpoint", operation.id], "rel_old")]
    assert update_rollback.has_raw_update_checkpoint(data_dir, operation.id, snapshot.snapshot_id)


def test_unchanged_failed_candidate_settles_its_raw_capture_before_next_update(
    forward_update, monkeypatch: pytest.MonkeyPatch
) -> None:
    install, data_dir, operation = forward_update

    def start(_install, *, version_id=None, **_kwargs):
        if version_id == "rel_new":
            return SimpleNamespace(ok=False, message="test candidate failed")
        return _ok()

    monkeypatch.setattr(worker.processes, "start", start)
    worker.run(install, operation.id)
    outcome = load_operation(install, operation.id)
    assert outcome.phase == "rolled_back"
    assert outcome.data_snapshot is not None
    assert not update_rollback.has_raw_update_checkpoint(
        data_dir, outcome.id, outcome.data_snapshot
    )
    following = Operation(
        id="upd_next",
        previous_version="rel_old",
        package="release.zip",
        local_package=True,
    )
    following.save(install)
    monkeypatch.setattr(worker.processes, "start", lambda *_args, **_kwargs: _ok())
    worker.run(install, following.id)
    assert load_operation(install, following.id).phase == "completed"
    assert install.version().name == "rel_new"

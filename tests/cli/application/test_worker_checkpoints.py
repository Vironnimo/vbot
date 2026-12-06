"""Deferred checkpoints guard cutover and remain owned after losing a worker."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.application import update_checkpoints, worker
from cli.application.state import Installation, Operation, exclusive, load_operation
from core.database import DatabaseCorruptError, DatabaseUnavailableError, update_rollback
from core.database import _update_finalization as finalization
from core.database._update_checkpoint import raw_update_checkpoint_path
from core.database._update_checkpoint_health import record_checkpoint_verification_failure
from core.database.snapshots import read_manifest, snapshot_root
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


@pytest.mark.parametrize("finalization_fails", [False, True])
def test_candidate_starts_after_durable_capture_and_completes_before_finalization(
    forward_update, monkeypatch: pytest.MonkeyPatch, finalization_fails: bool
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
        return _ok()

    def finalize_after_completion(current, record):
        assert load_operation(install, record.id).phase == "completed"
        assert install.version().name == "rel_new"
        with exclusive(install.root, "operation"):
            pass
        if finalization_fails:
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
    assert final.phase == "completed"
    assert starts == [("rel_new", True), (None, False)]
    assert final.data_snapshot is not None
    expected = "verification_failed" if finalization_fails else "verified"
    assert update_checkpoints.snapshot_state(install, final) == expected
    assert (
        update_rollback.has_raw_update_checkpoint(data_dir, final.id, final.data_snapshot)
        is finalization_fails
    )
    assert (
        read_manifest(data_dir, snapshot_root(data_dir) / final.data_snapshot) is not None
    ) is not finalization_fails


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


def test_recovery_keeps_capture_identity_and_dispatches_with_its_source_version(
    forward_update, monkeypatch: pytest.MonkeyPatch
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
        update_checkpoints, "worker_identity_alive", lambda pid, _started: pid == 23456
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
    monkeypatch.setattr(update_checkpoints, "worker_identity_alive", lambda *_: False)
    assert update_checkpoints.resume_pending_checkpoints(install, retried_legacy)
    assert not update_checkpoints.resume_pending_checkpoints(install, retried_legacy)
    assert len(launched) == 2
    assert update_checkpoints.resume_pending_checkpoints(install, set())
    assert len(launched) == 3
    assert worker.recover_interrupted(install, operation)
    recorded = load_operation(install, operation.id)
    assert recorded.phase == "rolled_back"
    assert recorded.data_snapshot == snapshot.snapshot_id


def test_recovery_after_switch_does_not_finalize_with_the_candidates_owner_facts(
    forward_update, monkeypatch: pytest.MonkeyPatch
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
    monkeypatch.setattr(worker.processes, "server_state", lambda *_args, **_kwargs: "running")
    worker.run(install, operation.id)
    assert load_operation(install, operation.id).phase == "completed"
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

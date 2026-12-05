"""Activation-only Session maintenance over disposable installations and checkpoints."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.application import session_compaction as maintenance
from cli.application.state import ApplicationError, Operation
from core.database import create_update_snapshot, open_database, write_bootstrap_marker
from core.database.snapshots import snapshot_root
from core.sessions import session_database_spec
from core.sessions._space_reclaim import last_update_compaction, update_compaction_needed_on_disk
from tests.cli.application.test_worker import _install


@pytest.fixture
def activation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    install = _install(tmp_path / "install")
    assert install.server_data_directory is not None
    data = Path(install.server_data_directory)
    data.mkdir()
    write_bootstrap_marker(data)
    spec = session_database_spec(data / "sessions.db")
    open_database(replace(spec, incremental_vacuum=False)).close()
    snapshot = create_update_snapshot(data, operation_id="upd_compact", specs=(spec,))
    assert snapshot is not None
    operation = Operation(
        "upd_compact",
        phase="activating",
        previous_version="rel_old",
        candidate_version="rel_new",
        worker_pid=100,
        worker_created=12.0,
        data_snapshot=snapshot.snapshot_id,
    )
    operation.save(install)
    worker = SimpleNamespace(pid=100, is_running=lambda: True)
    server = SimpleNamespace(
        parent=lambda: worker, is_running=lambda: True, create_time=lambda: 97.0
    )
    monkeypatch.setattr(maintenance, "discover", lambda: install)
    monkeypatch.setattr(maintenance, "loaded_version_id", lambda _source: "rel_new")
    monkeypatch.setattr(maintenance, "process_started", lambda _process: 12.0)
    monkeypatch.setattr(maintenance.time, "time", lambda: 100.0)
    return install, data, operation, worker, server


@pytest.mark.parametrize(
    "outcome", ["completed", "legacy-record", "no-space", "foreign-checkpoint", "missing-member"]
)
def test_candidate_compacts_only_its_recoverable_activation(activation, monkeypatch, outcome):
    install, data, operation, _worker, server = activation
    monkeypatch.setattr(
        maintenance.psutil, "Process", lambda: SimpleNamespace(parent=lambda: server)
    )
    before = (data / "sessions.db").read_bytes()
    if outcome == "no-space":
        usage = shutil.disk_usage(data)
        monkeypatch.setattr(shutil, "disk_usage", lambda _path: usage._replace(free=0))
    if outcome == "foreign-checkpoint":
        operation.data_snapshot = "20261205T161550Z-51cad01e"
        operation.save(install)
    if outcome == "missing-member":
        (snapshot_root(data) / operation.data_snapshot / "sessions.db").unlink()
    if outcome == "legacy-record":
        operation.data_snapshot = None
        operation.save(install)
    if outcome in {"foreign-checkpoint", "missing-member"}:
        with pytest.raises(ApplicationError):
            maintenance._compact(operation.id)
    else:
        maintenance._compact(operation.id)
    completed = outcome in {"completed", "legacy-record"}
    assert update_compaction_needed_on_disk(data) is not completed
    if not completed:
        assert (data / "sessions.db").read_bytes() == before
    with closing(sqlite3.connect(data / "sessions.db")) as connection:
        assert connection.execute("PRAGMA auto_vacuum").fetchone()[0] == (2 if completed else 0)


@pytest.mark.parametrize("requested", ["wrong-parent", "legacy-timeout", "extended"])
def test_verification_reserves_startup_time_and_records_deferred_work(
    activation, monkeypatch, requested
):
    install, data, operation, worker, server = activation
    if requested == "wrong-parent":
        worker.pid = 101
        monkeypatch.setattr(
            maintenance,
            "update_compaction_needed_on_disk",
            lambda _path: pytest.fail("ordinary verification must not try maintenance"),
        )
    if requested == "extended":
        monkeypatch.setenv(maintenance.TIMEOUT_ENV, str(maintenance.EXTENDED_VERIFICATION_SECONDS))
        helper = (
            install.version("rel_old") / "app" / "cli" / "application" / "session_compaction.py"
        )
        helper.parent.mkdir(parents=True)
        helper.touch()
    monkeypatch.setattr(maintenance.psutil, "Process", lambda: server)
    monkeypatch.setattr(type(install), "interpreter", lambda *_args: Path("candidate-python"))
    calls = []

    def run(_install, _version, _operation, budget):
        calls.append(budget)
        if requested == "legacy-timeout":
            raise subprocess.TimeoutExpired("compactor", budget)
        return subprocess.CompletedProcess("compactor", 0, json.dumps({"message": "test outcome"}))

    monkeypatch.setattr(maintenance, "_run_compactor", run)
    assert install.server_port is not None
    maintenance.compact_during_verification(data, install.server_port)

    if requested == "wrong-parent":
        assert not calls and last_update_compaction(data, operation.id) is None
    else:
        assert calls == ([67] if requested == "legacy-timeout" else [577])
        assert last_update_compaction(data, operation.id) is not None
        assert update_compaction_needed_on_disk(data)


def test_compactor_is_killed_and_drained_if_the_update_worker_exits(activation, monkeypatch):
    install, _data, operation, worker, _server = activation
    worker.is_running = lambda: False
    monkeypatch.setattr(maintenance.psutil, "Process", lambda _pid: worker)
    monkeypatch.setattr(type(install), "interpreter", lambda *_args: Path("candidate-python"))
    calls = []

    class Process:
        def kill(self):
            calls.append("kill")

        def communicate(self):
            calls.append("drain")

    from contextlib import nullcontext

    monkeypatch.setattr(
        maintenance.subprocess, "Popen", lambda *_args, **_kwargs: nullcontext(Process())
    )
    with pytest.raises(ApplicationError):
        maintenance._run_compactor(install, "rel_new", operation, 10.0)
    assert calls == ["kill", "drain"]

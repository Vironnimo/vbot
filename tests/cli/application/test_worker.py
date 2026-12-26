"""Update-worker recovery tests use only temporary versions and injected seams."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.application import _update_data, session_compaction, worker
from cli.application.state import (
    ApplicationError,
    Installation,
    Operation,
    exclusive,
    load_operation,
)
from core.access.config import access_config
from core.database import (
    DatabaseUnavailableError,
    begin_maintenance,
    canonical_database_path,
    create_update_snapshot,
    find_update_snapshot,
    open_database,
    read_incident,
    read_maintenance,
    write_bootstrap_marker,
)
from core.database.snapshots import SNAPSHOT_MANIFEST_NAME, snapshot_root
from core.providers.usage_history import provider_usage_database_spec
from core.sessions._space_reclaim import last_update_compaction, record_update_compaction
from core.utils.server_control import offline_data_change, server_control_claim
from tests.core.database.database_test_support import add_note, notes_spec, stored_bodies

_THREAD_COORDINATION_TIMEOUT_SECONDS = 10.0


def _install(root: Path, *, shape: str = "server") -> Installation:
    install = Installation(
        root,
        shape,
        None if shape == "desktop-client" else "127.0.0.1",
        None if shape == "desktop-client" else 8420,
        None if shape == "desktop-client" else str((root / "data").resolve()),
    )
    for version_id in ("rel_old", "rel_new"):
        version = root / "versions" / version_id
        version.mkdir(parents=True)
        (version / "release.json").write_text("{}", encoding="utf-8")
    (root / "active-version").write_text("rel_old\n", encoding="ascii")
    return install


@pytest.fixture(autouse=True)
def _exact_installed_server(monkeypatch: pytest.MonkeyPatch):
    """The previous version's normal server runs and answers; no other server exists."""
    monkeypatch.setattr(
        worker.processes,
        "server_state",
        lambda _install, *, version_id=None, verification=False: (
            "running" if version_id in {None, "rel_old"} and not verification else "absent"
        ),
    )


def _ok() -> SimpleNamespace:
    return SimpleNamespace(ok=True, message="ok")


_SETTINGS = '{"format_version": 1, "theme": "dark"}\n'


def _write_document(data_dir: Path, relative: str, text: str) -> None:
    path = data_dir.joinpath(*relative.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _server_data(install: Installation) -> Path:
    """The stopped server's data: one registered database and one JSON document."""
    assert install.server_data_directory is not None
    data_dir = Path(install.server_data_directory)
    data_dir.mkdir(parents=True, exist_ok=True)
    write_bootstrap_marker(data_dir)
    database = open_database(notes_spec(data_dir))
    add_note(database, "before the update")
    database.close()
    _write_document(data_dir, "settings.json", _SETTINGS)
    return data_dir


def _candidate_writes(data_dir: Path) -> None:
    database = open_database(notes_spec(data_dir))
    add_note(database, "written by the candidate")
    database.close()
    _write_document(data_dir, "settings.json", '{"format_version": 2}\n')
    _write_document(data_dir, "extension-data/mcp/connections.json", '{"format_version": 1}\n')


def _target_data(monkeypatch: pytest.MonkeyPatch, install: Installation) -> None:
    assert install.server_data_directory is not None
    data_dir = Path(install.server_data_directory)
    monkeypatch.setattr(
        worker.processes, "target", lambda _install: SimpleNamespace(data_dir=data_dir)
    )


def _patch_server_update(monkeypatch: pytest.MonkeyPatch, install: Installation) -> None:
    """A running previous server that stops cleanly; the test decides every start."""
    monkeypatch.setattr(worker, "stage_package", lambda *_args, **_kwargs: "rel_new")
    _target_data(monkeypatch, install)
    monkeypatch.setattr(worker.processes, "stop", lambda _install, **_kwargs: _ok())


def test_client_only_execution_never_targets_snapshots_or_starts_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install = _install(tmp_path, shape="desktop-client")
    operation = Operation(
        id="upd_client", previous_version="rel_old", package="release.zip", local_package=True
    )
    calls: list[str] = []
    monkeypatch.setattr(worker, "stage_package", lambda *_args, **_kwargs: "rel_new")
    monkeypatch.setattr(worker.processes, "target", lambda _install: pytest.fail("must not target"))
    monkeypatch.setattr(
        worker.processes, "start", lambda *_args, **_kwargs: pytest.fail("must not start")
    )
    monkeypatch.setattr(
        worker.processes, "stop", lambda *_args, **_kwargs: pytest.fail("must not stop")
    )
    monkeypatch.setattr(
        _update_data, "create_update_snapshot", lambda *_args, **_kwargs: calls.append("snapshot")
    )
    monkeypatch.setattr(
        worker, "validate_release", lambda *_args, **_kwargs: calls.append("validate")
    )

    worker.execute(install, operation)

    assert operation.phase == "completed"
    assert install.version().name == "rel_new"
    assert calls == ["validate"]


def test_no_restart_prepares_without_changing_the_active_pointer_or_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install = _install(tmp_path)
    operation = Operation(
        id="upd_prepare",
        previous_version="rel_old",
        restart=False,
        package="release.zip",
        local_package=True,
    )
    monkeypatch.setattr(worker, "stage_package", lambda *_args, **_kwargs: "rel_new")
    monkeypatch.setattr(worker.processes, "target", lambda _install: pytest.fail("must not target"))

    worker.execute(install, operation)

    assert operation.phase == "prepared"
    assert install.version().name == "rel_old"


@pytest.mark.parametrize("restart", [True, False])
def test_current_version_reports_agent_result_without_stop_or_snapshot(
    tmp_path, monkeypatch, restart
):
    install = _install(tmp_path)
    operation = Operation(
        id="upd_current",
        previous_version="rel_old",
        package="same.zip",
        restart=restart,
        handoff_ticket="ticket.json",
    )
    monkeypatch.setattr(worker, "stage_package", lambda *a, **kw: "rel_old")
    calls = []
    monkeypatch.setattr(worker, "wait_for_handoff", lambda *a: "ticket-one")
    monkeypatch.setattr(worker, "control", lambda _, method, *a, **kw: calls.append(method))
    monkeypatch.setattr(worker.processes, "target", lambda *a: pytest.fail("no server action"))
    worker.execute(install, operation)
    assert operation.phase == "completed"
    assert operation.previous_version == operation.candidate_version == install.version().name
    assert calls == (["update_continuation"] if restart else [])


@pytest.mark.parametrize("offered", ["active", "older", "changed"])
def test_channel_update_finishes_without_download_for_active_older_or_changed_offer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offered: str
):
    install = _install(tmp_path)
    operation = Operation(
        id="upd_current", previous_version="rel_old", handoff_ticket="ticket.json"
    )
    armed = []
    monkeypatch.setattr(worker, "wait_for_handoff", lambda *a: "ticket-one")
    monkeypatch.setattr(worker, "control", lambda _, method, *a, **kw: armed.append(method))

    from cli.application import availability

    refreshed = []
    monkeypatch.setattr(availability, "check", lambda _: refreshed.append(True))
    operation.reviewed_version_id = "rel_reviewed"

    def download(*_args, **kwargs):
        assert armed == ["update_continuation"]
        assert kwargs["reviewed_version_id"] == "rel_reviewed"
        if offered == "changed":
            raise worker.ReleaseOfferChangedError("changed")
        if offered == "older":
            raise worker.OlderReleaseError("The release channel offers an older vBot")

    monkeypatch.setattr(worker, "download_release", download)
    monkeypatch.setattr(
        worker, "stage_package", lambda *_args, **_kwargs: pytest.fail("must not stage")
    )
    monkeypatch.setattr(worker.processes, "target", lambda _install: pytest.fail("must not target"))
    monkeypatch.setattr(
        worker.processes, "server_state", lambda *_a, **_kw: pytest.fail("must not stop")
    )

    worker.execute(install, operation)

    # A channel offering an older version fails the update before anything changed.
    assert operation.phase == ("completed" if offered == "active" else "failed")
    assert (
        operation.error
        == {
            "active": None,
            "older": "The release channel offers an older vBot",
            "changed": "changed",
        }[offered]
    )
    assert bool(refreshed) == (offered == "changed")
    assert operation.candidate_version == ("rel_old" if offered == "active" else None)
    assert install.version().name == "rel_old"


def test_stage_failure_leaves_the_prior_active_version_and_marks_the_operation_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install = _install(tmp_path)
    operation = Operation(id="upd_bad_stage", previous_version="rel_old")
    operation.save(install)
    monkeypatch.setattr(
        worker,
        "stage_package",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("hash failed")),
    )

    worker.run(install, operation.id)

    assert install.version().name == "rel_old"
    assert load_operation(install, operation.id).phase == "failed"


def test_a_busy_server_is_stopped_at_once_after_arming_the_agent_continuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install = _install(tmp_path)
    operation = Operation(
        id="upd_busy",
        previous_version="rel_old",
        package="release.zip",
        local_package=True,
        handoff_ticket="ticket.json",
    )
    sequence: list[str] = []
    monkeypatch.setattr(worker, "stage_package", lambda *_args, **_kwargs: "rel_new")
    _target_data(monkeypatch, install)
    assert install.server_data_directory is not None
    Path(install.server_data_directory).mkdir()

    def control(_install, method, _operation, **extra):
        # The running server holds active Runs that would never finish. The update
        # only arms the continuation; draining would ask about that work and wait.
        if method != "update_continuation":
            pytest.fail(f"the update must not wait for the server's work ({method})")
        assert extra == {"handoff_ticket_id": "ticket-one"}
        sequence.append(method)
        return {"bootstrap_job_id": "boot-one", "created": True}

    monkeypatch.setattr(worker, "control", control)

    def acknowledged(_install, _operation):
        sequence.append("acknowledged")
        return "ticket-one"

    monkeypatch.setattr(worker, "wait_for_handoff", acknowledged)
    monkeypatch.setattr(
        _update_data.time, "sleep", lambda _seconds: pytest.fail("the update must not wait")
    )
    monkeypatch.setattr(
        _update_data,
        "create_update_snapshot",
        lambda *_args, **_kwargs: sequence.append("snapshot"),
    )

    def stop(_install, **kwargs):
        # A normal shutdown: it cancels the server's active Runs and queued work.
        assert kwargs == {"initiator": "update"}
        sequence.append("stop")
        return _ok()

    monkeypatch.setattr(worker.processes, "stop", stop)

    def start(_install, *, version_id=None, verification=False, breakaway=True):
        assert breakaway is False
        return _ok()

    monkeypatch.setattr(worker.processes, "start", start)
    monkeypatch.setattr(worker, "validate_release", lambda *_args, **_kwargs: None)
    original_transition = Operation.transition

    def record_transition(self: Operation, *args, **kwargs):
        sequence.append(args[1])
        return original_transition(self, *args, **kwargs)

    monkeypatch.setattr(Operation, "transition", record_transition)
    worker.execute(install, operation)

    assert operation.phase == "completed"
    # The continuation is armed only after the acknowledgement and before the
    # stop, and the snapshot is taken only once no server can write any more.
    first_stop = sequence.index("stopping")
    assert sequence.index("acknowledged") < sequence.index("update_continuation") < first_stop
    assert sequence[first_stop + 1] == "stop"
    assert sequence.index("stop") < sequence.index("snapshot")


@pytest.mark.parametrize("state", ["unresponsive", "foreign"])
def test_a_server_the_update_cannot_stop_normally_fails_it_before_anything_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
):
    install = _install(tmp_path)
    operation = Operation(
        id="upd_unclear", previous_version="rel_old", package="release.zip", local_package=True
    )
    operation.save(install)
    calls: list[str] = []
    monkeypatch.setattr(worker, "stage_package", lambda *_args, **_kwargs: "rel_new")
    _target_data(monkeypatch, install)
    monkeypatch.setattr(worker.processes, "server_state", lambda _install, **_kwargs: state)
    monkeypatch.setattr(worker.processes, "stop", lambda *_a, **_k: pytest.fail("must not stop"))
    monkeypatch.setattr(worker.processes, "start", lambda *_a, **_k: pytest.fail("must not start"))
    monkeypatch.setattr(
        _update_data, "create_update_snapshot", lambda *_a, **_k: pytest.fail("must not snapshot")
    )

    def control(_install, method, _operation, **_extra):
        calls.append(method)
        return {}

    monkeypatch.setattr(worker, "control", control)

    worker.run(install, operation.id)

    saved = load_operation(install, operation.id)
    assert saved.phase == "failed"
    assert saved.error
    assert install.version().name == "rel_old"
    assert calls == []


@pytest.mark.parametrize("compaction_due", [False, True])
def test_a_stopped_server_is_neither_stopped_nor_started_by_the_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compaction_due: bool
):
    install = _install(tmp_path)
    _server_data(install)
    operation = Operation(
        id="upd_stopped", previous_version="rel_old", package="release.zip", local_package=True
    )
    calls: list[object] = []
    _patch_server_update(monkeypatch, install)
    monkeypatch.setattr(worker.processes, "server_state", lambda _install, **_kwargs: "absent")
    expected_timeout = (
        session_compaction.EXTENDED_VERIFICATION_SECONDS
        if compaction_due
        else session_compaction.NORMAL_VERIFICATION_SECONDS
    )
    monkeypatch.setattr(session_compaction, "verification_timeout", lambda *_args: expected_timeout)

    def stop(_install, **_kwargs):
        calls.append("stop")
        return _ok()

    def start(
        _install,
        *,
        version_id=None,
        verification=False,
        breakaway=True,
        timeout=session_compaction.NORMAL_VERIFICATION_SECONDS,
    ):
        progress = load_operation(install, operation.id)
        assert progress.phase == "activating"
        assert ("Session database" in progress.message) is compaction_due
        assert timeout == expected_timeout
        calls.append((version_id, verification))
        return _ok()

    monkeypatch.setattr(worker.processes, "stop", stop)
    monkeypatch.setattr(worker.processes, "start", start)
    monkeypatch.setattr(worker, "validate_release", lambda *_args, **_kwargs: None)

    worker.execute(install, operation)

    assert operation.phase == "completed"
    assert operation.server_was_running is False
    assert install.version().name == "rel_new"
    # Only the candidate's verification server is started and stopped again.
    assert calls == [("rel_new", True), "stop"]


@pytest.mark.parametrize(
    ("authenticated", "settling_helper"), [(False, False), (True, False), (False, True)]
)
def test_candidate_failure_restores_the_update_snapshot_before_the_previous_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    authenticated: bool,
    settling_helper: bool,
):
    install = _install(tmp_path)
    if authenticated:
        install = replace(
            install,
            server_access=access_config(
                "authenticated", public_url="https://vbot.example", trusted_proxies=["127.0.0.1"]
            ),
        )
        # The previous version predates the manifest marker but already served
        # authentication. Only the new candidate needs the compatibility proof.
        (install.version("rel_new") / "release.json").write_text(
            '{"server_access_protocol": 1}', encoding="utf-8"
        )
    data_dir = _server_data(install)
    prior = create_update_snapshot(data_dir, operation_id="upd_prior")
    assert prior is not None
    operation = Operation(
        id="upd_rollback", previous_version="rel_old", package="release.zip", local_package=True
    )
    starts: list[tuple[str | None, bool]] = []
    helper_admission = ExitStack()
    waits: list[float] = []
    _patch_server_update(monkeypatch, install)
    restore_snapshot = _update_data.restore_update_snapshot

    def restore(directory, snapshot, **kwargs):
        with pytest.raises(RuntimeError), server_control_claim(directory, 9999):
            pytest.fail("automatic restore must exclude new server claims")
        return restore_snapshot(directory, snapshot, **kwargs)

    monkeypatch.setattr(_update_data, "restore_update_snapshot", restore)

    def start(_install, *, version_id=None, verification=False, breakaway=True):
        assert breakaway is False
        starts.append((version_id, verification))
        if version_id == "rel_new":
            _candidate_writes(data_dir)
            record_update_compaction(data_dir, operation.id, "test outcome")
            if settling_helper:
                helper_admission.enter_context(offline_data_change(data_dir))
            return SimpleNamespace(ok=False, message="candidate failed")
        # The previous version is probed and started only on the restored data.
        with server_control_claim(data_dir, install.server_port):
            assert stored_bodies(notes_spec(data_dir)) == ["before the update"]
            assert (data_dir / "settings.json").read_text(encoding="utf-8") == _SETTINGS
        return _ok()

    def settle(delay: float) -> None:
        waits.append(delay)
        helper_admission.close()

    monkeypatch.setattr(
        _update_data, "time", SimpleNamespace(monotonic=_update_data.time.monotonic, sleep=settle)
    )
    monkeypatch.setattr(worker.processes, "start", start)
    with helper_admission, caplog.at_level(logging.DEBUG, logger="vbot.application.update"):
        worker.execute(install, operation)

    snapshot_id = find_update_snapshot(data_dir, "upd_rollback")
    assert snapshot_id is not None
    assert snapshot_id == prior.snapshot_id
    assert operation.phase == "rolled_back"
    assert waits == ([0.25] if settling_helper else [])
    assert last_update_compaction(data_dir) is None
    # The operator log names every phase change once, and the rollback with its
    # restored snapshot as warnings.
    logged = [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "vbot.application.update" and record.levelno >= logging.INFO
    ]
    phases = [
        (level, message.split(" to=")[1].split()[0])
        for level, message in logged
        if " to=" in message
    ]
    assert phases == [
        (logging.INFO, "preparing"),
        (logging.INFO, "stopping"),
        (logging.INFO, "activating"),
        (logging.WARNING, "rolled_back"),
    ]
    assert all("operation=upd_rollback" in message for _level, message in logged)
    assert "candidate_version=rel_new" in logged[-1][1] and "candidate failed" in logged[-1][1]
    assert any(
        level == logging.WARNING and snapshot_id in message and " to=" not in message
        for level, message in logged
    )
    assert operation.error == "candidate failed"
    assert f"restored from snapshot {snapshot_id}" in operation.message
    assert starts == [("rel_new", True), ("rel_old", True), ("rel_old", False)]
    assert install.version().name == "rel_old"
    assert not (data_dir / "extension-data" / "mcp" / "connections.json").exists()
    incident = read_incident(data_dir, "notes")
    assert incident is not None
    assert incident["restored_snapshot_id"] == snapshot_id


def test_incompatible_authenticated_candidate_is_refused_before_update_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install = replace(
        _install(tmp_path),
        server_access=access_config(
            "authenticated", public_url="https://vbot.example", trusted_proxies=["127.0.0.1"]
        ),
    )
    operation = Operation(
        id="upd_incompatible", previous_version="rel_old", package="release.zip", local_package=True
    )
    operation.save(install)
    monkeypatch.setattr(worker, "stage_package", lambda *_a, **_k: "rel_new")
    monkeypatch.setattr(worker.processes, "start", lambda *_a, **_k: pytest.fail("must not start"))
    monkeypatch.setattr(worker.processes, "stop", lambda *_a, **_k: pytest.fail("must not stop"))
    monkeypatch.setattr(
        worker, "take_update_snapshot", lambda *_a, **_k: pytest.fail("must not snapshot")
    )

    worker.run(install, operation.id)

    saved = load_operation(install, operation.id)
    assert saved.phase == "failed" and saved.error
    assert install.version().name == "rel_old"


@pytest.mark.parametrize("spawn_failed", [False, True])
def test_a_candidate_that_changed_nothing_needs_no_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawn_failed: bool
):
    install = _install(tmp_path)
    data_dir = _server_data(install)
    operation = Operation(
        id="upd_untouched", previous_version="rel_old", package="release.zip", local_package=True
    )
    _patch_server_update(monkeypatch, install)
    monkeypatch.setattr(
        _update_data, "restore_update_snapshot", lambda *_a, **_k: pytest.fail("nothing to restore")
    )
    starts = []

    def start(_install, *, version_id=None, verification=False, breakaway=True):
        starts.append((version_id, verification))
        if version_id == "rel_new" and spawn_failed:
            raise PermissionError("candidate executable is unavailable")
        return SimpleNamespace(ok=version_id != "rel_new", message="port occupied")

    monkeypatch.setattr(worker.processes, "start", start)
    worker.execute(install, operation)

    assert starts == [("rel_new", True), ("rel_old", True), ("rel_old", False)]
    assert operation.phase == "rolled_back"
    assert "left the data unchanged" in operation.message
    assert read_incident(data_dir, "notes") is None


@pytest.mark.parametrize("claim", ["already-live", "after-claim-check", "admission-still-held"])
def test_automatic_rollback_preserves_data_and_stays_stopped_with_a_foreign_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, claim: str
) -> None:
    install = _install(tmp_path)
    data_dir = _server_data(install)
    operation = Operation(
        id="upd_foreign", previous_version="rel_old", package="release.zip", local_package=True
    )
    operation.save(install)
    _patch_server_update(monkeypatch, install)
    monkeypatch.setattr(_update_data, "_CLAIM_SETTLE_SECONDS", 0.0)
    check_claims = _update_data._live_servers
    starts: list[str | None] = []
    with ExitStack() as stack:

        def start(_install, *, version_id=None, **_kwargs):
            starts.append(version_id)
            assert version_id == "rel_new"
            _candidate_writes(data_dir)
            if claim == "already-live":
                stack.enter_context(server_control_claim(data_dir, 9999))
            elif claim == "admission-still-held":
                stack.enter_context(offline_data_change(data_dir))
            return SimpleNamespace(ok=False, message="candidate failed")

        def check(directory):
            running = check_claims(directory)
            if starts and claim == "after-claim-check":
                stack.enter_context(server_control_claim(data_dir, 9999))
            return running

        monkeypatch.setattr(worker.processes, "start", start)
        monkeypatch.setattr(_update_data, "_live_servers", check)
        worker.run(install, operation.id)

    saved = load_operation(install, operation.id)
    assert saved.phase == "needs_attention"
    assert saved.data_snapshot is not None
    assert starts == ["rel_new"]
    assert install.version().name == "rel_old"
    assert stored_bodies(notes_spec(data_dir)) == ["before the update", "written by the candidate"]
    assert read_incident(data_dir, "notes") is None
    assert read_maintenance(data_dir) is None


def _tamper_with_a_snapshot_document(data_dir: Path) -> dict[str, int]:
    snapshot_id = find_update_snapshot(data_dir, "upd_refused")
    assert snapshot_id is not None
    copy = snapshot_root(data_dir) / snapshot_id / "documents" / "settings.json"
    copy.write_bytes(copy.read_bytes().replace(b"dark", b"pale"))
    return {}


def _alter_a_recorded_owner_fact(data_dir: Path) -> dict[str, int]:
    snapshot_id = find_update_snapshot(data_dir, "upd_refused")
    assert snapshot_id is not None
    manifest_path = snapshot_root(data_dir) / snapshot_id / SNAPSHOT_MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    facts = manifest["members"]["provider_usage"]["facts"]
    recorded = dict(facts)
    # A recorded fact the copy disagrees with is caught only by the declaration.
    facts["sample_count"] += 1
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return recorded


@pytest.mark.parametrize(
    ("interfere", "recorded_facts"),
    [
        pytest.param(_tamper_with_a_snapshot_document, {}, id="tampered-document"),
        # The snapshot records and verifies the facts of core owners.
        pytest.param(
            _alter_a_recorded_owner_fact,
            {"sample_count": 0, "snapshot_count": 0, "window_count": 0},
            id="altered-owner-fact",
        ),
    ],
)
def test_a_restore_that_cannot_be_proven_safe_keeps_the_candidate_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interfere: Callable[[Path], dict[str, int]],
    recorded_facts: dict[str, int],
) -> None:
    install = _install(tmp_path)
    data_dir = _server_data(install)
    open_database(
        provider_usage_database_spec(canonical_database_path(data_dir, "provider_usage"))
    ).close()
    operation = Operation(
        id="upd_refused", previous_version="rel_old", package="release.zip", local_package=True
    )
    _patch_server_update(monkeypatch, install)
    recorded: dict[str, int] = {}

    def start(_install, *, version_id=None, verification=False, breakaway=True):
        if version_id == "rel_new":
            _candidate_writes(data_dir)
            recorded.update(interfere(data_dir))
            return SimpleNamespace(ok=False, message="candidate failed")
        return _ok()

    monkeypatch.setattr(worker.processes, "start", start)
    worker.execute(install, operation)

    assert recorded == recorded_facts
    assert operation.phase == "rolled_back"
    assert "was not restored automatically" in operation.message
    assert "written by the candidate" in stored_bodies(notes_spec(data_dir))
    assert read_incident(data_dir, "notes") is None
    assert read_maintenance(data_dir) is None


def test_an_interrupted_restore_needs_attention_with_the_repeat_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install = _install(tmp_path)
    data_dir = _server_data(install)
    operation = Operation(
        id="upd_restore_fails",
        previous_version="rel_old",
        package="release.zip",
        local_package=True,
    )
    operation.save(install)
    starts: list[tuple[str | None, bool]] = []
    _patch_server_update(monkeypatch, install)

    def start(_install, *, version_id=None, verification=False, breakaway=True):
        starts.append((version_id, verification))
        if version_id == "rel_new":
            _candidate_writes(data_dir)
            return SimpleNamespace(ok=False, message="candidate failed")
        return _ok()

    def interrupted_restore(*_args, **_kwargs):
        raise DatabaseUnavailableError("injected restore failure")

    monkeypatch.setattr(worker.processes, "start", start)
    monkeypatch.setattr(_update_data, "restore_update_snapshot", interrupted_restore)
    worker.run(install, operation.id)

    saved = load_operation(install, operation.id)
    snapshot_id = find_update_snapshot(data_dir, "upd_restore_fails")
    assert saved.phase == "needs_attention"
    assert saved.error is not None
    assert "candidate failed" in saved.error
    assert f"vbot data-store snapshot restore {snapshot_id} --all --yes" in saved.error
    assert starts == [("rel_new", True)]
    assert install.version().name == "rel_old"


def _snapshot_fails(monkeypatch: pytest.MonkeyPatch, _data_dir: Path) -> None:
    def failed_snapshot(*_args, **_kwargs):
        raise DatabaseUnavailableError("insufficient snapshot reserve")

    monkeypatch.setattr(_update_data, "create_update_snapshot", failed_snapshot)


def _server_claims_cannot_be_read(monkeypatch: pytest.MonkeyPatch, _data_dir: Path) -> None:
    def unreadable(_data_dir):
        raise PermissionError("access denied")

    monkeypatch.setattr(_update_data, "live_server_ports", unreadable)
    monkeypatch.setattr(
        _update_data, "create_update_snapshot", lambda *_a, **_k: pytest.fail("no snapshot")
    )


def _data_changes_after_the_snapshot(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> None:
    real_snapshot = _update_data.create_update_snapshot

    def snapshot_then_foreign_write(*args, **kwargs):
        taken = real_snapshot(*args, **kwargs)
        _write_document(data_dir, "settings.json", '{"format_version": 1, "theme": "light"}\n')
        return taken

    monkeypatch.setattr(_update_data, "create_update_snapshot", snapshot_then_foreign_write)


@pytest.mark.parametrize(
    ("arrange", "reasons", "theme"),
    [
        pytest.param(
            _snapshot_fails,
            ["insufficient snapshot reserve", "previous version is still active"],
            "dark",
            id="snapshot-fails",
        ),
        pytest.param(
            _server_claims_cannot_be_read, ["could not be checked"], "dark", id="claims-unknown"
        ),
        pytest.param(
            _data_changes_after_the_snapshot, ["settings.json changed"], "light", id="data-changed"
        ),
    ],
)
def test_a_failed_data_fence_restarts_the_previous_version_without_activation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arrange: Callable[[pytest.MonkeyPatch, Path], None],
    reasons: list[str],
    theme: str,
) -> None:
    install = _install(tmp_path)
    data_dir = _server_data(install)
    operation = Operation(
        id="upd_fenced", previous_version="rel_old", package="release.zip", local_package=True
    )
    starts: list[tuple[str | None, bool]] = []
    _patch_server_update(monkeypatch, install)
    arrange(monkeypatch, data_dir)

    def start(_install, *, version_id=None, verification=False, breakaway=True):
        starts.append((version_id, verification))
        return _ok()

    monkeypatch.setattr(worker.processes, "start", start)
    worker.execute(install, operation)

    assert operation.phase == "failed"
    assert all(reason in operation.message for reason in reasons)
    assert starts == [("rel_old", False)]
    assert install.version().name == "rel_old"
    # The fence never rolls data back, not even a foreign write.
    assert f'"theme": "{theme}"' in (data_dir / "settings.json").read_text(encoding="utf-8")


def test_post_pointer_normal_start_failure_needs_attention_without_data_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install = _install(tmp_path)
    operation = Operation(
        id="upd_start_failure",
        previous_version="rel_old",
        package="release.zip",
        local_package=True,
    )
    operation.save(install)
    data_dir = _server_data(install)
    starts: list[tuple[str | None, bool]] = []
    _patch_server_update(monkeypatch, install)
    monkeypatch.setattr(
        _update_data,
        "restore_update_snapshot",
        lambda *_args, **_kwargs: pytest.fail("a verified candidate's snapshot is stale"),
    )

    def start(_install, *, version_id=None, verification=False, breakaway=True):
        assert breakaway is False
        starts.append((version_id, verification))
        if version_id == "rel_new" and verification:
            _candidate_writes(data_dir)
        return SimpleNamespace(ok=verification, message="normal startup failed")

    monkeypatch.setattr(worker.processes, "start", start)
    monkeypatch.setattr(worker, "validate_release", lambda *_args, **_kwargs: None)
    worker.run(install, operation.id)

    assert load_operation(install, operation.id).phase == "needs_attention"
    assert install.version().name == "rel_new"
    assert ("rel_old", False) not in starts
    assert "written by the candidate" in stored_bodies(notes_spec(data_dir))
    assert read_incident(data_dir, "notes") is None


def test_interrupted_activation_and_terminal_operations_are_not_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install = _install(tmp_path)
    install.activate("rel_new")
    interrupted = Operation(
        id="upd_interrupted",
        phase="activating",
        previous_version="rel_old",
        candidate_version="rel_new",
    )
    assert worker.recover_interrupted(install, interrupted) is True
    assert interrupted.phase == "needs_attention"

    terminal = Operation(id="upd_terminal", phase="completed")
    terminal.save(install)
    monkeypatch.setattr(
        worker, "execute", lambda *_args: pytest.fail("must not replay terminal operation")
    )
    worker.run(install, terminal.id)


def test_recovery_after_an_interrupted_data_restore_never_starts_a_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install = _install(tmp_path)
    data_dir = _server_data(install)
    _target_data(monkeypatch, install)
    snapshot = create_update_snapshot(data_dir, operation_id="upd_lost")
    assert snapshot is not None
    begin_maintenance(data_dir, "restore")
    operation = Operation(
        id="upd_lost",
        phase="activating",
        previous_version="rel_old",
        candidate_version="rel_new",
        server_was_running=True,
    )
    monkeypatch.setattr(
        worker.processes, "start", lambda *_args, **_kwargs: pytest.fail("must not start")
    )

    assert worker.recover_interrupted(install, operation) is True

    assert operation.phase == "needs_attention"
    assert (
        f"vbot data-store snapshot restore {snapshot.snapshot_id} --all --yes" in operation.message
    )


@pytest.mark.parametrize(
    ("server", "state", "was_running", "calls", "phase"),
    [
        pytest.param("normal", "running", True, [], "rolled_back", id="old-survived"),
        # A busy old server keeps running like an answering one, never duplicated.
        pytest.param("normal", "unresponsive", True, [], "rolled_back", id="old-busy"),
        pytest.param("normal", "absent", True, ["restart"], "rolled_back", id="old-stopped"),
        pytest.param(
            "candidate",
            "running",
            True,
            ["stop", "restart"],
            "rolled_back",
            id="candidate-verifying",
        ),
        pytest.param("candidate", "unresponsive", True, [], "needs_attention", id="candidate-busy"),
        pytest.param(
            "fallback", "running", True, ["stop", "restart"], "rolled_back", id="fallback-verifying"
        ),
        pytest.param("fallback", "running", False, ["stop"], "rolled_back", id="keep-stopped"),
        pytest.param("fallback", "unresponsive", False, [], "needs_attention", id="fallback-busy"),
    ],
)
def test_interrupted_stop_recovers_old_server_lifetime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    state: str,
    was_running: bool,
    calls: list[str],
    phase: str,
):
    install = _install(tmp_path)
    operation = Operation(
        id="upd_interrupted_stop",
        phase="stopping" if server == "normal" else "activating",
        previous_version="rel_old",
        candidate_version="rel_new",
        server_was_running=was_running,
    )
    recorded: list[str] = []
    mode = ("rel_new" if server == "candidate" else "rel_old", server != "normal")

    def server_state(_install, *, version_id=None, verification=False):
        if state == "absent":
            return "absent"
        return state if (version_id, verification) == mode else "foreign"

    monkeypatch.setattr(worker.processes, "server_state", server_state)

    def record_control(_install, method, _operation, **_extra):
        recorded.append(method)
        return {}

    monkeypatch.setattr(worker, "control", record_control)

    def stop(_install, **_kwargs):
        nonlocal state
        state = "absent"
        recorded.append("stop")
        return _ok()

    def start(_install, *, version_id=None, breakaway=True):
        assert version_id == "rel_old" and breakaway is False
        recorded.append("restart")
        return _ok()

    monkeypatch.setattr(worker.processes, "stop", stop)
    monkeypatch.setattr(worker.processes, "start", start)

    assert worker.recover_interrupted(install, operation) is True

    assert operation.phase == phase
    assert recorded == calls


def test_worker_holds_operation_lock_for_the_entire_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install = _install(tmp_path)
    operation = Operation(id="upd_locked", previous_version="rel_old")
    operation.save(install)
    entered = threading.Event()
    release = threading.Event()

    def blocked_execute(_install: Installation, _operation: Operation) -> None:
        entered.set()
        assert release.wait(_THREAD_COORDINATION_TIMEOUT_SECONDS)

    monkeypatch.setattr(worker, "execute", blocked_execute)
    thread = threading.Thread(target=worker.run, args=(install, operation.id))
    thread.start()
    assert entered.wait(_THREAD_COORDINATION_TIMEOUT_SECONDS)
    try:
        assert load_operation(install, operation.id).id == operation.id
        with (
            pytest.raises(ApplicationError, match="Another application operation"),
            exclusive(install.root, "operation"),
        ):
            pass
    finally:
        release.set()
        thread.join(timeout=_THREAD_COORDINATION_TIMEOUT_SECONDS)
    assert not thread.is_alive()


@pytest.mark.parametrize("changed", ["completed", "owner", "unreadable"])
def test_worker_rechecks_its_saved_authority_after_waiting_for_the_operation_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    install = _install(tmp_path, shape="desktop-client")
    operation = Operation(id="upd_waiting", previous_version="rel_old")
    operation.save(install)
    expected: bytes = b""

    @contextmanager
    def admit(root: Path, name: str = "operation", **kwargs):
        nonlocal expected
        if name == "operation":
            latest = load_operation(install, operation.id)
            if changed == "completed":
                latest.phase = "completed"
            else:
                latest.worker_pid = 987654
            latest.save(install)
            path = install.root / "operations" / f"{operation.id}.json"
            if changed == "unreadable":
                path.write_bytes(b"incomplete record")
            expected = path.read_bytes()
        with exclusive(root, name, **kwargs):
            yield

    monkeypatch.setattr(worker, "exclusive", admit)
    monkeypatch.setattr(worker, "execute", lambda *_args: pytest.fail("stale worker executed"))
    if changed == "unreadable":
        with pytest.raises(ApplicationError):
            worker.run(install, operation.id)
    else:
        worker.run(install, operation.id)
    assert (install.root / "operations" / f"{operation.id}.json").read_bytes() == expected


def test_a_completed_update_deletes_retired_versions_after_releasing_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install = _install(tmp_path)
    operation = Operation(id="upd_cleanup", previous_version="rel_old")
    operation.save(install)
    retired = [tmp_path / "staging" / "retired-versions-rel_older"]
    events: list[str] = []

    def completed(_install: Installation, current: Operation) -> None:
        current.transition(install, "completed", "Application update completed")

    def lock_state() -> str:
        try:
            with exclusive(install.root, "operation"):
                return "free"
        except ApplicationError:
            return "held"

    def retire(_install: Installation) -> list[Path]:
        events.append(f"retire:{lock_state()}")
        return retired

    def remove(_install: Installation, paths: list[Path]) -> None:
        events.append(f"remove:{lock_state()}:{[path.name for path in paths]}")
        assert load_operation(install, operation.id).phase == "completed"

    monkeypatch.setattr(worker, "execute", completed)
    monkeypatch.setattr(worker, "retire_unneeded", retire)
    monkeypatch.setattr(worker, "remove_retired", remove)

    worker.run(install, operation.id)

    assert events == ["retire:held", "remove:free:['retired-versions-rel_older']"]


@pytest.mark.parametrize("outcome", ["prepared", "rolled_back", "failed", "raised"])
def test_an_update_that_did_not_complete_retires_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
):
    install = _install(tmp_path, shape="desktop-client")
    operation = Operation(id="upd_kept", previous_version="rel_old")
    operation.save(install)

    def finish(_install: Installation, current: Operation) -> None:
        if outcome == "raised":
            raise ApplicationError("preparation failed")
        current.transition(install, outcome, "Not activated")

    def retire(_install: Installation) -> list[Path]:
        raise AssertionError("only a completed update retires versions")

    monkeypatch.setattr(worker, "execute", finish)
    monkeypatch.setattr(worker, "retire_unneeded", retire)

    worker.run(install, operation.id)

    assert load_operation(install, operation.id).phase == (
        "failed" if outcome == "raised" else outcome
    )
    assert {path.name for path in (tmp_path / "versions").iterdir()} == {"rel_old", "rel_new"}

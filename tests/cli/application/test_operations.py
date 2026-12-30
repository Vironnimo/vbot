"""Dispatch remains durable and independent of the caller that requested it."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import psutil  # type: ignore[import-untyped]
import pytest

from cli.application import operations, rollback, state
from cli.application.state import ApplicationError, Installation, Operation, load_operation
from core.utils import processes as core_processes
from core.utils.processes import ForeignJob
from core.utils.server_control import process_started


def _install(root: Path) -> Installation:
    install = Installation(root, "server", "127.0.0.1", 8420, str((root / "data").resolve()))
    version = root / "versions" / "rel_current"
    (version / "runtime").mkdir(parents=True)
    (version / "app").mkdir()
    (version / "release.json").write_text("{}", encoding="utf-8")
    executable = version / "runtime" / ("vBot.Update.exe" if os.name == "nt" else "bin/python3")
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.write_bytes(b"")
    (root / "active-version").write_text("rel_current\n", encoding="ascii")
    return install


def test_wait_returns_the_saved_terminal_human_result(tmp_path: Path):
    install = _install(tmp_path)
    operation = Operation(id="upd_terminal", phase="completed", message="done")
    operation.save(install)
    observed: list[str] = []

    result = operations.wait(
        install, operation.id, progress=lambda value: observed.append(value.phase)
    )

    assert result.id == operation.id
    assert result.terminal is True
    assert observed == ["completed"]


@pytest.mark.parametrize("release_version", [None, "1.2.3"])
@pytest.mark.parametrize(
    ("inspectable", "ending"),
    [(False, "missing"), (True, "missing"), (True, "zombie")],
    ids=["uninspectable", "running", "zombie-after-exit"],
)
def test_request_coalesces_a_live_operation_and_recovers_an_orphan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    release_version: str | None,
    inspectable: bool,
    ending: str,
):
    install = _install(tmp_path)
    pending = Operation(
        id="upd_pending",
        phase="preparing",
        release_version=release_version,
        worker_pid=123,
        worker_created=456.0,
    )
    spawned: list[str] = []
    monkeypatch.setattr(operations, "operations", lambda _install: [pending])
    monkeypatch.setattr(
        operations, "spawn_worker", lambda _install, operation: spawned.append(operation.id)
    )

    def process(_pid):
        if not inspectable:
            raise psutil.AccessDenied(_pid)
        return SimpleNamespace(
            create_time=lambda: 456.0,
            is_running=lambda: True,
            status=lambda: psutil.STATUS_RUNNING,
        )

    monkeypatch.setattr(operations.psutil, "Process", process)
    selector = f"v{release_version}" if release_version else None
    pending.save(install)
    assert operations.request_update(install, release_version=selector) is pending
    operations.recover_operations(install)
    assert operations.recover_operations(install, operation_id=pending.id) == pending
    assert spawned == []

    def gone(_pid):
        if ending == "zombie":
            return SimpleNamespace(
                create_time=lambda: 456.0,
                is_running=lambda: True,
                status=lambda: psutil.STATUS_ZOMBIE,
            )
        raise psutil.NoSuchProcess(_pid)

    monkeypatch.setattr(operations.psutil, "Process", gone)
    assert operations.request_update(install, release_version=selector) is pending
    assert spawned == [pending.id]
    operations.recover_operations(install)
    assert spawned == [pending.id, pending.id]


@pytest.mark.parametrize(
    "options",
    [
        {"release_version": "1.2.3", "package": Path("release.zip")},
        {"rollback": True, "package": Path("release.zip")},
        {"rollback": True, "prepared_version": "rel_prepared"},
        {"rollback": True, "release_version": "1.2.3"},
        {"rollback": True, "restart": False},
        {"restore_snapshot": "snap_before"},
    ],
)
def test_conflicting_switch_requests_create_no_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict
) -> None:
    install = _install(tmp_path)
    monkeypatch.setattr(operations, "spawn_worker", lambda *_a: pytest.fail("invalid request"))

    with pytest.raises(ApplicationError):
        operations.request_update(install, **options)
    assert operations.operations(install) == []


@pytest.mark.parametrize("in_service", [False, True], ids=["shell", "systemd-service"])
def test_worker_spawn_is_detached_and_strips_run_caller_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_service: bool
):
    install = _install(tmp_path)
    monkeypatch.setattr(core_processes, "_service_cgroup", lambda: in_service)
    operation = Operation(id="upd_spawn")
    captured: dict[str, object] = {}
    monkeypatch.setenv("VBOT_RUN_SESSION_ID", "session-secret")
    monkeypatch.setenv("PYTHONPATH", "caller-path")
    monkeypatch.setenv("VBOT_HOST_SUCCESSOR", "1")

    def running(*, timeout):
        raise subprocess.TimeoutExpired("updater", timeout)

    monkeypatch.setattr(operations, "subprocess_creation_flags", lambda **_kwargs: 73)
    monkeypatch.setattr(
        operations.subprocess,
        "Popen",
        lambda arguments, **kwargs: (
            captured.update(arguments=arguments, **kwargs)
            or SimpleNamespace(wait=running, poll=lambda: None, returncode=None, pid=123)
        ),
    )
    monkeypatch.setattr(
        operations.psutil,
        "Process",
        lambda _pid: SimpleNamespace(create_time=lambda: 456.0),
    )

    operations.spawn_worker(install, operation)

    environment = cast(dict[str, str], captured["env"])
    assert "VBOT_RUN_SESSION_ID" not in environment
    assert "PYTHONPATH" not in environment
    assert "VBOT_HOST_SUCCESSOR" not in environment
    assert environment["VBOT_INSTALL_ROOT"] == str(install.root)
    assert captured["creationflags"] == 73
    assert captured["stdin"] is operations.subprocess.DEVNULL
    assert load_operation(install, operation.id).worker_pid == 123
    # A worker started inside a service, such as the server's systemd unit, leaves
    # it, so that stopping the server does not end the worker too.
    arguments = cast(list[str], captured["arguments"])
    scoped = in_service and os.name != "nt"
    assert arguments[0] == ("systemd-run" if scoped else str(install.interpreter(role="Update")))


@pytest.mark.parametrize(
    ("selected", "requested"),
    [
        ({}, {"restart": False}),
        ({}, {"release_version": "1.2.3"}),
        ({"release_version": "1.2.3"}, {}),
        ({"release_version": "1.2.3"}, {"release_version": "1.2.4"}),
        ({}, {"rollback": True}),
        (
            {"rollback": True, "rollback_source": "upd_previous"},
            {"rollback": True, "restore_snapshot": "snap_before"},
        ),
    ],
)
def test_pending_update_rejects_incompatible_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selected: dict, requested: dict
) -> None:
    install = _install(tmp_path)
    pending = Operation(id="upd_pending", phase="preparing", restart=True, **selected)
    pending.save(install)
    monkeypatch.setattr(operations, "worker_alive", lambda _operation: True)

    with pytest.raises(ApplicationError, match="different options"):
        operations.request_update(install, **requested)
    assert load_operation(install, pending.id) == pending


@pytest.mark.parametrize("release_version", [None, "1.2.3"])
def test_a_prepared_version_is_selected_in_place_and_a_repeat_joins_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release_version: str | None
) -> None:
    # `update activate` writes no copy of the prepared version that a worker could be
    # reading, so a repeated activation joins the running one.
    install = _install(tmp_path)
    prepared = tmp_path / "versions" / "rel_prepared"
    prepared.mkdir()
    (prepared / "release.json").write_text("{}", encoding="utf-8")
    spawned: list[str] = []
    monkeypatch.setattr(operations, "spawn_worker", lambda _install, item: spawned.append(item.id))
    monkeypatch.setattr(operations, "worker_alive", lambda _operation: True)

    accepted = operations.request_update(
        install,
        prepared_version="rel_prepared",
        release_version=release_version,
        prepared_manifest_sha256="b" * 64,
    )

    assert (accepted.package, accepted.local_package) == (str(prepared.resolve()), True)
    assert load_operation(install, accepted.id).release_version == release_version
    assert load_operation(install, accepted.id).candidate_manifest_sha256 == "b" * 64
    assert not (tmp_path / "staging").exists()
    assert (
        operations.request_update(
            install,
            prepared_version="rel_prepared",
            release_version=release_version,
            prepared_manifest_sha256="b" * 64,
        ).id
        == accepted.id
    )
    with pytest.raises(ApplicationError, match="different options"):
        operations.request_update(install)
    with pytest.raises(ApplicationError, match="different options"):
        operations.request_update(
            install,
            prepared_version="rel_prepared",
            release_version=release_version,
            prepared_manifest_sha256="c" * 64,
        )
    assert spawned == [accepted.id]
    with pytest.raises(ApplicationError):
        operations.request_update(install, prepared_version="rel_retired")
    details = install.root / "operations" / "details" / f"{accepted.id}.json"
    record = json.loads(details.read_text(encoding="utf-8"))
    # Existing operation details can still contain the obsolete receipt digest.
    record["candidate_receipt_sha256"] = "d" * 64
    details.write_text(json.dumps(record), encoding="utf-8")
    persisted = load_operation(install, accepted.id)
    assert persisted == accepted


@pytest.mark.parametrize("release_version", [None, "v1.2.3"])
def test_operation_is_persisted_before_spawn_and_spawn_failure_is_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release_version: str | None
):
    install = _install(tmp_path)
    observed: list[str] = []

    def verify_persisted(_install: Installation, operation: Operation) -> None:
        saved = load_operation(install, operation.id)
        observed.append(saved.phase)
        assert saved.release_version == ("1.2.3" if release_version else None)

    monkeypatch.setattr(operations, "spawn_worker", verify_persisted)
    accepted = operations.request_update(install, release_version=release_version)
    assert observed == ["queued"]
    assert load_operation(install, accepted.id).phase == "queued"
    accepted.transition(install, "completed", "first request finished")

    monkeypatch.setattr(
        operations,
        "spawn_worker",
        lambda _install, _operation: (_ for _ in ()).throw(ApplicationError("spawn unavailable")),
    )
    with pytest.raises(ApplicationError, match="spawn unavailable"):
        operations.request_update(install, release_version=release_version)
    failed = operations.status(install)
    assert failed is not None
    assert failed.phase == "failed"
    assert failed.error == "spawn unavailable"


@pytest.mark.parametrize("restore_snapshot", [None, "snap_before"])
@pytest.mark.parametrize("phase", ["completed", "needs_attention"])
def test_rollback_request_binds_the_last_activated_switch_and_coalesces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restore_snapshot: str | None, phase: str
) -> None:
    install = _install(tmp_path)
    previous = install.version("rel_previous")
    previous.mkdir()
    point = Operation(
        id="upd_switch",
        phase=phase,
        previous_version="rel_previous",
        candidate_version="rel_current",
        data_snapshot="snap_before",
        created_at="2026-01-01T00:00:00+00:00",
    )
    point.save(install)
    Operation(
        id="upd_no_change",
        phase="completed",
        previous_version="rel_current",
        candidate_version="rel_current",
        created_at="2026-01-02T00:00:00+00:00",
    ).save(install)
    Operation(
        id="upd_failure",
        phase="failed",
        previous_version="rel_current",
        candidate_version="rel_broken",
        created_at="2026-01-03T00:00:00+00:00",
    ).save(install)
    validated: list[Path] = []
    spawned: list[Operation] = []

    def validate(path: Path, **_kwargs: object) -> dict[str, object]:
        validated.append(path)
        return {"version_switch_protocol": 1}

    monkeypatch.setattr(rollback, "validate_release", validate)
    monkeypatch.setattr(rollback, "find_update_snapshot", lambda *_a: "snap_before")
    monkeypatch.setattr(
        operations,
        "spawn_worker",
        lambda _install, operation: spawned.append(load_operation(install, operation.id)),
    )
    monkeypatch.setattr(operations, "worker_alive", lambda _operation: True)

    accepted = operations.request_update(install, rollback=True, restore_snapshot=restore_snapshot)

    assert validated == [previous]
    assert accepted.rollback is True
    assert accepted.rollback_source == point.id
    assert accepted.restore_snapshot == restore_snapshot
    assert accepted.previous_version == "rel_current"
    assert accepted.package == str(previous.resolve())
    assert accepted.local_package is True
    assert spawned == [accepted]
    assert (
        operations.request_update(install, rollback=True, restore_snapshot=restore_snapshot).id
        == accepted.id
    )
    assert len(spawned) == 1
    assert validated == [previous]


@pytest.mark.parametrize(
    "change", ["no-switch", "different-active", "unsupported", "wrong-snapshot"]
)
def test_rollback_request_refuses_an_unavailable_or_unrelated_target_before_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    install = _install(tmp_path)
    if change != "no-switch":
        Operation(
            id="upd_switch",
            phase="completed",
            previous_version="rel_previous",
            candidate_version="rel_other" if change == "different-active" else "rel_current",
            data_snapshot="snap_before",
        ).save(install)
    monkeypatch.setattr(
        rollback,
        "validate_release",
        lambda *_a, **_kw: {} if change == "unsupported" else {"version_switch_protocol": 1},
    )
    monkeypatch.setattr(
        operations, "spawn_worker", lambda *_a: pytest.fail("invalid rollback must not dispatch")
    )

    with pytest.raises(ApplicationError):
        operations.request_update(
            install,
            rollback=True,
            restore_snapshot="snap_other" if change == "wrong-snapshot" else None,
        )
    assert all(item.terminal for item in operations.operations(install))


@pytest.mark.parametrize("exit_code", [0, 111])
def test_worker_failure_before_claim_is_saved_with_its_diagnostics(
    tmp_path, monkeypatch, exit_code
):
    install = _install(tmp_path)

    def spawn(args, **kwargs):
        kwargs["stdout"].write(b"native-runtime-failure")
        return SimpleNamespace(wait=lambda **kw: exit_code)

    monkeypatch.setattr(operations.subprocess, "Popen", spawn)
    with pytest.raises(ApplicationError):
        operations.request_update(install)
    failed = operations.status(install)
    assert failed.phase == "failed"
    startup_log = install.root / "logs" / f"{failed.id}-startup.log"
    assert str(startup_log) in failed.error
    assert startup_log.read_bytes() == b"native-runtime-failure"


def test_agent_handoff_requires_a_server_owned_ticket_in_this_data_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path)
    client = Installation(tmp_path, "desktop-client", "127.0.0.1", 8420, None)
    foreign = tmp_path / "elsewhere" / "runtime" / "update-handoffs" / "ticket.json"
    minted: list[dict[str, object]] = []

    def rpc_call(_target: object, method: str, params: dict[str, object]) -> SimpleNamespace:
        assert method == "application.update_handoff_mint"
        minted.append(params)
        return SimpleNamespace(ok=True, data={"handoff_ticket": str(foreign)}, message="")

    monkeypatch.setattr("cli.rpc_client.rpc_call", rpc_call)
    monkeypatch.setattr("cli.application.processes.target", lambda _install: SimpleNamespace())
    monkeypatch.setattr(operations, "spawn_worker", lambda *_args: pytest.fail("must not spawn"))

    with pytest.raises(ApplicationError, match="client-only"):
        operations.request_update(client, handoff_token="opaque-token")
    assert minted == []

    with pytest.raises(ApplicationError, match="not valid for this installation's data directory"):
        operations.request_update(install, handoff_token="opaque-token")
    assert minted == [{"handoff_token": "opaque-token"}]
    assert operations.operations(install) == []


def _running_tray(install: Installation) -> None:
    """Record a live process other than this one as the installation's tray host."""

    parent = psutil.Process(os.getppid())
    (install.root / "host.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pid": parent.pid,
                "process_created": process_started(parent),
                "operation_protocol": 2,
            }
        ),
        encoding="utf-8",
    )


def _tray_dispatches(install: Installation, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Let the tray consume the dispatch request while the requester waits for it."""

    spawned: list[str] = []

    def spawn(_install: Installation, operation: Operation) -> None:
        spawned.append(operation.id)
        operation.worker_pid, operation.worker_created = 4242, 1.0
        operation.save(install)

    monkeypatch.setattr(operations, "spawn_worker", spawn)
    monkeypatch.setattr(
        operations, "_sleep", lambda _seconds: operations.dispatch_requested(install)
    )
    return spawned


@pytest.mark.parametrize(
    ("kind", "protocol"),
    [
        ("channel", None),
        ("release", None),
        ("rollback", None),
        ("channel", 2),
        ("release", 2),
        ("rollback", 2),
    ],
)
def test_version_switch_requests_wait_for_a_compatible_running_host_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, protocol: int | None
) -> None:
    install = _install(tmp_path)
    (install.root / "host.json").write_text(
        json.dumps({"operation_protocol": protocol}), encoding="utf-8"
    )
    monkeypatch.setattr(operations, "host_running", lambda _install: True)
    spawned = _tray_dispatches(install, monkeypatch)
    checked: list[str | None] = []

    def target(_install: Installation, *, restore_snapshot: str | None) -> Operation:
        checked.append(restore_snapshot)
        return Operation(id="upd_previous", previous_version="rel_previous")

    monkeypatch.setattr(rollback, "require_rollback_target", target)
    options = (
        {"release_version": "1.2.3"} if kind == "release" else {"rollback": kind == "rollback"}
    )
    if protocol != 2:
        with pytest.raises(ApplicationError, match="tray is still running"):
            operations.request_update(install, **options)
        assert operations.operations(install) == []
        assert spawned == checked == []
        assert not (install.root / operations.DISPATCH_REQUEST).exists()
    else:
        accepted = operations.request_update(install, **options)
        assert spawned == [accepted.id]
        assert checked == ([None] if kind == "rollback" else [])
        saved = json.loads((install.root / "operations" / f"{accepted.id}.json").read_text())
        assert saved["schema_version"] == (1 if kind == "channel" else 2)


@pytest.mark.parametrize("entry", ["repeat", "recovery"])
def test_orphan_is_not_dispatched_to_a_host_that_would_drop_recovery_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    install = _install(tmp_path)
    _running_tray(install)
    record = json.loads((install.root / "host.json").read_text())
    del record["operation_protocol"]
    (install.root / "host.json").write_text(json.dumps(record), encoding="utf-8")
    pending = Operation(id="upd_orphan", phase="activating", previous_version="rel_current")
    pending.data_snapshot = "20261025T123456Z-1234abcd"
    pending.save(install)
    with pytest.raises(ApplicationError, match="tray is still running"):
        if entry == "repeat":
            operations.request_update(install)
        else:
            operations.recover_operations(install)
    assert not (install.root / operations.DISPATCH_REQUEST).exists()
    assert load_operation(install, pending.id).data_snapshot == pending.data_snapshot


_CONFINED = ForeignJob("codex.exe", 4711, confines_children=True)


@pytest.mark.parametrize(
    "route", ["running-tray", "confined-starts-tray", "tray-itself", "breakaway-allowed"]
)
def test_update_worker_starts_outside_a_foreign_job_of_the_requester(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    install = _install(tmp_path)
    spawned = _tray_dispatches(install, monkeypatch)
    brokered: list[Path] = []
    monkeypatch.setattr(
        operations, "_start_host_outside_job", lambda target: brokered.append(target.root)
    )
    if route == "running-tray":
        _running_tray(install)
    elif route == "breakaway-allowed":
        monkeypatch.setattr(
            core_processes, "foreign_job", lambda: ForeignJob("codex.exe", 4711, False)
        )
    else:
        monkeypatch.setattr(core_processes, "foreign_job", lambda: _CONFINED)

    accepted = operations.request_update(install, host=route == "tray-itself")

    # The worker always runs; only a requester outside the tray hands it over.
    assert spawned == [accepted.id]
    assert accepted.worker_pid == 4242
    assert brokered == ([install.root] if route == "confined-starts-tray" else [])
    assert not (install.root / operations.DISPATCH_REQUEST).exists()


@pytest.mark.parametrize("confined", [False, True], ids=["unconfined", "confined"])
def test_handoff_no_tray_takes_is_settled_by_the_requester(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confined: bool
) -> None:
    install = _install(tmp_path)
    _running_tray(install)
    monkeypatch.setattr(operations, "HOST_DISPATCH_SECONDS", 0.0)
    monkeypatch.setattr(operations, "_sleep", lambda _seconds: pytest.fail("deadline passed"))
    spawned: list[str] = []
    monkeypatch.setattr(
        operations, "spawn_worker", lambda _install, operation: spawned.append(operation.id)
    )
    if confined:
        monkeypatch.setattr(core_processes, "foreign_job", lambda: _CONFINED)
        with pytest.raises(ApplicationError, match="codex.exe"):
            operations.request_update(install)
        failed = cast(Operation, operations.status(install))
        # Nothing ran: the request fails instead of a later tray running it by surprise.
        assert failed.phase == "failed"
        assert spawned == []
    else:
        # An older tray ignores the request; outside a foreign Job that is harmless.
        accepted = operations.request_update(install)
        assert spawned == [accepted.id]
    assert not (install.root / operations.DISPATCH_REQUEST).exists()


@pytest.mark.parametrize("later_request", [False, True])
def test_confined_requester_refuses_when_no_tray_can_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, later_request: bool
) -> None:
    install = _install(tmp_path)
    monkeypatch.setattr(core_processes, "foreign_job", lambda: _CONFINED)
    monkeypatch.setattr(operations, "spawn_worker", lambda *_args: pytest.fail("must not spawn"))
    dispatch = install.root / operations.DISPATCH_REQUEST
    server_record = {"schema_version": 1, "server": "restart", "request": "1" * 32}

    def refuse(_install: Installation) -> None:
        if later_request:
            # A concurrent tray consumed the update handoff before the later
            # server requester acquired the now-free dispatch slot.
            dispatch.write_text(json.dumps(server_record), encoding="utf-8")
        raise OSError("Windows Management Instrumentation refused: access denied")

    monkeypatch.setattr(operations, "_start_host_outside_job", refuse)

    with pytest.raises(ApplicationError, match="could not be started"):
        operations.request_update(install)
    assert cast(Operation, operations.status(install)).phase == "failed"
    if later_request:
        assert json.loads(dispatch.read_text(encoding="utf-8")) == server_record
    else:
        assert not dispatch.exists()


@pytest.mark.parametrize(
    ("tray", "expected"),
    [
        pytest.param("answers", {"ok": True, "message": "started", "process_id": 99}, id="answers"),
        pytest.param("fails", {"ok": False, "message": "port is occupied"}, id="fails"),
        # A tray of an older version drops the request it cannot read.
        pytest.param("older", None, id="older-tray"),
        pytest.param("silent", None, id="silent"),
        pytest.param("accepts-only", {"ok": False}, id="accepts-only"),
    ],
)
def test_server_request_returns_the_trays_answer_or_none_when_no_tray_took_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tray: str,
    expected: dict[str, object] | None,
) -> None:
    install = _install(tmp_path)
    request_file = install.root / operations.DISPATCH_REQUEST
    taken: list[operations.ServerRequest] = []

    def poll(_seconds: float) -> None:
        """One refresh of the tray while the requester waits."""

        if tray == "older":
            request_file.unlink(missing_ok=True)
            return
        if (request := operations.dispatch_requested(install)) is None:
            return
        taken.append(request)
        if tray == "answers":
            operations.answer_server_request(
                install, request, ok=True, message="started", process_id=99
            )
        elif tray == "fails":
            operations.answer_server_request(install, request, ok=False, message="port is occupied")

    monkeypatch.setattr(operations, "_sleep", poll)
    if tray == "silent":
        monkeypatch.setattr(operations, "HOST_DISPATCH_SECONDS", 0.0)
    if tray == "accepts-only":
        monkeypatch.setattr(operations, "HOST_SERVER_SECONDS", 0.0)

    answer = operations.request_server(install, "restart")

    if expected is None:
        assert answer is None
    else:
        assert answer is not None
        assert {key: answer.get(key) for key in expected} == expected
        assert [request.command for request in taken] == ["restart"]
    if tray == "accepts-only":
        assert answer is not None and "no result within" in answer["message"]
        operations.answer_server_request(install, taken[0], ok=True, message="started late")
    # Nothing is left for a later tray to run by surprise, and no result file lingers.
    assert not request_file.exists()
    assert list(install.root.glob("host-server-result-*")) == []


@pytest.mark.parametrize(
    "accepted", [True, False], ids=["unreadable-receipt", "unreadable-request"]
)
def test_server_request_never_authorizes_local_replay_on_uncertain_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, accepted: bool
) -> None:
    install = _install(tmp_path)
    request_file = install.root / operations.DISPATCH_REQUEST
    original_stat = os.stat
    original_exists = os.path.exists

    def poll(_seconds: float) -> None:
        if accepted:
            assert operations.dispatch_requested(install) is not None
            (unavailable,) = install.root.glob("host-server-result-*.json")
        else:
            unavailable = request_file

        def stat(path, *args, **kwargs) -> os.stat_result:
            if path == unavailable:
                raise PermissionError("dispatch record inaccessible")
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", stat)
        monkeypatch.setattr(
            os.path, "exists", lambda path: path != unavailable and original_exists(path)
        )

    monkeypatch.setattr(operations, "_sleep", poll)
    with pytest.raises(ApplicationError) as error:
        operations.request_server(install, "restart")
    assert "vbot server status" in str(error.value)
    monkeypatch.undo()
    assert request_file.exists() is not accepted


def test_tray_consumes_dispatch_requests_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path)
    request = install.root / operations.DISPATCH_REQUEST
    monkeypatch.setattr(operations, "spawn_worker", lambda *_args: pytest.fail("must not spawn"))
    # A request for a finished operation, or no request at all, starts nothing.
    Operation(id="upd_done", phase="completed", message="done").save(install)
    request.write_text('{"schema_version": 1, "operation": "upd_done"}', encoding="utf-8")
    operations.dispatch_requested(install)
    operations.dispatch_requested(install)
    assert not request.exists()
    # An invalid request is removed, so a tray does not fail on it every second.
    for invalid in (
        '{"schema_version": 2}',
        '{"schema_version": 1, "server": "stop", "request": "' + "a" * 32 + '"}',
        '{"schema_version": 1, "server": "start", "request": "../escape"}',
    ):
        request.write_text(invalid, encoding="utf-8")
        with pytest.raises(ApplicationError):
            operations.dispatch_requested(install)
        assert not request.exists()


def test_status_and_rollback_follow_dispatch_order_across_clock_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path)
    observer = operations.OperationObserver(install)
    monkeypatch.setattr(operations, "spawn_worker", lambda *_args: None)
    # A legacy operation, a tied timestamp and two requests after a clock reset.
    late = "2099-01-01T00:00:00+00:00"
    early = "2000-01-01T00:00:00+00:00"
    Operation(
        id="upd_legacy",
        phase="completed",
        previous_version="rel_old",
        candidate_version="rel_current",
        created_at=late,
    ).save(install)
    for target, now in [("rel_one", late), ("rel_two", early), ("rel_three", early)]:
        monkeypatch.setattr(state, "timestamp", lambda now=now: now)
        requested = operations.request_update(install, host=True)
        assert requested.created_at == now
        assert observer.latest() == requested
        requested.candidate_version = target
        (install.root / "active-version").write_text(target, encoding="ascii")
        requested.transition(install, "completed", "Activated")
        assert operations.status(install) == requested
        assert observer.latest() == requested
        assert rollback.previous_update(install) == requested


def test_observer_reports_the_newest_operation_and_rereads_only_changed_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install = _install(tmp_path)
    observer = operations.OperationObserver(install)
    assert observer.latest() is None
    Operation(
        id="upd_older", phase="completed", message="done", created_at="2026-01-01T00:00:00+00:00"
    ).save(install)
    newer = Operation(
        id="upd_newer",
        phase="preparing",
        message="Checking",
        created_at="2026-02-01T00:00:00+00:00",
    )
    newer.save(install)
    loads: list[str] = []
    load = operations.load_operation

    def counted(install: Installation, identifier: str) -> Operation:
        loads.append(identifier)
        return load(install, identifier)

    monkeypatch.setattr(operations, "load_operation", counted)

    assert cast(Operation, observer.latest()).id == "upd_newer"
    assert sorted(loads) == ["upd_newer", "upd_older"]
    loads.clear()
    assert cast(Operation, observer.latest()).phase == "preparing"
    assert loads == []

    newer.transition(install, "completed", "Updated")
    latest = cast(Operation, observer.latest())
    assert (latest.phase, latest.message) == ("completed", "Updated")
    assert loads == ["upd_newer"]

    loads.clear()
    record = install.root / "operations" / "upd_newer.json"
    previous_stat = record.stat()
    newer.message = "Checked"
    newer.save(install)
    os.utime(record, ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns))
    assert record.stat().st_size == previous_stat.st_size
    assert cast(Operation, observer.latest()).message == "Checked"
    assert loads == ["upd_newer"]

    (install.root / "operations" / "upd_broken.json").write_text("{bad", encoding="utf-8")
    with pytest.raises(ApplicationError):
        observer.latest()

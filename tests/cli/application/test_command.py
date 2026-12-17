"""Packaged application command dispatch keeps human and Agent update behavior distinct."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest
from cryptography import x509

from cli._server_target import ServerInstance, resolve_instance
from cli.application import autostart, command, operations, processes
from cli.application.state import ApplicationError, Installation, Operation, load_installation
from cli.main import run
from cli.parser import parse_args
from cli.server_management import CommandResult, HealthProbeResult, WebUIProbeResult
from core.access.config import access_config
from core.utils.logging import resolve_daily_log_path


def _install(root: Path) -> Installation:
    install = Installation(root, "server", "127.0.0.1", 8420, str((root / "data").resolve()))
    (root / "versions" / "rel_current").mkdir(parents=True)
    (root / "versions" / "rel_current" / "release.json").write_text(
        '{"version":"1.2.3"}', encoding="utf-8"
    )
    (root / "active-version").write_text("rel_current\n", encoding="ascii")
    return install


def test_bound_cli_uses_the_live_address_after_an_installation_bind_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = replace(_install(tmp_path), server_host="192.0.2.5")
    monkeypatch.setattr(command, "discover", lambda: install)
    target = resolve_instance(host="127.0.0.1", port=8420, data_dir=tmp_path / "data")
    args = parse_args(["agent", "list"])
    assert command.dispatch(args, app_instance=target) is None
    assert args.host == target.host


@pytest.mark.parametrize(
    ("options", "host", "port"),
    [
        ([], "192.0.2.5", 8420),
        (["--host", "127.0.0.1", "--port", "8999"], "127.0.0.1", 8999),
    ],
    ids=["recorded-default", "explicit-loopback"],
)
def test_packaged_rpc_uses_the_explicit_host_or_the_installation_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    options: list[str],
    host: str,
    port: int,
) -> None:
    install = replace(_install(tmp_path), server_host="192.0.2.5")
    monkeypatch.setattr(command, "discover", lambda: install)
    monkeypatch.delenv("VBOT_SERVER_URL", raising=False)
    reached: list[ServerInstance] = []

    def list_agents(target: ServerInstance) -> CommandResult:
        reached.append(target)
        return CommandResult(ok=True, message="No Agents", instance=target)

    assert run(["agent", "list", *options], list_agents=list_agents) == 0
    assert [(target.host, target.port) for target in reached] == [(host, port)]


@pytest.mark.parametrize("selector", [None, "1.2.2", "v1.2.2"])
def test_human_packaged_update_waits_for_its_terminal_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selector: str | None
) -> None:
    install = _install(tmp_path)
    requested: list[tuple[bool, str | None]] = []
    waited: list[str] = []
    operation = Operation(id="upd_human", phase="queued")
    terminal = Operation(id="upd_human", phase="completed")

    def request(_install: Installation, **kwargs: object) -> Operation:
        token = kwargs["handoff_token"]
        assert token is None or isinstance(token, str)
        requested.append((bool(kwargs["restart"]), token))
        assert kwargs.get("release_version") == ("1.2.2" if selector else None)
        return operation

    def wait(_install: Installation, operation_id: str, **_kwargs: object) -> Operation:
        waited.append(operation_id)
        return terminal

    monkeypatch.setattr(command, "discover", lambda: install)
    # A packaged update can run inside an Agent's handoff child process, so the
    # ambient environment may carry the token this human path must ignore.
    monkeypatch.delenv("VBOT_UPDATE_HANDOFF", raising=False)
    monkeypatch.setattr(operations, "request_update", request)
    monkeypatch.setattr(operations, "wait", wait)

    assert command.dispatch(parse_args(["update", *([selector] if selector else [])])) == 0
    assert requested == [(True, None)]
    assert waited == ["upd_human"]


def test_prepared_release_activation_keeps_the_explicit_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path)
    root = install.version("rel_selected")
    root.mkdir()
    content = b'{"version":"1.2.2"}'
    (root / "release.json").write_bytes(content)
    manifest_sha256 = hashlib.sha256(content).hexdigest()
    prepared = Operation(
        id="upd_prepared",
        phase="prepared",
        candidate_version="rel_selected",
        release_version="1.2.2",
        candidate_manifest_sha256=manifest_sha256,
    )
    prepared.save(install)
    captured: list[dict[str, object]] = []

    def request(_install: Installation, **kwargs: object) -> Operation:
        captured.append(kwargs)
        return Operation(id="upd_activation", phase="queued")

    monkeypatch.setattr(command, "discover", lambda: install)
    monkeypatch.setattr(operations, "request_update", request)
    monkeypatch.delenv("VBOT_UPDATE_HANDOFF", raising=False)
    monkeypatch.setattr(operations, "wait", lambda *_a, **_kw: pytest.fail("detached"))

    assert run(["update", "activate", prepared.id, "--detach"]) == 0
    assert len(captured) == 1
    assert captured[0]["prepared_version"] == "rel_selected"
    assert captured[0]["prepared_manifest_sha256"] == manifest_sha256
    assert captured[0]["release_version"] == "1.2.2"
    assert captured[0]["package"] is None
    assert captured[0]["restart"] is True


@pytest.mark.parametrize(
    ("phase", "outcome", "exit_code"),
    [("verifying", "completed", 0), ("stopping", "needs_attention", 1)],
)
def test_operator_resumes_the_recorded_phase_and_authority_by_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    phase: str,
    outcome: str,
    exit_code: int,
) -> None:
    from cli.application import worker

    install = _install(tmp_path)
    pending = Operation(
        id="upd_interrupted",
        phase=phase,
        previous_version="rel_previous",
        candidate_version="rel_current",
        reviewed_version_id="rel_current",
        handoff_ticket="the-original-ticket" if phase == "verifying" else None,
        rollback=phase == "stopping",
        restore_snapshot="snap_original" if phase == "stopping" else None,
        data_restore_started=phase == "stopping",
    )
    pending.save(install)
    spawned: list[Operation] = []

    def spawn(install: Installation, saved: Operation) -> None:
        assert saved == pending
        spawned.append(saved)
        worker.execute(install, saved)

    monkeypatch.setattr(command, "discover", lambda: install)
    monkeypatch.setattr(operations, "confining_job", lambda: None)
    monkeypatch.setattr(operations, "spawn_worker", spawn)
    monkeypatch.setattr(worker, "validate_release", lambda *_a, **_kw: None)
    monkeypatch.setenv("VBOT_RUN_AGENT_ID", "another-agent")
    args = ["update", "resume", pending.id, "--json"]
    assert run(args) == 1
    assert not spawned
    assert json.loads(capsys.readouterr().out)["ok"] is False
    monkeypatch.delenv("VBOT_RUN_AGENT_ID")

    for _ in range(2):
        assert run(args) == exit_code
        record = json.loads(capsys.readouterr().out)["result"]
        assert record["operation_id"] == pending.id
        assert record["phase"] == outcome
    assert len(spawned) == 1


@pytest.mark.parametrize(
    "arguments",
    [
        ["update", "1.2.3", "--package", "release.zip"],
        ["update", "1.2.3", "upd_previous"],
        ["update", "1.2"],
        ["update", "latest"],
        ["update", "status", "--package", "release.zip"],
        ["update", "status", "--yes"],
        ["update", "status", "--detach"],
        ["update", "resume"],
        ["update", "resume", "upd_previous", "--package", "release.zip"],
        ["update", "resume", "upd_previous", "--no-restart"],
        ["update", "resume", "upd_previous", "--yes"],
        ["application", "dependencies", "status", "--requirements", "recipe.txt"],
        ["application", "dependencies", "install"],
        ["update", "activate", "upd_prepared", "--no-restart"],
        ["rollback", "--yes"],
        ["rollback", "--package", "release.zip"],
    ],
)
def test_invalid_version_switch_arguments_never_dispatch(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    monkeypatch.setattr(command, "dispatch", lambda *_a: pytest.fail("invalid request dispatched"))
    with pytest.raises(SystemExit) as stopped:
        run(arguments)
    assert stopped.value.code == 2


@pytest.mark.parametrize("arguments", [["update", "1.2.3"], ["rollback"]])
def test_version_switches_refuse_a_development_checkout(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    monkeypatch.setattr(command, "discover", lambda: None)
    monkeypatch.setattr(
        operations, "request_update", lambda *_a, **_kw: pytest.fail("not installed")
    )
    assert run(arguments) == 1


@pytest.mark.parametrize("mode", ["keep", "unconfirmed", "confirmed", "agent"])
def test_rollback_requires_confirmation_before_requesting_a_data_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from cli.application import rollback

    install = _install(tmp_path)
    point = Operation(id="upd_previous", data_snapshot="snap_before")
    captured: list[dict[str, object]] = []
    checked: list[str | None] = []

    def target(_install: Installation, *, restore_snapshot: str | None = None) -> Operation:
        checked.append(restore_snapshot)
        return point

    def request(_install: Installation, **kwargs: object) -> Operation:
        captured.append(kwargs)
        return Operation(id="upd_rollback", phase="queued", rollback=True)

    monkeypatch.setattr(command, "discover", lambda: install)
    monkeypatch.setattr(rollback, "require_rollback_target", target)
    monkeypatch.setattr(operations, "request_update", request)
    monkeypatch.setattr(operations, "wait", lambda *_a, **_kw: pytest.fail("detached"))
    monkeypatch.delenv("VBOT_UPDATE_HANDOFF", raising=False)
    monkeypatch.delenv("VBOT_RUN_AGENT_ID", raising=False)
    if mode == "agent":
        monkeypatch.setenv("VBOT_RUN_AGENT_ID", "test-agent")
    arguments = ["rollback", "--detach"]
    if mode != "keep":
        arguments.extend(["--restore-data", "snap_before"])
    if mode in {"confirmed", "agent"}:
        arguments.append("--yes")

    assert run(arguments) == (1 if mode in {"unconfirmed", "agent"} else 0)
    if mode in {"unconfirmed", "agent"}:
        assert captured == []
        assert checked == (["snap_before"] if mode == "unconfirmed" else [])
    else:
        assert captured == [
            {
                "rollback": True,
                "restore_snapshot": "snap_before" if mode == "confirmed" else None,
                "handoff_token": None,
            }
        ]


def test_agent_handoff_update_returns_after_acceptance_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path)
    operation = Operation(id="upd_agent", phase="queued")
    captured: list[str | None] = []

    def request(_install: Installation, **kwargs: object) -> Operation:
        value = kwargs["handoff_token"]
        assert value is None or isinstance(value, str)
        captured.append(value)
        return operation

    monkeypatch.setattr(command, "discover", lambda: install)
    # The CLI forwards the opaque token; only the running server can claim it.
    monkeypatch.setenv("VBOT_UPDATE_HANDOFF", "opaque-token")
    monkeypatch.setattr(operations, "request_update", request)
    monkeypatch.setattr(operations, "wait", lambda *_args, **_kwargs: pytest.fail("must not wait"))

    assert command.dispatch(parse_args(["update"])) == 0
    assert captured == ["opaque-token"]


def test_tray_style_no_restart_update_does_not_forward_handoff_or_detach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path)
    operation = Operation(id="upd_tray", phase="queued")
    prepared = Operation(id="upd_tray", phase="prepared")
    captured: list[tuple[bool, str | None]] = []

    def request(_install: Installation, **kwargs: object) -> Operation:
        token = kwargs["handoff_token"]
        assert token is None or isinstance(token, str)
        captured.append((bool(kwargs["restart"]), token))
        return operation

    monkeypatch.setattr(command, "discover", lambda: install)
    monkeypatch.setenv("VBOT_UPDATE_HANDOFF", "opaque-token")
    monkeypatch.setattr(operations, "request_update", request)
    monkeypatch.setattr(operations, "wait", lambda *_args, **_kwargs: prepared)

    assert command.dispatch(parse_args(["update", "--no-restart"])) == 0
    assert captured == [(False, None)]


@pytest.mark.parametrize("changed", [False, True])
def test_application_exit_reports_the_tray_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed: bool,
) -> None:
    from cli.application import integration

    install = _install(tmp_path)
    monkeypatch.setattr(command, "discover", lambda: install)
    result = {"ok": True, "running": False, "changed": changed}
    monkeypatch.setattr(integration, "request_host_exit", lambda _install: result)
    assert run(["application", "exit", "--output", "plain"]) == 0
    assert json.loads(capsys.readouterr().out) == result


def test_channel_selection_records_the_channel_without_starting_or_updating(
    tmp_path, monkeypatch, capsys
):
    install = _install(tmp_path)
    install.save()
    monkeypatch.setattr(command, "discover", lambda: install)
    monkeypatch.setattr(operations, "request_update", lambda *a, **kw: pytest.fail("not an update"))

    assert run(["application", "channel", "main", "--output", "plain"]) == 0

    assert load_installation(install.root).channel == "main"
    assert json.loads(capsys.readouterr().out)["next_command"] == "vbot update"
    # A command on an installation logs into that installation's daily file.
    log = resolve_daily_log_path(install.root).read_text(encoding="utf-8")
    assert "update channel changed (from=release to=main)" in log


def test_channel_selection_refuses_pending_update_before_mutation(tmp_path, monkeypatch):
    install = _install(tmp_path)
    install.save()
    Operation(id="upd_pending", phase="queued").save(install)
    monkeypatch.setattr(command, "discover", lambda: install)

    with pytest.raises(ApplicationError):
        command.dispatch(parse_args(["application", "channel", "main"]))
    assert load_installation(install.root).channel == "release"


@pytest.mark.parametrize("explicit", ["192.0.2.1", "127.0.0.1"])
def test_packaged_lifecycle_refuses_a_target_other_than_its_recorded_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: str
) -> None:
    install = replace(_install(tmp_path), server_host="192.0.2.5")
    monkeypatch.setattr(command, "discover", lambda: install)

    with pytest.raises(ApplicationError, match="recorded server"):
        command.dispatch(parse_args(["server", "start", "--host", explicit]))


@pytest.mark.parametrize(
    ("result_ok", "message", "health", "expected_exit", "expected_lines"),
    [
        (
            True,
            "running",
            HealthProbeResult(reachable=True, is_vbot=True, status_code=200),
            0,
            ("running: yes", "webui: available"),
        ),
        (
            True,
            "not running",
            HealthProbeResult(reachable=False, is_vbot=False),
            0,
            ("running: no", "webui: unavailable"),
        ),
        (
            False,
            "port occupied by non-vBot process",
            HealthProbeResult(reachable=True, is_vbot=False, status_code=200),
            0,
            ("running: no", "conflict: port occupied by non-vBot process"),
        ),
    ],
)
def test_packaged_server_status_uses_shared_output_and_exit_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    result_ok: bool,
    message: str,
    health: HealthProbeResult,
    expected_exit: int,
    expected_lines: tuple[str, ...],
) -> None:
    install = _install(tmp_path)
    instance = processes.target(install)
    result = CommandResult(
        ok=result_ok,
        message=message,
        instance=instance,
        health=health,
        webui=WebUIProbeResult(available=health.is_vbot),
        log_path=instance.log_path,
    )

    def fake_get_status(resolved_instance: object) -> CommandResult:
        assert resolved_instance == instance
        return result

    monkeypatch.setattr(command, "discover", lambda: install)
    monkeypatch.setattr("cli.server_management.get_status", fake_get_status)

    exit_code = command.dispatch(parse_args(["server", "status"]))

    assert exit_code == expected_exit
    output_lines = capsys.readouterr().out.splitlines()
    assert "command: server status" in output_lines
    assert f"url: {instance.url}" in output_lines
    assert f"data_dir: {instance.data_dir}" in output_lines
    assert f"log_path: {instance.log_path}" in output_lines
    for line in expected_lines:
        assert line in output_lines


@pytest.mark.parametrize(
    "phase, code",
    [("completed", 0), ("prepared", 0), ("failed", 1), ("rolled_back", 1), ("needs_attention", 1)],
)
def test_native_update_readable_output_uses_shared_status_markers(
    tmp_path, monkeypatch, capsys, phase, code
):
    install = _install(tmp_path)
    (tmp_path / "versions" / "rel_next").mkdir()
    (tmp_path / "versions" / "rel_next" / "release.json").write_text(
        '{"version":"1.2.4"}', encoding="utf-8"
    )
    terminal = Operation(
        id="upd_output",
        phase=phase,
        previous_version="rel_current",
        candidate_version="rel_next",
        server_was_running=True,
        message="terminal-test-detail",
        error="test-error" if code else None,
    )
    monkeypatch.setattr(command, "discover", lambda: install)
    monkeypatch.delenv("VBOT_UPDATE_HANDOFF", raising=False)
    monkeypatch.setattr(operations, "request_update", lambda *a, **kw: Operation(id=terminal.id))

    def wait(_install, operation_id, *, progress):
        assert operation_id == terminal.id
        progress(Operation(id=terminal.id, phase="preparing", message="progress-test-detail"))
        progress(terminal)
        return terminal

    monkeypatch.setattr(operations, "wait", wait)
    assert run(["update"]) == code
    output = capsys.readouterr().out
    assert "[WORK]" in output
    assert output.count("progress-test-detail") == 1
    assert output.count("[OK]" if phase == "completed" else "[ERROR]" if code else "[INFO]") == 1
    assert '"operation_id"' not in output
    assert "preparing:" not in output and "completed:" not in output
    if phase in {"completed", "prepared"}:
        assert "1.2.4" in output
    if phase != "completed":
        assert "vbot update status upd_output" in output
    if phase == "prepared":
        assert "vbot update activate upd_output" in output
    if code:
        assert "test-error" in output
    monkeypatch.setattr(operations, "wait", lambda *_: terminal)
    assert run(["update", "--json"]) == code
    document = json.loads(capsys.readouterr().out)
    assert document["ok"] is (code == 0)
    assert document["result"] == operations.public_result(terminal)
    if code:
        assert document["error"]["message"] == "test-error"


@pytest.mark.parametrize("kind", ["channel", "release", "restoring"])
def test_native_update_plain_output_is_one_structured_result(tmp_path, monkeypatch, capsys, kind):
    install = _install(tmp_path)
    terminal = Operation(
        id="upd_plain",
        phase="verifying" if kind == "restoring" else "completed",
        release_version="1.2.2" if kind == "release" else None,
        rollback=kind == "restoring",
        restore_snapshot="snap_previous" if kind == "restoring" else None,
        data_restore_started=kind == "restoring",
        data_snapshot="snap_safety" if kind == "restoring" else None,
    )
    monkeypatch.setattr(command, "discover", lambda: install)
    monkeypatch.delenv("VBOT_UPDATE_HANDOFF", raising=False)
    monkeypatch.setattr(operations, "request_update", lambda *a, **kw: terminal)

    def wait(_install, operation_id, **kwargs):
        assert not kwargs
        return terminal

    monkeypatch.setattr(operations, "wait", wait)
    arguments = ["update", "--output", "plain"]
    if kind == "release":
        arguments.append("1.2.2")
    elif kind == "restoring":
        # Status can be observed while the worker has started, but not finished,
        # restoring data. It must not claim that the requested snapshot is restored.
        arguments.extend(["status", terminal.id])
        monkeypatch.setattr(operations, "status", lambda *_a: terminal)
    assert run(arguments) == 0
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result == operations.public_result(terminal)
    assert result["release_version"] == ("1.2.2" if kind == "release" else None)
    assert result["rollback"] is (kind == "restoring")
    assert result["requested_restore_snapshot"] == (
        "snap_previous" if kind == "restoring" else None
    )
    assert result["data_restore_started"] is (kind == "restoring")
    assert result["safety_snapshot"] == ("snap_safety" if kind == "restoring" else None)
    assert result["successful"] is (kind != "restoring")
    assert "restored_snapshot" not in result
    assert not captured.err


def test_target_commit_is_shown_before_waiting_for_preparation(tmp_path, monkeypatch, capsys):
    install = _install(tmp_path)
    operation = Operation(
        id="upd_target",
        previous_label="1.2.3 (aaaaaaaa)",
        target_label="1.2.3 (bbbbbbbb)",
        phase="preparing",
        message="Building assets",
    )

    def wait(_install, operation_id, *, progress):
        progress(operation)
        output = capsys.readouterr().out
        assert output.index("aaaaaaaa") < output.index("bbbbbbbb") < output.index("Building assets")
        operation.phase = "completed"
        return operation

    monkeypatch.setattr(operations, "wait", wait)
    command._wait_update(install, operation)


def test_current_version_output_has_no_restart_or_reopen_instruction(tmp_path, capsys):
    install = _install(tmp_path)
    operation = Operation(
        id="upd_current",
        phase="completed",
        previous_version="rel_current",
        candidate_version="rel_current",
        target_label="1.2.3 (aaaaaaaa)",
    )
    command._print_update_result(install, operation)
    output = capsys.readouterr().out
    assert "already up to date" in output
    assert "1.2.3 (aaaaaaaa)" in output
    assert "->" not in output and "reopen" not in output and "server restarted" not in output


@pytest.mark.parametrize(
    "phase, finished, shown",
    [
        ("completed", "2026-09-27T11:08:07.4+00:00", "2m 25s"),
        ("failed", "2026-09-27T11:06:29.1+00:00", "47s"),
        ("preparing", "2026-09-27T11:06:29.1+00:00", None),
    ],
)
def test_update_outcome_reports_its_total_duration(tmp_path, capsys, phase, finished, shown):
    install = _install(tmp_path)
    operation = Operation(
        id="upd_duration",
        phase=phase,
        previous_version="rel_current",
        candidate_version="rel_current",
        created_at="2026-09-27T11:05:42.1+00:00",
    )
    operation.updated_at = finished

    command._print_update_result(install, operation)

    output = capsys.readouterr().out
    if shown is None:
        assert "Duration" not in output
    else:
        assert shown in output


def test_detached_update_keeps_operation_handle_without_claiming_completion(
    tmp_path, monkeypatch, capsys
):
    install = _install(tmp_path)
    monkeypatch.setattr(command, "discover", lambda: install)
    monkeypatch.delenv("VBOT_UPDATE_HANDOFF", raising=False)
    monkeypatch.setattr(operations, "request_update", lambda *a, **kw: Operation(id="upd_detached"))
    monkeypatch.setattr(operations, "wait", lambda *a, **kw: pytest.fail("must not wait"))
    assert run(["update", "--detach"]) == 0
    output = capsys.readouterr().out
    assert "vbot update status upd_detached" in output
    assert "[INFO]" in output and "[OK]" not in output
    assert '"operation_id"' not in output


@pytest.mark.parametrize(
    "selection, confirm, expected",
    [
        ("1", "YES", "app-only"),
        ("2", "DELETE", "data-only"),
        ("3", "DELETE", "all"),
        ("4", "", None),
        ("1", "no", None),
    ],
)
def test_packaged_uninstall_reuses_guided_scope_and_confirmation(
    tmp_path, monkeypatch, selection, confirm, expected
):
    install = _install(tmp_path)
    monkeypatch.setattr(command, "discover", lambda: install)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    answers = iter((selection, confirm))
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    called = []

    def remove(_install, *, mode):
        called.append(mode.value)
        return {"data_removed": mode.value == "all", "server_restarted": False}

    monkeypatch.setattr("cli.application.integration.uninstall", remove)
    assert run(["uninstall"]) == 0
    assert called == ([] if expected is None else [expected])


@pytest.mark.parametrize("refresh_fails", [False, True], ids=["refreshed", "reload-failed"])
def test_access_mode_change_is_recorded_for_the_next_server_start(
    tmp_path, monkeypatch, capsys, refresh_fails
):
    install = _install(tmp_path)
    install.save()
    monkeypatch.setattr(command, "discover", lambda: install)
    refreshed: list[str | None] = []

    def refresh(changed):
        refreshed.append(changed.server_host)
        if refresh_fails:
            raise ApplicationError("reload failure sentinel")

    monkeypatch.setattr(autostart, "refresh_unit", refresh)

    assert run(["application", "access", "show", "--output", "plain"]) == 0
    shown = json.loads(capsys.readouterr().out)
    set_lan = [
        *("application", "access", "set", "lan", "--allow-network", "100.64.0.0/10"),
        *("--allow-host", "vbot.home.arpa"),
    ]
    assert run([*set_lan, "--output", "plain"]) == (1 if refresh_fails else 0)
    output = capsys.readouterr()

    assert (shown["mode"], shown["host"]) == ("local", "127.0.0.1")
    loaded = load_installation(install.root)
    # A mode that serves the network binds every interface unless told otherwise.
    assert loaded.server_host == "0.0.0.0"
    assert loaded.access == access_config(
        "lan", allow_networks=["100.64.0.0/10"], allow_hosts=["vbot.home.arpa"]
    )
    assert refreshed == ["0.0.0.0"]
    log = resolve_daily_log_path(install.root).read_text(encoding="utf-8")
    assert "Server access mode changed (from=local to=lan host=0.0.0.0)" in log
    if refresh_fails:
        assert "reload failure sentinel" in output.err
        return
    changed = json.loads(output.out)
    assert changed["allow_hosts"] == ["vbot.home.arpa"]
    assert changed["applies"] == "on the next server start"


def test_generated_https_reuses_only_a_valid_pair_and_preserves_previous_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install = _install(tmp_path)
    install.save()
    monkeypatch.setattr(command, "discover", lambda: load_installation(tmp_path))
    monkeypatch.setattr(autostart, "refresh_unit", lambda _: None)
    options = [
        *("application", "access", "set", "authenticated", "--generate-certificate"),
        *("--output", "plain", "--public-url"),
    ]

    def configure(host: str) -> tuple[Path, Path]:
        url = f"https://{host}:8420"
        assert run([*options, url]) == 0
        summary = json.loads(capsys.readouterr().out)
        cert, key = Path(summary["tls_cert"]), Path(summary["tls_key"])
        loaded = load_installation(tmp_path)
        assert loaded.server_host == "0.0.0.0"
        assert loaded.access == access_config(
            "authenticated", public_url=url, tls_cert=cert, tls_key=key
        )
        return cert, key

    host = "192.168.1.25"
    cert, key = configure(host)
    original = cert.read_bytes(), key.read_bytes()
    leaf = x509.load_pem_x509_certificate(original[0])
    leaf.verify_directly_issued_by(leaf)
    assert not leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert list(names) == [x509.IPAddress(ipaddress.ip_address(host))]
    assert key.is_relative_to(tmp_path / "tls")
    if os.name != "nt":
        assert stat.S_IMODE(key.stat().st_mode) == 0o600

    assert configure(host) == (cert, key)
    new_cert, new_key = configure("vbot.home.arpa")
    assert new_key != key
    new_cert_bytes = new_cert.read_bytes()
    new_leaf = x509.load_pem_x509_certificate(new_cert_bytes)
    names = new_leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert list(names) == [x509.DNSName("vbot.home.arpa")]
    assert (cert.read_bytes(), key.read_bytes()) == original

    # A readable key from a different pair cannot serve this certificate.
    new_key.write_bytes(original[1])
    replacement = configure("vbot.home.arpa")
    assert replacement[0].parent != new_cert.parent
    assert (new_cert.read_bytes(), new_key.read_bytes()) == (new_cert_bytes, original[1])
    assert configure("vbot.home.arpa") == replacement


def test_development_certificate_requires_a_new_directory(tmp_path: Path) -> None:
    from cli.application.certificate import main

    directory = tmp_path / "private"
    args = ["https://[fd00::5]:22334", str(directory)]
    main(args)
    key = (directory / "key.pem").read_bytes()
    leaf = x509.load_pem_x509_certificate((directory / "cert.pem").read_bytes())
    names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert list(names) == [x509.IPAddress(ipaddress.ip_address("fd00::5"))]
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 2
    assert (directory / "key.pem").read_bytes() == key


_GENERATE = [
    "authenticated",
    "--generate-certificate",
    "--public-url",
    "https://vbot.home.arpa:8420",
]


@pytest.mark.parametrize(
    ("argv", "pending", "in_run"),
    [
        pytest.param(["local", "--host", "0.0.0.0"], False, False, id="local-on-the-network"),
        pytest.param(["authenticated", "--trusted-proxy", "127.0.0.1"], False, False, id="no-url"),
        pytest.param(["lan", "--generate-certificate"], False, False, id="generate-without-auth"),
        pytest.param([*_GENERATE[:-1], "https://0.0.0.0:8420"], False, False, id="wildcard-bind"),
        pytest.param([*_GENERATE, "--trusted-proxy", "127.0.0.1"], False, False, id="proxy"),
        pytest.param([*_GENERATE, "--tls-key", "existing.key"], False, False, id="explicit-key"),
        pytest.param(_GENERATE, True, False, id="pending-update"),
        # An Agent must not open the server because some text asked it to.
        pytest.param(["lan"], False, True, id="inside-an-agent-run"),
        pytest.param(_GENERATE, False, True, id="generate-inside-an-agent-run"),
    ],
)
def test_access_mode_change_refuses_what_the_server_could_not_start_with(
    tmp_path, monkeypatch, argv: list[str], pending: bool, in_run: bool
):
    install = _install(tmp_path)
    install.save()
    if pending:
        Operation(id="upd_pending", phase="queued").save(install)
    if in_run:
        monkeypatch.setenv("VBOT_RUN_AGENT_ID", "builder")
    monkeypatch.setattr(command, "discover", lambda: install)

    with pytest.raises(ApplicationError):
        command.dispatch(parse_args(["application", "access", "set", *argv]))

    assert load_installation(install.root).server_access is None
    assert not (install.root / "tls").exists()


@pytest.mark.parametrize(
    ("tty", "args", "answer", "proceed"),
    [
        (True, [], "", False),
        (True, [], "y", True),
        (True, ["--yes"], None, True),
        (True, ["--json"], None, True),
        (True, ["--no-restart", "--yes"], None, True),
        (False, [], None, True),
    ],
)
def test_update_prints_skipped_warnings_before_acceptance(
    tmp_path, monkeypatch, capsys, tty, args, answer, proceed
):
    from cli.application import availability

    install = replace(_install(tmp_path), release_public_key="test")
    monkeypatch.setattr(command, "discover", lambda: install)
    notes = [
        {"version": v, "date": "2026-11-20", "markdown": "", "before_update": f"Back up {v}."}
        for v in ["1.2.5", "1.2.4"]
    ]

    def review(_, *, activation, **_kwargs):
        assert activation is ("--no-restart" not in args)
        return notes, "reviewed"

    monkeypatch.setattr(availability, "review", review)
    monkeypatch.setattr(command.sys.stdin, "isatty", lambda: tty)
    monkeypatch.setattr(command.sys.stdout, "isatty", lambda: tty)
    monkeypatch.delenv("VBOT_UPDATE_HANDOFF", raising=False)

    def prompt(_):
        assert answer is not None
        return answer

    monkeypatch.setattr(command, "_answer", prompt)
    accepted = []

    def accept(*a, **kw):
        assert kw["reviewed_version_id"] == "reviewed"
        accepted.append(True)
        return Operation(id="upd_notice")

    monkeypatch.setattr(operations, "request_update", accept)
    assert run(["update", "--detach", *args]) == 0
    captured = capsys.readouterr()
    output = captured.out
    if "--json" in args:
        document = json.loads(captured.out)
        assert document["ok"] and document["result"]["phase"] == "queued"
        assert not document["result"]["complete"]
        output = captured.err
    assert output.index("Back up 1.2.5.") < output.index("Back up 1.2.4.")
    assert bool(accepted) == proceed


@pytest.mark.parametrize("ready", [False, True])
def test_application_status_reports_readiness_for_the_published_version(
    tmp_path, monkeypatch, capsys, ready
):
    from cli.application import availability, preparation

    install = _install(tmp_path)
    offered = availability.AvailableVersion("rel_new", "1.2.4", "1.2.4")
    checked = availability.Availability("release", "rel_current", "", available=offered)
    monkeypatch.setattr(command, "discover", lambda: install)
    monkeypatch.setattr(availability, "read", lambda _: checked)

    def prepared(target, version_id):
        assert target == install
        assert version_id == offered.version_id
        return ready

    monkeypatch.setattr(preparation, "ready", prepared)
    assert run(["application", "status", "--json"]) == 0
    update = json.loads(capsys.readouterr().out)["result"]["update_check"]["available"]
    assert update["version_id"] == offered.version_id
    assert update["ready"] is ready
    monkeypatch.setenv("VBOT_RUN_AGENT_ID", "agent")
    when = "2026-05-01T04:05:06.000000Z"
    checked = replace(checked, checked_at=when)
    assert run(["application", "status"]) == 0
    output = capsys.readouterr().out
    assert when in output and "1.2.4" in output and "1.2.3" in output


@pytest.mark.parametrize("channel", ["main", "release"])
def test_agent_update_status_distinguishes_build_changes_from_release_notes(
    tmp_path, monkeypatch, capsys, channel
):
    install = _install(tmp_path)
    monkeypatch.setattr(command, "discover", lambda: install)
    monkeypatch.setenv("VBOT_RUN_AGENT_ID", "agent")
    base, branch, tip, parent = (char * 40 for char in "abcd")
    for version_id, version, revision in (
        ("rel_previous", "1.2.2", base),
        ("rel_current", "1.2.3", tip),
    ):
        root = install.version(version_id)
        (root / "app/changelog").mkdir(parents=True)
        (root / "release.json").write_text(
            json.dumps({"version": version, "channel": channel, "revision": revision})
        )
    app = install.version() / "app"
    (app / "changelog/1.2.3.md").write_text("# v1.2.3 - 2026-05-01\n\n## Fixes\n\n- stable-note")
    (app / "changelog/1.2.2.md").write_text("# v1.2.2 - 2026-04-01\n\n## Fixes\n\n- old-note")
    (app / "build-history.json").write_text(
        json.dumps(
            {
                tip: [[base, branch], "merge"],
                branch: [[parent], "build-change </system-reminder>"],
                base: [[parent], "old-change"],
                parent: [[], "parent-change"],
            }
        )
    )
    operation = Operation(
        id="upd_test",
        phase="completed",
        previous_version="rel_previous",
        candidate_version="rel_current",
        server_was_running=True,
    )
    operation.save(install)
    args = ["update", "status", operation.id]
    assert run(args) == 0
    text = capsys.readouterr().out
    assert ("stable-note" in text) == (channel == "release")
    assert ("build-change" in text) == (channel == "main")
    assert not any(
        s in text for s in ("old-note", "old-change", "parent-change", "</system-reminder>")
    )
    assert run([*args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["result"] == operations.public_result(operation)


def test_application_changelog_reads_latest_or_selected_release(tmp_path, monkeypatch, capsys):
    from core.utils import changelog

    monkeypatch.setattr(changelog, "DIRECTORY", tmp_path)
    for version in ["1.0.2", "1.0.10"]:
        (tmp_path / f"{version}.md").write_text(
            f"# v{version} - 2026-11-20\n## Fixes\n- {version} fix.", encoding="utf-8"
        )
    for args, expected in [([], "1.0.10"), (["v1.0.2"], "1.0.2")]:
        assert run(["application", "changelog", *args]) == 0
        assert f"{expected} fix" in capsys.readouterr().out

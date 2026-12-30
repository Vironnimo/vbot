"""Durable packaged-install records reject malformed or ambiguous facts."""

from __future__ import annotations

import errno
import json
import os
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from cli.application import state
from cli.application.state import (
    ApplicationError,
    Installation,
    Operation,
    discover,
    exclusive,
    load_installation,
    load_operation,
)
from core.access.config import access_config
from core.utils import atomic


def _server_install(root: Path) -> Installation:
    return Installation(root, "server", "127.0.0.1", 8420, str((root / "data").resolve()))


def test_desktop_client_round_trip_has_no_server_data(tmp_path: Path):
    install = Installation(tmp_path, "desktop-client", None, None, None)
    install.save()

    loaded = load_installation(tmp_path)
    assert loaded.install_shape == "desktop-client"
    assert loaded.owns_server is False
    assert (loaded.server_host, loaded.server_port, loaded.server_data_directory) == (
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    "content",
    [
        b"{broken",
        b"[]",
        b"\xff",
        pytest.param(
            b'{"future":' + b"9" * (sys.get_int_max_str_digits() + 1) + b"}",
            marks=pytest.mark.skipif(
                sys.get_int_max_str_digits() == 0, reason="integer decoder limit disabled"
            ),
            id="decoder-limit",
        ),
        None,
    ],
)
def test_installation_save_preserves_unreadable_existing_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes | None
):
    install = _server_install(tmp_path)
    install.save()
    path = tmp_path / "application.json"
    if content is not None:
        path.write_bytes(content)
    else:
        read_text = Path.read_text

        def denied_read(target: Path, *args, **kwargs):
            if target == path:
                raise PermissionError("unavailable installation record")
            return read_text(target, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", denied_read)
    original = path.read_bytes()

    with pytest.raises(ApplicationError):
        replace(install, release_url=state.CHANNEL_URLS["main"]).save()

    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "payload",
    [
        {"schema_version": 2, "install_shape": "desktop-client"},
        {
            "schema_version": 1,
            "install_shape": "desktop-client",
            "server_host": "127.0.0.1",
            "server_port": 8420,
            "server_data_directory": "C:/data",
        },
        {
            "schema_version": 1,
            "install_shape": "server",
            "server_host": "127.0.0.1",
            "server_port": True,
            "server_data_directory": "relative-data",
        },
        # Every installer records the channel URL and the release signing key.
        {
            "schema_version": 1,
            "install_shape": "desktop-client",
            "release_url": state.CHANNEL_URLS["release"],
        },
        {
            "schema_version": 1,
            "install_shape": "desktop-client",
            "release_url": "https://example.invalid/releases/latest",
            "release_public_key": "",
        },
    ],
    ids=["schema", "client_target", "server_target", "no_key", "unknown_channel"],
)
def test_installation_rejects_malformed_schema_and_targets(
    tmp_path: Path, payload: dict[str, object]
):
    (tmp_path / "application.json").write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ApplicationError):
        load_installation(tmp_path)


def test_active_version_cannot_escape_versions_directory(tmp_path: Path):
    install = _server_install(tmp_path)
    install.save()
    (tmp_path / "active-version").write_text("../outside\n", encoding="ascii")

    with pytest.raises(ApplicationError):
        install.version()


@pytest.mark.parametrize(
    "replace_overlap",
    [
        None,
        pytest.param(
            "record",
            marks=pytest.mark.skipif(os.name != "nt", reason="Windows replace read overlap"),
        ),
        pytest.param(
            "details",
            marks=pytest.mark.skipif(os.name != "nt", reason="Windows replace read overlap"),
        ),
    ],
)
def test_operation_round_trip_and_invalid_phase_or_boolean_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace_overlap: str | None
):
    install = _server_install(tmp_path)
    install.save()
    operation = Operation(id="upd_example", previous_version="rel_old", candidate_version="rel_new")
    operation.save(install)

    if replace_overlap is not None:
        path = tmp_path / "operations" / f"{operation.id}.json"
        if replace_overlap == "details":
            path = path.parent / "details" / path.name
        original_read = Path.read_text

        def interrupted_read(target: Path, *args, **kwargs):
            if target == path:
                monkeypatch.setattr(Path, "read_text", original_read)
                raise PermissionError("record is being replaced")
            return original_read(target, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", interrupted_read)
        monkeypatch.setattr(atomic, "_sleep", lambda _delay: None)

    assert load_operation(install, operation.id) == operation
    path = tmp_path / "operations" / f"{operation.id}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["phase"] = "invented"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ApplicationError, match="phase"):
        load_operation(install, operation.id)

    payload["phase"] = "queued"
    payload["restart"] = 1
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ApplicationError, match="policy"):
        load_operation(install, operation.id)


@pytest.mark.parametrize(
    ("kind", "invalid"),
    [
        ("ordinary", None),
        ("ordinary", ("order_at", "later")),
        ("release", None),
        ("rollback", None),
        ("release", ("release_version", "main")),
        ("release", ("release_version", ["1.2.3"])),
        ("rollback", ("rollback", 1)),
        ("rollback", ("data_restore_started", "true")),
        ("rollback", ("rollback_source", "../outside")),
        ("rollback", ("restore_snapshot", "../outside")),
        ("rollback", ("data_snapshot", "../outside")),
    ],
)
def test_operation_details_round_trip_with_the_established_root_fields(tmp_path, kind, invalid):
    install = _server_install(tmp_path)
    operation = Operation(
        id="upd_labels",
        reviewed_version_id="rel_reviewed" if kind == "ordinary" else None,
        previous_label="1.0 (aaaaaaaa)",
        target_label="1.1 (bbbbbbbb)",
        release_version="1.2.3" if kind == "release" else None,
        rollback=kind == "rollback",
        rollback_source="upd_previous" if kind == "rollback" else None,
        restore_snapshot="snap_before" if kind == "rollback" else None,
        data_snapshot="snap_current",
        data_restore_started=kind == "rollback",
    )
    operation.save(install)
    saved = json.loads((tmp_path / "operations" / "upd_labels.json").read_text(encoding="utf-8"))
    assert saved["schema_version"] == (1 if kind == "ordinary" else 2)
    assert (
        not {
            "previous_label",
            "target_label",
            "release_version",
            "rollback",
            "rollback_source",
            "restore_snapshot",
            "data_snapshot",
            "data_restore_started",
        }
        & saved.keys()
    )
    assert load_operation(install, operation.id) == operation
    assert len(state.operations(install)) == 1
    if invalid is not None:
        details = tmp_path / "operations/details/upd_labels.json"
        payload = json.loads(details.read_text(encoding="utf-8"))
        name, value = invalid
        payload[name] = value
        details.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(ApplicationError):
            load_operation(install, operation.id)


@pytest.mark.parametrize("unavailable", ["missing", "denied", "incomplete"])
def test_unavailable_operation_details_never_change_the_requested_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unavailable: str
) -> None:
    install = _server_install(tmp_path)
    operation = Operation(
        id="upd_restore",
        rollback=True,
        rollback_source="upd_previous",
        restore_snapshot="snap_before",
    )
    operation.save(install)
    details = tmp_path / "operations/details/upd_restore.json"
    if unavailable == "missing":
        details.unlink()
    elif unavailable == "incomplete":
        details.write_text("{}", encoding="utf-8")
    else:
        original_read = Path.read_text

        def denied(path: Path, *args, **kwargs):
            if path == details:
                raise PermissionError("operation details are unavailable")
            return original_read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", denied)
    with pytest.raises(ApplicationError):
        load_operation(install, operation.id)


@pytest.mark.parametrize(
    ("supported", "phase", "details"),
    [
        (False, "completed", "missing"),
        (False, "completed", "labels"),
        (True, "queued", "missing"),
        (True, "preparing", "missing"),
        (True, "completed", "missing"),
        (True, "completed", "labels"),
    ],
)
def test_protocol_one_preserves_legacy_upgrades_but_requires_supported_switch_details(
    tmp_path: Path, supported: bool, phase: str, details: str
) -> None:
    install = _server_install(tmp_path)
    previous = install.version("rel_previous")
    previous.mkdir(parents=True)
    (previous / "release.json").write_text(
        json.dumps({"version_switch_protocol": 1} if supported else {}), encoding="utf-8"
    )
    operation = Operation(id="upd_historical", phase=phase, previous_version="rel_previous")
    operation.save(install)
    path = tmp_path / "operations/upd_historical.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    sidecar = tmp_path / "operations/details/upd_historical.json"
    if details == "missing":
        sidecar.unlink()
    else:
        sidecar.write_text('{"previous_label": null, "target_label": null}', encoding="utf-8")

    if supported and phase != "queued":
        with pytest.raises(ApplicationError):
            load_operation(install, operation.id)
    else:
        assert load_operation(install, operation.id) == operation


def test_lock_io_failure_is_reported_immediately(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    failure = OSError(errno.EIO, "test lock storage failure")

    def fail(_descriptor: int) -> None:
        raise failure

    monkeypatch.setattr(state, "acquire_file_lock", fail)
    monkeypatch.setattr(state.time, "sleep", lambda _: pytest.fail("retried an I/O failure"))
    with pytest.raises(OSError) as raised, exclusive(tmp_path, timeout=5):
        pytest.fail("acquired a broken lock")
    assert raised.value is failure


def test_os_lock_rejects_an_overlapping_operation(tmp_path: Path):
    entered = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with exclusive(tmp_path):
            entered.set()
            release.wait(2)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert entered.wait(2)
    try:
        with (
            pytest.raises(ApplicationError, match="Another application operation"),
            exclusive(tmp_path),
        ):
            pass
    finally:
        release.set()
        holder.join(timeout=2)
    assert not holder.is_alive()


def test_discovery_does_not_treat_the_shell_cwd_as_an_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _server_install(tmp_path).save()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("VBOT_INSTALL_ROOT", raising=False)

    assert discover() is None
    assert os.getcwd() == str(tmp_path)
    explicit = state.discover(tmp_path)
    assert explicit is not None
    assert explicit.root == tmp_path


def test_discovery_ignores_an_installation_ancestor_of_development_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install_root = tmp_path / "packaged"
    _server_install(install_root).save()
    source_module = install_root / "development" / "source" / "cli" / "application" / "state.py"
    source_module.parent.mkdir(parents=True)
    source_module.write_text("", encoding="utf-8")
    monkeypatch.setattr(state, "__file__", str(source_module))
    monkeypatch.delenv("VBOT_INSTALL_ROOT", raising=False)

    assert state.discover() is None


def test_source_discovery_ignores_inherited_native_install_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install_root = tmp_path / "packaged"
    _server_install(install_root).save()
    source_module = tmp_path / "checkout" / "cli" / "application" / "state.py"
    source_module.parent.mkdir(parents=True)
    source_module.write_text("", encoding="utf-8")
    monkeypatch.setattr(state, "__file__", str(source_module))
    monkeypatch.setenv("VBOT_INSTALL_ROOT", str(install_root))

    assert state.discover() is None


def test_packaged_module_uses_its_recorded_install_over_foreign_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    own_root = tmp_path / "own"
    foreign_root = tmp_path / "foreign"
    _server_install(own_root).save()
    _server_install(foreign_root).save()
    source_module = (
        own_root / "versions" / "rel_current" / "app" / "cli" / "application" / "state.py"
    )
    source_module.parent.mkdir(parents=True)
    source_module.write_text("", encoding="utf-8")
    monkeypatch.setattr(state, "__file__", str(source_module))
    monkeypatch.setenv("VBOT_INSTALL_ROOT", str(foreign_root))

    discovered = state.discover()

    assert discovered is not None
    assert discovered.root == own_root


@pytest.mark.parametrize("unavailable", [False, True])
def test_native_bootstrap_uses_its_recorded_install_over_foreign_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unavailable: bool
):
    own_root = tmp_path / "own"
    foreign_root = tmp_path / "foreign"
    _server_install(own_root).save()
    _server_install(foreign_root).save()
    monkeypatch.setattr(
        state, "__file__", str(tmp_path / "source" / "cli" / "application" / "state.py")
    )
    monkeypatch.setattr(sys, "executable", str(own_root / "vBot.exe"))
    monkeypatch.setenv("VBOT_INSTALL_ROOT", str(foreign_root))
    if unavailable:
        original = os.stat

        def stat(path, *args, **kwargs) -> os.stat_result:
            if path == own_root / "application.json":
                raise PermissionError("record metadata unavailable")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", stat)
        with pytest.raises(ApplicationError, match="Cannot check application record"):
            state.discover()
        return

    discovered = state.discover()

    assert discovered is not None
    assert discovered.root == own_root


def test_temporary_native_payload_accepts_explicit_install_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    install_root = tmp_path / "destination"
    _server_install(install_root).save()
    monkeypatch.setattr(
        state, "__file__", str(tmp_path / "payload" / "app" / "cli" / "application" / "state.py")
    )
    monkeypatch.setattr(
        sys, "executable", str(tmp_path / "payload" / "runtime" / "vBot.Python.exe")
    )
    monkeypatch.setenv("VBOT_INSTALL_ROOT", str(install_root))

    discovered = state.discover()

    assert discovered is not None
    assert discovered.root == install_root


def test_the_server_access_mode_round_trips_and_older_records_infer_it(tmp_path: Path):
    _server_install(tmp_path).save()
    older = load_installation(tmp_path)
    path = tmp_path / "application.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["added_by_a_newer_version"] = {"kept": True}
    path.write_text(json.dumps(record), encoding="utf-8")
    selected = access_config(
        "authenticated", public_url="https://vbot.example.org", trusted_proxies=["127.0.0.1"]
    )

    replace(load_installation(tmp_path), server_access=selected).save()
    loaded = load_installation(tmp_path)

    # A record written before access modes keeps the mode its bind address implies.
    assert older.server_access is None and older.access == access_config("local")
    assert replace(older, server_host="0.0.0.0").access == access_config("lan")
    assert loaded.access == selected
    assert json.loads(path.read_text(encoding="utf-8"))["added_by_a_newer_version"] == {
        "kept": True
    }


@pytest.mark.parametrize(
    ("shape", "host", "recorded"),
    [
        pytest.param("desktop-client", None, {"mode": "local"}, id="client-with-access"),
        pytest.param("server", "0.0.0.0", {"mode": "local"}, id="local-on-the-network"),
        pytest.param("server", "127.0.0.1", {"mode": "authenticated"}, id="no-public-url"),
        pytest.param("server", "127.0.0.1", {"mode": "lan", "allow_networks": "x"}, id="shape"),
    ],
)
def test_installation_rejects_an_invalid_recorded_access_mode(
    tmp_path: Path, shape: str, host: str | None, recorded: dict[str, object]
):
    if shape == "server":
        replace(_server_install(tmp_path), server_host=host).save()
    else:
        Installation(tmp_path, shape, None, None, None).save()
    path = tmp_path / "application.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["server_access"] = recorded
    path.write_text(json.dumps(record), encoding="utf-8")

    # The server would otherwise run with less protection than recorded.
    with pytest.raises(ApplicationError):
        load_installation(tmp_path)

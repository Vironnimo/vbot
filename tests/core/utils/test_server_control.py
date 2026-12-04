"""Tests for the authenticated local server control record."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import psutil  # type: ignore[import-untyped]
import pytest

from core.utils.processes import kill_process_tree, subprocess_creation_flags
from core.utils.server_control import (
    control_record_path,
    create_server_control,
    is_authorized_control_token,
    live_server_ports,
    offline_data_change,
    offline_data_removal,
    process_started,
    read_server_control,
    remove_server_control,
    server_control_claim,
)


def test_control_record_round_trips_and_is_removed_by_exact_owner(tmp_path: Path) -> None:
    record = create_server_control(
        tmp_path,
        8420,
        pid=1234,
        process_create_time=1000.25,
        token="secret-token",
    )

    assert read_server_control(tmp_path, 8420) == record
    assert record.path == control_record_path(tmp_path, 8420)

    remove_server_control(record)

    assert not record.path.exists()


def test_stale_owner_cannot_remove_replacement_control_record(tmp_path: Path) -> None:
    stale = create_server_control(
        tmp_path,
        8420,
        pid=1234,
        process_create_time=1000.25,
        token="stale-token",
    )
    current = create_server_control(
        tmp_path,
        8420,
        pid=5678,
        process_create_time=1001.5,
        token="current-token",
    )

    remove_server_control(stale)

    assert read_server_control(tmp_path, 8420) == current


def test_invalid_or_oversized_control_record_is_ignored(tmp_path: Path) -> None:
    path = control_record_path(tmp_path, 8420)
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "version": 2,
                "pid": 0,
                "process_create_time": 1000.25,
                "port": 8420,
                "token": "x",
            }
        )
    )

    assert read_server_control(tmp_path, 8420) is None

    path.write_bytes(b"x" * 20_000)
    assert read_server_control(tmp_path, 8420) is None


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux boot-time clock")
def test_recorded_process_start_survives_a_system_clock_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psutil._pslinux as linux  # type: ignore[import-untyped]

    created = psutil.Process().create_time()
    recorded = process_started(psutil.Process())
    # Setting the clock moves Linux's boot time, which psutil adds to creation times.
    stepped = linux.boot_time() + 3600
    monkeypatch.setattr(linux, "boot_time", lambda: stepped)

    assert psutil.Process().create_time() == pytest.approx(created + 3600, abs=0.01)
    assert process_started(psutil.Process()) == pytest.approx(recorded, abs=0.01)


def test_control_token_authorization_requires_exact_nonempty_secret() -> None:
    assert is_authorized_control_token("secret", "secret") is True
    assert is_authorized_control_token("wrong", "secret") is False
    assert is_authorized_control_token(None, "secret") is False
    assert is_authorized_control_token("secret", None) is False
    # A header decodes as Latin-1 and an RPC parameter may hold any text: a refusal, never
    # an error.
    for foreign in ("s\xe9cret", "☃", "\ud800"):
        assert is_authorized_control_token(foreign, "secret") is False


def test_control_claim_prevents_replacing_current_authority(tmp_path: Path) -> None:
    with server_control_claim(tmp_path, 8420) as previous:
        assert previous is None
        original = create_server_control(tmp_path, 8420, token="original")
        with (
            pytest.raises(RuntimeError, match="control authority"),
            server_control_claim(tmp_path, 8420),
        ):
            raise AssertionError("unreachable")
        assert read_server_control(tmp_path, 8420) == original


def test_live_server_ports_reports_only_held_claims(tmp_path: Path) -> None:
    assert live_server_ports(tmp_path) == ()
    with server_control_claim(tmp_path, 8420):
        (tmp_path / "runtime" / "server-other.lock").write_bytes(b"\0")
        assert live_server_ports(tmp_path) == (8420,)
        with server_control_claim(tmp_path, 8421):
            assert live_server_ports(tmp_path) == (8420, 8421)
            with pytest.raises(OSError), offline_data_change(tmp_path):
                pytest.fail("offline data changes must refuse every live server")

    assert live_server_ports(tmp_path) == ()


@pytest.mark.parametrize("interrupted", [False, True])
def test_offline_data_changes_exclude_new_claims_until_they_finish(
    tmp_path: Path, interrupted: bool
) -> None:
    class InterruptedError(Exception):
        pass

    try:
        with offline_data_change(tmp_path):
            assert live_server_ports(tmp_path) == ()
            with pytest.raises(RuntimeError), server_control_claim(tmp_path, 8420):
                pytest.fail("a server must not start while its data is changing")
            assert not (tmp_path / "runtime/server-8420.lock").exists()
            with pytest.raises(OSError), offline_data_change(tmp_path):
                pytest.fail("offline changes must not overlap")
            if interrupted:
                raise InterruptedError
    except InterruptedError:
        pass

    with server_control_claim(tmp_path, 8420):
        assert live_server_ports(tmp_path) == (8420,)

    missing = tmp_path / "missing"
    with pytest.raises(FileNotFoundError), offline_data_change(missing):
        pytest.fail("offline admission must not initialize a data directory")
    assert not missing.exists()


def test_retiring_the_root_fences_starts_even_after_rename(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    with offline_data_change(data), pytest.raises(OSError), offline_data_removal(data):
        pytest.fail("retirement must respect an offline operation that started first")
    with offline_data_removal(data):
        with pytest.raises(RuntimeError), server_control_claim(data, 8420):
            pytest.fail("the old data must remain offline")
        data.rename(tmp_path / "retired")
        with pytest.raises(RuntimeError), server_control_claim(data, 8421):
            pytest.fail("a start cannot initialize the replacement before retirement finishes")
        assert not data.exists()
    with server_control_claim(data, 8421):
        assert (data / "data-store.json").is_file()
        assert live_server_ports(data) == (8421,)


def test_process_exit_releases_claim_without_replacing_record(tmp_path: Path) -> None:
    script = (
        "import sys, time; from core.utils.server_control import server_control_claim, "
        "create_server_control; root=sys.argv[1]; "
        "claim=server_control_claim(root, 8420); claim.__enter__(); "
        "create_server_control(root, 8420, token='child'); "
        "print('ready', flush=True); time.sleep(60)"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[3],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
        creationflags=subprocess_creation_flags(),
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "ready"
        original = read_server_control(tmp_path, 8420)
        assert original is not None and original.token == "child"
        assert live_server_ports(tmp_path) == (8420,)
        with (
            pytest.raises(RuntimeError, match="control authority"),
            server_control_claim(tmp_path, 8420),
        ):
            raise AssertionError("unreachable")
        assert read_server_control(tmp_path, 8420) == original
    finally:
        # A Windows venv interpreter may be a launcher with a Python child.
        kill_process_tree(child)
        child.wait(timeout=10)
    # The next claim names the killed owner, which never removed its record.
    with server_control_claim(tmp_path, 8420) as previous:
        assert previous == original
        replacement = create_server_control(tmp_path, 8420, token="replacement")
    assert read_server_control(tmp_path, 8420) == replacement


def test_claim_refuses_live_legacy_control_owner(tmp_path: Path) -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
        creationflags=subprocess_creation_flags(),
    )
    try:
        create_server_control(
            tmp_path,
            8420,
            pid=child.pid,
            process_create_time=process_started(psutil.Process(child.pid)),
            token="legacy",
        )
        with (
            pytest.raises(RuntimeError, match="live server"),
            server_control_claim(tmp_path, 8420),
        ):
            raise AssertionError("unreachable")
        assert read_server_control(tmp_path, 8420).token == "legacy"  # type: ignore[union-attr]
    finally:
        kill_process_tree(child)
        child.wait(timeout=10)

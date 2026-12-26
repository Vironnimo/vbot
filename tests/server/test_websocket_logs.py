"""Tests for the /ws/logs live log tail."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, cast

import pytest
import watchfiles
from fastapi.testclient import TestClient  # type: ignore[import-not-found]
from starlette.websockets import WebSocketDisconnect  # type: ignore[import-not-found]

from core.utils import log_viewer as log_viewer_module
from server.app import create_app
from tests.server.rpc_test_support import StubAdapter, StubRuntime

_READY = "2026-05-11 09:00:00 [INFO] vbot.server.app - Ready"
_FAILED = "2026-05-11 09:00:01 [ERROR] vbot.server.app - Failed"
_RESET = "2026-05-11 09:00:02 [WARN] vbot.server.app - Reset"
# Each entry carries the byte offset of its first line; the file starts with _READY.
_FAILED_OFFSET = len(_READY) + 1
_FAILED_ENTRY = {
    "offset": _FAILED_OFFSET,
    "timestamp": "2026-05-11 09:00:01",
    "level": "error",
    "logger_name": "vbot.server.app",
    "message": "Failed",
    "continuation": "",
    "raw": _FAILED,
}


def _log_app(tmp_path: Path) -> tuple[Any, Path]:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    log_file = logs_dir / "2026-05-11"
    log_file.write_text(f"{_READY}\n", encoding="utf-8", newline="\n")
    return create_app(runtime=cast(Any, StubRuntime(tmp_path, StubAdapter()))), log_file


def test_log_websocket_streams_appends_and_resets_for_the_selected_file(tmp_path: Path) -> None:
    app, log_file = _log_app(tmp_path)

    with TestClient(app) as client:
        with client.websocket_connect("/ws/logs?file=2026-05-11") as websocket:
            wait_for_log_subscriber(app, "2026-05-11")
            # The log tail is its own stream, not an event-bus subscription.
            assert app.state.event_bus.subscriber_count == 0
            # A stray client frame must not end server-push delivery.
            websocket.send_text("keepalive")

            _append_line(log_file, _FAILED)
            append = websocket.receive_json()
            # A file that shrinks is resent from its newest entries.
            log_file.write_text(f"{_RESET}\n", encoding="utf-8", newline="\n")
            reset = websocket.receive_json()
            websocket.close()

        wait_for_log_viewer_idle(app)

    assert append == _append_event()
    assert reset == {
        "type": "reset",
        "file": "2026-05-11",
        "next_before": None,
        "entries": [
            {
                "offset": 0,
                "timestamp": "2026-05-11 09:00:02",
                "level": "warn",
                "logger_name": "vbot.server.app",
                "message": "Reset",
                "continuation": "",
                "raw": _RESET,
            }
        ],
    }
    # Disconnecting releases the file watcher.
    assert app.state.log_viewer.watcher_count == 0


@pytest.mark.parametrize("append", [False, True])
def test_log_websocket_replays_changes_between_list_read_and_subscribe(
    tmp_path: Path, append: bool
) -> None:
    app, log_file = _log_app(tmp_path)

    with TestClient(app) as client:
        catalog_before = client.post("/api/rpc", json={"method": "log.list"}).json()["result"]
        assert catalog_before["files"] == [log_file.name]
        read_response = client.post(
            "/api/rpc",
            json={"method": "log.read", "params": {"file": "2026-05-11"}},
        )
        cursor = read_response.json()["result"]["cursor"]

        newer_file = log_file.with_name("2026-05-12")
        newer_file.write_text("New day\n", encoding="utf-8", newline="\n")
        if append:
            _append_line(log_file, _FAILED)

        with client.websocket_connect(f"/ws/logs?file=2026-05-11&cursor={cursor}") as websocket:
            if append:
                assert websocket.receive_json() == _append_event()
            catalog = websocket.receive_json()
            websocket.close()

        wait_for_log_viewer_idle(app)

    assert catalog == {
        "type": "catalog",
        "file": log_file.name,
        "files": [newer_file.name, log_file.name],
        "default_file": newer_file.name,
    }


def _append_line(log_file: Path, line: str) -> None:
    with log_file.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"{line}\n")


def _append_event() -> dict[str, Any]:
    return {
        "type": "append",
        "file": "2026-05-11",
        "from_offset": _FAILED_OFFSET,
        "entries": [_FAILED_ENTRY],
    }


def test_log_websocket_rejects_unknown_or_invalid_files_with_a_valid_close_frame(
    tmp_path: Path,
) -> None:
    app, _ = _log_app(tmp_path)
    name = "a" * 130 + ".log"
    with TestClient(app) as client:
        for file in (name, f"invalid/{name}"):
            with (
                client.websocket_connect(f"/ws/logs?file={file}") as websocket,
                pytest.raises(WebSocketDisconnect) as closed,
            ):
                websocket.receive_json()
            assert closed.value.code == 1008
            assert len(closed.value.reason.encode("utf-8")) <= 123


@pytest.mark.parametrize("failure", ["watcher-stops", "start-read-fails"])
def test_log_websocket_closes_for_a_reconnect_when_the_stream_cannot_continue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    app, _log_file = _log_app(tmp_path)

    if failure == "watcher-stops":

        async def crashing_awatch(*_args: object, **_kwargs: object):
            raise OSError("log directory unavailable")
            yield set()

        monkeypatch.setattr(watchfiles, "awatch", crashing_awatch)
    else:

        def locked_read(*_args: object) -> None:
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(log_viewer_module, "_read_subscribe_start", locked_read)

    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="vbot.server.app"):
        # A stopped watcher ends the stream instead of leaving an idle socket that
        # heartbeats keep alive, and a file read that fails closes it the same way;
        # the accessor reconnects, reads again and resubscribes.
        with (
            client.websocket_connect("/ws/logs?file=2026-05-11") as websocket,
            pytest.raises(WebSocketDisconnect) as closed,
        ):
            websocket.receive_json()

        if failure == "watcher-stops":
            wait_for_log_viewer_idle(app)

    assert closed.value.code == 1011
    if failure == "start-read-fails":
        # An expected read failure is a warning, not an unhandled server error.
        [warning] = [record for record in caplog.records if record.name == "vbot.server.app"]
        assert (warning.levelno, warning.exc_info) == (logging.WARNING, None)


def wait_for_log_subscriber(app: Any, file_name: str, timeout_seconds: float = 2.0) -> None:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if (
            app.state.log_viewer.watcher_count == 1
            and app.state.log_viewer.subscriber_count(file_name) == 1
        ):
            return
        time.sleep(0.01)

    raise AssertionError(f"timed out waiting for log subscriber: {file_name}")


def wait_for_log_viewer_idle(app: Any, timeout_seconds: float = 2.0) -> None:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if app.state.log_viewer.watcher_count == 0:
            return
        time.sleep(0.01)

    raise AssertionError("timed out waiting for log viewer cleanup")

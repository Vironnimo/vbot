"""Construct and receive the private handoff to a scheduled restart helper."""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import time

import psutil  # type: ignore[import-untyped]

from cli._server_start import _open_background_process
from cli._server_target import ServerInstance
from core.utils.processes import outside_service_unit, subprocess_creation_flags
from core.utils.server_control import read_server_control

_SCHEDULED_RESTART_WAIT_TIMEOUT_SECONDS = 60.0


_SCHEDULED_RESTART_SETTLE_SECONDS = 0.5


_RUN_CONTEXT_ENV_PREFIX = "VBOT_RUN_"


def _restart_command(
    instance: ServerInstance, wait_pid: int | None
) -> tuple[list[str], dict[str, str]]:
    """Hand the exact target to a detached helper without inheriting a Run identity."""
    parent_pid = _restart_handoff_wait_pid(instance) if wait_pid is None else wait_pid
    # The helper outlives the server, so it also leaves the server's systemd unit.
    arguments = outside_service_unit(
        [
            sys.executable,
            "-m",
            "cli.server_management",
            "--scheduled-restart",
            "--wait-pid",
            str(parent_pid),
            "--host",
            instance.host,
            "--port",
            str(instance.port),
            "--data-dir",
            str(instance.data_dir),
        ]
    )
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(_RUN_CONTEXT_ENV_PREFIX)
    }
    return arguments, environment


def _restart_handoff_wait_pid(instance: ServerInstance) -> int:
    """Return the outer server-owned launcher so Tool output can finish first."""

    control = read_server_control(instance.data_dir, instance.port)
    server_pid = control.pid if control is not None else None
    try:
        descendant = psutil.Process()
        parent = descendant.parent()
        while parent is not None:
            if parent.pid == server_pid:
                return int(descendant.pid)
            descendant = parent
            parent = descendant.parent()
    except psutil.Error, OSError:
        pass
    return os.getppid()


def _open_scheduled_restart_process(
    arguments: list[str], environment: dict[str, str]
) -> subprocess.Popen[bytes]:
    """Spawn the sole process allowed to leave the old server's containment boundary."""

    creationflags = subprocess_creation_flags(new_process_group=True, breakaway=True)
    return _open_background_process(
        arguments,
        env=environment,
        creationflags=creationflags,
        start_new_session=os.name != "nt",
    )


def _restart_arguments(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--scheduled-restart", action="store_true", required=True)
    parser.add_argument("--wait-pid", type=int, required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--data-dir", required=True)
    return parser.parse_args(argv)


def _wait_for_caller(wait_pid: int, logger: logging.Logger) -> bool:
    """Only attempt the restart once the process that requested it has exited."""
    if wait_pid <= 0 or wait_pid == os.getpid():
        logger.error("Scheduled restart rejected invalid wait PID %s", wait_pid)
        return False
    try:
        caller = psutil.Process(wait_pid)
        caller.wait(timeout=_SCHEDULED_RESTART_WAIT_TIMEOUT_SECONDS)
    except psutil.NoSuchProcess:
        pass
    except psutil.TimeoutExpired:
        logger.error(
            "Scheduled restart abandoned because update process %s did not exit in time",
            wait_pid,
        )
        return False
    time.sleep(_SCHEDULED_RESTART_SETTLE_SECONDS)
    return True

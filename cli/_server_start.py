"""Prepare the recorded target, launch a detached server and report startup failures."""

from __future__ import annotations

import os
import subprocess
import sys

from cli._server_target import (
    CommandResult,
    HealthProbeResult,
    ServerInstance,
    resolve_instance,
)
from core.utils.config import DEFAULT_HOST
from core.utils.logging import CONSOLE_LOGGING_ENV_VAR
from core.utils.outside_job import Confinement
from core.utils.processes import subprocess_creation_flags


def confined_server_warning(confinement: Confinement, *, remedy: str) -> str:
    """Warn that a server started inside another application's Windows Job ends with it."""

    job = confinement.job
    return (
        f"the server runs inside the Windows Job of {job.name} (pid {job.pid}) and ends when "
        f"that application closes; starting it outside that Job failed ({confinement.reason}). "
        f"{remedy}"
    )


def _server_command(instance: ServerInstance) -> tuple[list[str], dict[str, str]]:
    """The background server's command line and environment."""

    environment = dict(os.environ)
    environment[CONSOLE_LOGGING_ENV_VAR] = "0"
    args = [
        sys.executable,
        "-m",
        "server.main",
        "--host",
        instance.host,
        "--port",
        str(instance.port),
        "--data-dir",
        str(instance.data_dir),
    ]
    return args, environment


def start_server_process(instance: ServerInstance) -> subprocess.Popen[bytes]:
    """Start the foreground server entrypoint as a background subprocess."""

    args, environment = _server_command(instance)
    if sys.platform == "win32":
        return _open_background_process(
            args,
            env=environment,
            # Keep the long-lived server independent from the invoking shell and
            # explicitly suppress a console. DETACHED_PROCESS alone can still
            # leave Python with a visible console host in installer launch paths.
            creationflags=subprocess_creation_flags(
                new_process_group=True,
                breakaway=True,
                platform_name="nt",
            ),
        )
    return _open_background_process(args, env=environment, start_new_session=True)


def _open_background_process(
    args: list[str],
    *,
    env: dict[str, str],
    creationflags: int = 0,
    start_new_session: bool = False,
) -> subprocess.Popen[bytes]:
    """Run the server or its restart helper without inheriting standard streams."""

    return subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        close_fds=True,
        env=env,
        creationflags=creationflags,
        start_new_session=start_new_session,
    )


def _recorded_target(instance: ServerInstance) -> tuple[ServerInstance, tuple[str, ...]]:
    """The target a start reaches, and a note when it is not the requested one.

    A server started without access options binds the address its data directory
    records (``core.access.server_record``), whatever ``--host`` says. The default
    host counts as no choice; another requested host is reported as ignored.
    Raises ``AccessConfigError`` for a record the server would refuse to start with.
    """

    from core.access.server_record import read_server_access

    recorded = read_server_access(instance.data_dir)
    if recorded is None or recorded.host == instance.host:
        return instance, ()
    target = resolve_instance(host=recorded.host, port=instance.port, data_dir=instance.data_dir)
    if instance.host == DEFAULT_HOST:
        return target, ()
    return target, (
        f"the data directory records access mode {recorded.access.mode} on {recorded.host}, "
        f"so the server binds that address, not {instance.host}. To change it, start the "
        "server once with: python -m server.main --access <mode> --host <address> "
        f"--port {instance.port} --data-dir {instance.data_dir}",
    )


def _failed_start(
    instance: ServerInstance, health: HealthProbeResult, pid: int, message: str
) -> CommandResult:
    """Attach recovery evidence for a child that exited or failed to become ready."""
    from cli.recovery_report import attach_recovery_report

    result = CommandResult(
        ok=False,
        message=message,
        instance=instance,
        health=health,
        log_path=instance.log_path,
        process_id=pid,
    )
    return attach_recovery_report(result, trigger="server_start")

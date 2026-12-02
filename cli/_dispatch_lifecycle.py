"""Local CLI lifecycle dispatch and Desktop launch."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from cli._output import (
    FAILURE_EXIT_CODE,
    SUCCESS_EXIT_CODE,
)
from cli._server_target import CommandResult, ServerInstance
from core.utils.config import Config


def _launch_desktop(argv: Sequence[str]) -> None:
    """Open the Desktop window via its stable entrypoint.

    The Desktop launcher is imported lazily so the default CLI path never
    requires the optional ``[desktop]`` group (pywebview). A missing pywebview
    surfaces through the launcher's own ``load_webview`` message, which is
    raised as ``RuntimeError`` and turned into a failure exit by the caller.
    """

    from desktop.main import main as desktop_main

    desktop_main(list(argv))


@dataclass(frozen=True)
class ServerCommandContext:
    """Parsed server command target and service dispatch functions."""

    command: str
    host: str
    port: int | None
    data_dir: str | None
    resolve: Callable[..., ServerInstance]
    start: Callable[[ServerInstance], CommandResult]
    stop: Callable[[ServerInstance], CommandResult]
    status: Callable[[ServerInstance], CommandResult]


def dispatch_doctor_command(
    args: argparse.Namespace,
    *,
    doctor_settings_fn: Callable[..., CommandResult],
    doctor_config_fn: Callable[..., CommandResult],
    doctor_report_fn: Callable[..., CommandResult],
) -> CommandResult:
    """Dispatch one parsed local doctor command."""

    if args.command == "settings":
        return doctor_settings_fn(
            args.data_dir,
            json_output=args.json_output,
            limit=None if args.all else args.limit,
            offset=args.offset,
        )
    if args.command == "config":
        return doctor_config_fn(
            args.data_dir,
            json_output=args.json_output,
            limit=None if args.all else args.limit,
            offset=args.offset,
        )
    if args.command == "report":
        return doctor_report_fn(args.data_dir, json_output=args.json_output)
    raise ValueError(f"Unsupported doctor command: {args.command}")


def dispatch_desktop_command(
    args: argparse.Namespace,
    *,
    launch_desktop_fn: Callable[[Sequence[str]], None],
) -> int:
    """Launch the Desktop window locally and return a stable exit code.

    This is a local GUI-launch action, not an RPC management command: it
    branches before the shared ``resolve(...)`` and never builds a
    ``ServerInstance``. Only the target flags the user actually supplied are
    forwarded, so a bare ``vbot desktop`` reaches the launcher's last-used
    auto-connect path instead of a silent localhost target. The Desktop also gets
    the data directory every ``vbot`` command uses by default as
    ``--server-data-dir``: it signs in to that server on this computer with its
    local access token, as the CLI does. The call blocks until the window
    closes; a missing ``[desktop]`` group raises ``RuntimeError`` (the launcher's
    own install hint), which maps to a failure exit.
    """

    launch_argv = _desktop_launch_argv(args)
    try:
        launch_desktop_fn(launch_argv)
    except RuntimeError as exc:
        print(f"error: {exc}")
        return FAILURE_EXIT_CODE
    print("desktop window closed")
    return SUCCESS_EXIT_CODE


def _desktop_launch_argv(args: argparse.Namespace) -> list[str]:
    """Build the Desktop launcher argv from the supplied target flags."""

    launch_argv: list[str] = []
    if args.host is not None:
        launch_argv.extend(["--host", args.host])
    if args.port is not None:
        launch_argv.extend(["--port", str(args.port)])
    data_dir = Config().data_dir.expanduser().resolve()
    launch_argv.extend(["--server-data-dir", str(data_dir)])
    return launch_argv


def dispatch_server_command(
    context: ServerCommandContext,
    *,
    announce: Callable[[str, ServerInstance], None] | None = None,
) -> CommandResult:
    """Resolve the target and dispatch the requested server command."""

    instance = context.resolve(host=context.host, port=context.port, data_dir=context.data_dir)
    if announce is not None:
        announce(context.command, instance)
    if context.command == "start":
        return context.start(instance)
    if context.command == "stop":
        return context.stop(instance)
    if context.command == "restart":
        from cli._progress import operation_progress

        operation_progress("Stopping the current server")
        stop_result = context.stop(instance)
        if not stop_result.ok:
            return stop_result
        restarted_instance = context.resolve(
            host=context.host,
            port=context.port,
            data_dir=context.data_dir,
        )
        operation_progress("Starting the server and checking its health")
        return context.start(restarted_instance)
    if context.command == "status":
        return context.status(instance)
    raise ValueError(f"Unsupported server command: {context.command}")

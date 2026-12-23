"""Human CLI rendering of the shared application operation contract."""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from cli._output import (
    json_requested,
    print_application_update_result,
    print_home_result,
    print_local_json_result,
)
from cli._parser_common import AREA_HELP
from cli._progress import ProgressPrinter
from cli.application.state import ApplicationError, Installation, Operation, discover, exclusive
from cli.formatting import output_mode
from core.utils import changelog

if TYPE_CHECKING:
    from cli._server_target import ServerInstance


def add_parsers(subparsers) -> None:
    app = subparsers.add_parser("application", help=AREA_HELP["application"])
    commands = app.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "status", help="Show the installed version, latest update operation and update readiness"
    )
    changelog = commands.add_parser(
        "changelog", help="Read the bundled stable release notes offline"
    )
    changelog.add_argument(
        "version", nargs="?", help="Release X.Y.Z or vX.Y.Z. Omit for the latest bundled release"
    )
    channel = commands.add_parser(
        "channel", help="Select whether updates install releases or the newest main build"
    )
    channel.add_argument(
        "update_channel",
        choices=("main", "release"),
        help="release installs releases; main installs the newest main build",
    )
    _add_access_parsers(commands)
    commands.add_parser("tray", help="Run the vBot tray application")
    commands.add_parser("exit", help="Stop the owned tray application cleanly")
    commands.add_parser("removal-begin", help="Guard the native uninstaller's removal phase")
    commands.add_parser("removal-reset", help="Clear an interrupted removal after its owner exits")
    dependencies = commands.add_parser("dependencies", help="Manage extra Extension dependencies")
    dependencies.add_argument(
        "dependency_action",
        choices=("status", "install"),
        help="status shows the installed dependencies; install applies --requirements",
    )
    dependencies.add_argument(
        "--requirements", type=Path, help="Complete replacement requirements recipe"
    )


def _add_access_parsers(commands) -> None:
    from cli.application.install import add_access_arguments
    from core.access.config import ACCESS_MODE_LABELS, ACCESS_MODES

    access = commands.add_parser(
        "access",
        help="Show or change who may connect to this installation's server",
        description=(
            "The access mode decides who may connect to the server: "
            + "; ".join(f"{mode} = {ACCESS_MODE_LABELS[mode]}" for mode in ACCESS_MODES)
            + ". A change applies when the server starts next."
        ),
    )
    actions = access.add_subparsers(dest="access_action", required=True)
    actions.add_parser("show", help="Show the recorded access mode and its options")
    setter = actions.add_parser(
        "set",
        help="Change the access mode; applies when the server starts next",
        description=(
            "Record a new access mode with all of its options; options not given are "
            "cleared. Example: vbot application access set authenticated "
            "--public-url https://vbot.example.org --trusted-proxy 127.0.0.1"
        ),
    )
    setter.add_argument("mode", choices=ACCESS_MODES, help="Access mode to record")
    setter.add_argument(
        "--host",
        dest="bind_host",
        metavar="<address>",
        help=(
            "Bind address; omitted keeps the current one while the mode and its transport "
            "stay, else 127.0.0.1 (local, authenticated behind a proxy) or 0.0.0.0"
        ),
    )
    add_access_arguments(setter)
    setter.add_argument(
        "--generate-certificate",
        action="store_true",
        help=(
            "authenticated: create a self-signed certificate for the --public-url host "
            "(e.g. https://192.168.1.25:22332). Reuses a matching generated certificate "
            "while it is current and valid"
        ),
    )


# Commands that manage an installed application, and what a development checkout,
# which is no installation, does instead.
_INSTALLATION_AREAS = {
    "application": "This command requires a packaged vBot installation",
    "update": (
        "vbot update updates a packaged vBot installation. "
        "This is a development checkout: update it with git"
    ),
    "rollback": (
        "vbot rollback requires a packaged vBot installation; this is a development checkout"
    ),
    "uninstall": (
        "vbot uninstall removes a packaged vBot installation. "
        "This is a development checkout: stop its server and delete the checkout yourself"
    ),
    "autostart": (
        "vbot autostart registers a packaged vBot installation. "
        "This is a development checkout: start its server with: vbot server start"
    ),
}


def _print(value, *, lines: list[str] | None = None, error: str | None = None) -> None:
    if json_requested():
        print_local_json_result(value, error=error)
    elif lines is None or output_mode.get() == "plain":
        print(json.dumps(value, ensure_ascii=False, indent=2))
    else:
        print("\n".join(lines))


def _agent_text() -> bool:
    return (
        bool(os.environ.get("VBOT_RUN_AGENT_ID"))
        and not json_requested()
        and output_mode.get() != "plain"
    )


def _print_changelog(version: str | None) -> int:
    try:
        if version is None:
            releases = changelog.bundled(limit=1)
        else:
            releases = [changelog.read_release(changelog.DIRECTORY, version.removeprefix("v"))]
    except FileNotFoundError:
        raise ApplicationError(
            f"No bundled notes for {version}. See {changelog.RELEASES_URL}"
        ) from None
    except (ValueError, OSError) as error:
        raise ApplicationError(str(error)) from error
    if releases:
        release = releases[0]
        lines = [f"# v{release['version']} - {release['date']}", "", release["markdown"]]
    else:
        lines = [f"No release notes are bundled yet. See {changelog.RELEASES_URL}"]
    _print({"releases": releases}, lines=lines)
    return 0


def _confirm_update(releases: list[changelog.Release], *, yes: bool) -> bool:
    warnings = changelog.pre_update_text(releases)
    if not warnings:
        return True
    # Structured stdout remains a single JSON result for scripts.
    stream = sys.stderr if output_mode.get() == "plain" else sys.stdout
    print(f"Before you update\n{warnings}", file=stream, flush=True)
    if len(releases) == changelog.MAX_RELEASES:
        print(f"See all releases: {changelog.RELEASES_URL}", file=stream)
    if (
        yes
        or json_requested()
        or not sys.stdin.isatty()
        or not sys.stdout.isatty()
        or os.environ.get("VBOT_UPDATE_HANDOFF")
    ):
        return True
    print("Install this update? [y/N] ", end="", file=stream, flush=True)
    return (_answer("") or "").lower() in {"y", "yes"}


def _print_update_result(
    install: Installation, operation: Operation, *, handoff: bool = False, failed: bool = False
) -> None:
    from cli.application.operations import public_result

    if output_mode.get() == "plain":
        _print(
            public_result(operation),
            error=(operation.error or operation.message) if failed else None,
        )
    else:
        print_application_update_result(install, operation, handoff=handoff)


def _wait_update(
    install: Installation, operation: Operation, *, resuming: bool = False
) -> Operation:
    from cli._progress import status_line
    from cli.application import operations
    from cli.application.packages import version_label
    from cli.application.state import read_json

    if output_mode.get() == "plain":
        return operations.wait(install, operation.id)
    installed = version_label(read_json(install.version() / "release.json", limit=32 * 1024**2))
    action = f"Recovering update {operation.id}" if resuming else "Checking for updates"
    print(status_line("busy", f"{action}. Installed: {installed}"), flush=True)
    with ProgressPrinter(live=True) as progress:
        progress.track(operation.message if resuming else "Waiting for the update to start")
        announced: str | None = None

        def report(value: Operation) -> None:
            nonlocal announced
            if value.target_label and value.target_label != announced:
                announced = value.target_label
                if value.target_label != installed:
                    progress.emit(
                        "info",
                        f"Updating vBot: {value.previous_label or installed} "
                        f"-> {value.target_label}",
                    )
            if not value.terminal and value.phase != "queued":
                progress.emit("busy", value.message)

        return operations.wait(install, operation.id, progress=report)


def dispatch(args: argparse.Namespace, *, app_instance: ServerInstance | None = None) -> int | None:
    if args.area == "application" and args.command == "changelog":
        return _print_changelog(args.version)
    install = discover()
    if (
        app_instance is not None
        and install is not None
        and (
            install.server_port != app_instance.port
            or not install.server_data_directory
            or Path(install.server_data_directory).resolve() != app_instance.data_dir
        )
    ):
        if args.area in _INSTALLATION_AREAS:
            raise ApplicationError(
                "The running instance differs from this installation's recorded server."
            )
        return None
    if install is None:
        if args.area in _INSTALLATION_AREAS:
            raise ApplicationError(_INSTALLATION_AREAS[args.area])
        return None
    from core.utils.logging import LogManager

    # Commands on an installation log beside its host and update worker.
    manager = LogManager(data_dir=install.root, enable_console=False)
    try:
        return _dispatch_installed(args, install, default_to_install=app_instance is None)
    finally:
        manager.close()


def _dispatch_installed(
    args: argparse.Namespace, install: Installation, *, default_to_install: bool = True
) -> int | None:
    from cli.application import operations, processes

    if args.area == "application":
        if args.command == "channel":
            from cli.application.state import CHANNEL_URLS
            from cli.application.state import operations as saved_operations

            with exclusive(install.root, "dispatch"), exclusive(install.root):
                if any(not item.terminal for item in saved_operations(install)):
                    raise ApplicationError(
                        "Wait for the pending update before changing its channel"
                    )
                selected = dataclasses.replace(
                    install, release_url=CHANNEL_URLS[args.update_channel]
                )
                selected.save()
                logging.getLogger("vbot.application.update").info(
                    "Application update channel changed (from=%s to=%s)",
                    install.channel,
                    selected.channel,
                )
            label = "the newest main build" if args.update_channel == "main" else "releases"
            _print(
                {"channel": args.update_channel, "next_command": "vbot update"},
                lines=[f"Updates now install {label}.", "Apply an update with: vbot update"],
            )
            return 0
        if args.command == "access":
            return _access_command(args, install)
        if args.command in {"removal-begin", "removal-reset"}:
            from cli.application.integration import begin_removal, reset_removal

            _print(
                begin_removal(install)
                if args.command == "removal-begin"
                else reset_removal(install)
            )
            return 0
        if args.command == "dependencies":
            from cli.application.dependencies import (
                install_dependencies,
            )
            from cli.application.dependencies import (
                status as dependency_status,
            )

            if args.dependency_action == "status":
                _print(dependency_status(install))
            else:
                with exclusive(install.root):
                    dependency_result = install_dependencies(install, args.requirements)
                dependency_result["restart_required"] = True
                _print(
                    dependency_result,
                    lines=[
                        "Extension dependencies are prepared.",
                        "Apply them with: vbot server restart",
                    ],
                )
            return 0
        if args.command == "exit":
            from cli.application.integration import request_host_exit

            exit_result = request_host_exit(install)
            _print(
                exit_result,
                lines=[
                    "The vBot tray exited."
                    if exit_result["changed"]
                    else "The vBot tray is already stopped."
                ],
            )
            return 0
        if args.command == "tray":
            if sys.platform != "win32":
                raise ApplicationError(
                    "The vBot tray requires Windows. "
                    "Use vbot server status to inspect the installed server."
                )
            from cli.application.host import run_host

            started = run_host(install)
            _print(
                {"started": started},
                lines=["The vBot tray exited." if started else "The vBot tray is already running."],
            )
            return 0
        from cli.application import availability, preparation

        operation = operations.status(install)
        checked = availability.read(install)
        update_check = None
        if checked is not None:
            update_check = checked.projection()
            if checked.available is not None:
                update_check["available"]["ready"] = preparation.ready(
                    install, checked.available.version_id
                )
        if _agent_text():
            from cli.application.update_report import agent_status

            print(agent_status(install, operation, update_check))
        else:
            _print(
                {
                    "root": str(install.root),
                    "version": install.version().name,
                    "shape": install.install_shape,
                    "channel": install.channel,
                    "update": operations.public_result(operation) if operation else None,
                    "update_check": update_check,
                }
            )
        return 0
    if args.area == "home":
        data_directory = (
            str(Path(args.data_dir).expanduser().resolve())
            if args.data_dir
            else install.server_data_directory
        )
        print_home_result(install.version() / "app", data_directory, application_root=install.root)
        return 0
    if args.area in {"server", "autostart"}:
        from urllib.parse import urlsplit

        explicit = getattr(args, "_target_arguments", {})
        if explicit:
            target = processes.target(install)
            if (
                explicit.get("host", target.host)
                not in {target.host, urlsplit(target.url).hostname}
                or explicit.get("port", target.port) != target.port
                or Path(explicit.get("data_dir", target.data_dir)).expanduser().resolve()
                != target.data_dir
            ):
                raise ApplicationError(
                    f"This installation's recorded server is {target.url} "
                    f"(data: {target.data_dir}). "
                    "Omit the target options to manage it."
                )
    if args.area == "autostart":
        from cli.application.autostart import autostart

        registration = autostart(install, args.command)
        lines = [f"Autostart: {'enabled' if registration['enabled'] else 'disabled'}."]
        if "unit" in registration:
            lines.append(f"systemd user unit: {registration['unit']}")
        if "attention" in registration:
            lines.append(f"Attention: {registration['attention']}")
        _print(registration, lines=lines)
        return 0
    if args.area == "uninstall":
        from cli.application.integration import RemovalMode, uninstall

        data = Path(install.server_data_directory) if install.server_data_directory else None
        if args.uninstall_mode is None:
            if not sys.stdin.isatty():
                raise ApplicationError("Select --app-only, --data-only or --all explicitly")
            print(f"Application: {install.root}")
            mode = _choose_removal(data)
        else:
            mode = args.uninstall_mode
        if mode in {"all", "data-only"} and data is None:
            raise ApplicationError("This Desktop Client does not own server data")
        if mode is not None and not args.yes:
            if not sys.stdin.isatty():
                raise ApplicationError("Use --yes to confirm the explicitly selected removal mode")
            mode = mode if _confirm_removal(mode, data) else None
        if mode is None:
            print("uninstall: cancelled; no changes made")
            return 0
        removal = uninstall(install, mode=RemovalMode(mode))
        lines = (
            [
                "vBot data has been reset. The application is still installed.",
                "Server: restarted." if removal["server_restarted"] else "Server: stopped.",
            ]
            if mode == "data-only"
            else [
                f"vBot has been removed from {install.root}.",
                "Server data was removed."
                if removal["data_removed"]
                else "Server data is preserved.",
            ]
            if removal.get("removed")
            else [
                "The uninstaller has started. Application removal is not yet confirmed.",
                "Server data was removed."
                if removal["data_removed"]
                else "Server data is preserved.",
            ]
        )
        _print(removal, lines=lines)
        return 0
    if args.area == "server":
        from cli._output import exit_code_for, print_command_result, print_server_command_start

        print_server_command_start(args.command, processes.target(install))
        if args.command == "status":
            from cli.server_management import get_status

            result = get_status(processes.target(install))
            print_command_result("status", result)
            return exit_code_for("status", result)
        elif args.command == "stop":
            with exclusive(install.root, allow_removal=True):
                result = processes.stop(install)
        else:
            result = processes.start_or_restart(install, args.command)
        print_command_result(args.command, result)
        return 0 if result.ok else 1
    if args.area == "desktop":
        from cli.application.host import ApplicationFacade

        ApplicationFacade(install).open_desktop(host=args.host, port=args.port)
        print("Desktop launch requested")
        return 0
    if args.area == "rollback":
        if args.restore_data is not None and not args.yes:
            from cli.application.rollback import require_rollback_target

            point = require_rollback_target(install, restore_snapshot=args.restore_data)
            raise ApplicationError(
                f"Restoring snapshot {args.restore_data} from update {point.id} discards "
                "subsequent data changes. Nothing was changed. Confirm with "
                f"vbot rollback --restore-data {args.restore_data} --yes"
            )
        if args.restore_data is not None:
            from cli.device_management import run_refusal

            refusal = run_refusal(
                "rollback --restore-data",
                "restore the saved data yourself in a terminal; "
                "the restore can remove this Run's history",
            )
            if refusal is not None:
                raise ApplicationError(refusal)
        handoff = os.environ.get("VBOT_UPDATE_HANDOFF") if install.owns_server else None
        operation = operations.request_update(
            install, rollback=True, restore_snapshot=args.restore_data, handoff_token=handoff
        )
        if args.detach or handoff:
            _print_update_result(install, operation, handoff=bool(handoff))
            return 0
        outcome = _wait_update(install, operation)
        failed = outcome.phase != "completed"
        _print_update_result(install, outcome, failed=failed)
        return 1 if failed else 0
    if args.area == "update":
        if args.update_action == "status":
            value = operations.status(install, args.operation_id)
            if _agent_text():
                from cli.application.update_report import agent_report

                print(
                    agent_report(install, value)
                    if value
                    else "No update operation has been recorded."
                )
                return 0
            if value is not None:
                from cli.application.update_checkpoints import snapshot_state

                status_result = operations.public_result(value)
                state = snapshot_state(install, value)
                if state is not None:
                    status_result["snapshot_state"] = state
                _print(status_result)
            elif json_requested():
                print_local_json_result(None)
            else:
                _print({"message": "No update operation has been recorded"})
            return 0
        if args.update_action == "resume":
            from cli.device_management import run_refusal

            refusal = run_refusal(
                "update resume",
                f"run vbot update resume {args.operation_id} yourself in a terminal to recover "
                "the original request",
            )
            if refusal is not None:
                raise ApplicationError(refusal)
            operation = operations.recover_operations(install, operation_id=args.operation_id)
            assert operation is not None  # A named operation is returned or its read fails.
            if not args.detach and not operation.terminal:
                operation = _wait_update(install, operation, resuming=True)
            failed = operation.terminal and operation.phase not in {"completed", "prepared"}
            _print_update_result(install, operation, failed=failed)
            return 1 if failed else 0
        package: Path | None = None
        prepared_version: str | None = None
        prepared_manifest_sha256: str | None = None
        prepared_notes_expected = False
        release_version = (
            args.update_action if args.update_action not in {None, "status", "activate"} else None
        )
        if args.update_action == "activate":
            prepared = operations.status(install, args.operation_id)
            if prepared is None or prepared.phase != "prepared" or not prepared.candidate_version:
                raise ApplicationError("Select a prepared update operation to activate")
            prepared_version = prepared.candidate_version
            prepared_manifest_sha256 = prepared.candidate_manifest_sha256
            prepared_notes_expected = prepared.candidate_notes_expected
            release_version = prepared.release_version
        elif args.package:
            package = Path(args.package)
        handoff = os.environ.get("VBOT_UPDATE_HANDOFF") if not args.no_restart else None
        if handoff and not install.owns_server:
            # An Agent on another server updating a client has no local Run to resume.
            handoff = None
        options = {"release_version": release_version} if release_version is not None else {}
        if package is None:
            from cli.application import availability

            notes, reviewed = availability.review(
                install,
                selected=release_version,
                prepared=prepared_version,
                prepared_manifest_sha256=prepared_manifest_sha256,
                prepared_notes_expected=prepared_notes_expected,
                activation=not args.no_restart,
            )
            if reviewed is not None:
                options["reviewed_version_id"] = reviewed
            if not _confirm_update(notes, yes=args.yes):
                _print({"cancelled": True}, lines=["Update cancelled."])
                return 0
        operation = operations.request_update(
            install,
            package=package,
            prepared_version=prepared_version,
            prepared_manifest_sha256=prepared_manifest_sha256,
            restart=not args.no_restart,
            handoff_token=handoff,
            **options,
        )
        if args.detach or handoff:
            _print_update_result(install, operation, handoff=bool(handoff))
            return 0
        outcome = _wait_update(install, operation)
        failed = outcome.phase not in {"completed", "prepared"}
        _print_update_result(install, outcome, failed=failed)
        return 1 if failed else 0
    # Ordinary management RPCs use the installed target by default. Client-only
    # remains a remote accessor, whose explicit host/port is resolved normally.
    if install.owns_server and default_to_install:
        if getattr(args, "data_dir", None) is None:
            args.data_dir = install.server_data_directory
        if getattr(args, "port", None) is None:
            args.port = install.server_port
        if "host" not in getattr(args, "_target_arguments", {}) and getattr(args, "host", None) in {
            None,
            "127.0.0.1",
        }:
            args.host = install.server_host
    return None


def _access_command(args: argparse.Namespace, install: Installation) -> int:
    from cli.application.install import access_from_arguments
    from cli.application.state import load_installation
    from cli.application.state import operations as saved_operations
    from core.access.config import (
        AccessConfigError,
        check_bind_host,
        default_host,
        load_tls_context,
    )

    current = install.access
    if current is None:
        raise ApplicationError(
            "A Desktop Client has no server; change the access mode on the server's computer"
        )
    if args.access_action == "show":
        _print(
            _access_summary(install.server_host, current),
            lines=_access_lines(install.server_host, current),
        )
        return 0
    from cli.device_management import run_refusal

    refusal = run_refusal("application access set", "change the access mode yourself in a terminal")
    if refusal is not None:
        raise ApplicationError(refusal)
    with exclusive(install.root, "dispatch"), exclusive(install.root):
        # A concurrent access command may have just recorded a new certificate.
        install = load_installation(install.root)
        current = install.access
        assert current is not None
        if any(not item.terminal for item in saved_operations(install)):
            raise ApplicationError("Wait for the pending update before changing the access mode")
        if args.generate_certificate:
            from cli.application.certificate import generated_access

            selected = generated_access(install.root, current, args)
        else:
            selected = access_from_arguments(args.mode, args)
        keeps_transport = (
            selected.mode == current.mode and selected.direct_tls == current.direct_tls
        )
        host = args.bind_host or (
            install.server_host
            if keeps_transport and install.server_host
            else default_host(selected)
        )
        try:
            check_bind_host(selected, host)
            if selected.tls_cert is not None and selected.tls_key is not None:
                load_tls_context(selected.tls_cert, selected.tls_key)
        except AccessConfigError as exc:
            raise ApplicationError(str(exc)) from exc
        changed = dataclasses.replace(install, server_host=host, server_access=selected)
        changed.save()
        logging.getLogger("vbot.application.integration").info(
            "Server access mode changed (from=%s to=%s host=%s)",
            current.mode,
            selected.mode,
            host,
        )
        from cli.application.autostart import refresh_unit

        try:
            refresh_unit(changed)
        except (ApplicationError, OSError) as exc:
            raise ApplicationError(
                "The access settings were saved, but Autostart could not be refreshed. "
                f"Retry the same access command after resolving this failure: {exc}"
            ) from exc
    summary = _access_summary(host, selected)
    summary["applies"] = "on the next server start"
    _print(
        summary,
        lines=[
            *_access_lines(host, selected),
            "The change applies when the server starts next: vbot server restart",
        ],
    )
    return 0


def _access_summary(host: str | None, access) -> dict:
    return {"host": host, "label": access.label, **access.to_record()}


def _access_lines(host: str | None, access) -> list[str]:
    lines = [f"Access: {access.label} ({access.mode})", f"Bind address: {host}"]
    if access.allow_networks:
        lines.append(f"Also admitted networks: {', '.join(access.allow_networks)}")
    if access.allow_hosts:
        lines.append(f"Also accepted host names: {', '.join(access.allow_hosts)}")
    if access.public_url:
        lines.append(f"Public URL: {access.public_url}")
    if access.trusted_proxies:
        lines.append(f"Trusted proxies: {', '.join(access.trusted_proxies)}")
    if access.direct_tls:
        lines.append(f"TLS certificate: {access.tls_cert}")
        lines.append(f"TLS key: {access.tls_key}")
    return lines


def _answer(prompt: str) -> str | None:
    try:
        return input(prompt).strip()
    except EOFError, KeyboardInterrupt:
        return None


def _choose_removal(data: Path | None) -> str | None:
    """Ask what to remove; ``None`` cancels."""
    if data is None:
        print("This Desktop Client owns no local server or server data directory.")
        choices = {"1": "app-only"}
        print("  1) Application only")
        print("  2) Cancel")
        cancel = "2"
    else:
        choices = {"1": "app-only", "2": "data-only", "3": "all"}
        print("What do you want to remove?")
        print(f"  1) Application only (keep data at {data})")
        print(f"  2) Data only (reset {data}, keep the application)")
        print("  3) Application and data")
        print("  4) Cancel")
        cancel = "4"
    while True:
        answer = _answer(f"Selection [{cancel}]: ")
        if answer is None or answer in {"", cancel, "q", "quit", "cancel"}:
            return None
        if answer in choices:
            return choices[answer]
        print(f"Enter {', '.join([*choices, cancel])}.")


def _confirm_removal(mode: str, data: Path | None) -> bool:
    if mode == "app-only":
        return _answer("Remove the vBot application and keep its data? Type YES to continue: ") == (
            "YES"
        )
    print("WARNING: This permanently deletes settings, credentials, Agents, and Sessions.")
    print(f"Data directory: {data}")
    return _answer("Type DELETE to continue: ") == "DELETE"

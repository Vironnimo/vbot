#!/usr/bin/env python
"""Test environment manager — starts and stops a vBot server for live testing.

Usage:
    python scripts/test-env.py start [--host HOST] [--port PORT] [--data-dir DIR]
    python scripts/test-env.py stop [--host HOST] [--port PORT] [--data-dir DIR]

``start`` builds the frontend, starts the configured fake Provider and server
in the background, and waits for readiness. Prints the resolved URL and exits.

``stop`` stops the server, then its owned fake Provider.

Both subcommands delegate server lifecycle management to ``cli.server_management``.
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import shutil
import subprocess
import sys
import time
from contextlib import chdir
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

import psutil  # type: ignore[import-untyped]

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Import this checkout's packages first. Running the script puts only scripts/
# on sys.path, so from a linked worktree `cli` and `core` would otherwise
# resolve through the editable install to the main checkout's code.
if sys.path[:1] != [str(PROJECT_ROOT)]:
    sys.path.insert(0, str(PROJECT_ROOT))

from cli.server_management import (  # noqa: E402
    NON_VBOT_LISTENER_MESSAGE,
    CommandResult,
    ServerInstance,
    resolve_instance,
)
from cli.server_management import start_server as start_server_command  # noqa: E402
from cli.server_management import stop_server as stop_server_command  # noqa: E402
from core.utils.atomic import atomic_write_bytes, read_replaced_text  # noqa: E402
from core.utils.errors import ConfigError  # noqa: E402
from core.utils.file_status import exists_strict  # noqa: E402
from scripts._worktree_ports import is_port_bound  # noqa: E402

WEBUI_DIR = PROJECT_ROOT / "webui"
WEBUI_NODE_MODULES = WEBUI_DIR / "node_modules"
STARTUP_TIMEOUT_SECONDS = 15
FAKE_PROVIDER_ID = "fake"
FAKE_PROVIDER_SERVICE = "vbot-fake-provider"
FAKE_PROVIDER_ENTRY = PROJECT_ROOT / "scripts" / "fake-provider.mjs"
FAKE_PROVIDER_STARTUP_TIMEOUT_SECONDS = 5
FAKE_PROVIDER_POLL_SECONDS = 0.1
FAKE_PROVIDER_PID_FILE = "fake-provider.pid"
FAKE_PROVIDER_LOG_FILE = "fake-provider.log"


class FakeProviderInstance(NamedTuple):
    """Resolved local fake Provider process owned by one test data directory."""

    host: str
    port: int
    pid_path: Path
    log_path: Path

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"


class FakeProviderProcess(NamedTuple):
    """Persisted identity that remains safe across operating-system PID reuse."""

    pid: int
    create_time: float


def _run(cmd: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command and return the result."""
    # npm/vite emit UTF-8 regardless of the console code page.
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        cwd=cwd,
        encoding="utf-8",
        errors="replace",
    )


def _resolve_fake_provider(instance: ServerInstance) -> FakeProviderInstance | None:
    """Resolve the seeded local fake Provider, if this test instance has one."""

    settings_path = instance.data_dir / "settings.json"
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        providers = settings["providers"]
        custom = providers["custom"]
        provider = custom[FAKE_PROVIDER_ID]
        base_url = provider["base_url"]
    except KeyError, FileNotFoundError, TypeError, ValueError:
        return None

    if not isinstance(provider, dict) or provider.get("adapter") != "openai_compatible":
        return None
    if provider.get("auth") != "none" or not isinstance(base_url, str):
        return None

    try:
        parsed = urlsplit(base_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
            return None
        port = parsed.port
    except ValueError:
        return None
    if not port:
        return None

    processes_dir = instance.data_dir / "processes"
    return FakeProviderInstance(
        host="127.0.0.1",
        port=port,
        pid_path=processes_dir / FAKE_PROVIDER_PID_FILE,
        log_path=processes_dir / FAKE_PROVIDER_LOG_FILE,
    )


def _fake_provider_is_ready(instance: FakeProviderInstance, *, pid: int | None = None) -> bool:
    """Return whether the configured endpoint is the project fake Provider."""

    connection = http.client.HTTPConnection(instance.host, instance.port, timeout=0.2)
    try:
        connection.connect()
        if connection.sock is not None:
            connection.sock.settimeout(0.5)
        connection.request("GET", "/health")
        response = connection.getresponse()
        if response.status != 200:
            return False
        payload = json.loads(response.read(4096).decode("utf-8"))
    except OSError, ValueError, RecursionError, http.client.HTTPException:
        return False
    finally:
        connection.close()

    return (
        isinstance(payload, dict)
        and payload.get("service") == FAKE_PROVIDER_SERVICE
        and (pid is None or (type(payload.get("pid")) is int and payload["pid"] == pid))
    )


def _read_fake_provider_process(pid_path: Path) -> FakeProviderProcess | None:
    try:
        payload = json.loads(read_replaced_text(pid_path))
        pid = payload["pid"]
        create_time = payload["create_time"]
        if isinstance(create_time, bool) or not isinstance(create_time, (int, float)):
            return None
        create_time = float(create_time)
    except KeyError, FileNotFoundError, TypeError, ValueError, OverflowError:
        return None
    if isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid <= 0x7FFFFFFF:
        return None
    if not math.isfinite(create_time) or create_time <= 0:
        return None
    return FakeProviderProcess(pid=pid, create_time=create_time)


def _owned_fake_provider_process(
    identity: FakeProviderProcess, pid_path: Path
) -> tuple[psutil.Process, int | None] | None:
    """Resolve an owned process and the PID to expect from its health endpoint."""
    try:
        process = psutil.Process(identity.pid)
        if abs(process.create_time() - identity.create_time) > 0.001:
            return None
        command = process.cmdline()
        # Older launches passed only the script. New ones also bind the process to
        # its data directory so a copied PID file cannot stop another instance.
        if (
            len(command) not in (2, 3)
            or Path(command[0]).stem.casefold() not in {"node", "nodejs"}
            or Path(command[1]) != FAKE_PROVIDER_ENTRY
        ):
            return None
        if len(command) == 3 and Path(command[2]) != pid_path:
            return None
        # The older two-argument launch predates the PID in /health.
        return process, identity.pid if len(command) == 3 else None
    except psutil.NoSuchProcess, psutil.AccessDenied:
        # A recycled PID can belong to a protected process. Never signal it.
        return None


def start_fake_provider(instance: FakeProviderInstance) -> subprocess.Popen[bytes] | None:
    """Return the new child, or None when reusing the existing Provider."""

    identity = _read_fake_provider_process(instance.pid_path)
    if identity is not None:
        owned = _owned_fake_provider_process(identity, instance.pid_path)
        if owned is not None:
            owned_process, expected_pid = owned
            if _fake_provider_is_ready(instance, pid=expected_pid):
                return None
            if not _terminate_fake_provider_process(owned_process):
                raise RuntimeError("the previous owned fake Provider process could not be stopped")
    elif exists_strict(instance.pid_path, follow_symlinks=False):
        raise RuntimeError(
            f"invalid fake Provider record at {instance.pid_path}; "
            "check for a running Provider before removing the file"
        )

    if is_port_bound(instance.port):
        raise RuntimeError(f"port {instance.port} is occupied by another service")
    if identity is not None and _read_fake_provider_process(instance.pid_path) == identity:
        instance.pid_path.unlink(missing_ok=True)

    node = shutil.which("node")
    if node is None:
        raise RuntimeError("Node.js is required for the seeded fake Provider")

    instance.pid_path.parent.mkdir(parents=True, exist_ok=True)
    environment = {
        **os.environ,
        "VBOT_FAKE_PROVIDER_HOST": instance.host,
        "VBOT_FAKE_PROVIDER_PORT": str(instance.port),
    }
    command = [node, str(FAKE_PROVIDER_ENTRY), str(instance.pid_path)]
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    with instance.log_path.open("w", encoding="utf-8") as log_file:
        process = subprocess.Popen(
            command,
            cwd=PROJECT_ROOT,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            start_new_session=sys.platform != "win32",
        )

    try:
        create_time = psutil.Process(process.pid).create_time()
        record = {"pid": process.pid, "create_time": create_time}
        atomic_write_bytes(
            instance.pid_path,
            (json.dumps(record) + "\n").encode("utf-8"),
            replace_existing=False,
        )
        deadline = time.monotonic() + FAKE_PROVIDER_STARTUP_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            ready = _fake_provider_is_ready(instance, pid=process.pid)
            if process.poll() is not None:
                raise RuntimeError(
                    f"fake Provider exited before readiness (exit code {process.returncode})"
                )
            if ready:
                return process
            time.sleep(FAKE_PROVIDER_POLL_SECONDS)
        raise RuntimeError(f"fake Provider did not become ready at {instance.url}")
    except BaseException:
        _rollback_fake_provider(instance, process)
        raise


def _rollback_fake_provider(
    instance: FakeProviderInstance, process: subprocess.Popen[bytes]
) -> None:
    """Undo only this start, even if a concurrent command changed the PID file."""
    if not _terminate_fake_provider_process(process):
        print(f"provider-stop FAILED: could not stop child {process.pid}")
        return
    identity = _read_fake_provider_process(instance.pid_path)
    if identity is not None and identity.pid == process.pid:
        instance.pid_path.unlink(missing_ok=True)


def stop_fake_provider(server: ServerInstance) -> bool:
    """Stop the recorded process even when its entry was removed from Settings."""
    pid_path = server.data_dir / "processes" / FAKE_PROVIDER_PID_FILE
    identity = _read_fake_provider_process(pid_path)
    owned = _owned_fake_provider_process(identity, pid_path) if identity else None
    instance = _resolve_fake_provider(server)
    if owned is not None and not _terminate_fake_provider_process(owned[0]):
        print("provider-stop FAILED")
        print("  result: owned fake Provider process did not terminate")
        return False
    if instance is not None and is_port_bound(instance.port) and _fake_provider_is_ready(instance):
        print("provider-stop FAILED")
        print(
            "  result: a fake Provider is running without a verified owned process "
            f"at {instance.url}; refusing to terminate it"
        )
        return False

    if identity is not None and _read_fake_provider_process(pid_path) == identity:
        pid_path.unlink(missing_ok=True)
    if identity is not None or instance is not None:
        print("provider-stop confirmed")
    return True


def _terminate_fake_provider_process(process: psutil.Process | subprocess.Popen[bytes]) -> bool:
    """Terminate one already-validated process with a bounded kill fallback."""
    try:
        process.terminate()
        process.wait(timeout=FAKE_PROVIDER_STARTUP_TIMEOUT_SECONDS)
        return True
    except psutil.NoSuchProcess:
        return True
    except psutil.TimeoutExpired, subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=FAKE_PROVIDER_STARTUP_TIMEOUT_SECONDS)
            return True
        except psutil.Error, subprocess.TimeoutExpired, OSError:
            return False
    except psutil.Error, OSError:
        return False


def build_frontend() -> int:
    """Build the Svelte frontend for live testing. Returns 0 on success."""
    print("frontend.... building", end="", flush=True)
    npm = "npm.cmd" if sys.platform == "win32" else "npm"

    try:
        if not WEBUI_NODE_MODULES.exists():
            install_result = _run([npm, "install"], cwd=WEBUI_DIR)
            if install_result.returncode != 0:
                print(" FAILED")
                # npm writes build errors to both streams — forward everything.
                print((install_result.stdout + install_result.stderr).strip())
                return 1

        build_result = _run([npm, "run", "build"], cwd=WEBUI_DIR)
        if build_result.returncode != 0:
            print(" FAILED")
            print((build_result.stdout + build_result.stderr).strip())
            return 1
    except KeyboardInterrupt:
        print(" INTERRUPTED")
        print("  result: interrupted during frontend build")
        return 130
    except OSError as exc:
        print(" FAILED")
        print(f"  result: {exc.__class__.__name__}: {exc}")
        return 1

    print(" DONE")
    return 0


def _describe_exception(exc: BaseException) -> str:
    """Return a concise lifecycle error for automation-friendly output."""

    if isinstance(exc, KeyboardInterrupt):
        return "interrupted while waiting for local server readiness"

    message = str(exc).strip()
    if message:
        return f"{exc.__class__.__name__}: {message}"
    return exc.__class__.__name__


def _result_log_path(result: CommandResult) -> Path:
    """Return the log path for a lifecycle result."""

    return result.log_path or result.instance.log_path


def _print_failure(
    label: str,
    *,
    result_text: str,
    running_text: str,
    url: str,
    webui_text: str,
    log_path: Path,
) -> None:
    """Print a structured command failure summary."""

    print(f"{label}..... FAILED")
    print(f"  result: {result_text}")
    print(f"  running: {running_text}")
    print(f"  url: {url}")
    print(f"  webui: {webui_text}")
    print(f"  log: {log_path}")


def _running_text(result: CommandResult) -> str:
    if result.health and result.health.is_vbot:
        return "yes"
    if result.message in {"already running", "running", "started"}:
        return "yes"
    return "no"


def _webui_text(result: CommandResult) -> str:
    if result.webui is None:
        return "unknown"
    if result.webui.available:
        return "available"
    return "unavailable"


def start_server(instance: ServerInstance) -> int:
    """Start the vBot server and wait for health check. Returns 0 on success."""
    print(f"target..... {instance.url}")

    try:
        # The server runs as `python -m server.main`, which imports from its
        # working directory first; starting it from this checkout's root makes
        # it run this checkout's code wherever test-env was launched from. The
        # data dir is already resolved to an absolute path.
        with chdir(PROJECT_ROOT):
            result = start_server_command(instance, startup_timeout_seconds=STARTUP_TIMEOUT_SECONDS)
    except KeyboardInterrupt as exc:
        _print_failure(
            "server",
            result_text=_describe_exception(exc),
            running_text="no",
            url=instance.url,
            webui_text="unknown",
            log_path=instance.log_path,
        )
        return 130
    except Exception as exc:
        _print_failure(
            "server",
            result_text=_describe_exception(exc),
            running_text="no",
            url=instance.url,
            webui_text="unknown",
            log_path=instance.log_path,
        )
        return 1

    if not result.ok:
        _print_failure(
            "server",
            result_text=result.message,
            running_text=_running_text(result),
            url=result.instance.url,
            webui_text=_webui_text(result),
            log_path=_result_log_path(result),
        )
        if result.recovery_report is not None:
            print(f"  recovery_report: {result.recovery_report}")
        return 1

    for warning in result.attention:
        print(f"warning: {warning}")
    print(f"server..... {_running_text(result)}")
    print(f"url........ {result.instance.url}")
    print(f"webui...... {_webui_text(result)}")
    print(f"log........ {_result_log_path(result)}")

    return 0


def stop_server(instance: ServerInstance) -> int:
    """Stop the vBot server. Returns 0 on success."""
    try:
        result = stop_server_command(instance)
    except KeyboardInterrupt as exc:
        _print_failure(
            "stop",
            result_text=_describe_exception(exc),
            running_text="unknown",
            url=instance.url,
            webui_text="unknown",
            log_path=instance.log_path,
        )
        return 130
    except Exception as exc:
        _print_failure(
            "stop",
            result_text=_describe_exception(exc),
            running_text="unknown",
            url=instance.url,
            webui_text="unknown",
            log_path=instance.log_path,
        )
        return 1

    if result.message == NON_VBOT_LISTENER_MESSAGE:
        # A server of this data directory cannot listen on a port another program holds,
        # so nothing of this test environment is running there. The occupant stays.
        print(f"stop....... no (port {instance.port} is held by another program)")
        return 0
    if not result.ok:
        _print_failure(
            "stop",
            result_text=result.message,
            running_text=_running_text(result),
            url=result.instance.url,
            webui_text=_webui_text(result),
            log_path=_result_log_path(result),
        )
        return 1

    print("stop....... confirmed")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse test-env arguments."""
    parser = argparse.ArgumentParser(description="Manage vBot test environment")
    subparsers = parser.add_subparsers(dest="command", required=True)

    start_parser = subparsers.add_parser("start", help="Build frontend and start server")
    start_parser.add_argument("--host", default="127.0.0.1")
    start_parser.add_argument("--port", type=int)
    start_parser.add_argument("--data-dir")

    stop_parser = subparsers.add_parser("stop", help="Stop the running server")
    stop_parser.add_argument("--host", default="127.0.0.1")
    stop_parser.add_argument("--port", type=int)
    stop_parser.add_argument("--data-dir")

    args = parser.parse_args(argv)
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    return args


def main() -> int:
    args = parse_args()
    try:
        instance = resolve_instance(host=args.host, port=args.port, data_dir=args.data_dir)
    except (ConfigError, OSError, ValueError) as exc:
        print(f"target..... FAILED\n  result: {_describe_exception(exc)}")
        return 1

    try:
        if args.command == "stop":
            server_rc = stop_server(instance)
            if server_rc != 0:
                return server_rc
            return int(not stop_fake_provider(instance))

        print("Test Environment")
        print("=================")

        fake_provider = _resolve_fake_provider(instance)
        frontend_rc = build_frontend()
        if frontend_rc != 0:
            return frontend_rc

        child = None
        if fake_provider is not None:
            print(f"provider-url {fake_provider.url}")
            print(f"provider-log {fake_provider.log_path}")
            child = start_fake_provider(fake_provider)
            print("provider.... yes")

        server_rc = start_server(instance)
        if server_rc != 0:
            if child is not None and fake_provider is not None:
                _rollback_fake_provider(fake_provider, child)
            return server_rc

        print()
        print("Ready for live testing.")
        return 0
    except KeyboardInterrupt:
        print("provider.... INTERRUPTED")
        return 130
    except (OSError, ValueError, RuntimeError, psutil.Error) as exc:
        print(f"provider.... FAILED\n  result: {_describe_exception(exc)}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

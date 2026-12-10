"""Exercise a built native payload only in disposable installation/data directories."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.package_build import write_smoke_update_archive


def _output_text(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def _run(
    command: list[str],
    environment: dict[str, str],
    cwd: Path,
    transcript: list[str],
    *,
    timeout: float = 300,
) -> str:
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        transcript.append(
            "\n".join(
                (
                    f"$ {subprocess.list2cmdline(command)}",
                    f"timed out after {timeout:g} seconds",
                    "stdout:",
                    _output_text(error.stdout),
                    "stderr:",
                    _output_text(error.stderr),
                )
            )
        )
        raise
    transcript.append(
        "\n".join(
            (
                f"$ {subprocess.list2cmdline(command)}",
                f"exit code: {result.returncode}",
                "stdout:",
                result.stdout,
                "stderr:",
                result.stderr,
            )
        )
    )
    if result.returncode:
        raise RuntimeError(f"Native smoke command failed: {result.stdout}\n{result.stderr}")
    return result.stdout


def _contained_detached_update(
    cli: Path,
    python: Path,
    archive: Path,
    environment: dict[str, str],
    cwd: Path,
    transcript: list[str],
) -> dict[str, object]:
    parent_code = (
        "import subprocess,sys; "
        "from core.utils.processes import activate_process_containment; "
        "activate_process_containment(); "
        "result=subprocess.run([sys.argv[1],'update','--package',sys.argv[2],'--detach']); "
        "raise SystemExit(result.returncode)"
    )
    _run(
        [str(python), "-c", parent_code, str(cli), str(archive)],
        environment,
        cwd,
        transcript,
    )
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        outcome_value: object = json.loads(
            _run([str(cli), "update", "status"], environment, cwd, transcript)
        )
        if not isinstance(outcome_value, dict):
            raise RuntimeError("Update status did not return an object")
        outcome = outcome_value
        if outcome.get("complete"):
            return outcome
        time.sleep(0.25)
    raise RuntimeError("Detached update did not reach a terminal state")


def _copy_evidence_entry(source: Path, destination: Path) -> None:
    if source.is_symlink() or source.is_junction():
        return
    if source.is_file():
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    elif source.is_dir():
        destination.mkdir(parents=True, exist_ok=True)
        for child in source.iterdir():
            _copy_evidence_entry(child, destination / child.name)


def _write_failure_evidence(temporary: Path, evidence: Path, transcript: list[str]) -> None:
    root, data = temporary / "application", temporary / "data"
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / "command-output.txt").write_text("\n\n".join(transcript) + "\n", encoding="utf-8")
    for source, relative in (
        (root / "application.json", "application.json"),
        (root / "active-version", "active-version"),
        (root / "host.json", "host.json"),
        (root / "removal-pending.json", "removal-pending.json"),
        (root / "operations", "operations"),
        (root / "logs", "application-logs"),
        (data / "settings.json", "data/settings.json"),
        (data / "data-store.json", "data/data-store.json"),
        (data / "data-maintenance.json", "data/data-maintenance.json"),
        (data / "incidents", "data/incidents"),
        (data / "logs", "data/logs"),
    ):
        _copy_evidence_entry(source, evidence / relative)


def smoke(package: Path, *, speech: bool = False) -> None:
    if os.name != "nt":
        raise RuntimeError("Native Windows payload smoke requires Windows")
    package = package.resolve()
    versions = list((package / "versions").iterdir())
    if len(versions) != 1:
        raise RuntimeError("Supply a package containing exactly one built version")
    payload = versions[0]
    # The runner's restrictive Job is not the installation's lifetime. Give
    # the smoke its own ordinary vBot Job, permitting the updater to leave its
    # requester while the outer runner still owns every disposable process.
    # Otherwise an update or tray start tries WMI to escape the CI runner.
    code = (
        "import runpy,sys; from pathlib import Path; "
        "from core.utils.processes import activate_process_containment; "
        "activate_process_containment(); "
        "runpy.run_path(sys.argv[1])['_smoke'](Path(sys.argv[2]),Path(sys.argv[3]),"
        "speech=sys.argv[4]=='1')"
    )
    subprocess.run(
        [
            str(payload / "runtime" / "vBot.Python.exe"),
            "-c",
            code,
            str(Path(__file__).resolve()),
            str(package),
            str(payload),
            "1" if speech else "0",
        ],
        stdin=subprocess.DEVNULL,
        stdout=sys.stdout,
        stderr=sys.stderr,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=True,
    )


def _smoke(package: Path, payload: Path, *, speech: bool) -> None:
    manifest = json.loads((payload / "release.json").read_text(encoding="utf-8"))
    shape = manifest["install_shape"]
    evidence = package.parent.parent / "smoke-evidence" / shape
    temporary = Path(tempfile.mkdtemp(prefix="vbot-native-smoke-"))
    root, data = temporary / "application", temporary / "data"
    allowed = {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "USERNAME",  # Python getpass (and Torch cache discovery) needs this on Windows.
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "APPDATA",
        "PROCESSOR_ARCHITECTURE",
        "NUMBER_OF_PROCESSORS",
    }
    environment = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    environment.update(PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", PYTHONUTF8="1")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    cli = root / "vBot.exe"
    completed = False
    tray: subprocess.Popen[bytes] | None = None
    transcript: list[str] = []
    try:
        _run(
            [
                str(package / "vBot.exe"),
                "application",
                "install",
                "--root",
                str(root),
                "--payload",
                str(payload),
                "--shape",
                shape,
                "--data-dir",
                str(data),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            environment,
            temporary,
            transcript,
        )
        environment["VBOT_INSTALL_ROOT"] = str(root)
        installed = json.loads(
            _run([str(cli), "application", "status"], environment, temporary, transcript)
        )
        if installed["shape"] != shape:
            raise RuntimeError("Native installation has the wrong shape")
        initial = root / "versions" / installed["version"]
        python = initial / "runtime" / "vBot.Python.exe"
        if shape != "desktop-client":
            _run(
                [
                    str(python),
                    "-c",
                    "import subprocess; "
                    "from core.utils.himalaya_binary import require_binary; "
                    "binary = require_binary(); expected = binary.parent.parent.name; "
                    "version = subprocess.check_output([str(binary), '--version'], timeout=10); "
                    "assert version.startswith(f'himalaya v{expected} '.encode()), version",
                ],
                environment,
                temporary,
                transcript,
            )
        _run(
            [
                str(python),
                "-c",
                "import sys; assert sys.flags.isolated and sys.dont_write_bytecode",
            ],
            environment,
            temporary,
            transcript,
        )
        # The runtime must load the pinned SQLite, which lets Sessions use WAL.
        pinned_sqlite = json.loads(
            Path(__file__).with_name("sqlite.lock.json").read_text(encoding="utf-8")
        )["version"]
        _run(
            [
                str(python),
                "-c",
                "import sqlite3; "
                f"assert sqlite3.sqlite_version == {pinned_sqlite!r}, sqlite3.sqlite_version",
            ],
            environment,
            temporary,
            transcript,
        )
        if shape != "server":
            _run(
                [
                    str(initial / "runtime" / "vBot.Desktop.exe"),
                    "-c",
                    "from desktop.main import load_webview\n"
                    "load_webview()\n"
                    "import pythoncom, win32api\n"
                    "from resources.extensions.computer_use import windows_target, _uia_worker\n"
                    "from webview.platforms import winforms",
                ],
                environment,
                temporary,
                transcript,
                timeout=30,
            )
            _run(
                [
                    str(python),
                    "-c",
                    "from desktop.speech.capture import encode_wav; "
                    "from desktop.speech.server_client import _compress_pcm_recording; "
                    "wav = encode_wav(bytes(96000), 48000); "
                    "flac = _compress_pcm_recording(wav, check_cancel=lambda: None); "
                    "assert flac and flac.startswith(b'fLaC') and len(flac) < len(wav)",
                ],
                environment,
                temporary,
                transcript,
            )
        if speech:
            if shape != "server":
                raise RuntimeError("Native speech smoke requires the server package shape")
            _run(
                [
                    str(python),
                    str(Path(__file__).with_name("smoke_speech.py")),
                    "--data-dir",
                    str(data),
                ],
                environment,
                temporary,
                transcript,
                timeout=1800,
            )
        if shape != "desktop-client":
            _run([str(cli), "server", "start"], environment, temporary, transcript)
            _run([str(cli), "server", "status"], environment, temporary, transcript)
        # A distinct local identity exercises the complete independent updater,
        # including snapshot/verification/normal restart for server shapes.
        candidate_id = "smoke_" + installed["version"][:110]
        archive = write_smoke_update_archive(payload, temporary, manifest, version_id=candidate_id)
        if shape == "desktop-client":
            _run(
                [str(cli), "update", "--package", str(archive)],
                environment,
                temporary,
                transcript,
            )
            outcome = json.loads(
                _run([str(cli), "update", "status"], environment, temporary, transcript)
            )
        else:
            outcome = _contained_detached_update(
                cli, python, archive, environment, temporary, transcript
            )
        active = (root / "active-version").read_text(encoding="ascii").strip()
        if outcome["phase"] != "completed" or active != candidate_id:
            raise RuntimeError(f"Native update did not verify its candidate: {outcome}")
        if shape != "desktop-client":
            _run([str(cli), "server", "stop"], environment, temporary, transcript)
        tray = subprocess.Popen(
            [str(cli)],
            cwd=temporary,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        deadline = time.monotonic() + 90
        while not (root / "host.json").is_file():
            if tray.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("The native tray host did not initialize")
            time.sleep(0.1)
        _run([str(cli), "application", "exit"], environment, temporary, transcript)
        if tray.wait(timeout=30) != 0:
            raise RuntimeError("The native tray host did not exit cleanly")
        _run(
            [
                str(python),
                "-c",
                "from cli.application.packages import validate_release; "
                "from pathlib import Path; import sys; "
                "[validate_release(Path(p)) for p in sys.argv[1:]]",
                str(initial),
                str(root / "versions" / candidate_id),
            ],
            environment,
            temporary,
            transcript,
        )
        completed = True
        print(f"Native {shape} install, update, tray, lifecycle and immutable inventory verified")
    finally:
        if tray is not None and tray.poll() is None:
            tray.terminate()
            tray.wait(timeout=10)
        if not completed and cli.exists() and shape != "desktop-client":
            try:
                _run([str(cli), "server", "stop"], environment, temporary, transcript)
            except Exception as error:
                print(f"Disposable server cleanup needs attention: {error}")
        if completed:
            shutil.rmtree(temporary)
        else:
            try:
                _write_failure_evidence(temporary, evidence, transcript)
            except OSError as error:
                print(f"Native smoke failure evidence could not be copied: {error}")
            else:
                print(f"Native smoke failure evidence copied to {evidence}")
            print(f"Native smoke evidence retained at {temporary}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--speech", action="store_true")
    arguments = parser.parse_args()
    smoke(arguments.package, speech=arguments.speech)

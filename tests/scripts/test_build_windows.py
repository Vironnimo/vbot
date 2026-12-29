from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cli.application.payload import APP_DESKTOP_TARGET, SHAPES
from cli.application.state import exclusive
from desktop import _windows
from scripts import build_windows
from scripts.windows import native_hosts
from vbot_extension_sdk import SDK_VERSION


def test_build_command_preserves_failure_output() -> None:
    with pytest.raises(build_windows.BuildError, match="build-tool-error"):
        native_hosts.run_tool(
            [sys.executable, "-c", "import sys; sys.stderr.write('build-tool-error'); sys.exit(7)"]
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console allocation")
def test_build_tool_has_no_console_when_builder_has_none(tmp_path: Path) -> None:
    probe = tmp_path / "console_probe.py"
    probe.write_text(
        "import ctypes, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from scripts.windows import native_hosts\n"
        "assert not ctypes.windll.kernel32.GetConsoleWindow()\n"
        "child = ('import ctypes, sys; '"
        "'sys.exit(23 if ctypes.windll.kernel32.GetConsoleWindow() else 0)')\n"
        "native_hosts.run_tool([sys.executable, '-c', child])\n"
        "print('windowless-build-completed')\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(probe), str(Path(build_windows.__file__).parent.parent)],
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "windowless-build-completed"


_PINNED_SQLITE = b"pinned sqlite"


def _source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    for directory in (
        "changelog",
        "core",
        "cli",
        "server",
        "desktop",
        "resources",
        "webui/dist",
        "vbot_extension_sdk",
    ):
        path = source / directory
        path.mkdir(parents=True)
        (path / "included.txt").write_text(directory, encoding="utf-8")
    (source / "desktop" / "icon.ico").write_bytes(b"icon")
    for filename in (*APP_DESKTOP_TARGET, "resources/extensions/computer_use/extension.py"):
        path = source / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Computer Use module\n", encoding="utf-8")
    (source / "scripts" / "windows").mkdir(parents=True)
    for shape in SHAPES:
        (source / "scripts" / "windows" / f"requirements-{shape}.lock").write_text(
            "example==1.0 --hash=sha256:abc\n", encoding="utf-8"
        )
    (source / "scripts/windows/requirements-build.lock").write_text(
        "setuptools==82.0.1 --hash=sha256:abc\n", encoding="utf-8"
    )
    # The runtime fixture already carries the pinned library, so nothing downloads.
    (source / "scripts/windows/sqlite.lock.json").write_text(
        json.dumps(
            {
                "version": "3.53.4",
                "url": "https://sqlite.org/never-download.zip",
                "archive_sha3_256": "0" * 64,
                "library_sha256": hashlib.sha256(_PINNED_SQLITE).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    (source / "desktop" / "windows.config").write_text("dpi-config", encoding="utf-8")
    (source / "core" / "__pycache__").mkdir()
    (source / "core" / "__pycache__" / "bad.pyc").write_bytes(b"bad")
    (source / "tests").mkdir()
    (source / "docs").mkdir()
    for filename in build_windows.APP_FILES:
        (source / filename).write_text(filename, encoding="utf-8")
    (source / "pyproject.toml").write_text(
        "[tool.vbot.package]\nserver-access-protocol = 1\n", encoding="utf-8"
    )
    for dependency, target, name in (
        ("ripgrep", "x86_64-pc-windows-msvc", "rg.exe"),
        ("himalaya", "x86_64-windows", "himalaya.exe"),
    ):
        native = source / f"resources/native/{dependency}/fixture/{target}/{name}"
        native.parent.mkdir(parents=True)
        native.write_bytes(name.encode())
        artifact = {
            "binary_sha256": hashlib.sha256(native.read_bytes()).hexdigest(),
            "sha256": "0" * 64,
            "url": "https://example.invalid/never-download.zip",
        }
        (source / f"resources/{dependency}.lock.json").write_text(
            json.dumps({"version": "fixture", "artifacts": {target: artifact}})
        )
    return source


def _runtime(tmp_path: Path) -> Path:
    runtime = tmp_path / "runtime"
    (runtime / "Lib" / "site-packages").mkdir(parents=True)
    (runtime / "Lib" / "venv").mkdir()
    (runtime / "Lib" / "venv" / "__init__.py").write_text("", encoding="utf-8")
    (runtime / "Lib" / "ensurepip").mkdir()
    (runtime / "Lib" / "ensurepip" / "__init__.py").write_text("", encoding="utf-8")
    (runtime / "python.exe").write_bytes(b"python")
    (runtime / build_windows.RUNTIME_DLL).write_bytes(b"dll")
    (runtime / "DLLs").mkdir()
    (runtime / "DLLs" / "sqlite3.dll").write_bytes(_PINNED_SQLITE)
    return runtime


@pytest.fixture(autouse=True)
def pip_commands(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record the builder's dependency installs instead of running pip."""
    commands: list[list[str]] = []

    def install(command: list[str], *, timeout: float | None = None) -> None:
        del timeout
        commands.append(command)
        if "--no-binary=proxy-tools" in command:
            site = Path(command[command.index("--target") + 1])
            package = site / "proxy_tools"
            package.mkdir()
            (package / "__init__.py").touch()

    monkeypatch.setattr(build_windows, "run_tool", install)
    return commands


@pytest.fixture
def packaged_bytecode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use real CPython for fixtures whose native hosts are only placeholder bytes."""
    from scripts.package_build import compile_bytecode

    def compile_with_test_runtime(root: Path, interpreter: Path) -> None:
        assert interpreter == root / "runtime" / "vBot.Python.exe"
        compile_bytecode(root, Path(sys.executable))

    monkeypatch.setattr(build_windows, "compile_bytecode", compile_with_test_runtime)


def test_only_the_root_bootstraps_are_compiled_as_stable_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(native_hosts, "require_tool", lambda name: name)
    monkeypatch.setattr(native_hosts, "run_tool", lambda command: commands.append(list(command)))

    native_hosts.compile_hosts(_source(tmp_path), tmp_path / "runtime", version="1.0.0")

    stable = {
        Path(command[command.index("/link") - 1].removeprefix("/Fe:")).name
        for command, compiled in zip(commands[2::3], commands[1::3], strict=True)
        if "/DVBOT_STABLE_BOOTSTRAP" in compiled
    }
    assert len(commands) == 3 * len(native_hosts.HOSTS)
    assert stable == {"vBot.exe", "vBot.GUI.exe"}


@pytest.mark.parametrize(
    ("shape", "present", "absent"),
    [
        (
            "server",
            ("server", "resources", "webui/dist", "desktop/icon.ico"),
            ("desktop/included.txt",),
        ),
        ("server-desktop", ("server", "resources", "webui/dist", "desktop/windows.config"), ()),
        (
            "desktop-client",
            (
                "desktop/windows.config",
                "resources/extensions/computer_use/target.py",
                "resources/extensions/computer_use/windows_target.py",
                "resources/extensions/computer_use/_capture.py",
                "resources/extensions/computer_use/_quick_capture.py",
                "resources/extensions/computer_use/_imaging.py",
                "resources/extensions/computer_use/_win_accessibility.py",
                "resources/extensions/computer_use/_uia_worker.py",
                "resources/extensions/computer_use/_remote_wire.py",
                "resources/extensions/computer_use/extension.json",
                "resources/extensions/computer_use/desktop.py",
                "resources/extensions/terminal/extension.json",
                "resources/extensions/terminal/desktop.py",
                "resources/extensions/wakeword/extension.json",
                "resources/extensions/wakeword/desktop.py",
            ),
            (
                "server",
                "webui",
                "resources/included.txt",
                "resources/native",
                "resources/extensions/computer_use/extension.py",
            ),
        ),
    ],
)
def test_copy_application_respects_shape_and_exclusions(
    tmp_path: Path, shape: str, present: tuple[str, ...], absent: tuple[str, ...]
) -> None:
    destination = tmp_path / "app"
    source = _source(tmp_path)
    sdk_path = Path("resources/sdk/vbot-extension-sdk-1.2.0.tgz")
    (source / sdk_path).parent.mkdir(parents=True, exist_ok=True)
    (source / sdk_path).write_bytes(b"built extension SDK")
    page_web = Path("resources/extensions/fixture/web")
    font = Path("assets/geist-sans-variable-9A2zc_Nm.woff2")
    local_font = Path("assets/geist-mono-variable-kA3c2f_V.woff2")
    for root in (source / page_web, source / "webui/dist"):
        (root / "assets").mkdir(parents=True)
        (root / font).write_bytes(b"wOF2 shared")
        (root / local_font).write_bytes(b"wOF2 " + root.name.encode())
        (root / "fonts").mkdir()
        (root / "fonts/OFL.txt").write_text("Font license", encoding="utf-8")

    build_windows.copy_application(source, destination, shape, platform=build_windows.PLATFORM)

    assert (destination / "changelog" / "included.txt").is_file()
    assert (destination / "vbot_extension_sdk").exists()
    assert (
        destination / f"resources/sdk/vbot_extension_sdk-{SDK_VERSION}-py3-none-any.whl"
    ).is_file()

    if shape == "desktop-client":
        assert not (destination / sdk_path).exists()
    else:
        assert (
            destination / "resources/native/himalaya/fixture/x86_64-windows/himalaya.exe"
        ).read_bytes() == b"himalaya.exe"
        assert (destination / sdk_path).read_bytes() == b"built extension SDK"
        assert not (destination / page_web / font).exists()
        marker = destination / page_web / ".vbot-shared-fonts" / (font.name + ".ref")
        assert marker.read_bytes() == b""
        assert (destination / "webui/dist" / font).read_bytes() == b"wOF2 shared"
        assert (destination / page_web / local_font).read_bytes() == b"wOF2 web"
        assert (destination / page_web / "fonts/OFL.txt").is_file()
        assert (destination / "webui/dist/fonts/OFL.txt").is_file()
        assert (source / page_web / font).read_bytes() == b"wOF2 shared"

    for relative in present:
        assert (destination / relative).exists()
    for relative in absent:
        assert not (destination / relative).exists()
    assert not (destination / "tests").exists()
    assert not (destination / "docs").exists()
    assert not (destination / "core" / "__pycache__").exists()


def test_copy_application_rejects_source_links(tmp_path: Path) -> None:
    source = _source(tmp_path)
    link = source / "core" / "linked.py"
    try:
        link.symlink_to(source / "core" / "included.txt")
    except OSError:
        pytest.skip("creating symlinks is unavailable")

    with pytest.raises(build_windows.BuildError, match="contains a link"):
        build_windows.copy_application(
            source, tmp_path / "app", "server", platform=build_windows.PLATFORM
        )


def test_runtime_ships_only_locked_packages(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    (runtime / "Lib" / "site-packages" / "ambient_package").mkdir()

    destination = tmp_path / "copy"
    build_windows.copy_runtime(runtime, destination, app_source=_source(tmp_path), shape="server")

    assert not (destination / "Lib" / "site-packages" / "ambient_package").exists()
    assert (runtime / "Lib" / "site-packages" / "ambient_package").is_dir()


def test_runtime_rejects_a_different_cpython_minor(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    (runtime / build_windows.RUNTIME_DLL).rename(runtime / "python313.dll")

    with pytest.raises(build_windows.BuildError, match=f"CPython {build_windows.PYTHON_VERSION}"):
        build_windows.copy_runtime(
            runtime,
            tmp_path / "copy",
            app_source=_source(tmp_path),
            shape="server",
        )


def test_runtime_omits_root_python_alias_links(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    aliases = ("python3.exe", f"python{build_windows.PYTHON_VERSION}.exe")
    for alias in aliases:
        try:
            (runtime / alias).symlink_to(runtime / "python.exe")
        except OSError:
            pytest.skip("creating symlinks is unavailable")

    destination = tmp_path / "copy"
    build_windows.copy_runtime(
        runtime,
        destination,
        app_source=_source(tmp_path),
        shape="server",
    )

    assert (destination / "python.exe").read_bytes() == b"python"
    assert not any((destination / alias).exists() for alias in aliases)
    assert all((runtime / alias).is_symlink() for alias in aliases)


def test_runtime_copy_installs_the_pinned_sqlite_without_touching_the_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _runtime(tmp_path)
    (runtime / "DLLs" / "sqlite3.dll").write_bytes(b"cpython sqlite")
    source = _source(tmp_path)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("sqlite3.dll", _PINNED_SQLITE)
    archive = buffer.getvalue()
    lock_path = source / "scripts/windows/sqlite.lock.json"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["archive_sha3_256"] = hashlib.sha3_256(archive).hexdigest()
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    monkeypatch.setattr("cli.application.runtime_sqlite._download", lambda _url: archive)

    destination = tmp_path / "copy"
    build_windows.copy_runtime(runtime, destination, app_source=source, shape="server")

    assert (destination / "DLLs" / "sqlite3.dll").read_bytes() == _PINNED_SQLITE
    assert (runtime / "DLLs" / "sqlite3.dll").read_bytes() == b"cpython sqlite"


@pytest.mark.parametrize("relative", ("unrelated.exe", "Lib/python3.exe"))
def test_runtime_rejects_unexcluded_links(tmp_path: Path, relative: str) -> None:
    runtime = _runtime(tmp_path)
    link = runtime / relative
    try:
        link.symlink_to(runtime / "python.exe")
    except OSError:
        pytest.skip("creating symlinks is unavailable")

    with pytest.raises(build_windows.BuildError, match="contains a link"):
        build_windows.copy_runtime(
            runtime,
            tmp_path / "copy",
            app_source=_source(tmp_path),
            shape="server",
        )


@pytest.mark.parametrize("shape", SHAPES)
def test_runtime_provisioning_uses_shape_lock_with_hashes(
    tmp_path: Path, pip_commands: list[list[str]], shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(tmp_path)
    lock = source / "scripts" / "windows" / f"requirements-{shape}.lock"
    runtime = _runtime(tmp_path)

    model_directory = tmp_path / "copy/Lib/site-packages/pyopen_wakeword/models"
    record = build_windows.run_tool

    def install(command: list[str]) -> None:
        record(command)
        if "--target" in command:
            model_directory.mkdir(parents=True)
            for name in ("embedding_model", "melspectrogram", "hey_jarvis", "okay_nabu"):
                (model_directory / f"{name}.tflite").write_bytes(b"model")

    monkeypatch.setattr(build_windows, "run_tool", install)

    build_windows.copy_runtime(runtime, tmp_path / "copy", app_source=source, shape=shape)

    assert sorted(path.stem for path in model_directory.iterdir()) == [
        "embedding_model",
        "melspectrogram",
    ]

    command = pip_commands[-1]
    assert command[:5] == [sys.executable, "-B", "-m", "pip", "--python"]
    assert "--require-hashes" in command
    assert "--only-binary=:all:" in command
    assert "--no-compile" in command
    assert "--no-build-isolation" in command
    assert command[-2:] == ["-r", str(lock)]
    if shape == "server":
        assert len(pip_commands) == 1
        assert command[5] == str(runtime / "python.exe")
        assert not any(argument.startswith("--no-binary") for argument in command)
    else:
        creation, backend, _ = pip_commands
        assert creation[:5] == [str(runtime / "python.exe"), "-B", "-m", "venv", "--without-pip"]
        assert not Path(creation[-1]).exists()
        assert Path(command[5]).is_relative_to(Path(creation[-1]))
        assert backend[:6] == command[:6]
        assert "--require-hashes" in backend
        assert "--only-binary=:all:" in backend
        assert backend[-2:] == ["-r", str(source / "scripts/windows/requirements-build.lock")]
        assert "--no-binary=proxy-tools" in command
        assert "--no-cache-dir" in command


def test_runtime_cache_reuses_a_runtime_only_for_the_same_inputs(
    tmp_path: Path, pip_commands: list[list[str]]
) -> None:
    source = _source(tmp_path)
    runtime = _runtime(tmp_path)

    def prepare(name: str) -> Path:
        destination = tmp_path / name
        build_windows.prepare_runtime(
            runtime, destination, app_source=source, shape="server", cache=tmp_path / "cache"
        )
        return destination

    prepare("first")
    reused = prepare("second")
    assert len(pip_commands) == 1
    assert (reused / "python.exe").read_bytes() == b"python"
    assert (reused / "Lib" / "site-packages").is_dir()

    lock = source / "scripts" / "windows" / "requirements-server.lock"
    lock.write_text(lock.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8")
    prepare("third")
    (runtime / "python.exe").write_bytes(b"python, upgraded")
    upgraded = prepare("fourth")
    assert len(pip_commands) == 3
    assert (upgraded / "python.exe").read_bytes() == b"python, upgraded"
    build_lock = source / "scripts/windows/requirements-build.lock"
    build_lock.write_text(build_lock.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8")
    prepare("fifth")
    assert len(pip_commands) == 4

    cache = tmp_path / "cache"
    with exclusive(cache, "runtime-server"):
        (runtime / "python.exe").write_bytes(b"concurrent build")
        private = prepare("concurrent")
        assert (private / "python.exe").read_bytes() == b"concurrent build"
        assert (cache / "server" / "runtime" / "python.exe").read_bytes() == b"python, upgraded"


def test_desktop_runtime_cache_rejects_proxy_tools_without_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(tmp_path)
    runtime = _runtime(tmp_path)
    cache = tmp_path / "cache"
    module = Path("Lib/site-packages/proxy_tools/__init__.py")
    complete_wheel = False
    installs = 0

    def install(command: list[str]) -> None:
        nonlocal installs
        if "--target" not in command:
            return
        installs += 1
        site = Path(command[command.index("--target") + 1])
        (site / "proxy_tools-0.1.0.dist-info").mkdir()
        if complete_wheel:
            package = site / "proxy_tools"
            package.mkdir()
            (package / "__init__.py").touch()

    monkeypatch.setattr(build_windows, "run_tool", install)

    def prepare(name: str) -> Path:
        destination = tmp_path / name
        build_windows.prepare_runtime(
            runtime, destination, app_source=source, shape="desktop-client", cache=cache
        )
        return destination

    with pytest.raises(build_windows.BuildError):
        prepare("missing")
    entry = cache / "desktop-client"
    assert not (entry / "key").exists()

    complete_wheel = True
    assert (prepare("first") / module).is_file()
    assert (prepare("reused") / module).is_file()
    assert installs == 2

    (entry / "runtime" / module).unlink()
    assert (prepare("repaired") / module).is_file()
    assert installs == 3


def test_build_writes_complete_hashed_manifest_and_rooted_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, packaged_bytecode: None
) -> None:
    source = _source(tmp_path)
    (source / ".git").mkdir()
    revision = "abcdef1234567890" + "0" * 24
    parent = "b" * 40

    def git(_source, command, *args):
        stdout = f"{revision}\0{parent}\0subject\n" if command == "log" else ""
        return subprocess.CompletedProcess(args, 0, stdout, "")

    monkeypatch.setattr("scripts.package_build._git", git)
    (source / "core/__init__.py").write_text("value = 42\n", encoding="utf-8")
    runtime = _runtime(tmp_path)

    def fake_compile(
        source_path: Path, output: Path, *, role: str, version: str, stable: bool = False
    ) -> None:
        del source_path, version
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(f"{role}:{stable}".encode())

    monkeypatch.setattr(native_hosts, "compile_host", fake_compile)
    args = argparse.Namespace(
        source=str(source),
        runtime=str(runtime),
        output=str(tmp_path / "build"),
        shape="server",
        version="0.4.0",
        revision=revision,
        release_mode=False,
        split_packages=False,
        update_parts_only=False,
        channel="main",
        signing_key_env="UNUSED",
        runtime_cache=None,
        committed_at=None,
    )
    package = build_windows.build(args)
    version_root = package / "versions" / "v0_4_0_abcdef123456"
    manifest = json.loads((version_root / "release.json").read_text(encoding="utf-8"))

    assert manifest["schema_version"] == 1
    assert manifest["bootstrap_protocol"] == 1
    assert manifest["platform"] == "windows-x86_64"
    assert manifest["install_shape"] == "server"
    assert manifest["channel"] == "main"
    identity = json.loads((tmp_path / "build" / "artifacts" / "vbot-release.json").read_text())
    assert identity == {
        "schema_version": 1,
        "version_id": "v0_4_0_abcdef123456",
        "version": "0.4.0",
        "revision": revision,
        "channel": "main",
    }
    assert set(manifest["files"]) == {
        path.relative_to(version_root).as_posix()
        for base in (version_root / "app", version_root / "runtime")
        for path in base.rglob("*")
        if path.is_file()
    }
    for relative, digest in manifest["files"].items():
        assert digest == hashlib.sha256((version_root / relative).read_bytes()).hexdigest()
    assert (package / "vBot.exe").read_bytes() == (
        version_root / "runtime" / "vBot.exe"
    ).read_bytes()

    artifacts = tmp_path / "build" / "artifacts"
    archive = artifacts / "vbot-windows-x86_64-server.zip"
    for path in (
        version_root / "release.json",
        artifacts / "vbot-release.json",
        artifacts / "vbot-windows-x86_64-server-runtime-inventory.json",
    ):
        data = path.read_bytes()
        assert data.endswith(b"\n") and b"\r" not in data
    with zipfile.ZipFile(archive) as bundle:
        names = set(bundle.namelist())
        assert json.loads(bundle.read("app/build-history.json")) == {
            revision: [[parent], "subject"]
        }
    assert (package / "vBot.GUI.exe").read_bytes() == (
        version_root / "runtime/vBot.GUI.exe"
    ).read_bytes()
    assert "runtime/vBot.GUI.exe" in names
    assert "release.json" in names
    assert "app/core/included.txt" in names
    assert "runtime/vBot.Server.exe" in names
    assert any(name.startswith("app/core/__pycache__/") and name.endswith(".pyc") for name in names)
    assert all(not name.startswith("versions/") for name in names)


def test_release_build_fails_closed_without_signing_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        native_hosts, "compile_host", lambda *args, **kwargs: args[1].write_bytes(b"exe")
    )
    monkeypatch.delenv("MISSING_SIGNING_KEY", raising=False)
    args = argparse.Namespace(
        source=str(_source(tmp_path)),
        runtime=str(_runtime(tmp_path)),
        output=str(tmp_path / "build"),
        shape="desktop-client",
        version="1.0.0",
        revision="abcdef",
        release_mode=True,
        split_packages=False,
        update_parts_only=False,
        channel="release",
        signing_key_env="MISSING_SIGNING_KEY",
        runtime_cache=None,
        committed_at=None,
    )
    with pytest.raises(build_windows.BuildError, match="requires signing key environment"):
        build_windows.build(args)


@pytest.mark.parametrize("split", [False, True])
def test_release_archive_signature_covers_raw_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, packaged_bytecode: None, split: bool
) -> None:
    monkeypatch.setattr(
        native_hosts, "compile_host", lambda *args, **kwargs: args[1].write_bytes(b"exe")
    )
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("TEST_SIGNING_KEY", base64.b64encode(key.private_bytes_raw()).decode())
    monkeypatch.setattr(build_windows, "verify_release_source", lambda source, revision: None)
    source = _source(tmp_path)
    if split:
        with (source / "pyproject.toml").open("a", encoding="utf-8") as file:
            file.write("split-package-protocol = 1\n")
    args = argparse.Namespace(
        source=str(source),
        runtime=str(_runtime(tmp_path)),
        output=str(tmp_path / "build"),
        shape="desktop-client",
        version="1.0.0",
        revision="abcdef",
        release_mode=True,
        split_packages=False,
        update_parts_only=False,
        channel="release",
        signing_key_env="TEST_SIGNING_KEY",
        runtime_cache=None,
        committed_at=None,
    )
    build_windows.build(args)

    artifacts = tmp_path / "build" / "artifacts"
    public = base64.b64encode(key.public_key().public_bytes_raw())
    assert (artifacts / "release-public-key.txt").read_bytes() == public + b"\n"
    identity = json.loads((artifacts / "vbot-release.json").read_text(encoding="utf-8"))
    assert identity.get("split_package_protocol") == (1 if split else None)
    suffixes = ("", "-app", "-runtime") if split else ("",)
    expected = {f"vbot-windows-x86_64-desktop-client{suffix}.zip" for suffix in suffixes}
    assert expected == {path.name for path in artifacts.glob("*.zip")}
    for name in expected:
        archive = artifacts / name
        encoded = archive.with_suffix(".zip.sig").read_bytes()
        assert encoded.endswith(b"\n")
        signature = base64.b64decode(encoded.removesuffix(b"\n"), validate=True)
        key.public_key().verify(signature, hashlib.sha256(archive.read_bytes()).digest())


def test_installer_bootstraps_application_and_stops_before_uninstall() -> None:
    script = (Path(build_windows.__file__).parent / "windows" / "vbot.iss").read_text(
        encoding="utf-8"
    )

    assert (
        'Name: "{group}\\vBot Desktop"; Filename: "{app}\\vBot.GUI.exe"; Parameters: "desktop"; '
        f'AppUserModelID: "{_windows.DESKTOP_APP_ID}"' in script
    )
    assert "application install --root" in script
    assert "DefaultDirName={localappdata}\\Programs\\vBot" in script
    assert "{param:VBOTDATA|{%USERPROFILE}\\.vbot}" in script
    assert "ExpandConstant('{tmp}\\vbot-payload')" in script
    assert "--shape {#InstallShape}" in script
    # Interactive Inno users can enter the same browser setup; silent installs
    # remain automation-safe and let their invoking script select an accessor.
    assert 'Parameters: "setup --browser --if-needed"' in script
    assert "Flags: postinstall skipifsilent runhidden" in script
    assert "function PrepareToInstall(var NeedsRestart: Boolean): String;" in script
    assert "FileExists(ExpandConstant('{app}\\application.json'))" in script
    assert "Use vbot update" in script
    assert "not DirExists(ExpandConstant('{app}\\.install-pending'))" in script
    assert r"ExtractTemporaryFiles('{tmp}\vbot-payload\*')" in script
    assert r"ExecAndLogOutput(ExpandConstant('{tmp}\vbot-payload\runtime\vBot.exe')" in script
    assert "RunPackageInstaller('--defer-completion')" in script
    assert "RunPackageInstaller('--finish')" in script
    assert 'DestDir: "{app}"' not in script
    assert "function InitializeUninstall(): Boolean;" in script
    assert "'server stop'" in script
    assert "SuppressibleMsgBox(" in script
    assert "MsgBox(" not in script.replace("SuppressibleMsgBox(", "")


@pytest.mark.parametrize("role", ["desktop", "server", "python"])
def test_native_host_manifest_matches_role(tmp_path: Path, monkeypatch, role: str) -> None:
    commands = []
    source = Path(build_windows.__file__).parent.parent
    monkeypatch.setattr(native_hosts, "require_tool", lambda name: name)
    monkeypatch.setattr(native_hosts, "run_tool", lambda command: commands.append(list(command)))
    native_hosts.compile_host(source, tmp_path / "host.exe", role=role, version="1.0.0")
    expected = "desktop.manifest" if role == "desktop" else "launcher.manifest"
    manifest_path = (source / "scripts" / "windows" / expected).resolve()
    assert f'/dVBOT_MANIFEST_PATH="{manifest_path}"' in commands[0]
    manifest = ElementTree.parse(manifest_path)
    settings = "{http://schemas.microsoft.com/SMI/2016/WindowsSettings}"
    long_paths = manifest.find(f".//{settings}longPathAware")
    assert long_paths is not None and long_paths.text == "true"
    dpi = manifest.find(f".//{settings}dpiAwareness")
    assert dpi is not None and dpi.text == "PerMonitorV2"
    compatibility = "{urn:schemas-microsoft-com:compatibility.v1}"
    os_entry = manifest.find(f".//{compatibility}supportedOS")
    assert os_entry is not None
    assert os_entry.attrib["Id"] == "{8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a}"


def test_compile_host_constructs_msvc_abi_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []
    source = _source(tmp_path)
    monkeypatch.setattr(native_hosts, "require_tool", lambda name: name)
    monkeypatch.setattr(native_hosts, "run_tool", lambda command: commands.append(list(command)))

    native_hosts.compile_host(source, tmp_path / "vBot.Server.exe", role="server", version="2.3.4")

    assert commands[0][0] == "llvm-rc"
    assert any("VBOT_ICON_PATH" in argument for argument in commands[0])
    assert any("VBOT_MANIFEST_PATH" in argument for argument in commands[0])
    manifest = (Path(build_windows.__file__).parent / "windows" / "launcher.manifest").read_text(
        encoding="utf-8"
    )
    assert "<longPathAware" in manifest
    assert ">true</longPathAware>" in manifest
    assert commands[1][0] == "clang-cl"
    assert '/DVBOT_ROLE=L"server"' in commands[1]
    assert "/SUBSYSTEM:CONSOLE" in commands[2]

    for role in ("python", "desktop"):
        commands.clear()
        native_hosts.compile_host(
            source, tmp_path / f"vBot.{role.title()}.exe", role=role, version="2.3.4"
        )
        assert "/SUBSYSTEM:CONSOLE" in commands[2]


@pytest.fixture(scope="module")
def native_stdlib() -> bytes:
    """CI prepares the archive before workers start reading a cold standard library."""
    prepared = os.environ.get("VBOT_TEST_NATIVE_STDLIB")
    return Path(prepared).read_bytes() if prepared else build_native_stdlib()


def build_native_stdlib() -> bytes:
    """Build the private python.zip from the interpreter that runs the tests."""
    import sysconfig

    lib = Path(sysconfig.get_path("stdlib"))
    omitted = {"__pycache__", "site-packages", "test", "tests", "ensurepip", "idlelib", "tkinter"}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for folder, directories, files in lib.walk():
            directories[:] = [name for name in directories if name not in omitted]
            for name in files:
                if name.endswith(".py"):
                    path = folder / name
                    archive.writestr(path.relative_to(lib).as_posix(), path.read_bytes())
    return buffer.getvalue()


@pytest.mark.skipif(
    sys.platform != "win32" or not shutil.which("clang-cl") or not shutil.which("llvm-rc"),
    reason="Windows native compiler required",
)
@pytest.mark.parametrize(
    "role, stable",
    [("host", True), ("update", False), ("gui", True), ("server", False), ("desktop", False)],
)
def test_native_host_reports_a_missing_runtime_and_runs_the_private_one(
    tmp_path, role, stable, native_stdlib
):
    # One compiled host per role serves every phase; compiling costs about a second.
    root = tmp_path / "native-host"
    runtime = root / "versions" / "rel_test" / "runtime"
    runtime.mkdir(parents=True)
    output = root / "vBot.exe" if stable else runtime / f"vBot.{role.title()}.exe"
    (root / "active-version").write_text("rel_test\n", encoding="ascii")
    native_hosts.compile_host(
        Path(build_windows.__file__).parent.parent,
        output,
        role=role,
        version="0.4.3",
    )
    # Without its runtime, a host exits with a report instead of waiting on a
    # dialog; the Desktop and GUI companion report failures in a dialog.
    if role not in {"gui", "desktop"}:
        process = subprocess.Popen(
            [str(output), "--help"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            stdout, stderr = process.communicate(timeout=15)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
        assert process.returncode == 111
        assert not stdout
        assert b"[ERROR]" in stderr
        assert str(output).encode("utf-8") in stderr

    python_root = Path(sys.base_prefix)
    dll_name = f"python{sys.version_info.major}{sys.version_info.minor}.dll"
    shutil.copy2(python_root / dll_name, runtime / dll_name)
    for dependency in python_root.glob("vcruntime*.dll"):
        shutil.copy2(dependency, runtime / dependency.name)
    (runtime / "python.zip").write_bytes(native_stdlib)
    # Keep checking the launcher's private Lib search path as well.
    (runtime / "Lib").mkdir()
    (runtime / "Lib" / "host_probe.py").write_text("import sys\nprint(sys.flags.utf8_mode)\n")
    expected = "caf\u00e9 \u2014 \u65e5\u672c"
    result = subprocess.run(
        [str(output), "-c", f"import host_probe; print({expected!r})"],
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.decode("utf-8").splitlines() == ["1", expected]

    if role in {"gui", "server", "desktop"}:
        shutil.copytree(python_root / "DLLs", runtime / "DLLs")
    if role in {"server", "desktop"}:
        _assert_native_pseudoterminals_are_windowless(output)

    if role == "gui":
        import struct

        executable = output.read_bytes()
        pe = struct.unpack_from("<I", executable, 0x3C)[0]
        assert struct.unpack_from("<H", executable, pe + 24 + 68)[0] == 2
        app = runtime.parent / "app" / "cli"
        app.mkdir(parents=True)
        (app / "__init__.py").write_text("", encoding="utf-8")
        (app / "main.py").write_text(
            "import ctypes, json, sys\n"
            "from pathlib import Path\n"
            "Path(sys.argv[-1]).write_text(json.dumps({"
            "'args': sys.argv[1:-1], 'console': ctypes.windll.kernel32.GetConsoleWindow(), "
            "'module': __file__}), encoding='utf-8')\n",
            encoding="utf-8",
        )
        for version in ("rel_test", "rel_next"):
            if version == "rel_next":
                runtime.parent.rename(root / "versions" / version)
                (root / "active-version").write_text(version + "\n", encoding="ascii")
            report = tmp_path / f"desktop report {version}.json"
            result = subprocess.run(
                [str(output), "desktop", "--host", "example.test", str(report)],
                cwd=tmp_path,
                capture_output=True,
                timeout=15,
            )
            assert result.returncode == 0, result.stderr
            observed = json.loads(report.read_text(encoding="utf-8"))
            assert observed["args"] == ["desktop", "--host", "example.test"]
            assert observed["console"] == 0
            assert version in Path(observed["module"]).parts


def _assert_native_pseudoterminals_are_windowless(executable: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows pseudoterminals")
    import winpty

    # The isolated native fixture loads only its copied standard library. Make
    # this interpreter's installed PTY dependency available explicitly.
    dependency_root = str(Path(winpty.__file__).parent.parent)
    probe = (
        "import ctypes, gc, os, sys\n"
        "from ctypes import wintypes\n"
        "kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
        "kernel32.GetConsoleWindow.argtypes = []\n"
        "kernel32.GetConsoleWindow.restype = wintypes.HWND\n"
        "kernel32.GetConsoleProcessList.argtypes = [ctypes.POINTER(wintypes.DWORD), "
        "wintypes.DWORD]\n"
        "kernel32.GetConsoleProcessList.restype = wintypes.DWORD\n"
        "def assert_windowless_console():\n"
        "    processes = (wintypes.DWORD * 16)()\n"
        "    count = kernel32.GetConsoleProcessList(processes, len(processes))\n"
        "    assert count > 0, 'Native host must already have an attached console'\n"
        "    assert not kernel32.GetConsoleWindow(), 'Native host must have no console window'\n"
        # This precondition fails for a GUI-subsystem regression before pywinpty
        # can allocate a visible console on the developer's desktop.
        "assert_windowless_console()\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from winpty import PtyProcess\n"
        "for index in range(2):\n"
        "    marker = f'native-pty-{index}'\n"
        "    process = PtyProcess.spawn([os.environ['COMSPEC'], '/d', '/q', '/c', "
        "'echo ' + marker])\n"
        "    try:\n"
        "        assert_windowless_console()\n"
        "        process.fileobj.settimeout(5)\n"
        "        output = ''\n"
        "        answered = False\n"
        "        while marker not in output:\n"
        "            output += process.read()\n"
        # Answer the device-attributes query as vBot's terminal does; unanswered,
        # the console host waits three seconds before it runs the command.
        "            if not answered and '\\x1b[c' in output:\n"
        "                process.write('\\x1b[?6c')\n"
        "                answered = True\n"
        "        assert marker in output, output\n"
        "    finally:\n"
        "        process.close(force=True)\n"
        "    del process\n"
        "    gc.collect()\n"
        "    assert_windowless_console()\n"
        "print('windowless-pty-completed')\n"
    )
    result = subprocess.run(
        [str(executable), "-c", probe, dependency_root],
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "windowless-pty-completed"

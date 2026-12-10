"""Bundled ripgrep must be pinned, verified and reusable offline."""

import hashlib
import io
import json
import subprocess
import sys
import tarfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override

import pytest

from cli.search_runtime import provision_search_runtime
from core.utils.himalaya_binary import require_binary as require_himalaya
from core.utils.search_binary import binary_spec, require_binary


def asset(root: Path, executable: bytes = b"fixture") -> tuple[Path, bytes]:
    target = "x86_64-pc-windows-msvc"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ripgrep/rg.exe", executable)
        archive.writestr("../../outside.txt", "must never extract")
    data = buffer.getvalue()
    root.mkdir(parents=True, exist_ok=True)
    (root / "ripgrep.lock.json").write_text(
        json.dumps(
            {
                "version": "fixture",
                "artifacts": {
                    target: {
                        "url": "https://example.test/rg.zip",
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "binary_sha256": hashlib.sha256(executable).hexdigest(),
                    }
                },
            }
        )
    )
    return binary_spec(root, target)[0], data


def test_download_is_verified_and_extracts_only_executable(tmp_path, monkeypatch):
    target, archive = asset(tmp_path / "resources")
    downloads = []

    def download(*args, **kwargs):
        downloads.append(args)
        return io.BytesIO(archive)

    monkeypatch.setattr("urllib.request.OpenerDirector.open", download)
    monkeypatch.setattr(
        "cli._native_runtime.subprocess.run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=b"PCRE2"),
    )
    assert (
        provision_search_runtime(tmp_path / "resources", target="x86_64-pc-windows-msvc") == target
    )
    assert target.read_bytes() == b"fixture"
    assert not (tmp_path / "outside.txt").exists()
    assert not list(target.parent.glob(".ripgrep-*"))
    downloads.clear()
    assert (
        provision_search_runtime(tmp_path / "resources", target="x86_64-pc-windows-msvc") == target
    )
    assert not downloads


def test_bad_archive_preserves_previous_binary(tmp_path, monkeypatch):
    target, _ = asset(tmp_path / "resources")
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    monkeypatch.setattr(
        "urllib.request.OpenerDirector.open", lambda *a, **k: io.BytesIO(b"corrupt")
    )
    with pytest.raises(ValueError, match="integrity"):
        provision_search_runtime(tmp_path / "resources", target="x86_64-pc-windows-msvc")
    assert target.read_bytes() == b"old"


def test_bundled_ripgrep_recovers_when_provisioned_and_rechecks_changed_resources(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(
        "core.utils.search_binary.target_platform", lambda: "x86_64-pc-windows-msvc"
    )
    with pytest.raises(ValueError, match="Repair the vBot installation"):
        require_binary(tmp_path)
    path, _ = asset(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"fixture")
    assert require_binary(tmp_path) == path

    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="integrity verification"):
        require_binary(tmp_path)
    asset(tmp_path, executable=b"changed")
    assert require_binary(tmp_path) == path


def test_shipped_lock_is_complete_and_bundled_ripgrep_has_pcre2():
    engine = require_binary()
    from core.utils.processes import subprocess_creation_flags

    result = subprocess.run(
        [str(engine), "--pcre2-version"],
        capture_output=True,
        timeout=10,
        creationflags=subprocess_creation_flags(),
    )
    assert result.returncode == 0
    assert b"PCRE2" in result.stdout


def test_clean_builder_downloads_asset_without_site_packages(tmp_path):
    # Exercise the actual packaging entry point, including a missing asset and
    # an HTTP redirect, in the stdlib-only interpreter used by clean CI builds.
    executable = require_binary().read_bytes()
    root = tmp_path / "source"
    resources = root / "resources"
    target, archive = asset(resources, executable)
    himalaya_executable = require_himalaya().read_bytes()
    himalaya_data = io.BytesIO()
    with tarfile.open(fileobj=himalaya_data, mode="w:gz", compresslevel=1) as bundle:
        member = tarfile.TarInfo("himalaya.exe")
        member.size = len(himalaya_executable)
        bundle.addfile(member, io.BytesIO(himalaya_executable))
        # The upstream Linux archive also contains a documentation directory
        # named after the executable.
        docs = tarfile.TarInfo("share/doc/himalaya.exe")
        docs.type = tarfile.DIRTYPE
        bundle.addfile(docs)
    himalaya_archive = himalaya_data.getvalue()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path.startswith("/redirect.zip"):
                self.send_response(302)
                self.send_header(
                    "Location", "/expired" if self.path == "/redirect.zip" else "/rg.zip"
                )
                self.end_headers()
            elif self.path == "/expired":
                self.send_response(618, "jwt:expired")
                self.end_headers()
            else:
                self.send_response(200)
                body = himalaya_archive if self.path == "/himalaya.tgz" else archive
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        @override
        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        manifest_path = resources / "ripgrep.lock.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["artifacts"]["x86_64-pc-windows-msvc"]["url"] = (
            f"http://127.0.0.1:{server.server_port}/redirect.zip"
        )
        manifest_path.write_text(json.dumps(manifest))
        (resources / "himalaya.lock.json").write_text(
            json.dumps(
                {
                    "version": "3.0.0",
                    "artifacts": {
                        "x86_64-windows": {
                            "url": f"http://127.0.0.1:{server.server_port}/himalaya.tgz",
                            "sha256": hashlib.sha256(himalaya_archive).hexdigest(),
                            "binary_sha256": hashlib.sha256(himalaya_executable).hexdigest(),
                        }
                    },
                }
            )
        )
        from cli.application.payload import app_paths

        for relative in app_paths("server"):
            item = root / relative
            if item.exists():
                continue
            item.parent.mkdir(parents=True, exist_ok=True)
            if item.suffix:
                item.write_text("fixture")
            else:
                item.mkdir()
        destination = tmp_path / "app"
        probe = (
            "import sys; from pathlib import Path; "
            "from cli.application.payload import copy_application; "
            "copy_application(Path(sys.argv[1]), Path(sys.argv[2]), 'server', "
            "platform='windows-x86_64')"
        )
        result = subprocess.run(
            [sys.executable, "-S", "-c", probe, str(root), str(destination)],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        installed = destination / target.relative_to(root)
        assert installed.read_bytes() == executable
        installed_himalaya = (
            destination / "resources/native/himalaya/3.0.0/x86_64-windows/himalaya.exe"
        )
        assert installed_himalaya.read_bytes() == himalaya_executable
        first, expired, retry, download, himalaya = requests
        assert himalaya == "/himalaya.tgz"
        assert (first, expired, download) == ("/redirect.zip", "/expired", "/rg.zip")
        assert retry.startswith("/redirect.zip?vbot_retry=")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

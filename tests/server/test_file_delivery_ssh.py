"""Assistant files stay on the admitted SSH host until copied or requested."""

from __future__ import annotations

import io
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import override

import pytest
from fastapi import FastAPI  # type: ignore[import-not-found]
from fastapi.testclient import TestClient  # type: ignore[import-not-found]
from PIL import Image

from core.attachments import AttachmentStore
from core.chat.output_files import resolve_assistant_file_references
from core.computers.ssh import SftpStat, SshDirectory, SshError
from core.permissions import BoundaryContext, PermissionBoundary, normalize_permission_rules
from core.utils.ssh_authority import ssh_work_scope
from core.utils.workers import BoundedWorkerPool
from server._file_routes import register_file_routes
from server.file_delivery import FileDelivery
from tests.core.projects.ssh_repository_support import Files

_DIRECTORY = SshDirectory("user@build", "/repo")


class _Remote(Files):
    def __init__(self, monkeypatch: pytest.MonkeyPatch, directory: SshDirectory) -> None:
        super().__init__(directory.path)
        self.connections: list[SshDirectory] = []
        self.closed = 0

        @contextmanager
        def connect(target: SshDirectory) -> Iterator[_Remote]:
            self.connections.append(target)
            try:
                yield self
            finally:
                self.closed += 1

        monkeypatch.setattr(SshDirectory, "sftp", connect)

    def open_read(self, path: str) -> io.BytesIO:
        status = self.stat(path)
        reads = self.reads

        class Handle(io.BytesIO):
            def stat(self) -> SftpStat:
                return status

            @override
            def close(self) -> None:
                if not self.closed and self.tell():
                    reads.append(path)
                super().close()

        return Handle(self.files[self.key(path)])


def test_ssh_markers_require_full_access_and_the_admitted_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _Remote(monkeypatch, _DIRECTORY)
    restricted = PermissionBoundary.build(
        normalize_permission_rules({"deny": ["Read(**/.env)"]}),
        BoundaryContext(workdir=tmp_path, home=tmp_path / "home", data_dir=tmp_path / "data"),
    )
    (tmp_path / "report.txt").write_bytes(b"server file")
    for boundary, admitted in (
        (restricted, _DIRECTORY),
        (PermissionBoundary.UNRESTRICTED, SshDirectory("other", "/repo")),
    ):
        with ssh_work_scope(admitted):
            refs = resolve_assistant_file_references(
                "file:report.txt attach:report.txt",
                cwd=tmp_path,
                permissions=boundary,
                ssh_directory=_DIRECTORY,
            )
        assert refs and [ref.error for ref in refs] == ["unavailable", "unavailable"]
    assert not remote.connections
    refs = resolve_assistant_file_references(
        "file:report.txt",
        cwd=tmp_path,
        permissions=PermissionBoundary.UNRESTRICTED,
        ssh_directory=_DIRECTORY,
    )
    assert refs and refs[0].path == "report.txt" and refs[0].error == "unavailable"


@pytest.mark.parametrize("failure", ["connect", "read", "copy", "close"])
def test_ssh_marker_failures_warn_once_without_disclosing_paths(
    failure: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    remote = _Remote(monkeypatch, _DIRECTORY)
    remote.files["private.txt"] = b"report"

    def broken_read(path: str) -> str:
        raise SshError(path)

    @contextmanager
    def connect(directory: SshDirectory) -> Iterator[_Remote]:
        if failure == "connect":
            raise SshError(directory.host)
        if failure == "read":
            monkeypatch.setattr(remote, "realpath", broken_read)
        if failure == "copy":
            monkeypatch.setattr(remote, "open_read", broken_read)
        yield remote
        if failure == "close":
            raise SshError(directory.host)

    monkeypatch.setattr(SshDirectory, "sftp", connect)
    marker = "attach:private.txt" if failure == "copy" else "file:private.txt"
    refs = resolve_assistant_file_references(
        f"{marker} {marker}",
        cwd=None,
        permissions=PermissionBoundary.UNRESTRICTED,
        ssh_directory=_DIRECTORY,
        attachment_store=AttachmentStore(tmp_path),
    )
    assert (
        refs and [ref.error for ref in refs] == [None if failure == "close" else "unavailable"] * 2
    )
    if failure == "copy":
        assert all(ref.path == "/repo/private.txt" and not ref.ssh_directory for ref in refs)
    [warning] = [record for record in caplog.records if record.name == "vbot.chat.output_files"]
    assert warning.levelname == "WARNING" and "SshError" in warning.getMessage()
    assert "private.txt" not in caplog.text and _DIRECTORY.host not in caplog.text


def test_remote_copy_is_bounded_and_only_live_references_retain_the_ssh_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = SshDirectory("build", "C:/repo", "windows")
    remote = _Remote(monkeypatch, directory)
    remote.files.update(
        {
            "out/report.txt": b"saved",
            "archive": b"too large",
            "out/report.txt:hidden": b"other",
            "main.rs": b"test",
            "results.md": b"# Overview",
        }
    )
    store = AttachmentStore(tmp_path, max_size_bytes=5)
    content = (
        r"file:C:\repo\out\report.txt. attach:out/report.txt attach:archive "
        "file:out/report.txt:hidden file:main.rs#L42 file:results.md#overview"
    )
    refs = resolve_assistant_file_references(
        content,
        cwd=None,
        permissions=PermissionBoundary.UNRESTRICTED,
        attachment_store=store,
        ssh_directory=directory,
    )
    assert refs
    live, saved, oversized, blocked, code, section = refs
    assert blocked.error == "unavailable" and blocked.ssh_directory is None
    assert section.path == "/C:/repo/results.md" and section.heading == "overview"
    assert live.path == "/C:/repo/out/report.txt" and live.ssh_directory == directory.to_dict()
    assert saved.ssh_directory is None and saved.attachment_id
    assert oversized.path == "/C:/repo/archive" and oversized.ssh_directory == directory.to_dict()
    assert oversized.error is None and oversized.attachment_id is None
    remote.files.clear()
    delivery = FileDelivery(attachments=lambda: store)
    projected = delivery.project_message(
        {"role": "assistant", "content": content, "output_files": [ref.to_dict() for ref in refs]}
    )
    original, copy, archive, code_link, section_link = projected["file_links"]
    assert section_link["remote"] and section_link["heading"] == section.heading
    assert code_link["kind"] == "text" and code_link["line"] == code.line == 42
    assert original["remote"] and original["path"] == live.path
    assert archive["remote"] and archive["path"] == oversized.path
    with _client(delivery) as client:
        download = client.get(copy["url"] + "?download=true")
        assert download.content == b"saved"
        assert download.headers["content-disposition"] == 'attachment; filename="report.txt"'
        assert remote.reads == [live.path]
        assert remote.connections == [directory] and remote.closed == 1
        remote.files["archive"] = b"current bytes"
        assert client.get(archive["url"]).content == b"current bytes"
    assert remote.reads == [live.path, oversized.path]
    assert remote.connections == [directory] * 2 and remote.closed == 2


def _client(delivery: FileDelivery) -> TestClient:
    app = FastAPI()
    app.state.file_delivery = delivery
    register_file_routes(app)
    return TestClient(app)


def test_live_ssh_url_serves_current_bytes_on_one_host_and_refuses_retargeting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote = _Remote(monkeypatch, _DIRECTORY)
    remote.files.update({"report.html": b"<h1>One</h1>", "secret": b"private"})
    delivery = FileDelivery()
    url = delivery.ssh_url(_DIRECTORY.to_dict(), "/repo/report.html")
    bound = delivery.bind_payload({"url": url}, "device")["url"]
    with pytest.raises(ValueError):
        delivery.open_preview(bound)
    assert not remote.connections
    with _client(delivery) as client:
        assert client.get(url + "bad").status_code == 404
        assert not remote.connections
        document = client.get(bound, follow_redirects=False)
        assert document.status_code == 200 and document.content == b"<h1>One</h1>"
        assert document.headers["content-type"].startswith("text/html")
        policy = document.headers["content-security-policy"]
        assert "sandbox" in policy and "allow-same-origin" not in policy and "https:" not in policy
        remote.files["report.html"] = b"<h1>Two</h1>"
        assert document.headers["etag"].startswith("W/")
        resumed = client.get(
            bound, headers={"Range": "bytes=4-", "If-Range": document.headers["etag"]}
        )
        assert resumed.status_code == 200 and resumed.content == b"<h1>Two</h1>"
        part = client.get(bound + "?download=true", headers={"Range": "bytes=4-6"})
        assert part.status_code == 206 and part.content == b"Two"
        assert part.headers["content-disposition"] == 'attachment; filename="report.html"'
        remote.links["report.html"] = "secret"
        assert client.get(bound).status_code == 404
    assert remote.reads == ["/repo/report.html"] * 3
    assert remote.connections == [_DIRECTORY] * 4 and remote.closed == 4


def test_remote_image_preview_uses_the_open_ssh_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    remote = _Remote(monkeypatch, _DIRECTORY)
    original = io.BytesIO()
    Image.new("RGB", (800, 400), "red").save(original, "PNG")
    remote.files["picture.png"] = original.getvalue()
    delivery = FileDelivery()
    url = delivery.ssh_url(_DIRECTORY.to_dict(), "/repo/picture.png")
    with _client(delivery) as client:
        preview = client.get(url + "?w=320")
        assert preview.headers["content-type"] == "image/webp"
        with Image.open(io.BytesIO(preview.content)) as image:
            assert image.size == (320, 160)
    assert remote.reads == ["/repo/picture.png"] and remote.closed == 1


def test_ssh_capability_expiring_while_waiting_for_a_worker_never_connects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote = _Remote(monkeypatch, _DIRECTORY)
    remote.files["report"] = b"private"
    now = 100
    monkeypatch.setattr("server.file_delivery.time.time", lambda: now)
    delivery = FileDelivery()
    url = delivery.ssh_url(_DIRECTORY.to_dict(), "/repo/report")
    bound = delivery.bind_payload({"url": url}, "device", expires_at=101)["url"]
    workers_for = delivery.workers_for

    def select_workers(source: str) -> BoundedWorkerPool:
        nonlocal now
        workers = workers_for(source)
        now = 101
        return workers

    monkeypatch.setattr(delivery, "workers_for", select_workers)
    with _client(delivery) as client:
        assert client.get(bound).status_code == 404
    assert not remote.connections

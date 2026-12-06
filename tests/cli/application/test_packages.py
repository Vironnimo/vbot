"""Release archives must be authenticated and exact before immutable staging."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import mmap
import os
import re
import stat
import zipfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, override

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cli.application import _ntfs_revision, availability, command, dependencies, packages, worker
from cli.application._payload_receipt import PayloadReceipt
from cli.application.packages import (
    RELEASE_IDENTITY_ASSET,
    ActivationVerification,
    digest_files,
    download_release,
    stage_package,
    validate_release,
)
from cli.application.state import (
    CHANNEL_URLS,
    ApplicationError,
    Installation,
    Operation,
    current_platform,
    load_operation,
    package_name,
)
from cli.parser import parse_args
from core.access.config import access_config
from tests.directory_links import cloud_placeholder_status, link_directory

_VERSION = "rel_example"
_CACHE = "app/cli/__pycache__/main.cpython-313.pyc"


def _install(root: Path, *, shape: str = "server", public_key: str = "") -> Installation:
    return Installation(
        root,
        shape,
        None if shape == "desktop-client" else "127.0.0.1",
        None if shape == "desktop-client" else 8420,
        None if shape == "desktop-client" else str((root / "data").resolve()),
        release_public_key=public_key,
    )


def _payload(*, shape: str = "server", marker: bytes = b"runtime") -> dict[str, bytes]:
    payload = {
        "app/cli/main.py": b"cli entry\n",
        "app/pyproject.toml": b"[project]\nname = 'vbot'\n",
        "runtime/vBot.Python.exe": marker,
    }
    if shape != "desktop-client":
        payload.update(
            {
                "app/server/main.py": b"server entry\n",
                "app/webui/dist/index.html": b"<!doctype html>\n",
            }
        )
    return payload


def _archive(
    path: Path,
    *,
    shape: str = "server",
    version: str = _VERSION,
    marker: bytes = b"runtime",
    additions: dict[str, bytes] | None = None,
    symlink: str | None = None,
    hash_override: dict[str, str] | None = None,
    platform: str | None = None,
    access_protocol: object = None,
    channel: str | None = None,
    release_version: str | None = None,
    revision: str | None = None,
    switch_protocol: object = None,
) -> Path:
    payload = _payload(shape=shape, marker=marker)
    files = {name: hashlib.sha256(data).hexdigest() for name, data in payload.items()}
    manifest: dict[str, object] = {
        "schema_version": 1,
        "bootstrap_protocol": 1,
        "version_id": version,
        "install_shape": shape,
        "platform": platform or current_platform(),
        "files": files,
    }
    if hash_override:
        files.update(hash_override)
    if access_protocol is not None:
        manifest["server_access_protocol"] = access_protocol
    if channel is not None:
        manifest["channel"] = channel
    if release_version is not None:
        manifest["version"] = release_version
    if revision is not None:
        manifest["revision"] = revision
    if switch_protocol is not None:
        manifest["version_switch_protocol"] = switch_protocol
    with zipfile.ZipFile(path, "w") as bundle:
        for name, data in payload.items():
            bundle.writestr(name, data)
        if additions:
            for name, data in additions.items():
                bundle.writestr(name, data)
        if symlink:
            entry = zipfile.ZipInfo(symlink)
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
            bundle.writestr(entry, b"target")
        bundle.writestr("release.json", json.dumps(manifest))
    return path


def _sign(archive: Path, private_key: Ed25519PrivateKey) -> str:
    with archive.open("rb") as source:
        archive_digest = hashlib.file_digest(source, "sha256").hexdigest()
    signature = private_key.sign(bytes.fromhex(archive_digest))
    archive.with_suffix(archive.suffix + ".sig").write_bytes(base64.b64encode(signature))
    public = private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return base64.b64encode(public).decode("ascii")


@pytest.mark.parametrize(
    ("channel", "published"),
    [
        ("release", "release"),
        ("main", "main"),
        ("release", "main"),
        ("main", "release"),
        ("release", None),
    ],
)
def test_signed_complete_release_stages_only_for_the_matching_installation(
    tmp_path: Path, channel: str, published: str | None
):
    archive = _archive(tmp_path / "release.zip", channel=published)
    key = Ed25519PrivateKey.generate()
    install = replace(
        _install(tmp_path / "install", public_key=_sign(archive, key)),
        release_url=CHANNEL_URLS[channel],
    )

    if published != channel:
        with pytest.raises(ApplicationError):
            stage_package(install, archive)
        assert not install.version(_VERSION).exists()
        # An explicit local package can cross channels, even without metadata.
        assert stage_package(install, archive, local=True) == _VERSION
        return

    assert stage_package(install, archive) == _VERSION
    assert (
        install.root / "versions" / _VERSION / "app" / "webui" / "dist" / "index.html"
    ).is_file()


@pytest.mark.parametrize("change", ["tamper", "extra", "missing", "link", "directory-link"])
def test_revalidation_checks_payload_bytes_and_rejects_links(tmp_path, change):
    install = _install(tmp_path / "install")
    stage_package(install, _archive(tmp_path / "release.zip"), local=True)
    root = install.version(_VERSION)
    target = root / "app" / "cli" / "main.py"
    if change == "tamper":
        target.write_bytes(b"changed")
    elif change == "extra":
        (root / "app" / "extra.py").write_bytes(b"extra")
    elif change == "missing":
        target.unlink()
    elif change == "directory-link":
        # A junction on Windows, which needs no privilege; it adds no payload file.
        (tmp_path / "outside").mkdir()
        link_directory(root / "app" / "linked", tmp_path / "outside")
    else:
        outside = tmp_path / "outside.py"
        outside.write_bytes(target.read_bytes())
        target.unlink()
        try:
            target.symlink_to(outside)
        except OSError:
            pytest.skip("symlink privilege unavailable")
    with pytest.raises(ApplicationError):
        validate_release(root, shape="server")


def test_revalidation_treats_a_cloud_file_placeholder_as_an_ordinary_file(tmp_path, monkeypatch):
    install = _install(tmp_path / "install")
    stage_package(install, _archive(tmp_path / "release.zip"), local=True)
    root = install.version(_VERSION)
    placeholder = str(root / "app" / "cli" / "main.py")
    scandir = os.scandir

    class Entry:
        def __init__(self, entry: os.DirEntry[str]) -> None:
            self._entry = entry

        def __getattr__(self, name: str) -> Any:
            return getattr(self._entry, name)

        def stat(self, *, follow_symlinks: bool = True) -> Any:
            status = self._entry.stat(follow_symlinks=follow_symlinks)
            if self._entry.path == placeholder and not follow_symlinks:
                return cloud_placeholder_status(status)
            return status

    @contextlib.contextmanager
    def placeholder_scandir(path: Any) -> Any:
        with scandir(path) as entries:
            yield [Entry(entry) for entry in entries]

    monkeypatch.setattr(packages.os, "scandir", placeholder_scandir)

    validate_release(root, shape="server")


def _staged(
    tmp_path: Path,
    *,
    additions: dict[str, bytes] | None = None,
    hash_override: dict[str, str] | None = None,
) -> Path:
    install = _install(tmp_path / "install")
    archive = _archive(tmp_path / "release.zip", additions=additions, hash_override=hash_override)
    stage_package(install, archive, local=True)
    return install.version(_VERSION)


def _write(root: Path, name: str, data: bytes = b"bytecode") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_concurrent_verification_names_the_first_changed_file_in_inventory_order(
    tmp_path: Path,
):
    root = _staged(tmp_path)
    (root / "app" / "webui" / "dist" / "index.html").write_bytes(b"changed")
    (root / "app" / "cli" / "main.py").write_bytes(b"changed")

    with pytest.raises(ApplicationError) as failure:
        validate_release(root, shape="server")

    assert str(failure.value).endswith(": app/cli/main.py")


def test_file_digests_keep_input_order_and_fail_on_an_unreadable_file(tmp_path: Path):
    paths = [_write(tmp_path, f"file{index}", bytes([index]) * index) for index in range(40)]

    assert digest_files(paths) == [
        hashlib.sha256(bytes([index]) * index).hexdigest() for index in range(40)
    ]
    with pytest.raises(FileNotFoundError):
        digest_files([*paths, tmp_path / "missing"])


def test_inventory_mismatch_names_a_bounded_sample_of_differing_paths(tmp_path: Path):
    root = _staged(tmp_path)
    for index in range(5):
        _write(root, f"app/extra{index}.py")
    (root / "app" / "cli" / "main.py").unlink()

    with pytest.raises(ApplicationError) as failure:
        validate_release(root, shape="server")

    assert str(failure.value) == (
        "Release file inventory does not match its payload (unexpected: app/extra0.py, "
        "app/extra1.py, app/extra2.py and 2 more; missing: app/cli/main.py)"
    )


def test_installed_version_removes_stray_bytecode_caches_before_verifying(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    root = _staged(tmp_path)
    caches = [
        _write(root, "runtime/Lib/encodings/__pycache__/aliases.cpython-313.pyc"),
        _write(root, "app/cli/__pycache__/main.cpython-313.opt-1.pyc"),
        # Temporary file of an interrupted atomic cache write.
        _write(root, _CACHE + ".2238104012345"),
    ]

    with pytest.raises(ApplicationError, match="unexpected: app/cli/__pycache__/"):
        validate_release(root, shape="server")
    assert all(cache.is_file() for cache in caches)

    with caplog.at_level(logging.WARNING, logger="vbot.application.packages"):
        manifest = validate_release(root, shape="server", remove_bytecode_caches=True)

    assert manifest["version_id"] == _VERSION
    assert not any(cache.exists() or cache.parent.exists() for cache in caches)
    assert "Removed 3 unverified bytecode cache files" in caplog.text


@pytest.mark.parametrize(
    "name",
    [
        # Sourceless bytecode outside a cache directory is importable.
        "app/cli/main.pyc",
        "app/cli/__pycache__/main.py",
        _CACHE + ".tmp",
        "app/__pycache__.pyc",
    ],
)
def test_cache_removal_still_rejects_every_other_unverified_file(tmp_path: Path, name: str):
    root = _staged(tmp_path)
    cache = _write(root, _CACHE)
    unverified = _write(root, name, b"unverified")

    with pytest.raises(ApplicationError, match=rf"payload \(unexpected: {re.escape(name)}\)$"):
        validate_release(root, shape="server", remove_bytecode_caches=True)
    assert unverified.is_file()
    assert not cache.exists()


def test_inventoried_bytecode_is_verified_instead_of_removed(tmp_path: Path):
    root = _staged(
        tmp_path,
        additions={_CACHE: b"bytecode"},
        hash_override={_CACHE: hashlib.sha256(b"bytecode").hexdigest()},
    )
    _write(root, _CACHE, b"tampered")

    with pytest.raises(ApplicationError, match=f"verification failed: {re.escape(_CACHE)}"):
        validate_release(root, shape="server", remove_bytecode_caches=True)
    assert (root / _CACHE).read_bytes() == b"tampered"


def test_undeletable_bytecode_cache_fails_with_an_actionable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = _staged(tmp_path)
    cache = _write(root, _CACHE)
    unlink = Path.unlink

    def locked(path: Path, missing_ok: bool = False) -> None:
        if path.suffix == ".pyc":
            raise PermissionError("in use")
        unlink(path, missing_ok)

    monkeypatch.setattr(Path, "unlink", locked)

    with pytest.raises(ApplicationError, match="close programs that use this vBot version"):
        validate_release(root, shape="server", remove_bytecode_caches=True)
    assert cache.is_file()


def test_an_unsigned_or_forged_archive_stages_only_in_explicit_local_mode(
    tmp_path: Path,
) -> None:
    archive = _archive(tmp_path / "release.zip")
    install = _install(tmp_path / "install", public_key=base64.b64encode(b"x" * 32).decode())

    with pytest.raises(ApplicationError, match="signature"):
        stage_package(install, archive)
    archive.with_suffix(".zip.sig").write_bytes(b"not-a-signature")
    with pytest.raises(ApplicationError, match="signature"):
        stage_package(install, archive)
    assert stage_package(install, archive, local=True) == _VERSION


@pytest.mark.parametrize(
    ("archive_options", "message"),
    [
        pytest.param({"additions": {"../escape": b"x"}}, "Unsafe", id="path-escape"),
        pytest.param({"additions": {"app/c:x.py": b"x"}}, "Unsafe", id="drive-colon"),
        *(
            pytest.param({"additions": {f"app/{name}": b"x"}}, "Reserved", id=f"reserved-{index}")
            for index, name in enumerate(
                ["aux.py", "CONIN$", "com0.py", "lpt¹.log", "nul .txt", "a|b"]
            )
        ),
        pytest.param({"additions": {"app/cli/main.py": b"duplicate"}}, "Duplicate", id="duplicate"),
        pytest.param({"additions": {"app/CLI/main.py": b"case"}}, "Duplicate", id="case-collision"),
        pytest.param({"additions": {"unexpected.txt": b"x"}}, "inventory", id="not-inventoried"),
        pytest.param({"symlink": "app/link"}, "special", id="link"),
        pytest.param(
            {"hash_override": {"runtime/vBot.Python.exe": "0" * 64}},
            "verification",
            id="digest-mismatch",
        ),
        pytest.param({"shape": "desktop-client"}, "shape", id="other-shape"),
        pytest.param({"platform": "linux-riscv64"}, "platform", id="other-platform"),
    ],
)
def test_local_archive_rejects_unsafe_or_non_exact_payloads(
    tmp_path: Path, archive_options: dict[str, Any], message: str
) -> None:
    archive = _archive(tmp_path / "release.zip", **archive_options)

    with pytest.raises(ApplicationError, match=message):
        stage_package(_install(tmp_path / "install"), archive, local=True)


@pytest.mark.parametrize("protocol", [None, True, 2])
def test_release_rejects_missing_mistyped_or_incompatible_bootstrap_protocol(
    tmp_path: Path, protocol: object
) -> None:
    root = tmp_path / "release"
    payload = _payload()
    for name, content in payload.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    manifest: dict[str, object] = {
        "schema_version": 1,
        "version_id": _VERSION,
        "install_shape": "server",
        "platform": current_platform(),
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in payload.items()},
    }
    if protocol is not None:
        manifest["bootstrap_protocol"] = protocol
    (root / "release.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ApplicationError, match="bootstrap|manifest"):
        validate_release(root)


def test_same_identity_is_idempotent_only_for_the_exact_same_payload(tmp_path: Path):
    install = _install(tmp_path / "install")
    first = _archive(tmp_path / "first.zip", marker=b"first")
    same = _archive(tmp_path / "same.zip", marker=b"first")
    changed = _archive(tmp_path / "changed.zip", marker=b"changed")

    assert stage_package(install, first, local=True) == _VERSION
    cache = _write(install.version(_VERSION), _CACHE)
    assert stage_package(install, same, local=True) == _VERSION
    assert not cache.exists()
    with pytest.raises(ApplicationError, match="different payload"):
        stage_package(install, changed, local=True)
    # The installed version itself, a prepared update `update activate` selects, is
    # verified in place like a package of it; no other directory is a package.
    cache = _write(install.version(_VERSION), _CACHE)
    assert stage_package(install, install.version(_VERSION), local=True) == _VERSION
    assert not cache.exists()
    _write(install.version(_VERSION), "app/unexpected.py")
    with pytest.raises(ApplicationError):
        stage_package(install, install.version(_VERSION), local=True)
    with pytest.raises(ApplicationError):
        stage_package(install, tmp_path, local=True)


def test_prepared_manifest_is_bound_to_the_exact_signed_bytes(tmp_path: Path) -> None:
    archive = _archive(tmp_path / "signed.zip", channel="release")
    key = _sign(archive, Ed25519PrivateKey.generate())
    install = _install(tmp_path / "install", public_key=key)
    verified = ActivationVerification()
    stage_package(install, archive, verification=verified)
    manifest = install.version(_VERSION) / "release.json"
    original = manifest.read_bytes()
    assert verified.manifest_sha256 == hashlib.sha256(original).hexdigest()

    manifest.write_bytes(original + b"\n")
    # Equal JSON facts are insufficient once a preparation has captured the
    # exact bytes from the signed archive.
    with pytest.raises(ApplicationError, match="manifest changed"):
        stage_package(install, archive, verification=ActivationVerification())
    with pytest.raises(ApplicationError, match="manifest changed"):
        stage_package(install, install.version(_VERSION), verification=verified)


def test_prepared_activation_keeps_the_advertised_notice_requirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _archive(
        tmp_path / "old.zip", shape="desktop-client", version="rel_old", release_version="1.0.0"
    )
    new = _archive(
        tmp_path / "new.zip", shape="desktop-client", channel="release", release_version="1.0.1"
    )
    public_key = _sign(new, Ed25519PrivateKey.generate())
    install = _install(tmp_path / "install", shape="desktop-client", public_key=public_key)
    stage_package(install, old, local=True)
    install.activate("rel_old")
    identity = {
        "schema_version": 1,
        "version_id": _VERSION,
        "version": "1.0.1",
        "channel": "release",
        "assets": {"vbot-changelog.json": "a" * 64},
    }
    (tmp_path / RELEASE_IDENTITY_ASSET).write_text(json.dumps(identity), encoding="utf-8")
    monkeypatch.setattr(worker, "download_release", lambda *_a, **_kw: new)
    monkeypatch.setattr(dependencies, "prepare_for_version", lambda *_a: None)
    monkeypatch.setattr(command, "discover", lambda: install)
    pending = Operation("upd_prepare", previous_version="rel_old", restart=False)
    worker.execute(install, pending)
    assert load_operation(install, pending.id).phase == "prepared"
    activate = parse_args(["update", "activate", pending.id])

    # The activation reads the recorded operation in a separate invocation.
    with pytest.raises(ApplicationError, match="missing its advertised release notes"):
        command.dispatch(activate)
    monkeypatch.setattr(
        availability,
        "_check_channel",
        lambda *_a, **_kw: ({"version_id": "rel_other", "version": "1.0.2"}, []),
    )
    assert availability.check(install).offered_label == "1.0.2"
    with pytest.raises(ApplicationError, match="missing its advertised release notes"):
        command.dispatch(activate)
    assert install.version().name == "rel_old"


def test_manual_preparation_binds_activation_and_recovery_to_the_same_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install = _install(tmp_path / "install", shape="desktop-client")
    old = _archive(tmp_path / "old.zip", version="rel_old", shape="desktop-client")
    new = _archive(tmp_path / "new.zip", shape="desktop-client")
    stage_package(install, old, local=True)
    install.activate("rel_old")
    monkeypatch.setattr(dependencies, "prepare_for_version", lambda *_args: None)

    pending = Operation(
        "upd_prepare",
        package=str(new),
        local_package=True,
        previous_version="rel_old",
        restart=False,
    )
    worker.execute(install, pending)
    prepared = load_operation(install, pending.id)
    assert prepared.phase == "prepared"
    assert install.version().name == "rel_old"
    manifest = install.version(_VERSION) / "release.json"
    original = manifest.read_bytes()
    assert prepared.candidate_manifest_sha256 == hashlib.sha256(original).hexdigest()

    requested = Operation(
        "upd_activate",
        package=str(install.version(_VERSION)),
        local_package=True,
        previous_version="rel_old",
        candidate_manifest_sha256=prepared.candidate_manifest_sha256,
        candidate_receipt_sha256=prepared.candidate_receipt_sha256,
    )
    manifest.write_bytes(original + b"\n")
    with pytest.raises(ApplicationError, match="manifest changed"):
        worker.execute(install, requested)
    assert install.version().name == "rel_old"
    manifest.write_bytes(original)
    worker.execute(install, requested)
    assert requested.phase == "completed"
    assert install.version().name == _VERSION

    manifest.write_bytes(original + b"\n")
    interrupted = replace(requested, phase="verifying")
    with pytest.raises(ApplicationError, match="manifest changed"):
        worker.recover_interrupted(install, interrupted)


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "same_size",
        "mapped",
        "extra",
        "epoch",
        "expired",
        "unavailable",
        "during_scan",
        "late_extra",
    ],
)
def test_prepared_revalidation_requires_live_ntfs_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    archive = _archive(tmp_path / "archive.zip")
    install = _install(tmp_path / "install")
    staged = ActivationVerification(collect_receipt=True)
    stage_package(install, archive, local=True, verification=staged)
    if staged.receipt is None or staged.manifest_sha256 is None:
        pytest.skip("This test needs a local NTFS journal accessible through a file handle")

    receipt_path = tmp_path / "receipt.json"
    digest = staged.receipt.save(receipt_path)
    receipt = PayloadReceipt.load(
        receipt_path, digest=digest, manifest_sha256=staged.manifest_sha256
    )
    assert receipt is not None
    checking = ActivationVerification(
        staged.manifest_sha256,
        receipt,
        hold_files=change in {"none", "late_extra"},
    )
    root = install.version(_VERSION)
    target = root / "runtime/vBot.Python.exe"
    native_digest, ordinary_digest = _ntfs_revision.NtfsFile.digest, packages.digest
    reads = []
    journal_reads = []
    journal = _ntfs_revision.NtfsFile.journal

    def observe_native(file: _ntfs_revision.NtfsFile, size: int) -> str:
        reads.append(size)
        return native_digest(file, size)

    def observe_portable(path: Path) -> str:
        reads.append(path.stat().st_size)
        return ordinary_digest(path)

    def observed_journal(file: _ntfs_revision.NtfsFile) -> _ntfs_revision.Journal | None:
        current = journal(file)
        assert current is not None
        journal_reads.append(current)
        if change == "unavailable":
            return None
        if change == "epoch" or (change == "during_scan" and len(journal_reads) == 2):
            return replace(current, id=current.id + 1)
        if change == "expired":
            next_usn = max(receipt.journal_watermark + 1, current.next_usn)
            return replace(current, first_usn=receipt.journal_watermark + 1, next_usn=next_usn)
        return current

    monkeypatch.setattr(_ntfs_revision.NtfsFile, "digest", observe_native)
    monkeypatch.setattr(_ntfs_revision.NtfsFile, "journal", observed_journal)
    monkeypatch.setattr(packages, "digest", observe_portable)

    if change == "mapped":
        with target.open("r+b") as output, mmap.mmap(output.fileno(), 0) as mapped:
            mapped[:] = b"changed"
            mapped.flush()
            with pytest.raises(ApplicationError, match="file verification failed"):
                validate_release(root, verification=checking)
        assert reads
    elif change == "same_size":
        original = target.stat()
        target.write_bytes(b"changed")
        os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
        with pytest.raises(ApplicationError, match="file verification failed"):
            validate_release(root, verification=checking)
        assert reads
    elif change == "extra":
        _write(root, "app/foreign.py")
        with pytest.raises(ApplicationError, match="unexpected"):
            validate_release(root, verification=checking)
    else:
        try:
            validate_release(root, verification=checking)
            assert len(reads) == (0 if change in {"none", "late_extra"} else len(receipt.files))
            if change not in {"none", "late_extra"}:
                return
            checking.hold_files = False

            if change == "late_extra":
                native_inventory = _ntfs_revision.matching_directory_files

                def add_after_inventory(*args: Any, **kwargs: Any) -> set[str] | None:
                    _write(root, "app/cli/foreign.py")
                    return native_inventory(*args, **kwargs)

                monkeypatch.setattr(_ntfs_revision, "matching_directory_files", add_after_inventory)
                with pytest.raises(ApplicationError, match="unexpected"):
                    validate_release(root, verification=checking)
                return

            # Normal startup can create disposable Python caches. The terminal
            # integrity check still walks the tree and removes those safe extras.
            with pytest.raises(PermissionError):
                target.open("r+b").close()
            cache = _write(root, _CACHE)

            def no_payload_reopen(path: Path, *, directory: bool = False):
                if not directory and path.name != "release.json":
                    pytest.fail(f"the terminal recheck reopened protected file {path.name}")
                return native_open(path, directory=directory)

            native_open = _ntfs_revision.open_file
            monkeypatch.setattr(_ntfs_revision, "open_file", no_payload_reopen)
            validate_release(root, remove_bytecode_caches=True, verification=checking)
            assert not cache.exists()
            assert reads == []
        finally:
            checking.close()


def test_staging_cleanup_failure_preserves_the_package_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path / "install")
    first = _archive(tmp_path / "first.zip", marker=b"first")
    changed = _archive(tmp_path / "changed.zip", marker=b"changed")
    assert stage_package(install, first, local=True) == _VERSION

    def cannot_remove(_path: Path) -> None:
        raise PermissionError("staging directory is held open")

    with monkeypatch.context() as patch:
        patch.setattr(packages.shutil, "rmtree", cannot_remove)
        assert stage_package(install, first, local=True) == _VERSION
        with pytest.raises(ApplicationError, match="different payload"):
            stage_package(install, changed, local=True)


@pytest.mark.parametrize("protocol", [None, True, 2, 1])
@pytest.mark.parametrize("admission", ["staging", "activation"])
def test_authenticated_installation_requires_a_compatible_package_before_admission(
    tmp_path: Path, protocol: object, admission: str
) -> None:
    original = _install(tmp_path / "install")
    original.root.mkdir()
    pointer = original.root / "active-version"
    pointer.write_text("rel_current\n", encoding="ascii")
    install = replace(
        original,
        server_access=access_config(
            "authenticated", public_url="https://vbot.example", trusted_proxies=["127.0.0.1"]
        ),
    )
    archive = _archive(tmp_path / "release.zip", access_protocol=protocol)
    if admission == "activation":
        # A package prepared while access was local is checked again after the
        # host enables authentication; merely being staged grants no exemption.
        stage_package(original, archive, local=True)

    def admit() -> None:
        if admission == "staging":
            stage_package(install, archive, local=True)
        else:
            install.activate(_VERSION)

    if type(protocol) is int and protocol == 1:
        admit()
        assert install.version(_VERSION).is_dir()
        assert install.version().name == (_VERSION if admission == "activation" else "rel_current")
    else:
        with pytest.raises(ApplicationError):
            admit()
        assert pointer.read_text(encoding="ascii") == "rel_current\n"
        if admission == "staging":
            assert not install.version(_VERSION).exists()


_DOWNLOADS = "https://github.com/Vironnimo/vbot/releases"


@pytest.mark.parametrize("oversized", [False, True])
def test_download_bounds_release_identity_while_reading_and_closes_the_stream(
    tmp_path: Path, oversized: bool
) -> None:
    respx = pytest.importorskip("respx")
    install = _install(tmp_path / "install", public_key="key")
    install.root.mkdir()
    (install.root / "active-version").write_text("rel_active\n", encoding="ascii")
    identity = json.dumps(
        {"schema_version": 1, "version_id": "rel_active", "channel": "release"}
    ).encode()

    class Body(httpx.SyncByteStream):
        closed = False

        @override
        def __iter__(self) -> Iterator[bytes]:
            yield identity.ljust(packages.MAX_IDENTITY_BYTES, b" ")
            if oversized:
                yield b" "
                raise AssertionError("The updater consumed data beyond the identity limit")

        @override
        def close(self) -> None:
            self.closed = True

    body = Body()
    with respx.mock() as router:
        router.get(f"{install.download_base}/{RELEASE_IDENTITY_ASSET}").mock(
            return_value=httpx.Response(200, stream=body)
        )
        if oversized:
            with pytest.raises(ApplicationError):
                download_release(install, "upd_bounded")
        else:
            assert download_release(install, "upd_bounded") is None

    assert body.closed
    assert not (install.root / "downloads").exists()


def _active_install(tmp_path: Path, channel: str, active: dict[str, str]) -> Installation:
    """An installation on *channel* whose active version `rel_active` is *active*."""
    install = replace(
        _install(tmp_path / "install", public_key="key"), release_url=CHANNEL_URLS[channel]
    )
    (install.root / "versions" / "rel_active").mkdir(parents=True)
    (install.root / "versions" / "rel_active" / "release.json").write_text(
        json.dumps(active), encoding="utf-8"
    )
    (install.root / "active-version").write_text("rel_active\n", encoding="ascii")
    return install


@pytest.mark.parametrize(
    "recovery", ["range", "replaced", "invalid-range", "weak-validator", "unsatisfiable"]
)
def test_interrupted_release_download_resumes_only_a_matching_asset(
    tmp_path: Path, recovery: str
) -> None:
    respx = pytest.importorskip("respx")
    install = _active_install(tmp_path, "release", {"version": "0.9.0", "channel": "release"})
    archive = package_name("server")
    base = f"{_DOWNLOADS}/download/v1.0.0"
    requests: list[tuple[str | None, str | None]] = []

    class BrokenBody(httpx.SyncByteStream):
        @override
        def __iter__(self) -> Iterator[bytes]:
            yield b"abc"
            raise httpx.ReadError("connection dropped")

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append((request.headers.get("range"), request.headers.get("if-range")))
        assert request.headers["accept-encoding"] == "identity"
        if len(requests) == 1:
            tag = 'W/"old"' if recovery == "weak-validator" else '"old"'
            return httpx.Response(
                200, headers={"ETag": tag, "Content-Length": "6"}, stream=BrokenBody()
            )
        if len(requests) == 2 and recovery == "unsatisfiable":
            return httpx.Response(416)
        if len(requests) == 2 and recovery in ("range", "invalid-range"):
            return httpx.Response(
                206,
                headers={
                    "ETag": '"old"',
                    "Content-Range": "bytes 3-5/6" if recovery == "range" else "bytes 2-4/6",
                },
                content=b"def",
            )
        return httpx.Response(200, headers={"ETag": '"new"'}, content=b"new file")

    with respx.mock() as router:
        router.get(f"{install.download_base}/{RELEASE_IDENTITY_ASSET}").respond(
            json={
                "schema_version": 1,
                "version_id": "rel_newer",
                "version": "1.0.0",
                "channel": "release",
            }
        )
        router.get(f"{base}/{archive}").mock(side_effect=serve)
        router.get(f"{base}/{archive}.sig").respond(content=b"signature")
        path = download_release(install, "upd_resume")
    assert path is not None
    assert path.read_bytes() == (b"abcdef" if recovery == "range" else b"new file")
    expected = [
        (None, None),
        (None, None) if recovery == "weak-validator" else ("bytes=3-", '"old"'),
    ]
    if recovery in ("invalid-range", "unsatisfiable"):
        expected.append((None, None))
    assert requests == expected


@pytest.mark.parametrize(
    ("channel", "identity_channel", "published", "version", "package_published"),
    [
        pytest.param("release", "release", "rel_active", "1.0.0", True, id="already-active"),
        pytest.param("release", "release", "rel_newer", "1.0.0", True, id="newer-release"),
        pytest.param("main", "main", "rel_newer", "1.1.0.dev3", True, id="newer-main-build"),
        pytest.param("release", "release", "rel_newer", "1.0.0", False, id="no-package"),
        # The version becomes the tag of the release download URL.
        pytest.param("release", "release", "rel_newer", "1.0.0/../../x", True, id="unsafe-version"),
        # A release without the identity names no version and is never downloaded.
        pytest.param("release", "release", None, "1.0.0", True, id="no-identity"),
        pytest.param("release", "main", "rel_newer", "1.0.0", True, id="other-channel"),
        pytest.param("main", "release", "rel_active", "1.0.0", True, id="other-channel-active"),
        pytest.param("release", None, "rel_newer", "1.0.0", True, id="no-channel"),
    ],
)
def test_download_fetches_the_platform_package_only_for_a_version_not_yet_active(
    tmp_path: Path,
    channel: str,
    identity_channel: str | None,
    published: str | None,
    version: str,
    package_published: bool,
) -> None:
    respx = pytest.importorskip("respx")
    install = _active_install(tmp_path, channel, {"version": "0.9.0", "channel": "release"})
    archive = package_name("server")
    # Only these release downloads are mocked, so a GitHub API request fails. The
    # release channel downloads the packages from the tag the latest identity names,
    # so a release published meanwhile cannot mix in.
    identity_base, package_base = {
        "release": (f"{_DOWNLOADS}/latest/download", f"{_DOWNLOADS}/download/v{version}"),
        "main": (f"{_DOWNLOADS}/download/main-build", f"{_DOWNLOADS}/download/main-build"),
    }[channel]
    storage = "https://release-assets.example"
    identity = {
        "schema_version": 1,
        "version_id": published,
        "version": version,
        "channel": identity_channel,
    }
    with respx.mock(assert_all_called=False) as router:
        identity_route = router.get(f"{identity_base}/{RELEASE_IDENTITY_ASSET}")
        if published:
            identity_route.respond(json=identity)
        else:
            identity_route.respond(404)
        # GitHub redirects every release download to its asset storage.
        for name in (archive, archive + ".sig"):
            route = router.get(f"{package_base}/{name}")
            if package_published:
                route.respond(302, headers={"Location": f"{storage}/{name}"})
            else:
                route.respond(404)
        package = router.get(f"{storage}/{archive}").respond(content=b"zip")
        router.get(f"{storage}/{archive}.sig").respond(content=b"sig")
        labels: list[str | None] = []

        if (
            published is None
            or not package_published
            or "/" in version
            or identity_channel != channel
        ):
            with pytest.raises(ApplicationError):
                download_release(install, "upd_test")
            assert not package.called
            return
        if channel == "release" and published != "rel_active":
            from cli.application.packages import ReleaseOfferChangedError

            with pytest.raises(ReleaseOfferChangedError):
                download_release(install, "upd_test", reviewed_version_id="different_offer")
            assert not package.called
        result = download_release(
            install, "upd_test", progress=lambda _message, label: labels.append(label)
        )

    assert labels == [version]
    if published == "rel_active":
        assert result is None
        assert not package.called
    else:
        assert result is not None and result.name == archive
        assert result.read_bytes() == b"zip"
        assert result.with_suffix(".zip.sig").read_bytes() == b"sig"


_MAIN_REVISION = "a" * 40
_EARLIER = "2026-11-07T17:00:00.000000Z"
_LATER = "2026-11-07T18:00:00.000000Z"


@pytest.mark.parametrize(
    ("channel", "active", "offered", "refused"),
    [
        # Switching from main to release: the release of the version the main
        # build carries, or an earlier one, would take the installation back.
        pytest.param("release", ("0.4.25", "main"), "0.4.25", True, id="release-of-main-version"),
        pytest.param("release", ("0.4.25", "main"), "0.4.24", True, id="earlier-release"),
        pytest.param("main", ("0.4.26", "release"), "0.4.25", True, id="earlier-main-build"),
        pytest.param("release", ("1.10.0", "release"), "1.9.9", True, id="numeric-order"),
        pytest.param("release", ("0.4.25", "main"), "0.4.26", False, id="newer-release"),
        pytest.param("main", ("0.4.25", "release"), "0.4.25", False, id="main-after-its-release"),
        pytest.param("main", ("0.4.25", "main"), "0.4.25", False, id="next-main-build"),
        pytest.param("release", ("1.0", "release"), "1.0.1", False, id="padded-version"),
        pytest.param("release", ("unknown", "main"), "0.4.24", False, id="unordered-version"),
        # Builds of one version order by commit time: a local build of unpushed
        # commits is newer than the channel's main build until the next push.
        pytest.param(
            "main", ("0.4.25", "main", _LATER), ("0.4.25", _EARLIER), True, id="older-commit"
        ),
        pytest.param(
            "main", ("0.4.25", "main", _LATER), ("0.4.25", None), True, id="predates-commit-times"
        ),
        pytest.param(
            "main", ("0.4.25", "main", _EARLIER), ("0.4.25", _LATER), False, id="later-commit"
        ),
        pytest.param(
            "main", ("0.4.25", "main", _LATER), ("0.4.25", "late"), False, id="unordered-commit"
        ),
    ],
)
def test_download_refuses_a_channel_version_not_newer_than_the_active_one(
    tmp_path: Path,
    channel: str,
    active: tuple[str, ...],
    offered: str | tuple[str, str | None],
    refused: bool,
) -> None:
    respx = pytest.importorskip("respx")
    active_version, active_channel, *active_time = active
    offered, offered_time = (offered, None) if isinstance(offered, str) else offered
    active_manifest = {
        "version": active_version,
        "revision": _MAIN_REVISION,
        "channel": active_channel,
    }
    if active_time:
        active_manifest["committed_at"] = active_time[0]
    install = _active_install(tmp_path, channel, active_manifest)
    archive = package_name("server")
    identity_base, package_base = {
        "release": (f"{_DOWNLOADS}/latest/download", f"{_DOWNLOADS}/download/v{offered}"),
        "main": (f"{_DOWNLOADS}/download/main-build", f"{_DOWNLOADS}/download/main-build"),
    }[channel]
    identity = {
        "schema_version": 1,
        "version_id": "rel_offered",
        "version": offered,
        "revision": "b" * 40,
        "channel": channel,
    }
    if offered_time is not None:
        identity["committed_at"] = offered_time
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{identity_base}/{RELEASE_IDENTITY_ASSET}").respond(json=identity)
        package = router.get(f"{package_base}/{archive}").respond(content=b"zip")
        router.get(f"{package_base}/{archive}.sig").respond(content=b"sig")

        if not refused:
            assert download_release(install, "upd_order") is not None
            assert package.called
            return
        with pytest.raises(packages.OlderReleaseError) as refusal:
            download_release(install, "upd_order")

    assert not package.called
    assert not (install.root / "downloads").exists()
    message = str(refusal.value)
    assert f"vBot {offered} (bbbbbbbb)" in message
    assert f"active vBot {active_version} (aaaaaaaa)" in message
    # The way back to updates names the channel the active version came from.
    assert (
        f"vbot update {offered}" in message
        if channel == "release"
        else "vbot update --help" in message
    )
    if active_channel != channel:
        assert f"vbot application channel {active_channel}" in message
    else:
        assert "vbot application channel" not in message


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "large-identity",
        "already-active",
        "identity-version",
        "identity-channel",
        "identity-protocol",
        "signed-version",
        "signed-channel",
        "signed-protocol",
        "signed-protocol-bool",
        "signed-revision",
        "signed-identity",
    ],
)
def test_selected_release_requires_the_exact_supported_signed_target(
    tmp_path: Path, change: str
) -> None:
    respx = pytest.importorskip("respx")
    install = _active_install(tmp_path, "main", {"version": "2.0.0", "channel": "main"})
    selected = "1.2.3"
    version_id = "rel_active" if change == "already-active" else "rel_selected"
    revision = "a" * 40
    archive = _archive(
        tmp_path / "package.zip",
        version="rel_other" if change == "signed-identity" else version_id,
        channel="main" if change == "signed-channel" else "release",
        release_version="1.2.4" if change == "signed-version" else selected,
        revision="b" * 40 if change == "signed-revision" else revision,
        switch_protocol=(
            None if change == "signed-protocol" else True if change == "signed-protocol-bool" else 1
        ),
    )
    public_key = _sign(archive, Ed25519PrivateKey.generate())
    install = replace(install, release_public_key=public_key)
    identity = {
        "schema_version": 1,
        "version_id": version_id,
        "version": "1.2.4" if change == "identity-version" else selected,
        "revision": revision,
        "channel": "main" if change == "identity-channel" else "release",
        "version_switch_protocol": 2 if change == "identity-protocol" else 1,
    }
    if change == "large-identity":
        identity["assets"] = {f"asset-{number}": "a" * 64 for number in range(47)}
        assert len(json.dumps(identity, separators=(",", ":"))) <= packages.MAX_IDENTITY_BYTES
        assert len(json.dumps(identity, indent=2)) > packages.MAX_IDENTITY_BYTES
    if change == "already-active":
        (install.version() / "release.json").write_text(json.dumps(identity), encoding="utf-8")
    base = f"{_DOWNLOADS}/download/v{selected}"
    name = package_name(install.install_shape)
    with respx.mock(assert_all_called=False) as router:
        identity_route = router.get(f"{base}/{RELEASE_IDENTITY_ASSET}").respond(json=identity)
        package_route = router.get(f"{base}/{name}").respond(content=archive.read_bytes())
        router.get(f"{base}/{name}.sig").respond(
            content=archive.with_suffix(".zip.sig").read_bytes()
        )
        if change.startswith("identity-"):
            with pytest.raises(ApplicationError):
                download_release(install, "upd_selected", release_version=f"v{selected}")
            assert not package_route.called
            assert not (install.root / "downloads").exists()
            return
        downloaded = download_release(install, "upd_selected", release_version=f"v{selected}")
        assert identity_route.called
        if change == "already-active":
            assert downloaded is None
            assert not package_route.called
            return
        assert downloaded is not None
        assert json.loads((downloaded.parent / RELEASE_IDENTITY_ASSET).read_text()) == identity
        if change.startswith("signed-"):
            with pytest.raises(ApplicationError):
                stage_package(install, downloaded, release_version=selected)
            assert not install.version(version_id).exists()
            assert install.version().name == "rel_active"
            return
        assert stage_package(install, downloaded, release_version=selected) == version_id
        assert (
            stage_package(
                install, install.version(version_id), local=True, release_version=f"v{selected}"
            )
            == version_id
        )
        with pytest.raises(ApplicationError):
            stage_package(install, install.version(version_id), local=True, release_version="1.2.4")
        assert install.channel == "main"
        assert install.version().name == "rel_active"

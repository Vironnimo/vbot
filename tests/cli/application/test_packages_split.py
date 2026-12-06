"""Split releases reuse only verified runtime bytes and keep full version trees."""

from __future__ import annotations

import errno
import hashlib
import json
import stat
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cli.application.package_parts import SPLIT_PACKAGE_PROTOCOL, is_runtime_member, part_name
from cli.application.packages import (
    RELEASE_IDENTITY_ASSET,
    download_release,
    stage_package,
    validate_release,
)
from cli.application.state import (
    CHANNEL_URLS,
    RELEASE_TAG_DOWNLOADS,
    ApplicationError,
    current_platform,
    package_name,
)
from tests.cli.application.test_packages import _install, _payload, _sign
from tests.directory_links import link_directory

_NAME = package_name("server")
_APP = part_name(_NAME, "app")
_RUNTIME = part_name(_NAME, "runtime")
_DLL = "runtime/libs/dependency.bin"
_LAUNCHER = "runtime/vBot.Python.exe"
_PYTHON = "runtime/bin/python3"
_LINUX = current_platform().startswith("linux-")


def _payload_for(
    version_id: str,
    version: str,
    library: bytes,
    launcher: bytes,
    *,
    channel: str = "main",
    executable_helper: bool = False,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    files = {**_payload(marker=launcher), _DLL: library}
    if _LINUX:
        files[_PYTHON] = b"python"
    identity = {
        "schema_version": 1,
        "version_id": version_id,
        "version": version,
        "channel": channel,
        "revision": "a" * 40,
        "split_package_protocol": SPLIT_PACKAGE_PROTOCOL,
        "version_switch_protocol": 1,
    }
    manifest = {
        **identity,
        "bootstrap_protocol": 1,
        "platform": current_platform(),
        "install_shape": "server",
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
    }
    if _LINUX:
        manifest["runtime_executables"] = [_PYTHON, _DLL] if executable_helper else [_PYTHON]
    return identity, {"release.json": json.dumps(manifest).encode(), **files}


def _zip(path: Path, payload: dict[str, bytes], *, executables: set[str] | None = None) -> Path:
    if executables is None:
        manifest = json.loads(payload.get("release.json", b"{}"))
        executables = set(manifest.get("runtime_executables", []))
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in payload.items():
            member = zipfile.ZipInfo(name)
            mode = 0o755 if name in executables else 0o644
            member.external_attr = (stat.S_IFREG | mode) << 16
            archive.writestr(member, content)
    return path


def _parts(path: Path, payload: dict[str, bytes]) -> tuple[Path, Path]:
    path.mkdir()
    return (
        _zip(
            path / _APP,
            {name: data for name, data in payload.items() if not is_runtime_member(name)},
        ),
        _zip(
            path / _RUNTIME,
            {name: data for name, data in payload.items() if is_runtime_member(name)},
            executables=set(json.loads(payload["release.json"]).get("runtime_executables", [])),
        ),
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "reuse",
        "different",
        "exact_release",
        "full_disk",
        "corrupt",
        "linked",
        "bad_signature",
        "mixed_runtime",
        "mixed_app",
        "retained_matching",
        "retained_stale",
        "retained_full_disk",
    ],
)
def test_signed_split_update_stages_an_independent_complete_version(
    tmp_path: Path, scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    respx = pytest.importorskip("respx")
    key = Ed25519PrivateKey.generate()
    library = b"library"
    _, active_payload = _payload_for("rel_old", "1.0.0", library, b"old launcher")
    full = _zip(tmp_path / _NAME, active_payload)
    install = replace(
        _install(tmp_path / "install", public_key=_sign(full, key)),
        release_url=CHANNEL_URLS["main"],
    )
    assert stage_package(install, full) == "rel_old"
    (install.root / "active-version").write_text("rel_old\n", encoding="ascii")
    previous_library = install.version() / _DLL
    changed_runtime = scenario in {"different", "exact_release"} or scenario.startswith("retained_")
    expected_library = b"new library" if changed_runtime else library
    exact = "0.9.0" if scenario == "exact_release" else None
    identity, payload = _payload_for(
        "rel_new",
        exact or "1.1.0",
        expected_library,
        b"new launcher",
        channel="release" if exact else "main",
    )
    if scenario == "linked":
        outside = previous_library.parent.rename(tmp_path / "runtime-source")
        link_directory(previous_library.parent, outside)
    elif scenario in {"corrupt", "bad_signature", "mixed_runtime"}:
        previous_library.write_bytes(b"corrupt")
    elif scenario == "mixed_app":
        _, payload = _payload_for("rel_other", "1.1.1", library, b"other launcher")
    app, runtime = _parts(tmp_path / "published", payload)
    if scenario == "mixed_runtime":
        _zip(
            runtime,
            {
                name: b"different runtime" if name == _DLL else data
                for name, data in payload.items()
                if is_runtime_member(name)
            },
            executables={_PYTHON},
        )
    _sign(app, key)
    _sign(runtime, Ed25519PrivateKey.generate() if scenario == "bad_signature" else key)
    if scenario.startswith("retained_"):
        retained = runtime
        previous_identity = identity
        if scenario == "retained_stale":
            previous_identity, previous_payload = _payload_for(
                "rel_superseded", "1.0.1", library, b"superseded launcher"
            )
            _, retained = _parts(tmp_path / "previous-offer", previous_payload)
            _sign(retained, key)
        downloads = install.root / "downloads" / "upd_split"
        downloads.mkdir(parents=True)
        (downloads / RELEASE_IDENTITY_ASSET).write_text(
            json.dumps(previous_identity), encoding="utf-8"
        )
        for path in (retained, retained.with_suffix(".zip.sig")):
            (downloads / path.name).write_bytes(path.read_bytes())
    base = f"{RELEASE_TAG_DOWNLOADS}/v{exact}" if exact else install.download_base
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{base}/{RELEASE_IDENTITY_ASSET}").respond(json=identity)
        for archive in (app, runtime):
            signature = archive.with_suffix(".zip.sig")
            router.get(f"{base}/{archive.name}").respond(content=archive.read_bytes())
            router.get(f"{base}/{signature.name}").respond(content=signature.read_bytes())
        downloaded = download_release(
            install, "upd_split", reviewed_version_id="rel_new", release_version=exact
        )
        assert downloaded is not None and downloaded.name == _APP
        assert len(router.calls) == 3
        full_disk = scenario in {"full_disk", "retained_full_disk"}
        if full_disk:
            open_file = Path.open

            def open_on_full_disk(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
                if mode == "xb" and path.name == Path(_DLL).name:
                    raise OSError(errno.ENOSPC, "test installation disk full")
                return open_file(path, mode, *args, **kwargs)

            monkeypatch.setattr(Path, "open", open_on_full_disk)
        fails = full_disk or scenario in {"bad_signature", "mixed_runtime", "mixed_app"}
        if fails:
            with pytest.raises(ApplicationError) as failure:
                stage_package(install, downloaded)
            if full_disk:
                assert isinstance(failure.value.__cause__, OSError)
                assert failure.value.__cause__.errno == errno.ENOSPC
        else:
            assert stage_package(install, downloaded, release_version=exact) == "rel_new"
        requested = [call.request.url.path.rsplit("/", 1)[-1] for call in router.calls]
    wanted = [RELEASE_IDENTITY_ASSET, _APP, _APP + ".sig"]
    if not full_disk and scenario not in {"reuse", "mixed_app", "retained_matching"}:
        wanted.extend([_RUNTIME, _RUNTIME + ".sig"])
    assert requested == wanted
    assert install.version().name == "rel_old"
    candidate = install.version("rel_new")
    if fails:
        assert not candidate.exists()
        if full_disk:
            assert previous_library.read_bytes() == library
        return
    assert (candidate / _LAUNCHER).read_bytes() == b"new launcher"
    assert (candidate / _DLL).read_bytes() == expected_library
    previous_library.write_bytes(b"modified after the update")
    validate_release(candidate)


def test_local_split_update_uses_only_its_sibling_when_installed_runtime_is_unusable(
    tmp_path: Path,
) -> None:
    install = _install(tmp_path / "install")
    _, active_payload = _payload_for("rel_old", "1.0.0", b"library", b"old launcher")
    assert stage_package(install, _zip(tmp_path / _NAME, active_payload), local=True) == "rel_old"
    (install.root / "active-version").write_text("rel_old\n", encoding="ascii")
    (install.version() / _DLL).write_bytes(b"corrupt")
    _, payload = _payload_for("rel_new", "1.1.0", b"library", b"new launcher")
    app, runtime = _parts(tmp_path / "local", payload)
    moved = runtime.rename(tmp_path / runtime.name)
    with pytest.raises(ApplicationError):
        stage_package(install, app, local=True)
    assert not install.version("rel_new").exists()
    moved.rename(runtime)
    assert stage_package(install, app, local=True) == "rel_new"
    validate_release(install.version("rel_new"))


@pytest.mark.skipif(not _LINUX, reason="Linux executable modes")
@pytest.mark.parametrize("case", ["damaged_mode", "changed_target", "mismatched_archive"])
def test_split_update_uses_the_target_executable_modes(tmp_path: Path, case: str) -> None:
    install = _install(tmp_path / "install")
    _, active = _payload_for("rel_old", "1.0.0", b"library", b"old", executable_helper=True)
    assert stage_package(install, _zip(tmp_path / _NAME, active), local=True) == "rel_old"
    (install.root / "active-version").write_text("rel_old\n", encoding="ascii")
    previous_helper = install.version() / _DLL
    if case == "damaged_mode":
        previous_helper.chmod(0o644)
    _, payload = _payload_for(
        "rel_new",
        "1.1.0",
        b"new library" if case == "mismatched_archive" else b"library",
        b"new",
        executable_helper=case != "changed_target",
    )
    app, runtime = _parts(tmp_path / "local", payload)
    if case == "mismatched_archive":
        _zip(
            runtime,
            {name: data for name, data in payload.items() if is_runtime_member(name)},
            executables={_PYTHON},
        )
        with pytest.raises(ApplicationError):
            stage_package(install, app, local=True)
        assert not install.version("rel_new").exists()
    else:
        runtime.unlink()
        assert stage_package(install, app, local=True) == "rel_new"
        assert bool((install.version("rel_new") / _DLL).stat().st_mode & 0o111) == (
            case == "damaged_mode"
        )
        assert bool(previous_helper.stat().st_mode & 0o111) == (case != "damaged_mode")
        validate_release(install.version("rel_new"))

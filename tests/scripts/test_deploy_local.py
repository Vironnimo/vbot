from __future__ import annotations

import os
import time
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cli.application.state import Installation, Operation, exclusive, write_json
from scripts import deploy_local


def test_deploy_exports_the_selected_commit_when_head_advances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "checkout"
    repo.mkdir()
    monkeypatch.setattr(deploy_local, "CHECKOUT", repo)
    deploy_local._git("init", "--quiet")
    marker = repo / "marker"
    for content in ("selected", "later"):
        marker.write_text(content, encoding="utf-8")
        deploy_local._git("add", "marker")
        deploy_local._git(
            "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", content
        )
    revision = deploy_local._git("rev-parse", "HEAD^").strip()
    export = tmp_path / "export"
    deploy_local._export_revision(revision, export)
    assert (export / "marker").read_text(encoding="utf-8") == "selected"
    with pytest.raises(deploy_local.DeployError):
        deploy_local._export_revision("0" * 40, tmp_path / "failed-export")


@pytest.mark.parametrize(
    (
        "installed_protocol",
        "target_protocol",
        "keep_build",
        "update_result",
        "split",
        "cleanup_fails",
    ),
    [
        pytest.param(None, 1, False, 0, False, False, id="older-installed-updater"),
        pytest.param(1, None, False, 0, False, False, id="older-target"),
        pytest.param(1, 1, False, 0, True, False, id="compact-update"),
        pytest.param(1, 1, True, 0, True, False, id="keep-both-parts"),
        pytest.param(1, 1, False, 1, True, False, id="retain-parts-after-failure"),
        pytest.param(1, 1, False, 0, True, True, id="successful-update-with-locked-cache"),
        pytest.param(1, 1, False, "preflight", True, False, id="preflight-failed"),
        pytest.param(1, 1, False, "changed", True, False, id="concurrent-installation-change"),
        pytest.param(1, 1, False, "spawn", True, False, id="updater-could-not-start"),
        pytest.param(1, 1, False, "handoff", True, False, id="handoff-write-failed"),
        pytest.param(1, 1, False, "wait", True, False, id="updater-outcome-unknown"),
        pytest.param(1, 1, False, "rejected", True, False, id="uninstall-after-rejected-update"),
        pytest.param(1, 1, False, "terminal", True, False, id="uninstall-after-terminal-update"),
        pytest.param(1, 1, False, "terminal-retry", True, False, id="retry-after-terminal-update"),
        pytest.param(1, 1, False, "spawn-retry", True, False, id="retry-after-failed-start"),
        pytest.param(1, 1, False, "pending", True, False, id="launcher-exited-worker-pending"),
        pytest.param(1, 1, False, "catalog", True, False, id="unreadable-update-catalog"),
    ],
)
def test_deploy_builds_and_passes_the_package_the_installed_updater_supports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    installed_protocol: int | None,
    target_protocol: int | None,
    keep_build: bool,
    update_result: int | str,
    split: bool,
    cleanup_fails: bool,
) -> None:
    install = Installation(
        tmp_path / "install", "server", "127.0.0.1", 22332, str(tmp_path / "data")
    )
    active = install.version("v1_abcdefabcdef")
    active.mkdir(parents=True)
    manifest = {} if installed_protocol is None else {"split_package_protocol": installed_protocol}
    write_json(active / "release.json", manifest)
    install.save()
    install.activate(active.name)
    work = tmp_path / "work"
    full_archive = "vbot-windows-x86_64-server.zip"
    app_part = "vbot-windows-x86_64-server-app.zip"
    runtime_part = "vbot-windows-x86_64-server-runtime.zip"
    produced = {app_part, runtime_part} if split else {full_archive}
    revision = "f" * 40
    target = deploy_local.version_id("1.0.0", revision)
    project = '[project]\nversion = "1.0.0"\n'
    if target_protocol is not None:
        project += f"[tool.vbot.package]\nsplit-package-protocol = {target_protocol}\n"

    def export(selected: str, destination: Path) -> None:
        assert selected == revision
        destination.mkdir(parents=True)
        (destination / "pyproject.toml").write_text(project, encoding="utf-8")

    def build(command: Sequence[str | Path], *, cwd: Path) -> None:
        assert command[command.index("--revision") + 1] == revision
        assert command[command.index("--history-source") + 1] == deploy_local.CHECKOUT
        assert ("--update-parts-only" in command) is split
        output = Path(command[command.index("--output") + 1])
        assert cwd == output.parent / "source"
        (output / deploy_local.PLATFORM / "server").mkdir(parents=True)
        artifacts = output / "artifacts"
        artifacts.mkdir(parents=True)
        for name in produced:
            (artifacts / name).touch()
        if update_result == "changed":
            other = install.version("v1_newer")
            other.mkdir()
            write_json(other / "release.json", {})
            install.activate(other.name)

    archives: list[Path] = []
    bad_record = install.root / "operations" / "unavailable.json"

    def activate_target(target_install: Installation = install) -> None:
        version = target_install.version(target)
        version.mkdir(parents=True)
        write_json(version / "release.json", {"version_id": target, "revision": revision})
        target_install.activate(target)

    def update(
        command: list[str], *, cwd: Path, env: dict[str, str]
    ) -> nullcontext[SimpleNamespace]:
        args = [str(install.root / "vBot.exe"), "update", "--package"]
        archive = Path(command[-1])
        assert command[:-1] == args
        assert archive.name == (app_part if split else full_archive)
        assert cwd == Path.home()
        assert "VBOT_UPDATE_HANDOFF" not in env
        assert env["VBOT_TEST_OTHER_ENVIRONMENT_VARIABLE"] == "preserved"
        assert {path.name for path in archive.parent.iterdir()} == produced
        assert (archive.parents[2] / "source").is_dir() is keep_build
        assert (archive.parents[1] / deploy_local.PLATFORM).is_dir() is keep_build
        archives.append(archive)
        if update_result in {"spawn", "spawn-retry"}:
            raise FileNotFoundError("test launcher is missing")

        def wait() -> int:
            if update_result == "wait":
                raise OSError("test wait failed")
            if update_result in {"terminal", "terminal-retry", "pending"}:
                Operation(
                    "upd_own",
                    phase="queued" if update_result == "pending" else "failed",
                    package=str(archive.resolve()),
                    local_package=True,
                ).save(install)
                if update_result == "terminal":
                    # This unrelated build shares the original prefix and archive name.
                    build = archive.parents[2]
                    other_archive = build.with_name(f"{build.name}-other") / archive.relative_to(
                        build
                    )
                    Operation(
                        "upd_other", phase="queued", package=str(other_archive), local_package=True
                    ).save(install)
                return 1
            if update_result == "catalog":
                bad_record.parent.mkdir(parents=True)
                bad_record.write_text("{", encoding="utf-8")
                return 1
            if update_result == "rejected":
                return 1
            assert isinstance(update_result, int)
            result = update_result if len(archives) == 1 else 0
            if result == 0:
                activate_target()
            return result

        return nullcontext(SimpleNamespace(wait=wait))

    def preflight() -> None:
        if update_result == "preflight":
            raise OSError("test preflight failed")

    monkeypatch.setattr(deploy_local, "WORK_ROOT", work)
    monkeypatch.setattr(deploy_local, "RUNTIME_CACHE", work / "runtime-cache")
    monkeypatch.setattr(deploy_local, "_committed_revision", lambda: revision)
    monkeypatch.setattr(deploy_local, "_export_revision", export)
    monkeypatch.setattr(
        deploy_local,
        "_git",
        lambda *args: (
            project
            if args == ("show", f"{revision}:pyproject.toml")
            else "2026-12-05T13:00:00+00:00\n"
        ),
    )
    monkeypatch.setattr(deploy_local, "_build_webui", lambda _: None)
    monkeypatch.setattr(deploy_local, "_run", build)
    monkeypatch.setattr(deploy_local, "confinement_warning", preflight)
    monkeypatch.setattr(deploy_local.subprocess, "Popen", update)
    monkeypatch.setenv("VBOT_UPDATE_HANDOFF", "inherited-handoff")
    monkeypatch.setenv("VBOT_TEST_OTHER_ENVIRONMENT_VARIABLE", "preserved")

    if cleanup_fails:
        remove_tree = deploy_local.remove_tree

        def remove(path: Path, *, within: Path) -> None:
            if within == work / "builds":
                raise PermissionError("test lock held")
            remove_tree(path, within=within)

        monkeypatch.setattr(deploy_local, "remove_tree", remove)

    if update_result == "handoff":

        def fail_handoff(path: Path, value: dict[str, Any]) -> None:
            if value.get("returned") is False:
                raise PermissionError("handoff write failed")
            write_json(path, value)

        monkeypatch.setattr(deploy_local, "write_json", fail_handoff)

    if isinstance(update_result, str):
        if update_result in {"preflight", "spawn", "spawn-retry", "wait", "handoff", "changed"}:
            error_type = (
                deploy_local.DeployError
                if update_result in {"spawn", "spawn-retry", "handoff", "changed"}
                else OSError
            )
            with pytest.raises(error_type) as raised:
                deploy_local.deploy(install.root, keep_build=False)
        else:
            assert deploy_local.deploy(install.root, keep_build=False) == 1
        (failed_build,) = (work / "builds").iterdir()
        if update_result == "handoff":
            assert str(failed_build / "update.json") in str(raised.value)
        assert bool(archives) is (update_result not in {"handoff", "preflight", "changed"})
        assert {file.name for file in (failed_build / "build" / "artifacts").iterdir()} == produced
        retried = update_result in {"terminal-retry", "spawn-retry"}
        if retried:
            Operation(
                "upd_retry", phase="queued", package=str(archives[0]), local_package=True
            ).save(install)
        expired = time.time() - deploy_local.BUILD_RETENTION_SECONDS - 1
        os.utime(failed_build, (expired, expired))
        if update_result in {"rejected", "terminal"}:
            # Partial Windows uninstall can leave the directory after removing these records.
            for record in (install.root / "operations").glob("*.json"):
                record.unlink()
            (install.root / "application.json").unlink()
        next_install = replace(install, root=tmp_path / "next-install")
        next_install.save()
        activate_target(next_install)
        assert deploy_local.deploy(next_install.root, keep_build=False) == 0
        assert failed_build.exists() is (retried or update_result in {"wait", "pending", "catalog"})
        if update_result == "pending":
            Operation("upd_own", phase="failed", package=str(archives[0]), local_package=True).save(
                install
            )
        if update_result == "catalog":
            bad_record.unlink()
        if retried:
            Operation(
                "upd_retry", phase="failed", package=str(archives[0]), local_package=True
            ).save(install)
        if retried or update_result in {"pending", "catalog"}:
            assert deploy_local.deploy(next_install.root, keep_build=False) == 0
            assert not failed_build.exists()
        return

    exit_code = update_result
    assert deploy_local.deploy(install.root, keep_build=keep_build) == exit_code
    (first,) = archives
    if exit_code:
        # The independent updater can still need both original parts on a retry.
        assert deploy_local.deploy(install.root, keep_build=False) == 0
        assert archives[1] != first
        assert not archives[1].exists()
    if keep_build or exit_code or cleanup_fails:
        assert {path.name for path in first.parent.iterdir()} == produced
    else:
        assert not first.parents[2].exists()
    captured = capsys.readouterr()
    if keep_build:
        assert str(first.parents[2]) in captured.out.splitlines()[-2]
    if cleanup_fails:
        assert "test lock held" in captured.err
        assert target in captured.out.splitlines()[-1]


def test_deploy_prunes_only_expired_builds_that_can_be_discarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = Installation(tmp_path / "install", "desktop-client", None, None, None)
    revision = "f" * 40
    target = deploy_local.version_id("1.0.0", revision)
    install.version(target).mkdir(parents=True)
    write_json(
        install.version(target) / "release.json", {"version_id": target, "revision": revision}
    )
    install.save()
    install.activate(target)
    work = tmp_path / "cache"
    builds = work / "builds"
    now = time.time()
    expired = now - deploy_local.BUILD_RETENTION_SECONDS - 1

    def cached_build(path: Path, *, submitted: bool = False, modified: float = expired) -> Path:
        path.mkdir(parents=True)
        if submitted:
            write_json(path / "update.json", {"install": str(install.root), "returned": False})
        os.utime(path, (modified, modified))
        return path

    stale = cached_build(builds / f"{revision[:12]}-stale")
    settled = cached_build(builds / f"{revision[:12]}-settled", submitted=True)
    pending = cached_build(builds / f"{revision[:12]}-pending", submitted=True)
    unknown = cached_build(builds / f"{revision[:12]}-unknown", submitted=True)
    malformed = cached_build(builds / f"{revision[:12]}-invalid")
    write_json(malformed / "update.json", {"install": f"{install.root}\x00bad"})
    os.utime(malformed, (expired, expired))
    orphan = cached_build(builds / f"{revision[:12]}-orphan")
    write_json(orphan / "update.json", {"install": str(tmp_path / "removed"), "settled": False})
    os.utime(orphan, (expired, expired))
    active = cached_build(builds / f"{revision[:12]}-active")
    recent = cached_build(builds / f"{revision[:12]}-recent", modified=now)
    kept = cached_build(work / "kept" / f"{revision[:12]}-kept")
    legacy = cached_build(work / f"{revision[:12]}-legacy")
    cache = cached_build(work / "runtime-cache")
    for path, phase in [(settled, "failed"), (pending, "queued")]:
        package = path / "build" / "artifacts" / "vbot.zip"
        Operation(f"upd_{phase}", phase=phase, package=str(package.resolve())).save(install)

    monkeypatch.setattr(deploy_local, "WORK_ROOT", work)
    monkeypatch.setattr(deploy_local, "_committed_revision", lambda: revision)
    monkeypatch.setattr(deploy_local, "_git", lambda *_: '[project]\nversion="1.0.0"')
    with exclusive(active, "build"):
        os.utime(active, (expired, expired))
        assert deploy_local.deploy(install.root, keep_build=False) == 0
    assert not orphan.exists()
    assert not stale.exists()
    assert not settled.exists()
    assert all(
        path.is_dir() for path in (pending, unknown, malformed, active, recent, kept, legacy, cache)
    )


@pytest.mark.parametrize("phase", [None, "completed", "verifying", "needs_attention"])
def test_active_deploy_reports_the_latest_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str | None
) -> None:
    install = Installation(
        tmp_path / "install", "server", "127.0.0.1", 22332, str(tmp_path / "data")
    )
    revision = "a" * 40
    target = deploy_local.version_id("1.0.0", revision)
    install.version(target).mkdir(parents=True)
    release = install.version(target) / "release.json"
    write_json(release, {"version_id": target, "revision": revision})
    install.save()
    install.activate(target)
    if phase is not None:
        Operation(
            "upd_switch",
            phase=phase,
            previous_version="old",
            candidate_version=target,
            server_was_running=True,
            created_at="1",
        ).save(install)
        # A newer no-op can complete even after the normal server startup failed.
        Operation(
            "upd_noop",
            phase="completed",
            previous_version=target,
            candidate_version=target,
            created_at="2",
        ).save(install)
        Operation(
            "upd_other",
            phase="failed",
            previous_version=target,
            candidate_version="other",
            created_at="3",
        ).save(install)
    work = tmp_path / "work"
    monkeypatch.setattr(deploy_local, "WORK_ROOT", work)
    monkeypatch.setattr(deploy_local, "_committed_revision", lambda: revision)
    monkeypatch.setattr(deploy_local, "_git", lambda *_: '[project]\nversion="1.0.0"')
    if phase in {"needs_attention", "verifying"}:
        with pytest.raises(deploy_local.DeployError, match="upd_switch") as failure:
            deploy_local.deploy(install.root, keep_build=False)
        assert phase in str(failure.value)
    else:
        assert deploy_local.deploy(install.root, keep_build=False) == 0
    if phase is None:
        # A stale pointer or a colliding 12-character prefix cannot prove activation.
        write_json(release, {"version_id": target, "revision": revision[:12] + "b" * 28})
        with pytest.raises(deploy_local.DeployError):
            deploy_local.deploy(install.root, keep_build=False)
        release.unlink()
        with pytest.raises(deploy_local.DeployError):
            deploy_local.deploy(install.root, keep_build=False)
    assert not work.exists()

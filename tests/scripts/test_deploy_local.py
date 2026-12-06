from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from cli.application.state import Installation, Operation, write_json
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


@pytest.mark.parametrize(
    ("installed_protocol", "target_protocol", "keep_build", "exit_code", "split"),
    [
        pytest.param(None, 1, False, 0, False, id="older-installed-updater"),
        pytest.param(1, None, False, 0, False, id="older-target"),
        pytest.param(1, 1, False, 0, True, id="compact-update"),
        pytest.param(1, 1, True, 0, True, id="keep-both-parts"),
        pytest.param(1, 1, False, 1, True, id="retain-parts-after-failure"),
    ],
)
def test_deploy_builds_and_passes_the_package_the_installed_updater_supports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    installed_protocol: int | None,
    target_protocol: int | None,
    keep_build: bool,
    exit_code: int,
    split: bool,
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
        assert ("--update-parts-only" in command) is split
        output = Path(command[command.index("--output") + 1])
        assert cwd == output.parent / "source"
        artifacts = output / "artifacts"
        artifacts.mkdir(parents=True)
        for name in produced:
            (artifacts / name).touch()

    archives: list[Path] = []

    def update(
        command: list[str], *, cwd: Path, check: bool, env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        args = [str(install.root / "vBot.exe"), "update", "--package"]
        archive = Path(command[-1])
        assert command[:-1] == args
        assert archive.name == (app_part if split else full_archive)
        assert cwd == Path.home() and not check
        assert "VBOT_UPDATE_HANDOFF" not in env
        assert env["VBOT_TEST_OTHER_ENVIRONMENT_VARIABLE"] == "preserved"
        assert {path.name for path in archive.parent.iterdir()} == produced
        result = 0 if archives else exit_code
        archives.append(archive)
        if result == 0:
            install.version(target).mkdir(parents=True)
            write_json(install.version(target) / "release.json", {})
            install.activate(target)
        return subprocess.CompletedProcess(command, result)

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
    monkeypatch.setattr(deploy_local, "confinement_warning", lambda: None)
    monkeypatch.setattr(deploy_local.subprocess, "run", update)
    monkeypatch.setenv("VBOT_UPDATE_HANDOFF", "inherited-handoff")
    monkeypatch.setenv("VBOT_TEST_OTHER_ENVIRONMENT_VARIABLE", "preserved")

    assert deploy_local.deploy(install.root, keep_build=keep_build) == exit_code
    (first,) = archives
    if exit_code:
        # The independent updater can still need both original parts on a retry.
        assert deploy_local.deploy(install.root, keep_build=False) == 0
        assert archives[1] != first
        assert not archives[1].exists()
    if keep_build or exit_code:
        assert (first.parents[2] / "source").is_dir()
        assert {path.name for path in first.parent.iterdir()} == produced
    else:
        assert not first.parents[2].exists()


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
    write_json(install.version(target) / "release.json", {})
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
    assert not work.exists()

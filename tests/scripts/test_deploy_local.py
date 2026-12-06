from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from cli.application.state import Installation, write_json
from scripts import deploy_local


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
    source = work / "source"
    output = work / "build"
    artifacts = output / "artifacts"
    full_archive = artifacts / "vbot-windows-x86_64-server.zip"
    app_part = artifacts / "vbot-windows-x86_64-server-app.zip"
    runtime_part = artifacts / "vbot-windows-x86_64-server-runtime.zip"
    produced = {app_part, runtime_part} if split else {full_archive}

    def export_head(destination: Path) -> None:
        destination.mkdir(parents=True)
        project = '[project]\nversion = "1.0.0"\n'
        if target_protocol is not None:
            project += f"[tool.vbot.package]\nsplit-package-protocol = {target_protocol}\n"
        (destination / "pyproject.toml").write_text(project, encoding="utf-8")

    def build(command: Sequence[str | Path], *, cwd: Path) -> None:
        assert cwd == source
        assert ("--update-parts-only" in command) is split
        artifacts.mkdir(parents=True)
        for path in produced:
            path.touch()

    update_calls = []

    def update(
        command: list[str], *, cwd: Path, check: bool, env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        args = [str(install.root / "vBot.exe"), "update", "--package"]
        assert command == [*args, str(app_part if split else full_archive)]
        assert cwd == Path.home() and not check
        assert "VBOT_UPDATE_HANDOFF" not in env
        assert env["VBOT_TEST_OTHER_ENVIRONMENT_VARIABLE"] == "preserved"
        assert set(artifacts.iterdir()) == produced
        update_calls.append(command)
        return subprocess.CompletedProcess(command, exit_code)

    monkeypatch.setattr(deploy_local, "WORK_ROOT", work)
    monkeypatch.setattr(deploy_local, "RUNTIME_CACHE", work / "runtime-cache")
    monkeypatch.setattr(deploy_local, "_committed_revision", lambda: "f" * 40)
    monkeypatch.setattr(deploy_local, "_export_head", export_head)
    monkeypatch.setattr(deploy_local, "_git", lambda *_: "2026-12-05T13:00:00+00:00\n")
    monkeypatch.setattr(deploy_local, "_build_webui", lambda _: None)
    monkeypatch.setattr(deploy_local, "_run", build)
    monkeypatch.setattr(deploy_local, "confinement_warning", lambda: None)
    monkeypatch.setattr(deploy_local.subprocess, "run", update)
    monkeypatch.setenv("VBOT_UPDATE_HANDOFF", "inherited-handoff")
    monkeypatch.setenv("VBOT_TEST_OTHER_ENVIRONMENT_VARIABLE", "preserved")

    assert deploy_local.deploy(install.root, keep_build=keep_build) == exit_code
    assert len(update_calls) == 1
    if keep_build or exit_code:
        assert source.is_dir()
        assert set(artifacts.iterdir()) == produced
    else:
        assert not source.exists()
        assert not output.exists()

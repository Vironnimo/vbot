"""Runtime supplies live protected roots to both non-interactive shell callers."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path

import pytest

from core.permissions import PermissionBoundary
from core.runtime.runtime import Runtime
from core.tools.shell import HostShellMissingError, HostShellStart
from core.tools.shell_environment import CommandEnvironment
from core.tools.watch_checks import WatchCheckError
from core.utils.config import Config
from tests.core.extensions.extension_test_support import tool_context
from tests.directory_links import link_directory
from tests.session_store_support import prepare_session_store


@pytest.mark.asyncio
async def test_shell_and_watch_checks_receive_current_protected_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[set[Path]] = []

    def capture(
        command: str,
        workdir: Path,
        environment: CommandEnvironment,
        protected: Iterable[str] = (),
    ) -> HostShellStart:
        received.append({Path(folder) for folder in protected})
        raise HostShellMissingError("test-owned launch boundary")

    monkeypatch.setattr("core.tools.shell.host_shell_start", capture)
    monkeypatch.setattr("core.tools.watch_checks.host_shell_start", capture)
    context = replace(tool_context("bash", tmp_path), agent_id="main")
    data_link = tmp_path / "linked-data"
    data_dir = tmp_path / "data"
    prepare_session_store(data_dir)
    link_directory(data_link, data_dir)
    runtime = Runtime(Config(data_dir=data_link))
    expected = {data_link, data_link.resolve()}
    runtime.start()
    try:
        for index in range(2):
            project = runtime.projects.create(
                f"protected-{index}", "Protected", tmp_path / f"repo-{index}"
            )
            agent = runtime.agents.create(
                f"protected-{index}", workspace=tmp_path / f"workspace-{index}"
            )
            expected.update((Path(project.cwd), Path(agent.workspace)))
            for owner, filename, folder in (
                ("projects", "project.json", "repo"),
                ("agents", "agent.json", "workspace"),
            ):
                config = data_link / owner / f"protected-{index}" / filename
                # Warm the cache with a settled file, then replace it with an
                # equally old, same-sized document at a new filesystem identity.
                os.utime(config, (100, 100))
                if index:
                    previous = config.parent.parent / "protected-0" / filename
                    old = tmp_path / f"{folder}-0"
                    new = tmp_path / f"{folder}-X"
                    replacement = previous.with_suffix(".tmp")
                    replacement.write_bytes(
                        previous.read_bytes().replace(old.name.encode(), new.name.encode())
                    )
                    os.utime(replacement, (100, 100))
                    replacement.replace(previous)
                    expected.remove(old)
                    expected.add(new)

            result = await runtime.tools.dispatch(context, {"command": "echo sentinel"})
            assert result["error"]["code"] == "command_not_started", result
            checks = runtime._watch_checks  # noqa: SLF001 - Runtime wiring under test.
            assert checks is not None
            with pytest.raises(WatchCheckError):
                await checks.run_context_command(
                    "echo sentinel", workdir=tmp_path, boundary=PermissionBoundary.UNRESTRICTED
                )
            assert len(received) == (index + 1) * 2
            for roots in received[-2:]:
                assert expected <= roots, expected - roots
                if index:
                    assert not {tmp_path / "repo-0", tmp_path / "workspace-0"} & roots
            assert not (tmp_path / "workspace-X").exists()
    finally:
        await runtime.aclose()

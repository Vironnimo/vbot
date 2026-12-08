"""Fixtures for CLI command tests."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path

import httpx
import pytest

from cli import main as cli_main
from cli import parser, recovery_report, sign_ins
from cli.server_management import ServerInstance
from core.utils import processes
from tests.cli.cli_test_support import FakeRpc, RunCli, make_instance


@pytest.fixture(autouse=True)
def _outside_foreign_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run every command as if no foreign Windows Job held the test process.

    Test runners often run inside one (a coding agent's shell, a CI runner); the
    real inspection would make server starts and update requests go through WMI
    or the tray. Tests of those paths patch ``processes.foreign_job`` themselves.
    """

    monkeypatch.setattr(processes, "foreign_job", lambda: None)


@pytest.fixture(autouse=True)
def _isolated_sign_ins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the CLI's Device sign-ins in the test's own home, never the user's file.

    On Windows the real file follows ``LOCALAPPDATA``, which the shared home
    isolation leaves alone.
    """

    monkeypatch.setattr(sign_ins, "default_path", lambda: Path.home() / "vbot" / "sign-ins.json")


@pytest.fixture(autouse=True)
def recovery_reports(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, str]]:
    """Record the recovery reports failed starts request, as (data directory, trigger).

    Collecting a real report probes the server and reads its databases. The tests
    of the report itself call the real writer, imported before this replaces it.
    """

    written: list[tuple[Path, str]] = []

    def write(
        instance: ServerInstance, *, trigger: str, now: object = None
    ) -> recovery_report.RecoveryReport:
        written.append((instance.data_dir, trigger))
        path = instance.data_dir / recovery_report.REPORT_DIRECTORY / "report.md"
        return recovery_report.RecoveryReport(path, 0, "", "", "")

    monkeypatch.setattr(recovery_report, "write_recovery_report", write)
    return written


@pytest.fixture
def instance(tmp_path: Path) -> ServerInstance:
    return make_instance(tmp_path)


@pytest.fixture
def rpc(monkeypatch: pytest.MonkeyPatch) -> FakeRpc:
    fake = FakeRpc()
    monkeypatch.setattr(httpx, "post", fake.post)
    return fake


@pytest.fixture
def cli_parser(
    monkeypatch: pytest.MonkeyPatch,
    _cli_parser_template: Callable[[], argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Reuse a parser for comparisons of valid commands within one test."""
    tree = deepcopy(_cli_parser_template())
    monkeypatch.setattr(parser, "build_parser", lambda: tree)
    return tree


@pytest.fixture(scope="session")
def _cli_parser_template() -> Callable[[], argparse.ArgumentParser]:
    build_parser = parser.build_parser
    # Keep one pristine grammar per help color mode. Callers parse with a copy
    # so error diagnostics and mutable defaults stay local to the command.
    templates: dict[bool, argparse.ArgumentParser] = {}

    def template() -> argparse.ArgumentParser:
        colored = sys.stdout is not None and parser.color_enabled(sys.stdout)
        if colored not in templates:
            templates[colored] = build_parser()
        return templates[colored]

    return template


@pytest.fixture
def run_cli(
    instance: ServerInstance,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _cli_parser_template: Callable[[], argparse.ArgumentParser],
) -> RunCli:
    """Run one ``vbot`` command line against ``instance`` and return (exit code, out, err)."""
    monkeypatch.setattr(parser, "build_parser", lambda: deepcopy(_cli_parser_template()))

    def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = cli_main.run(list(argv), resolve=lambda **_target: instance)
        out, err = capsys.readouterr()
        return code, out, err

    return run


@pytest.fixture(autouse=True)
def _textual_message_barrier(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not request.node.path.name.startswith("test_tui"):
        return

    from textual import app, pilot
    from textual._context import active_app

    async def wait_for_messages(_min_sleep: float = 0) -> None:
        # Pilot.pause(0) drains the pending widget messages and updates the
        # layout. Use that barrier instead of polling CPU usage on every key
        # and pause. Fake server work that can block has its own synchronization.
        await pilot.Pilot(active_app.get()).pause(delay=0)

    monkeypatch.setattr(app, "wait_for_idle", wait_for_messages)
    monkeypatch.setattr(pilot, "wait_for_idle", wait_for_messages)

"""A blocked Project Anchor read must leave unrelated Projects available."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from core import config_validation
from core.projects.projects import Project
from core.projects.store import ProjectStore


@pytest.mark.parametrize("catalog", [False, True], ids=["get", "list"])
def test_stalled_anchor_read_leaves_other_projects_available_and_retries_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog: bool
) -> None:
    store = ProjectStore(tmp_path)
    store.create("slow", "Original", tmp_path / "original")
    healthy = store.create("healthy", "Healthy", tmp_path / "other")
    slow_anchor = tmp_path / "projects" / "slow" / "project.json"
    entered = Event()
    release = Event()
    read = config_validation.read_replaced_text

    def delayed_read(path: Path, *, owner_only: bool = False) -> str:
        content = read(path, owner_only=owner_only)
        if path == slow_anchor and not entered.is_set():
            entered.set()
            assert release.wait(5)
        return content

    monkeypatch.setattr(config_validation, "read_replaced_text", delayed_read)

    def observed() -> str:
        if catalog:
            return next(
                project.display_name for project in store.list() if project.project_id == "slow"
            )
        return store.get("slow").display_name

    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(observed)
        try:
            assert entered.wait(5)
            # The reader's bounded wait already detects a lock held across the read.
            assert store.get("healthy") == healthy
            assert store.update("healthy", display_name="Edited").display_name == "Edited"
            with store.archive_files("slow", tmp_path / "archived"):
                pass
            store.create("slow", "Replacement", tmp_path / "replacement")
        finally:
            release.set()
        assert pending.result() == "Replacement"


def test_readers_observe_the_result_of_an_archive_rollback_only_for_its_project(
    tmp_path: Path,
) -> None:
    store = ProjectStore(tmp_path)
    original = store.create("moving", "Moving", tmp_path / "moving")
    healthy = store.create("healthy", "Healthy", tmp_path / "other")
    attempted = Event()

    def read_moving() -> Project:
        attempted.set()
        return store.get("moving")

    with ThreadPoolExecutor(max_workers=2) as workers:
        with (
            pytest.raises(OSError, match="commit failed"),
            store.archive_files("moving", tmp_path / "payload"),
        ):
            pending = workers.submit(read_moving)
            assert attempted.wait(5)
            assert workers.submit(store.get, "healthy").result(timeout=2) == healthy
            assert not pending.done()
            raise OSError("commit failed")
        assert pending.result(timeout=5) == original

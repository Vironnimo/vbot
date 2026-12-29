"""Tests for the project anchor lifecycle (ProjectStore)."""

from __future__ import annotations

import errno
import json
import os
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from core.computers.ssh import SshDirectory
from core.database import write_bootstrap_marker
from core.projects._order import InvalidProjectOrderError, ProjectOrderConflictError
from core.projects.paths import cwd_exists
from core.projects.projects import (
    PROJECT_FORMAT_VERSION,
    InvalidProjectIdError,
    Project,
    ProjectAlreadyExistsError,
    ProjectError,
    ProjectNotFoundError,
    SshProjectAccessError,
)
from core.projects.store import ProjectStore
from core.sessions import ChatSessionManager, SessionAddress
from core.utils import tree_move
from core.utils.ssh_authority import ssh_work_scope
from tests.core.database.database_test_support import frozen_members
from tests.directory_links import link_directory

_SEEDED_FIELDS = (
    "cwd",
    "sources",
    "model_mappings",
    "auto_load",
    "skills_project_disabled",
)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "data"
    directory.mkdir()
    write_bootstrap_marker(directory)
    return directory


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo_dir = tmp_path / "repos" / "vbot"
    repo_dir.mkdir(parents=True)
    return repo_dir


def test_create_writes_the_anchor_with_seeded_defaults(data_dir: Path, repo: Path) -> None:
    store = ProjectStore(data_dir)

    project = store.create("vbot", "vBot", repo)

    anchor = data_dir / "projects" / "vbot"
    assert project.memory_enabled is True
    assert store.memory_workspace("vbot") == anchor
    with pytest.raises(ProjectNotFoundError):
        store.memory_workspace("VBOT")
    payload = json.loads((anchor / "project.json").read_text("utf-8"))
    assert not (anchor / "agents").exists()
    assert payload == {"format_version": PROJECT_FORMAT_VERSION, **project.to_dict()}
    assert store.get("vbot") == project
    assert {field: payload[field] for field in _SEEDED_FIELDS} == {
        "cwd": str(Path(os.path.realpath(repo))),
        "sources": [],
        "model_mappings": {},
        # The main instruction file is found automatically; no file is listed.
        "auto_load": [],
        # Disabled Project Skill list starts empty.
        "skills_project_disabled": [],
    }


def test_create_persists_explicit_fields(data_dir: Path, repo: Path) -> None:
    store = ProjectStore(data_dir)

    project = store.create(
        "vbot",
        "vBot",
        repo,
        default_agent="orchestrator",
        default_model="openai/gpt-5",
        default_temperature=0.4,
        default_thinking_effort="high",
        sources=[
            {"id": "claude.agents", "enabled": True},
            {"id": "claude.skills", "enabled": True},
        ],
        auto_load=["docs/guide.md", "CONTEXT.md"],
        skills_project_disabled=["debugging"],
    )

    assert store.get("vbot") == project
    assert (
        project.default_agent,
        project.default_model,
        project.default_temperature,
        project.default_thinking_effort,
        [item.id for item in project.sources],
    ) == ("orchestrator", "openai/gpt-5", 0.4, "high", ["claude.agents", "claude.skills"])
    assert project.auto_load == ["docs/guide.md", "CONTEXT.md"]
    assert project.skills_project_disabled == ["debugging"]


@pytest.mark.parametrize("concurrent_file", [None, "other.txt", "project.json"])
def test_failed_create_removes_only_an_empty_anchor(
    data_dir: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, concurrent_file: str | None
) -> None:
    store = ProjectStore(data_dir)
    anchor = data_dir / "projects" / "vbot"
    original = store._write_project

    def write(project, **kwargs):
        if concurrent_file:
            (anchor / concurrent_file).write_bytes(b"outside")
        if concurrent_file != "project.json":
            raise OSError("config unavailable")
        original(project, **kwargs)

    monkeypatch.setattr(store, "_write_project", write)
    with pytest.raises(ProjectAlreadyExistsError if concurrent_file == "project.json" else OSError):
        store.create("vbot", "vBot", repo)
    if concurrent_file:
        assert (anchor / concurrent_file).read_bytes() == b"outside"
        assert list(anchor.iterdir()) == [anchor / concurrent_file]
    else:
        assert not anchor.exists()
        monkeypatch.setattr(store, "_write_project", original)
        assert store.create("vbot", "vBot", repo).project_id == "vbot"


@pytest.mark.parametrize("claim_cwd", [False, True])
def test_concurrent_project_mutations_preserve_config_and_unique_cwd(
    data_dir: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, claim_cwd: bool
) -> None:
    store = ProjectStore(data_dir)
    if not claim_cwd:
        store.create("vbot", "Original", repo)
    first_write = Event()
    release_first = Event()
    second_started = Event()
    second_write = Event()
    original = store._write_project

    def write(project, **kwargs):
        if not first_write.is_set():
            first_write.set()
            assert release_first.wait(5)
        else:
            second_write.set()
        original(project, **kwargs)

    def second():
        second_started.set()
        if claim_cwd:
            return store.create("duplicate", "Duplicate", repo)
        return store.set_override("vbot", "coder", "model", "other/model")

    monkeypatch.setattr(store, "_write_project", write)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = (
            executor.submit(store.create, "vbot", "Changed", repo)
            if claim_cwd
            else executor.submit(store.update, "vbot", display_name="Changed")
        )
        try:
            assert first_write.wait(5)
            following = executor.submit(second)
            assert second_started.wait(5)
            second_write.wait(0.2)
        finally:
            release_first.set()
        first.result(timeout=5)
        if claim_cwd:
            with pytest.raises(ProjectAlreadyExistsError):
                following.result(timeout=5)
        else:
            following.result(timeout=5)

    persisted = store.get("vbot")
    assert persisted.display_name == "Changed"
    if claim_cwd:
        assert [project.project_id for project in store.list()] == ["vbot"]
    else:
        assert persisted.overrides == {"coder": {"model": "other/model"}}


@pytest.mark.parametrize("legacy", [False, True])
def test_source_refresh_keeps_other_anchors_readable_and_preserves_concurrent_edits(
    data_dir: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    from core.projects import source_migration, sources

    store = ProjectStore(data_dir)
    (repo / ".claude" / "agents").mkdir(parents=True)
    store.create("slow", "Slow", repo, sources=[])
    other = repo.parent / "other"
    other.mkdir()
    healthy = store.create("healthy", "Healthy", other)
    if legacy:
        anchor = data_dir / "projects" / "slow" / "project.json"
        body = json.loads(anchor.read_text("utf-8"))
        del body["sources"]
        anchor.write_text(json.dumps(body), encoding="utf-8")

    entered = Event()
    release = Event()
    probe = source_migration.is_dir_strict if legacy else sources.detect_sources

    def held(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        return probe(*args, **kwargs)

    if legacy:
        monkeypatch.setattr(source_migration, "is_dir_strict", held)
    else:
        monkeypatch.setattr(sources, "detect_sources", held)
    with ThreadPoolExecutor(max_workers=2) as workers:
        refreshing = workers.submit(store.refresh_sources, "slow")
        try:
            assert entered.wait(5)
            assert workers.submit(store.get, "healthy").result(timeout=5) == healthy
            changed = workers.submit(
                store.update,
                "slow",
                display_name="Updated",
                sources=[{"id": "claude.agents", "enabled": False}],
            ).result(timeout=5)
        finally:
            release.set()
        assert refreshing.result(timeout=5) == changed
    assert store.get("slow") == changed


@pytest.mark.parametrize("operation", ["list", "edit", "reorder", "register"])
def test_legacy_catalog_reads_leave_unrelated_project_changes_available(
    data_dir: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from core.projects import source_migration

    store = ProjectStore(data_dir)
    store.create("legacy", "Old", repo)
    healthy = store.create("healthy", "Healthy", repo.parent / "healthy")
    anchor = data_dir / "projects" / "legacy" / "project.json"
    body = json.loads(anchor.read_text("utf-8"))
    del body["sources"]
    anchor.write_text(json.dumps(body), encoding="utf-8")
    entered = Event()
    release = Event()
    is_dir = source_migration.is_dir_strict

    def inspect(path):
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        return is_dir(path)

    monkeypatch.setattr(source_migration, "is_dir_strict", inspect)

    def act() -> None:
        if operation == "list":
            store.list()
        elif operation == "edit":
            store.update("legacy", display_name="Renamed")
        elif operation == "reorder":
            store.reorder(["legacy", "healthy"], expected_revision=0)
        else:
            store.create("new", "New", repo.parent / "new")

    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = workers.submit(act)
        try:
            assert entered.wait(5)
            assert workers.submit(store.get, "healthy").result(timeout=5) == healthy
            changed = workers.submit(store.update, "healthy", display_name="Edited")
            assert changed.result(timeout=5).display_name == "Edited"
        finally:
            release.set()
        pending.result(timeout=5)
    assert store.get("healthy").display_name == "Edited"


def test_memory_lease_checks_the_current_working_directory_grant(
    data_dir: Path, repo: Path
) -> None:
    store = ProjectStore(data_dir)
    directory = SshDirectory("selected", "/repo")
    store.create("work", "Work", directory.path, ssh_directory=directory, sources=[])
    with ssh_work_scope(directory), store.memory_guard("work") as (home, enabled):
        assert enabled and home == data_dir / "projects" / "work"
    with ssh_work_scope(False), pytest.raises(SshProjectAccessError), store.memory_guard("work"):
        pytest.fail("SSH Project must be unavailable")

    store.update("work", cwd=repo)
    with (
        ssh_work_scope(directory),
        pytest.raises(SshProjectAccessError),
        store.memory_guard("work"),
    ):
        pytest.fail("The selected SSH directory no longer owns this Project")


@pytest.mark.parametrize("change", ["disable", "archive"])
def test_project_memory_keeps_its_grant_and_anchor_while_other_projects_progress(
    data_dir: Path, repo: Path, change: str
) -> None:
    store = ProjectStore(data_dir)
    store.create("active", "Active", repo)
    store.create("other", "Other", repo.parent / "other")
    attempted = Event()
    payload = data_dir / "archived"

    def change_owner() -> None:
        attempted.set()
        if change == "disable":
            store.update("active", memory_enabled=False)
        else:
            with store.archive_files("active", payload):
                pass

    def use_other() -> None:
        with store.memory_guard("other") as (home, enabled):
            assert enabled
            (home / "MEMORY.md").write_text("Other Project", encoding="utf-8")
        assert store.update("other", display_name="Edited").display_name == "Edited"

    with ThreadPoolExecutor(max_workers=2) as workers:
        with store.memory_guard("active") as (home, enabled):
            assert enabled
            changing = workers.submit(change_owner)
            assert attempted.wait(5)
            workers.submit(use_other).result(timeout=5)
            (home / "MEMORY.md").write_text("Before change", encoding="utf-8")
            assert not changing.done()
        changing.result(timeout=5)

    if change == "disable":
        with store.memory_guard("active") as (home, enabled):
            assert not enabled
            assert (home / "MEMORY.md").read_text("utf-8") == "Before change"
    else:
        with pytest.raises(ProjectNotFoundError), store.memory_guard("active"):
            pytest.fail("Archived Anchor must be unavailable")
        assert (payload / "MEMORY.md").read_text("utf-8") == "Before change"


def test_a_change_waiting_for_a_data_snapshot_never_holds_up_project_reads(
    data_dir: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ProjectStore(data_dir)
    store.create("vbot", "Original", repo)

    with ThreadPoolExecutor(max_workers=2) as executor:
        with frozen_members(data_dir, monkeypatch) as gate:
            updating = executor.submit(store.update, "vbot", display_name="Changed")
            assert gate.waiting.acquire(timeout=10)
            # The change waits without the store lock that Event Loop readers take.
            assert executor.submit(store.get, "vbot").result(timeout=10).display_name == "Original"
            assert not updating.done()
        assert updating.result(timeout=10).display_name == "Changed"

    assert gate.capture is not None
    assert (gate.capture.attempts, gate.capture.waited_changes) == (1, 1)


def _payload(data_dir: Path) -> Path:
    return data_dir / "archive" / "entries" / "arc_test" / "project"


@pytest.mark.parametrize("older", [False, True], ids=["current", "older"])
def test_archive_files_moves_only_the_anchor_and_restore_files_brings_it_back(
    data_dir: Path, repo: Path, older: bool
) -> None:
    marker = repo / "keep.txt"
    marker.write_text("repo content", encoding="utf-8")
    store = ProjectStore(data_dir)
    store.create("vbot", "vBot", repo)
    payload = _payload(data_dir)

    with store.archive_files("vbot", payload) as archived:
        assert archived is not None and archived.display_name == "vBot"
    document = json.loads((payload / "project.json").read_text(encoding="utf-8"))
    document["future_field"] = {"kept": True}
    if older:
        document.update(format_version=2, allowed_tools=["read"])
    config = payload / "project.json"
    ambiguous = '{"format_version":99,' + json.dumps(document)[1:]
    config.write_text(ambiguous, encoding="utf-8")
    assert store.inspect_archived(payload).problem == "payload_invalid"
    with pytest.raises(ProjectError), store.restore_files(payload, "vbot-old"):
        pytest.fail("an ambiguous version must block restore")
    assert config.read_text(encoding="utf-8") == ambiguous
    config.write_text(json.dumps(document), encoding="utf-8")

    assert not (data_dir / "projects" / "vbot").exists()
    # Archiving never touches the repository.
    assert marker.read_text(encoding="utf-8") == "repo content"
    inspected = store.inspect_archived(payload)
    assert inspected.problem is None and inspected.project is not None
    archived_bytes = (payload / "project.json").read_bytes()
    with (
        pytest.raises(RuntimeError, match="database unavailable"),
        store.restore_files(payload, "vbot-old"),
    ):
        raise RuntimeError("database unavailable")
    # A failed restore leaves the payload exactly as archived.
    assert (payload / "project.json").read_bytes() == archived_bytes
    assert not store.exists("vbot-old")
    with store.restore_files(payload, "vbot-old") as restored:
        assert restored.project_id == "vbot-old"
    assert not payload.exists()
    assert store.get("vbot-old").display_name == "vBot"
    stored = json.loads((data_dir / "projects" / "vbot-old" / "project.json").read_text("utf-8"))
    assert (stored["project_id"], stored["future_field"]) == ("vbot-old", {"kept": True})
    assert "allowed_tools" not in stored


def test_restore_files_refuses_a_taken_id_or_a_claimed_repo_without_changes(
    data_dir: Path, repo: Path, tmp_path: Path
) -> None:
    store = ProjectStore(data_dir)
    store.create("vbot", "vBot", repo)
    other_repo = tmp_path / "repos" / "other"
    other_repo.mkdir(parents=True)
    store.create("other", "Other", other_repo)
    payload = _payload(data_dir)
    with store.archive_files("vbot", payload):
        pass
    before = (payload / "project.json").read_bytes()

    with pytest.raises(ProjectAlreadyExistsError), store.restore_files(payload, "other"):
        pytest.fail("a taken id is refused before anything moves")
    with pytest.raises(InvalidProjectIdError), store.restore_files(payload, "nul"):
        pytest.fail("a new id Windows reserves is refused before anything moves")
    # Another Project claimed the repo meanwhile.
    store.create("again", "Again", repo)
    with (
        pytest.raises(ProjectError, match="already points at this folder: again"),
        store.restore_files(payload, "vbot"),
    ):
        pytest.fail("a claimed repo is refused before anything moves")

    assert (payload / "project.json").read_bytes() == before
    assert store.restore_target_problem("other") == "project_id_taken"
    assert store.restore_target_problem("Not A Slug") == "invalid_target_id"
    assert store.restore_target_problem("vbot") is None


@pytest.mark.parametrize("move_back", ["succeeds", "refused"])
def test_archive_files_moves_the_anchor_back_when_the_commit_fails(
    data_dir: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, move_back: str
) -> None:
    store = ProjectStore(data_dir)
    try:
        store.create("vbot", "vBot", repo)
        anchor = data_dir / "projects" / "vbot"
        payload = _payload(data_dir)
        real_replace = os.replace

        def replace(source, destination):
            if move_back == "refused" and Path(destination) == anchor:
                raise OSError("rollback unavailable")
            real_replace(source, destination)

        monkeypatch.setattr(tree_move, "_replace", replace)
        expected = (
            (RuntimeError, "database unavailable")
            if move_back == "succeeds"
            else (ProjectError, f"Project files retained at {re.escape(str(payload))}")
        )
        with pytest.raises(expected[0], match=expected[1]), store.archive_files("vbot", payload):
            raise RuntimeError("database unavailable")

        if move_back == "succeeds":
            assert store.get("vbot").display_name == "vBot"
            assert not payload.exists()
        else:  # the Project files stay whole in the payload, never deleted
            assert (payload / "project.json").is_file()
            assert not anchor.exists()
    finally:
        store.close()


@pytest.mark.parametrize(
    "blocker",
    [
        "refused-rename",
        pytest.param(
            "open-file",
            marks=pytest.mark.skipif(
                os.name != "nt", reason="only Windows refuses to rename a tree with open files"
            ),
        ),
    ],
)
def test_archive_files_keeps_the_anchor_when_the_move_cannot_complete(
    data_dir: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, blocker: str
) -> None:
    store = ProjectStore(data_dir)
    try:
        store.create("vbot", "vBot", repo)
        anchor = data_dir / "projects" / "vbot"
        real_replace = os.replace

        def replace(source, destination):
            if Path(source) == anchor:
                raise PermissionError(errno.EACCES, "held open by another program")
            real_replace(source, destination)

        if blocker == "refused-rename":
            monkeypatch.setattr(tree_move, "_replace", replace)
            held = None
        else:
            held = (anchor / "held.txt").open("w", encoding="utf-8")
        try:
            with (
                pytest.raises(ProjectError, match="Project archival failed"),
                store.archive_files("vbot", _payload(data_dir)),
            ):
                pytest.fail("the body runs only after a complete move")
        finally:
            if held is not None:
                held.close()

        # A move that fails means nothing moved: no partial copy replaces or removes a tree.
        assert store.get("vbot").display_name == "vBot"
        assert not _payload(data_dir).exists()
    finally:
        store.close()


def test_update_rebuilds_changed_fields_and_keeps_the_rest(
    data_dir: Path, repo: Path, tmp_path: Path
) -> None:
    store = ProjectStore(data_dir)
    store.create("vbot", "vBot", repo, default_temperature=0.5, default_thinking_effort="high")
    before = store.set_override("vbot", "builder", "model", "openai/gpt-5")
    moved = tmp_path / "repos" / "moved"
    moved.mkdir(parents=True)

    updated = store.update(
        "vbot",
        display_name="vBot Renamed",
        cwd=str(moved),
        sources=[
            {"id": "claude.agents", "enabled": True},
            {"id": "claude.skills", "enabled": True},
        ],
        skills_project_disabled=["debugging"],
        default_temperature=0.1,
        auto_load=[],
    )

    assert store.get("vbot") == updated
    # project_id, created_at, the untouched thinking effort, and overrides survive.
    assert updated.to_dict() == {
        **before.to_dict(),
        "display_name": "vBot Renamed",
        "cwd": str(Path(os.path.realpath(moved))),
        "sources": [
            {"id": "claude.agents", "enabled": True},
            {"id": "claude.skills", "enabled": True},
        ],
        "model_mappings": {},
        "skills_project_disabled": ["debugging"],
        "default_temperature": 0.1,
        # Seeding is creation-only: a removed AGENTS.md is not re-seeded.
        "auto_load": [],
        "updated_at": updated.updated_at,
    }


@pytest.mark.parametrize(
    ("changes", "field", "cleared"),
    [
        pytest.param({"display_name": None}, "display_name", "vbot", id="display-name-null"),
        pytest.param({"display_name": "   "}, "display_name", "vbot", id="display-name-blank"),
        pytest.param(
            {"default_thinking_effort": None}, "default_thinking_effort", None, id="thinking"
        ),
    ],
)
def test_update_clears_a_field_with_its_empty_value(
    data_dir: Path, repo: Path, changes: dict[str, object], field: str, cleared: object
) -> None:
    store = ProjectStore(data_dir)
    store.create("vbot", "vBot", repo, default_thinking_effort="high")

    updated = store.update("vbot", **changes)

    assert getattr(updated, field) == cleared
    assert getattr(store.get("vbot"), field) == cleared


@pytest.mark.parametrize(
    ("mutate", "error", "message"),
    [
        pytest.param(
            lambda store, repos: store.create("vbot", "Again", repos / "fresh"),
            ProjectAlreadyExistsError,
            "Project already exists: vbot",
            id="duplicate-id",
        ),
        pytest.param(
            lambda store, repos: store.create("vbot-2", "Copy", repos / "vbot"),
            ProjectAlreadyExistsError,
            "A project already points at this folder: vbot",
            id="duplicate-cwd",
        ),
        pytest.param(
            lambda store, repos: store.create("vbot-2", "Copy", f"{repos / 'vbot'}{os.sep}"),
            ProjectAlreadyExistsError,
            "A project already points at this folder: vbot",
            id="duplicate-cwd-trailing-separator",
        ),
        # Windows reserves the name for a device; it is refused on every platform.
        pytest.param(
            lambda store, repos: store.create("aux", "Aux", repos / "fresh"),
            InvalidProjectIdError,
            "The Project id 'aux' is reserved on Windows",
            id="windows-reserved-id",
        ),
        pytest.param(
            lambda store, repos: store.create(
                "fresh", "Fresh", repos / "fresh", skills_project_disabled=[""]
            ),
            ProjectError,
            "skills_project_disabled",
            id="create-invalid-skill-list",
        ),
        pytest.param(
            lambda store, repos: store.update("other", cwd=str(repos / "vbot")),
            ProjectAlreadyExistsError,
            "A project already points at this folder: vbot",
            id="update-cwd-collision",
        ),
        pytest.param(
            lambda store, repos: store.update("vbot", sources="cursor"),
            ProjectError,
            "sources must be an ordered list.",
            id="update-sources",
        ),
        # Overrides have their own set/clear seam.
        pytest.param(
            lambda store, repos: store.update(
                "vbot", overrides={"builder": {"model": "openai/gpt-5"}}
            ),
            ProjectError,
            "Unknown project fields: overrides",
            id="update-overrides",
        ),
        pytest.param(
            lambda store, repos: store.update("vbot", team=["builder"]),
            ProjectError,
            "Unknown project fields: team",
            id="update-unknown-field",
        ),
        pytest.param(
            lambda store, repos: store.set_override("vbot", "builder", "model", "  "),
            ProjectError,
            "overrides['builder'].model must be a non-empty model string",
            id="empty-override-model",
        ),
        pytest.param(
            lambda store, repos: store.set_override("missing", "builder", "model", "a/b"),
            ProjectNotFoundError,
            "Project not found: missing",
            id="override-unknown-project",
        ),
        pytest.param(
            lambda store, repos: store.get("missing"),
            ProjectNotFoundError,
            "Project not found: missing",
            id="get-unknown-project",
        ),
        pytest.param(
            lambda store, repos: store.archive_files("missing", repos / "payload").__enter__(),
            ProjectNotFoundError,
            "Project not found: missing",
            id="archive-unknown-project",
        ),
        # A Project id is a storage path segment; traversal is refused.
        pytest.param(
            lambda store, repos: store.get("../somewhere"),
            InvalidProjectIdError,
            "Invalid project id: '../somewhere'",
            id="path-traversal",
        ),
    ],
)
def test_invalid_requests_are_rejected_without_changes(
    data_dir: Path,
    tmp_path: Path,
    mutate: Callable[[ProjectStore, Path], object],
    error: type[ProjectError],
    message: str,
) -> None:
    repos = tmp_path / "repos"
    store = ProjectStore(data_dir)
    for project_id in ("vbot", "other"):
        (repos / project_id).mkdir(parents=True)
        store.create(project_id, project_id.title(), repos / project_id)
    before = store.list()

    with pytest.raises(error, match=re.escape(message)) as exc_info:
        mutate(store, repos)

    assert exc_info.type is error
    assert store.list() == before


def test_load_defaults_optional_skill_list(data_dir: Path, repo: Path) -> None:
    store = ProjectStore(data_dir)
    store.create("vbot", "vBot", repo)
    config_path = data_dir / "projects" / "vbot" / "project.json"
    payload = json.loads(config_path.read_text("utf-8"))
    del payload["skills_project_disabled"]
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    reloaded = store.get("vbot")

    assert reloaded.skills_project_disabled == []


def test_project_update_keeps_unknown_fields_on_disk(data_dir: Path, repo: Path) -> None:
    store = ProjectStore(data_dir)
    store.create("vbot", "vBot", repo)
    config_path = data_dir / "projects" / "vbot" / "project.json"
    payload = json.loads(config_path.read_text("utf-8"))
    payload["cwd"] = "/work"
    payload["ssh_directory"] = {"host": "test", "path": "/work", "future": 4}
    payload["future_field"] = [1, 2]
    payload["overrides"] = {
        "builder": {"model": "openai/gpt-5", "future_override": True},
        "future_only": {"future": 1},
        "reviewer": {"compaction_policy": None},
        "planner": {
            "compaction_policy": {
                "enabled": False,
                "strategy": {"type": "continuation", "tail_tokens": 20, "future": True},
            }
        },
    }
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = store.get("vbot")
    store.set_override("vbot", "builder", "temperature", 0.5)

    # An override with no known field overrides nothing but stays an entry.
    policy = {
        "enabled": False,
        "trigger": {"type": "context_ratio", "threshold": 0.8},
        "strategy": {"type": "continuation"},
    }
    assert loaded.overrides == {
        "builder": {"model": "openai/gpt-5"},
        "future_only": {},
        "reviewer": {},
        "planner": {"compaction_policy": policy},
    }
    rewritten = json.loads(config_path.read_text("utf-8"))
    assert rewritten["format_version"] == PROJECT_FORMAT_VERSION
    assert rewritten["future_field"] == [1, 2]
    assert rewritten["ssh_directory"]["future"] == 4
    assert rewritten["overrides"] == {
        "builder": {
            "model": "openai/gpt-5",
            "temperature": 0.5,
            "future_override": True,
        },
        "future_only": {"future": 1},
        "planner": {
            "compaction_policy": {**policy, "strategy": {"type": "continuation", "future": True}},
        },
    }
    with pytest.raises(ProjectError):
        store.set_override("vbot", "builder", "compaction_policy", {"enabled": False})


def test_clearing_the_last_known_override_field_keeps_unknown_fields(
    data_dir: Path, repo: Path
) -> None:
    store = ProjectStore(data_dir)
    store.create("vbot", "vBot", repo)
    store.set_override("vbot", "plain", "model", "openai/gpt-5")
    config_path = data_dir / "projects" / "vbot" / "project.json"
    payload = json.loads(config_path.read_text("utf-8"))
    payload["overrides"]["builder"] = {"model": "openai/gpt-5", "future_override": True}
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    store.clear_override("vbot", "builder", "model")
    store.clear_override("vbot", "plain", "model")

    rewritten = json.loads(config_path.read_text("utf-8"))
    # The entry with an unknown field survives; the one left with no field is removed.
    assert rewritten["overrides"] == {"builder": {"future_override": True}}
    assert store.get("vbot").overrides == {"builder": {}}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        pytest.param(
            {"format_version": PROJECT_FORMAT_VERSION + 1},
            "written by a newer vBot",
            id="newer-format",
        ),
        # A rule part this vBot does not know may restrict: the Team member never
        # runs on the rest without it, and no write drops it.
        pytest.param(
            {"overrides": {"builder": {"permission_rules": {"read": "work_area", "mcp": "on"}}}},
            'permission_rules has no part "mcp"',
            id="unknown-permission-rule-part",
        ),
    ],
)
def test_project_written_by_a_newer_vbot_is_never_overwritten(
    data_dir: Path, repo: Path, changes: dict[str, object], message: str
) -> None:
    store = ProjectStore(data_dir)
    store.create("vbot", "vBot", repo)
    config_path = data_dir / "projects" / "vbot" / "project.json"
    payload = json.loads(config_path.read_text("utf-8"))
    payload.update(changes)
    original = json.dumps(payload)
    config_path.write_text(original, encoding="utf-8")

    with pytest.raises(ProjectError, match=message):
        store.get("vbot")
    with pytest.raises(ProjectError, match=message):
        store.set_override("vbot", "builder", "model", "openai/gpt-5")

    assert config_path.read_text(encoding="utf-8") == original


def test_override_mutations_rewrite_exactly_one_field(data_dir: Path, repo: Path) -> None:
    store = ProjectStore(data_dir)
    store.create("vbot", "vBot", repo)
    config_path = data_dir / "projects" / "vbot" / "project.json"
    builder_model = {"model": "openai/gpt-5"}
    planner = {"planner": {"model": "anthropic/claude-sonnet-4"}}
    steps: list[tuple[Callable[[], Project], dict[str, object]]] = [
        (
            lambda: store.set_override("vbot", "builder", "model", "openai/gpt-5"),
            {"builder": builder_model},
        ),
        # A second field merges into the Agent's entry.
        (
            lambda: store.set_override("vbot", "builder", "temperature", 0.4),
            {"builder": {**builder_model, "temperature": 0.4}},
        ),
        (
            lambda: store.set_override("vbot", "planner", "model", "anthropic/claude-sonnet-4"),
            {"builder": {**builder_model, "temperature": 0.4}, **planner},
        ),
        # Replacing a field leaves the other Agent's override intact.
        (
            lambda: store.set_override("vbot", "builder", "model", "openai/gpt-mini"),
            {"builder": {"model": "openai/gpt-mini", "temperature": 0.4}, **planner},
        ),
        # 0.0 (sampling floor) and "none" (reasoning off) are real values.
        (
            lambda: store.set_override("vbot", "planner", "temperature", 0.0),
            {
                "builder": {"model": "openai/gpt-mini", "temperature": 0.4},
                "planner": {"model": "anthropic/claude-sonnet-4", "temperature": 0.0},
            },
        ),
        (
            lambda: store.set_override("vbot", "builder", "thinking_effort", "none"),
            {
                "builder": {
                    "model": "openai/gpt-mini",
                    "temperature": 0.4,
                    "thinking_effort": "none",
                },
                "planner": {"model": "anthropic/claude-sonnet-4", "temperature": 0.0},
            },
        ),
        # Clearing removes only the target field.
        (
            lambda: store.clear_override("vbot", "planner", "temperature"),
            {
                "builder": {
                    "model": "openai/gpt-mini",
                    "temperature": 0.4,
                    "thinking_effort": "none",
                },
                **planner,
            },
        ),
        # Clearing the last field removes the Agent's entry.
        (
            lambda: store.clear_override("vbot", "planner", "model"),
            {
                "builder": {
                    "model": "openai/gpt-mini",
                    "temperature": 0.4,
                    "thinking_effort": "none",
                }
            },
        ),
        # Clearing an absent field is a no-op.
        (
            lambda: store.clear_override("vbot", "planner", "model"),
            {
                "builder": {
                    "model": "openai/gpt-mini",
                    "temperature": 0.4,
                    "thinking_effort": "none",
                }
            },
        ),
    ]

    for mutate, overrides in steps:
        project = mutate()

        assert project.overrides == overrides
        assert store.get("vbot") == project
        assert json.loads(config_path.read_text("utf-8"))["overrides"] == overrides


def test_create_allows_missing_cwd_folder(data_dir: Path, tmp_path: Path) -> None:
    # A bare/not-yet-existing repo is detected at open time, not rejected here.
    store = ProjectStore(data_dir)
    missing = tmp_path / "repos" / "not-cloned-yet"

    project = store.create("future", "Future", missing)

    assert store.exists("future")
    assert cwd_exists(project.cwd) is False

    # A temporary link appearing at that path must not retarget the Anchor
    # permanently when editing the label or a Team member's configuration.
    target = tmp_path / "checkout"
    target.mkdir()
    missing.parent.mkdir()
    link_directory(missing, target)
    assert store.update("future", display_name="Work").cwd == project.cwd
    assert store.set_override("future", "builder", "temperature", 0.5).cwd == project.cwd
    assert store.get("future").cwd == project.cwd
    assert store.update("future", cwd=missing).cwd == str(target.resolve())


def test_get_defaults_optional_metadata_in_minimal_config(data_dir: Path, repo: Path) -> None:
    config_path = data_dir / "projects" / "vbot" / "project.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "format_version": PROJECT_FORMAT_VERSION,
                "project_id": "vbot",
                "cwd": str(repo),
            }
        ),
        encoding="utf-8",
    )
    store = ProjectStore(data_dir)

    loaded = store.get("vbot")

    assert loaded.display_name == "vbot"
    assert loaded.created_at
    assert loaded.updated_at
    assert store.exists("vbot") is True


@pytest.mark.parametrize(
    ("stored", "message"),
    [
        pytest.param(
            {"format_version": PROJECT_FORMAT_VERSION, "project_id": "vbot"},
            "error $.cwd: is required",
            id="missing-required-fields",
        ),
        pytest.param(
            {
                "format_version": PROJECT_FORMAT_VERSION,
                "project_id": "other",
                "cwd": "/srv/other",
            },
            "expected vbot, got other",
            id="id-disagrees-with-anchor",
        ),
    ],
)
def test_invalid_stored_config_is_not_a_usable_project(
    data_dir: Path, stored: dict[str, object], message: str
) -> None:
    config_path = data_dir / "projects" / "vbot" / "project.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(json.dumps(stored), encoding="utf-8")
    store = ProjectStore(data_dir)

    with pytest.raises(ProjectError, match=re.escape(message)) as exc_info:
        store.get("vbot")

    # The Anchor exists, so this is a broken Project, not a missing one.
    assert exc_info.type is ProjectError
    assert store.exists("vbot") is False


def test_case_variant_of_a_stored_project_id_is_not_found(data_dir: Path, repo: Path) -> None:
    # Ids are exact. A case-insensitive filesystem (Windows) opens the stored ``vbot``
    # Anchor for ``VBOT``; that different id must still name no Project on every
    # platform, and archiving it must never move the real Project.
    store = ProjectStore(data_dir)
    store.create("vbot", "vBot", repo)

    with pytest.raises(ProjectNotFoundError):
        store.get("VBOT")
    with pytest.raises(ProjectNotFoundError):
        store.update("VBOT", display_name="Renamed")
    with pytest.raises(ProjectNotFoundError):
        store.archive_files("VBOT", _payload(data_dir)).__enter__()

    assert store.exists("VBOT") is False
    assert store.session_owning_agents("VBOT") == []
    assert store.get("vbot").display_name == "vBot"
    assert [project.project_id for project in store.list()] == ["vbot"]


def _create_projects(store: ProjectStore, tmp_path: Path, *names: str) -> None:
    for name in names:
        repo_dir = tmp_path / "repos" / name
        repo_dir.mkdir(parents=True)
        store.create(name, name.title(), repo_dir)


def _ids(store: ProjectStore) -> list[str]:
    return [project.project_id for project in store.list()]


def test_list_returns_valid_projects_sorted_by_id(data_dir: Path, tmp_path: Path) -> None:
    store = ProjectStore(data_dir)
    _create_projects(store, tmp_path, "zeta", "alpha", "mid")
    bad_dir = data_dir / "projects" / "broken"
    bad_dir.mkdir(parents=True)
    (bad_dir / "project.json").write_text("{ not json", encoding="utf-8")
    older = data_dir / "projects" / "older"
    older.mkdir()
    (older / "project.json").write_text(
        json.dumps(
            {
                "format_version": PROJECT_FORMAT_VERSION,
                "project_id": "older",
                "cwd": str(tmp_path),
                "source_format": ["claude"],
            }
        ),
        encoding="utf-8",
    )

    assert _ids(store) == ["alpha", "mid", "zeta"]
    assert store.list_with_order().order_revision == 0
    repeated = store.reorder(["alpha", "mid", "zeta"], expected_revision=99)
    assert (repeated.order_revision, repeated.order_changed) == (0, False)
    assert not (data_dir / "projects" / "order.json").exists()


def test_reorder_keeps_the_users_order_for_every_later_listing(
    data_dir: Path, tmp_path: Path
) -> None:
    store = ProjectStore(data_dir)
    _create_projects(store, tmp_path, "alpha", "mid", "zeta")

    result = store.reorder(["zeta", "alpha", "mid"], expected_revision=0)
    order_path = data_dir / "projects" / "order.json"
    original = order_path.read_bytes()
    _create_projects(store, tmp_path, "beta", "new")
    with store.archive_files("alpha", _payload(data_dir)):
        pass

    assert (result.order_revision, result.order_changed) == (1, True)
    # New Projects follow in id order; an archived one leaves its place.
    assert _ids(store) == ["zeta", "mid", "beta", "new"]
    assert store.list_with_order().order_revision == 1
    assert order_path.read_bytes() == original
    # The next order stores exactly the current Projects.
    store.reorder(["new", "zeta", "mid", "beta"], expected_revision=1)
    stored = json.loads((data_dir / "projects" / "order.json").read_text(encoding="utf-8"))
    assert stored["project_ids"] == ["new", "zeta", "mid", "beta"]


def test_an_unreadable_project_entry_cannot_release_its_repository(
    data_dir: Path, tmp_path: Path
) -> None:
    store = ProjectStore(data_dir)
    _create_projects(store, tmp_path, "alpha", "beta")
    config = data_dir / "projects" / "alpha" / "project.json"
    config.unlink()
    config.mkdir()

    partial = store.list_with_order(allow_partial=True)
    assert partial.incomplete and [p.project_id for p in partial.projects] == ["beta"]
    with pytest.raises(OSError):
        store.get("alpha")
    with pytest.raises(OSError):
        store.create("duplicate", "Duplicate", tmp_path / "repos" / "alpha")
    assert not (data_dir / "projects" / "duplicate").exists()


@pytest.mark.parametrize(
    ("project_ids", "expected_revision"),
    [
        pytest.param(["mid", "alpha"], 1, id="stale-revision"),
        pytest.param(["alpha", "mid", "gone"], 2, id="changed-list"),
    ],
)
def test_reorder_refuses_a_stale_view_and_keeps_the_stored_order(
    data_dir: Path, tmp_path: Path, project_ids: list[str], expected_revision: int
) -> None:
    store = ProjectStore(data_dir)
    _create_projects(store, tmp_path, "alpha", "mid")
    store.reorder(["mid", "alpha"], expected_revision=0)
    store.reorder(["alpha", "mid"], expected_revision=1)

    with pytest.raises(ProjectOrderConflictError) as refused:
        store.reorder(project_ids, expected_revision=expected_revision)

    assert refused.value.current_revision == 2
    assert _ids(store) == ["alpha", "mid"]
    # Repeating the current order needs no current revision.
    assert store.reorder(["alpha", "mid"], expected_revision=0).order_changed is False


@pytest.mark.parametrize(
    ("ids", "revision"),
    [
        (["alpha"], True),
        (["alpha"], -1),
        (["alpha"], "0"),
        ("alpha", 0),
        ([1], 0),
        (["alpha", "alpha"], 0),
    ],
    ids=[
        "boolean-revision",
        "negative-revision",
        "text-revision",
        "scalar",
        "nonstring",
        "duplicate",
    ],
)
def test_reorder_rejects_malformed_requests_before_writing_an_order(
    data_dir: Path, tmp_path: Path, ids: object, revision: object
) -> None:
    store = ProjectStore(data_dir)
    _create_projects(store, tmp_path, "alpha")

    with pytest.raises(InvalidProjectOrderError):
        store.reorder(ids, expected_revision=revision)  # type: ignore[arg-type]

    assert not (data_dir / "projects" / "order.json").exists()


@pytest.mark.parametrize(
    "original",
    [
        "{ not json",
        '{"format_version": 1, "revision": true, "project_ids": ["alpha", "mid"]}',
        '{"format_version": 1, "project_ids": ["alpha", "mid"]}',
        '{"format_version": 1, "revision": 9, "project_ids": ["alpha", "alpha"]}',
        '{"format_version": 1, "revision": 9, "project_ids": ["../alpha"]}',
        '{"format_version": 1, "revision": 9, "project_ids": [1]}',
        '{"format_version": 1, "revision": 9, "project_ids": "alpha"}',
    ],
    ids=[
        "invalid-json",
        "boolean-revision",
        "missing-revision",
        "duplicate",
        "unsafe-id",
        "nonstring",
        "scalar",
    ],
)
def test_an_invalid_order_document_falls_back_to_id_order(
    data_dir: Path, tmp_path: Path, original: str
) -> None:
    store = ProjectStore(data_dir)
    _create_projects(store, tmp_path, "alpha", "mid")
    order_path = data_dir / "projects" / "order.json"
    order_path.write_text(original, encoding="utf-8")

    assert _ids(store) == ["alpha", "mid"]
    with pytest.raises(ProjectError):
        store.reorder(["mid", "alpha"], expected_revision=0)
    assert order_path.read_text(encoding="utf-8") == original


def test_reorder_never_writes_over_a_temporarily_unreadable_revision(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ProjectStore(data_dir)
    _create_projects(store, tmp_path, "alpha", "mid")
    store.reorder(["mid", "alpha"], expected_revision=0)
    store.reorder(["alpha", "mid"], expected_revision=1)
    order_path = data_dir / "projects" / "order.json"
    original = order_path.read_bytes()
    read = Path.read_text
    failures = 2

    def intermittent(path, *args, **kwargs):
        nonlocal failures
        if path == order_path and failures:
            failures -= 1
            raise OSError("temporarily offline")
        return read(path, *args, **kwargs)

    with monkeypatch.context() as unavailable:
        unavailable.setattr(Path, "read_text", intermittent)
        with pytest.raises(ProjectError):
            store.reorder(["mid", "alpha"], expected_revision=0)
    assert order_path.read_bytes() == original
    assert store.reorder(["mid", "alpha"], expected_revision=2).order_revision == 3


@pytest.mark.parametrize(
    ("relative_path", "found"),
    [
        pytest.param("repos/vbot", "vbot", id="registered"),
        # ``.``/``..`` segments resolve to the same cwd identity key.
        pytest.param("repos/vbot/sub/..", "vbot", id="non-normalized"),
        pytest.param("somewhere/else", None, id="unregistered"),
        # An empty path (a config Agent's empty workspace) is a clean no-match.
        pytest.param(None, None, id="empty"),
    ],
)
def test_find_by_cwd_matches_the_cwd_identity(
    data_dir: Path, repo: Path, tmp_path: Path, relative_path: str | None, found: str | None
) -> None:
    store = ProjectStore(data_dir)
    store.create("vbot", "vBot", repo)

    project = store.find_by_cwd("" if relative_path is None else tmp_path / relative_path)

    assert (project.project_id if project else None) == found


def test_archive_files_rejects_a_path_traversal_id_and_leaves_the_sibling_untouched(
    data_dir: Path, repo: Path
) -> None:
    # A traversal id must be refused before any move, so the data-dir sibling
    # that the resolved path (projects/../secret) would target survives untouched.
    store = ProjectStore(data_dir)
    store.create("vbot", "vBot", repo)
    sibling = data_dir / "secret"
    sibling.mkdir(parents=True)
    sibling.joinpath("keep.txt").write_text("important", encoding="utf-8")

    with pytest.raises(InvalidProjectIdError):
        store.archive_files("../secret", _payload(data_dir)).__enter__()

    assert sibling.is_dir()
    assert sibling.joinpath("keep.txt").read_text(encoding="utf-8") == "important"


def test_session_owning_agents_lists_only_agents_with_sessions(data_dir: Path, repo: Path) -> None:
    sessions = ChatSessionManager(data_dir)
    store = ProjectStore(data_dir, sessions=sessions)
    store.create("vbot", "vBot", repo)
    assert store.session_owning_agents("vbot") == []
    assert store.session_owning_agents("missing") == []

    sessions.create("builder", project_id="vbot")
    sessions.create("orchestrator", project_id="vbot")
    # An Extension participant's synthetic Agent is neither a Team member nor an
    # orphan; its owner reports the Session separately.
    sessions.create_bound_temporary_session(
        SessionAddress("vbot", "tmp_participant", "ses_participant"),
        owner_name="swarm",
        group_id="swr_group",
        participant_id="prt_peer",
        config={},
    )

    assert store.session_owning_agents("vbot") == ["builder", "orchestrator"]
    sessions.close()

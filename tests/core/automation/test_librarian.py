"""Contracts of the Librarian: aging, consolidation, its state, status and schedule."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import core.automation.librarian as librarian_module
import core.skills._history as skill_history_module
from core.agents import AgentNotFoundError
from core.automation.learning import LearningChanges, LearningUndoConflictError
from core.automation.librarian import (
    CHECK_INTERVAL_SECONDS,
    FIRST_CHECK_DELAY_SECONDS,
    LIBRARIAN_PASS_HISTORY,
    LibrarianBusyError,
    LibrarianService,
    LibrarianStateError,
    LibrarianUnavailableError,
    librarian_candidates,
    validate_librarian_state_file,
)
from core.json_documents import JsonDocumentWriteError
from core.memory import MemoryService
from core.prompts.briefs import librarian_brief
from core.runs import ChatRunManager, Run, RunKind, RunStatus
from core.sessions import SessionAddress
from core.skills import SkillAuthoringService, SkillRegistry, SkillWriter
from core.skills.policy import SkillPackageRef
from core.statistics.skills import SkillActivationUse, SkillUse
from core.storage import StorageManager
from core.utils.timestamps import format_canonical_timestamp
from tests.core.chat.chat_loop_support import (
    SilentBlockingStreamingStubAdapter,
    StubAgent,
    StubRuntime,
    build_chat_loop,
)

_AGENT = SkillWriter(actor="agent", session_id="s-1", run_id="r-1", run_kind="user")
_REFLECTION = SkillWriter(actor="reflection", session_id="s-2", run_id="r-2", run_kind="reflection")
_HUMAN = SkillWriter(actor="human")
# Skills are written now; the Librarian's clock runs this far ahead.
_LATER = timedelta(days=200)


def _document(name: str, description: str = "Do a demo task.", body: str = "# Demo\n") -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n{body}"


class _Harness:
    """A Librarian over real Skill homes and fakes for Agents, Sessions and Runs."""

    def __init__(self, data_dir: Path) -> None:
        self.storage = StorageManager(data_dir=data_dir)
        self.authoring = SkillAuthoringService()
        self.settings: dict[str, Any] = {
            "enabled": True,
            "interval_days": 7,
            "archive_after_days": 90,
            "consolidate": True,
        }
        self.agents: dict[str, Any] = {"main": self.agent()}
        # Why the built-in Librarian is unavailable, ``None`` while it is available.
        self.librarian_problem: str | None = None
        # Agents with active or queued Runs, the Librarian among them.
        self.busy: set[str] = set()
        # Agents whose background review is starting or running.
        self.reviewing: set[str] = set()
        self.usage: dict[tuple[str, str], SkillUse] = {}
        self.package_usage: list[SkillActivationUse] = []
        # Raised by the next Skill use read, when set.
        self.usage_error: Exception | None = None
        self.usage_reads = 0
        self.usage_read = asyncio.Event()
        self.reference_lock = asyncio.Lock()
        self.scheduled: dict[str, frozenset[str]] = {}
        # The Skills each Agent shares, mapped to the Agents it shares them with.
        self.shared: dict[str, dict[str, frozenset[str]]] = {}
        self.disabled: set[tuple[Path, str]] = set()
        self.changed: list[str] = []
        self.announced = 0
        self.started: list[dict[str, Any]] = []
        self.created_sessions: list[dict[str, Any]] = []
        self.deleted_sessions: list[Any] = []
        # Called with the start kwargs while the consolidation Run "runs".
        self.on_run: Any = None
        self.run_gate: asyncio.Event | None = None
        self.cancelled_runs: list[tuple[str, str, str]] = []
        # Set once the pass awaits its consolidation Run.
        self.run_awaited = asyncio.Event()
        self.now = datetime.now(UTC) + _LATER

        async def resolve_agent_async(_project_id: str | None, agent_id: str) -> Any:
            self.agents[agent_id].workspace = self.home(agent_id).parent / "workspace"
            return self.agents[agent_id]

        runtime = SimpleNamespace(
            automation_references=SimpleNamespace(lock=self.reference_lock),
            skills_for=lambda project, agent: SkillRegistry.load(
                self.home(agent),
                extra_dirs=[self.home("shared")],
                excluded_packages=self.disabled,
                package_sources=[("agent", agent), ("agent", "shared")],
            ),
            storage=SimpleNamespace(
                data_dir=data_dir,
                load_librarian_settings=lambda: dict(self.settings),
                read_prompt_fragment=self.storage.read_prompt_fragment,
            ),
            agents=SimpleNamespace(
                # The roster: the Librarian is never part of it.
                list=lambda: [
                    SimpleNamespace(id=agent_id, name=agent.name)
                    for agent_id, agent in self.agents.items()
                    if getattr(agent, "builtin", None) is None
                ],
                list_with_order=lambda *, include_builtins: SimpleNamespace(
                    complete=True,
                    unresolved=(),
                    agents=[SimpleNamespace(id=agent_id) for agent_id in self.agents],
                ),
                get=self.agents.__getitem__,
                exists=lambda agent_id: agent_id in self.agents,
                find=self.agents.get,
                lifecycle_guard=nullcontext,
                capture_creation_identity=self.capture_creation_identity,
                librarian_problem=lambda: self.librarian_problem,
            ),
            agent_resolver=SimpleNamespace(resolve_agent_async=resolve_agent_async),
            chat_sessions=SimpleNamespace(
                create_async=self._create_session,
                run_async=asyncio.to_thread,
                discard_unused=self._discard_unused,
            ),
            chat_loop=SimpleNamespace(start_run=self._start_run),
            chat_run_manager=SimpleNamespace(
                prepare_admission=ChatRunManager().prepare_admission,
                has_activity_for_agent=lambda agent_id, *, project_id: agent_id in self.busy,
                cancel=self._cancel_run,
            ),
        )

        async def skill_usage() -> tuple[SkillActivationUse, ...]:
            self.usage_reads += 1
            self.usage_read.set()
            if self.usage_error is not None:
                raise self.usage_error
            legacy = [
                (agent_id, name, use.last_activated)
                for (agent_id, name), use in self.usage.items()
                for _ in range(use.count)
            ]
            return (
                *(
                    SkillActivationUse(index, agent_id, name, stamp)
                    for index, (agent_id, name, stamp) in enumerate(legacy)
                ),
                *self.package_usage,
            )

        self.service = LibrarianService(
            cast("Any", runtime),
            authoring=self.authoring,
            learning=LearningChanges(
                memory=MemoryService(history_root=data_dir / "agents"),
                skills=self.authoring,
                skill_home=self.home,
                skill_homes=lambda: {owner: self.home(owner) for owner in self.agents},
                run_active=lambda _run_id: False,
            ),
            skills_dir=self.home,
            skill_usage=skill_usage,
            triggered_skill_names=lambda agent_id: self.scheduled.get(agent_id, frozenset()),
            shared_skill_receivers=lambda agent_id: self.shared.get(agent_id, {}),
            skills_changed=self.changed.append,
            status_changed=self.announce,
            reviewing=self.reviewing.__contains__,
            clock=lambda: self.now,
        )

    def capture_creation_identity(self, agent_id: str) -> str:
        # An admission snapshot is distinct from a legacy loader's read-time fallback.
        agent = self.agents.get(agent_id)
        if agent is None:
            raise AgentNotFoundError(f"Agent not found: {agent_id}")
        if agent.created_at == "2026-09-01T00:00:00.000000Z":
            agent.created_at = "2026-09-02T00:00:00.000000Z"
        return str(agent.created_at)

    @staticmethod
    def agent(*, name: str = "Main", librarian_enabled: bool = True) -> Any:
        return SimpleNamespace(
            name=name,
            librarian_enabled=librarian_enabled,
            created_at="2026-09-01T00:00:00.000000Z",
            allowed_skills=["*"],
        )

    def announce(self) -> None:
        self.announced += 1

    def home(self, agent_id: str) -> Path:
        return self.storage.data_dir / "agents" / agent_id / "skills"

    def state(self, agent_id: str = "main") -> dict[str, Any]:
        path = self.storage.data_dir / "agents" / agent_id / "librarian.json"
        return cast("dict[str, Any]", json.loads(path.read_text(encoding="utf-8")))

    def title(self, agent_name: str) -> str:
        """The title of a pass Session the Librarian opens now."""
        return f"Skills of {agent_name} · {self.now.astimezone().date().isoformat()}"

    def write_state(self, agent_id: str, fields: dict[str, Any]) -> None:
        path = self.storage.data_dir / "agents" / agent_id / "librarian.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"format_version": 1, **fields}), encoding="utf-8")

    async def run_pass(self, agent_id: str = "main") -> dict[str, Any]:
        """Start a manual pass, wait for it, and return the status after it."""
        await self.service.run(agent_id)
        await asyncio.gather(
            *(active.task for active in self.service._active.values() if active.task)
        )
        return await self.service.status(agent_id)

    async def _create_session(self, agent_id: str, **kwargs: Any) -> Any:
        self.created_sessions.append({"agent_id": agent_id, **kwargs})
        session_id = f"lib-{len(self.created_sessions)}"
        return SimpleNamespace(
            id=session_id,
            address=SessionAddress(None, agent_id, session_id),
            generation_id=session_id,
        )

    def _discard_unused(self, address: SessionAddress, generation_id: str) -> None:
        assert generation_id == address.session_id
        self.deleted_sessions.append(address)

    async def _start_run(self, agent_id: str, content: str, **kwargs: Any) -> Any:
        started = {"agent_id": agent_id, "message": content, **kwargs}
        self.started.append(started)
        run = SimpleNamespace(id=f"run-lib-{len(self.started)}")
        if self.on_run is not None:
            self.on_run(started, run.id)
        gate = self.run_gate

        async def wait() -> Any:
            self.run_awaited.set()
            if gate is not None:
                await gate.wait()
            return SimpleNamespace(content="Nothing to change.")

        run.wait = wait
        return run

    async def _cancel_run(self, run_id: str, *, reason: str, initiator: str) -> None:
        self.cancelled_runs.append((run_id, reason, initiator))
        if self.run_gate is not None:
            self.run_gate.set()


@pytest.fixture
def harness(tmp_path: Path) -> _Harness:
    return _Harness(tmp_path / "data")


@pytest.mark.asyncio
async def test_a_pass_archives_inactive_skills_and_reports_them(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, deny_access: Callable[[Path], None]
) -> None:
    root = harness.home("main")
    for name, writer in (
        ("old-review", _REFLECTION),
        ("old-pass", SkillWriter(actor="librarian", run_kind="librarian")),
        ("old-pinned", _REFLECTION),
        ("old-agent", _AGENT),
        ("old-human", _HUMAN),
        ("used-recently", _REFLECTION),
        ("scheduled", _REFLECTION),
        ("shared-idle", _HUMAN),
        ("shared-used", _AGENT),
        ("reviewed-recently", _REFLECTION),
        ("edited-recently", _REFLECTION),
    ):
        harness.authoring.create(root, name, _document(name), writer=writer)
    # These are the package folders at the first scan. Usage with package
    # evidence follows the folder; triggers and legacy use follow the name.
    for name in ("old-human", "scheduled", "shared-used", "used-recently"):
        (root / name).rename(root / f"pkg-{name}")
    harness.authoring.set_pinned(root, "old-pinned", True, writer=_HUMAN)
    recent = format_canonical_timestamp(harness.now - timedelta(days=10))
    # Only an attended change keeps a Skill; a background review's does not.
    with monkeypatch.context() as patch:
        patch.setattr(skill_history_module, "utc_now_timestamp", lambda: recent)
        for name, writer in (("reviewed-recently", _REFLECTION), ("edited-recently", _AGENT)):
            changed = _document(name, body="# Changed\n")
            harness.authoring.edit(root, name, changed, writer=writer)
    # The next edit after a clock correction has an older timestamp. The
    # recent attended edit still proves that the package was active.
    harness.authoring.edit(root, "edited-recently", _document("edited-recently"), writer=_AGENT)
    harness.usage = {
        # Another Agent's use of the same name does not keep this Agent's Skill...
        ("other", "old-review"): SkillUse(last_activated=recent, count=1),
        # ...unless this Agent shares the Skill with it.
        ("two", "shared-used"): SkillUse(last_activated=recent, count=1),
    }
    harness.shared = {
        "main": {"shared-idle": frozenset({"two"}), "shared-used": frozenset({"two"})}
    }
    # Exact records never transfer another package's use to this home, even
    # when the consumer owns or is offered a private package with that name.
    harness.package_usage = [
        SkillActivationUse(
            100, "two", "shared-idle", recent, SkillPackageRef("agent", "shared-idle", "two")
        ),
        SkillActivationUse(
            101,
            "main",
            "old-human",
            recent,
            SkillPackageRef("folder", "old-human", "/project/skills"),
        ),
        # The loaded folder, not its frontmatter name or current sharing,
        # identifies actual use by a former receiver.
        SkillActivationUse(
            102,
            "former-receiver",
            "alias",
            recent,
            SkillPackageRef("agent", "pkg-used-recently", "main"),
        ),
    ]
    harness.settings["consolidate"] = False

    # A concurrent Automation edit commits after the usage read but before aging.
    async with harness.reference_lock:
        await harness.service.run("main")
        await asyncio.wait_for(harness.usage_read.wait(), timeout=2)
        harness.scheduled["main"] = frozenset({"scheduled"})
    await harness.service.wait_for_pass("main")
    status = await harness.service.status("main")

    # Who created a Skill does not matter; a pin, recent use (also by the Agents
    # it is shared with), an attended change or an automation keeps it.
    assert sorted(harness.authoring.records(root)) == [
        "edited-recently",
        "old-pinned",
        "pkg-scheduled",
        "pkg-shared-used",
        "pkg-used-recently",
    ]
    assert status["last_pass"]["candidates"] == 4
    assert [
        (change["skill"], change["actor"], change["reason"], change["run_kind"])
        for change in status["changes"]
    ] == [
        (name, "librarian", "inactive", "librarian")
        for name in (
            "shared-idle",
            "reviewed-recently",
            "old-review",
            "old-pass",
            "old-human",
            "old-agent",
        )
    ]
    assert harness.changed == ["main"]
    # Observers learn that the pass started and that it ended.
    assert harness.announced == 2
    last_pass = status["last_pass"]
    assert (last_pass["trigger"], last_pass["archived"], last_pass["consolidation"]) == (
        "manual",
        6,
        "disabled",
    )
    finished = datetime.fromisoformat(last_pass["finished_at"])
    assert datetime.fromisoformat(status["next_due_at"]) == finished + timedelta(days=7)
    assert (status["running"], status["available"]) == (False, True)
    # The persisted state: the pass and the archive revisions its report reads.
    document = harness.state()
    assert document["format_version"] == 1
    assert document["last_pass"]["archived_revisions"] == [
        change["id"] for change in reversed(status["changes"])
    ]
    path = harness.storage.data_dir / "agents" / "main" / "librarian.json"
    assert validate_librarian_state_file(path).diagnostics == ()

    # A missing aging revision does not turn a retirement into an empty pass.
    history_path = root.parent / skill_history_module.HISTORY_FILE_NAME
    saved = history_path.read_bytes()
    history_path.write_bytes(b"")
    partial = await harness.service.status("main")
    assert partial["last_pass"]["archived"] == 6 and partial["changes"] == []
    assert partial["last_pass"]["history_incomplete"] is True
    for all_retained in (False, True):
        overview = await harness.service.overview(all_retained=all_retained)
        row = overview["passes"][0]
        assert (row["archived"], row["history_incomplete"], row["counts_source"]) == (
            6,
            True,
            "saved_pass",
        )
    history_path.write_bytes(saved)
    assert "history_incomplete" not in (await harness.service.overview())["passes"][0]

    # A reused revision number cannot turn Undo into a change to a person's pin.
    pin = next(row for row in harness.authoring.recorded_revisions(root) if row.kind == "pin")
    stale = harness.state()
    stale["last_pass"]["archived_revisions"][0] = pin.id
    harness.write_state("main", stale)
    assert (await harness.service.overview())["passes"][0]["history_incomplete"]
    with pytest.raises(LibrarianStateError):
        await harness.service.undo("main", last_pass["started_at"])
    assert harness.authoring.records(root)["old-pinned"].pinned
    harness.write_state("main", document)

    # Aging has no Model Run; its recorded revisions still undo together.
    harness.agents["other"] = harness.agent(name="Other")
    deny_access(harness.home("other").parent)
    assert (await harness.service.status("main"))["changes"] == status["changes"]
    monkeypatch.undo()
    undone = await harness.service.undo("main", last_pass["started_at"])
    assert len(harness.authoring.records(root)) == 11
    assert (root / "pkg-old-human" / "SKILL.md").is_file()
    assert undone["changes"] == status["changes"]  # Historical, including after undo.
    history_size = len(harness.authoring.history(root))
    await harness.service.undo("main", last_pass["started_at"])
    assert len(harness.authoring.history(root)) == history_size


@pytest.mark.asyncio
async def test_aging_keeps_only_the_shared_packages_a_receiver_triggers(harness: _Harness) -> None:
    harness.settings["consolidate"] = False
    harness.agents["shared"] = harness.agent()
    root = harness.home("shared")
    names = frozenset({"selected", "shadowed", "excluded"})
    for name in names:
        harness.authoring.create(root, name, _document(name), writer=_HUMAN)
    (root / "selected").rename(root / "pkg-selected")
    harness.authoring.create(harness.home("main"), "shadowed", _document("shadowed"), writer=_HUMAN)
    harness.agents["main"].allowed_skills = ["selected", "shadowed"]
    harness.scheduled["main"] = names

    # Sharing can be committed during the usage read, just like a new Automation.
    async with harness.reference_lock:
        await harness.service.run("shared")
        await asyncio.wait_for(harness.usage_read.wait(), timeout=2)
        harness.shared["shared"] = {name: frozenset({"main"}) for name in names}
    await harness.service.wait_for_pass("shared")
    assert set(harness.authoring.records(root)) == {"pkg-selected"}


@pytest.mark.asyncio
async def test_pass_skips_unsafe_names_and_does_not_offer_a_shadowed_package(
    harness: _Harness,
) -> None:
    root = harness.home("main")
    for folder, name in ((" pkg", "unsafe"), ("other", "/demo"), ("local", "demo")):
        package = root / folder
        package.mkdir(parents=True)
        (package / "SKILL.md").write_text(_document(name), encoding="utf-8")
    harness.authoring.create(harness.home("shared"), "demo", _document("demo"), writer=_HUMAN)
    harness.disabled.add((root, "demo"))
    harness.scheduled = {"main": frozenset({"demo"})}
    status = await harness.run_pass()
    assert status["last_pass"]["candidates"] == status["last_pass"]["archived"] == 0
    assert set(harness.authoring.records(root)) == {" pkg", "other", "local"}


@pytest.mark.asyncio
async def test_consolidation_runs_the_brief_only_over_changed_candidates(
    harness: _Harness, deny_access: Callable[[Path], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = harness.home("main")
    # A built-in Agent may also own a shared Skill; it is absent from list().
    harness.agents["librarian"] = SimpleNamespace(builtin="librarian", name="Librarian")
    shared = harness.home("librarian")
    harness.authoring.create(shared, "deploy-web", _document("deploy-web"), writer=_HUMAN)
    package = root / "web-package"
    package.mkdir(parents=True)
    (package / "SKILL.md").write_text(_document("deploy-web"), encoding="utf-8")
    harness.authoring.create(root, "deploy-api", _document("deploy-api"), writer=_REFLECTION)
    harness.authoring.create(root, "deploy-docs", _document("deploy-docs"), writer=_HUMAN)
    harness.authoring.create(root, "deploy-db", _document("deploy-db"), writer=_AGENT)
    harness.authoring.set_pinned(root, "deploy-db", True, writer=_HUMAN)
    harness.authoring.create(root, "deploy-team", _document("deploy-team"), writer=_AGENT)
    harness.shared = {"main": {"deploy-team": frozenset({"two"})}}
    stamp = format_canonical_timestamp(harness.now)
    harness.package_usage = [
        SkillActivationUse(100, "main", "deploy-web", stamp),
        SkillActivationUse(
            100, "main", "deploy-web", stamp, SkillPackageRef("agent", "web-package", "main")
        ),
    ]
    # Nothing is old enough to age.
    harness.now = datetime.now(UTC)

    def merge(started: dict[str, Any], run_id: str) -> None:
        assert not harness.reference_lock.locked()
        writer = SkillWriter(
            actor="librarian", session_id=started["session_id"], run_id=run_id, run_kind="librarian"
        )
        harness.authoring.edit(
            root, "deploy-web", _document("deploy-web", body="# Web and API\n"), writer=writer
        )
        harness.authoring.delete(
            root, "deploy-api", writer=writer, reason="absorbed", absorbed_into="deploy-web"
        )
        harness.authoring.edit(
            shared, "deploy-web", _document("deploy-web", body="# Shared update\n"), writer=writer
        )

    harness.on_run = merge
    candidates = librarian_candidates(
        harness.authoring, root, usage={"deploy-web": SkillUse(last_activated=stamp, count=1)}
    )

    status = await harness.run_pass()

    [started] = harness.started
    assert started["message"] == librarian_brief(
        harness.storage, candidates, agent_id="main", agent_name="Main"
    )
    # Every unpinned Skill is listed, whoever created it and whether it is shared.
    for listed in ("deploy-web", "deploy-api", "deploy-docs", "deploy-team"):
        assert f"- {listed}\n" in started["message"]
    assert "- deploy-db" not in started["message"]
    # The Librarian runs it in a new Session of its own, bound to the Agent: its own
    # Model settings, Tools and Tool-call limit, and its own activity.
    assert started == {
        "agent_id": "librarian",
        "message": started["message"],
        "session_id": "lib-1",
        "expected_session_generation_id": "lib-1",
        "internal": True,
        "run_kind": RunKind.LIBRARIAN,
    }
    assert harness.created_sessions == [
        {
            "agent_id": "librarian",
            "actor": None,
            "ssh_directory": None,
            "session_id": None,
            "project_id": None,
            "run_kind": RunKind.LIBRARIAN,
            # A Librarian pass works in the Librarian's Workspace.
            "working_project_id": None,
            "metadata": {
                "skill_agent_id": "main",
                "skill_agent_created_at": harness.capture_creation_identity("main"),
                "auto_title": harness.title("Main"),
                "auto_title_initialized": True,
            },
        }
    ]
    last_pass = status["last_pass"]
    assert {
        key: last_pass[key]
        for key in ("candidates", "consolidation", "session_id", "run_id", "created", "changed")
    } == {
        "candidates": 4,
        "consolidation": "ran",
        "session_id": "lib-1",
        "run_id": "run-lib-1",
        "created": 0,
        "changed": 2,
    }
    assert last_pass["merged"] == 1
    assert {
        (change.get("skill_owner_id", "main"), change["skill"], change["kind"])
        for change in status["changes"]
    } == {
        ("main", "deploy-api", "archive"),
        ("main", "deploy-web", "change"),
        ("librarian", "deploy-web", "change"),
    }

    # A shared owner's missing contribution must not turn into a smaller count.
    history_path = shared.parent / skill_history_module.HISTORY_FILE_NAME
    deny_access(history_path)
    with pytest.raises(LibrarianStateError):
        await harness.service.status("main")
    with pytest.raises(LibrarianStateError):
        await harness.service.overview()
    monkeypatch.undo()

    # A skipped line must reach the reports even when the visible counts still
    # match. Ordinary history readers keep the readable rows, also from cache.
    saved = history_path.read_bytes()
    for data, readable in ((saved + b"{", 2), (saved[:-12], 1), (b"", 0)):
        history_path.write_bytes(data)
        assert len(harness.authoring.recorded_revisions(shared)) == readable
        partial = await harness.service.status("main")
        overview = await harness.service.overview()
        assert partial["last_pass"] == partial["passes"][0]
        for row in (partial["last_pass"], overview["passes"][0]):
            assert row["changed"] == 2 and row["merged"] == 1
            assert row["history_incomplete"] is True and row["counts_source"] == "saved_pass"
        assert len(partial["changes"]) == (3 if readable == 2 else 2)
        with pytest.raises(LibrarianStateError):
            await harness.service.undo("main", last_pass["started_at"])
    history_path.write_bytes(saved)
    restored = await harness.service.status("main")
    assert restored["changes"] == status["changes"] and restored["last_pass"] == last_pass
    assert (await harness.service.overview())["passes"][0]["changed"] == 2

    # Unchanged candidates are not consolidated again.
    harness.authoring.create(root, "deploy-cli", _document("deploy-cli"), writer=_AGENT)
    harness.on_run = None
    await harness.run_pass()
    assert len(harness.started) == 2
    status = await harness.run_pass()
    assert len(harness.started) == 2
    assert status["last_pass"]["consolidation"] == "unchanged"
    assert status["changes"] == []

    # An outside write during consolidation was not necessarily reviewed. The
    # next pass must see it even if this Run completed successfully.
    # A home-wide history scan records outside changes by package folder.
    (package / "SKILL.md").write_text(_document("deploy-web", body="# Updated\n"), encoding="utf-8")

    def concurrent_change(_started: dict[str, Any], _run_id: str) -> None:
        harness.authoring.edit(
            root,
            "deploy-docs",
            _document("deploy-docs", body="# Changed during the pass\n"),
            writer=_HUMAN,
        )

    harness.on_run = concurrent_change
    await harness.run_pass()
    harness.on_run = None
    status = await harness.run_pass()
    assert (status["last_pass"]["consolidation"], len(harness.started)) == ("ran", 4)
    status = await harness.run_pass()
    assert (status["last_pass"]["consolidation"], len(harness.started)) == ("unchanged", 4)

    # Aging only removes previously reviewed candidates; unchanged survivors
    # need no Model pass, including at the following scheduled check.
    harness.now += _LATER
    for name in ("deploy-web", "deploy-docs", "deploy-team"):
        harness.usage[("main", name)] = SkillUse(
            last_activated=format_canonical_timestamp(harness.now), count=1
        )
    status = await harness.run_pass()
    assert status["last_pass"]["archived"] == 1
    assert (status["last_pass"]["consolidation"], len(harness.started)) == ("unchanged", 4)
    status = await harness.run_pass()
    assert (status["last_pass"]["consolidation"], len(harness.started)) == ("unchanged", 4)

    # A single candidate is never consolidated.
    for name in ("deploy-docs", "deploy-team"):
        harness.authoring.delete(root, name, writer=_HUMAN)
    status = await harness.run_pass()
    assert (status["last_pass"]["consolidation"], len(harness.started)) == ("too_few", 4)


@pytest.mark.asyncio
@pytest.mark.parametrize("create_in_run", [False, True])
async def test_pass_counts_follow_the_package_across_a_rename(
    harness: _Harness, create_in_run: bool
) -> None:
    harness.now = datetime.now(UTC)
    home = harness.home("main")
    for name in ("alpha", "beta"):
        harness.authoring.create(home, name, _document(name), writer=_AGENT)
    if not create_in_run:
        harness.authoring.create(home, "first", _document("first"), writer=_AGENT)

    def rename(started: dict[str, Any], run_id: str) -> None:
        writer = SkillWriter(actor="librarian", session_id=started["session_id"], run_id=run_id)
        if create_in_run:
            harness.authoring.create(home, "first", _document("first"), writer=writer)
        path = "references/notes.md"
        harness.authoring.write_file(home, "first", path, "Before", writer=writer)
        (home / "first" / "SKILL.md").write_text(_document("renamed"), encoding="utf-8")
        harness.authoring.write_file(home, "renamed", path, "After", writer=writer)

    harness.on_run = rename
    status = await harness.run_pass()
    document = harness.state()
    saved = document["last_pass"]
    expected = (1, 0, 0) if create_in_run else (0, 1, 0)
    for row in (saved, status["last_pass"], (await harness.service.overview())["passes"][0]):
        assert (row["created"], row["changed"], row["merged"]) == expected
        assert "history_incomplete" not in row

    # A lost contribution can look just like an old double-count. Only a
    # record that counted names can be corrected from the two names here.
    saved["changed"] += 1
    harness.write_state("main", document)
    assert (await harness.service.status("main"))["last_pass"]["history_incomplete"]
    del saved["counted_by_package"]
    harness.write_state("main", document)
    for row in (
        (await harness.service.status("main"))["last_pass"],
        (await harness.service.overview())["passes"][0],
    ):
        assert (row["created"], row["changed"], row["merged"]) == expected
        assert "history_incomplete" not in row


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicting_edit", [False, True])
@pytest.mark.parametrize("actor", ["rpc", "extension"])
async def test_pass_undo_keeps_aging_and_all_skill_owners_together(
    harness: _Harness, conflicting_edit: bool, actor: str
) -> None:
    root = harness.home("main")
    shared = harness.home("owner")
    harness.agents["owner"] = harness.agent(name="Owner")
    for name in ("old", "deploy-web", "deploy-api"):
        harness.authoring.create(root, name, _document(name), writer=_AGENT)
    for name in ("deploy-web", "unrelated"):
        harness.authoring.create(shared, name, _document(name), writer=_HUMAN)
    before = _document("deploy-web", body="# Before the pass\n")
    harness.authoring.edit(shared, "deploy-web", before, writer=_HUMAN)
    snapshots = {
        path: path.read_text(encoding="utf-8")
        for home in (root, shared)
        for path in home.glob("*/SKILL.md")
    }
    for name in ("deploy-web", "deploy-api"):
        harness.usage[("main", name)] = SkillUse(
            last_activated=format_canonical_timestamp(harness.now), count=1
        )

    def change_both(started: dict[str, Any], run_id: str) -> None:
        writer = SkillWriter(
            actor="librarian", session_id=started["session_id"], run_id=run_id, run_kind="librarian"
        )
        for home in (root, shared):
            harness.authoring.edit(
                home, "deploy-web", _document("deploy-web", body="# Pass update\n"), writer=writer
            )

    harness.on_run = change_both
    status = await harness.run_pass()
    started_at = status["last_pass"]["started_at"]
    assert (status["last_pass"]["archived"], status["last_pass"]["changed"]) == (1, 2)
    assert {
        (change.get("skill_owner_id", "main"), change["id"]) for change in status["changes"]
    } == {("main", 4), ("main", 5), ("owner", 4)}
    # A removed shared owner can make revision details unavailable after a pass.
    owner = harness.agents.pop("owner")
    partial = await harness.service.status("main")
    assert partial["last_pass"]["changed"] == 2 and partial["last_pass"]["history_incomplete"]
    with pytest.raises(LibrarianStateError):
        await harness.service.undo("main", started_at)
    assert not (root / "old").exists()
    harness.agents["owner"] = owner
    # Reconstruct counts for passes persisted before shared writes were counted.
    document = harness.state()
    document["last_pass"]["changed"] = 1
    harness.write_state("main", document)
    assert (await harness.service.status("main"))["last_pass"]["changed"] == 2
    with pytest.raises(LibrarianUnavailableError, match="no longer in its history"):
        await harness.service.undo("main", "a-stale-pass")

    if conflicting_edit:
        harness.authoring.edit(
            shared, "deploy-web", _document("deploy-web", body="# Later edit\n"), writer=_HUMAN
        )
        sizes = {home: len(harness.authoring.history(home)) for home in (root, shared)}
        with pytest.raises(LearningUndoConflictError) as caught:
            await harness.service.undo("main", started_at)
        assert caught.value.skill_owner_id == "owner"
        assert "old" not in harness.authoring.records(root)
        assert all(len(harness.authoring.history(home)) == size for home, size in sizes.items())
        return

    harness.changed.clear()
    undone = await harness.service.undo("main", started_at, actor=actor)
    assert all(path.read_text(encoding="utf-8") == content for path, content in snapshots.items())
    assert set(harness.changed) == {"main", "owner"}
    assert undone["changes"] == status["changes"]
    skill_actor = "extension" if actor == "extension" else "human"
    assert all(
        revision.actor == skill_actor
        for home in (root, shared)
        for revision in harness.authoring.recorded_revisions(home)
        if revision.kind == "revert"
    )
    sizes = {home: len(harness.authoring.history(home)) for home in (root, shared)}
    await harness.service.undo("main", started_at)
    assert all(len(harness.authoring.history(home)) == size for home, size in sizes.items())


@pytest.mark.asyncio
async def test_shutdown_and_caller_cancellation_drain_an_admitted_pass_undo(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = harness.home("main")
    harness.authoring.create(root, "old", _document("old"), writer=_AGENT)
    harness.settings["consolidate"] = False
    status = await harness.run_pass()
    started_at = status["last_pass"]["started_at"]
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = harness.service._learning.undo

    def held_undo(*args: Any, **kwargs: Any) -> Any:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=10)
        return original(*args, **kwargs)

    monkeypatch.setattr(harness.service._learning, "undo", held_undo)
    undo = asyncio.create_task(harness.service.undo("main", started_at))
    await entered.wait()
    undo.cancel()
    closing = asyncio.create_task(harness.service.aclose())
    try:
        await asyncio.sleep(0)
        undo.cancel()
        assert not undo.done() and not closing.done()
        with pytest.raises(LibrarianBusyError, match="shutting down"):
            await harness.service.undo("main", started_at)
    finally:
        release.set()
    await closing
    with pytest.raises(asyncio.CancelledError):
        await undo
    assert "old" in harness.authoring.records(root)
    assert harness.changed == ["main", "main"]
    assert not harness.service._undo_tasks


@pytest.mark.asyncio
async def test_run_refuses_clearly_and_changes_nothing(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = harness.home("main")
    harness.authoring.create(root, "old-review", _document("old-review"), writer=_REFLECTION)
    harness.authoring.create(root, "other-review", _document("other-review"), writer=_REFLECTION)
    harness.now = datetime.now(UTC)
    harness.run_gate = asyncio.Event()
    harness.agents["empty"] = harness.agent(name="Empty")
    # The Agent's own switch wins over its Skills in the reason status reports.
    harness.agents["off"] = harness.agent(librarian_enabled=False)
    harness.agents["second"] = harness.agent(name="Second")
    harness.authoring.create(
        harness.home("second"), "old-review", _document("old-review"), writer=_REFLECTION
    )
    harness.agents["librarian"] = SimpleNamespace(builtin="librarian", name="Librarian")
    harness.agents["live-voice"] = SimpleNamespace(builtin="live_voice", name="Live voice")

    await harness.service.run("main")
    status = await harness.service.status("main")
    assert status["running"] is True and status["running_since"] is not None
    with pytest.raises(LibrarianBusyError, match="still running"):
        await harness.service.undo("main", status["running_since"])
    with pytest.raises(LibrarianBusyError, match="already running"):
        await harness.service.run("main")
    # Passes run one at a time.
    with pytest.raises(LibrarianBusyError, match="pass of Agent main is running"):
        await harness.service.run("second")
    cancelled_waiter = asyncio.create_task(harness.service.wait_for_pass("main"))
    await asyncio.sleep(0)
    cancelled_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_waiter
    assert harness.service.running("main")
    waiter = asyncio.create_task(harness.service.wait_for_pass("main"))
    harness.run_gate.set()
    await waiter
    assert not harness.service.running("main")

    harness.busy.add("main")
    with pytest.raises(LibrarianBusyError, match="Agent main has an active or queued Run"):
        await harness.service.run("main")
    # The user talking with the Librarian holds back every pass.
    harness.busy = {"librarian"}
    with pytest.raises(LibrarianBusyError, match="The Librarian has an active or queued Run"):
        await harness.service.run("second")
    with pytest.raises(LibrarianUnavailableError, match="has no Skills of its own"):
        await harness.service.run("empty")
    with pytest.raises(LibrarianUnavailableError, match="librarian_enabled is false"):
        await harness.service.run("off")
    for agent_id, reason in (("empty", "no_skills"), ("off", "agent_disabled")):
        status = await harness.service.status(agent_id)
        assert (status["available"], status["unscheduled_reason"], status["next_due_at"]) == (
            False,
            reason,
            None,
        )
    # The Librarian gets no pass of its own.
    with pytest.raises(LibrarianUnavailableError, match="gets no pass itself"):
        await harness.service.status("librarian")
    # The other built-in Agents have no Skills to maintain and look like no Agent at all.
    with pytest.raises(AgentNotFoundError):
        await harness.service.status("live-voice")
    with pytest.raises(AgentNotFoundError):
        await harness.service.run("ghost")
    # Without the Librarian no pass runs, and status says why.
    harness.librarian_problem = "agent_id_taken"
    with pytest.raises(LibrarianUnavailableError, match="one of your Agents uses its id"):
        await harness.service.run("second")
    status = await harness.service.status("second")
    assert (status["available"], status["unscheduled_reason"], status["librarian_problem"]) == (
        False,
        "librarian_unavailable",
        "agent_id_taken",
    )
    overview = await harness.service.overview()
    assert (overview["available"], overview["problem"]) == (False, "agent_id_taken")
    harness.librarian_problem = None
    harness.busy.clear()
    revisions = len(harness.authoring.history(root))
    harness.now += _LATER
    state = harness.storage.data_dir / "agents" / "main" / "librarian.json"
    for broken in (
        "{",
        json.dumps({"format_version": 1, "first_seen_at": "soon"}),
        json.dumps(
            {
                "format_version": 1,
                "last_pass": {"trigger": [], "outcome": {}, "consolidation": []},
            }
        ),
    ):
        state.write_text(broken, encoding="utf-8")
        with pytest.raises(LibrarianStateError):
            await harness.service.run("main")
    assert len(harness.authoring.history(root)) == revisions
    assert (await harness.service.overview())["unreadable_agents"] == ["main"]
    with pytest.raises(LibrarianStateError):
        await harness.service.overview(all_retained=True)

    # Shutdown may complete while manual admission is resolving its Agent.
    harness.write_state("main", {})
    assert (await harness.service.overview())["unreadable_agents"] == []
    entered, release = asyncio.Event(), asyncio.Event()

    async def resolve(_project_id: str | None, agent_id: str) -> Any:
        entered.set()
        await release.wait()
        return harness.agents[agent_id]

    monkeypatch.setattr(harness.service._runtime.agent_resolver, "resolve_agent_async", resolve)
    pending = asyncio.create_task(harness.service.run("main"))
    await entered.wait()
    await harness.service.aclose()
    release.set()
    with pytest.raises(LibrarianBusyError):
        await pending
    assert len(harness.authoring.history(root)) == revisions
    assert not harness.service.running("main")


@pytest.mark.asyncio
async def test_shutdown_discards_a_pass_session_created_before_its_run(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("deploy-web", "deploy-api"):
        harness.authoring.create(harness.home("main"), name, _document(name), writer=_AGENT)
    harness.now = datetime.now(UTC)
    sessions = harness.service._runtime.chat_sessions
    create = sessions.create_async
    persisted, release = asyncio.Event(), asyncio.Event()

    async def held(*args, **kwargs):
        session = await create(*args, **kwargs)
        persisted.set()
        await release.wait()
        return session

    monkeypatch.setattr(sessions, "create_async", held)
    await harness.service.run("main")
    await persisted.wait()
    harness.service.stop()
    release.set()
    await harness.service.aclose()
    assert harness.deleted_sessions == [SessionAddress(None, "librarian", "lib-1")]
    assert not harness.started


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["manager", "chat"])
async def test_shutdown_as_consolidation_start_returns_drains_its_run(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    for name in ("deploy-web", "deploy-api"):
        harness.authoring.create(harness.home("main"), name, _document(name), writer=_AGENT)
    harness.now = datetime.now(UTC)
    runtime = StubRuntime(
        data_dir=harness.storage.data_dir,
        agent=StubAgent(id="librarian", model="openrouter/anthropic/claude-sonnet-4"),
        adapter=SilentBlockingStreamingStubAdapter(),
    )
    loop = build_chat_loop(runtime)
    monkeypatch.setattr(harness.service._runtime, "chat_sessions", runtime.chat_sessions)
    monkeypatch.setattr(harness.service._runtime, "chat_run_manager", runtime.chat_runs)
    monkeypatch.setattr(harness.service._runtime, "chat_loop", loop)
    owner, method = (runtime.chat_runs, "start") if boundary == "manager" else (loop, "start_run")
    start = getattr(owner, method)
    admitted: list[Run] = []

    async def stop_on_return(*args, **kwargs):
        run = await start(*args, **kwargs)
        await run.wait_admitted()
        admitted.append(run)
        asyncio.get_running_loop().call_soon(harness.service.stop)
        return run

    monkeypatch.setattr(owner, method, stop_on_return)
    try:
        await harness.service.run("main")
        await harness.service.wait_for_pass("main")
        (run,) = admitted
        assert run.status == RunStatus.CANCELLED
        assert not runtime.chat_runs.active_runs()
        record = (await harness.service.status("main"))["last_pass"]
        assert (record["outcome"], record["session_id"], record["run_id"]) == (
            "interrupted",
            run.session_id,
            run.id,
        )
        assert runtime.chat_sessions.exists(SessionAddress(None, "librarian", run.session_id))
    finally:
        await harness.service.aclose()
        await runtime.chat_runs.aclose()


@pytest.mark.asyncio
async def test_overview_limits_by_instant_and_keeps_the_pass_reference(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(librarian_module, "LIBRARIAN_OVERVIEW_PASSES", 1)
    newest = "2031-01-01T02:20:00-06:00"
    older = "2031-01-01T08:19:00Z"
    for owner, stamp in (("main", older), ("other", newest)):
        harness.agents[owner] = harness.agent(name=owner)
        record = {
            "started_at": stamp,
            "finished_at": stamp,
            "trigger": "schedule",
            "consolidation": "disabled",
        }
        harness.write_state(owner, {"last_pass": record})
    recent = await harness.service.overview()
    complete = await harness.service.overview(all_retained=True)
    assert recent["total_passes"] == complete["total_passes"] == 2
    assert [item["started_at"] for item in recent["passes"]] == [newest]
    assert [item["started_at"] for item in complete["passes"]] == [newest, older]


@pytest.mark.asyncio
@pytest.mark.parametrize("expire_first", [False, True])
async def test_undo_never_retargets_a_repeated_start_time(
    harness: _Harness, expire_first: bool
) -> None:
    root = harness.home("main")
    harness.settings["consolidate"] = False
    harness.authoring.create(root, "first", _document("first"), writer=_AGENT)
    first = (await harness.run_pass())["last_pass"]
    if expire_first:
        harness.authoring.create(root, "pinned", _document("pinned"), writer=_HUMAN)
        harness.authoring.set_pinned(root, "pinned", True, writer=_HUMAN)
        start = harness.now
        for _ in range(LIBRARIAN_PASS_HISTORY - 1):
            harness.now += timedelta(seconds=1)
            await harness.run_pass()
        harness.now = start
    harness.authoring.create(root, "second", _document("second"), writer=_AGENT)
    second = (await harness.run_pass())["last_pass"]
    assert first["started_at"] == second["started_at"]
    assert first["pass_id"] != second["pass_id"]

    reopened = _Harness(harness.storage.data_dir)
    overview = await reopened.service.overview(all_retained=True)
    assert second["pass_id"] in {item["pass_id"] for item in overview["passes"]}
    with pytest.raises(LibrarianUnavailableError):
        await reopened.service.undo("main", first["started_at"])
    if expire_first:
        with pytest.raises(LibrarianUnavailableError):
            await reopened.service.undo("main", pass_id=first["pass_id"])
        assert not (root / "first").exists()
    else:
        await reopened.service.undo("main", pass_id=first["pass_id"])
        assert (root / "first").exists()
    assert not (root / "second").exists()
    await reopened.service.undo("main", pass_id=second["pass_id"])
    assert (root / "second").exists()


@pytest.mark.asyncio
async def test_a_pass_that_stops_early_is_recorded_and_every_pass_session_stays(
    harness: _Harness,
) -> None:
    root = harness.home("main")
    for name in ("deploy-web", "deploy-api"):
        harness.authoring.create(root, name, _document(name), writer=_AGENT)
    harness.now = datetime.now(UTC)
    # A full history from an earlier vBot: the oldest pass gives way to a new one.
    old_passes = [
        {
            "started_at": format_canonical_timestamp(harness.now - timedelta(days=day)),
            "finished_at": format_canonical_timestamp(harness.now - timedelta(days=day)),
            "trigger": "schedule",
            "consolidation": "disabled",
        }
        for day in range(30, 30 + LIBRARIAN_PASS_HISTORY)
    ]
    harness.write_state(
        "main",
        {
            "running_pass": {**old_passes[0], "outcome": "interrupted", "future": "running"},
            "last_pass": {**old_passes[1], "future": "finished"},
            "earlier_passes": old_passes[2:],
        },
    )

    def change_web(started: dict[str, Any], run_id: str) -> None:
        writer = SkillWriter(
            actor="librarian", session_id=started["session_id"], run_id=run_id, run_kind="librarian"
        )
        changed = _document("deploy-web", body=f"# {run_id}\n")
        harness.authoring.edit(root, "deploy-web", changed, writer=writer)

    harness.on_run = change_web
    status = await harness.run_pass()
    assert [record["started_at"] for record in status["passes"]] == [
        status["last_pass"]["started_at"],
        *(record["started_at"] for record in old_passes[:-1]),
    ]
    # This older, full history may already have expired a pass with the
    # same start. A timestamp cannot target a newly admitted pass here.
    assert status["last_pass"]["ambiguous_start"] is True
    with pytest.raises(LibrarianUnavailableError):
        await harness.service.undo("main", status["last_pass"]["started_at"])
    # Future fields move with their pass across slots and stay off the wire.
    state = harness.state()
    assert "future" not in state["last_pass"]
    assert [row["future"] for row in state["earlier_passes"][:2]] == ["running", "finished"]
    assert all("future" not in row for row in status["passes"])

    # An error stops a pass: it records itself as failed, and the next scheduled
    # pass waits a full interval. The previous pass keeps its Session.
    harness.usage_error = RuntimeError("statistics unavailable")
    status = await harness.run_pass()
    failed = status["last_pass"]
    assert (failed["outcome"], failed["consolidation"], failed["error"]) == (
        "failed",
        "failed",
        "statistics unavailable",
    )
    finished = datetime.fromisoformat(failed["finished_at"])
    assert datetime.fromisoformat(status["next_due_at"]) == finished + timedelta(days=7)
    assert "running_pass" not in harness.state()

    # vBot stops while a consolidation Run runs: the running record written
    # before the pass awaited the Run reports the pass as interrupted.
    harness.usage_error = None
    harness.authoring.create(root, "deploy-cli", _document("deploy-cli"), writer=_AGENT)
    harness.run_gate = asyncio.Event()
    harness.run_awaited.clear()
    announced = harness.announced
    await harness.service.run("main")
    await asyncio.wait_for(harness.run_awaited.wait(), timeout=10)
    # While its Run works, the pass names its Session, and observers heard that
    # it started and that its Session opened.
    assert harness.announced == announced + 2
    assert (await harness.service.status("main"))["running_session_id"] == "lib-2"
    running = await harness.service.overview()
    assert (running["running"], running["running_session_id"]) == ("main", "lib-2")
    # Runtime withdraws readiness before closing the Librarian.
    del cast(Any, harness.service._runtime).chat_run_manager
    await harness.service.aclose()

    assert harness.cancelled_runs == [("run-lib-2", "shutdown", "librarian")]

    status = await harness.service.status("main")
    interrupted = status["last_pass"]
    assert {
        key: interrupted[key] for key in ("outcome", "consolidation", "session_id", "run_id")
    } == {
        "outcome": "interrupted",
        "consolidation": "failed",
        "session_id": "lib-2",
        "run_id": "run-lib-2",
    }
    # Its counts come from the revisions its Run recorded.
    assert (interrupted["changed"], [change["skill"] for change in status["changes"]]) == (
        1,
        ["deploy-web"],
    )
    finished = datetime.fromisoformat(interrupted["finished_at"])
    assert datetime.fromisoformat(status["next_due_at"]) == finished + timedelta(days=7)
    path = harness.storage.data_dir / "agents" / "main" / "librarian.json"
    report = validate_librarian_state_file(path)
    assert report.ok
    assert [(item.code, item.path) for item in report.diagnostics] == [
        ("unknown_field", "$.earlier_passes[1].future"),
        ("unknown_field", "$.earlier_passes[2].future"),
    ]
    # Every pass keeps its Session, newest first, and the overview lists the passes
    # of every Agent with the Agent they curated.
    assert harness.deleted_sessions == []
    assert [record.get("session_id") for record in status["passes"][:3]] == [
        "lib-2",
        None,
        "lib-1",
    ]
    assert len(status["passes"]) == LIBRARIAN_PASS_HISTORY
    overview = await harness.service.overview()
    assert (overview["available"], overview["running"], overview["running_session_id"]) == (
        True,
        None,
        None,
    )
    assert [
        (record["agent_id"], record["agent_name"], record.get("session_id"))
        for record in overview["passes"][:3]
    ] == [("main", "Main", "lib-2"), ("main", "Main", None), ("main", "Main", "lib-1")]
    assert overview["passes"][0]["changed"] == interrupted["changed"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [OSError, JsonDocumentWriteError, AgentNotFoundError])
async def test_a_progress_write_failure_keeps_the_admitted_consolidation_reserved(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, failure: type[Exception]
) -> None:
    harness.now = datetime.now(UTC)
    for name in ("deploy-web", "deploy-api"):
        harness.authoring.create(harness.home("main"), name, _document(name), writer=_AGENT)
    harness.run_gate = asyncio.Event()
    write_progress = harness.service._write_progress

    async def fail_after_admission(agent_id: str, active: Any) -> None:
        if active.run_id is not None:
            raise failure("Temporarily unable to persist the Run references")
        await write_progress(agent_id, active)

    monkeypatch.setattr(harness.service, "_write_progress", fail_after_admission)
    await harness.service.run("main")
    try:
        await asyncio.wait_for(harness.run_awaited.wait(), timeout=2)
        assert harness.service.running("main")
        with pytest.raises(LibrarianBusyError):
            await harness.service.run("main")
    finally:
        harness.run_gate.set()
        await harness.service.wait_for_pass("main")

    settled = (await harness.service.status("main"))["last_pass"]
    assert (settled["outcome"], settled["consolidation"], settled["run_id"]) == (
        "completed",
        "ran",
        "run-lib-1",
    )
    await harness.service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["before-aging", "during-consolidation"])
async def test_pass_never_changes_a_replacement_agent(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    root = harness.home("main")
    for name in ("old-one", "old-two"):
        harness.authoring.create(root, name, _document(name), writer=_HUMAN)
    entered = asyncio.Event()
    release = asyncio.Event()
    if stage == "before-aging":

        async def usage() -> tuple[SkillActivationUse, ...]:
            entered.set()
            await release.wait()
            return ()

        monkeypatch.setattr(harness.service, "_skill_usage", usage)
    else:
        harness.settings["archive_after_days"] = 365
        harness.run_gate = release
        entered = harness.run_awaited

    await harness.service.run("main")
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        # Archive the old tree and give its id to another Agent while the pass awaits I/O.
        root.parent.rename(root.parent.with_name("archived-main"))
        harness.agents["main"] = harness.agent()
        harness.agents["main"].created_at = "2026-10-22T00:00:00.000000Z"
        harness.authoring.create(root, "replacement", _document("replacement"), writer=_HUMAN)
        harness.write_state("main", {"first_seen_at": "2026-10-22T00:00:00.000000Z"})
        state_path = root.parent / "librarian.json"
        replacement_state = state_path.read_bytes()
    finally:
        release.set()
        await asyncio.gather(
            *(active.task for active in harness.service._active.values() if active.task)
        )

    assert (root / "replacement" / "SKILL.md").is_file()
    assert state_path.read_bytes() == replacement_state
    assert not harness.service.running("main")


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled", [False, True])
async def test_admission_never_curates_a_replacement_agent(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, scheduled: bool
) -> None:
    root = harness.home("main")
    harness.settings["consolidate"] = False
    harness.authoring.create(root, "old", _document("old"), writer=_HUMAN)
    if scheduled:
        harness.write_state(
            "main",
            {"first_seen_at": format_canonical_timestamp(harness.now - timedelta(days=8))},
        )
    resolving, proceed = asyncio.Event(), asyncio.Event()
    resolver = harness.service._runtime.agent_resolver
    resolve_agent = resolver.resolve_agent_async

    async def resolve_before_replacement(*args: Any, **kwargs: Any) -> Any:
        original = await resolve_agent(*args, **kwargs)
        if not resolving.is_set():
            resolving.set()
            await proceed.wait()
        return original

    monkeypatch.setattr(resolver, "resolve_agent_async", resolve_before_replacement)
    pending = asyncio.create_task(
        harness.service._check() if scheduled else harness.service.run("main")
    )
    try:
        await asyncio.wait_for(resolving.wait(), timeout=2)
        root.parent.rename(root.parent.with_name("archived-main"))
        replacement = harness.agent(name="Replacement")
        replacement.created_at = "2026-10-22T00:00:00.000000Z"
        harness.agents["main"] = replacement
        harness.authoring.create(root, "new", _document("new"), writer=_HUMAN)
    finally:
        proceed.set()
    if scheduled:
        await pending
    else:
        with pytest.raises(AgentNotFoundError):
            await pending
    await harness.service.aclose()
    assert (root / "new" / "SKILL.md").is_file()
    assert not (root.parent / "librarian.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["interrupted", "failed"])
async def test_a_stopped_pass_keeps_aging_changes(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    root = harness.home("main")
    harness.authoring.create(root, "old", _document("old"), writer=_HUMAN)
    harness.settings["consolidate"] = False
    archived = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original_delete = harness.authoring.delete
    original_history = harness.authoring.history

    def history(*args: Any, **kwargs: Any) -> Any:
        if outcome == "failed" and not (root / "old").exists():
            raise OSError("The post-archive scan failed")
        return original_history(*args, **kwargs)

    def delete(*args: Any, **kwargs: Any) -> Any:
        result = original_delete(*args, **kwargs)
        loop.call_soon_threadsafe(archived.set)
        assert release.wait(timeout=5)
        return result

    monkeypatch.setattr(harness.authoring, "delete", delete)
    monkeypatch.setattr(harness.authoring, "history", history)
    pending = asyncio.create_task(harness.service.run("main"))
    try:
        await archived.wait()
        if outcome == "interrupted":
            harness.service.stop()
            await asyncio.sleep(0)
        assert harness.reference_lock.locked()
    finally:
        release.set()
    if outcome == "interrupted":
        await harness.service.aclose()
    await pending
    await harness.service.wait_for_pass("main")
    assert not harness.reference_lock.locked()

    status = await harness.service.status("main")
    assert not (root / "old").exists()
    assert status["last_pass"]["outcome"] == outcome
    assert status["last_pass"]["archived"] == 1
    assert [change["skill"] for change in status["changes"]] == ["old"]
    assert status["last_pass"]["archived_revisions"] == [status["changes"][0]["id"]]
    assert harness.changed == ["main"]
    assert harness.started == []
    if outcome == "failed":
        await harness.service.undo("main", status["last_pass"]["started_at"])
        assert (root / "old" / "SKILL.md").is_file()
        await harness.service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("known_to_schedule", "manual_agent"),
    [
        pytest.param(False, "main", id="first-check"),
        pytest.param(True, "main", id="due"),
        pytest.param(True, "other", id="unrelated-manual-pass"),
    ],
)
async def test_scheduled_check_keeps_a_concurrent_manual_pass(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, known_to_schedule: bool, manual_agent: str
) -> None:
    harness.settings["consolidate"] = False
    harness.authoring.create(harness.home("main"), "guide", _document("guide"), writer=_HUMAN)
    if known_to_schedule:
        harness.write_state(
            "main",
            {"first_seen_at": format_canonical_timestamp(harness.now - timedelta(days=8))},
        )
    selected, proceed = asyncio.Event(), asyncio.Event()
    workers = librarian_module._LIBRARIAN_WORKERS

    async def hold_first_state_read(fn: Any, *args: Any, **kwargs: Any) -> Any:
        if fn == harness.service._read_state and not selected.is_set():
            state = await workers.run(fn, *args, **kwargs)
            selected.set()
            await proceed.wait()
            return state
        return await workers.run(fn, *args, **kwargs)

    monkeypatch.setattr(
        librarian_module, "_LIBRARIAN_WORKERS", SimpleNamespace(run=hold_first_state_read)
    )
    scheduled = asyncio.create_task(harness.service._check())
    try:
        await asyncio.wait_for(selected.wait(), timeout=2)
        if manual_agent == "other":
            harness.agents["other"] = harness.agent(name="Other")
            harness.authoring.create(
                harness.home("other"), "guide", _document("guide"), writer=_HUMAN
            )
        manual = await harness.run_pass(manual_agent)
        assert manual["last_pass"]["outcome"] == "completed"
    finally:
        proceed.set()
        await scheduled

    assert (await harness.service.status(manual_agent))["passes"] == manual["passes"]
    if manual_agent == "other":
        assert harness.state("main")["last_pass"]["trigger"] == "schedule"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "librarian_problem"),
    [
        pytest.param(True, None, id="scheduled"),
        pytest.param(False, None, id="schedule-off"),
        pytest.param(True, "invalid_config", id="librarian-unavailable"),
    ],
)
async def test_schedule_passes_due_idle_and_eligible_agents_once_an_hour(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    librarian_problem: str | None,
) -> None:
    harness.settings["consolidate"] = False
    harness.settings["enabled"] = enabled
    harness.librarian_problem = librarian_problem
    agent_ids = (
        "broken",
        "due",
        "due-too",
        "new",
        "busy",
        "reviewing",
        "recent",
        "interrupted",
        "empty",
        "off",
    )
    for agent_id in agent_ids:
        harness.agents[agent_id] = harness.agent()
        if agent_id != "empty":
            harness.authoring.create(
                harness.home(agent_id), "old-review", _document("old-review"), writer=_REFLECTION
            )
    harness.agents["off"] = harness.agent(librarian_enabled=False)
    del harness.agents["main"]
    harness.busy.add("busy")
    # A starting background review changes Skills too, before its Run is active.
    harness.reviewing.add("reviewing")
    # A first pass is due one interval after a check first saw the Agent.
    seen = format_canonical_timestamp(harness.now - timedelta(days=8))
    for agent_id in ("due", "due-too", "busy", "reviewing", "empty", "off"):
        harness.write_state(agent_id, {"first_seen_at": seen})
    passed = format_canonical_timestamp(harness.now - timedelta(days=1))
    recent = {
        "started_at": passed,
        "finished_at": passed,
        "trigger": "schedule",
        "consolidation": "disabled",
    }
    harness.write_state("recent", {"first_seen_at": seen, "last_pass": recent})
    # A pass that vBot stopped counts as the last pass: no retry before the interval.
    harness.write_state(
        "interrupted",
        {"first_seen_at": seen, "running_pass": {**recent, "outcome": "interrupted"}},
    )
    # A state whose next pass cannot be computed fails this Agent's check only.
    far = {**recent, "started_at": "9999-12-30T00:00:00Z", "finished_at": "9999-12-30T00:00:00Z"}
    harness.write_state("broken", {"first_seen_at": seen, "last_pass": far})
    delays: list[float] = []
    checked = asyncio.Event()

    async def wait(seconds: float) -> None:
        delays.append(seconds)
        if len(delays) > 1:
            checked.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(librarian_module, "_wait", wait)

    harness.service.start()
    try:
        await asyncio.wait_for(checked.wait(), timeout=10)
    finally:
        await harness.service.aclose()

    assert delays == [FIRST_CHECK_DELAY_SECONDS, CHECK_INTERVAL_SECONDS]
    scheduled = enabled and librarian_problem is None
    if scheduled:
        for agent_id in ("due", "due-too"):
            assert harness.state(agent_id)["last_pass"]["trigger"] == "schedule"
            assert harness.state(agent_id)["first_seen_at"] == seen
        # One check reads Skill use once for all its passes.
        assert harness.usage_reads == 1
        # A new Agent only gets seen; its first pass is one interval away.
        assert harness.state("new") == {
            "format_version": 1,
            "first_seen_at": format_canonical_timestamp(harness.now),
        }
        status = await harness.service.status("new")
        assert datetime.fromisoformat(status["next_due_at"]) == harness.now + timedelta(days=7)
        assert (status["available"], status["unscheduled_reason"]) == (True, None)
    else:
        assert not (harness.storage.data_dir / "agents" / "new" / "librarian.json").exists()
        # A pass started by hand still runs while scheduled passes are off, but none
        # runs without the Librarian.
        status = await harness.service.status("new")
        assert (status["available"], status["unscheduled_reason"], status["next_due_at"]) == (
            (True, "schedule_disabled", None)
            if librarian_problem is None
            else (False, "librarian_unavailable", None)
        )
    assert harness.changed == (["due", "due-too"] if scheduled else [])
    kept = ("broken", "new", "busy", "reviewing", "recent", "interrupted", "off")
    for agent_id in (*kept, *(() if scheduled else ("due", "due-too"))):
        assert "old-review" in harness.authoring.records(harness.home(agent_id))
    assert "last_pass" not in harness.state("empty")
    assert "last_pass" not in harness.state("busy")
    assert "last_pass" not in harness.state("reviewing")

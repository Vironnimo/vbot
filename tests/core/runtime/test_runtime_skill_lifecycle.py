"""Shared Skill writes remain attached to the lifetime of their owning Agent."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, override

import pytest

from core.computers.ssh import SshDirectory
from core.permissions import PermissionBoundary
from core.runtime.runtime import Runtime
from core.skills import _authoring_documents as authoring_module
from core.skills.authoring import HUMAN_WRITER
from core.skills.policy import SkillPackageRef
from core.tools import SKILL_MANAGE_TOOL_NAME, ToolContext
from core.utils.config import Config
from server.events import ServerEventBus
from server.rpc import agent_methods, skill_methods
from tests.core.runtime.runtime_test_support import call_rpc, write_agent_skill


async def _change_owner(state: Any, operation: str) -> Any:
    """Delete or rename the owning Agent ``main`` through its RPC handler."""
    handlers = agent_methods.method_handlers()
    if operation == "delete":
        return await call_rpc(handlers, "agent.delete", state, {"id": "main"})
    return await call_rpc(handlers, "agent.rename", state, {"id": "main", "new_id": "renamed"})


def _archived_agent_tree(runtime: Runtime) -> Path:
    """The payload tree of the one archived Agent."""
    (tree,) = (runtime.agents.data_dir / "archive" / "entries").glob("*/agent")
    return tree


@pytest.mark.asyncio
# A write that is already running serializes with each lifecycle path; a write
# after either lifecycle change finds no shared Skill, so one case covers it.
@pytest.mark.parametrize(
    ("operation", "write_first", "reload_tools"),
    [
        ("delete", True, True),
        ("rename", True, False),
        ("delete", False, False),
    ],
)
async def test_shared_write_serializes_with_owner_lifecycle(
    config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    write_first: bool,
    reload_tools: bool,
) -> None:
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    release = threading.Event()
    tasks: list[asyncio.Task[Any]] = []
    try:
        runtime.agents.create("receiver")
        root = runtime.agent_skills_dir("main")
        runtime.skill_authoring.create(
            root,
            "demo",
            "---\nname: demo\ndescription: Shared fixture\n---\nBefore\n",
            writer=HUMAN_WRITER,
        )
        runtime.skill_policy.set_shared("main", "demo", shared=True, receivers=["receiver"])
        if reload_tools:
            runtime.reload_skills()
        before = runtime.skills_for(None, "receiver")
        state = SimpleNamespace(
            runtime=runtime,
            chat_runs=runtime.chat_runs,
            agent_delete_lock=asyncio.Lock(),
            event_bus=ServerEventBus(),
        )
        context = ToolContext(
            agent_id="receiver",
            session_id="receiver-session",
            run_id="receiver-run",
            tool_call_id="write",
            tool_name=SKILL_MANAGE_TOOL_NAME,
            tool_call_index=0,
            workspace=tmp_path,
            cwd=tmp_path,
            vbot_root=tmp_path,
            data_root=tmp_path / "data",
            permissions=PermissionBoundary.UNRESTRICTED,
        )
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        entered = asyncio.Event()
        attempted = asyncio.Event()
        atomic_write = authoring_module.atomic_write_bytes

        def blocked_write(path: Path, content: bytes, **kwargs: Any) -> None:
            if path == root / "demo" / "SKILL.md":
                assert threading.get_ident() != loop_thread
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(10)
            atomic_write(path, content, **kwargs)

        def start_write() -> asyncio.Task[Any]:
            return asyncio.create_task(
                runtime.tools.dispatch(
                    context,
                    {"action": "patch", "name": "demo", "match": "Before", "content": "After"},
                    [SKILL_MANAGE_TOOL_NAME],
                )
            )

        if write_first:
            monkeypatch.setattr(authoring_module, "atomic_write_bytes", blocked_write)
            write = start_write()
            tasks.append(write)
            await asyncio.wait_for(entered.wait(), 10)
            # Observe the first AgentStore call in each lifecycle path. A
            # nonblocking probe proves contention without sleeping or blocking
            # the test loop on a lock that the loop must release.
            method_name = "personal_roster" if operation == "delete" else "rename"
            original = getattr(runtime.agents, method_name)

            def observe_lifecycle(*args: Any, **kwargs: Any) -> Any:
                assert threading.get_ident() != loop_thread
                acquired = runtime.agents._write_lock.acquire(blocking=False)
                if acquired:
                    runtime.agents._write_lock.release()
                loop.call_soon_threadsafe(attempted.set)
                assert not acquired
                return original(*args, **kwargs)

            monkeypatch.setattr(runtime.agents, method_name, observe_lifecycle)
            change = asyncio.create_task(_change_owner(state, operation))
            tasks.append(change)
            await asyncio.wait_for(attempted.wait(), 10)
            assert not change.done()
            monkeypatch.setattr(runtime.agents, method_name, original)
            release.set()
            assert (await write)["ok"] is True
            await change
        else:
            await _change_owner(state, operation)
            result = await start_write()
            assert result["ok"] is False

        assert not (runtime.agents.data_dir / "agents" / "main").exists()
        destination = (
            _archived_agent_tree(runtime) / "skills"
            if operation == "delete"
            else runtime.agent_skills_dir("renamed")
        )
        assert (
            (destination / "demo" / "SKILL.md")
            .read_text(encoding="utf-8")
            .endswith("After\n" if write_first else "Before\n")
        )
        assert runtime.skills_for(None, "receiver") is not before
        receiver_names = {skill.name for skill in runtime.skills_for(None, "receiver").list_all()}
        assert ("demo" in receiver_names) == (operation == "rename")
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runtime.aclose()


@pytest.mark.asyncio
async def test_private_skill_disable_finishes_before_owner_rename(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    release = threading.Event()
    entered = asyncio.Event()
    rename_waiting = asyncio.Event()
    tasks: list[asyncio.Task[Any]] = []

    class ReferenceLock(asyncio.Lock):
        @override
        async def acquire(self) -> Literal[True]:
            if entered.is_set():
                # The rename must wait for lookup, persistence and publication
                # of the disable that already selected the old package id.
                assert self.locked()
                rename_waiting.set()
            return await super().acquire()

    try:
        write_agent_skill(runtime.storage.data_dir, "main", "demo", "Private fixture")
        entry = next(item for item in runtime.skill_inventory()["skills"] if item["name"] == "demo")
        state = SimpleNamespace(
            runtime=runtime,
            chat_runs=runtime.chat_runs,
            agent_delete_lock=ReferenceLock(),
            event_bus=ServerEventBus(),
        )
        loop = asyncio.get_running_loop()
        persist = runtime.skill_policy.set_package_disabled

        def paused_disable(ref: SkillPackageRef, *, disabled: bool) -> Any:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(2)
            return persist(ref, disabled=disabled)

        monkeypatch.setattr(runtime.skill_policy, "set_package_disabled", paused_disable)
        disable = asyncio.create_task(
            call_rpc(
                skill_methods.method_handlers(),
                "skill.set_disabled",
                state,
                {"id": entry["id"], "disabled": True},
            )
        )
        tasks.append(disable)
        await asyncio.wait_for(entered.wait(), 2)
        rename = asyncio.create_task(_change_owner(state, "rename"))
        tasks.append(rename)
        await asyncio.wait_for(rename_waiting.wait(), 2)
        assert not rename.done()
        release.set()
        await asyncio.gather(*tasks)

        assert runtime.skill_policy.load().disabled_packages == {
            SkillPackageRef("agent", "demo", "renamed")
        }
        assert "demo" not in {
            skill.name for skill in runtime.skills_for(None, "renamed").list_all()
        }
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "admitted"), [("delete", True), ("rename", True), ("delete", False)]
)
async def test_lifecycle_cancellation_preserves_admission_and_invalidation(
    config: Config, monkeypatch: pytest.MonkeyPatch, operation: str, admitted: bool
) -> None:
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    release = threading.Event()
    task: asyncio.Task[Any] | None = None
    reference_lock = asyncio.Lock()
    try:
        runtime.agents.create("receiver")
        root = runtime.agent_skills_dir("main")
        runtime.skill_authoring.create(root, "demo", "Before", writer=HUMAN_WRITER)
        runtime.skill_policy.set_shared("main", "demo", shared=True, receivers=["receiver"])
        before = runtime.skills_for(None, "receiver")
        state = SimpleNamespace(
            runtime=runtime, chat_runs=runtime.chat_runs, agent_delete_lock=reference_lock
        )
        published: list[str] = []
        monkeypatch.setattr(
            agent_methods,
            "publish_resource_changed",
            lambda _state, kind, **_kwargs: published.append(kind),
        )
        loop = asyncio.get_running_loop()
        committed = asyncio.Event()
        # The archive commits before the archived id leaves the delegation lists.
        method_name = "remove_delegation_grants" if operation == "delete" else operation
        original = getattr(runtime.agents, method_name)

        def paused_after_commit(*args: Any, **kwargs: Any) -> Any:
            result = original(*args, **kwargs)
            loop.call_soon_threadsafe(committed.set)
            assert release.wait(10)
            return result

        monkeypatch.setattr(runtime.agents, method_name, paused_after_commit)
        if not admitted:
            await reference_lock.acquire()

        task = asyncio.create_task(_change_owner(state, operation))
        if admitted:
            await asyncio.wait_for(committed.wait(), 10)
        else:
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        if admitted:
            assert not task.done()
            assert reference_lock.locked()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        if admitted:
            assert not reference_lock.locked()
            assert not runtime.agents.exists("main")
            assert runtime.skills_for(None, "receiver") is not before
            assert "agents" in published
        else:
            assert runtime.agents.exists("main")
            assert not committed.is_set()
            assert published == []
    finally:
        release.set()
        if reference_lock.locked() and not admitted:
            reference_lock.release()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["disable", "edit", "rename", "project"])
async def test_merge_keeps_its_access_check_with_deletion(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    # This concurrency contract uses only the two private Skills below. Loading
    # the shipped Model catalogs and Skill trees adds unrelated work under load.
    config._data["RESOURCES_PATH"] = str(tmp_path / "resources")
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    release = threading.Event()
    tasks: list[asyncio.Task[Any]] = []
    try:
        data = runtime.storage.data_dir
        write_agent_skill(data, "main", "deploy-web", "Old playbook.")
        target = write_agent_skill(data, "main", "deploy", "Successor.") / "SKILL.md"
        runtime.projects.create("p", "P", tmp_path / "repo")
        context = ToolContext(
            agent_id="main",
            session_id="merge",
            run_id="merge",
            tool_call_id="merge",
            tool_name=SKILL_MANAGE_TOOL_NAME,
            tool_call_index=0,
            workspace=tmp_path,
            cwd=tmp_path,
            vbot_root=tmp_path,
            data_root=data,
            permissions=PermissionBoundary.UNRESTRICTED,
        )
        if operation == "project":
            runtime.projects.update("p", ssh_directory=SshDirectory("offline", "/repo"))
            write_agent_skill(data, "main", "private-draft", "Draft.")
            with monkeypatch.context() as no_remote:
                no_remote.setattr(
                    SshDirectory, "sftp", lambda *_: pytest.fail("unexpected SSH connection")
                )
                merged = await runtime.tools.dispatch(
                    context,
                    {"action": "delete", "name": "private-draft", "absorbed_into": "deploy"},
                    [SKILL_MANAGE_TOOL_NAME],
                )
            assert merged["ok"] is True
            assert not (runtime.agent_skills_dir("main") / "private-draft").exists()
            runtime.projects.update("p", cwd=tmp_path / "repo")
        loop = asyncio.get_running_loop()
        prepared = asyncio.Event()
        attempted = asyncio.Event()
        skills = runtime._skill_operations()
        prepare = skills.prepare_skill_merge

        def pause_after_check(owner: str, name: str, successor: str) -> tuple[str, ...]:
            permitted = prepare(owner, name, successor)
            loop.call_soon_threadsafe(prepared.set)
            assert release.wait(10)
            return permitted

        monkeypatch.setattr(skills, "prepare_skill_merge", pause_after_check)
        write = asyncio.create_task(
            runtime.tools.dispatch(
                context,
                {"action": "delete", "name": "deploy-web", "absorbed_into": "deploy"},
                [SKILL_MANAGE_TOOL_NAME],
            )
        )
        tasks.append(write)
        await asyncio.wait_for(prepared.wait(), 10)

        def change() -> None:
            lock = {
                "disable": runtime.skill_policy._lock,
                "edit": runtime.skill_authoring._write_lock,
                "rename": runtime.agents._write_lock,
                "project": runtime.projects._write_lock,
            }[operation]
            acquired = lock.acquire(blocking=False)
            if acquired:
                lock.release()
            loop.call_soon_threadsafe(attempted.set)
            assert not acquired
            if operation == "disable":
                runtime.skill_policy.set_package_disabled(
                    SkillPackageRef("agent", "deploy", "main"), disabled=True
                )
            elif operation == "edit":
                runtime.skill_authoring.edit(
                    target.parent.parent,
                    "deploy",
                    target.read_text(encoding="utf-8").replace("Successor.", "Updated successor."),
                    writer=HUMAN_WRITER,
                )
            elif operation == "rename":
                runtime.agents.rename("main", "renamed")
            else:
                runtime.projects.update("p", skills_project_disabled=["deploy-web"])

        concurrent = asyncio.create_task(asyncio.to_thread(change))
        tasks.append(concurrent)
        await asyncio.wait_for(attempted.wait(), 10)
        assert not concurrent.done()
        release.set()
        assert (await write)["ok"] is True
        await concurrent
        owner = "renamed" if operation == "rename" else "main"
        home = runtime.agent_skills_dir(owner)
        assert not (home / "deploy-web").exists()
        assert runtime.skill_authoring.archived_skill(home, "deploy-web") is not None
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runtime.aclose()

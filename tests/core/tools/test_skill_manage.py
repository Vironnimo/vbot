"""Tests for direct vBot Skill authoring through ``skill_manage``."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any, cast

import pytest

from core.permissions import BoundaryContext, PermissionBoundary, normalize_permission_rules
from core.providers.tool_schema import render_tool_definitions
from core.runs import RunKind
from core.skills import _history as skill_history_module
from core.skills import authoring as skill_authoring_module
from core.skills.authoring import (
    HUMAN_WRITER,
    SkillAuthoringService,
    SkillReference,
    SkillWriter,
)
from core.skills.skills import SkillRegistry, find_skill_package_dir
from core.tools import (
    SKILL_MANAGE_TOOL_NAME,
    SKILL_MANAGE_TOOL_PARAMETERS,
    ToolContext,
    ToolRegistry,
    definition_change_announced,
    register_skill_manage_tool,
    tool_failure,
    tool_failure_for_exception,
)
from core.tools.tools import run_tool_worker


def _skill_md(
    name: str = "demo",
    description: str = "Use when demoing.",
    body: str = "# Demo\n",
) -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n{body}"


def _context(
    agent_id: str,
    root: Path,
    run_kind: RunKind | None = None,
    skill_agent_id: str | None = None,
    permissions: PermissionBoundary = PermissionBoundary.UNRESTRICTED,
) -> ToolContext:
    return ToolContext(
        agent_id=agent_id,
        skill_agent_id=skill_agent_id,
        session_id="session-one",
        run_id="run-one",
        tool_call_id="call-one",
        tool_name=SKILL_MANAGE_TOOL_NAME,
        tool_call_index=0,
        workspace=root,
        vbot_root=root,
        data_root=root,
        cwd=root,
        run_kind=run_kind,
        permissions=permissions,
    )


class _Harness:
    """The Tool for the caller ``main``; ``owner`` can share Skills with it."""

    def __init__(self, tmp_path: Path, scopes: dict[str, str] | None = None) -> None:
        self.root = tmp_path
        self.invalidated: list[str | None] = []
        # One entry per reported change, after its invalidation.
        self.changes: list[list[str | None]] = []
        # Names the Agent ``owner`` shares with every other Agent.
        self.shared: set[str] = set()
        # When each Run started, by Run id.
        self.run_started: dict[str, str] = {}
        self.subject_created_at: dict[str, str] = {}
        # What names a Skill a merge deletes, which of it cannot move, and each
        # merge: owner, Skill, absorbing Skill and whether the delete succeeded.
        self.references: tuple[SkillReference, ...] = ()
        self.unmovable: set[SkillReference] = set()
        self.merges: list[tuple[str, str, str | None, bool]] = []
        # How often a global change reloaded the global Skills.
        self.global_reloads = 0
        self.tools = ToolRegistry()
        self.authoring = SkillAuthoringService(protected_roots=[tmp_path / "resources" / "skills"])
        register_skill_manage_tool(
            self.tools,
            self.authoring,
            self.home,
            self.invalidated.append,
            lambda agent_id, name: (
                self.home("owner") if agent_id != "owner" and name in self.shared else None
            ),
            lambda agent_id, name, _project_id: (
                "own"
                if find_skill_package_dir(self.home(agent_id), name) is not None
                else (scopes or {}).get(name, "shared" if name in self.shared else None)
            ),
            on_changed=lambda: self.changes.append(list(self.invalidated)),
            resolve_subject_created_at=self.subject_created_at.get,
            run_started_at=self.run_started.get,
            follow_merge=self.follow_merge,
            resolve_global_skills_dir=lambda: self.global_home,
            publish_skill=lambda agent_id, name, writer: self.authoring.publish(
                self.home(agent_id), self.global_home, name, writer=writer
            ),
            refresh_global_skills=self.reload_global,
        )

    @property
    def global_home(self) -> Path:
        return self.root / "skills"

    async def reload_global(self) -> None:
        self.global_reloads += 1

    async def follow_merge(
        self,
        owner_id: str,
        name: str,
        target: str | None,
        delete: Callable[[tuple[SkillReference, ...]], bool],
    ) -> tuple[SkillReference, ...]:
        deleted = await run_tool_worker(delete, self.references)
        self.merges.append((owner_id, name, target, deleted))
        if not deleted:
            return ()
        return tuple(reference for reference in self.references if reference in self.unmovable)

    def home(self, agent_id: str) -> Path:
        return self.root / "agents" / agent_id / "skills"

    def document(self, name: str = "demo", agent_id: str = "main") -> Path:
        return self.home(agent_id) / name / "SKILL.md"

    def run(
        self,
        arguments: dict[str, object],
        agent_id: str = "main",
        run_kind: RunKind | None = None,
        skill_agent_id: str | None = None,
        permissions: PermissionBoundary = PermissionBoundary.UNRESTRICTED,
    ) -> dict[str, Any]:
        """Call the Tool as ``agent_id``; ``skill_agent_id`` binds a Librarian Session."""
        context = _context(agent_id, self.root, run_kind, skill_agent_id, permissions)
        try:
            result = cast(
                dict[str, Any],
                asyncio.run(self.tools.dispatch(context, arguments, [SKILL_MANAGE_TOOL_NAME])),
            )
        except Exception as error:
            # The executor reports a call that raised the same way.
            result = tool_failure_for_exception(SKILL_MANAGE_TOOL_NAME, error)
        # What the user sees of the latest call.
        self.details = self.tools.display_for_call(
            SKILL_MANAGE_TOOL_NAME, arguments, context=context, result=result
        )["details"]
        return result

    def changed_files(self) -> list[tuple[str, str, int, int]]:
        """The latest call's changed files: path, change, added and removed lines."""
        return [
            (change["path"], change["change"], change["added"], change["removed"])
            for block in self.details
            if block["type"] == "file_changes"
            for change in block["files"]
        ]

    def create(self, *, name: str = "demo", content: str | None = None) -> dict[str, Any]:
        return self.run(
            {
                "action": "create",
                "name": name,
                "content": content if content is not None else _skill_md(name=name),
            }
        )

    def share(self, name: str = "deploy") -> Path:
        document = self.document(name, "owner")
        document.parent.mkdir(parents=True)
        document.write_text(_skill_md(name, "Ship it.", "# Shared\n"), encoding="utf-8")
        self.shared.add(name)
        return document


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_admitted_write_runs_off_loop_and_settles_before_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    service = SkillAuthoringService()
    registry = ToolRegistry()
    entered = asyncio.Event()
    release = threading.Event()
    invalidated: list[str | None] = []
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    create = service.create
    guarded = False
    subject_created_at = "2026-10-29T12:00:00.000000Z"

    @contextmanager
    def lifecycle_guard() -> Iterator[None]:
        nonlocal guarded
        guarded = True
        try:
            yield
        finally:
            guarded = False

    def creation_identity(agent_id: str) -> str:
        assert guarded and agent_id == "main"
        assert threading.get_ident() != loop_thread
        return subject_created_at

    def blocked_create(*args: Any, **kwargs: Any) -> Any:
        loop.call_soon_threadsafe(entered.set)
        assert threading.get_ident() != loop_thread
        assert release.wait(5)
        return create(*args, **kwargs)

    monkeypatch.setattr(service, "create", blocked_create)
    home = tmp_path / "skills"
    register_skill_manage_tool(
        registry,
        service,
        lambda _: home,
        invalidated.append,
        lifecycle_guard=lifecycle_guard,
        resolve_subject_created_at=creation_identity,
    )
    task = asyncio.create_task(
        registry.dispatch(
            _context("main", tmp_path),
            {"action": "create", "name": "demo", "content": _skill_md()},
            [SKILL_MANAGE_TOOL_NAME],
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert not task.done()
        assert not (home / "demo").exists()
        assert invalidated == []
        if cancel:
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task)["ok"] is True
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert SkillRegistry.load(home).get("demo") is not None
    assert invalidated == ["main"]


def test_provider_schema_is_flat_and_hermes_shaped(tmp_path: Path) -> None:
    tools = _Harness(tmp_path).tools
    definitions = tools.provider_definitions([SKILL_MANAGE_TOOL_NAME])
    parameters = cast(dict[str, Any], definitions[0]["parameters"])

    assert parameters == SKILL_MANAGE_TOOL_PARAMETERS
    assert parameters["type"] == "object"
    assert "oneOf" not in parameters
    assert "additionalProperties" not in parameters
    properties = parameters["properties"]
    assert set(properties) == {
        "action",
        "name",
        "content",
        "old_string",
        "new_string",
        "replace_all",
        "file_path",
        "absorbed_into",
    }
    assert properties["action"]["enum"] == [
        "create",
        "edit",
        "patch",
        "write_file",
        "remove_file",
        "delete",
        "publish",
    ]
    assert parameters["required"] == ["action", "name"]
    pinned = deepcopy(definitions[0])
    del pinned["parameters"]["properties"]["absorbed_into"]
    assert definition_change_announced(
        tools.get(SKILL_MANAGE_TOOL_NAME).announce_changes, pinned, definitions[0]
    )
    assert "default" not in str(parameters)
    assert all(
        isinstance(property_schema.get("description"), str) and property_schema["description"]
        for property_schema in properties.values()
    )
    assert "draft_id" not in str(parameters)
    assert "source_path" not in str(parameters)
    assert "executable" not in str(parameters)
    [rendered] = render_tool_definitions(definitions, profile="omit_strict")
    assert rendered["parameters"] == SKILL_MANAGE_TOOL_PARAMETERS


def test_create_is_immediately_live_and_invalidates(tmp_path: Path, caplog: Any) -> None:
    harness = _Harness(tmp_path)

    with caplog.at_level(logging.INFO, logger="vbot.tools.skill_manage"):
        result = harness.create(content=_skill_md(body="private body"))

    assert result["ok"] is True
    assert result["data"] == {"content": "Created Skill 'demo'."}
    assert harness.document().is_file()
    assert SkillRegistry.load(harness.home("main")).get("demo").description == "Use when demoing."
    assert harness.invalidated == ["main"]
    # The change is reported once, after the caches it affects were invalidated.
    assert harness.changes == [["main"]]
    assert "action=create" in caplog.text
    assert "private body" not in caplog.text
    lines = len(harness.document().read_text(encoding="utf-8").splitlines())
    assert harness.changed_files() == [("SKILL.md", "created", lines, 0)]
    assert str(harness.home("main")) not in str(result)


_STAMPED_HEAD = (
    "---\nname: demo\ndescription: Use when demoing.\nmetadata:\n  vbot:\n"
    "    author: agent\n---\n\n"
)
_CREATED = _STAMPED_HEAD.encode() + b"# Demo\n"


@pytest.mark.parametrize(
    ("content", "description"),
    [
        ("# Demo\n", "Use when demoing."),
        ("---\nname: demo\n---\n\n# Demo\n", "Use when demoing."),
        ("---\ndescription: Use when demoing.\n---\n\n# Demo\n", None),
        (
            "\n```markdown\n---\nname: demo\ndescription: Use when demoing.\n---\n\n# Demo\n```\n",
            None,
        ),
    ],
)
def test_create_completes_the_front_matter_and_writes_lf(
    tmp_path: Path, content: str, description: str | None
) -> None:
    harness = _Harness(tmp_path)
    arguments: dict[str, object] = {"action": "create", "name": "demo", "content": content}
    if description is not None:
        arguments["description"] = description

    result = harness.run(arguments)

    assert result["data"] == {"content": "Created Skill 'demo'."}
    assert harness.document().read_bytes() == _CREATED


def test_own_scope_is_accepted_and_category_is_noted(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)

    result = harness.run(
        {
            "action": "create",
            "name": "demo",
            "content": _skill_md(),
            "scope": "private",
            "category": "devops",
        }
    )

    assert result["data"] == {
        "content": "Created Skill 'demo'.\nNote: category is not used; Skills have no categories."
    }


@pytest.mark.parametrize("content", ["---\nname: demo\n---\n\nbody\n", "# Demo\n\nbody\n"])
def test_missing_description_is_refused_with_the_header(tmp_path: Path, content: str) -> None:
    harness = _Harness(tmp_path)

    result = harness.create(content=content)

    assert result["ok"] is False
    message = result["error"]["message"]
    assert "---\nname: demo\ndescription: <what it covers and when to load it>\n---" in message
    assert not harness.home("main").exists()
    assert harness.invalidated == []
    assert harness.changes == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "create", "name": "empty", "content": "", "description": "Examples."},
        {"action": "edit", "content": _skill_md(body=" \n")},
        {"action": "patch", "old_string": "# Demo", "new_string": ""},
        {"action": "patch", "old_string": "---\n\n# Demo", "new_string": "# Demo"},
        {"action": "patch", "old_string": "description: Use when demoing.\n", "new_string": ""},
        {"action": "patch", "old_string": "name: demo\n", "new_string": ""},
        {"action": "patch", "old_string": "name: demo", "new_string": "name: other"},
    ],
)
def test_authored_skill_keeps_its_header_and_instructions(
    tmp_path: Path, arguments: dict[str, str]
) -> None:
    harness, skill_file = _patch_harness(tmp_path, body="# Demo\n")
    before = skill_file.read_bytes()
    result = harness.run({"name": "demo", **arguments})
    assert result["error"]["code"] == "invalid_arguments"
    assert skill_file.read_bytes() == before
    assert not harness.document("empty").exists()
    assert not harness.invalidated


# --- Background reviews -----------------------------------------------------


@pytest.mark.parametrize(
    ("setup", "arguments", "code", "message"),
    [
        pytest.param(
            "pinned",
            {"action": "edit", "name": "demo", "content": _skill_md(body="# New\n")},
            "skill_protected",
            "Skill 'demo' is pinned by the user, so you cannot change it; nothing changed. "
            "Leave it as it is and name the needed change in your reply.",
            id="pinned-skill",
        ),
        pytest.param(
            "pinned",
            {
                "action": "create",
                "name": "demo",
                "file_path": "references/new.md",
                "content": "New.",
            },
            "skill_protected",
            "Skill 'demo' is pinned by the user, so you cannot change it; nothing changed. "
            "Leave it as it is and name the needed change in your reply.",
            id="pinned-support-file-create",
        ),
        # Without its history, whether the user pinned the Skill is unknown.
        pytest.param(
            "unreadable",
            {"action": "patch", "name": "demo", "old_string": "# Demo", "new_string": "# New"},
            "skill_protected",
            "The history of Skill 'demo' cannot be read, so whether the user pinned it is "
            "unknown and you cannot change it; nothing changed. Leave it as it is and name "
            "the needed change in your reply.",
            id="unreadable-history",
        ),
    ],
)
def test_background_reviews_refuse_skills_they_may_not_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setup: str,
    arguments: dict[str, object],
    code: str,
    message: str,
) -> None:
    harness = _Harness(tmp_path)
    home = harness.home("main")
    harness.create()
    if setup == "pinned":
        harness.authoring.set_pinned(home, "demo", True, writer=HUMAN_WRITER)
    if setup == "unreadable":

        def unreadable(*_args: object, **_kwargs: object) -> None:
            raise OSError("history locked")

        monkeypatch.setattr(skill_history_module.SkillHistory, "observe", unreadable)
    before = {path: path.read_bytes() for path in tmp_path.rglob("SKILL.md")}

    result = harness.run(arguments, run_kind=RunKind.SKILL_REFLECTION)
    # The Librarian too, also while the user talks with it in its Session.
    in_librarian_session = harness.run(
        arguments, agent_id="librarian", run_kind=RunKind.USER, skill_agent_id="main"
    )

    assert result == in_librarian_session == tool_failure(code, message, retryable=False)
    assert {path: path.read_bytes() for path in tmp_path.rglob("SKILL.md")} == before
    # An attended Run is not limited by pins.
    if setup == "pinned":
        assert harness.run(arguments)["ok"] is True


# A Librarian writes under its own actor, in its passes and in every Session bound
# to the Agent whose Skills it maintains (the caller ``librarian`` there works on
# the Skills of ``main``); every other background kind is a review.
@pytest.mark.parametrize(
    ("caller", "review", "actor"),
    [
        pytest.param("main", RunKind.REFLECTION, "reflection", id="reflection"),
        pytest.param("main", RunKind.LIBRARIAN, "librarian", id="librarian-pass"),
        pytest.param("librarian", RunKind.LIBRARIAN, "librarian", id="librarian-session-pass"),
        pytest.param("librarian", RunKind.USER, "librarian", id="librarian-session-user"),
    ],
)
def test_background_reviews_change_and_merge_unpinned_skills(
    tmp_path: Path, caller: str, review: RunKind, actor: str
) -> None:
    harness = _Harness(tmp_path)
    harness.subject_created_at.update(
        main="2026-10-29T12:00:00.000000Z",
        owner="2026-10-29T13:00:00.000000Z",
        librarian="2026-10-29T14:00:00.000000Z",
    )
    harness.create(name="old")
    # Who created a Skill does not limit background writers, nor does sharing it.
    harness.authoring.create(
        harness.home("main"), "manual", _skill_md("manual"), writer=HUMAN_WRITER
    )
    harness.share()
    subject = "main" if caller == "librarian" else None

    def run(arguments: dict[str, object]) -> dict[str, Any]:
        return harness.run(arguments, caller, review, skill_agent_id=subject)

    created = run({"action": "create", "name": "new", "content": _skill_md("new")})
    patched = run(
        {"action": "patch", "name": "new", "old_string": "# Demo", "new_string": "# Merged"}
    )
    deleted = run({"action": "delete", "name": "old", "absorbed_into": "new"})
    user_skill = run(
        {"action": "patch", "name": "manual", "old_string": "# Demo", "new_string": "# Kept"}
    )
    # A Skill another Agent shares with this one is changed in its owner's package.
    shared_skill = run(
        {"action": "patch", "name": "deploy", "old_string": "# Shared", "new_string": "# Co"}
    )

    assert all(result["ok"] for result in (created, patched, deleted, user_skill, shared_skill))
    assert "# Co" in harness.document("deploy", "owner").read_text(encoding="utf-8")
    assert not harness.home("librarian").exists()
    assert harness.invalidated[:2] == ["main", "main"]
    assert harness.merges == [("main", "old", "new", True)]
    home = harness.home("main")
    record = harness.authoring.record(home, "new")
    assert record is not None and record.origin == actor
    [archived] = harness.authoring.archived(home)
    assert (archived.reason, archived.absorbed_into, archived.archived_by) == (
        "absorbed",
        "new",
        actor,
    )
    revision = harness.authoring.history(home, "new")[0]
    assert (revision.actor, revision.run_kind, revision.session_id) == (
        actor,
        review.value,
        "session-one",
    )
    shared_revision = harness.authoring.history(harness.home("owner"), "deploy")[0]
    for recorded in (revision, shared_revision):
        assert recorded.subject_created_at == harness.subject_created_at["main"]


def test_a_librarian_pass_reads_a_skill_again_that_changed_after_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _Harness(tmp_path)
    home = harness.home("main")
    clock = (f"2026-01-{day:02d}T00:00:00.000000Z" for day in range(1, 29))
    monkeypatch.setattr(skill_history_module, "utc_now_timestamp", lambda: next(clock))
    chat = SkillWriter(actor="agent", run_id="run-chat")
    harness.authoring.create(home, "notes", _skill_md("notes"), writer=chat)
    harness.authoring.create(home, "guide", _skill_md("guide"), writer=chat)
    # The pass ("run-one") starts; then a review teaches "notes" a lesson.
    harness.run_started["run-one"] = next(clock)
    review = SkillWriter(actor="reflection", run_id="run-review", run_kind="reflection")
    harness.authoring.edit(home, "notes", _skill_md("notes", body="# Lesson\n"), writer=review)
    merge: dict[str, object] = {"action": "delete", "name": "notes", "absorbed_into": "guide"}

    refused = harness.run(merge, run_kind=RunKind.LIBRARIAN)

    assert refused["error"]["code"] == "skill_changed"
    assert "outside this pass" in refused["error"]["message"]
    assert "with skill" not in refused["error"]["message"]
    assert "notes" in harness.authoring.records(home)
    # The pass's own changes and changes before it started are not refused.
    for old, new in (("# Demo", "# All"), ("# All", "# Both")):
        patch: dict[str, object] = {
            "action": "patch",
            "name": "guide",
            "old_string": old,
            "new_string": new,
        }
        assert harness.run(patch, run_kind=RunKind.LIBRARIAN)["ok"] is True
    # Each outside change is reported once: the pass that read "notes" again goes on.
    assert harness.run(merge, run_kind=RunKind.LIBRARIAN)["ok"] is True

    # A person's change that arrives once the pass checked "guide" waits for the
    # pass's write and lands after it, instead of being overwritten by it.
    person = threading.Thread(
        target=harness.authoring.edit,
        args=(home, "guide", _skill_md("guide", body="# Person\n")),
        kwargs={"writer": HUMAN_WRITER},
    )
    history = harness.authoring.history

    def checked(*args: Any, **kwargs: Any) -> Any:
        revisions = history(*args, **kwargs)
        if person.ident is None:
            person.start()
            person.join(timeout=0.2)
        return revisions

    monkeypatch.setattr(harness.authoring, "history", checked)
    edit: dict[str, object] = {
        "action": "edit",
        "name": "guide",
        "content": _skill_md("guide", body="# Pass\n"),
    }
    assert harness.run(edit, run_kind=RunKind.LIBRARIAN)["ok"] is True
    person.join()
    assert "# Person" in harness.document("guide").read_text(encoding="utf-8")
    assert [revision.actor for revision in history(home, "guide", limit=2)] == [
        "human",
        "librarian",
    ]


# --- Patch tolerance --------------------------------------------------------

_PATCH_BODY = (
    '# Demo\n\n1. Run `pytest`.\n2. Tag the release: "v1".\n\n## Pitfalls\n\n'
    "- Never deploy on Fridays.\n- Check the Friday calendar.\n\n"
    "Read references/notes.md before tagging.\n"
)


def _patch_harness(tmp_path: Path, body: str = _PATCH_BODY) -> tuple[_Harness, Path]:
    harness = _Harness(tmp_path)
    assert harness.create(content=_skill_md(body=body))["ok"] is True
    harness.invalidated.clear()
    return harness, harness.document()


def _body(skill_file: Path) -> str:
    text = skill_file.read_bytes().decode("utf-8")
    assert text.startswith(_STAMPED_HEAD)
    return text[len(_STAMPED_HEAD) :]


_MESSAGE_HEADER = "---\nname: new\ndescription: <what it covers and when to load it>\n---"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        pytest.param(
            {"action": "create", "name": "new"},
            "create needs content. SKILL.md starts with front matter holding name and a "
            f"description of when to load the Skill, then the instructions:\n{_MESSAGE_HEADER}"
            "\n\n<instructions>",
            id="create-without-content",
        ),
        pytest.param(
            {
                "action": "create",
                "name": "new",
                "content": _skill_md(name="new"),
                "description": "Something else.",
            },
            "description differs from the description in the front matter; give it once.",
            id="create-with-two-descriptions",
        ),
        pytest.param(
            {"action": "change", "content": _skill_md(), "description": "Something else."},
            "description differs from the description in the front matter; give it once.",
            id="change-with-two-descriptions",
        ),
        pytest.param(
            {"action": "create", "name": "new", "content": _skill_md(name="other")},
            "The front matter names 'other' but name is 'new'; use the same name in both.",
            id="create-with-two-names",
        ),
        pytest.param(
            {
                "action": "create",
                "name": "new",
                "content": _skill_md(name="new"),
                "scope": "global",
            },
            "create adds one of your own Skills; nothing changed. Omit scope to create it, and "
            "use action publish to make one of your own Skills global.",
            id="global-scope",
        ),
        pytest.param(
            {"action": "patch", "match": "x", "content": "y", "scope": "project"},
            "Unknown scope 'project'",
            id="project-scope",
        ),
        pytest.param(
            {"action": "publish", "file_path": "references/notes.md"},
            "publish makes the whole Skill global and takes no file_path or text. Omit them, "
            "and change the Skill with edit or patch first if it needs a change.",
            id="publish-with-a-file",
        ),
        pytest.param(
            {"action": "delete", "content": _skill_md()},
            "delete removes the whole Skill and takes no text. Use edit or patch to change it "
            "instead.",
            id="delete-with-text",
        ),
        pytest.param(
            {"action": "delete", "file_path": "references/notes.md"},
            "delete removes the whole Skill. To remove one file, use action remove_file with "
            'file_path "references/notes.md"; omit file_path to delete the Skill.',
            id="delete-one-file",
        ),
        pytest.param(
            {"action": "remove_file", "file_path": "SKILL.md"},
            "SKILL.md cannot be removed on its own; action delete removes the whole Skill.",
            id="remove-document",
        ),
        pytest.param(
            {
                "action": "write_file",
                "file_path": "references/notes.md",
                "old_string": "a",
                "content": "b",
            },
            "write_file replaces the whole file and takes no old_string. Use action patch with "
            'file_path "references/notes.md", old_string and new_string to change one passage, '
            "or omit old_string to write the complete file.",
            id="write-file-with-old-string",
        ),
        pytest.param(
            {
                "action": "patch",
                "description": "New.",
                "old_string": "# Demo",
                "new_string": "# New",
            },
            "Nothing changed. description differs from the description SKILL.md "
            "would have after this patch. Omit description, or make it match the "
            "patched document.",
            id="patch-description",
        ),
        pytest.param(
            {"action": "patch", "old_string": "- Never deploy on Fridays.", "new_string": "A"}
            | {"content": "B"},
            'new_string is "A" and content is "B"',
            id="patch-with-two-texts",
        ),
        pytest.param(
            {"action": "patch", "new_string": _skill_md(body="# New\n")},
            "patch needs old_string, the exact current text to replace. To replace the "
            "complete SKILL.md, use action edit with the same text as content.",
            id="patch-with-a-document",
        ),
        pytest.param(
            {"action": "patch", "new_string": "# New"},
            "patch needs old_string",
            id="patch-without-old-string",
        ),
        pytest.param(
            {"action": "edit", "old_string": "# Demo", "content": _skill_md(body="# New\n")},
            "edit replaces the complete SKILL.md and takes no old_string. Omit old_string to "
            "replace the whole file, or use action patch with old_string and new_string to "
            "change one passage.",
            id="edit-with-old-string",
        ),
    ],
)
def test_calls_that_cannot_apply_as_given_are_refused_before_writing(
    tmp_path: Path, arguments: dict[str, object], message: str
) -> None:
    harness, skill_file = _patch_harness(tmp_path)
    before = skill_file.read_bytes()

    result = harness.run({"name": "demo", **arguments})

    assert (result["ok"], result["error"]["code"]) == (False, "invalid_arguments")
    assert message in result["error"]["message"]
    assert skill_file.read_bytes() == before
    assert [path.name for path in harness.home("main").iterdir()] == ["demo"]
    assert [path.name for path in skill_file.parent.iterdir()] == ["SKILL.md"]
    assert harness.invalidated == []


@pytest.mark.parametrize(
    ("arguments", "named"),
    [
        (
            {"action": "write_file", "file_path": "assets/logo.png", "source_path": "logo.png"},
            "source_path",
        ),
        (
            {
                "action": "write_file",
                "file_path": "scripts/run.py",
                "content": "print('ok')\n",
                "executable": True,
            },
            "executable",
        ),
        ({"action": "begin"}, '"action" must be one of "create", "edit"'),
    ],
    ids=["binary-copy", "executable-flag", "draft-action"],
)
def test_removed_actions_and_arguments_are_rejected_by_name(
    tmp_path: Path, arguments: dict[str, object], named: str
) -> None:
    harness, skill_file = _patch_harness(tmp_path)

    result = harness.run({"name": "demo", **arguments})

    assert result["ok"] is False
    assert named in result["error"]["message"]
    assert [path.name for path in skill_file.parent.iterdir()] == ["SKILL.md"]


@pytest.mark.parametrize("action", ["patch", "write_file"])
@pytest.mark.parametrize("extra", [{}, {"content": None}, {"content": False}])
def test_content_must_be_present_and_textual(
    tmp_path: Path, action: str, extra: dict[str, object]
) -> None:
    harness, skill_path = _patch_harness(tmp_path)
    before = skill_path.read_bytes()
    fields = {"match": "Demo"} if action == "patch" else {"file_path": "assets/empty.txt"}

    result = harness.run({"action": action, "name": "demo", **fields, **extra})

    assert result["ok"] is False
    assert skill_path.read_bytes() == before
    assert not (skill_path.parent / "assets/empty.txt").exists()


@pytest.mark.parametrize("action", ["write_file", "create"])
def test_write_and_remove_support_file(tmp_path: Path, action: str) -> None:
    harness, skill_file = _patch_harness(tmp_path)
    arguments = {"action": action, "name": "demo", "file_path": "references/notes.md"}

    written = harness.run({**arguments, "content": "Useful notes\n"})
    written_files = harness.changed_files()
    harness.run({**arguments, "action": "write_file", "content": "Useful notes\nMore\n"})
    rewritten_files = harness.changed_files()
    removed = harness.run(
        {"action": "remove_file", "name": "demo", "file_path": "references/notes.md"}
    )

    assert written["ok"] is True
    assert removed["data"] == {"content": "Removed references/notes.md from Skill 'demo'."}
    # The user sees each change as a diff of the package file.
    assert written_files == [("references/notes.md", "created", 1, 0)]
    assert rewritten_files == [("references/notes.md", "updated", 1, 0)]
    assert harness.changed_files() == [("references/notes.md", "deleted", 0, 2)]
    assert not (skill_file.parent / "references").exists()
    assert harness.invalidated == ["main", "main", "main"]


@pytest.mark.parametrize(
    ("when", "existing"),
    [
        ("before", b"same\n"),
        ("before", b"different\n"),
        ("before", b""),
        ("before", None),
        ("during", b"external writer\n"),
    ],
)
def test_create_support_file_never_replaces_an_existing_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, existing: bytes | None
) -> None:
    harness, skill_file = _patch_harness(tmp_path)
    target = skill_file.parent / "references/notes.md"
    target.parent.mkdir()
    if when == "during":
        write = skill_authoring_module.atomic_write_bytes

        def external_write(path: Path, content: bytes, **kwargs: Any) -> None:
            assert existing is not None
            path.write_bytes(existing)
            write(path, content, **kwargs)

        monkeypatch.setattr(skill_authoring_module, "atomic_write_bytes", external_write)
    elif existing is None:
        target.mkdir()
    else:
        target.write_bytes(existing)
    revisions = harness.authoring.recorded_revisions(harness.home("main"))

    result = harness.run(
        {
            "action": "create",
            "name": "demo",
            "file_path": "references/notes.md",
            "content": "same\n",
        }
    )

    assert (result["ok"], result["error"]["code"]) == (False, "file_exists")
    if existing is None:
        assert target.is_dir()
    else:
        assert target.read_bytes() == existing
    assert harness.authoring.recorded_revisions(harness.home("main")) == revisions
    assert harness.invalidated == []


@pytest.mark.parametrize("existing", [False, True])
def test_write_file_preserves_intentional_empty_content(tmp_path: Path, existing: bool) -> None:
    harness, skill_file = _patch_harness(tmp_path)
    arguments = {"action": "write_file", "name": "demo", "file_path": "assets/empty.txt"}
    if existing:
        assert harness.run({**arguments, "content": "old contents"})["ok"] is True

    result = harness.run({**arguments, "content": ""})

    assert result["ok"] is True
    assert (skill_file.parent / "assets/empty.txt").read_bytes() == b""
    repeated = harness.run({**arguments, "content": ""})
    assert "already" in repeated["data"]["content"].lower()
    assert not harness.changed_files()


def test_write_file_to_skill_md_replaces_the_document(tmp_path: Path) -> None:
    harness, skill_file = _patch_harness(tmp_path)

    result = harness.run(
        {
            "action": "write_file",
            "name": "demo",
            "file_path": "SKILL.md",
            "content": _skill_md(body="# Rewritten\n"),
        }
    )

    assert result["data"] == {"content": "Replaced SKILL.md of Skill 'demo'."}
    assert _body(skill_file) == "# Rewritten\n"


def test_non_skill_file_path_is_rejected(tmp_path: Path) -> None:
    harness, skill_file = _patch_harness(tmp_path)

    result = harness.run(
        {"action": "write_file", "name": "demo", "file_path": "other/data.txt", "content": "no"}
    )

    assert result["error"]["code"] == "invalid_arguments"
    assert "other/data.txt" in result["error"]["message"]
    assert not (skill_file.parent / "other").exists()


def test_missing_and_unreadable_support_files_report_the_available_recovery(tmp_path: Path) -> None:
    harness, document = _patch_harness(tmp_path)
    package = document.parent.rename(document.parent.with_name("package"))
    path = package / "references" / "notes.md"
    path.parent.mkdir()
    path.write_bytes(b"\xff")
    patch = {"action": "patch", "name": "demo", "old_string": "old", "new_string": "new"}

    missing = harness.run({**patch, "file_path": "references/notess.md"})
    unreadable = harness.run({**patch, "file_path": "references/notes.md"})

    assert missing["error"]["code"] == unreadable["error"]["code"] == "skill_write_rejected"
    assert "references/notes.md" in missing["error"]["message"]
    assert (
        "UTF-8" in unreadable["error"]["message"] and "write_file" in unreadable["error"]["message"]
    )
    assert path.read_bytes() == b"\xff"


def test_storage_error_reports_an_unconfirmed_write_without_host_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _Harness(tmp_path)
    create = harness.authoring.create

    def failure(*args: Any, **kwargs: Any) -> None:
        create(*args, **kwargs)
        raise PermissionError(13, "localized-host-message", str(harness.document()))

    monkeypatch.setattr(harness.authoring, "create", failure)
    result = harness.create()

    assert harness.document().is_file()
    error = result["error"]
    assert error["code"] == "skill_write_error" and "unconfirmed" in error["message"]
    assert (
        "localized-host-message" not in error["message"] and str(tmp_path) not in error["message"]
    )


def test_edit_replaces_complete_skill_document(tmp_path: Path) -> None:
    harness, skill_file = _patch_harness(tmp_path)

    result = harness.run(
        {
            "action": "edit",
            "name": "demo",
            "content": _skill_md(description="Updated.", body="New body.\n"),
        }
    )

    assert result["ok"] is True
    assert harness.changed_files() == [("SKILL.md", "updated", 2, 12)]
    text = skill_file.read_text(encoding="utf-8")
    assert "description: Updated." in text
    assert "New body." in text
    repeated = harness.run({"action": "edit", "name": "demo", "content": text})
    assert "already" in repeated["data"]["content"].lower()
    assert not harness.changed_files()


@pytest.mark.parametrize("directory", ["demo", "package"])
@pytest.mark.parametrize("run_kind", ["user", "skill_reflection"])
def test_delete_archives_complete_skill_and_invalidates(
    tmp_path: Path, directory: str, run_kind: str
) -> None:
    harness, skill_file = _patch_harness(tmp_path)
    harness.run(
        {
            "action": "write_file",
            "name": "demo",
            "file_path": "references/notes.md",
            "content": "notes\n",
        }
    )
    if directory != "demo":
        destination = skill_file.parent.with_name(directory)
        skill_file.parent.rename(destination)
        skill_file = destination / "SKILL.md"
    harness.invalidated.clear()

    result = harness.run({"action": "delete", "name": "demo"}, run_kind=RunKind(run_kind))

    assert result["data"] == {
        "content": "Deleted Skill 'demo'. Its files are kept in the archive, where the user "
        "can restore it."
    }
    assert [(path, change) for path, change, _added, _removed in harness.changed_files()] == [
        ("SKILL.md", "deleted"),
        ("references/notes.md", "deleted"),
    ]
    assert not skill_file.parent.exists()
    assert harness.invalidated == ["main"]
    [archived] = harness.authoring.archived(harness.home("main"))
    assert (archived.name, archived.reason, archived.archived_by) == (
        "demo",
        "deleted",
        "agent" if run_kind == "user" else "reflection",
    )
    latest = harness.authoring.history(harness.home("main"), "demo")[0]
    assert (latest.kind, latest.session_id, latest.run_id) == ("archive", "session-one", "run-one")


@pytest.mark.parametrize("declared_name", ["demo", "other"])
def test_delete_refuses_conflicting_package_identities(tmp_path: Path, declared_name: str) -> None:
    harness, skill_file = _patch_harness(tmp_path)
    skill_file.parent.rename(skill_file.parent.with_name("package"))
    skill_file.parent.mkdir()
    skill_file.write_text(_skill_md(name=declared_name), encoding="utf-8")
    harness.invalidated.clear()
    result = harness.run({"action": "delete", "name": "demo"})
    assert result["ok"] is False
    assert result["error"]["code"] == "skill_write_rejected"
    assert "Nothing changed." in result["error"]["message"]
    assert "Ask the user" in result["error"]["message"]
    assert (skill_file.parent.with_name("package") / "SKILL.md").is_file()
    assert skill_file.is_file()
    assert harness.invalidated == []


@pytest.mark.parametrize(
    ("arguments", "code", "message"),
    [
        # What named the Skill moves to the one that absorbed it, or says it could not.
        pytest.param(
            {"action": "delete", "name": "old", "absorbed_into": " `/new` "},
            None,
            "Deleted Skill 'old'; its instructions now live in Skill 'new'. Its files are "
            "kept in the archive, where the user can restore it.\n"
            "Note: These now use Skill 'new' in place of 'old': the share with Agent 'Coder'; "
            "Bootstrap job 'Warm up'.\n"
            "Warning: These could not be changed and still name 'old', which no longer "
            "exists: Cron job 'Daily report'. Name them in your reply so the user can change "
            "them to 'new'.",
            id="absorbed",
        ),
        pytest.param(
            {"action": "delete", "name": "old", "absorbed_into": "old"},
            "invalid_arguments",
            "absorbed_into names 'old' itself; nothing changed. Name the other Skill that now "
            "holds its instructions.",
            id="itself",
        ),
        pytest.param(
            {"action": "delete", "name": "old", "absorbed_into": "missing"},
            "invalid_arguments",
            "absorbed_into names 'missing', which is not one of your own Skills; nothing "
            "changed. Name one of your own Skills that now holds the instructions of 'old'.",
            id="unknown-target",
        ),
        pytest.param(
            {"action": "edit", "name": "old", "content": _skill_md("old"), "absorbed_into": "new"},
            "invalid_arguments",
            "absorbed_into is used only by delete; nothing changed. Omit absorbed_into for edit.",
            id="other-action",
        ),
    ],
)
def test_delete_names_the_skill_that_absorbed_it(
    tmp_path: Path, arguments: dict[str, object], code: str | None, message: str
) -> None:
    harness = _Harness(tmp_path)
    harness.create(name="old")
    harness.create(name="new")
    unmovable = SkillReference("cron", "job-1", "Daily report")
    harness.references = (
        SkillReference("shared", "coder", "Coder"),
        SkillReference("bootstrap", "boot-1", "Warm up"),
        unmovable,
    )
    harness.unmovable = {unmovable}

    result = harness.run(arguments)

    if code is None:
        assert result["data"] == {"content": message}
        [archived] = harness.authoring.archived(harness.home("main"))
        assert (archived.reason, archived.absorbed_into) == ("absorbed", "new")
        # The archive revision records what was to move with the Skill.
        [revision] = harness.authoring.history(harness.home("main"), "old", limit=1)
        assert revision.followed == harness.references
        assert harness.merges == [("main", "old", "new", True)]
    else:
        assert result["error"]["code"] == code
        assert message in result["error"]["message"]
        assert harness.document("old").is_file()
        # A refused delete moves nothing.
        assert not harness.merges


# --- Names and scopes -------------------------------------------------------


@pytest.mark.parametrize(
    ("scope", "arguments", "fragments"),
    [
        (
            "bundled",
            {"action": "edit", "content": _skill_md(name="foreign")},
            ["bundled Skill", "read-only"],
        ),
        (
            "project",
            {"action": "patch", "match": "x", "content": "y"},
            ["is a Project Skill", "Project source"],
        ),
        (
            "project",
            {"action": "create", "file_path": "references/new.md", "content": "New."},
            ["is a Project Skill", "Project source"],
        ),
        (
            "shared",
            {"action": "delete"},
            ["is shared with you", "its owner or the user can delete it"],
        ),
        (
            "global",
            {"action": "delete"},
            ["is a global Skill", "only the user can delete"],
        ),
        (
            "external",
            {"action": "edit", "content": _skill_md(name="foreign")},
            ["comes from a skill folder or an Extension", "read-only"],
        ),
    ],
)
def test_foreign_skill_names_report_their_scope_instead_of_not_found(
    tmp_path: Path, scope: str, arguments: dict[str, object], fragments: list[str]
) -> None:
    harness = _Harness(tmp_path, scopes={"foreign": scope})

    result = harness.run({"name": "foreign", **arguments})

    error = result["error"]
    assert (error["code"], error["retryable"]) == ("skill_write_rejected", False)
    assert all(fragment in error["message"] for fragment in fragments)
    assert "not found" not in error["message"]
    # Neither an attended call nor an unattended Reflection can hide the
    # visible Skill by creating a same-named private copy.
    for run_kind in (None, RunKind.REFLECTION):
        created = harness.run(
            {"action": "create", "name": "foreign", "content": _skill_md("foreign")},
            run_kind=run_kind,
        )
        assert created["error"]["code"] == "skill_write_rejected"
        assert not harness.document("foreign").exists()
    assert not harness.invalidated


@pytest.mark.parametrize("action", ["edit", "create-file", "unchanged-patch", "description"])
def test_unknown_name_keeps_plain_not_found(tmp_path: Path, action: str) -> None:
    harness = _Harness(tmp_path, scopes={"foreign": "bundled"})

    arguments: dict[str, object] = {
        "action": "edit",
        "name": "no-such-skill",
        "content": _skill_md(name="no-such-skill"),
    }
    if action == "create-file":
        arguments.update(action="create", file_path="references/notes.md", content="Notes.")
    elif action == "unchanged-patch":
        arguments = {
            "action": "patch",
            "name": "no-such-skill",
            "old_string": "x",
            "new_string": "x",
        }
    elif action == "description":
        arguments = {
            "action": "change",
            "name": "no-such-skill",
            "description": "Use when testing.",
        }
    result = harness.run(arguments)

    assert result["error"]["code"] == "skill_not_found"
    assert "no-such-skill" in result["error"]["message"]
    assert "action create" not in result["error"]["message"]
    assert not harness.home("main").exists()


@pytest.mark.parametrize("name", ["demos", "Demo", "xdemo", "de.mo"])
@pytest.mark.parametrize("action", ["patch", "create-file"])
def test_similar_skill_name_is_suggested_and_nothing_is_written(
    tmp_path: Path, name: str, action: str
) -> None:
    harness, skill_file = _patch_harness(tmp_path)
    before = skill_file.read_bytes()

    arguments: dict[str, object] = {
        "action": "patch",
        "name": name,
        "old_string": "# Demo",
        "new_string": "# Other",
    }
    if action == "create-file":
        arguments = {
            "action": "create",
            "name": name,
            "file_path": "references/notes.md",
            "content": "Notes.",
        }
    result = harness.run(arguments)

    assert result == tool_failure(
        "skill_not_found",
        f"You have no Skill named '{name}'; nothing changed. Did you mean 'demo'?",
        retryable=False,
    )
    assert skill_file.read_bytes() == before
    assert sorted(path.name for path in harness.home("main").iterdir()) == ["demo"]


@pytest.mark.parametrize("directory", ["demo", "my.package"])
def test_invocation_marks_and_package_paths_in_the_name(tmp_path: Path, directory: str) -> None:
    harness, skill_file = _patch_harness(tmp_path)
    if directory != "demo":
        package = skill_file.parent.rename(skill_file.parent.with_name(directory))
        skill_file = package / "SKILL.md"

    patched = harness.run(
        {"action": "patch", "name": "/demo", "old_string": "# Demo", "new_string": "# Demo!"}
    )
    written = harness.run(
        {"action": "write_file", "name": "demo/references/notes.md", "content": "Notes.\n"}
    )

    assert patched["ok"] is True
    assert _body(skill_file).startswith("# Demo!\n")
    assert written["data"] == {"content": "Wrote references/notes.md of Skill 'demo'."}
    assert (skill_file.parent / "references" / "notes.md").read_bytes() == b"Notes.\n"

    change = {"action": "patch", "old_string": "Notes.", "new_string": "Updated."}
    other = _global_skill(harness, "demo")
    for address in (
        {"name": "demo/SKILL.md"},
        {"name": "demo/SKILL.md", "file_path": "references/notes.md"},
        {"name": str(other.parent / "references" / "notes.md")},
        {"name": "demo", "file_path": str(other.parent / "references" / "notes.md")},
        {"name": "other/demo/references/notes.md"},
    ):
        assert harness.run({**change, **address})["ok"] is False
    notes = skill_file.parent / "references" / "notes.md"
    assert notes.read_bytes() == b"Notes.\n"
    if directory != "demo":
        wrong = harness.document().parent / "references" / "notes.md"
        rejected = harness.run({**change, "name": "demo", "file_path": str(wrong)})
        assert rejected["error"]["code"] == "invalid_arguments"
        assert notes.read_bytes() == b"Notes.\n"
    assert harness.run({**change, "action": "edit", "name": "demo", "file_path": str(notes)})["ok"]
    assert notes.read_bytes() == b"Updated.\n"


@pytest.mark.parametrize(
    "arguments",
    [
        {
            "operation": " WRITE-FILE ",
            "name": "demo",
            "filePath": "assets/empty.txt",
            "content": "",
        },
        {
            "request": {
                "action": "write_file",
                "name": "demo",
                "file_pth": "assets/empty.txt",
                "content": "",
            }
        },
        {"write_file": {"name": "demo", "file_path": "assets/empty.txt", "content": ""}},
        {
            "action": "write_file",
            "name": " demo ",
            "file_path": '"assets\\empty.txt"',
            "content": "",
        },
    ],
)
def test_recognizable_mistakes_write_real_empty_file(
    tmp_path: Path, arguments: dict[str, object]
) -> None:
    harness, skill_file = _patch_harness(tmp_path)

    assert harness.run(arguments)["ok"] is True
    assert (skill_file.parent / "assets/empty.txt").read_bytes() == b""


@pytest.mark.parametrize(
    ("file_path", "recorded"),
    [
        ('"assets\\empty.txt"', "assets/empty.txt"),
        ("./demo/references/notes.md", "references/notes.md"),
        ("skills/demo/references/notes.md", "references/notes.md"),
        ("other/references/notes.md", "other/references/notes.md"),
    ],
)
def test_normalized_call_records_the_package_path_it_writes(
    tmp_path: Path, file_path: str, recorded: str
) -> None:
    normalizer = _Harness(tmp_path).tools.get(SKILL_MANAGE_TOOL_NAME).argument_normalizer
    assert normalizer is not None

    normalized = normalizer(
        {"action": "write_file", "name": "demo", "file_path": file_path, "content": "x"}
    )

    assert normalized["file_path"] == recorded


# --- Global Skills ------------------------------------------------------------


def _global_skill(harness: _Harness, name: str = "guide") -> Path:
    document = harness.global_home / name / "SKILL.md"
    document.parent.mkdir(parents=True)
    document.write_text(_skill_md(name, "Shared guide.", "# Steps\n"), encoding="utf-8")
    return document


def test_attended_agents_change_global_skills_but_never_delete_them(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, scopes={"guide": "global"})
    document = _global_skill(harness)

    own = harness.run(
        {
            "action": "patch",
            "name": "guide",
            "scope": "private",
            "old_string": "# Steps",
            "new_string": "# Other",
        }
    )
    assert own["error"]["code"] == "skill_write_rejected"
    assert "# Steps" in document.read_text()

    patched = harness.run(
        {"action": "patch", "name": "guide", "old_string": "# Steps", "new_string": "# Fixed"}
    )
    deleted = harness.run({"action": "delete", "name": "guide"})
    background = harness.run(
        {"action": "patch", "name": "guide", "old_string": "# Fixed", "new_string": "# Mine"},
        run_kind=RunKind.SKILL_REFLECTION,
    )

    assert patched["data"] == {"content": "Patched SKILL.md of Skill 'guide' at line 6."}
    assert "# Fixed" in document.read_text(encoding="utf-8")
    # The change reaches every Agent: all scopes are invalidated and the global
    # Skills reload once.
    assert (harness.invalidated, harness.global_reloads) == ([None], 1)
    assert deleted == tool_failure(
        "skill_write_rejected",
        "Skill 'guide' is a global Skill, which only the user can delete in the Skill "
        "controls; nothing changed.",
        retryable=False,
    )
    assert background == tool_failure(
        "skill_protected",
        "Skill 'guide' is a global Skill, which you cannot change here; nothing changed. "
        "Leave it as it is and name the needed change in your reply.",
        retryable=False,
    )
    assert document.is_file() and not harness.home("main").exists()


def test_global_scope_reaches_a_global_skill_behind_an_own_one(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    document = _global_skill(harness)
    own = harness.document("guide")
    own.parent.mkdir(parents=True)
    own.write_text(_skill_md("guide", "Mine.", "# Steps\n"), encoding="utf-8")
    own_before = own.read_bytes()

    patched = harness.run(
        {
            "action": "patch",
            "name": "guide",
            "old_string": "# Steps",
            "new_string": "# Fixed",
            "scope": "global",
        }
    )
    missing = harness.run(
        {"action": "edit", "name": "guid", "content": _skill_md("guid"), "scope": "global"}
    )

    assert patched["ok"] is True
    assert "# Fixed" in document.read_text(encoding="utf-8")
    assert own.read_bytes() == own_before
    assert missing == tool_failure(
        "skill_not_found",
        "There is no global Skill named 'guid'; nothing changed. Did you mean 'guide'?",
        retryable=False,
    )


@pytest.mark.parametrize(
    ("scope", "message"),
    [
        (
            "external",
            "Skill 'guide' comes from a skill folder or an Extension and is read-only; nothing "
            "changed. Tell the user which change it needs; do not edit its files with file or "
            "shell Tools.",
        ),
        ("bundled", "bundled Skill"),
    ],
)
def test_global_skills_outside_the_global_home_stay_read_only(
    tmp_path: Path, scope: str, message: str
) -> None:
    harness = _Harness(tmp_path, scopes={"guide": scope})

    result = harness.run({"action": "patch", "name": "guide", "old_string": "a", "new_string": "b"})

    assert result["error"]["code"] == "skill_write_rejected"
    assert message in result["error"]["message"]
    assert not harness.global_home.exists()


def test_publish_moves_an_own_skill_into_the_global_home(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    harness.subject_created_at["main"] = "2026-10-29T12:00:00.000000Z"
    harness.create(name="notes")
    harness.run(
        {
            "action": "write_file",
            "name": "notes",
            "file_path": "references/more.md",
            "content": "More.",
        }
    )
    harness.invalidated.clear()

    published = harness.run({"action": "publish", "name": "notes"})

    assert published["data"] == {
        "content": "Skill 'notes' is now a global Skill instead of one of your own. Other "
        "Agents can use it when their Skill selection allows it."
    }
    assert (harness.global_home / "notes" / "references" / "more.md").is_file()
    assert not (harness.home("main") / "notes").exists()
    assert [entry.reason for entry in harness.authoring.archived(harness.home("main"))] == [
        "published"
    ]
    assert harness.changed_files() == [
        ("SKILL.md", "created", 9, 0),
        ("references/more.md", "created", 1, 0),
    ]
    assert (harness.invalidated, harness.global_reloads) == ([None], 1)
    for home in (harness.home("main"), harness.global_home):
        latest = harness.authoring.history(home, "notes")[0]
        assert latest.subject_created_at == harness.subject_created_at["main"]


@pytest.mark.parametrize(
    ("setup", "run_kind", "code", "message"),
    [
        (
            "conflict",
            None,
            "skill_write_rejected",
            "A global Skill named 'notes' already exists; nothing changed. Tell the user, who "
            "can compare the two Skills in the Skill controls.",
        ),
        (
            "own",
            RunKind.SKILL_REFLECTION,
            "skill_protected",
            "You cannot make a Skill global here; nothing changed. Leave Skill 'notes' as it is.",
        ),
        (
            "global",
            None,
            "skill_write_rejected",
            "Skill 'notes' is already a global Skill; nothing changed.",
        ),
    ],
)
def test_publish_refusals_change_nothing(
    tmp_path: Path, setup: str, run_kind: RunKind | None, code: str, message: str
) -> None:
    harness = _Harness(tmp_path, scopes={"notes": "global"} if setup == "global" else None)
    if setup != "global":
        harness.create(name="notes")
    if setup in ("conflict", "global"):
        _global_skill(harness, "notes")
    before = {path: path.read_bytes() for path in tmp_path.rglob("SKILL.md") if path.is_file()}

    result = harness.run({"action": "publish", "name": "notes"}, run_kind=run_kind)

    assert result == tool_failure(code, message, retryable=False)
    assert {
        path: path.read_bytes() for path in tmp_path.rglob("SKILL.md") if path.is_file()
    } == before
    assert harness.global_reloads == 0


@pytest.mark.parametrize(
    ("rules", "limited"),
    [
        ({"write": "work_area"}, True),
        ({"deny": ["Read(~/.ssh/**)"]}, True),
        ({"web": "listed"}, False),
    ],
    ids=["write-base", "deny-rule", "web-only"],
)
def test_rules_that_limit_writes_keep_changes_to_own_skills(
    tmp_path: Path, rules: dict[str, object], limited: bool
) -> None:
    harness = _Harness(tmp_path, scopes={"guide": "global"})
    _global_skill(harness)
    harness.share()
    harness.create(name="notes")
    boundary = PermissionBoundary.build(
        normalize_permission_rules(rules),
        BoundaryContext(workdir=tmp_path / "work", home=tmp_path / "home", data_dir=tmp_path),
    )
    before = {path: path.read_bytes() for path in tmp_path.rglob("SKILL.md")}

    def patch(name: str, *, scope: str | None = None) -> dict[str, Any]:
        arguments: dict[str, object] = {
            "action": "patch",
            "name": name,
            "old_string": "# ",
            "new_string": "# Changed ",
        }
        if scope is not None:
            arguments["scope"] = scope
        return harness.run(arguments, permissions=boundary)

    own = harness.run(
        {"action": "patch", "name": "notes", "old_string": "# Demo", "new_string": "# Mine"},
        permissions=boundary,
    )

    def create_file(name: str) -> dict[str, Any]:
        return harness.run(
            {"action": "create", "name": name, "file_path": "references/new.md", "content": "New."},
            permissions=boundary,
        )

    assert create_file("notes")["ok"] is True
    results = {
        "global": patch("guide"),
        "global-scope": patch("guide", scope="global"),
        "shared": patch("deploy"),
        "global-create": create_file("guide"),
        "shared-create": create_file("deploy"),
        "publish": harness.run({"action": "publish", "name": "notes"}, permissions=boundary),
    }
    assert own["ok"] is True
    if not limited:
        assert all(result["ok"] is True for result in results.values())
        return
    rule = "because they limit where you can change files. If the task needs this change, tell "
    assert results == {
        **{
            key: tool_failure(
                "permission_denied",
                f"Skill '{name}' is not one of your own Skills; nothing changed. The permission "
                f"rules let you change only your own Skills, {rule}the user.",
                retryable=False,
            )
            for key, name in (
                ("global", "guide"),
                ("global-scope", "guide"),
                ("shared", "deploy"),
                ("global-create", "guide"),
                ("shared-create", "deploy"),
            )
        },
        "publish": tool_failure(
            "permission_denied",
            "Skill 'notes' stays one of your own Skills; nothing changed. The permission rules "
            f"keep you from making Skills global, {rule}the user.",
            retryable=False,
        ),
    }
    after = {path: path.read_bytes() for path in tmp_path.rglob("SKILL.md")}
    assert {path: data for path, data in after.items() if "notes" not in path.parts} == {
        path: data for path, data in before.items() if "notes" not in path.parts
    }
    assert harness.global_reloads == 0


# --- Skills shared with the caller -------------------------------------------


def test_receiver_changes_land_in_the_owner_package_and_invalidate_everyone(
    tmp_path: Path,
) -> None:
    harness = _Harness(tmp_path)
    document = harness.share()
    document = document.parent.rename(document.parent.with_name("package")) / "SKILL.md"

    patched = harness.run(
        {"action": "patch", "name": "deploy", "match": "# Shared", "content": "# Patched"}
    )
    written = harness.run(
        {
            "action": "write_file",
            "name": "deploy",
            "file_path": "references/notes.md",
            "content": "notes",
        }
    )
    removed = harness.run(
        {"action": "remove_file", "name": "deploy", "file_path": "references/notes.md"}
    )
    edited = harness.run(
        {
            "action": "edit",
            "name": "deploy",
            "content": _skill_md("deploy", "Rewritten.", "# Body\n"),
        }
    )

    # The results read exactly like changes of the caller's own Skill.
    assert patched["data"] == {"content": "Patched SKILL.md of Skill 'deploy' at line 6."}
    assert all(result["ok"] for result in (written, removed, edited))
    assert "# Body" in document.read_text(encoding="utf-8")
    assert not (document.parent / "references" / "notes.md").exists()
    assert not harness.home("main").exists()
    assert harness.invalidated == [None, None, None, None]


def test_own_home_wins_over_a_shared_skill_of_the_same_name(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    shared = harness.share()
    before = shared.read_bytes()
    own = harness.document("deploy")
    own.parent.mkdir(parents=True)
    damaged = b"---\nname: deploy\nmetadata: {vbot: {requirements: {bogus: true}}}\n---\nBody\n"
    own.write_bytes(damaged)
    refused = harness.run(
        {
            "action": "write_file",
            "scope": "private",
            "name": "deploy",
            "file_path": "references/notes.md",
            "content": "private notes",
        }
    )
    assert refused["error"]["code"] == "skill_write_rejected"
    assert own.read_bytes() == damaged
    assert not any((p.parent / "references/notes.md").exists() for p in (own, shared))

    own.write_text(_skill_md("deploy", "My own copy.", "# Own\n"), encoding="utf-8")

    patched = harness.run(
        {"action": "patch", "name": "deploy", "match": "# Own", "content": "# Own patched"}
    )
    deleted = harness.run({"action": "delete", "name": "deploy"})

    assert patched["ok"] is True
    assert deleted["ok"] is True
    assert not own.exists()
    assert shared.read_bytes() == before


def test_create_and_delete_never_target_a_shared_package(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    shared = harness.share()
    before = shared.read_bytes()

    deleted = harness.run({"action": "delete", "name": "deploy"})
    created = harness.run(
        {"action": "create", "name": "deploy", "content": _skill_md("deploy", "My own copy.")}
    )

    # Neither operation can replace the shared package with a private copy.
    assert deleted["error"]["code"] == "skill_write_rejected"
    assert created["error"]["code"] == "skill_write_rejected"
    assert not harness.document("deploy").exists()
    assert shared.read_bytes() == before


# --- Patch tolerance --------------------------------------------------------


def test_patch_by_legacy_names_changes_skill_md_or_the_named_file(tmp_path: Path) -> None:
    harness, skill_file = _patch_harness(tmp_path, body="Keep this step.\nObsolete step.\n")
    harness.run(
        {
            "action": "write_file",
            "name": "demo",
            "file_path": "scripts/run.py",
            "content": "print('old')\n",
        }
    )

    removed = harness.run(
        {"action": "patch", "name": "demo", "match": "Obsolete step.\n", "content": ""}
    )
    removed_files = harness.changed_files()
    script = harness.run(
        {
            "action": "patch",
            "name": "demo",
            "file_path": "scripts/run.py",
            "match": "old",
            "content": "new",
        }
    )

    assert (removed["ok"], script["ok"]) == (True, True)
    assert removed_files == [("SKILL.md", "updated", 0, 1)]
    assert harness.changed_files() == [("scripts/run.py", "updated", 1, 1)]
    assert _body(skill_file) == "Keep this step.\n"
    assert (skill_file.parent / "scripts" / "run.py").read_text(encoding="utf-8") == (
        "print('new')\n"
    )


@pytest.mark.parametrize(
    ("old_string", "new_string", "expected_line"),
    [
        (
            "## Pitfalls  \r\n\r\n- Never deploy on Fridays.",
            "## Pitfalls\r\n\r\n- Never deploy on weekends.",
            "- Never deploy on weekends.",
        ),
        (
            "2. Tag the release: “v1”.",
            "2. Tag the release: “v2”.",
            '2. Tag the release: "v2".',
        ),
    ],
)
def test_patch_applies_text_copied_with_other_line_endings_or_quotes(
    tmp_path: Path, old_string: str, new_string: str, expected_line: str
) -> None:
    harness, skill_file = _patch_harness(tmp_path)

    result = harness.run(
        {"action": "patch", "name": "demo", "old_string": old_string, "new_string": new_string}
    )

    assert result["ok"] is True
    assert "Note:" not in result["data"]["content"]
    body = _body(skill_file)
    assert expected_line in body.split("\n")
    assert "\r" not in body
    assert "“" not in body


def test_patch_matches_a_long_front_matter_line_as_the_agent_wrote_it(tmp_path: Path) -> None:
    line = (
        "description: Sort a repository's open issues into urgent, can wait and close, with a "
        "reason each. Use when the user asks for the weekly issue review."
    )
    harness = _Harness(tmp_path)
    assert harness.create(content=f"---\nname: demo\n{line}\n---\n\n# Demo\n")["ok"] is True

    result = harness.run(
        {
            "action": "patch",
            "name": "demo",
            "old_string": line,
            "new_string": f"{line} Not for PRs.",
        }
    )

    assert result["ok"] is True
    assert f"{line} Not for PRs." in harness.document().read_text(encoding="utf-8").split("\n")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('Say "hello" to users.', "Say “hello” to users."),
        ("Say “hello” to users.", "Say “hello” to users."),
        ('Say "hello" to users.', 'Say "hello" to users.'),
    ],
    ids=["already-current", "identical", "identical-folded-copy"],
)
def test_patch_that_changes_nothing_says_so(tmp_path: Path, old: str, new: str) -> None:
    harness, skill_file = _patch_harness(tmp_path, body="Say “hello” to users.\n")

    result = harness.run(
        {
            "action": "patch",
            "name": "demo",
            "old_string": old,
            "new_string": new,
        }
    )

    assert result["data"]["content"] == (
        "SKILL.md of Skill 'demo' already reads as new_string at line 9; nothing changed."
    )
    assert _body(skill_file) == "Say “hello” to users.\n"
    assert harness.details == [
        {
            "type": "notice",
            "level": "info",
            "text": "Nothing changed; the file already had this text.",
        }
    ]


def test_patch_keeps_the_files_curly_quotes_for_a_plain_copy(tmp_path: Path) -> None:
    harness, skill_file = _patch_harness(tmp_path, body="Say “hello” to users.\n")

    result = harness.run(
        {
            "action": "patch",
            "name": "demo",
            "old_string": 'Say "hello" to users.',
            "new_string": 'Say "hi" to users.',
        }
    )

    assert result["ok"] is True
    assert _body(skill_file) == "Say “hi” to users.\n"


@pytest.mark.parametrize(
    ("body", "old", "new", "expected"),
    [
        (
            "Run tests.\nCheck output.\n",
            "1| Run tests.\n2| Check output.",
            "1| Run tests.\n2| Check results.",
            "Run tests.\nCheck results.\n",
        ),
        ("prefix old\nold\n", "1:8| old", "new", None),
        ("prefix old\nold\n", "2| old", "2:8| new", None),
        (
            "Always run the full test suite before merging.\n",
            "Always run the full test suite befor merging.",
            "1:8| new",
            "1:8| new\n",
        ),
        (
            "1| An actual marker.\n",
            "1| An actual marker.",
            "1| Keep this marker.",
            "1| Keep this marker.\n",
        ),
        (
            "Run the complete test\nsuite before merging.\n",
            "Run the complete test suite before merging.",
            "Run tests first.",
            "Run tests first.\n",
        ),
        (
            "First instruction.\nNext instruction.\n",
            "First instruction.\n",
            "Changed instruction.",
            "Changed instruction.\nNext instruction.\n",
        ),
    ],
)
def test_patch_resolves_copy_formatting_without_losing_file_text(
    tmp_path: Path, body: str, old: str, new: str, expected: str | None
) -> None:
    harness, skill_file = _patch_harness(tmp_path, body=body)
    result = harness.run({"action": "patch", "name": "demo", "old_string": old, "new_string": new})
    if expected is None:
        assert result["error"]["code"] == "text_not_found"
        assert _body(skill_file) == body
    else:
        assert result["ok"] is True
        assert _body(skill_file) == expected


def test_patch_keeps_a_literal_continuation_in_a_support_file(tmp_path: Path) -> None:
    harness, skill_file = _patch_harness(tmp_path, body="prefix old\nold\n")
    support = skill_file.parent / "references" / "notes.md"
    support.parent.mkdir()
    support.write_bytes(b"1:8| old\n")

    result = harness.run(
        {"action": "patch", "name": "demo", "old_string": "1:8| old", "new_string": "1:8| new"}
    )

    assert result["ok"] is True
    assert _body(skill_file) == "prefix old\nold\n"
    assert support.read_bytes() == b"1:8| new\n"


def test_patch_retry_needs_evidence_of_the_same_passage(tmp_path: Path) -> None:
    harness, skill_file = _patch_harness(tmp_path, body="Unique first step.\nNew instruction.\n")
    before = skill_file.read_bytes()
    args = {"action": "patch", "name": "demo", "file_path": "SKILL.md"}
    same = harness.run(
        {
            **args,
            "old_string": "Unique first step.\nRemoved instruction.",
            "new_string": "Unique first step.\nNew instruction.",
        }
    )
    assert same["ok"] is True and not harness.changed_files()
    unrelated = harness.run(
        {**args, "old_string": "Completely unrelated.", "new_string": "New instruction."}
    )
    assert unrelated["error"]["code"] == "text_not_found"
    assert "line 10" in unrelated["error"]["message"]
    join = harness.run(
        {**args, "old_string": "Unique first step.\n", "new_string": "Unique first step."}
    )
    assert join["error"]["code"] == "line_join"
    assert skill_file.read_bytes() == before


def test_patch_decodes_one_extra_level_of_json_escaping_with_a_note(tmp_path: Path) -> None:
    harness, skill_file = _patch_harness(tmp_path)

    result = harness.run(
        {
            "action": "patch",
            "name": "demo",
            "old_string": '2. Tag the release: \\"v1\\".\\n\\n## Pitfalls',
            "new_string": '2. Tag the release: \\"v2\\".\\n\\n## Pitfalls',
        }
    )

    assert "12-14" in result["data"]["content"]
    assert "JSON escaping" in result["data"]["content"]
    assert '2. Tag the release: "v2".\n\n## Pitfalls' in _body(skill_file)


@pytest.mark.parametrize(
    ("body", "old", "new", "expected"),
    [
        (
            'Run `printf "a\\n"` first.\n',
            'printf "a\\n"',
            'printf "b\\n"',
            'Run `printf "b\\n"` first.\n',
        ),
        (
            "Start here.\nFinish here.\n",
            r"Start here.\nFinish here.",
            r"Use C:\temp\reports",
            "Use C:\\temp\\reports\n",
        ),
        ("Start here.\nFinish here.\n", r"Start here.\nFinish here.", r"Use C:\new\reports", None),
    ],
)
def test_patch_keeps_literal_escapes_that_match_the_file(
    tmp_path: Path, body: str, old: str, new: str, expected: str | None
) -> None:
    harness, skill_file = _patch_harness(tmp_path, body=body)

    result = harness.run(
        {
            "action": "patch",
            "name": "demo",
            "old_string": old,
            "new_string": new,
        }
    )

    if expected is None:
        assert result["error"]["code"] == "invalid_arguments"
        assert _body(skill_file) == body
    else:
        assert result["ok"] is True
        assert _body(skill_file) == expected


@pytest.mark.parametrize(
    "other",
    [
        "",
        # The new text inside another line proves no earlier edit (Swarm run 2026-10-20).
        "Planned: (Always run the full test suite and the linter before merging.)\n",
    ],
    ids=["alone", "new-text-inside-another-line"],
)
def test_patch_applies_old_string_copied_with_a_misspelling_and_names_it(
    tmp_path: Path, other: str
) -> None:
    harness, skill_file = _patch_harness(
        tmp_path, body=f"Always run the full test suite before merging.\n{other}"
    )

    result = harness.run(
        {
            "action": "patch",
            "name": "demo",
            "old_string": "Always run the full test suite befor merging.",
            "new_string": "Always run the full test suite and the linter before merging.",
        }
    )

    assert _body(skill_file) == (
        f"Always run the full test suite and the linter before merging.\n{other}"
    )
    content = result["data"]["content"]
    assert "\nNote: Line " in content
    assert (
        "did not match your old text exactly and was edited anyway; it read: Always run the "
        "full test suite before merging." in content
    )


def test_patch_refuses_a_copy_resembling_several_places(tmp_path: Path) -> None:
    line = "Tag the release with the version number and the changelog entry."
    harness, skill_file = _patch_harness(tmp_path, body=f"{line}\n\n{line}\n")
    before = skill_file.read_bytes()

    result = harness.run(
        {
            "action": "patch",
            "name": "demo",
            "old_string": line.replace("version", "verison"),
            "new_string": "Tag the release.",
        }
    )

    assert result["error"]["code"] == "ambiguous_match"
    assert line in result["error"]["message"]
    assert "2 places" in result["error"]["message"]
    assert skill_file.read_bytes() == before


@pytest.mark.parametrize("new", ["x", "1. Run pytest."])
def test_patch_miss_names_the_closest_text_and_the_read_call(tmp_path: Path, new: str) -> None:
    harness, skill_file = _patch_harness(tmp_path)
    before = skill_file.read_bytes()

    result = harness.run(
        {"action": "patch", "name": "demo", "old_string": "1. Run pytest.", "new_string": new}
    )

    assert result["error"]["code"] == "text_not_found"
    message = result["error"]["message"]
    assert "1. Run `pytest`." in message and "line 11" in message
    assert "old_string" in message
    assert skill_file.read_bytes() == before


_ROLLBACK = "Rollback with make rollback.\n"


@pytest.mark.parametrize(
    ("files", "file_path", "patched", "damaged"),
    [
        # file_path omitted: the one support file that holds the text is patched.
        ({"references/notes.md": _ROLLBACK}, None, "references/notes.md", False),
        ({"references/notes.md": _ROLLBACK}, None, "references/notes.md", True),
        # A file_path the call names is never exchanged for another file.
        ({"references/notes.md": _ROLLBACK}, "SKILL.md", None, False),
        # Twice in one file, or in two files: no single place, so nothing changes.
        ({"references/notes.md": _ROLLBACK * 2}, None, None, False),
        ({"references/notes.md": _ROLLBACK, "scripts/notes.sh": _ROLLBACK}, None, None, False),
    ],
)
@pytest.mark.parametrize("unchanged", [False, True])
def test_patch_text_missing_from_skill_md_reaches_only_the_one_support_file_holding_it(
    tmp_path: Path,
    files: dict[str, str],
    file_path: str | None,
    patched: str | None,
    damaged: bool,
    unchanged: bool,
) -> None:
    harness, skill_file = _patch_harness(tmp_path)
    if damaged:
        skill_file.write_bytes(
            b"---\nname: demo\nmetadata: {vbot: {requirements: {bogus: true}}}\n---\nBody\n"
        )
    for path, content in files.items():
        written = harness.run(
            {"action": "write_file", "name": "demo", "file_path": path, "content": content}
        )
        assert written["ok"]
    paths = ["SKILL.md", *files]
    before = {path: (skill_file.parent / path).read_bytes() for path in paths}

    result = harness.run(
        {
            "action": "patch",
            "name": "demo",
            "old_string": "Rollback with make rollback.",
            "new_string": "Rollback with make rollback."
            if unchanged
            else "Rollback with make undo.",
            **({} if file_path is None else {"file_path": file_path}),
        }
    )

    changed = [path for path in paths if (skill_file.parent / path).read_bytes() != before[path]]
    if patched is not None:
        assert result["ok"] is True
        assert changed == ([] if unchanged else [patched])
        # The result names the file it patched, and that SKILL.md did not hold the text.
        note = result["data"]["content"].split("\n")[-1]
        assert note.startswith("Note: ") and "SKILL.md" in note and patched in note
        expected = "Rollback with make rollback." if unchanged else "Rollback with make undo."
        assert expected in (skill_file.parent / patched).read_text("utf-8")
    else:
        assert result["error"]["code"] == "text_not_found"
        assert changed == []
        # The miss points to the file when exactly one file holds the text.
        assert result["error"]["message"].endswith(
            'The text is in references/notes.md; to patch it there, add "file_path": '
            '"references/notes.md".'
        ) is (len(files) == 1)


def test_ambiguous_patch_changes_nothing_until_replace_all(tmp_path: Path) -> None:
    harness, skill_file = _patch_harness(tmp_path)
    before = skill_file.read_bytes()
    arguments: dict[str, object] = {
        "action": "patch",
        "name": "demo",
        "old_string": "Friday",
        "new_string": "weekend",
    }

    rejected = harness.run(arguments)
    unchanged = skill_file.read_bytes()
    replaced = harness.run({**arguments, "replace_all": True})

    assert rejected["error"]["code"] == "ambiguous_match"
    message = rejected["error"]["message"]
    assert "replace_all" in message
    assert "Never deploy on Fridays." in message and "Check the Friday calendar." in message
    assert unchanged == before
    assert replaced["data"] == {"content": "Replaced 2 occurrences in SKILL.md of Skill 'demo'."}
    assert "Friday" not in _body(skill_file)


@pytest.mark.parametrize(
    "extra",
    [
        {"file_content": "", "replace_all": False, "file_path": ""},
        {"content": ""},
        {"content": "- Never deploy after 4 pm."},
        {"description": "Use when demoing."},
    ],
)
def test_patch_ignores_empty_placeholders_and_identical_duplicates(
    tmp_path: Path, extra: dict[str, object]
) -> None:
    harness, skill_file = _patch_harness(tmp_path)

    result = harness.run(
        {
            "action": "patch",
            "name": "demo",
            "old_string": "- Never deploy on Fridays.",
            "new_string": "- Never deploy after 4 pm.",
            **extra,
        }
    )

    assert result["ok"] is True
    assert "- Never deploy after 4 pm.\n- Check the Friday calendar.\n" in _body(skill_file)


def test_edit_with_old_string_and_a_fragment_patches_only_that_text(tmp_path: Path) -> None:
    harness, skill_file = _patch_harness(tmp_path)

    result = harness.run(
        {
            "action": "edit",
            "name": "demo",
            "old_string": "- Never deploy on Fridays.",
            "content": "- Never deploy on holidays.",
        }
    )

    assert result["data"] == {
        "content": "Patched SKILL.md of Skill 'demo' at line 16.\n"
        "Note: edit with old_string changed only that text, as patch does."
    }
    assert _body(skill_file) == _PATCH_BODY.replace("on Fridays", "on holidays")


@pytest.mark.parametrize("action", ["edit", "change"])
@pytest.mark.parametrize("description", ["Use when demoing.", "Use when checking releases."])
def test_description_only_edit_preserves_the_skill(
    tmp_path: Path, action: str, description: str
) -> None:
    harness = _Harness(tmp_path)
    document = _skill_md(body=_PATCH_BODY).replace(
        "description: Use when demoing.\n",
        "description: Use when demoing.\nlicense: MIT\nmetadata:\n  extra: retained\n",
    )
    assert harness.create(content=document)["ok"] is True
    skill_file = harness.document()
    harness.run(
        {
            "action": "write_file",
            "name": "demo",
            "file_path": "references/notes.md",
            "content": "Keep this.\n",
        }
    )
    before = skill_file.read_bytes()
    revisions = harness.authoring.recorded_revisions(harness.home("main"))

    result = harness.run(
        {
            "action": action,
            "name": "demo",
            "description": description,
            "content": None if action == "edit" else "",
            "replace_all": "none",
            "scope": "null",
        }
    )

    assert result["ok"] is True
    assert skill_file.read_bytes() == before.replace(b"Use when demoing.", description.encode())
    assert (skill_file.parent / "references" / "notes.md").read_text() == "Keep this.\n"
    if description == "Use when demoing.":
        assert harness.authoring.recorded_revisions(harness.home("main")) == revisions
        assert "nothing changed" in result["data"]["content"]


@pytest.mark.parametrize("support", [False, True])
@pytest.mark.parametrize("consistent", [False, True])
def test_patch_redundant_description_matches_the_resulting_skill(
    tmp_path: Path, support: bool, consistent: bool
) -> None:
    harness, skill_file = _patch_harness(tmp_path)
    path = "references/notes.md" if support else "SKILL.md"
    if support:
        harness.run({"action": "write_file", "name": "demo", "file_path": path, "content": "old\n"})
    before = (skill_file.parent / path).read_bytes()
    description = "Use when demoing." if support else "Use when testing."
    result = harness.run(
        {
            "action": "patch",
            "name": "demo",
            "file_path": path,
            "old_string": "old" if support else "description: Use when demoing.",
            "new_string": "new" if support else "description: Use when testing.",
            "description": description if consistent else "Use when doing something else.",
        }
    )
    assert result["ok"] is consistent
    if consistent:
        assert ("new" if support else "Use when testing.") in (skill_file.parent / path).read_text()
    else:
        assert result["error"]["code"] == "invalid_arguments"
        assert (skill_file.parent / path).read_bytes() == before

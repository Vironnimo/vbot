"""Sub-Agent prompt-target catalog tests."""

from __future__ import annotations

from contextlib import closing
from types import SimpleNamespace

import pytest

from core.projects.projects import SshProjectAccessError
from core.subagents.catalog import build_subagent_prompt_targets


class _Resolver:
    def __init__(self, teams: dict[str, list[SimpleNamespace]]) -> None:
        self._teams = teams

    def team_for_project(
        self, project: SimpleNamespace, *, check_member: str | None = None
    ) -> list[SimpleNamespace]:
        return list(self._teams[project.project_id])


def _member(
    agent_id: str, name: str, description: str = "", unavailable_reason: str | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        agent_id=agent_id,
        display_name=name,
        description=description,
        unavailable_reason=unavailable_reason,
    )


def _runtime(
    *,
    identities: list[SimpleNamespace] | None = None,
    teams: dict[str, list[SimpleNamespace]] | None = None,
) -> SimpleNamespace:
    active_teams = teams or {}
    return SimpleNamespace(
        agents=SimpleNamespace(
            list_with_order=lambda: SimpleNamespace(agents=tuple(identities or ())),
            automatic_targets=lambda caller, roster=None: [],
            placement_target_allowed=lambda caller, target, *, listed, wildcard, roster=None: (
                listed or wildcard
            ),
        ),
        projects=SimpleNamespace(
            get=lambda project_id: SimpleNamespace(project_id=project_id, ssh_directory=None),
            list=lambda **_options: [
                SimpleNamespace(project_id=project_id, ssh_directory=None)
                for project_id in active_teams
            ],
        ),
        agent_resolver=_Resolver(active_teams),
    )


def test_project_catalog_lists_only_additional_allowed_team_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _runtime(
        teams={
            "vbot": [
                _member("orchestrator", "Orchestrator"),
                _member("builder", "Builder", "Implements focused changes."),
                _member("reviewer", "Reviewer", "Reviews completed work."),
            ]
        }
    )
    agent = SimpleNamespace(
        id="orchestrator",
        tools={"subagent": {"allowed_agents": ["reviewer"]}},
    )

    targets = build_subagent_prompt_targets(runtime, agent, "vbot")

    assert [(target.agent_id, target.name, target.description) for target in targets] == [
        ("reviewer", "Reviewer", "Reviews completed work.")
    ]

    def outside_scope(_project_id):
        raise SshProjectAccessError("The parent no longer grants this location.")

    monkeypatch.setattr(runtime.projects, "get", outside_scope)
    assert build_subagent_prompt_targets(runtime, agent, "vbot") == []


def test_identity_wildcard_catalog_qualifies_project_agents_and_excludes_self(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _runtime(
        identities=[
            SimpleNamespace(id="main", name="Main", description=""),
            SimpleNamespace(id="researcher", name="Researcher", description="Researches sources."),
        ],
        teams={
            "vbot": [
                _member("builder", "Builder", "Builds features."),
                # A member whose repository definition cannot run is no target.
                _member("broken", "Broken", unavailable_reason="Invalid YAML metadata."),
            ]
        },
    )
    agent = SimpleNamespace(id="main", tools={})

    targets = build_subagent_prompt_targets(runtime, agent, None)

    assert [(target.agent_id, target.name, target.description) for target in targets] == [
        ("builder@vbot", "Builder", "Builds features."),
        ("researcher", "Researcher", "Researches sources."),
    ]

    def unavailable(**_options):
        raise PermissionError("Project catalog offline")

    monkeypatch.setattr(runtime.projects, "list", unavailable)
    assert [target.agent_id for target in build_subagent_prompt_targets(runtime, agent, None)] == [
        "researcher"
    ]


@pytest.mark.parametrize("bound_identity", [None, "original", "replacement"])
def test_identity_explicit_catalog_omits_unknown_and_calling_agent_entries(
    bound_identity: str | None,
) -> None:
    runtime = _runtime(
        identities=[
            SimpleNamespace(id="main", name="Main", description=""),
            SimpleNamespace(id="researcher", name="Researcher", description=""),
        ],
        teams={"vbot": [_member("builder", "Builder")]},
    )
    agent = SimpleNamespace(
        id="main",
        tools={"subagent": {"allowed_agents": ["main", "missing", "researcher", "builder@vbot"]}},
        delegation_bindings={} if bound_identity is None else {"researcher": bound_identity},
    )
    runtime.agents.delegation_target_allowed = lambda _target, binding: binding == "original"

    targets = build_subagent_prompt_targets(runtime, agent, None)

    expected = ["builder@vbot"]
    if bound_identity != "replacement":
        expected.append("researcher")
    assert [target.agent_id for target in targets] == expected


def test_placement_filters_catalog_and_adds_private_targets(tmp_path):
    from core.agents import AgentPlacement, AgentStore
    from core.database import write_bootstrap_marker

    write_bootstrap_marker(tmp_path)
    with closing(AgentStore(tmp_path)) as agents:
        agents.create("owner", tools={"subagent": {"allowed_agents": []}})
        agents.create("outsider")
        agents.create("helper", placement=AgentPlacement("helper"))
        agents.create("private", placement=AgentPlacement("private", "owner"))
        agents.create("sibling", placement=AgentPlacement("private", "owner"))
        runtime = _runtime()
        runtime.agents = agents

        def targets(name):
            return [
                target.agent_id
                for target in build_subagent_prompt_targets(runtime, agents.get(name), None)
            ]

        assert targets("outsider") == ["owner"]
        assert targets("owner") == ["private", "sibling"]
        assert targets("private") == ["sibling"]
        agents.update("outsider", subagent_allow=["*", "helper"])
        assert targets("outsider") == ["helper", "owner"]
        agents.update("private", subagent_allow=["*", "owner"])
        assert targets("private") == ["outsider", "sibling"]

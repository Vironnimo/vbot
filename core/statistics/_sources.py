"""Statistics source contracts and owner-managed Session scopes."""

from __future__ import annotations

import builtins
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from core.sessions import (
    ChatSession,
    OwnedRunRecord,
    OwnedSessionSummary,
    SessionAddress,
    TemporarySessionBinding,
)
from core.statistics._extensions import extension_actor_key
from core.statistics.index import (
    StatisticsScope,
)
from core.statistics.report import JsonObject

if TYPE_CHECKING:
    from core.database import Database
    from core.usage import RetainedUsageAttribution


class _AgentLike(Protocol):
    @property
    def id(self) -> str: ...


class AgentDirectory(Protocol):
    """The agent-id source for the scan (satisfied by ``AgentStore``).

    The scan covers the built-in Agents too: their Runs cost like any other.
    """

    def list_with_builtins(self) -> list[_AgentLike]: ...


class _ProjectLike(Protocol):
    @property
    def project_id(self) -> str: ...


class ProjectDirectory(Protocol):
    """The project-scope source for the scan (satisfied by ``ProjectStore``).

    Beyond listing Projects it enumerates, per Project, the Agents that own at
    least one canonical Session — the single discovery point for Project-scoped
    Sessions, so Statistics never knows the storage layout.
    """

    def list(self) -> builtins.list[_ProjectLike]: ...

    def session_owning_agents(self, project_id: str) -> builtins.list[str]: ...


class SessionSource(Protocol):
    """Path-free session access (satisfied by ``ChatSessionManager``).

    ``project_id`` is the Session scope: ``None`` addresses an Identity Agent;
    a set value addresses a Project Agent. Statistics passes the address through
    unchanged, so Project and identity Sessions remain distinct even when their
    Agent and Session ids match.
    """

    data_dir: Path

    @property
    def database(self) -> Database: ...

    @property
    def history_id(self) -> str: ...

    def usage_history(
        self, after_entry_key: int = 0, *, limit: int = 1000
    ) -> tuple[JsonObject, ...]: ...

    def retained_usage_attribution(
        self, requests: Sequence[tuple[str, str | None]]
    ) -> dict[tuple[str, str | None], RetainedUsageAttribution]: ...

    def list_summaries(
        self,
        agent_id: str,
        project_id: str | None = None,
        *,
        metadata_keys: Sequence[str] = (),
    ) -> list[JsonObject]: ...

    def get(self, address: SessionAddress) -> ChatSession: ...

    def summary(
        self, address: SessionAddress, *, metadata_keys: Sequence[str] = ()
    ) -> JsonObject | None: ...

    def list_history_versions(
        self, addresses: Sequence[SessionAddress]
    ) -> dict[SessionAddress, tuple[str, int]]: ...

    def owned_runs(
        self,
        *,
        owner_name: str,
        group_id: str,
        participant_id: str | None = None,
        after: int = 0,
        limit: int = 100,
    ) -> list[OwnedRunRecord]: ...

    def temporary_binding(self, address: SessionAddress) -> TemporarySessionBinding | None: ...

    def list_owned_session_summaries(
        self,
        *,
        owner_name: str | None = None,
        group_id: str | None = None,
        metadata_keys: Sequence[str] = (),
    ) -> list[OwnedSessionSummary]: ...


def extension_session_summary(owned: OwnedSessionSummary) -> JsonObject:
    """Label an owner-managed Session by its group title and participant name.

    Participant Sessions carry no meaningful title of their own; report rows
    show which group and participant produced the activity instead.
    """
    summary = dict(owned.summary)
    label = " · ".join(part for part in (owned.group_title, owned.participant_name) if part)
    if label:
        summary["title"] = label
    return summary


def _session_scopes(
    addresses: Sequence[SessionAddress],
    owned: Mapping[SessionAddress, OwnedSessionSummary],
    summary_of: Callable[[SessionAddress], JsonObject | None],
) -> tuple[StatisticsScope, ...]:
    """Scope the live Sessions among ``addresses`` as the full report does.

    An Extension-owned Session (in ``owned``) keeps its owner and labelled
    summary, so a partial read never rewrites its index row differently;
    others get their own listed summary. Sessions no longer live are left out.
    """
    grouped: dict[tuple[str | None, str], list[JsonObject]] = {}
    scopes: list[StatisticsScope] = []
    for address in dict.fromkeys(addresses):
        owner = owned.get(address)
        if owner is not None:
            scopes.append(
                StatisticsScope(
                    project_id=address.project_id,
                    agent_id=address.agent_id,
                    display_key=extension_actor_key(owner.owner_name),
                    summaries=(extension_session_summary(owner),),
                    owner_name=owner.owner_name,
                )
            )
            continue
        summary = summary_of(address)
        if summary is not None:
            grouped.setdefault((address.project_id, address.agent_id), []).append(summary)
    scopes.extend(
        StatisticsScope(
            project_id=project_id,
            agent_id=agent_id,
            display_key=agent_id,
            summaries=tuple(summaries),
        )
        for (project_id, agent_id), summaries in grouped.items()
    )
    return tuple(scopes)


def _owner_scopes(
    records: Sequence[OwnedRunRecord],
    owner_name: str,
    summaries: Mapping[SessionAddress, JsonObject],
    summary_of: Callable[[SessionAddress], JsonObject | None],
) -> tuple[StatisticsScope, ...]:
    """Group owned Run Sessions into index scopes.

    ``summaries`` supplies the same labelled summaries of the owner's Sessions
    the full report indexes; other Sessions get their own listed summary. So a
    group read describes every Session, its owner included, exactly like the
    full report and never rewrites a shared index row differently.
    """
    grouped: dict[tuple[str | None, str, bool], list[JsonObject]] = {}
    seen: set[SessionAddress] = set()
    for record in records:
        address = record.address
        if address in seen:
            continue
        seen.add(address)
        owned = address in summaries
        summary = summaries[address] if owned else summary_of(address)
        grouped.setdefault((address.project_id, address.agent_id, owned), []).append(
            summary if summary is not None else {"id": address.session_id}
        )
    return tuple(
        StatisticsScope(
            project_id=project_id,
            agent_id=agent_id,
            display_key=agent_id,
            summaries=tuple(summaries),
            owner_name=owner_name if owned else None,
        )
        for (project_id, agent_id, owned), summaries in grouped.items()
    )

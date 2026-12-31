"""Fresh repository Profiles, Team scans and configuration translation."""

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import replace
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from core.projects._resolution_values import _overridden_model, effective_project_allowed_skills
from core.projects._runtime_agent import AgentResolutionError, ResolutionAgentNotFoundError
from core.projects._source_cache import SnapshotPath
from core.projects._ssh_repository import require_source_access
from core.projects.scan_report import FindingType, ScanFinding
from core.projects.sources import AgentProfile, ScanResult, Translation, read_profile, scan_project
from core.projects.sources._translation import rules_allow

if TYPE_CHECKING:
    from core.projects.projects import Project
    from core.projects.resolver import AgentResolver


class TeamResolution:
    def __init__(self, owner: AgentResolver) -> None:
        self._owner = owner
        self._cache_lock = Lock()
        self._pending_scans: dict[str, object] = {}

    def _preload_profile(
        self, project_id: str, profile: AgentProfile, allowed: list[str]
    ) -> AgentProfile:
        from core.skills.skills import format_skill_activation_context

        body = [profile.body]
        for name in profile.preload_skills:
            if name not in allowed and "*" not in allowed:
                continue
            content = self._owner._profile_skill_content(project_id, name, allowed)
            if content is not None:
                body.append(format_skill_activation_context(name, content))
        return replace(profile, body="\n\n".join(part for part in body if part))

    def scan_project_report(self, project: Project) -> ScanResult:
        """Refresh Team membership and report current configuration and pointer findings."""
        return self._with_live_report(project, self._refresh_structure(project))

    def _scan_structure(self, project: Project) -> ScanResult:
        with self._cache_lock:
            cached = self._owner._team_cache.get(project.project_id)
        previous = cached[1].team if cached is not None and cached[0] == _team_key(project) else ()
        return scan_project(
            _project_root(project),
            adapters=self._owner._source_adapters,
            sources=project.sources,
            disabled_skill_packages=project.disabled_skill_packages,
            previous_team=previous,
            source_path=project.source_path,
        )

    def _with_live_report(
        self, project: Project, result: ScanResult, *, preloads: dict[str, bool] | None = None
    ) -> ScanResult:
        """Project changing inputs onto a scan of the repository's definitions."""
        translated = [
            self.translated_profile(project, member, preloads=preloads) for member in result.team
        ]
        model_findings = self._model_findings(project, translated)
        pointer_findings = self._pointer_findings(project, result.team)
        report = result.report.with_findings(model_findings + pointer_findings)
        return replace(result, team=translated, report=report)

    def team_for_project(
        self, project_id: str | Project, *, check_member: str | None = None
    ) -> list[AgentProfile]:
        """An incomplete scan can confirm a member but cannot prove absence."""
        project = (
            self._owner._load_project(project_id) if isinstance(project_id, str) else project_id
        )
        result = self._cached_structure(project)
        if (
            check_member is not None
            and not result.team_complete
            and all(member.agent_id != check_member for member in result.team)
        ):
            raise AgentResolutionError(f"Team scan incomplete for project '{project.project_id}'")
        return list(result.team)

    def _refresh_structure(self, project: Project) -> ScanResult:
        token = object()
        with self._cache_lock:
            self._pending_scans[project.project_id] = token
        try:
            result = self._scan_structure(project)
            with self._cache_lock:
                # Scans run on workers. An older read must not undo a newer
                # refresh or repopulate a cache invalidated while it read files.
                if result.team_complete and self._pending_scans.get(project.project_id) is token:
                    self._owner._team_cache[project.project_id] = (_team_key(project), result)
            return result
        finally:
            with self._cache_lock:
                if self._pending_scans.get(project.project_id) is token:
                    self._pending_scans.pop(project.project_id)

    def invalidate_team_cache(self, project_id: str | None = None) -> None:
        """Drop the cached Team for one project, or for all when ``None``."""
        with self._cache_lock:
            if project_id is None:
                self._owner._team_cache.clear()
                self._pending_scans.clear()
                return
            self._owner._team_cache.pop(project_id, None)
            self._pending_scans.pop(project_id, None)

    def cached_scan(self, project: Project) -> ScanResult:
        """Use cached Team membership with a report that reflects current configuration."""
        result = self._cached_structure(project)
        # A package switch changes Source counts and collision findings without
        # changing Team identity or releasing any previously known member.
        if result.disabled_skill_packages != project.disabled_skill_packages:
            result = self._refresh_structure(project)
        # A passive Team listing must never refresh SSH inputs through the live
        # Skill lookup, including after a package switch invalidated that cache.
        preloads = None
        if self._owner._preview_skill_preloads is not None:
            names = {
                name
                for member in result.team
                for name in member.preload_skills
                if _profile_skill_allowed(member, name)
            }
            preloads = self._owner._preview_skill_preloads(project, names) if names else {}
        return self._with_live_report(project, result, preloads=preloads)

    def _cached_structure(self, project: Project) -> ScanResult:
        if project.ssh_directory is not None:
            require_source_access(project.ssh_directory)
        with self._cache_lock:
            cached = self._owner._team_cache.get(project.project_id)
        # A changed Source list, location or Model mapping (a background Source
        # refresh included) makes the cached Team stale.
        if cached is not None and cached[0] == _team_key(project):
            return cached[1]
        # Lazy first scan: a resolve before any explicit open still works, and the
        # result is cached so the next turn does not re-walk the repo.
        return self._refresh_structure(project)

    def fresh_member(
        self, project: Project, agent_id: str
    ) -> tuple[list[AgentProfile], AgentProfile]:
        """Check cached membership, then load the definition fresh for this operation."""
        project_id = project.project_id
        team = self.team_for_project(project, check_member=agent_id)
        if agent_id not in {member.agent_id for member in team}:
            raise ResolutionAgentNotFoundError(
                f"agent '{agent_id}' is not on project '{project_id}' team"
            )

        return team, self._read_agent_fresh(project, agent_id)

    def _read_agent_fresh(self, project: Project, agent_id: str) -> AgentProfile:
        """Reload the selected repository definition and its inherited settings.

        Reads the live config from disk so a repo edit is reflected on the next
        run. If the agent vanished from the repo since the cached Team was built
        (deleted file), that is an "agent no longer exists" error rather than a
        silent fall-back to the stale cached profile.
        """
        try:
            # Team resolution has already selected a winner. A temporary Profile
            # may be requested before that scan; keep its ordinary live lookup
            # instead of filling the Team/Skill report just for this read.
            selected: AgentProfile | None = None
            with self._cache_lock:
                cached = self._owner._team_cache.get(project.project_id)
            if cached is not None and cached[0] == _team_key(project):
                selected = next(
                    (member for member in cached[1].team if member.agent_id == agent_id), None
                )
            root = project.repository_root(refresh=project.ssh_directory is not None)
            if (
                selected is not None
                and project.ssh_directory is not None
                and not selected.source_path.is_relative_to(root)
            ):
                path = selected.source_path
                if isinstance(path, SnapshotPath) and path.snapshot is not None:
                    selected = replace(
                        selected, source_path=root / path.relative_to(path.snapshot.path())
                    )
                else:
                    selected = None
            member = read_profile(
                root,
                project.sources,
                agent_id,
                self._owner._source_adapters,
                selected=selected,
            )
        except (OSError, ValueError) as error:
            raise AgentResolutionError(
                f"Cannot read repository Agent '{agent_id}': {error}"
            ) from error
        if member is not None:
            if member.unavailable_reason:
                raise AgentResolutionError(
                    f"Repository Agent '{agent_id}' is unavailable: {member.unavailable_reason}"
                )
            return member
        raise ResolutionAgentNotFoundError(
            f"agent '{agent_id}' is no longer present in project '{project.project_id}'"
        )

    def _profile_model(self, project: Project, scanned: AgentProfile) -> str:
        if scanned.model == "inherit":
            return ""
        return project.model_mappings.get(scanned.model, scanned.model)

    def translated_profile(
        self,
        project: Project,
        scanned: AgentProfile,
        *,
        preloads: dict[str, bool] | None = None,
    ) -> AgentProfile:
        reports = list(scanned.translations)
        mapped = self._profile_model(project, scanned)
        if scanned.model == "inherit":
            reports = [entry for entry in reports if entry.setting != "model"]
            reports.append(
                Translation(
                    "model",
                    "translated",
                    "Uses the delegating caller's Model, otherwise the Project or global default.",
                )
            )
        elif mapped != scanned.model and self._owner._model_checker.is_configured(mapped):
            reports = [entry for entry in reports if entry.setting != "model"]
            reports.append(
                Translation(
                    "model",
                    "translated",
                    f"Model wish '{scanned.model}' maps to '{mapped}'.",
                )
            )
        if (
            scanned.model
            and scanned.model != "inherit"
            and not self._owner._model_checker.is_configured(mapped)
        ):
            reports = [entry for entry in reports if entry.setting != "model"]
            keeps_pin = "::" in mapped and self._owner._model_checker.is_configured(
                mapped, defer_workspace_access=True
            )
            reason = (
                f"The workspace currently excludes pinned Model '{mapped}'."
                if keeps_pin
                else f"Model wish '{scanned.model}' is unmapped or unusable; "
                "the Project or global default is used."
            )
            reports.append(Translation("model", "not_supported", reason))
        for setting in project.overrides.get(scanned.agent_id, {}):
            reports = [
                replace(
                    entry,
                    status="overridden",
                    detail="The explicit vBot Tool policy replaces this imported restriction.",
                )
                if setting == "tool_access" and entry.tool_selection
                else entry
                for entry in reports
                if entry.setting != setting
                and not (
                    setting == "thinking_effort"
                    and entry.setting in {"effort", "model_reasoning_effort"}
                )
            ]
            reports.append(
                Translation(
                    setting,
                    "overridden",
                    "The explicit vBot override replaces this repository setting.",
                )
            )
        if not scanned.preload_skills:
            return replace(scanned, translations=tuple(reports))
        allowed = effective_project_allowed_skills(
            project,
            frozenset(preloads)
            if preloads is not None
            else self._owner._project_skill_names(project.project_id),
        )
        for name in scanned.preload_skills:
            if name not in allowed or not _profile_skill_allowed(scanned, name):
                reports.append(
                    Translation(
                        f"skills.{name}",
                        "not_supported",
                        "Skill is absent or outside the Project Skill selection; it cannot"
                        " be preloaded.",
                    )
                )
            elif (
                not preloads[name]
                if preloads is not None
                else self._owner._profile_skill_content(project.project_id, name, allowed) is None
            ):
                reports.append(
                    Translation(
                        f"skills.{name}",
                        "not_supported",
                        "Skill is unavailable or unreadable; it cannot be preloaded.",
                    )
                )
        return replace(scanned, translations=tuple(reports))

    def _model_findings(self, project: Project, team: list[AgentProfile]) -> list[ScanFinding]:
        return [
            _bad_model_finding(member)
            for member in team
            if member.model
            and member.model != "inherit"
            and not self._owner._model_checker.is_configured(
                _overridden_model(project, member.agent_id)
            )
            and not self._owner._model_checker.is_configured(self._profile_model(project, member))
        ]

    def _pointer_findings(self, project: Project, team: list[AgentProfile]) -> list[ScanFinding]:
        """Build the scan's ``ORPHAN`` findings for the project's anchor pointers.

        The pointers live in the anchor, not the repo, so the structural scan
        cannot see them: the project's ``default_agent`` and every session-owning
        agent under the anchor must name an agent the current scan produced. A
        pointer at an id the scan did not yield is unclean under what exists — the
        default agent cannot resolve, and orphaned sessions belong to an agent that
        is no longer in the repo (renamed or deleted). A project without a default
        agent and without sessions yields no findings (clean empty is normal).
        """
        team_ids = {member.agent_id for member in team}
        findings: list[ScanFinding] = []
        if project.default_agent and project.default_agent not in team_ids:
            findings.append(
                _orphan_finding(
                    project.default_agent,
                    f"default agent '{project.default_agent}' is not in the scanned team",
                )
            )
        for owner in self._owner._projects.session_owning_agents(project.project_id):
            if owner not in team_ids:
                findings.append(
                    _orphan_finding(
                        owner,
                        f"agent '{owner}' owns sessions in this project "
                        f"but is not in the scanned team",
                    )
                )
        return findings


def _profile_skill_allowed(profile: AgentProfile, name: str) -> bool:
    return rules_allow(profile.skill_rules, name)


def _bad_model_finding(member: AgentProfile) -> ScanFinding:
    """Build a ``BAD_MODEL`` finding for a scanned agent's unconfigured model."""
    return ScanFinding(
        type=FindingType.BAD_MODEL,
        detail=(
            f"model '{member.model}' is not configured in this instance "
            f"(unknown provider/model or no usable connection)"
        ),
        agent_id=member.agent_id,
        source_path=member.source_path,
    )


def _orphan_finding(agent_id: str, detail: str) -> ScanFinding:
    """Build an ``ORPHAN`` finding for an anchor pointer at a non-team agent id.

    Pointer-origin findings carry no ``source_path`` — the pointer lives in the
    anchor (``project.json`` / the sessions subtree), not in a repo source file.
    """
    return ScanFinding(type=FindingType.ORPHAN, detail=detail, agent_id=agent_id)


def _project_root(project: Project) -> Path:
    """Return the repo root a project's scan runs against (its cwd)."""
    return project.repository_root()


def _team_key(project: Project) -> Hashable:
    return (
        project.cwd,
        project.ssh_directory,
        tuple(project.sources),
        tuple(sorted(project.model_mappings.items())),
    )

"""Librarian state I/O, pass history and status reports from Skill revisions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.agents import (
    AgentNotFoundError,
    LibrarianProblem,
)
from core.automation._librarian_library import (
    _by_run,
    _counts_by_run,
)
from core.automation._librarian_state import (
    LIBRARIAN_PASS_HISTORY,
    LIBRARIAN_STATE_FILENAME,
    LIBRARIAN_STATE_FORMAT,
    ConsolidationOutcome,
    LibrarianError,
    LibrarianPass,
    LibrarianState,
    LibrarianStateError,
    PassOutcome,
    PassTrigger,
    UnscheduledReason,
    _next_due,
    _validate_state_document,
)
from core.config_validation import format_report_diagnostics, read_json_file
from core.json_documents import write_json_document
from core.settings import is_valid_agent_id
from core.skills import SkillAuthoringError, SkillAuthoringService, SkillRegistry
from core.skills.authoring import skill_owner_roster
from core.statistics.skills import SkillActivationUse
from core.utils.ids import new_id
from core.utils.timestamps import format_canonical_timestamp, parse_timestamp

if TYPE_CHECKING:
    from core.runtime.interfaces import RuntimeServices
    from core.skills import SkillRevision


def _aging_archive(revision: SkillRevision) -> bool:
    return (
        revision.kind == "archive"
        and revision.actor == "librarian"
        and revision.reason == "inactive"
        and revision.run_id is None
    )


def _verified_pass_counts(
    passes: Sequence[tuple[str, LibrarianPass]],
    history: Mapping[str, Sequence[SkillRevision]],
    *,
    incomplete: bool = False,
) -> Iterator[tuple[int, int, int] | None]:
    """Yield consolidation counts or None when the pass lacks revision evidence."""
    if not passes:
        return
    aging = {
        (owner, row.id) for owner, rows in history.items() for row in rows if _aging_archive(row)
    }
    wanted = {record.run_id for _, record in passes if record.run_id is not None}
    counts = _counts_by_run(history, wanted) if wanted and not incomplete else {}
    name_counts = None
    for owner, record in passes:
        archived = set(record.archived_revisions)
        if len(archived) != record.archived or any((owner, rev) not in aging for rev in archived):
            yield None
            continue
        saved = record.created, record.changed, record.merged
        recovered = counts.get(record.run_id) if record.run_id is not None else saved
        # A missing owner or a log cut at a line boundary leaves no parse error.
        # Only correct an overcount if grouping the same evidence by the old
        # display names reproduces every saved count. New passes never shrink.
        if recovered is not None and any(
            now < old for now, old in zip(recovered, saved, strict=True)
        ):
            if record.counted_by_package or record.run_id is None:
                yield None
                continue
            if name_counts is None:
                name_counts = _counts_by_run(history, wanted, by_name=True)
            if name_counts[record.run_id] != saved:
                yield None
                continue
        yield recovered


@dataclass
class _ActivePass:
    """A running pass and how far it got.

    ``base`` is the settled state the pass started from, once it was read.
    """

    started_at: str
    trigger: PassTrigger
    pass_id: str = field(default_factory=lambda: new_id("lp"))
    # The name of the Agent whose Skills the pass curates, for its Session title and brief.
    agent_name: str = ""
    agent_created_at: str = ""
    task: asyncio.Task[None] | None = field(default=None, repr=False)
    finished: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    base: LibrarianState | None = None
    # Activations across Agents; resolve exact packages against the home under the write lock.
    usage: Sequence[SkillActivationUse] | None = field(default=None, repr=False)
    archived: int = 0
    archived_revisions: tuple[int, ...] = ()
    candidates: int = 0
    consolidation: ConsolidationOutcome | None = None
    session_id: str | None = None
    run_id: str | None = None

    def record(
        self,
        finished_at: str,
        outcome: PassOutcome,
        *,
        counts: tuple[int, int, int] = (0, 0, 0),
        error: str | None = None,
    ) -> LibrarianPass:
        """The pass's record as of ``finished_at``."""
        return LibrarianPass(
            started_at=self.started_at,
            pass_id=self.pass_id,
            finished_at=finished_at,
            trigger=self.trigger,
            outcome=outcome,
            archived=self.archived,
            archived_revisions=self.archived_revisions,
            candidates=self.candidates,
            consolidation=self.consolidation or "failed",
            session_id=self.session_id,
            run_id=self.run_id,
            created=counts[0],
            changed=counts[1],
            merged=counts[2],
            error=error,
        )


class _LibrarianHistory:
    """Read and publish pass records under their original Agent's identity."""

    def __init__(
        self,
        runtime: RuntimeServices,
        authoring: SkillAuthoringService,
        skills_dir: Callable[[str], Path],
        clock: Callable[[], datetime] | None,
    ) -> None:
        self._runtime = runtime
        self._authoring = authoring
        self._skills_dir = skills_dir
        self._clock = clock or (lambda: datetime.now(UTC))
        self._active: dict[str, _ActivePass] = {}

    def running(self, agent_id: str) -> bool:
        """Whether a pass of the Agent runs."""
        return agent_id in self._active

    def recorded_passes(
        self, agent_id: str
    ) -> tuple[tuple[LibrarianPass, ...], tuple[str, str] | None]:
        """Pass identities for Skill activity, including recorded progress. Blocking.

        Activity joins these records to its own snapshot of Skill revisions.
        An unreadable pass log cannot identify groups, but the revisions
        remain available individually, as in the Skill history.
        """
        active = self._active.get(agent_id)
        try:
            records = self._read_state(agent_id).settled().passes
        except LibrarianStateError:
            records = ()
        return records, (active.started_at, active.pass_id) if active is not None else None

    def _blocked(
        self, agent_id: str, agent: Any
    ) -> tuple[LibrarianProblem | None, UnscheduledReason | None]:
        """Why the Librarian is unavailable, and why no pass can run for the Agent.

        Each is ``None`` when there is no such reason. Blocking.
        """
        problem = self._runtime.agents.librarian_problem()
        if problem is not None:
            return problem, "librarian_unavailable"
        if getattr(agent, "librarian_enabled", True) is False:
            return None, "agent_disabled"
        if not self._has_own_skills(agent_id):
            return None, "no_skills"
        return None, None

    def _has_own_skills(self, agent_id: str) -> bool:
        """Whether the Agent's private Skill home holds a Skill. Blocking."""
        root = self._skills_dir(agent_id)
        return root.is_dir() and bool(SkillRegistry.load(root).list_all())

    def _overview_passes(
        self, running: set[str], all_retained: bool, limit: int
    ) -> tuple[LibrarianProblem | None, list[dict[str, Any]], int, list[str]]:
        """The Librarian's problem and the recent passes over all Agents. Blocking."""
        problem = self._runtime.agents.librarian_problem()
        passes: list[tuple[str, str, LibrarianPass]] = []
        unreadable: list[str] = []
        for agent in self._runtime.agents.list():
            try:
                state = self._read_state(agent.id)
            except LibrarianStateError:
                if all_retained:
                    raise
                unreadable.append(agent.id)
                continue
            if agent.id not in running:
                state = state.settled()
            passes.extend((agent.id, agent.name, record) for record in state.passes)
        passes.sort(key=lambda item: parse_timestamp(item[2].started_at), reverse=True)
        recent = passes if all_retained else passes[:limit]
        rows, _ = self._reported_passes([(owner, record) for owner, _, record in recent])
        reported = [
            {"agent_id": owner, "agent_name": name, **record}
            for (owner, name, _), record in zip(recent, rows, strict=True)
        ]
        return problem, reported, len(passes), unreadable

    def _run_counts(self, agent_id: str, run_id: str) -> tuple[int, int, int]:
        """Count the Skills a consolidation Run created, changed and merged away."""
        history, _ = self._recorded_homes(agent_id)
        return _counts_by_run(history, {run_id})[run_id]

    # -- state -------------------------------------------------------------------

    def _state_path(self, agent_id: str) -> Path:
        if not is_valid_agent_id(agent_id):
            raise LibrarianError(f"Invalid Agent id: {agent_id!r}")
        return self._runtime.storage.data_dir / "agents" / agent_id / LIBRARIAN_STATE_FILENAME

    def _read_state(self, agent_id: str) -> LibrarianState:
        """Return the stored state, empty when the document is missing.

        Raises :class:`LibrarianStateError` for a document that cannot be read:
        no pass runs over a state it would overwrite.
        """
        path = self._state_path(agent_id)
        report, data = read_json_file(path, _validate_state_document, missing_ok=True)
        if not report.exists:
            return LibrarianState()
        if not report.ok or not isinstance(data, dict):
            details = "; ".join(format_report_diagnostics(report))
            raise LibrarianStateError(f"{path}: {details}")
        last_pass = data.get("last_pass")
        running_pass = data.get("running_pass")
        return LibrarianState(
            last_pass=None if last_pass is None else LibrarianPass.from_dict(last_pass),
            consolidation_fingerprint=data.get("consolidation_fingerprint"),
            first_seen_at=data.get("first_seen_at"),
            expired_start_through=data.get("expired_start_through"),
            untracked_starts=data.get("untracked_starts", False),
            running_pass=None if running_pass is None else LibrarianPass.from_dict(running_pass),
            earlier_passes=tuple(
                LibrarianPass.from_dict(record) for record in data.get("earlier_passes", ())
            )[: LIBRARIAN_PASS_HISTORY - 1],
        )

    def _require_original_agent(self, agent_id: str, agent_created_at: str) -> None:
        """Require the admitted Agent while the caller holds its lifecycle guard."""
        agent = self._runtime.agents.find(agent_id)
        if agent is None or agent.created_at != agent_created_at:
            raise AgentNotFoundError(f"Agent not found: {agent_id}")

    def _remember_first_seen(self, agent_id: str) -> None:
        """Seed a new schedule without replacing a pass that has since been written."""
        with self._runtime.agents.lifecycle_guard():
            state = self._read_state(agent_id).settled()
            if state.first_seen_at is None and state.last_pass is None:
                seen = replace(state, first_seen_at=format_canonical_timestamp(self._clock()))
                self._write_state(agent_id, seen)

    def _capture_due_agent(self, agent_id: str, interval_days: int) -> str | None:
        """Read the due state and bind the Agent in the same lifecycle guard."""
        with self._runtime.agents.lifecycle_guard():
            state = self._read_state(agent_id).settled()
            due = _next_due(state, interval_days)
            if due is None or parse_timestamp(due) > self._clock():
                return None
            return self._runtime.agents.capture_creation_identity(agent_id)

    def _write_state(
        self, agent_id: str, state: LibrarianState, *, agent_created_at: str | None = None
    ) -> None:
        """Write the state while the Agent exists; a removed Agent keeps none."""
        with self._runtime.agents.lifecycle_guard():
            if agent_created_at is not None:
                self._require_original_agent(agent_id, agent_created_at)
            if not self._runtime.agents.exists(agent_id):
                return
            write_json_document(
                self._state_path(agent_id),
                state.to_document(),
                LIBRARIAN_STATE_FORMAT,
                data_dir=self._runtime.storage.data_dir,
            )

    def _pass_revisions(
        self, agent_id: str, record: LibrarianPass | None, history: dict[str, list[SkillRevision]]
    ) -> list[tuple[str, SkillRevision]]:
        """The Skill revisions a pass recorded, newest first."""
        if record is None:
            return []
        archived = set(record.archived_revisions)
        revisions = [
            (owner, revision)
            for owner, revisions in history.items()
            for revision in revisions
            if (owner == agent_id and revision.id in archived and _aging_archive(revision))
            or _by_run(revision, record.run_id)
        ]
        return sorted(revisions, key=lambda item: (item[1].at, item[1].id, item[0]), reverse=True)

    def _recorded_homes(
        self, *agent_ids: str, report: Sequence[LibrarianPass] | None = None
    ) -> tuple[dict[str, list[SkillRevision]], bool]:
        """Read the owners' histories and whether any revisions were unreadable.

        Saving the outcome of a pass and invalidating caches after undo must
        still work when an owner's history is temporarily inaccessible.
        """
        # Only consolidation Runs can write across homes. Aging revisions
        # belong to the pass subject.
        shared = report is None or any(record.run_id is not None for record in report)
        if not shared and not agent_ids:
            return {}, False
        with self._runtime.agents.lifecycle_guard(), self._authoring.exclusive():
            owners = set(agent_ids)
            incomplete = False
            if shared:
                roster = skill_owner_roster(self._runtime.agents)
                owners.update(agent.id for agent in roster.agents)
                incomplete = not roster.complete
            history: dict[str, list[SkillRevision]] = {}
            for owner in sorted(owners):
                try:
                    history[owner], skipped = self._authoring.recorded_history(
                        self._skills_dir(owner)
                    )
                    if skipped:
                        incomplete = True
                except SkillAuthoringError as error:
                    if report is not None:
                        raise LibrarianStateError(
                            f"Cannot read the Skill history of Agent {owner}. "
                            "Retry the Librarian status when the history is available."
                        ) from error
                    history[owner] = []
                    incomplete = True
            return history, incomplete

    def _status_passes(
        self, agent_id: str, passes: Sequence[LibrarianPass]
    ) -> tuple[list[dict[str, Any]], list[tuple[str, SkillRevision]]]:
        if not passes:
            return [], []
        reported, history = self._reported_passes([(agent_id, record) for record in passes])
        changes = self._pass_revisions(agent_id, passes[0], history)
        return reported, changes

    def _reported_passes(
        self,
        passes: Sequence[tuple[str, LibrarianPass]],
    ) -> tuple[list[dict[str, Any]], dict[str, list[SkillRevision]]]:
        """Verify aging and consolidation counts against a single snapshot per owner."""
        history, incomplete = self._recorded_homes(
            *(owner for owner, record in passes if record.archived_revisions or record.run_id),
            report=[record for _, record in passes],
        )
        counts = _verified_pass_counts(passes, history, incomplete=incomplete)
        reported = []
        for (_, record), recovered in zip(passes, counts, strict=True):
            item = record.to_dict()
            if record.ambiguous_start:
                item["ambiguous_start"] = True
            if recovered is None:
                item.update(history_incomplete=True, counts_source="saved_pass")
            else:
                item.update(created=recovered[0], changed=recovered[1], merged=recovered[2])
            reported.append(item)
        return reported, history

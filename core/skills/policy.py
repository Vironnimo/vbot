"""Validated Skill Policy — the central disable/share control plane for Skills.

The Skills domain owns ``<data_dir>/skills/policy.json``: a versioned JSON
document that turns off individual Skill packages (one source and name each, so
a same-named package elsewhere stays on) and marks an Identity Agent's private
Skills as shared with specific other Identity Agents. A missing
file means an empty policy. A malformed file yields diagnostics plus an empty
effective policy instead of breaking startup; the manager surfaces the
diagnostics, and mutations refuse to overwrite it. Another ``format_version`` is
invalid; data from before persistence Generation 1 is refused, not migrated.

Entries this vBot cannot use (a Skill name that is not trigger-safe, an Agent id
that is not an Identity Agent id) are warnings: the effective policy leaves them
out, and mutations write every stored entry back except the one they change.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from core.config_validation import (
    JsonDiagnostic,
    JsonValidationReport,
    add_error,
    child_path,
    decode_json_document,
    validate_json_file,
    validate_string_list,
    warn_unknown_keys,
)
from core.json_documents import (
    JsonDocumentFormat,
    JsonDocumentWriteError,
    json_document,
    json_object,
    validate_format_version,
    write_json_document,
)
from core.skills._shares import ShareBinding, Shares, bound_shares, live_bindings, validate_bindings
from core.skills.skill_validator import SKILL_NAME_TRIGGER_PATTERN
from core.utils.atomic import read_replaced_text
from core.utils.errors import VBotError
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.agents import AgentStore

POLICY_FORMAT_VERSION = 1
_SKILLS_DIRNAME = "skills"
_POLICY_FILENAME = "policy.json"
_POLICY_CACHE_MAX_CHARS = 256 * 1024
# Where a turned-off package is loaded from. ``home`` is the user's global Skill
# home and ``bundled`` the Skills shipped with vBot; ``extension``, ``folder`` and
# ``agent`` packages also name their Extension, configured skill folder or owning
# Identity Agent. Project Skills are turned off in their Project instead.
SKILL_PACKAGE_SOURCES = ("home", "folder", "extension", "bundled", "agent")
# ``disabled_packages`` groups names by source; the three sources with several
# roots are maps keyed by the Extension name, the folder or the Agent id.
_LISTED_SOURCES = {"home": "home", "bundled": "bundled"}
_MAPPED_SOURCES = {"extensions": "extension", "folders": "folder", "agents": "agent"}
_DISABLED_FIELDS = frozenset({*_LISTED_SOURCES, *_MAPPED_SOURCES})
# ``shared`` is keyed by data (owner ids, Skill names), as are the maps of
# ``disabled_packages``; only the root and ``disabled_packages`` have fields.
POLICY_SHAPE = json_document(
    {"disabled_packages", "shared", "unconfirmed_shares", "share_bindings"},
    {"disabled_packages": json_object(_DISABLED_FIELDS)},
)

_LOGGER = get_logger("skills")


class _PolicyStorage(Protocol):
    """The one Storage surface the policy service needs (avoids an import cycle)."""

    @property
    def data_dir(self) -> Path: ...


class SkillPolicyError(VBotError):
    """Raised when the Skill Policy cannot be persisted."""


class SkillPolicyPreflightError(SkillPolicyError):
    """The stored policy was unusable before a dependent mutation began."""


@dataclass(frozen=True, order=True)
class SkillPackageRef:
    """One Skill package: the source it loads from, that source's root, and its name.

    ``location`` names the root where a source has several: the Extension name
    for ``extension``, the configured folder (as written in ``skill_directories``)
    for ``folder`` and the owning Identity Agent id for ``agent``. It is ``None``
    for ``home`` and ``bundled``.

    Policy refs name packages by their visible Skill name. Canonical activation
    and inventory usage refs instead use the concrete package-directory name,
    preserving which package loaded even when frontmatter names collide.
    """

    source: str
    name: str
    location: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        return {"source": self.source, "name": self.name, "location": self.location}

    @classmethod
    def from_dict(cls, data: Any) -> SkillPackageRef:
        if not isinstance(data, dict):
            raise ValueError("Skill package must be an object")
        source, name, location = data.get("source"), data.get("name"), data.get("location")
        if not isinstance(source, str) or not source or not isinstance(name, str) or not name:
            raise ValueError("Skill package source and name must be non-empty strings")
        if location is not None and (not isinstance(location, str) or not location):
            raise ValueError("Skill package location must be a non-empty string or null")
        return cls(source, name, location)


@dataclass(frozen=True)
class SkillPolicy:
    """The validated, in-memory form of the Skill Policy document."""

    disabled_packages: frozenset[SkillPackageRef] = frozenset()
    shared: Shares = field(default_factory=dict)
    bindings: frozenset[ShareBinding] = frozenset()
    unconfirmed: Shares = field(default_factory=dict)

    def for_agents(self, agents: AgentStore | None) -> SkillPolicy:
        """Only live, proven endpoints authorize a package read or write."""
        bindings = live_bindings(agents, self.bindings) if agents is not None else frozenset()
        return replace(self, shared=bound_shares(bindings), bindings=bindings)


@dataclass(frozen=True)
class _StoredPolicy:
    """The modeled fields of the policy document exactly as stored.

    Mutations change one entry here and write the rest back unchanged, including
    entries the effective :class:`SkillPolicy` leaves out.
    """

    disabled_packages: frozenset[SkillPackageRef] = frozenset()
    unconfirmed: Mapping[str, Mapping[str, tuple[str, ...]]] = field(default_factory=dict)
    bindings: frozenset[ShareBinding] = frozenset()

    @classmethod
    def from_document(cls, data: Mapping[str, Any]) -> _StoredPolicy:
        """Both old id lists and outstanding confirmations are non-authorizing."""
        unconfirmed: dict[str, dict[str, tuple[str, ...]]] = {}
        for key in ("shared", "unconfirmed_shares"):
            for owner, skills in (data.get(key) or {}).items():
                pending = unconfirmed.setdefault(owner, {})
                for name, ids in skills.items():
                    pending[name] = (*pending.get(name, ()), *(ids or ()))
        return cls(
            disabled_packages=_stored_package_refs(data.get("disabled_packages") or {}),
            unconfirmed=unconfirmed,
            bindings=frozenset(ShareBinding(*row) for row in data.get("share_bindings", ())),
        )

    def effective(self) -> SkillPolicy:
        """Return the usable entries. Resolving live Agents is never cached."""
        from core.settings import is_valid_agent_id

        unconfirmed: dict[str, dict[str, frozenset[str]]] = {}
        for owner_id, stored_skills in sorted(self.unconfirmed.items()):
            for name, ids in sorted(stored_skills.items()):
                receivers = frozenset(receiver for receiver in ids if is_valid_agent_id(receiver))
                if _is_usable_skill_name(name) and receivers:
                    unconfirmed.setdefault(owner_id, {})[name] = receivers
        return SkillPolicy(
            disabled_packages=frozenset(
                ref for ref in self.disabled_packages if _is_usable_package_ref(ref)
            ),
            unconfirmed=unconfirmed,
            bindings=self.bindings,
        )

    def to_document(self) -> dict[str, Any]:
        """Return the stored lists in the document's canonical (sorted) order."""
        disabled: dict[str, Any] = {field_name: [] for field_name in _LISTED_SOURCES}
        disabled.update({field_name: {} for field_name in _MAPPED_SOURCES})
        listed = {source: field_name for field_name, source in _LISTED_SOURCES.items()}
        mapped = {source: field_name for field_name, source in _MAPPED_SOURCES.items()}
        for ref in sorted(self.disabled_packages):
            if ref.source in listed:
                disabled[listed[ref.source]].append(ref.name)
            elif ref.source in mapped:
                disabled[mapped[ref.source]].setdefault(ref.location, []).append(ref.name)
        # A previous vBot ignores the new fields. Never mirror confirmed or
        # pending grants into the id-only list it would apply on downgrade.
        document: dict[str, Any] = {"disabled_packages": disabled, "shared": {}}
        if self.bindings:
            document["share_bindings"] = [list(row) for row in sorted(self.bindings)]
        if self.unconfirmed:
            document["unconfirmed_shares"] = {
                owner_id: {
                    skill_name: sorted(receivers) for skill_name, receivers in skills.items()
                }
                for owner_id, skills in self.unconfirmed.items()
            }
        return document


def validate_skill_policy_file(policy_path: str | Path) -> JsonValidationReport:
    """Validate the optional persisted ``skills/policy.json`` without consuming it."""
    return validate_json_file(policy_path, _validate_policy_document, missing_ok=True)


def _validate_policy_document(data: Any) -> list[JsonDiagnostic]:
    """Validate one decoded policy document, transport-neutral."""
    diagnostics: list[JsonDiagnostic] = []
    if not isinstance(data, dict):
        add_error(diagnostics, "$", "must be a JSON object")
        return diagnostics
    if not validate_format_version(diagnostics, data, POLICY_FORMAT_VERSION):
        return diagnostics
    from core.settings import is_valid_agent_id

    _validate_disabled_packages(diagnostics, data.get("disabled_packages", {}))
    validate_bindings(diagnostics, data.get("share_bindings", []))
    for field_name in ("shared", "unconfirmed_shares"):
        shared = data.get(field_name, {})
        if shared is not None and not isinstance(shared, dict):
            add_error(diagnostics, f"$.{field_name}", "must be an object keyed by owner agent id")
            continue
        for owner_id, skills in sorted((shared or {}).items()):
            owner_path = child_path(f"$.{field_name}", str(owner_id))
            if not isinstance(skills, dict):
                add_error(diagnostics, owner_path, "must be an object keyed by skill name")
                continue
            for skill_name, receivers in sorted(skills.items()):
                skill_path = child_path(owner_path, str(skill_name))
                _warn_unusable_skill_name(diagnostics, skill_path, skill_name)
                validate_string_list(diagnostics, skill_path, receivers)
                if not isinstance(receivers, list):
                    continue
                for index, receiver in enumerate(receivers):
                    if isinstance(receiver, str) and not is_valid_agent_id(receiver):
                        diagnostics.append(
                            JsonDiagnostic(
                                severity="warning",
                                path=f"{skill_path}[{index}]",
                                message=f"ignoring invalid receiver agent id: {receiver!r}",
                            )
                        )
    warn_unknown_keys(diagnostics, "$", data, POLICY_SHAPE.fields, "key")
    return diagnostics


def _validate_disabled_packages(diagnostics: list[JsonDiagnostic], disabled: Any) -> None:
    """Validate ``disabled_packages``: name lists per source, mapped where needed."""
    from core.settings import is_valid_agent_id

    path = "$.disabled_packages"
    if disabled is None:
        return
    if not isinstance(disabled, dict):
        add_error(diagnostics, path, "must be an object keyed by package source")
        return
    for field_name in _LISTED_SOURCES:
        _validate_name_list(diagnostics, child_path(path, field_name), disabled.get(field_name))
    for field_name, source in _MAPPED_SOURCES.items():
        field_path = child_path(path, field_name)
        roots = disabled.get(field_name)
        if roots is None:
            continue
        if not isinstance(roots, dict):
            add_error(diagnostics, field_path, f"must be an object keyed by {source}")
            continue
        for location, names in sorted(roots.items()):
            location_path = child_path(field_path, str(location))
            if source == "agent" and not is_valid_agent_id(location):
                diagnostics.append(
                    JsonDiagnostic(
                        severity="warning",
                        path=location_path,
                        message=f"ignoring invalid agent id: {location!r}",
                    )
                )
            _validate_name_list(diagnostics, location_path, names)
    warn_unknown_keys(diagnostics, path, disabled, _DISABLED_FIELDS, "package source")


def _validate_name_list(diagnostics: list[JsonDiagnostic], path: str, names: Any) -> None:
    if names is None:
        return
    validate_string_list(diagnostics, path, names)
    if isinstance(names, list):
        for index, name in enumerate(names):
            _warn_unusable_skill_name(diagnostics, f"{path}[{index}]", name)


def _stored_package_refs(disabled: Mapping[str, Any]) -> frozenset[SkillPackageRef]:
    """Read the stored refs of a validated ``disabled_packages`` object."""
    refs: set[SkillPackageRef] = set()
    for field_name, source in _LISTED_SOURCES.items():
        refs.update(SkillPackageRef(source, str(name)) for name in disabled.get(field_name) or ())
    for field_name, source in _MAPPED_SOURCES.items():
        for location, names in (disabled.get(field_name) or {}).items():
            refs.update(SkillPackageRef(source, str(name), str(location)) for name in names or ())
    return frozenset(refs)


def _is_usable_package_ref(ref: SkillPackageRef) -> bool:
    from core.settings import is_valid_agent_id

    if not _is_usable_skill_name(ref.name):
        return False
    return ref.source != "agent" or is_valid_agent_id(ref.location)


def _warn_unusable_skill_name(diagnostics: list[JsonDiagnostic], path: str, name: Any) -> None:
    if isinstance(name, str) and not _is_usable_skill_name(name):
        diagnostics.append(
            JsonDiagnostic(
                severity="warning",
                path=path,
                message=f"ignoring unusable skill name: {name!r}",
            )
        )


def _is_usable_skill_name(name: Any) -> bool:
    return isinstance(name, str) and SKILL_NAME_TRIGGER_PATTERN.fullmatch(name) is not None


POLICY_FORMAT = JsonDocumentFormat(
    name="Skill policy",
    version=POLICY_FORMAT_VERSION,
    shape=POLICY_SHAPE,
    validate=_validate_policy_document,
    sort_keys=True,
)


def _file_state(path: Path) -> tuple[int, int] | None:
    """The modification time and size that tell one version of a file from the next."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


class SkillPolicyService:
    """Load, validate, and mutate ``<data_dir>/skills/policy.json``.

    Reads-modify-write cycles are serialized through one process-local lock and
    persisted with exactly one atomic replace, matching the Settings transaction
    pattern. The scanner only considers subdirectories containing ``SKILL.md``,
    so the policy file inside ``<data_dir>/skills`` never pollutes the pool.
    """

    def __init__(self, storage: _PolicyStorage, *, agents: AgentStore | None = None) -> None:
        self._storage = storage
        self._agents = agents
        self._lock = threading.RLock()
        self._cached_read: tuple[str, SkillPolicy, tuple[str, ...]] | None = None
        # Registries re-read the policy on every rebuild: an unusable file is
        # logged once per file state, and again when it becomes valid.
        self._conditions = LoggedConditions(limit=4)

    @property
    def policy_path(self) -> Path:
        """Return the canonical policy file location."""
        return self._storage.data_dir / _SKILLS_DIRNAME / _POLICY_FILENAME

    def load(self) -> SkillPolicy:
        """Resolve proofs against the live roster each time, never from the file cache.

        A standalone document editor without an Agent store sees declarations only.
        """
        policy, _ = self._read_policy()
        return policy.for_agents(self._agents)

    def load_for_update(self) -> SkillPolicy:
        """Check the stored document before a change that must also update policy.

        Hold exclusive() from this check through the dependent mutation.
        Read-only previews can use the same strict check without reserving it.
        """
        with self._lock:
            try:
                stored = self._read_stored()
            except SkillPolicyError as error:
                raise SkillPolicyPreflightError(str(error)) from error
        return stored.effective().for_agents(self._agents)

    @contextmanager
    def shared_read_guard(self, grant: ShareBinding) -> Iterator[None]:
        """A registry can outlive an archive, restore, rename or revocation."""
        if self._agents is None:
            raise FileNotFoundError(grant.name)
        with self._agents.lifecycle_guard(), self._lock:
            if grant not in self.load().bindings:
                raise FileNotFoundError(grant.name)
            yield

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Keep dependent checks and writes together across policy changes.

        Use only for synchronous worker operations, after the Agent lifecycle
        and Skill authoring guards; never hold this lock across an await.
        """
        with self._lock:
            yield

    def validation_diagnostics(self) -> list[str]:
        """Return human-readable diagnostics from the most recent load."""
        _, diagnostics = self._read_policy()
        return diagnostics

    def set_package_disabled(self, ref: SkillPackageRef, *, disabled: bool) -> SkillPolicy:
        """Turn one Skill package off (``disabled``) or on again."""
        from core.settings import is_valid_agent_id

        self._validate_skill_name(ref.name)
        if ref.source not in SKILL_PACKAGE_SOURCES:
            raise SkillPolicyError(f"Unknown Skill package source: {ref.source!r}")
        if (ref.source in ("home", "bundled")) != (ref.location is None):
            raise SkillPolicyError(f"Skill package source {ref.source!r} has the wrong location")
        if ref.source == "agent" and not is_valid_agent_id(ref.location):
            raise SkillPolicyError("A private Skill package must name a valid Identity Agent id")
        with self._lock:
            stored = self._read_stored()
            refs = stored.disabled_packages - {ref}
            if disabled:
                refs = refs | {ref}
            updated = self._write_policy(
                replace(stored, disabled_packages=refs),
                operation="disable" if disabled else "enable",
                target=f"{ref.source}:{ref.location or ''}/{ref.name}",
            )
        return updated.for_agents(self._agents)

    def set_shared(
        self,
        owner_id: str,
        name: str,
        *,
        shared: bool,
        receivers: list[str] | None = None,
    ) -> SkillPolicy:
        """Share or unshare one of an owner's private Skills with specific Agents.

        When ``shared`` is True, ``receivers`` must list at least one Identity
        Agent id; the skill becomes visible to exactly those agents. When False,
        the entry is removed entirely.
        """
        from core.settings import is_valid_agent_id

        self._validate_skill_name(name)
        if not is_valid_agent_id(owner_id):
            raise SkillPolicyError("Skill owner must be a valid Identity Agent id")
        if shared and (
            not receivers
            or any(
                not is_valid_agent_id(receiver) or receiver == owner_id for receiver in receivers
            )
        ):
            raise SkillPolicyError("Sharing requires valid receiver Agent ids other than the owner")
        agents = self._agents
        with agents.lifecycle_guard() if agents is not None else nullcontext(), self._lock:
            stored = self._read_stored()
            unconfirmed = {owner: dict(skills) for owner, skills in stored.unconfirmed.items()}
            owner_skills = unconfirmed.get(owner_id, {})
            pending = set(receivers or ()) if shared else set()
            grants = set(stored.bindings)
            if agents is not None and agents.exists(owner_id):
                owner_stamp = agents.capture_creation_identity(owner_id)
                grants = {
                    grant
                    for grant in grants
                    if (grant.owner, grant.owner_stamp, grant.name) != (owner_id, owner_stamp, name)
                }
                if shared:
                    # Selecting one former receiver leaves the others visibly off.
                    pending.update(owner_skills.get(name, ()))
                    additions: set[ShareBinding] = set()
                    for receiver in set(receivers or ()):
                        if agents.exists(receiver):
                            additions.add(
                                ShareBinding(
                                    owner_id,
                                    name,
                                    receiver,
                                    owner_stamp,
                                    agents.capture_creation_identity(receiver),
                                )
                            )
                            pending.discard(receiver)
                    if additions != live_bindings(agents, frozenset(additions)):
                        raise SkillPolicyError("Sharing requires unique Agent identities")
                    grants.update(additions)
            if pending:
                owner_skills[name] = tuple(sorted(pending))
                unconfirmed[owner_id] = owner_skills
            elif name in owner_skills:
                del owner_skills[name]
                if not owner_skills:
                    del unconfirmed[owner_id]
            return self._write_policy(
                replace(stored, unconfirmed=unconfirmed, bindings=frozenset(grants)),
                operation="share" if shared else "unshare",
                target=f"{owner_id}/{name}",
            ).for_agents(agents)

    def move_shared(self, owner_id: str, name: str, target: str | None) -> SkillPolicy | None:
        """Move stored shares to a merge target or end them on publication.

        For a Skill merged into another one: ``target`` is then shared with every
        receiver of either Skill, and ``name`` with none. A published Skill
        has no private successor (``target=None``). Returns the new policy,
        or ``None`` when ``name`` was not shared and nothing was written.
        """
        self._validate_skill_name(name)
        if target is not None:
            self._validate_skill_name(target)
        if name == target:
            raise SkillPolicyError("A Skill's shares cannot move to the Skill itself")
        agents = self._agents
        with agents.lifecycle_guard() if agents is not None else nullcontext(), self._lock:
            stored = self._read_stored()
            owner = agents.find(owner_id) if agents is not None else None
            source = frozenset(
                grant
                for grant in stored.bindings
                if owner is not None
                and grant.owner == owner_id
                and grant.owner_stamp == owner.incarnation
                and grant.name == name
            )
            unconfirmed = {key: dict(skills) for key, skills in stored.unconfirmed.items()}
            owner_skills = unconfirmed.get(owner_id, {})
            moved = owner_skills.pop(name, None)
            if moved is None and not source:
                return None
            moved_bindings = stored.bindings - source
            if target is not None:
                moved_bindings |= frozenset(grant._replace(name=target) for grant in source)
                if moved is not None:
                    owner_skills[target] = tuple(sorted({*owner_skills.get(target, ()), *moved}))
            elif moved is not None and not owner_skills:
                del unconfirmed[owner_id]
            return self._write_policy(
                replace(stored, unconfirmed=unconfirmed, bindings=moved_bindings),
                operation="move_shares" if target is not None else "unshare",
                target=f"{owner_id}/{name}->{target}" if target else f"{owner_id}/{name}",
            ).for_agents(agents)

    def references_agent(self, agent_id: str) -> bool:
        """Whether any stored policy entry names an Identity Agent, including stale entries.

        A rename target must be unused so a rollback cannot adopt another Agent's
        policy. Read strictly: a malformed file cannot establish that it is free.
        """
        with self._lock:
            return self._references_agent(self._read_stored(), agent_id)

    def restore_shares(self, source: str, target: str, stamp: str) -> None:
        """Follow one verified restore-as without moving a namesake's references."""
        agents = self._agents
        if source == target or agents is None:
            return
        with agents.lifecycle_guard(), self._lock:
            restored = agents.find(target)
            if restored is None or restored.incarnation != stamp:
                return
            stored = self._read_stored()
            moved = frozenset(grant.retarget(source, target, stamp) for grant in stored.bindings)
            if moved != stored.bindings:
                self._write_policy(
                    replace(stored, bindings=moved),
                    operation="restore_agent",
                    target=f"{source}->{target}",
                )

    def retarget_agent(self, agent_id: str, new_agent_id: str) -> None:
        """Move an Identity Agent's disables, owned shares and received shares.

        Runtime calls this for rename, rollback and startup recovery. One atomic
        write moves every reference; repeating a completed direction writes
        nothing. The target must be unused whenever the source still has entries.
        """
        agents = self._agents
        with agents.lifecycle_guard() if agents is not None else nullcontext(), self._lock:
            stored = self._read_stored()
            moved_agent = agents.find(new_agent_id) if agents is not None else None
            stamp = moved_agent.incarnation if moved_agent is not None else None
            if agent_id == new_agent_id or not self._references_agent(stored, agent_id, stamp):
                return
            if self._references_agent(stored, new_agent_id, stamp):
                raise SkillPolicyError(f"Skill policy already references Agent {new_agent_id!r}")
            moved = _StoredPolicy(
                bindings=frozenset(
                    grant.retarget(agent_id, new_agent_id, stamp) if stamp is not None else grant
                    for grant in stored.bindings
                ),
                disabled_packages=frozenset(
                    SkillPackageRef(ref.source, ref.name, new_agent_id)
                    if ref.source == "agent" and ref.location == agent_id
                    else ref
                    for ref in stored.disabled_packages
                ),
                unconfirmed={
                    new_agent_id if owner == agent_id else owner: {
                        name: tuple(
                            new_agent_id if receiver == agent_id else receiver
                            for receiver in receivers
                        )
                        for name, receivers in skills.items()
                    }
                    for owner, skills in stored.unconfirmed.items()
                },
            )
            self._write_policy(
                moved,
                operation="rename_agent",
                target=f"{agent_id}->{new_agent_id}",
                log_level=logging.DEBUG,
            )

    @staticmethod
    def _references_agent(stored: _StoredPolicy, agent_id: str, stamp: str | None = None) -> bool:
        return (
            agent_id in stored.unconfirmed
            or any(row.names(agent_id, stamp) for row in stored.bindings)
            or any(
                ref.source == "agent" and ref.location == agent_id
                for ref in stored.disabled_packages
            )
            or any(
                agent_id in receivers
                for skills in stored.unconfirmed.values()
                for receivers in skills.values()
            )
        )

    @staticmethod
    def _validate_skill_name(name: str) -> None:
        if not isinstance(name, str) or not SKILL_NAME_TRIGGER_PATTERN.fullmatch(name):
            raise SkillPolicyError("Skill policy requires a trigger-safe Skill name")

    def _read_policy(self) -> tuple[SkillPolicy, list[str]]:
        """Return the effective policy and the diagnostics of the file."""
        path = self.policy_path
        state = _file_state(path)
        try:
            text = read_replaced_text(path)
            cached = self._cached_read
            if cached is not None and cached[0] == text:
                self._log_policy_usable(path)
                return _copy_effective_policy(cached[1]), list(cached[2])
            data = decode_json_document(text)
        except FileNotFoundError:
            self._log_policy_usable(path)
            return SkillPolicy(), []
        except (OSError, ValueError, RecursionError) as error:
            if self._conditions.started(path, state):
                _LOGGER.warning("Ignored unreadable skill policy (path=%s): %s", path, error)
            return SkillPolicy(), [f"Cannot read skill policy {path}: {error}"]
        diagnostics = _validate_policy_document(data)
        messages = [
            f"{diagnostic.severity} {diagnostic.path}: {diagnostic.message}"
            for diagnostic in diagnostics
        ]
        errors = [item for item in diagnostics if item.severity == "error"]
        if errors:
            if all(
                item.path.startswith(("$.share_bindings", "$.unconfirmed_shares"))
                for item in errors
            ):
                # Broken proofs cannot authorize a share or undo an unrelated disable.
                if self._conditions.started(path, state):
                    _LOGGER.warning(
                        "Ignored invalid Skill shares (path=%s): %s", path, "; ".join(messages)
                    )
                disabled = _stored_package_refs(data.get("disabled_packages") or {})
                return _StoredPolicy(disabled_packages=disabled).effective(), messages
            if self._conditions.started(path, state):
                _LOGGER.warning(
                    "Ignored invalid skill policy (path=%s): %s", path, "; ".join(messages)
                )
            return SkillPolicy(), messages
        self._log_policy_usable(path)
        policy = _StoredPolicy.from_document(data).effective()
        if len(text) <= _POLICY_CACHE_MAX_CHARS:
            # Publish one complete entry. A concurrent reader can only reuse
            # it after a successful read of the same text.
            self._cached_read = (text, policy, tuple(messages))
            return _copy_effective_policy(policy), messages
        return policy, messages

    def _log_policy_usable(self, path: Path) -> None:
        if self._conditions.ended(path):
            _LOGGER.info("Skill policy became usable again (path=%s)", path)

    def _read_stored(self) -> _StoredPolicy:
        """Return the stored policy for a mutation; refuse a file that fails to load."""
        path = self.policy_path
        try:
            data = decode_json_document(read_replaced_text(path))
        except FileNotFoundError:
            return _StoredPolicy()
        except (OSError, ValueError, RecursionError) as error:
            raise SkillPolicyError(f"Cannot read skill policy {path}: {error}") from error
        errors = [
            f"{diagnostic.severity} {diagnostic.path}: {diagnostic.message}"
            for diagnostic in _validate_policy_document(data)
            if diagnostic.severity == "error"
        ]
        if errors:
            raise SkillPolicyError(
                f"Cannot update invalid skill policy {path}: {'; '.join(errors)}"
            )
        return _StoredPolicy.from_document(data)

    def _write_policy(
        self,
        stored: _StoredPolicy,
        *,
        operation: str,
        target: str,
        log_level: int = logging.INFO,
    ) -> SkillPolicy:
        try:
            write_json_document(
                self.policy_path,
                stored.to_document(),
                POLICY_FORMAT,
                data_dir=self._storage.data_dir,
            )
        except JsonDocumentWriteError as error:
            raise SkillPolicyError(str(error)) from error
        except OSError as error:
            raise SkillPolicyError(f"Cannot write skill policy: {error}") from error
        policy = stored.effective()
        _LOGGER.log(
            log_level,
            "Applied skill policy change (operation=%s target=%s disabled=%d shared_owners=%d)",
            operation,
            target,
            len(policy.disabled_packages),
            len({grant.owner_stamp for grant in policy.bindings}),
        )
        return policy


def _copy_effective_policy(policy: SkillPolicy) -> SkillPolicy:
    return replace(
        policy, unconfirmed={key: dict(value) for key, value in policy.unconfirmed.items()}
    )

"""Permission Rules: confine what an Agent's Tools may read, change, run and fetch.

Public API of ``core/permissions/``. The rule language (``normalize_permission_rules``,
``resolve_rule_set``) turns stored rule sets into ``PermissionRules``; a
``PermissionBoundary`` built for one Run from the Agent's resolved rules, the
ceilings it inherited and a ``BoundaryContext`` answers every access check with
``None`` (permitted) or a ``PermissionRefusal``. ``PermissionDenied`` carries a
refusal through a Tool; Tools report it as ``permission_denied``.

Decision order for a path: an unsafe form (network or device path, alternate data
stream) is refused lexically unless an allow rule names it; then protected
locations; then a deny rule of any layer; then every layer must permit through its
base or an allow rule (in vBot's data folder only through an allow rule or Session
read folder inside it). Both the lexical and the resolved form of the path must
pass. ``PermissionBoundary.UNRESTRICTED`` (full access) answers every check
without any work.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import ClassVar

from core.permissions._addresses import _host_key, is_own_host, web_target
from core.permissions._compiled import (
    _Area,
    _CompiledLayer,
    _contains,
    _PathRule,
    allowed_paths,
    listed_summary,
)
from core.permissions._context import BoundaryContext, PathLike, expand_layer
from core.permissions._context import ScopedArtifactReads as ScopedArtifactReads
from core.permissions._describe import (
    LayerDescription,
    describe_layer,
    describe_permission_rules,
)
from core.permissions._layers import PermissionCeiling, PermissionLayer, join_ceilings
from core.permissions._paths import (
    LexicalPath,
    NormalizedPath,
    join_lexical,
    lexical_text,
    normalize_access_path,
    path_key,
    patterns_below,
    pruned_away,
    reaches,
    spelled_like,
    split_lexical,
)
from core.permissions._presets import (
    BUILTIN_PERMISSION_PROFILES,
    CUSTOM_PRESET,
    PERMISSION_PRESETS,
    PresetMatch,
    PresetName,
    apply_preset,
    complete_effective_permission_rules,
    custom_permission_profile_name,
    editor_bases,
    matching_preset,
    normalize_custom_permission_profile,
    normalize_permission_profile_name,
    normalize_permission_profiles,
    permission_profile_catalog,
    preset_definitions,
    preset_name,
    resolve_permission_profile,
)
from core.permissions._refusal import (
    HostAccess,
    LayerSource,
    PathAccess,
    PermissionAccess,
    PermissionDenied,
    PermissionRefusal,
    ProtectedLocation,
    RefusalReason,
)
from core.permissions._rules import (
    PERMISSION_RULE_PARTS,
    PLACEHOLDERS,
    RULE_KINDS,
    CommandsBase,
    PermissionRule,
    PermissionRules,
    PermissionRulesError,
    ReadBase,
    RuleKind,
    RuleNormalization,
    RuleSetCheck,
    RuleSetProblem,
    WebBase,
    WriteBase,
    check_permission_rules,
    host_forms,
    host_matches,
    intersect_rule_sets,
    normalize_host,
    normalize_permission_rule,
    normalize_permission_rules,
    parse_permission_rule,
    permission_rules_to_dict,
    resolve_rule_set,
)


@dataclass(frozen=True, slots=True)
class RefusedBelow:
    """What below a folder a boundary may refuse, in the form a Tool result names it.

    ``rules``: the parts of deny rules below the folder, relative to it and
    spelled as the rules write them. ``protected``: protected locations lie
    below it as well.
    """

    rules: tuple[str, ...] = ()
    protected: bool = False

    def __bool__(self) -> bool:
        return bool(self.rules) or self.protected


class PermissionBoundary:
    """The effective, placeholder-free Permission Rules of one Run.

    Build it with :meth:`build`; ``UNRESTRICTED`` stands for full access. The
    instance is immutable.
    """

    UNRESTRICTED: ClassVar[PermissionBoundary]
    __slots__ = (
        "_context",
        "_layers",
        "_compiled",
        "_windows",
        "_workdir",
        "_home",
        "_data_dirs",
        "_workspace",
        "_own_data",
        "_scratch",
        "_readable",
        "_credentials",
        "_scoped_root",
        "_scope_fingerprints",
        "_agent_config",
        "_rule_files",
        "_install_dirs",
        "_own_hosts",
    )

    def __init__(
        self,
        layers: tuple[PermissionLayer, ...] = (),
        context: BoundaryContext | None = None,
    ) -> None:
        self._layers = layers
        self._context = context
        self._compiled: tuple[_CompiledLayer, ...] = ()
        if not layers or context is None:
            self._layers = ()
            return
        windows = context.platform == "win32"
        self._windows = windows
        self._workdir = lexical_text(os.fspath(context.workdir), windows=windows)
        self._home = lexical_text(os.fspath(context.home), windows=windows)
        self._compiled = tuple(
            _CompiledLayer(
                layer,
                scratch=context.scratch_root,
                windows=windows,
                read_folders=context.session_read_folders
                if layer.source in ("agent", "parent")
                else (),
            )
            for layer in layers
        )
        self._data_dirs = _Area.of(os.fspath(context.data_dir), windows=windows)
        self._workspace = _Area.optional(context.workspace, windows=windows)
        self._scratch = _Area.optional(context.scratch_root, windows=windows)
        self._readable = tuple(
            _Area.of(os.fspath(folder), windows=windows) for folder in context.readable_dirs
        )
        self._credentials = tuple(
            _PathRule.of(PermissionRule("Read", pattern), windows=windows)
            for pattern in context.credential_paths
        )
        scoped = context.scoped_artifact_reads
        self._scoped_root = _Area.optional(
            scoped.root if scoped is not None else None, windows=windows
        )
        self._scope_fingerprints = (
            self.scope_fingerprints() if self._scoped_root is not None else frozenset()
        )
        self._agent_config = _Area.optional(context.agent_config, windows=windows)
        # Inside the data directory the Workspace counts only within the Agent's
        # own folder, so a Workspace that contains the data directory opens none of it.
        self._own_data: _Area | None = None
        if context.agent_config is not None:
            config = split_lexical(os.fspath(context.agent_config), windows=windows)
            own = LexicalPath(config.root, config.segments[:-1]).text
            self._own_data = _Area.of(own, windows=windows)
        self._rule_files = _Area.union(
            (*context.rule_files, *(file for layer in layers for file in layer.rule_files)),
            windows=windows,
        )
        self._install_dirs = tuple(
            _Area.of(os.fspath(folder), windows=windows) for folder in context.install_dirs
        )
        self._own_hosts = frozenset(_host_key(host) for host in context.own_hosts)

    @classmethod
    def build(
        cls,
        rules: PermissionRules | None,
        context: BoundaryContext,
        *,
        ceilings: Iterable[PermissionCeiling] = (),
        extension_rules: PermissionRules | None = None,
    ) -> PermissionBoundary:
        """The boundary of one Run: the Agent's resolved rules plus inherited ceilings.

        Placeholders expand against ``context``; a rule whose placeholder has no
        value in this Run is dropped. Without ceilings, rules that restrict nothing
        (:attr:`PermissionRules.restricts`) give the Run full access
        (``UNRESTRICTED``): no protected locations either.
        """
        layers: list[PermissionLayer] = []
        if rules is not None and rules.restricts:
            layers.append(expand_layer(rules, context))
        if extension_rules is not None and extension_rules.restricts:
            layers.append(expand_layer(extension_rules, context).retagged("extension"))
        for ceiling in ceilings:
            layers.extend(ceiling.layers)
        if not layers:
            return cls.UNRESTRICTED
        return cls(tuple(layers), context)

    @property
    def restricted(self) -> bool:
        return bool(self._layers)

    @property
    def limits_writes(self) -> bool:
        """Whether a layer narrows where files may change: a write base or a path deny rule.

        Changes that other Agents see and that no path rule decides, such as of a
        global Skill, are refused then (``skill_manage``).
        """
        return any(
            layer.layer.write != "anywhere" or layer.read_deny or layer.edit_deny
            for layer in self._compiled
        )

    @property
    def layers(self) -> tuple[PermissionLayer, ...]:
        """Every effective layer, including this Run's Scratch Area, the Agent's own first."""
        return tuple(compiled.layer for compiled in self._compiled)

    def scope_fingerprints(self) -> frozenset[str]:
        """Identify effective layers for access to retained resources such as terminals."""
        return frozenset(
            json.dumps([layer.layer.fingerprint, sorted(layer.session_read_folders)])
            if layer.session_read_folders
            else layer.layer.fingerprint
            for layer in self._compiled
        )

    @property
    def context(self) -> BoundaryContext | None:
        return self._context

    @property
    def refuses_approvals(self) -> bool:
        """Whether a call outside these limits is refused without asking anyone."""
        return self._context is not None and self._context.refuses_approvals

    @property
    def loopback_port(self) -> int | None:
        return self._context.loopback_port if self._context is not None else None

    def is_server_host(self, host: str) -> bool:
        """Whether ``host`` reaches the vBot server at ``loopback_port``.

        Loopback names and addresses (:func:`is_own_host`) and, when the server
        listens beyond loopback, the context's ``own_hosts``.
        """
        return is_own_host(host.casefold()) or (
            bool(self._layers) and _host_key(host) in self._own_hosts
        )

    def to_ceiling_dict(self, *, source: LayerSource) -> dict[str, object] | None:
        """This boundary as a ceiling for a Run it causes, or ``None`` for full access.

        The Agent's own layer is stored as ``source`` (``parent`` for a Sub-Agent,
        ``cron`` for a Cron job); inherited layers keep their source.
        """
        ceiling = self.ceiling(source=source)
        return ceiling.to_ceiling_dict() if ceiling is not None else None

    def ceiling(self, *, source: LayerSource) -> PermissionCeiling | None:
        if not self._layers:
            return None
        return PermissionCeiling(
            tuple(
                layer.retagged(source) if layer.source == "agent" else layer
                for layer in self._layers
            )
        )

    def with_read_folder(self, folder: str) -> PermissionBoundary:
        """Preview a local Session exception without changing the delegable layers."""
        assert self._context is not None
        folders = (*self._context.session_read_folders, folder)
        return PermissionBoundary(
            self._layers, replace(self._context, session_read_folders=folders)
        )

    def with_agent_allow(self, rules: Iterable[PermissionRule]) -> PermissionBoundary | None:
        """This boundary with placeholder-free *rules* added to the Agent's own layer.

        ``None`` without an own layer: then only inherited limits restrict the
        Run, and no rule of the Agent's could widen them.
        """
        if not self._layers or self._layers[0].source != "agent":
            return None
        own = self._layers[0]
        extra = tuple(rule for rule in rules if rule not in own.allow)
        widened = replace(own, allow=(*own.allow, *extra))
        return PermissionBoundary((widened, *self._layers[1:]), self._context)

    def check_path(
        self,
        path: PathLike,
        access: PathAccess,
        *,
        base: PathLike | None = None,
        subtree: bool = False,
        glob: str | None = None,
        pruned: Sequence[str] = (),
        git: bool = False,
        deny_only: bool = False,
    ) -> PermissionRefusal | None:
        """Whether ``access`` to ``path`` is permitted; relative paths join ``base``.

        ``base`` defaults to the working directory. ``start_dir`` (the directory a
        process starts in) is decided like reading that directory. ``glob`` (a
        relative pattern in rule syntax, ``*.md``) means the access also reaches
        the entries below ``path`` it matches; ``subtree`` that it reaches
        everything below them, or below ``path`` (a recursive delete or
        listing). A protected location or a deny rule that could match what it
        reaches refuses too, except a deny rule only below a folder whose name
        is in ``pruned``, which the access leaves out at every depth. Such a
        refusal names the denied part in ``PermissionRefusal.below``.
        ``git``: a git operation across the files below ``path`` (``git pull``,
        ``git restore .``, ``git add .``). Below ``path`` only vBot's own
        protected locations refuse, not deny rules or rule files: git changes
        those files as the repository's history does, and refusing every such
        operation in a repository with a deny rule would refuse most git work.
        ``deny_only``: ``path`` is a word that may name a path (a command
        mention), so only protected locations and deny rules apply, and links
        are followed only when it names an existing entry.
        """
        if not self._layers:
            return None
        normalized = normalize_access_path(
            path,
            base=self._base(base),
            home=self._home,
            windows=self._windows,
            follow_missing=not deny_only,
        )
        target = normalized.lexical
        lexical_key = self._key(normalized.lexical)
        resolved_key = self._key(normalized.resolved)
        keys = tuple(dict.fromkeys((lexical_key, resolved_key)))
        shown = normalized.resolved if len(keys) == 2 else None
        hard_keys = keys
        if normalized.unsafe is not None:
            if (not deny_only or shown is not None) and not self._names_exactly(
                resolved_key, access
            ):
                return self.refusal(
                    access, target, "unsafe_form", location=normalized.unsafe, resolved=shown
                )
            if normalized.stream_file is not None:
                # A stream aliases its file even when a command merely mentions it.
                # Check the file and its resolved destination, including missing outputs.
                file = normalize_access_path(
                    normalized.stream_file,
                    base=self._base(base),
                    home=self._home,
                    windows=self._windows,
                )
                file_key = self._key(file.resolved)
                if file.unsafe and not self._names_exactly(file_key, access):
                    return self.refusal(
                        access, target, "unsafe_form", location=file.unsafe, resolved=file.resolved
                    )
                hard_keys = tuple(dict.fromkeys((*keys, self._key(file.lexical), file_key)))
        scoped = self._scoped_grants(hard_keys, access)
        location = self._protected(hard_keys, access, scoped)
        if location is not None:
            return self.refusal(
                access, target, "protected_location", location=location, resolved=shown
            )
        for layer in self._compiled:
            denied = layer.denying_rule(hard_keys, access)
            if denied is not None:
                return self.refusal(
                    access,
                    target,
                    "deny_rule",
                    rule=denied,
                    source=layer.layer.source,
                    resolved=shown,
                )
        # Hard subtree refusals take precedence over a missing base grant, so
        # an approval cannot hide a denied or protected descendant.
        if subtree or glob is not None:
            reach = tuple(path_key(glob, windows=self._windows).split("/")) if glob else ()
            if subtree or not reach:
                reach += ("**",)
            names = frozenset(path_key(name, windows=self._windows) for name in pruned)
            refused = self._subtree_refusal(
                hard_keys, access, target, shown, reach, names, git, scoped
            )
            if refused is not None:
                return refused
            # Reading into the data folder from outside it needs a grant like a
            # direct read there; the hard checks above come first.
            if not deny_only and access != "write" and self._reaches_data_dir(keys, reach):
                first = self._compiled[0].layer
                refusal = self.refusal(
                    access,
                    target,
                    "not_permitted",
                    source=first.source,
                    base=first.read,
                    location="data_dir",
                    resolved=shown,
                )
                assert self._context is not None
                data_dir = lexical_text(os.fspath(self._context.data_dir), windows=self._windows)
                return replace(refusal, below=data_dir)
        for layer in () if deny_only else self._compiled:
            missing = next(
                (
                    key
                    for key in keys
                    if not (
                        key in scoped
                        or self._granted(key, access)
                        or self._layer_permits(layer, key, access)
                    )
                ),
                None,
            )
            if missing is not None:
                return self.refusal(
                    access,
                    target,
                    "not_permitted",
                    source=layer.layer.source,
                    base=layer.layer.write if access == "write" else layer.layer.read,
                    location="data_dir" if self._needs_data_grant(missing, access) else None,
                    resolved=shown,
                )
        return None

    def _subtree_refusal(
        self,
        keys: tuple[str, ...],
        access: PathAccess,
        target: str,
        shown: str | None,
        reach: tuple[str, ...],
        pruned: frozenset[str],
        git: bool,
        scoped: frozenset[str],
    ) -> PermissionRefusal | None:
        """A refusal for what the access reaches below the permitted folder ``keys`` name.

        ``reach`` is the pattern of what it reaches below the folder, as segments.
        """
        protected: list[tuple[ProtectedLocation, _Area | None]] = [
            ("agent_config", self._agent_config)
        ]
        # A folder in a part of the data directory the access may reach (the
        # Scratch Area, the Workspace) has only such parts below. Reads below
        # need a grant instead, which the folder's own check asks for.
        if access == "write" and not all(
            key in scoped or self._data_dir_allowed(key, access) for key in keys
        ):
            protected.append(("data_dir", self._data_dirs))
        if any(
            reaches(key, reach, pattern)
            for rule in self._credentials
            for pattern in rule.keys
            for key in keys
        ):
            return self.refusal(
                access,
                target,
                "protected_location",
                location="vbot_secrets",
                resolved=shown,
                detail="the requested scope includes files that hold vBot's credentials, "
                "access tokens or Agent settings",
            )
        if self._scoped_root is not None and any(
            reaches(key, reach, folder)
            for key in keys
            if key not in scoped
            for folder in self._scoped_root.keys
        ):
            return self.refusal(
                access,
                target,
                "protected_location",
                location="data_dir",
                resolved=shown,
                detail="the requested scope includes part of vBot's protected data folder",
            )
        if access == "write" and not git:
            protected.append(("agent_config", self._rule_files))
        if access == "write":
            protected.extend(("installation", area) for area in self._install_dirs)
        for location, area in protected:
            if area is not None and any(
                reaches(key, reach, folder) for folder in area.keys for key in keys
            ):
                return self.refusal(
                    access,
                    target,
                    "protected_location",
                    location=location,
                    resolved=shown,
                    detail=(
                        "the requested scope includes part of vBot's protected data folder"
                        if location == "data_dir"
                        else "the requested scope includes a protected location"
                    ),
                )
        for layer in () if git else self._compiled:
            rules = layer.denying_rules(access)
            for rule in rules:
                for pattern in rule.keys:
                    for key in keys:
                        if reaches(key, reach, pattern) and not pruned_away(pattern, key, pruned):
                            refusal = self.refusal(
                                access,
                                target,
                                "deny_rule",
                                rule=rule.rule.text,
                                source=layer.layer.source,
                                resolved=shown,
                            )
                            below = sorted(patterns_below(pattern, key))
                            part = target.rstrip("/") + "/" + below[0] if below else target
                            return replace(refusal, below=part.removesuffix("/**"))
        return None

    def refusable_below(self, folder: PathLike, access: PathAccess) -> tuple[str, ...]:
        """Patterns, relative to ``folder``, of what below it may be refused.

        Below a folder the boundary permits, only deny rules, protected locations
        and links leading out can refuse an entry, because bases and allow rules
        always cover whole subtrees. Each pattern uses the rule syntax with ``/``
        separators and covers what it names and everything below; ``**`` stands
        for the whole folder. Together they cover every refused entry except
        links, which a caller checks with :meth:`check_path`. Empty for full
        access and for a folder below which nothing but links can be refused.
        """
        return tuple(dict.fromkeys(pattern for pattern, _ in self._refusable(folder, access)))

    def refused_below(self, folder: PathLike, access: PathAccess) -> RefusedBelow:
        """What below ``folder`` may be refused, as a Tool result names it to the Agent.

        The deny rules' parts as :meth:`refusable_below` gives them, but spelled
        as the rules write them; protected locations only as a flag, since the
        System Prompt names no path of vBot's own.
        """
        rules: dict[str, None] = {}
        protected = False
        for _, spelled in self._refusable(folder, access):
            if spelled is None:
                protected = True
            else:
                rules.setdefault(spelled)
        return RefusedBelow(tuple(rules), protected)

    def _refusable(self, folder: PathLike, access: PathAccess) -> Iterator[tuple[str, str | None]]:
        """Each refusable pattern below ``folder``, with its deny rule's spelling.

        The spelling is ``None`` for a protected location.
        """
        if not self._layers:
            return
        normalized = normalize_access_path(
            folder, base=self._workdir, home=self._home, windows=self._windows
        )
        folders = tuple(
            dict.fromkeys((self._key(normalized.lexical), self._key(normalized.resolved)))
        )
        scoped = self._scoped_grants(folders, access)
        if self._scoped_root is not None:
            for folder in folders:
                if folder not in scoped:
                    for root in self._scoped_root.keys:
                        for pattern in sorted(patterns_below(root, folder)):
                            yield pattern, None
        sources: list[tuple[str, str | None]] = []
        for layer in self._compiled:
            rules = layer.denying_rules(access)
            sources.extend((key, rule.rule.pattern) for rule in rules for key in rule.keys)
        writes = (self._rule_files, *self._install_dirs) if access == "write" else ()
        for area in (self._agent_config, *writes):
            sources.extend((key, None) for key in (area.keys if area is not None else ()))
        sources.extend((key, None) for rule in self._credentials for key in rule.keys)
        # Below a folder outside the readable parts, reading the data folder needs a grant.
        if not all(key in scoped or self._data_dir_allowed(key, access) for key in folders):
            sources.extend((key, None) for key in self._data_dirs.keys)
        for key, written in sources:
            for below in folders:
                for pattern in sorted(patterns_below(key, below)):
                    yield pattern, None if written is None else spelled_like(pattern, key, written)

    def readable_entries(
        self, folder: PathLike, entries: Iterable[os.DirEntry[str]]
    ) -> list[os.DirEntry[str]]:
        """The entries of a listing of the readable ``folder`` that may be read.

        Only links and junctions are checked unless :meth:`refusable_below`
        names something below the folder, so listing a plain permitted folder
        costs no check per entry; full access checks nothing.
        """
        listed = list(entries)
        if not self._layers:
            return listed
        every = bool(self.refusable_below(folder, "read"))
        kept: list[os.DirEntry[str]] = []
        for entry in listed:
            if not every:
                try:
                    linked = entry.is_symlink() or entry.is_junction()
                except OSError:
                    linked = True
                if not linked:
                    kept.append(entry)
                    continue
            if self.check_path(entry.path, "read") is None:
                kept.append(entry)
        return kept

    def check_host(
        self, host: str, access: HostAccess = "web", *, by_program: bool = False
    ) -> PermissionRefusal | None:
        """Whether fetching from ``host`` (``connect``: reaching it at all) is permitted.

        ``Web(...)`` rules decide both; ``connect`` only words the refusal for a
        network program such as ssh. vBot requests the nontransitional IDNA form
        of a name; for a program a command runs (``by_program``), every form it
        may request must pass (``host_forms``).
        """
        if not self._layers:
            return None
        if not host.strip().strip("[]").rstrip("."):
            return self.refusal(
                access, f'"{host}"', "unanalyzable", detail="the address names no host"
            )
        forms = host_forms(host)
        if not forms:
            return self.refusal(
                access,
                f'"{_visible(host)}"',
                "unanalyzable",
                detail="it is not a host name every program reads the same way",
            )
        if not by_program:
            forms = forms[:1]
        for layer in self._compiled:
            for rule in layer.web_deny:
                for form in forms:
                    if host_matches(rule.pattern, form):
                        return self.refusal(
                            access, form, "deny_rule", rule=rule.text, source=layer.layer.source
                        )
        for layer in self._compiled:
            if layer.layer.web != "listed":
                continue
            for form in forms:
                if not any(host_matches(rule.pattern, form) for rule in layer.web_allow):
                    return self.refusal(
                        access, form, "not_permitted", source=layer.layer.source, base="listed"
                    )
        return None

    def require_ssh_access(self) -> None:
        """Refuse remote operations when any layer needs server-side enforcement.

        Host allow rules alone cannot authorize a path reached through SSH.
        An SSH alias can even reach this server under another account, outside
        its protected path and command checks.
        """
        if not self._layers:
            return
        raise PermissionDenied(
            PermissionRefusal(
                "connect",
                "the SSH working directory",
                "unanalyzable",
                detail="vBot cannot enforce these Permission Rules on the SSH host",
                hint="Ask the user to select a local working directory "
                "or an Agent with full access.",
            )
        )

    def check_url(self, url: str, *, by_program: bool = False) -> PermissionRefusal | None:
        """Whether fetching ``url`` (http or https) is permitted (``by_program``: see check_host).

        The vBot server's own loopback port is refused, so an Agent cannot reach
        the server's API to change its own rules.
        """
        if not self._layers:
            return None
        target = web_target(url)
        if target is None:
            return self.refusal(
                "web",
                url.strip(),
                "unanalyzable",
                detail="only http and https URLs with a host and a valid port can be checked",
            )
        if (
            self.loopback_port is not None
            and target.port == self.loopback_port
            and any(self.is_server_host(form) for form in host_forms(target.host))
        ):
            return self.refusal(
                "web", target.authority, "protected_location", location="vbot_server"
            )
        return self.check_host(target.host, by_program=by_program)

    def refusal(
        self,
        access: PermissionAccess,
        target: str,
        reason: RefusalReason,
        *,
        source: LayerSource = "agent",
        rule: str | None = None,
        base: str | None = None,
        location: ProtectedLocation | str | None = None,
        detail: str | None = None,
        resolved: str | None = None,
        hint: str | None = None,
    ) -> PermissionRefusal:
        """A refusal of this boundary with its allowed summary (also for command checks)."""
        return PermissionRefusal(
            access=access,
            target=target,
            reason=reason,
            source=source,
            rule=rule,
            base=base,
            location=location,
            detail=detail,
            resolved=resolved,
            allowed=self.allowed_summary(access),
            hint=hint,
        )

    def allowed_summary(self, access: PermissionAccess) -> tuple[str, ...] | None:
        """The folders, commands or hosts ``access`` may reach; ``None`` for no limit.

        Lists what a restricted layer allows and every other layer permits too,
        and the Workspace, which every layer lets the Agent read and change.
        A folder to work in (``start_dir``) is named without the wildcard part
        of its rule. Skill folders and the Session's own vBot files stay
        readable but are not listed.
        """
        if not self._layers:
            return None
        if access == "command":
            return listed_summary(self._layers, "Shell")
        if access == "web" or access == "connect":
            return listed_summary(self._layers, "Web")
        workspace = self._context.workspace if self._context is not None else None
        return allowed_paths(self._compiled, access, windows=self._windows, workspace=workspace)

    def _base(self, base: PathLike | None) -> str:
        if base is None:
            return self._workdir
        return join_lexical(
            split_lexical(self._workdir, windows=self._windows),
            split_lexical(os.fspath(base), windows=self._windows),
        ).text

    def _key(self, text: str) -> str:
        return path_key(text, windows=self._windows)

    def _granted(self, key: str, access: PathAccess) -> bool:
        # A Workspace around the data directory opens none of it.
        if _contains(self._workspace, key) and not self._needs_data_grant(key, access):
            return True
        return access != "write" and any(area.contains(key) for area in self._readable)

    def _names_exactly(self, key: str, access: PathAccess) -> bool:
        # Every layer refuses unsafe forms by itself, so each must name the path.
        return all(layer.names_exactly(key, access) for layer in self._compiled)

    def _scoped_grants(self, keys: tuple[str, ...], access: PathAccess) -> frozenset[str]:
        context = self._context
        policy = context.scoped_artifact_reads if context is not None else None
        if access == "write" or policy is None or self._scoped_root is None:
            return frozenset()
        return frozenset(
            key
            for key in keys
            for root in self._scoped_root.keys
            if key.startswith(root + "/")
            and policy.allows(key[len(root) + 1 :], self._scope_fingerprints)
        )

    def _protected(
        self, keys: tuple[str, ...], access: PathAccess, scoped: frozenset[str]
    ) -> ProtectedLocation | None:
        for key in keys:
            if self._agent_config is not None and self._agent_config.contains(key):
                return "agent_config"
            if any(rule.matches(key) for rule in self._credentials):
                return "vbot_secrets"
            if access == "write" and self._rule_files.contains(key):
                return "agent_config"
            if access == "write" and any(area.contains(key) for area in self._install_dirs):
                return "installation"
            if key in scoped:
                continue
            # Reading elsewhere in the data folder needs a grant, not protection.
            if _contains(self._scoped_root, key) or (
                access == "write"
                and self._data_dirs.contains(key)
                and not self._data_dir_allowed(key, access)
            ):
                return "data_dir"
        return None

    def _layer_permits(self, layer: _CompiledLayer, key: str, access: PathAccess) -> bool:
        """Whether ``layer`` permits ``key``; in the data folder only by an explicit grant."""
        if self._needs_data_grant(key, access):
            return layer.grants_inside(key, access, self._data_dirs)
        return layer.permits(key, access)

    def _reaches_data_dir(self, keys: tuple[str, ...], reach: tuple[str, ...]) -> bool:
        """Whether an access to ``reach`` below a folder outside the data folder enters it."""
        return any(
            not self._data_dirs.contains(key) and reaches(key, reach, folder)
            for key in keys
            for folder in self._data_dirs.keys
        )

    def _needs_data_grant(self, key: str, access: PathAccess) -> bool:
        return (
            access != "write"
            and self._data_dirs.contains(key)
            and not self._data_dir_allowed(key, access)
        )

    def _data_dir_allowed(self, key: str, access: PathAccess) -> bool:
        """Whether ``key`` lies in a part of the data directory ``access`` may reach."""
        own = _contains(self._workspace, key) and _contains(self._own_data, key)
        if access == "write":
            return own or _contains(self._scratch, key)
        return (
            own
            or _contains(self._scratch, key)
            or any(area.contains(key) for area in self._readable)
        )


PermissionBoundary.UNRESTRICTED = PermissionBoundary()


def normalize_path(
    path: PathLike, *, base: PathLike, home: PathLike, platform: str = sys.platform
) -> NormalizedPath:
    """The lexical and resolved form of ``path`` exactly as every check compares it.

    Relative paths join ``base``; ``~`` expands to ``home``. An unsafe form
    supplied directly is returned without touching the filesystem.
    """
    windows = platform == "win32"
    return normalize_access_path(
        path,
        base=lexical_text(os.fspath(base), windows=windows),
        home=lexical_text(os.fspath(home), windows=windows),
        windows=windows,
    )


def _visible(text: str) -> str:
    """*text* with characters that do not print as an escape, such as a zero-width joiner."""
    return "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in text)


__all__ = [
    "BUILTIN_PERMISSION_PROFILES",
    "CUSTOM_PRESET",
    "PERMISSION_PRESETS",
    "PERMISSION_RULE_PARTS",
    "PLACEHOLDERS",
    "RULE_KINDS",
    "BoundaryContext",
    "CommandsBase",
    "LayerDescription",
    "LayerSource",
    "NormalizedPath",
    "PathAccess",
    "PermissionAccess",
    "PermissionBoundary",
    "PermissionCeiling",
    "PermissionDenied",
    "PermissionLayer",
    "PermissionRefusal",
    "PermissionRule",
    "PermissionRules",
    "PermissionRulesError",
    "PresetMatch",
    "PresetName",
    "ProtectedLocation",
    "ReadBase",
    "RefusalReason",
    "RuleKind",
    "RuleNormalization",
    "RuleSetCheck",
    "RuleSetProblem",
    "WebBase",
    "WriteBase",
    "apply_preset",
    "complete_effective_permission_rules",
    "custom_permission_profile_name",
    "editor_bases",
    "check_permission_rules",
    "describe_layer",
    "describe_permission_rules",
    "intersect_rule_sets",
    "is_own_host",
    "join_ceilings",
    "matching_preset",
    "normalize_custom_permission_profile",
    "normalize_permission_profile_name",
    "normalize_permission_profiles",
    "permission_profile_catalog",
    "normalize_host",
    "normalize_path",
    "normalize_permission_rule",
    "normalize_permission_rules",
    "parse_permission_rule",
    "permission_rules_to_dict",
    "preset_definitions",
    "preset_name",
    "resolve_permission_profile",
    "resolve_rule_set",
]

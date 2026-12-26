"""Run context and placeholder expansion for Permission Rules and previews."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from core.permissions._layers import PermissionLayer
from core.permissions._paths import append_rule_suffix, join_lexical, lexical_text, split_lexical
from core.permissions._rules import PermissionRule, PermissionRules, write_within_read

type PathLike = str | os.PathLike[str]


@dataclass(frozen=True, slots=True)
class ScopedArtifactReads:
    """A protected data-directory category with launch-scoped read grants.

    Its owner decides whether the relative path belongs to an authorized
    artifact subtree, using the current layer fingerprints.
    """

    root: PathLike
    allows: Callable[[str, frozenset[str]], bool]


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundaryContext:
    """The facts of one Run that a boundary needs, supplied by its caller.

    ``workdir`` is the Session's working directory; ``project_root``,
    ``scratch_root`` and ``workspace`` give ``{project}``, ``{scratch}`` and
    ``{workspace}`` (a rule using a missing one is dropped). The Workspace (an
    Identity Agent's own) is readable and writable under every layer, wherever
    the Session works; only deny rules and the protected locations below refuse
    there. ``data_dir`` is never writable except for the Workspace (only within the
    Agent's own folder beside ``agent_config``) and the Scratch Area. Reading it
    needs, in every layer, an allow rule or a Session read folder that lies inside
    it, not just a base, except in those two areas and ``readable_dirs``
    (vBot-owned folders this Session may read, such as its Skill directories and
    artifact folders); a missing grant there is ``not_permitted``, so the user can
    approve it. A ``scoped_artifact_reads`` category requires its own provenance
    even inside an otherwise readable directory. ``credential_paths`` are
    absolute patterns (``*`` matches one name) of files and folders that hold
    vBot's credentials, access tokens and Agent settings: never readable or
    writable, wherever they lie. ``agent_config`` (the Agent's ``agent.json``) is never
    readable or writable, ``install_dirs`` (installation and interpreter) never
    writable. ``rule_files`` are the repository locations a Team member's rules come
    from (its profile, the settings files its translation reads and every location
    where a definition could replace its profile, also missing ones): readable
    where the rules allow, never writable, also under every Run
    that inherits this boundary as a ceiling. ``loopback_port`` is the vBot
    server's own port on loopback; ``own_hosts`` are the further names and
    addresses that reach it on that port when it listens beyond loopback (this
    machine's interface addresses and names, the access configuration's host
    names). ``refuses_approvals``: nobody approves additional access during
    this Run, so a call outside these limits is refused without asking.
    """

    workdir: PathLike
    home: PathLike
    data_dir: PathLike
    project_root: PathLike | None = None
    scratch_root: PathLike | None = None
    workspace: PathLike | None = None
    agent_config: PathLike | None = None
    rule_files: tuple[PathLike, ...] = ()
    install_dirs: tuple[PathLike, ...] = ()
    readable_dirs: tuple[PathLike, ...] = ()
    credential_paths: tuple[str, ...] = ()
    scoped_artifact_reads: ScopedArtifactReads | None = None
    loopback_port: int | None = None
    own_hosts: tuple[str, ...] = ()
    platform: str = sys.platform
    session_read_folders: tuple[str, ...] = ()
    refuses_approvals: bool = False


def expand_layer(rules: PermissionRules, context: BoundaryContext) -> PermissionLayer:
    windows = context.platform == "win32"
    workdir = lexical_text(os.fspath(context.workdir), windows=windows)
    values: dict[str, str | None] = {
        "workdir": workdir,
        "project": _optional_text(context.project_root, windows=windows),
        "scratch": _optional_text(context.scratch_root, windows=windows),
        "workspace": _optional_text(context.workspace, windows=windows),
        "home": lexical_text(os.fspath(context.home), windows=windows),
    }

    patterns = RulePatterns(values, windows, "run")
    read = rules.read or "anywhere"
    return PermissionLayer(
        source="agent",
        read=read,
        write=write_within_read(read, rules.write or "anywhere"),
        commands=rules.commands or "any",
        web=rules.web or "any",
        workdir=workdir,
        scratch=values["scratch"],
        allow=patterns.expand(rules.allow),
        deny=patterns.expand(rules.deny),
        rule_files=tuple(
            dict.fromkeys(
                lexical_text(os.fspath(file), windows=windows) for file in context.rule_files
            )
        ),
    )


def _optional_text(path: PathLike | None, *, windows: bool) -> str | None:
    return None if path is None else lexical_text(os.fspath(path), windows=windows)


@dataclass(slots=True)
class RulePatterns:
    """Expand and deduplicate path rules for a Run or a partial editor preview."""

    values: Mapping[str, str | None]
    windows: bool
    purpose: Literal["run", "preview"]
    inactive: list[str] = field(default_factory=list)

    def expand(self, listed: tuple[PermissionRule, ...] | None) -> tuple[PermissionRule, ...]:
        result: list[PermissionRule] = []
        for rule in listed or ():
            if rule.kind in ("Read", "Edit"):
                pattern = self._pattern(rule.pattern)
                if pattern is None:
                    self.inactive.append(rule.text)
                    continue
                rule = PermissionRule(rule.kind, pattern)
            if rule not in result:
                result.append(rule)
        return tuple(result)

    def _pattern(self, pattern: str) -> str | None:
        if pattern.startswith("{"):
            name, _, rest = pattern[1:].partition("}")
            if name not in self.values and self.purpose == "preview":
                return pattern
            value = self.values.get(name)
            if value is None:
                return None
            text = append_rule_suffix(value, rest)
        elif pattern == "~" or pattern.startswith("~/"):
            home = self.values.get("home")
            if home is None:
                return pattern
            text = append_rule_suffix(home, pattern[1:])
        else:
            text = pattern
        lexical = split_lexical(text, windows=self.windows)
        # A Windows Run binds a root-relative pattern to the working drive.
        # Previews retain the written absolute spelling and unknown placeholders.
        if self.purpose == "preview" and lexical.absolute:
            return lexical.text
        workdir = self.values.get("workdir")
        if workdir is None:
            return "{workdir}/" + lexical.text
        return join_lexical(split_lexical(workdir, windows=self.windows), lexical).text

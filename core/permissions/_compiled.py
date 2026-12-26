"""Compile lexical and resolved path rules once per Permission Boundary."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Literal

from core.permissions._context import PathLike, _optional_text
from core.permissions._layers import PermissionLayer
from core.permissions._paths import (
    LexicalPath,
    compile_pattern,
    has_wildcard,
    is_inside,
    lexical_text,
    literal_prefix,
    path_key,
    resolve_path,
    split_lexical,
)
from core.permissions._refusal import PathAccess
from core.permissions._rules import PermissionRule, host_pattern_covers


@dataclass(frozen=True, slots=True)
class _Area:
    """A folder in its lexical and resolved comparison keys."""

    keys: tuple[str, ...]

    @classmethod
    def of(cls, text: str, *, windows: bool) -> _Area:
        lexical = split_lexical(text, windows=windows)
        keys = [path_key(lexical.text, windows=windows)]
        if lexical.unsafe is None:
            keys.append(path_key(resolve_path(lexical.text, windows=windows).text, windows=windows))
        return cls(tuple(dict.fromkeys(keys)))

    @classmethod
    def optional(cls, path: PathLike | None, *, windows: bool) -> _Area | None:
        return None if path is None else cls.of(os.fspath(path), windows=windows)

    @classmethod
    def union(cls, paths: Iterable[PathLike], *, windows: bool) -> _Area:
        """One area of several paths; empty (containing nothing) without any."""
        keys = (key for path in paths for key in cls.of(os.fspath(path), windows=windows).keys)
        return cls(tuple(dict.fromkeys(keys)))

    def contains(self, key: str) -> bool:
        return any(is_inside(key, folder) for folder in self.keys)


def _contains(area: _Area | None, key: str) -> bool:
    return area is not None and area.contains(key)


@dataclass(frozen=True, slots=True)
class _PathRule:
    rule: PermissionRule
    # Comparison keys of the pattern as written and with its literal prefix resolved.
    keys: tuple[str, ...]
    patterns: tuple[re.Pattern[str], ...]
    literal: str | None
    # Comparison keys of the folder the pattern names before its first wildcard.
    prefixes: tuple[str, ...]

    @classmethod
    def of(cls, rule: PermissionRule, *, windows: bool) -> _PathRule:
        lexical = split_lexical(rule.pattern, windows=windows)
        variants = [lexical.text]
        prefix = literal_prefix(lexical)
        prefixes = [prefix.text]
        if lexical.unsafe is None and prefix.segments:
            resolved = resolve_path(prefix.text, windows=windows)
            rest = lexical.segments[len(prefix.segments) :]
            variants.append(LexicalPath(resolved.root, resolved.segments + rest).text)
            prefixes.append(resolved.text)
        keys = tuple(dict.fromkeys(path_key(variant, windows=windows) for variant in variants))
        literal = None if has_wildcard(lexical.text) else path_key(lexical.text, windows=windows)
        return cls(
            rule,
            keys,
            tuple(compile_pattern(key) for key in keys),
            literal,
            tuple(dict.fromkeys(path_key(text, windows=windows) for text in prefixes)),
        )

    def matches(self, key: str) -> bool:
        return any(pattern.fullmatch(key) is not None for pattern in self.patterns)


class _CompiledLayer:
    __slots__ = (
        "layer",
        "workdir",
        "scratch",
        "read_allow",
        "session_read_folders",
        "edit_allow",
        "read_deny",
        "edit_deny",
        "web_allow",
        "web_deny",
    )

    def __init__(
        self,
        layer: PermissionLayer,
        *,
        scratch: PathLike | None,
        windows: bool,
        read_folders: tuple[str, ...],
    ) -> None:
        self.layer = replace(layer, scratch=_optional_text(scratch, windows=windows))
        # Keep literal lexical roots pinned. A grant must not follow a replacement
        # junction out of the folder the user selected. Both access forms are checked.
        self.session_read_folders = {
            path_key(folder, windows=windows): folder for folder in read_folders
        }
        self.workdir = _Area.of(layer.workdir, windows=windows)
        # A ceiling retains its creator's workdir, but each Run owns its Scratch
        # Area. The stored scratch field stays intact for ceiling round trips.
        self.scratch = _Area.optional(scratch, windows=windows)

        def compiled(rules: tuple[PermissionRule, ...], kind: str) -> tuple[_PathRule, ...]:
            return tuple(_PathRule.of(rule, windows=windows) for rule in rules if rule.kind == kind)

        self.read_allow = compiled(layer.allow, "Read")
        self.edit_allow = compiled(layer.allow, "Edit")
        self.read_deny = compiled(layer.deny, "Read")
        self.edit_deny = compiled(layer.deny, "Edit")
        self.web_allow = tuple(rule for rule in layer.allow if rule.kind == "Web")
        self.web_deny = tuple(rule for rule in layer.deny if rule.kind == "Web")

    def denying_rules(self, access: PathAccess) -> tuple[_PathRule, ...]:
        return self.read_deny + self.edit_deny if access == "write" else self.read_deny

    def denying_rule(self, keys: tuple[str, ...], access: PathAccess) -> str | None:
        for rule in self.denying_rules(access):
            if any(rule.matches(key) for key in keys):
                return rule.rule.text
        return None

    def base_covers_everything(self, access: PathAccess) -> bool:
        return (self.layer.write if access == "write" else self.layer.read) == "anywhere"

    def allowing_rules(self, access: PathAccess) -> tuple[_PathRule, ...]:
        return self.edit_allow if access == "write" else self.read_allow + self.edit_allow

    def permits(self, key: str, access: PathAccess) -> bool:
        if access == "read" and any(is_inside(key, root) for root in self.session_read_folders):
            return True
        if self.base_covers_everything(access) or _contains(self.scratch, key):
            return True
        if (access != "write" or self.layer.write == "work_area") and self.workdir.contains(key):
            return True
        return any(rule.matches(key) for rule in self.allowing_rules(access))

    def grants_inside(self, key: str, access: PathAccess, area: _Area) -> bool:
        """Whether a grant lying inside ``area`` permits reading ``key``, whatever the base.

        A Session read folder (reads only) or an allow rule whose literal folder
        is ``area`` or below it; a wider rule or folder that merely contains
        ``area`` does not count.
        """
        if access == "read" and any(
            area.contains(root) and is_inside(key, root) for root in self.session_read_folders
        ):
            return True
        return any(
            rule.matches(key) and any(area.contains(prefix) for prefix in rule.prefixes)
            for rule in self.read_allow + self.edit_allow
        )

    def names_exactly(self, key: str, access: PathAccess) -> bool:
        rules = self.allowing_rules(access)
        return any(rule.literal is not None and is_inside(key, rule.literal) for rule in rules)

    def candidates(self, access: PathAccess) -> list[str]:
        items: list[str] = []
        if access != "write" or self.layer.write == "work_area":
            items.append(self.layer.workdir)
        if self.layer.scratch is not None:
            items.append(self.layer.scratch)
        rules = self.allowing_rules(access)
        if access == "read":
            items.extend(self.session_read_folders.values())
        items.extend(rule.rule.pattern for rule in rules)
        return items


def allowed_paths(
    layers: tuple[_CompiledLayer, ...],
    access: PathAccess,
    *,
    windows: bool,
    workspace: PathLike | None,
) -> tuple[str, ...] | None:
    """Include the Workspace and candidates permitted by all compiled layers."""
    restricting = [layer for layer in layers if not layer.base_covers_everything(access)]
    if not restricting:
        return None
    items: list[str] = []
    for layer in restricting:
        for candidate in layer.candidates(access):
            folder = literal_prefix(split_lexical(candidate, windows=windows)).text
            shown = folder if access == "start_dir" else candidate
            if shown not in items:
                key = path_key(folder, windows=windows)
                if all(other.permits(key, access) for other in layers):
                    items.append(shown)
    if workspace is not None:
        text = lexical_text(os.fspath(workspace), windows=windows)
        if text not in items:
            items.append(text)
    return tuple(items)


def listed_summary(
    layers: tuple[PermissionLayer, ...], kind: Literal["Shell", "Web"]
) -> tuple[str, ...] | None:
    """Intersect the restrictions of layers with command or web allow lists."""
    restricting = [
        layer for layer in layers if (layer.commands if kind == "Shell" else layer.web) == "listed"
    ]
    if not restricting:
        return None
    items: list[str] = []
    for layer in restricting:
        for rule in layer.allow:
            if rule.kind != kind or rule.pattern in items:
                continue
            if all(
                _listed_in(other, rule.pattern, kind) for other in restricting if other is not layer
            ):
                items.append(rule.pattern)
    return tuple(items)


def _listed_in(layer: PermissionLayer, pattern: str, kind: Literal["Shell", "Web"]) -> bool:
    if kind == "Web":
        return any(
            host_pattern_covers(rule.pattern, pattern) for rule in layer.allow if rule.kind == "Web"
        )
    return any(rule.pattern in ("*", pattern) for rule in layer.allow if rule.kind == "Shell")

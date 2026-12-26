"""Lexical expansion of shell variables, scalar words and filesystem listings."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from core.permissions.commands import _paths
from core.permissions.commands._paths import Unresolvable
from core.permissions.commands._state import (
    Context,
    ListedRoot,
    Listing,
    Location,
    Value,
    environment_key,
)
from core.permissions.commands._syntax import Part, RawCommand, Word


class WordResolver:
    """Resolve shell words against candidate directories and the script's changing environment."""

    def __init__(self, *, env: Mapping[str, str], home: Path) -> None:
        self.env = dict(env)
        self.env_folded = {name.upper(): value for name, value in env.items()}
        self.home = home
        self.msys = _paths.WINDOWS
        # Environment variables a script changed, visible to the shells it starts.
        self.environment_dynamic: set[str] = set()

    def first(self, context: Context, raw: RawCommand) -> Location:
        return context.locations(raw.scope)[0]

    def value(self, context: Context, word: Word, location: Location) -> Value:
        if word.join is not None:
            if context.redefined or context.values_unknown:
                return Value(None, word.source)
            parts = [self.value(context, part, location).text for part in word.join]
            if any(part is None for part in parts) or any(part.items for part in word.join):
                return Value(None, word.source)
            # Join-Path combines provider paths without interpreting the child
            # as a new root. Resolve the resulting path only at its consumer.
            separator = "\\" if _paths.WINDOWS else "/"
            return Value(
                separator.join(
                    (part or "").rstrip("\\/") if index == 0 else (part or "").strip("\\/")
                    for index, part in enumerate(parts)
                ),
                word.source,
            )
        if word.parameter is not None:
            if word.argument is None:
                return Value(word.source, word.source)
            argument = self.value(context, word.argument, location)
            if argument.text is None:
                return Value(None, word.source)
            return Value(f"-{word.parameter}:{argument.text}", word.source)
        if word.items is not None:
            values = [self.value(context, item, location) for item in word.items]
            if any(item.text is None for item in values):
                return Value(None, word.source)
            return Value(",".join(item.text or "" for item in values), word.source)
        pieces: list[str] = []
        for part in word.parts:
            if part.kind == "text":
                pieces.append(part.value)
                continue
            if part.kind == "dynamic":
                return Value(None, word.source)
            resolved = self.variable(context, part.value, location)
            if resolved is None:
                return Value(None, word.source)
            # A quoted variable can share its word with an unquoted wildcard.
            if part.field_split and re.search(r"[ \t\n]", resolved):
                return Value(None, word.source)
            pieces.append(resolved)
        text = "".join(pieces)
        if not text and word.parts and all(part.field_split for part in word.parts):
            return Value(None, word.source)  # Bash drops the entire argument.
        return Value(text, word.source)

    def variable(self, context: Context, name: str, location: Location) -> str | None:
        if context.shell == "bash":
            if name in context.assigned or environment_key(name) in self.environment_dynamic:
                return None
            location = location.expanded_at or location
            if name == "PWD":
                return None if location.cwd is None else str(location.cwd)
            if name == "OLDPWD" and location.previous is not None:
                return str(location.previous)
            if name == "HOME":
                return self.env.get("HOME") or str(self.home)
            return self.environment(name)
        scoped = False
        if (
            context.shell == "powershell"
            and ":" in name
            and name.partition(":")[0]
            in {
                "global",
                "script",
                "local",
                "private",
                "using",
            }
        ):
            scoped = True
            name = name.partition(":")[2]
        if (
            context.shell == "powershell"
            and context.value_scope
            and not scoped
            and (context.value_limit is None or context.value_offset <= context.value_limit)
        ):
            constant = context.constants.get(name)
            if constant is not None and constant[0] < context.value_offset:
                return constant[1]
        if context.environment_changed or name in context.assigned:
            return None
        if name.startswith("env:"):
            variable = name[4:]
            if environment_key(variable) in self.environment_dynamic:
                return None
            if context.shell == "cmd" and variable == "cd":
                return None if location.cwd is None else str(location.cwd)
            return self.environment(variable)
        if name == "home":
            return str(self.home)
        if name == "pwd":
            return None if location.cwd is None else str(location.cwd)
        return None

    def environment(self, name: str) -> str | None:
        if _paths.WINDOWS:
            return self.env_folded.get(name.upper())
        return self.env.get(name)

    def environment_value(self, context: Context, name: str) -> Word | None:
        """A program's environment value: absent, literal, or changed by the script."""
        if context.environment_changed or environment_key(name) in self.environment_dynamic:
            return Word((Part("dynamic", name),), name)
        value = self.environment(name)
        return None if value is None else Word.literal(value, source=name)

    def literal_of(self, context: Context, raw: RawCommand, word: Word | None) -> str | None:
        if word is None:
            return None
        return self.value(context, word, self.first(context, raw)).text

    def resolve_word(
        self, context: Context, raw: RawCommand, word: Word, *, glob: bool
    ) -> list[ListedRoot] | None:
        """The paths a listing word names for every candidate location, None when unknown.

        Each is ``(path, source, pattern)``: a wildcard's literal folder and the
        pattern below it, or the path itself and None.
        """
        resolved: list[ListedRoot] = []
        brace = context.shell == "bash"
        for location in context.locations(raw.scope):
            value = self.value(context, word, location)
            if value.text is None:
                return None
            text = _paths.without_long_prefix(value.text)
            pattern = None
            if glob and _paths.has_glob(text, brace=brace):
                split = _paths.glob_split(text, brace=brace)
                if isinstance(split, Unresolvable):
                    return None
                text, pattern = split
            path = _paths.resolve(
                text,
                location.cwd,
                self.home,
                tilde=word.tilde or context.shell != "bash",
                msys=self.msys and context.shell == "bash",
                drives=dict(location.drives),
            )
            if not isinstance(path, Path):
                return None
            resolved.append((path, word.source, pattern))
        return resolved

    def resolve_listing(
        self,
        context: Context,
        raw: RawCommand,
        roots: Sequence[Word],
        *,
        recursive: bool,
        children: bool = False,
        glob: bool = True,
    ) -> Listing:
        """What a listing of *roots* hands on: with *children*, the entries in each folder."""
        found: list[ListedRoot] = []
        for root in roots:
            resolved = self.resolve_word(context, raw, root, glob=glob)
            if resolved is None:
                return Listing(roots=None)
            for path, source, pattern in resolved:
                if pattern is not None and recursive:
                    pattern = None  # a recursive listing reaches the whole folder
                elif pattern is None and children and not recursive:
                    pattern = "*"
                found.append((path, source, pattern))
        return Listing(roots=found, recursive=recursive)

    def path_or_none(self, text: str | None) -> Path | None:
        if not text:
            return None
        resolved = _paths.resolve(text, None, self.home)
        return resolved if isinstance(resolved, Path) else None

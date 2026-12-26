"""Bind global and per-program options to commands, patterns and access modes."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from core.permissions.commands import _git_metadata, _paths
from core.permissions.commands._directories import change_directory
from core.permissions.commands._nesting import nested_program
from core.permissions.commands._remote import transfer_options
from core.permissions.commands._specs import (
    ATTACHED_OUTPUT_OPTIONS,
    FD_EXEC,
    LISTING_PROGRAMS,
    OUTPUT_OPTIONS,
    PRUNE_OPTIONS,
    AccessKind,
    GlobalOptions,
    ProgramSpec,
)
from core.permissions.commands._state import Context, Listing
from core.permissions.commands._syntax import CallTarget, Part, RawCommand, Word

if TYPE_CHECKING:
    from core.permissions.commands._analysis import Analysis


# A name an exclusion leaves out exactly: no wildcard, no separator inside.
_PRUNED_NAME = re.compile(r"^[^\\/*?\[\]{}!]+/?$")


_FD_PLACEHOLDER = re.compile(r"\{(?:/|//|\.|/\.)?\}")


def handle_fd_exec(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    command: Sequence[Word],
    roots: Sequence[Word],
) -> None:
    """Bind {} to the matching files, including fd's implicit final argument."""
    listing = CallTarget(
        "paths", arguments=tuple(roots) or (Word.literal(".", source=raw.source),), recursive=True
    )
    match = Word((Part("dynamic", "{}"),), "{}", target=listing)
    words = []
    placeholder = False
    for word in command:
        text = analysis.literal_of(context, raw, word)
        if text is not None and _FD_PLACEHOLDER.search(text):
            placeholder = True
            # Only {} itself stays within the search roots. A template can change
            # the directory, command name or shell code depending on the match.
            if text != "{}":
                analysis.unresolve(
                    "command", word.source, "fd runs a command computed when it runs"
                )
                return
            word = match
        words.append(word)
    if not placeholder:
        words.append(match)
    nested_program(analysis, context, raw, words)


def apply_global_options(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    options: GlobalOptions,
    arguments: Sequence[Word],
) -> list[Word]:
    """``git -C dir push``: strip global options and emit the subcommand.

    The command is emitted without them, so ``Shell(git push *)`` matches; a
    directory option moves the subcommand into its folder.
    """
    location = analysis.first(context, raw)
    rest = list(arguments)
    writes: list[Word] = []
    while rest:
        word = rest[0]
        text = analysis.value(context, word, location).text
        if text is None:
            # This word could be another option or the subcommand itself.
            if name.lower() in ("git", "docker"):
                analysis.unresolve(
                    "command", word.source, "the command name is computed when it runs"
                )
            break
        if not text.startswith("-") or text == "-":
            break
        option, equals, attached = text.partition("=") if text.startswith("--") else (text, "", "")
        if len(text) > 2 and not text.startswith("--") and text[:2] in options.attached:
            option, equals, attached = text[:2], "=", text[2:]
        if option in options.flags:
            rest = rest[1:]
            continue
        if option not in options.values:
            break
        if equals:
            value: Word | None = word.part(attached)
            rest = rest[1:]
        else:
            value = rest[1] if len(rest) > 1 else None
            rest = rest[2:]
        if value is None:
            break
        if option in options.directories:
            change_directory(analysis, context, raw, "set", value, keep_old=False)
        elif option in options.reads:
            analysis.access(context, raw, "read", value, glob=False, tier="a")
        elif option in options.writes:
            writes.append(value)
    lowered = name.lower()
    analysis.emit(context, name, rest, raw)
    if writes:
        access: AccessKind = "write"
        if lowered == "git":
            subcommand = [analysis.value(context, word, location).text for word in rest]
            if not _git_metadata.writes(subcommand):
                access = "read"
        for value in writes:
            analysis.access(context, raw, access, value, glob=False, tier="a", subtree=True)
    return rest


def apply_spec(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    spec: ProgramSpec,
    arguments: Sequence[Word],
    *,
    fed: bool = False,
) -> None:
    location = analysis.first(context, raw)
    spelling, name = name, name.lower()
    operands: list[Word] = []
    flags: set[str] = set()
    values: list[tuple[str, Word, AccessKind | None]] = []
    pattern_words: set[int] = set()
    executions: list[list[Word]] = []
    consumed: set[int] = set()
    index = 0
    ended = False
    while index < len(arguments):
        word = arguments[index]
        text = analysis.value(context, word, location).text
        index += 1
        if (
            not ended
            and text is None
            and name in ("fd", "fdfind")
            and word.source.lstrip("'\"").startswith("-")
        ):
            # An attached dynamic value can hide the executable in a pattern slot.
            analysis.unresolve("command", word.source, "fd runs a command computed when it runs")
            continue
        if ended or text is None or not _looks_like_option(text, spec):
            operands.append(word)
            continue
        if text == "--" and not spec.slash:
            ended = True
            continue
        option, equals, attached = text.partition("=") if text.startswith("--") else (text, "", "")
        if spec.slash:
            option, _, attached = text.partition(":")
            flags.add(option.lower())
            flags.add(option)
            if option in spec.values or option.lower() in spec.values:
                kind = spec.values.get(option, spec.values.get(option.lower()))
                if attached:
                    values.append((option, word.part(attached), kind))
                elif index < len(arguments):
                    values.append((option, arguments[index], kind))
                    index += 1
            continue
        if option.startswith("--"):
            flags.add(option)
            if option not in spec.values:
                continue
        else:
            # The first short option taking a value consumes the rest or the next word.
            for position, letter in enumerate(text[1:], 2):
                option = "-" + letter
                flags.add(option)
                if option in spec.values:
                    attached = text[position:]
                    break
            else:
                continue
        if attached or equals:
            value = word.part(attached)
        elif index < len(arguments):
            value = arguments[index]
            index += 1
        else:
            continue
        if name == "rg" and option in ("-e", "--regexp"):
            pattern_words.add(id(arguments[index - 1]))
        if name in ("fd", "fdfind") and option in FD_EXEC:
            # fd gives the command all following words up to a literal semicolon.
            inner = [value]
            while index < len(arguments):
                argument = arguments[index]
                index += 1
                if analysis.value(context, argument, location).text == ";":
                    break
                inner.append(argument)
            executions.append(inner)
            consumed.update(map(id, inner))
            continue
        values.append((option, value, spec.values[option]))
        consumed.add(id(word))
    subtree = spec.subtree or bool(flags & spec.subtree_flags)
    for option, value, _ in values:
        choice = analysis.value(context, value, location).text
        if any(flag.startswith(f"{option}=") for flag in spec.subtree_flags) and (
            choice is None or f"{option}={choice}" in spec.subtree_flags
        ):
            subtree = True  # grep -d recurse
    pruned = _pruned(analysis, context, raw, name, values)
    operand_kind = spec.operands
    if spec.write_flags and (
        flags & spec.write_flags or any(flag.startswith("-i") for flag in flags if name == "sed")
    ):
        operand_kind = "write"
    if name in ("fd", "fdfind"):
        for option, value, _ in values:
            if option in ("-C", "--base-directory"):
                context = replace(context, states=context.states.copy())
                change_directory(analysis, context, raw, "set", value, keep_old=False)
    for option, value, kind in values:
        if kind is not None:
            below = subtree if spec.subtree_values is None else option in spec.subtree_values
            analysis.access(context, raw, kind, value, glob=True, tier="a", subtree=below)
        if option in spec.skip_cancel:
            spec = replace(spec, skip=0)
    if flags & spec.skip_cancel:
        spec = replace(spec, skip=0)
    if name == "rg":
        pattern_words.update(id(word) for word in operands[: spec.skip])
        analysis.emit(context, spelling, arguments, raw, literal_data=pattern_words)
    paths = operands[spec.skip :]
    if name in ("fd", "fdfind"):
        paths.extend(value for option, value, _ in values if option == "--search-path")
        for execution in executions:
            handle_fd_exec(analysis, context, raw, execution, paths)
    if name == "sed":
        from core.permissions.commands._sed import writes_file

        expressions = [word for option, word, _ in values if option in ("-e", "--expression")]
        if spec.skip:
            expressions += operands[: spec.skip]
        for expression in expressions:
            script = analysis.value(context, expression, location).text
            if script is None or writes_file(script):
                analysis.unresolve(
                    "path_write",
                    expression.source,
                    "the sed script can write another file; "
                    "redirect its output to a literal file instead",
                )
    remote: set[int] = set()
    if name in ("rsync", "scp"):
        remote = transfer_options(analysis, context, raw, name, values, paths)
        if name == "rsync" and "--read-batch" in flags:
            operand_kind = "write"
    search = bool(flags & spec.search_flags)
    if operand_kind is not None:
        for position, word in enumerate(paths):
            if position in remote:
                continue  # Keep original positions: the destination can be remote or local.
            kind = operand_kind
            every_depth = search
            if spec.first is not None and position == 0:
                kind = spec.first
            if spec.last is not None and len(paths) >= 2 and position == len(paths) - 1:
                kind, every_depth = spec.last, False  # the destination is one folder
            analysis.access(
                context,
                raw,
                kind,
                word,
                glob=True,
                tier="a",
                subtree=subtree,
                pruned=pruned,
                every_depth=every_depth,
            )
        if spec.last is not None and len(paths) == 1 and spec.slash:
            # copy x / xcopy x: the copy lands in the working directory.
            here = Word.literal(".", source=raw.source)
            analysis.access(context, raw, spec.last, here, glob=False, tier="a")
    default = spec.subtree_default if subtree and spec.default is None else spec.default
    if not paths and default is not None and not fed:
        here = Word.literal(".", source=raw.source)
        analysis.access(
            context,
            raw,
            default,
            here,
            glob=False,
            tier="a",
            subtree=subtree,
            pruned=pruned,
        )
    if fed:
        analysis.pipeline_targets(
            context, raw, "write" if "write" in (spec.operands, spec.last) else "read"
        )
    if raw.pipeline is not None:
        if (
            spec.listing
            and not executions
            and name in LISTING_PROGRAMS
            and not (fed or (raw.pipeline.index > 0 and not paths))
        ):
            roots = paths or [Word.literal(".", source=raw.source)]
            listing = analysis.resolve_listing(
                context, raw, roots, recursive=subtree, children=name in ("ls", "dir")
            )
            context.listings[(raw.pipeline.id, raw.pipeline.index)] = listing
        elif spec.filter and raw.pipeline.index > 0 and not paths:
            context.listings[(raw.pipeline.id, raw.pipeline.index)] = Listing(filter=True)
    # Skipped operands are syntax (grep/rg patterns, sed expressions), not
    # unclassified paths. Do not rediscover them through tier B.
    consumed.update(id(word) for word in operands)
    consumed.update(id(value) for _, value, _ in values)
    consumed.update(pattern_words)
    analysis.tier_b(context, raw, [word for word in arguments if id(word) not in consumed])


def _pruned(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    values: Sequence[tuple[str, Word, AccessKind | None]],
) -> tuple[str, ...]:
    """Folder names an exclusion option leaves out at every depth, where exact.

    A case-sensitive exclusion is not exact where file names ignore case
    (Windows): ``rg -g '!secret'`` would still read ``Secret``.
    """
    table = PRUNE_OPTIONS.get(name)
    if table is None:
        return ()
    location = analysis.first(context, raw)
    names: list[str] = []
    for option, value, _ in values:
        how = table.get(option)
        if how is None:
            continue
        negated, folded = how
        text = analysis.value(context, value, location).text
        if text is None or (_paths.WINDOWS and not folded):
            continue
        if negated:
            if not text.startswith("!"):
                continue
            text = text[1:]
        if _PRUNED_NAME.match(text):
            names.append(text.rstrip("/").lower() if folded else text.rstrip("/"))
    return tuple(dict.fromkeys(names))


def _looks_like_option(text: str, spec: ProgramSpec) -> bool:
    if spec.slash:
        return bool(re.match(r"^/[A-Za-z?+-][^\\/]*$", text))
    return text.startswith("-") and text != "-"


def program_outputs(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    name: str,
    arguments: Sequence[Word],
) -> None:
    """A program without a spec: its ``OUTPUT_OPTIONS`` are writes, the rest tier B mentions."""
    options = OUTPUT_OPTIONS.get(name, frozenset())
    location = analysis.first(context, raw)
    pairs = [(word, analysis.value(context, word, location).text) for word in arguments]
    consumed = _output_values(analysis, context, raw, pairs, options) if options else set()
    rest = [word for word in arguments if id(word) not in consumed]
    analysis.tier_b(context, raw, rest, mentions=True)


def _output_values(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    pairs: Sequence[tuple[Word, str | None]],
    options: frozenset[str],
) -> set[int]:
    """Record the values of *options* as writes; the ids of the words they consumed."""
    consumed: set[int] = set()
    index = 0
    while index < len(pairs):
        word, text = pairs[index]
        index += 1
        if text is None:
            continue
        if text == "--":
            break
        option, equals, attached = text.partition("=")
        value: Word | None = None
        if option in options:
            if equals:
                value = word.part(attached)
            elif index < len(pairs):
                value = pairs[index][0]
                consumed.add(id(value))
                index += 1
        elif text[:2] in options and text[:2] in ATTACHED_OUTPUT_OPTIONS and len(text) > 2:
            value = word.part(text[2:])
        if value is not None:
            consumed.add(id(word))
            # Many name a folder the program fills (pip --target, dotnet -o).
            analysis.access(context, raw, "write", value, glob=False, tier="a", subtree=True)
    return consumed


def _operands(
    pairs: Sequence[tuple[Word, str | None]], values: frozenset[str]
) -> list[tuple[Word, str | None]]:
    """The operands among *pairs*, skipping options and the values of *values*."""
    operands: list[tuple[Word, str | None]] = []
    index = 0
    ended = False
    while index < len(pairs):
        word, text = pairs[index]
        index += 1
        if not ended and text == "--":
            ended = True
            continue
        if not ended and text is not None and text.startswith("-") and text != "-":
            if "=" not in text and text in values:
                index += 1
            continue
        operands.append((word, text))
    return operands

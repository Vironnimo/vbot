"""File operands and inline code checks for Python, Node, Ruby and Perl."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING

from core.permissions.commands import _paths
from core.permissions.commands._program_options import _operands, program_outputs
from core.permissions.commands._specs import PYTHON_SHORT_VALUE_OPTION, VENV_MODULES
from core.permissions.commands._state import Context
from core.permissions.commands._syntax import RawCommand, Word

if TYPE_CHECKING:
    from core.permissions.commands._analysis import Analysis
    from core.permissions.commands._handlers import ProgramInvocation


def _inline_python(analysis: Analysis, raw: RawCommand) -> None:
    analysis.unresolve(
        "inline_code",
        raw.source,
        "the command runs inline Python code",
        hint="Use python --version to check Python, python -m pip show PACKAGE for "
        "package metadata, or python -m json.tool FILE to read and validate JSON. "
        "For a syntax check, use python -m py_compile FILE. If its folder is read-only, "
        "compile a copy in a writable folder. For other tasks, use a Tool or shell "
        "command whose access can be checked.",
    )


def handle_python(call: ProgramInvocation) -> None:
    """python: the script it runs is a read; known ``-m`` modules record their writes."""
    analysis, context, raw = call.analysis, call.context, call.raw
    arguments = call.arguments
    executes_stdin = raw.reads_input
    index = 0
    while index < len(arguments):
        word = arguments[index]
        text = call.text(word)
        if text is None:
            analysis.unresolve("command", raw.source, "Python's entry point is computed at runtime")
            return
        if text == "--":
            index += 1
            break
        if text == "-" or not text.startswith("-"):
            break
        if text == "--check-hash-based-pycs":
            index += 2
            continue
        option = PYTHON_SHORT_VALUE_OPTION.fullmatch(text)
        flags = text[: option.start(1)] if option is not None else text
        if text in {
            "-V",
            "-VV",
            "-h",
            "-?",
            "--version",
            "--help",
            "--help-all",
            "--help-env",
            "--help-xoptions",
        }:
            executes_stdin = False
        elif executes_stdin and not text.startswith("--") and "i" in flags:
            # -i runs input even after a named module or script.
            _inline_python(analysis, raw)
            return
        if option is not None and option[1] in ("W", "X"):
            index += 1 if option[2] else 2
            continue
        if option is not None and option[1] == "c":
            _inline_python(analysis, raw)
            return
        if option is not None:
            attached = option[2]
            module_word = (
                word.part(attached)
                if attached
                else (arguments[index + 1] if index + 1 < len(arguments) else None)
            )
            rest = arguments[index + (1 if attached else 2) :]
            module = call.text(module_word)
            if module is not None:
                _handle_python_module(analysis, context, raw, module.lower(), rest)
                return
            if module_word is not None:
                analysis.unresolve(
                    "command", raw.source, "Python's module name is computed at runtime"
                )
            return
        index += 1
    script = arguments[index] if index < len(arguments) else None
    if script is not None and call.text(script) != "-":
        call.path("read", script)
    elif executes_stdin:
        _inline_python(analysis, raw)
        return
    analysis.tier_b(context, raw, arguments[index + 1 :])


_COMPILEALL_LONG_VALUES = frozenset({"--workers", "--invalidation-mode"})
_COMPILEALL_SHORT_VALUE_LETTERS = frozenset("rdspxijoe")


def _has_help_flag(pairs: Sequence[tuple[Word, str | None]]) -> bool:
    for _, text in pairs:
        if text == "--":
            return False
        if text in ("-h", "--help"):
            return True
    return False


def _expands_glob(context: Context, word: Word, text: str) -> bool:
    if context.shell == "bash":
        return word.glob and _paths.has_glob(text, brace=True)
    return context.shell == "powershell" and word.glob and _paths.has_glob(text, brace=False)


def _handle_python_module(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    module: str,
    rest: Sequence[Word],
) -> None:
    location = analysis.first(context, raw)
    pairs = [(item, analysis.value(context, item, location).text) for item in rest]
    if module in VENV_MODULES:
        operands = _operands(pairs, frozenset({"-p", "--python", "--prompt"}))
        for operand, _ in operands:
            analysis.access(context, raw, "write", operand, glob=False, tier="a", subtree=True)
        return
    if module == "py_compile":
        if _has_help_flag(pairs):
            return
        for operand, text in _operands(pairs, frozenset()):
            if text == "-":
                analysis.unresolve(
                    "path_write", raw.source, "py_compile reads target paths from standard input"
                )
            elif text is None:
                analysis.access(context, raw, "write", operand, glob=False, tier="a")
            elif _expands_glob(context, operand, text):
                for path, source in analysis.access(
                    context, raw, "read", operand, glob=False, tier="a"
                ):
                    analysis.add("write", path, source, subtree=True)
            else:
                for path, source in analysis.access(
                    context, raw, "read", operand, glob=False, tier="a"
                ):
                    analysis.add("write", path.parent / "__pycache__", source, subtree=True)
        return
    if module == "compileall":
        if _has_help_flag(pairs):
            return
        _handle_compileall(analysis, context, raw, pairs)
        return
    if module in ("zipfile", "tarfile"):
        if _has_help_flag(pairs):
            return
        _handle_python_archive(analysis, context, raw, module, pairs)
        return
    if module in ("json.tool", "json"):
        if _has_help_flag(pairs):
            return
        operands = _operands(pairs, frozenset({"--indent"}))
        if operands and operands[0][1] != "-":
            analysis.access(context, raw, "read", operands[0][0], glob=False, tier="a")
        if len(operands) >= 2 and operands[1][1] != "-":
            analysis.access(context, raw, "write", operands[1][0], glob=False, tier="a")
        return
    if module == "ensurepip":
        if _has_help_flag(pairs):
            return
        analysis.unresolve("path_write", raw.source, "ensurepip modifies the Python installation")
        return
    program_outputs(analysis, context, raw, module, rest)


def _handle_compileall(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    pairs: Sequence[tuple[Word, str | None]],
) -> None:
    location = analysis.first(context, raw)
    legacy = False
    list_files: list[Word] = []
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
            if text.startswith("--"):
                if "=" not in text and text in _COMPILEALL_LONG_VALUES:
                    index += 1
                continue
            for pos, letter in enumerate(text[1:], start=1):
                if letter == "b":
                    legacy = True
                elif letter in _COMPILEALL_SHORT_VALUE_LETTERS:
                    attached = text[pos + 1 :]
                    value_word = (
                        word.part(attached)
                        if attached
                        else (pairs[index][0] if index < len(pairs) else None)
                    )
                    if not attached:
                        index += 1
                    if letter == "i" and value_word is not None:
                        list_files.append(value_word)
                    break
            continue
        operands.append((word, text))
    for list_file in list_files:
        if analysis.value(context, list_file, location).text != "-":
            analysis.access(context, raw, "read", list_file, glob=False, tier="a")
        analysis.unresolve(
            "path_write", raw.source, "compileall reads target paths from a list file"
        )
    if not operands and not list_files:
        analysis.unresolve(
            "path_write", raw.source, "compileall without targets writes across sys.path"
        )
        return
    for operand, text in operands:
        if text is None:
            analysis.access(context, raw, "write", operand, glob=False, tier="a", subtree=True)
        elif _expands_glob(context, operand, text):
            for path, source in analysis.access(
                context, raw, "read", operand, glob=False, tier="a"
            ):
                analysis.add("write", path, source, subtree=True)
        elif text.lower().endswith(".py"):
            for path, source in analysis.access(
                context, raw, "read", operand, glob=False, tier="a"
            ):
                if legacy:
                    analysis.add("write", path.with_suffix(".pyc"), source)
                else:
                    analysis.add("write", path.parent / "__pycache__", source, subtree=True)
        else:
            analysis.access(context, raw, "write", operand, glob=False, tier="a", subtree=True)


def _handle_python_archive(
    analysis: Analysis,
    context: Context,
    raw: RawCommand,
    module: str,
    pairs: Sequence[tuple[Word, str | None]],
) -> None:
    mode: str | None = None
    args: list[Word] = []
    index = 0
    while index < len(pairs):
        word, text = pairs[index]
        index += 1
        if text is not None and text.startswith("-") and text != "-":
            option, equals, attached = text.partition("=")
            if option in ("--metadata-encoding", "--filter"):
                if not equals:
                    index += 1
                continue
            if option in ("-v", "--verbose"):
                continue
            if option in ("-c", "--create", "-e", "--extract", "-l", "--list", "-t", "--test"):
                mode = option
                if equals:
                    args.append(word.part(attached))
                continue
            if len(text) > 2 and text[:2] in ("-c", "-e", "-l", "-t"):
                mode = text[:2]
                args.append(word.part(text[2:]))
                continue
            continue
        args.append(word)
    if mode in ("-c", "--create") and args:
        analysis.access(context, raw, "write", args[0], glob=False, tier="a")
        for source in args[1:]:
            analysis.access(context, raw, "read", source, glob=False, tier="a", subtree=True)
    elif mode in ("-e", "--extract") and args:
        analysis.access(context, raw, "read", args[0], glob=False, tier="a")
        targets = args[1:] or (
            [Word.literal(".", source=raw.source)] if module == "tarfile" else []
        )
        for target in targets:
            analysis.access(context, raw, "write", target, glob=False, tier="a", subtree=True)
    elif mode in ("-l", "--list", "-t", "--test") and args:
        analysis.access(context, raw, "read", args[0], glob=False, tier="a")


def _inline_node(analysis: Analysis, raw: RawCommand) -> None:
    analysis.unresolve(
        "inline_code",
        raw.source,
        "the command runs inline JavaScript code",
        hint="Use node --version to check Node. For package exports, inspect the "
        "package metadata or source with your file Tools. For other tasks, use a "
        "Tool or shell command whose access can be checked.",
    )


def _handle_node(call: ProgramInvocation) -> None:
    analysis, context, raw = call.analysis, call.context, call.raw
    arguments = call.arguments
    skip_value = False
    test_runner = False
    executes_stdin = raw.reads_input
    entries: Sequence[Word] = ()
    for index, word in enumerate(arguments):
        if skip_value:
            skip_value = False
            continue
        text = call.text(word)
        if text is None:
            analysis.unresolve("command", raw.source, "Node's entry point is computed at runtime")
            return
        if index == 0 and text == "inspect":
            analysis.unresolve("command", raw.source, "Node's debugger target cannot be verified")
            return
        if text == "--":
            entries = arguments[index + 1 :]
            break
        if text == "-" or not text.startswith("-"):
            entries = arguments[index:]
            break
        if text == "--test":
            test_runner = True
            continue
        option = text.partition("=")[0]
        if option in ("--eval", "--print") or re.match(r"^-[ep]", option):
            _inline_node(analysis, raw)
            return
        takes_value = option in {
            "-r",
            "--require",
            "--import",
            "--loader",
            "--experimental-loader",
            "--env-file",
            "--env-file-if-exists",
            "--input-type",
            "--test-name-pattern",
            "--test-skip-pattern",
            "--test-concurrency",
            "--test-timeout",
            "--test-isolation",
        }
        skip_value = takes_value and "=" not in text
        if text in {
            "--check",
            "-c",
            "--help",
            "-h",
            "--version",
            "-v",
            "--v8-options",
            "--completion-bash",
        }:
            executes_stdin = False
        elif not takes_value and text not in {
            "--no-warnings",
            "--trace-warnings",
            "--enable-source-maps",
            "--no-deprecation",
            "--trace-deprecation",
            "--trace-uncaught",
            "--trace-exit",
            "--use-strict",
            "--experimental-vm-modules",
            "--experimental-strip-types",
            "--no-experimental-strip-types",
        }:
            # Another option can consume the next word or select a different entry mode.
            analysis.unresolve(
                "command",
                raw.source,
                "Node's options do not identify a verifiable entry point",
                hint="Use an explicit entry point and options the permission check can interpret.",
            )
            return
    if entries and call.text(entries[0]) == "-":
        entries = ()
    if test_runner:
        # Discovery can descend into a directory, and every positional input is a target.
        roots = entries or [Word.literal(".", source=raw.source)]
        listing = analysis.resolve_listing(context, raw, roots, recursive=False)
        if listing.roots is None:
            analysis.unresolve(
                "path_read", raw.source, "Node's test targets are computed at runtime"
            )
        else:
            for path, source, pattern in listing.roots:
                # Node expands its own test patterns. Cover all descendants of a wildcard root.
                analysis.add(
                    "read",
                    path,
                    source,
                    subtree=True,
                    glob="*" if pattern else None,
                    enumerated=True,
                )
    elif entries:
        call.path("read", entries[0])
    elif executes_stdin:
        _inline_node(analysis, raw)
        return
    program_outputs(analysis, context, raw, call.name, arguments)


def _handle_script_editor(call: ProgramInvocation) -> None:
    """perl and ruby: ``-i`` edits the file operands in place, as ``sed -i`` does.

    Without ``-e`` the first operand is the script, which they read; the other
    words are mentions as for any program without a spec.
    """
    arguments = call.arguments
    in_place = False
    code = False
    rest: list[Word] = []
    operands: list[Word] = []
    index = 0
    while index < len(arguments):
        word = arguments[index]
        text = call.text(word)
        index += 1
        if text is None or not text.startswith("-") or text == "-" or operands:
            operands.append(word)
            continue
        if text == "--":
            operands.extend(arguments[index:])
            break
        rest.append(word)
        for position, letter in enumerate(text[1:], start=1):
            if letter == "i":
                in_place = True
                break  # the rest of the bundle is the backup suffix
            if letter in "eE":
                code = True
                if position == len(text) - 1 and index < len(arguments):
                    index += 1  # the code is the next word
                break
            if letter in "IMmxdDCF0l":
                break  # the rest of the bundle is this option's value
    if not code and operands:
        call.path("read", operands.pop(0))
    if in_place:
        for word in operands:
            call.path("write", word, glob=True)
    else:
        rest += operands
    call.analysis.tier_b(call.context, call.raw, rest, mentions=True)

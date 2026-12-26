"""Programs whose arguments need more than a ``ProgramSpec``: find, tar, dd, unzip,
curl and wget, icacls and attrib, git, python, and programs that reach other hosts.

Each handler gets the program's arguments after its name (and, for programs
with ``GLOBAL_OPTIONS``, after those) and records accesses, URLs and hosts on
the ``Analysis``. ``_program_options.py`` handles programs without a spec.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from core.permissions.commands import _git_files, _git_metadata, _paths
from core.permissions.commands._docker import handle_docker
from core.permissions.commands._downloads import _handle_download
from core.permissions.commands._interpreters import _handle_node, _handle_script_editor
from core.permissions.commands._program_options import _operands, _output_values, apply_spec
from core.permissions.commands._remote import add_network_target, handle_remote_shell, is_local
from core.permissions.commands._specs import (
    POSIX_SHELLS,
    PROGRAMS,
    AccessKind,
)
from core.permissions.commands._state import Context, relative_to
from core.permissions.commands._syntax import Part, RawCommand, Word

if TYPE_CHECKING:
    from core.permissions.commands._analysis import Analysis


@dataclass(frozen=True, slots=True)
class ProgramInvocation:
    """One special handler's view after wrappers and global options have taken effect."""

    analysis: Analysis
    context: Context
    raw: RawCommand
    name: str
    arguments: Sequence[Word]
    fed: bool  # xargs supplies additional operands from the pipeline.

    def text(self, word: Word | None) -> str | None:
        """Resolve an option or operand in the current scope, including directory changes."""
        return self.analysis.literal_of(self.context, self.raw, word)

    def texts(self) -> list[str | None]:
        return [self.text(word) for word in self.arguments]

    def path(
        self,
        kind: AccessKind,
        word: Word,
        *,
        glob: bool = False,
        subtree: bool = False,
        every_depth: bool = False,
    ) -> None:
        """Record a known path operand as tier A against every candidate directory."""
        self.analysis.access(
            self.context,
            self.raw,
            kind,
            word,
            tier="a",
            glob=glob,
            subtree=subtree,
            every_depth=every_depth,
        )


type Handler = Callable[[ProgramInvocation], None]


def _handle_certutil(call: ProgramInvocation) -> None:
    """The conversion verbs take an input, an output, then an optional numeric format."""
    analysis, raw = call.analysis, call.raw
    arguments = call.arguments
    operands: list[Word] = []
    conversion = ""
    words = iter(arguments)
    for word in words:
        text = (call.text(word) or "").lower()
        switch = text[1:] if text.startswith(("-", "/")) else ""
        if switch in ("pin", "sid"):
            next(words, None)
        elif switch in ("decode", "encode", "decodehex", "encodehex"):
            conversion = switch
        elif not conversion or switch in (
            "f",
            "unicode",
            "gmt",
            "seconds",
            "v",
            "privatekey",
            "nocr",
            "nocrlf",
            "unicodetext",
        ):
            continue
        elif text.startswith("-"):
            analysis.unresolve(
                "path_write", word.source, "the certutil options do not identify one output file"
            )
        else:
            operands.append(word)
    if not conversion:
        apply_spec(
            analysis, call.context, raw, call.name, PROGRAMS[call.name], arguments, fed=call.fed
        )
        return
    if len(operands) > 2 and not (len(operands) == 3 and conversion.endswith("hex")):
        analysis.unresolve(
            "path_write", raw.source, "the certutil options do not identify one output file"
        )
        return
    for index, word in enumerate(operands[:2]):
        call.path("write" if index else "read", word)


def _handle_find(call: ProgramInvocation) -> None:
    analysis, context, raw = call.analysis, call.context, call.raw
    arguments = call.arguments
    texts = call.texts()
    roots: list[Word] = []
    index = 0
    while (
        index < len(arguments) and texts[index] is not None and texts[index] in ("-H", "-L", "-P")
    ):
        index += 1
    while index < len(arguments):
        text = texts[index]
        if text is not None and (text.startswith("-") or text in ("(", "!", ")")):
            break
        roots.append(arguments[index])
        index += 1
    roots = roots or [Word.literal(".", source=raw.source)]
    writes = False
    expression = list(zip(arguments[index:], texts[index:], strict=True))
    position = 0
    while position < len(expression):
        _, text = expression[position]
        position += 1
        if text == "-delete":
            writes = True
        elif text in ("-fprint", "-fprint0", "-fprintf", "-fls"):
            if position < len(expression):
                call.path("write", expression[position][0])
        elif text in ("-exec", "-execdir", "-ok", "-okdir"):
            start = position
            while position < len(expression) and expression[position][1] not in (";", "+"):
                position += 1
            inner = expression[start:position]
            position += 1
            if inner:
                inner_name = inner[0][1]
                if inner_name is None:
                    analysis.unresolve(
                        "command", raw.source, "find -exec runs a command computed when it runs"
                    )
                    continue
                program = _paths.program_name(inner_name)
                spec = PROGRAMS.get(program.lower())
                others = [word for word, value in inner[1:] if value != "{}"]
                analysis.emit(context, program, others, raw)
                if (
                    spec is None
                    or "write" in (spec.operands, spec.last)
                    or program.lower() in POSIX_SHELLS
                ):
                    writes = True
                analysis.tier_b(context, raw, others)
    for root in roots:
        call.path("read", root, glob=True, subtree=True)
        if writes:
            call.path("write", root, glob=True, subtree=True)
    if raw.pipeline is not None:
        listing = analysis.resolve_listing(context, raw, roots, recursive=True)
        context.listings[(raw.pipeline.id, raw.pipeline.index)] = listing


def _handle_tar(call: ProgramInvocation) -> None:
    arguments = call.arguments
    archive: Word | None = None
    directory: Word | None = None
    mode = "list"
    operands: list[Word] = []
    index = 0
    while index < len(arguments):
        word = arguments[index]
        text = call.text(word)
        index += 1
        if text is None:
            operands.append(word)
            continue
        letters = ""
        if text.startswith("--"):
            option, _, attached = text.partition("=")
            if option in ("--file", "--directory"):
                value = (
                    word.part(attached)
                    if attached
                    else (arguments[index] if index < len(arguments) else None)
                )
                if not attached:
                    index += 1
                if option == "--file":
                    archive = value
                else:
                    directory = value
            elif option in ("--extract", "--get"):
                mode = "extract"
            elif option in ("--create", "--append", "--update", "--concatenate"):
                mode = "create"
            continue
        if text.startswith("-") or (index == 1 and re.match(r"^[A-Za-z]+$", text)):
            letters = text.lstrip("-")
            for position, letter in enumerate(letters):
                if letter == "x":
                    mode = "extract"
                elif letter in "cru":
                    mode = "create"
                elif letter in "fC":
                    rest = letters[position + 1 :]
                    value = (
                        word.part(rest)
                        if rest
                        else (arguments[index] if index < len(arguments) else None)
                    )
                    if not rest:
                        index += 1
                    if letter == "f":
                        archive = value
                    else:
                        directory = value
                    break
            continue
        operands.append(word)
    target = directory or Word.literal(".", source=call.raw.source)
    if mode == "extract":
        if archive is not None:
            call.path("read", archive)
        call.path("write", target, subtree=True)
    elif mode == "create":
        if archive is not None:
            call.path("write", archive)
        for operand in operands:
            call.path("read", relative_to(operand, directory), glob=True, subtree=True)
    elif archive is not None:
        call.path("read", archive)


def _dd_prefix(call: ProgramInvocation, word: Word) -> tuple[str | None, tuple[Part, ...]]:
    """Expand through if= or of=, keeping later parts for each possible directory."""
    if word.items is not None or word.join is not None or word.parameter is not None:
        return call.text(word), ()
    prefix = ""
    for index, part in enumerate(word.parts):
        # A variable can supply part of the option name or include the '='.
        text = call.text(Word((Part("text", prefix), part), word.source))
        if text is None or len(text) >= 3:
            return text, word.parts[index + 1 :]
        prefix = text
    return prefix, ()


def _handle_dd(call: ProgramInvocation) -> None:
    for word in call.arguments:
        prefix, rest = _dd_prefix(call, word)
        if prefix is None:
            if word.source.startswith(("of=", "if=")):
                call.analysis.unresolve(
                    "path_write" if word.source.startswith("of=") else "path_read",
                    word.source,
                    "the path is computed when it runs",
                )
            continue
        if prefix.startswith(("if=", "of=")):
            path = Word((Part("text", prefix[3:]), *rest), word.source, glob=word.glob)
            call.path("read" if prefix.startswith("if=") else "write", path)


def _handle_unzip(call: ProgramInvocation) -> None:
    arguments = call.arguments
    texts = call.texts()
    destination: Word | None = None
    listing_only = False
    archive: Word | None = None
    index = 0
    while index < len(arguments):
        text = texts[index]
        if text == "-d" and index + 1 < len(arguments):
            destination = arguments[index + 1]
            index += 2
            continue
        if text is not None and text.startswith("-"):
            listing_only = (
                listing_only
                or any(letter in text for letter in "lvtZ")
                and not text.startswith("--")
            )
            if text == "-x":
                break
        elif archive is None:
            archive = arguments[index]
        index += 1
    if archive is not None:
        call.path("read", archive, glob=True)
    if not listing_only:
        call.path("write", destination or Word.literal(".", source=call.raw.source), subtree=True)


def _handle_acl(call: ProgramInvocation) -> None:
    """icacls and attrib: distinguish ACL inspection from a possible change."""
    arguments = call.arguments
    icacls = call.name == "icacls"
    texts = call.texts()
    recursive = any((text or "").lower() in ("/t", "/s") for text in texts)
    inspect = icacls and not call.fed and _icacls_inspection(texts[1:])
    index = 0
    files = 0
    while index < len(arguments):
        word, text = arguments[index], texts[index]
        index += 1
        lowered = (text or "").lower()
        if icacls and lowered in ("/save", "/restore") and index < len(arguments):
            kind: AccessKind = "write" if lowered == "/save" else "read"
            call.path(kind, arguments[index])
            index += 1
            continue
        if icacls and lowered.split(":", 1)[0] in _ICACLS_VALUES:
            index += 1
            continue
        if text is not None and (
            text.startswith(("/", "+")) or (text.startswith("-") and not icacls)
        ):
            continue
        if icacls and files:
            continue  # icacls names one file or folder; later words are values
        files += 1
        # attrib /s and icacls /t apply the name in every subfolder.
        kind = "read" if inspect and index == 1 else "write"
        call.path(kind, word, glob=True, subtree=recursive, every_depth=recursive)


def _icacls_inspection(options: Sequence[str | None]) -> bool:
    # Only a known read-only form can relax the target check. /save writes
    # the ACL file separately. A dynamic word can supply a mutating switch.
    remaining = iter(options)
    for option in remaining:
        flag = (option or "").lower()
        if flag in ("/save", "/findsid"):
            value = next(remaining, None)
            if not value or value.startswith(("/", "-")):
                return False
        elif flag not in ("/t", "/c", "/l", "/q", "/verify"):
            return False
    return True


_ICACLS_VALUES = frozenset(
    {"/grant", "/deny", "/remove", "/setintegritylevel", "/setowner", "/findsid", "/substitute"}
)


# git -------------------------------------------------------------------------

_GIT_REMOTES = frozenset({"clone", "fetch", "pull", "push", "ls-remote", "remote", "submodule"})
_GIT_CLONE_VALUES = frozenset(
    {
        "-b", "--branch", "-o", "--origin", "--depth", "--reference", "--reference-if-able",
        "-c", "--config", "--template", "--separate-git-dir", "-u", "--upload-pack", "-j",
        "--jobs", "--filter", "--shallow-since", "--shallow-exclude", "--bundle-uri",
        "--server-option", "--ref-format",
    }
)  # fmt: skip
_GIT_INIT_VALUES = frozenset(
    {
        "--template",
        "--separate-git-dir",
        "-b",
        "--initial-branch",
        "--object-format",
        "--ref-format",
    }
)
_GIT_OUTPUTS = frozenset({"-o", "--output", "--output-directory"})


def handle_git(call: ProgramInvocation) -> None:
    """git after its global options: what it changes and reads, clone targets, remote hosts."""
    analysis, context, raw = call.analysis, call.context, call.raw
    arguments = call.arguments
    texts = call.texts()
    subcommand = (texts[0] or "") if texts else ""
    rest = list(zip(arguments[1:], texts[1:], strict=True))
    writing = _git_metadata.writes(texts)
    _git_metadata.environment_paths(analysis, context, raw, writing=writing)
    if _git_metadata.handle_files(
        analysis, context, raw, subcommand, arguments[1:], texts[1:], writing=writing
    ):
        return
    operands = _operands(rest, _GIT_CLONE_VALUES | _GIT_INIT_VALUES | _GIT_OUTPUTS)
    consumed: set[int] = set()
    if subcommand in _GIT_REMOTES:
        for word, text in operands:
            if text is not None and add_network_target(analysis, text, word.source):
                consumed.add(id(word))
    if subcommand == "clone":
        remote = operands[0] if operands else None
        targets = operands[1:]
        if targets:
            call.path("write", targets[0][0], subtree=True)
            consumed.add(id(targets[0][0]))
        else:
            folder = _repository_name(remote[1] if remote is not None else None)
            call.path(
                "write", Word.literal(folder or ".", source=raw.source), subtree=folder is not None
            )
        if remote is not None and remote[1] is not None and is_local(remote[1]):
            call.path("read", remote[0], subtree=True)
            consumed.add(id(remote[0]))
    elif subcommand == "init":
        target = operands[0][0] if operands else Word.literal(".", source=raw.source)
        call.path("write", target)
        consumed.update(id(word) for word, _ in operands[:1])
    elif subcommand == "worktree" and operands and operands[0][1] == "add" and len(operands) > 1:
        call.path("write", operands[1][0], subtree=True)
        consumed.add(id(operands[1][0]))
    else:
        if writing:
            consumed |= _git_files.changed_files(analysis, context, raw, subcommand, rest)
        consumed |= _git_files.read_files(analysis, context, raw, subcommand, rest)
    outputs = _GIT_OUTPUTS | {"--build-fake-ancestor"} if subcommand == "apply" else _GIT_OUTPUTS
    consumed |= _output_values(analysis, context, raw, rest, outputs)
    analysis.tier_b(context, raw, [word for word in arguments[1:] if id(word) not in consumed])


def _repository_name(remote: str | None) -> str | None:
    """The folder ``git clone <remote>`` creates (``https://x/y.git`` -> ``y``)."""
    if not remote:
        return None
    name = re.split(r"[\\/:]", remote.rstrip("\\/"))[-1]
    name = name.removesuffix(".git")
    return name if name and name not in (".", "..") else None


def _handle_ln(call: ProgramInvocation) -> None:
    """ln [-s] target... link: each target is linked (``Analysis.link``)."""
    raw = call.raw
    pairs = [(word, call.text(word)) for word in call.arguments]
    symbolic = any(
        text is not None
        and (text == "--symbolic" or (re.match(r"^-[A-Za-z]+$", text) is not None and "s" in text))
        for _, text in pairs
    )
    folder: Word | None = None
    for index, (word, text) in enumerate(pairs):
        if text in ("-t", "--target-directory") and index + 1 < len(pairs):
            folder = pairs[index + 1][0]
        elif text is not None and text.startswith("--target-directory="):
            folder = word.part(text.partition("=")[2])
    operands = [word for word, _ in _operands(pairs, frozenset({"-t", "--target-directory", "-S"}))]
    if folder is None and len(operands) >= 2:
        folder = operands.pop()
    for target in operands:
        if folder is None:
            text = call.text(target) or ""
            link = Word.literal(
                re.split(r"[\\/]", text.rstrip("/\\"))[-1] or ".",
                source=raw.source,
                glob=target.glob,
            )
        else:
            link = folder
        call.analysis.link(call.context, raw, link, target, hard=not symbolic)


def _handle_forfiles(call: ProgramInvocation) -> None:
    """forfiles /p folder /m mask /s /c command: reads what it finds, runs /c on each."""
    raw = call.raw
    arguments = call.arguments
    folder: Word | None = None
    mask: Word | None = None
    recursive = False
    index = 0
    while index < len(arguments):
        option = (call.text(arguments[index]) or "").lower()
        index += 1
        if option == "/s":
            recursive = True
        elif option in ("/p", "/m", "/c", "/d"):
            value = arguments[index] if index < len(arguments) else None
            index += 1
            if option == "/c":
                call.analysis.unresolve(
                    "command",
                    raw.source,
                    "forfiles fills in its /c command for each file it finds when it runs",
                )
            elif option == "/p":
                folder = value
            elif option == "/m":
                mask = value
    target = mask or Word.literal("*", source=raw.source)
    target = relative_to(target, folder or Word.literal(".", source=raw.source))
    call.path("read", target, glob=True, subtree=recursive, every_depth=recursive)


HANDLERS: Mapping[str, Handler] = {
    "node": _handle_node,
    "nodejs": _handle_node,
    "docker": handle_docker,
    "forfiles": _handle_forfiles,
    "ln": _handle_ln,
    "perl": _handle_script_editor,
    "ruby": _handle_script_editor,
    "icacls": _handle_acl,
    "attrib": _handle_acl,
    "find": _handle_find,
    "certutil": _handle_certutil,
    "tar": _handle_tar,
    "bsdtar": _handle_tar,
    "dd": _handle_dd,
    "unzip": _handle_unzip,
    "curl": _handle_download,
    "wget": _handle_download,
    "git": handle_git,
    "ssh": handle_remote_shell,
    "sftp": handle_remote_shell,
    "mosh": handle_remote_shell,
    "telnet": handle_remote_shell,
}
# Python interpreters, handled by handle_python.
PYTHONS = re.compile(r"^(?:python[\d.]*w?|py|pythonw)$", re.IGNORECASE)

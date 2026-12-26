"""From lowered scripts to a ``CommandPlan``: the walk, programs, words and paths.

One ``Analysis`` per analyzed command line. It walks the lowered commands in
source order and keeps, per bash subshell scope, the set of folders the shell
may be in (``_directories.py``; a ``cd`` that may fail keeps the old folder as
a candidate). Each command is canonicalized (aliases, program basenames,
wrappers, runners, global options), nested shells are analyzed recursively
(``_nesting.py``), and paths come from the tier A specs of known commands
(``_specs.py``, ``_handlers.py``, ``_cmdlets.py``, ``_dotnet.py``) or, for
other commands, from words that are clearly paths (tier B).

The analysis is synchronous and runs on a worker thread (``commands.py``);
``powershell`` is the blocking call that has the PowerShell helper parse a
script.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from core.permissions.commands import _cmdlets, _dotnet, _paths
from core.permissions.commands._directories import (
    bash_directory,
    change_directory,
    cmd_directory,
    switch_drive,
)
from core.permissions.commands._environment import controls_command_execution
from core.permissions.commands._handlers import (
    HANDLERS,
    PYTHONS,
    ProgramInvocation,
    git_writes,
    handle_fd_exec,
    handle_python,
    program_outputs,
)
from core.permissions.commands._nesting import nested, nested_shell, unwrap, unwrap_runner
from core.permissions.commands._paths import Unresolvable
from core.permissions.commands._remote import transfer_options
from core.permissions.commands._specs import (
    CMD_BUILTINS,
    CMD_INTERNALS,
    ELEVATING_WRAPPERS,
    FD_EXEC,
    GLOBAL_OPTIONS,
    LISTING_PROGRAMS,
    POSIX_SHELLS,
    POWERSHELLS,
    PROGRAMS,
    PRUNE_OPTIONS,
    RUNNERS,
    TRANSPARENT_WRAPPERS,
    AccessKind,
    GlobalOptions,
    ProgramSpec,
)
from core.permissions.commands._state import (
    SOURCE_LIMIT,
    UNRESOLVED_KIND,
    Context,
    ListedRoot,
    Listing,
    Location,
    Value,
    environment_key,
    items,
    joined_path,
    sibling,
)
from core.permissions.commands._syntax import Part, Pipeline, RawCommand, Script, Word
from core.permissions.commands.commands import (
    MAX_COMMAND_LINE_CHARS,
    MAX_NESTING_DEPTH,
    CommandPlan,
    CommandWord,
    PathAccessKind,
    PlannedPathAccess,
    ShellKind,
    SimpleCommand,
    UnresolvedElement,
    UnresolvedKind,
)

_URL = re.compile(r"https?://[^\s'\"<>`]+", re.IGNORECASE)
_ESCAPED_WHITESPACE = re.compile(r"\\[nrt]")
_DRIVE_FUNCTION = re.compile(r"^([A-Za-z]):$")
# cmd ends a built-in command's name at the first of these (``cd..``, ``cd\``, ``echo.``).
_CMD_NAME_END = re.compile(r"[.\\/:=;,+(]")
# A name an exclusion leaves out exactly: no wildcard, no separator inside.
_PRUNED_NAME = re.compile(r"^[^\\/*?\[\]{}!]+/?$")

type PowerShellParse = Callable[[str], Mapping[str, Any]]


def _location_dependent(word: Word) -> bool:
    return any(
        part.kind == "variable" and part.value.rsplit(":", 1)[-1] == "pwd" for part in word.parts
    ) or any(_location_dependent(child) for child in (word.join or word.items or ()))


def _every_depth(text: str, pattern: str | None) -> tuple[str, str | None]:
    """The folder and the ``**/name`` glob of a path whose name matches at every depth."""
    if pattern is None:
        cut = max(text.rfind("/"), text.rfind("\\"))
        name = text[cut + 1 :]
        if name in ("", ".", "..") or ":" in name:
            return text, None
        text, pattern = text[: cut + 1] or ".", name
    return text, "**/" + pattern


class Analysis:
    """One analysis of a command line; ``plan`` returns what it found."""

    def __init__(
        self, *, env: Mapping[str, str], home: Path, powershell: PowerShellParse | None
    ) -> None:
        self.env = dict(env)
        self.env_folded = {name.upper(): value for name, value in env.items()}
        self.home = home
        self.msys = _paths.WINDOWS
        # Environment variables a script changed, visible to the shells it starts.
        self.environment_dynamic: set[str] = set()
        self._powershell = powershell
        self._commands: list[SimpleCommand] = []
        self._literal_cli_syntax = False
        self._literal_output_redirects: set[str] = set()
        self._paths: dict[tuple[object, ...], PlannedPathAccess] = {}
        self._mentions: dict[tuple[object, ...], PlannedPathAccess] = {}
        self._unresolved: dict[tuple[str, str, str], UnresolvedElement] = {}
        self._urls: dict[str, None] = {}
        self._hosts: dict[str, None] = {}
        self._bound_commands: dict[tuple[str, str], RawCommand] = {}

    @property
    def has_powershell(self) -> bool:
        return self._powershell is not None

    def plan(self) -> CommandPlan:
        return CommandPlan(
            tuple(self._commands),
            tuple(self._paths.values()),
            tuple(self._unresolved.values()),
            tuple(self._urls),
            tuple(self._hosts),
            tuple(self._mentions.values()),
            self._literal_cli_syntax,
            frozenset(self._literal_output_redirects),
        )

    # Scripts ----------------------------------------------------------------

    def run(
        self,
        text: str,
        shell: ShellKind,
        cwds: Sequence[Path | None],
        *,
        depth: int,
        delayed_expansion: bool = False,
        inherited_input: bool = False,
    ) -> None:
        if len(text) > MAX_COMMAND_LINE_CHARS:
            self.unresolve("command", text, "the command line is too long to analyze")
            return
        if depth > MAX_NESTING_DEPTH:
            self.unresolve("command", text, "it nests shells too deeply to analyze")
            return
        script = self._parse(text, shell, delayed_expansion)
        if script is None:
            return
        if script.error is not None:
            self.unresolve("command", text, script.error, hint=script.error_hint)
            return
        start = tuple(dict.fromkeys(Location(cwd) for cwd in cwds))
        context = Context(
            shell=shell,
            depth=depth,
            assigned=set(script.assigned),
            environment_changed=script.environment_changed,
            states={(): start},
            delayed_expansion=delayed_expansion,
            start=start,
            functions=script.functions,
        )
        if depth == 0:
            self._literal_cli_syntax = script.literal_cli_syntax
        self._prepare(context, script)
        for command in script.commands:
            command.inline_input |= inherited_input
            self._command(context, command)

    def run_argv(self, argv: Sequence[str], cwd: Path) -> None:
        """Analyze starting the program *argv* directly, its words literal."""
        if not argv:
            return
        raw = RawCommand(words=[Word.literal(item) for item in argv], source=" ".join(argv))
        context = Context(
            shell="bash",
            depth=0,
            assigned=set(),
            environment_changed=False,
            states={(): (Location(cwd),)},
        )
        self._program_command(context, raw)

    def _parse(self, text: str, shell: ShellKind, delayed_expansion: bool) -> Script | None:
        if shell == "bash":
            from core.permissions.commands._bash import parse_bash

            return parse_bash(text)
        if shell == "cmd":
            from core.permissions.commands._cmd import parse_cmd

            return parse_cmd(text, delayed_expansion=delayed_expansion)
        if self._powershell is None:
            self.unresolve("command", text, "PowerShell is not available to analyze it")
            return None
        from core.permissions.commands._powershell import lower

        return lower(dict(self._powershell(text)))

    def bind_powershell(self, raw: RawCommand, name: str) -> RawCommand:
        """Bind a constant invocation name with the same parser as a literal one."""
        key = (raw.source, name)
        rebound = self._bound_commands.get(key)
        if rebound is None:
            script = self._parse(
                "& '" + name.replace("'", "''") + "' " + " ".join(w.source for w in raw.words[1:]),
                "powershell",
                False,
            )
            if script is None or script.error:
                return raw
            rebound = next((command for command in script.commands if command.words), None)
            if rebound is None:
                return raw
            self._bound_commands[key] = rebound
        binding = rebound.binding
        if binding is not None:
            # Preserve the original enclosing loop/pipeline provenance.
            words = {
                value.source: value
                for word in raw.words[1:]
                for value in (word, *items(word), *items(word.argument))
            }
            binding = replace(
                binding,
                bound={
                    key: words.get(value.source, value) if value is not None else None
                    for key, value in binding.bound.items()
                },
            )
        return replace(raw, resolved=rebound.resolved, binding=binding)

    def _prepare(self, context: Context, script: Script) -> None:
        """Variables and environment the script itself changes, before it is read."""
        for name in script.assigned:
            if context.shell == "bash":
                variable = name.partition("=")[0]
            elif name.startswith("env:"):
                variable = name[4:]
            else:
                continue
            self.environment_dynamic.add(environment_key(variable))
            self.check_environment_assignment(variable, "")
        if context.shell == "powershell":
            context.local_data = script.local_data_syntax and all(
                _cmdlets.handles_local_data(command) for command in script.commands if command.words
            )
            _cmdlets.prepare(self, context, script)
            self._constant_values(context, script)

    def _constant_values(self, context: Context, script: Script) -> None:
        """Resolve only immutable scalar assignments; no evaluation of script code."""
        while True:
            context.constants.clear()
            context.text_variables.clear()
            context.value_scope = True
            for assignment in script.assignments:
                if context.values_unknown or context.environment_changed:
                    break
                if assignment.name in context.invalid_values:
                    continue
                context.value_offset = assignment.offset
                word = assignment.value
                if word is not None and word.items is None:
                    # Location-dependent values cannot be frozen before the walk.
                    if _location_dependent(word) and not (
                        assignment.initial and len(context.start) == 1 and not context.redefined
                    ):
                        continue
                    value = self.value(context, word, context.locations(())[0])
                    if value.text is not None:
                        context.constants[assignment.name] = (assignment.offset, value.text)
                        context.text_variables[assignment.name] = assignment.offset
                if assignment.text:
                    context.text_variables[assignment.name] = assignment.offset
            self._text_values(context, script)
            # A constant can name a variable-provider target. Invalidate those
            # mutations and their dependants before using any derived value.
            if not _cmdlets.resolve_mutations(self, context, script):
                break
        context.value_scope = False
        context.value_offset = -1

    def _text_values(self, context: Context, script: Script) -> None:
        """Prove every assignment of a text variable, including self Replace chains."""
        invalid = set(context.invalid_values)
        if context.values_unknown or context.environment_changed:
            context.text_variables.clear()
            return
        # Only a raw read of one literal file yields an immutable string.
        # Ordinary file reads can yield arrays, whose elements can change.
        raw_offsets = {
            assignment.raw_file
            for assignment in script.assignments
            if assignment.raw_file is not None
        }
        raw_file_reads = {
            command.offset
            for command in script.commands
            if command.offset in raw_offsets
            and command.resolved == "Get-Content"
            and command.binding is not None
            and _cmdlets.file_text_output(self, context, command, command.binding, single=True)
        }
        while True:
            proven: dict[str, int] = {}
            failed = set(invalid)
            for assignment in script.assignments:
                if assignment.name in invalid or (
                    context.value_limit is not None and assignment.offset > context.value_limit
                ):
                    continue
                constant = context.constants.get(assignment.name)
                if (
                    assignment.text
                    or assignment.raw_file in raw_file_reads
                    or constant is not None
                    or assignment.text_from in proven
                ):
                    proven.setdefault(assignment.name, assignment.offset)
                else:
                    failed.add(assignment.name)
            if failed == invalid:
                context.text_variables = proven
                return
            invalid = failed

    # Commands ---------------------------------------------------------------

    def _command(self, context: Context, raw: RawCommand) -> None:
        context.value_scope = raw.top_level
        context.value_offset = raw.offset
        if (
            raw.output_variable is not None
            and context.value_scope
            and (context.value_limit is None or raw.offset <= context.value_limit)
        ):
            defined_at = context.text_variables.get(raw.output_variable)
            raw.output_text |= defined_at is not None and defined_at < raw.offset
            if (
                raw.output_from is not None
                and not context.values_unknown
                and not context.environment_changed
                and raw.output_variable not in context.invalid_values
                and raw.output_from in context.captured_text
            ):
                raw.output_text = True
        if raw.projected is not None and raw.pipeline is not None:
            listing = _dotnet.target_listing(self, context, raw, raw.projected)
            if listing is not None:
                context.listings[(raw.pipeline.id, raw.pipeline.index)] = replace(
                    listing, text=True, full_names=True
                )
        if raw.output_text:
            self.text_output(context, raw)
        if raw.call is not None:
            _dotnet.member_call(self, context, raw)
            return
        if raw.expression is not None:
            _dotnet.expression_string(self, context, raw)
            return
        if raw.item is not None:
            # PowerShell provider variables and cmd input tests expand wildcards.
            self.access(context, raw, raw.item.kind, raw.item.target, glob=True, tier="a")
            return
        if raw.words:
            if context.shell == "powershell":
                _cmdlets.powershell_command(self, context, raw)
            elif context.shell == "cmd":
                self._cmd_command(context, raw)
            else:
                self._program_command(context, raw)
        for redirect in raw.redirects:
            if context.depth == 0 and redirect.kind == "write":
                parts = redirect.target.parts
                if len(parts) == 1 and parts[0].kind == "text":
                    self._literal_output_redirects.add(parts[0].value)
            if (
                redirect.target.parts == (Part("variable", "null"),)
                and context.shell == "powershell"
            ):
                continue
            self.access(context, raw, redirect.kind, redirect.target, glob=False, tier="a")

    def _program_command(self, context: Context, raw: RawCommand) -> None:
        name_word = raw.words[0]
        name = self.value(context, name_word, self.first(context, raw)).text
        if name is None:
            self.unresolve("command", raw.source, "the command name is computed when it runs")
            return
        self.program_path(context, raw, name_word)
        self.program(context, raw, _paths.program_name(name), raw.words[1:])

    def _cmd_command(self, context: Context, raw: RawCommand) -> None:
        name = self.value(context, raw.words[0], self.first(context, raw)).text
        if name is None:
            self.unresolve("command", raw.source, "the command name is computed when it runs")
            return
        arguments = list(raw.words[1:])
        drive = _DRIVE_FUNCTION.match(name)
        if drive is not None:
            self.emit(context, name, [], raw)
            switch_drive(self, context, raw, drive.group(1).upper())
            return
        end = _CMD_NAME_END.search(name)
        if end is not None and name[: end.start()].lower() in CMD_INTERNALS:
            # cmd reads cd.. as cd .. and cd\x as cd \x; = ; , separate like a space.
            rest = name[end.start() :]
            name = name[: end.start()]
            if rest[0] in "=;,":
                rest = rest[1:]
            if rest:
                arguments.insert(0, Word.literal(rest, source=raw.words[0].source))
        lowered = name.lower()
        if lowered in ("cd", "chdir", "pushd", "popd"):
            self.emit(context, lowered, arguments, raw)
            cmd_directory(self, context, raw, lowered, arguments)
            return
        if lowered == "mklink":
            self.emit(context, name, arguments, raw)
            location = self.first(context, raw)
            operands: list[Word] = []
            hard = False
            for word in arguments:
                if self.is_switch(context, raw, word, slash=True):
                    hard = hard or (self.value(context, word, location).text or "").lower() == "/h"
                else:
                    operands.append(word)
            if len(operands) >= 2:
                self.link(context, raw, operands[0], operands[1], hard=hard)
            elif operands:
                self.access(context, raw, "write", operands[0], glob=False, tier="a")
            return
        if lowered in ("ren", "rename"):
            self.emit(context, name, arguments, raw)
            self._cmd_rename(context, raw, arguments)
            return
        if lowered == "start":
            self.emit(context, name, arguments, raw)
            self._cmd_start(context, raw, arguments)
            return
        spec = CMD_BUILTINS.get(lowered)
        if spec is not None:
            self.emit(context, name, arguments, raw)
            self.apply_spec(context, raw, lowered, spec, arguments)
            return
        self.program_path(context, raw, raw.words[0])
        self.program(context, raw, _paths.program_name(name), arguments)

    def link(
        self, context: Context, raw: RawCommand, link: Word, target: Word, *, hard: bool
    ) -> None:
        """Creating a link at *link* to *target*: a write of both.

        A symbolic link or junction may only lead into an area the Session may
        change in full, so its target is a subtree write: later paths through
        the link, also in the same line, then reach nothing the analysis did
        not check. A hardlink's target is a plain write. A relative symbolic
        target counts from the link's folder (and from the link, should it
        name a folder the link lands in) as well as from the working directory.
        """
        self.access(context, raw, "write", link, glob=False, tier="a")
        self.access(context, raw, "write", target, glob=False, tier="a", subtree=not hard)
        text = self.value(context, target, self.first(context, raw)).text
        if hard or text is None or re.match(r"^(?:[\\/~]|[A-Za-z]:)", text):
            return
        for placed in (sibling(link, text), joined_path(link, target)):
            self.access(context, raw, "write", placed, glob=False, tier="a", subtree=True)

    def _cmd_rename(self, context: Context, raw: RawCommand, arguments: Sequence[Word]) -> None:
        """``ren src new``: renaming a folder moves everything below it, as ``move`` does.

        The new name lies in the source's folder.
        """
        operands = [
            word for word in arguments if not self.is_switch(context, raw, word, slash=True)
        ]
        if not operands:
            return
        source = operands[0]
        self.access(context, raw, "write", source, glob=True, tier="a", subtree=True)
        if len(operands) < 2:
            return
        name = self.value(context, operands[1], self.first(context, raw)).text
        if name is None:
            self.unresolve("path_write", raw.source, "the new name is computed when it runs")
            return
        target = operands[1] if re.search(r"[\\/]", name) else sibling(source, name)
        self.access(context, raw, "write", target, glob=True, tier="a", subtree=True)

    def _cmd_start(self, context: Context, raw: RawCommand, arguments: Sequence[Word]) -> None:
        rest = list(arguments)
        if rest and rest[0].source.startswith('"'):
            rest = rest[1:]  # the window title
        saved = context.locations(raw.scope)
        location = self.first(context, raw)
        while rest and (self.value(context, rest[0], location).text or "").startswith("/"):
            option = (self.value(context, rest[0], location).text or "").lower()
            rest = rest[1:]
            if option == "/d" and rest:
                change_directory(self, context, raw, "set", rest[0], keep_old=False)
                rest = rest[1:]
        if rest:
            self.words_command(context, raw, rest, fed=False)
        context.states[raw.scope] = saved

    def words_command(
        self, context: Context, raw: RawCommand, words: Sequence[Word], *, fed: bool
    ) -> None:
        """The command *words* name, as a wrapper or runner runs it."""
        name = self.value(context, words[0], self.first(context, raw)).text
        if name is None:
            self.unresolve("command", raw.source, "the command name is computed when it runs")
            return
        self.program_path(context, raw, words[0])
        self.program(
            context,
            replace(raw, words=list(words)),
            _paths.program_name(name),
            list(words[1:]),
            fed=fed,
        )

    def program_path(
        self, context: Context, raw: RawCommand, word: Word, *, script: bool = False
    ) -> None:
        """Execution is governed by Command rules; named native binaries still honor Read denies.

        Scripts are read in full. Only explicit .exe/.com names identify native
        binaries without looking up or opening the program on disk.
        """
        name = self.value(context, word, self.first(context, raw)).text
        if name is None or not (
            script or re.search(r"[\\/]", name) or name.lower().endswith(".ps1")
        ):
            return
        native = not script and name.lower().endswith((".exe", ".com"))
        if not native:
            self.access(context, raw, "read", word, glob=False, tier="a")
            return
        resolved = self.resolve_word(context, raw, word, glob=word.glob)
        if resolved is None:
            self.access(context, raw, "read", word, glob=False, tier="a")
            return
        for path, source, pattern in resolved:
            self._mentions.setdefault(
                (path, pattern),
                PlannedPathAccess("read", path, source[:SOURCE_LIMIT], glob=pattern),
            )

    def native_text_output(self, name: str) -> bool:
        """External programs emit strings; explicit PowerShell scripts remain unknown."""
        lowered = name.lower()
        program = _paths.program_name(lowered)
        # Cmdlets, aliases and functions are dispatched before reaching here.
        # An unqualified PATH command could be a script, whose contents are
        # outside this analysis just like any other external program's internals.
        return program not in POWERSHELLS and not lowered.endswith((".ps1", ".psm1"))

    def program(
        self,
        context: Context,
        raw: RawCommand,
        name: str,
        arguments: Sequence[Word],
        *,
        fed: bool = False,
    ) -> None:
        """A program (not a PowerShell cmdlet) and its arguments, its name canonical."""
        lowered = name.lower()
        # The instance CLI checks its parsed file operands and access changes itself.
        # Preserve the difference between its bare name and a normalized executable
        # basename (or a command inside another interpreter that changes its environment).
        if lowered == "vbot" and context.depth == 0 and context.shell in ("bash", "powershell"):
            spelling = raw.words[0].source
            source = raw.source.lstrip()
            if context.shell == "powershell":
                spelling, source = spelling.casefold(), source.casefold()
            if spelling == "vbot" and re.match(r"vbot(?=$|[\s;&|<>])", source):
                self.emit(context, name, arguments, raw, instance_cli=True)
                return
        wrapper = TRANSPARENT_WRAPPERS.get(lowered)
        if wrapper is not None:
            saved = context.locations(raw.scope)
            inner = unwrap(self, context, raw, lowered, wrapper, arguments)
            if inner and lowered == "call" and context.shell == "cmd":
                # cmd runs what call names as a command of its own, built-ins included.
                words = self._expanded_again(context, raw, inner)
                self._cmd_command(context, replace(raw, words=words))
                return
            if inner is not None:
                if inner:
                    self.words_command(context, raw, inner, fed=fed or lowered == "xargs")
                # env -C changes the folder of its command only.
                context.states[raw.scope] = saved
                return
        runner = RUNNERS.get(lowered)
        if runner is not None:
            saved = context.locations(raw.scope)
            inner = unwrap_runner(self, context, raw, lowered, runner, arguments)
            if inner:
                # Both are commands: rules may name the runner or what it runs.
                self.emit(context, name, arguments, raw)
                self.words_command(context, raw, inner, fed=fed)
                context.states[raw.scope] = saved
                return
            context.states[raw.scope] = saved
        options = GLOBAL_OPTIONS.get(lowered)
        if options is not None:
            self._global_options(context, raw, name, options, arguments, fed=fed)
            return
        if lowered == "rg":
            # Its pattern words are known only after binding positional and option arguments.
            self.apply_spec(context, raw, name, PROGRAMS[lowered], arguments, fed=fed)
            return
        self.emit(context, name, arguments, raw)
        self._program_body(context, raw, lowered, arguments, fed=fed)

    def _expanded_again(
        self, context: Context, raw: RawCommand, words: Sequence[Word]
    ) -> list[Word]:
        """cmd's ``call`` expands ``%NAME%`` once more when it runs: such words are dynamic."""
        location = self.first(context, raw)
        expanded: list[Word] = []
        for word in words:
            text = self.value(context, word, location).text
            if text is not None and "%" in text:
                word = Word((Part("dynamic", word.source),), word.source)
            expanded.append(word)
        return expanded

    def _global_options(
        self,
        context: Context,
        raw: RawCommand,
        name: str,
        options: GlobalOptions,
        arguments: Sequence[Word],
        *,
        fed: bool,
    ) -> None:
        """``git -C dir push``: strip the options before the subcommand, then run it.

        The command is emitted without them, so ``Shell(git push *)`` matches; a
        directory option moves the subcommand into its folder.
        """
        location = self.first(context, raw)
        saved = context.locations(raw.scope)
        rest = list(arguments)
        writes: list[Word] = []
        while rest:
            word = rest[0]
            text = self.value(context, word, location).text
            if text is None:
                # This word could be another option or the subcommand itself.
                if name.lower() in ("git", "docker"):
                    self.unresolve(
                        "command", word.source, "the command name is computed when it runs"
                    )
                break
            if not text.startswith("-") or text == "-":
                break
            option, equals, attached = (
                text.partition("=") if text.startswith("--") else (text, "", "")
            )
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
                change_directory(self, context, raw, "set", value, keep_old=False)
            elif option in options.reads:
                self.access(context, raw, "read", value, glob=False, tier="a")
            elif option in options.writes:
                writes.append(value)
        lowered = name.lower()
        self.emit(context, name, rest, raw)
        subcommand = [self.value(context, word, location).text for word in rest]
        if writes:
            access: AccessKind = "write" if lowered != "git" or git_writes(subcommand) else "read"
            for value in writes:
                self.access(context, raw, access, value, glob=False, tier="a", subtree=True)
        self._program_body(context, raw, lowered, rest, fed=fed)
        context.states[raw.scope] = saved

    def _program_body(
        self,
        context: Context,
        raw: RawCommand,
        lowered: str,
        arguments: Sequence[Word],
        *,
        fed: bool,
    ) -> None:
        """What an emitted program does with its arguments."""
        elevating = ELEVATING_WRAPPERS.get(lowered)
        if elevating is not None:
            inner = unwrap(self, context, raw, lowered, elevating, arguments)
            if inner:
                self.words_command(context, raw, inner, fed=fed)
            return
        if (
            lowered in POWERSHELLS
            or lowered in POSIX_SHELLS
            or lowered in ("cmd", "fish", "wsl", "eval", "watch")
        ):
            nested_shell(self, context, raw, lowered, arguments)
            return
        if context.shell == "bash" and lowered in ("cd", "pushd", "popd"):
            bash_directory(self, context, raw, lowered, arguments)
            return
        if context.shell == "bash" and lowered == "trap":
            location = self.first(context, raw)
            if arguments and self.value(context, arguments[0], location).static:
                nested(
                    self,
                    context,
                    raw,
                    "bash",
                    self.value(context, arguments[0], location).text or "",
                )
            return
        handler = HANDLERS.get(lowered)
        if handler is None and PYTHONS.match(lowered):
            handler = handle_python
        if handler is not None:
            handler(ProgramInvocation(self, context, raw, lowered, arguments, fed=fed))
            return
        spec = PROGRAMS.get(lowered)
        if spec is not None:
            self.apply_spec(context, raw, lowered, spec, arguments, fed=fed)
            return
        if fed:
            # xargs CMD: the program gets operands from its input; unknown ones are only read.
            self.pipeline_targets(context, raw, "read")
        # Unknown programs: their positional paths count as reads (tier B); only
        # the output options OUTPUT_OPTIONS lists are writes.
        program_outputs(self, context, raw, lowered, arguments)

    # Program specs ----------------------------------------------------------

    def apply_spec(
        self,
        context: Context,
        raw: RawCommand,
        name: str,
        spec: ProgramSpec,
        arguments: Sequence[Word],
        *,
        fed: bool = False,
    ) -> None:
        location = self.first(context, raw)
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
            text = self.value(context, word, location).text
            index += 1
            if (
                not ended
                and text is None
                and name in ("fd", "fdfind")
                and word.source.lstrip("'\"").startswith("-")
            ):
                # An attached dynamic value can hide the executable in a pattern slot.
                self.unresolve("command", word.source, "fd runs a command computed when it runs")
                continue
            if ended or text is None or not self.looks_like_option(text, spec):
                operands.append(word)
                continue
            if text == "--" and not spec.slash:
                ended = True
                continue
            option, equals, attached = (
                text.partition("=") if text.startswith("--") else (text, "", "")
            )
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
                    if self.value(context, argument, location).text == ";":
                        break
                    inner.append(argument)
                executions.append(inner)
                consumed.update(map(id, inner))
                continue
            values.append((option, value, spec.values[option]))
            consumed.add(id(word))
        subtree = spec.subtree or bool(flags & spec.subtree_flags)
        for option, value, _ in values:
            choice = self.value(context, value, location).text
            if any(flag.startswith(f"{option}=") for flag in spec.subtree_flags) and (
                choice is None or f"{option}={choice}" in spec.subtree_flags
            ):
                subtree = True  # grep -d recurse
        pruned = self._pruned(context, raw, name, values)
        operand_kind = spec.operands
        if spec.write_flags and (
            flags & spec.write_flags
            or any(flag.startswith("-i") for flag in flags if name == "sed")
        ):
            operand_kind = "write"
        if name in ("fd", "fdfind"):
            for option, value, _ in values:
                if option in ("-C", "--base-directory"):
                    context = replace(context, states=context.states.copy())
                    change_directory(self, context, raw, "set", value, keep_old=False)
        for option, value, kind in values:
            if kind is not None:
                below = subtree if spec.subtree_values is None else option in spec.subtree_values
                self.access(context, raw, kind, value, glob=True, tier="a", subtree=below)
            if option in spec.skip_cancel:
                spec = replace(spec, skip=0)
        if flags & spec.skip_cancel:
            spec = replace(spec, skip=0)
        if name == "rg":
            pattern_words.update(id(word) for word in operands[: spec.skip])
            self.emit(context, spelling, arguments, raw, literal_data=pattern_words)
        paths = operands[spec.skip :]
        if name in ("fd", "fdfind"):
            paths.extend(value for option, value, _ in values if option == "--search-path")
            for execution in executions:
                handle_fd_exec(self, context, raw, execution, paths)
        if name == "sed":
            from core.permissions.commands._sed import writes_file

            expressions = [word for option, word, _ in values if option in ("-e", "--expression")]
            if spec.skip:
                expressions += operands[: spec.skip]
            for expression in expressions:
                script = self.value(context, expression, location).text
                if script is None or writes_file(script):
                    self.unresolve(
                        "path_write",
                        expression.source,
                        "the sed script can write another file; "
                        "redirect its output to a literal file instead",
                    )
        remote: set[int] = set()
        if name in ("rsync", "scp"):
            remote = transfer_options(self, context, raw, name, values, paths)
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
                self.access(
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
                self.access(context, raw, spec.last, here, glob=False, tier="a")
        default = spec.subtree_default if subtree and spec.default is None else spec.default
        if not paths and default is not None and not fed:
            here = Word.literal(".", source=raw.source)
            self.access(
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
            self.pipeline_targets(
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
                listing = self.resolve_listing(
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
        self.tier_b(context, raw, [word for word in arguments if id(word) not in consumed])

    def _pruned(
        self,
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
        location = self.first(context, raw)
        names: list[str] = []
        for option, value, _ in values:
            how = table.get(option)
            if how is None:
                continue
            negated, folded = how
            text = self.value(context, value, location).text
            if text is None or (_paths.WINDOWS and not folded):
                continue
            if negated:
                if not text.startswith("!"):
                    continue
                text = text[1:]
            if _PRUNED_NAME.match(text):
                names.append(text.rstrip("/").lower() if folded else text.rstrip("/"))
        return tuple(dict.fromkeys(names))

    def looks_like_option(self, text: str, spec: ProgramSpec) -> bool:
        if spec.slash:
            return bool(re.match(r"^/[A-Za-z?+-][^\\/]*$", text))
        return text.startswith("-") and text != "-"

    def is_switch(self, context: Context, raw: RawCommand, word: Word, *, slash: bool) -> bool:
        text = self.value(context, word, self.first(context, raw)).text
        if text is None:
            return False
        return bool(re.match(r"^/[A-Za-z?]", text)) if slash else text.startswith("-")

    # Pipelines --------------------------------------------------------------

    def text_output(self, context: Context, raw: RawCommand, *, strings: bool = False) -> None:
        """Record output that Select-String searches as text, independently of target bounds."""
        context.produced[raw.offset] = replace(
            context.produced.get(raw.offset, Listing()), text=True, strings=strings
        )
        if raw.pipeline is not None:
            key = (raw.pipeline.id, raw.pipeline.index)
            context.listings[key] = replace(
                context.listings.get(key, Listing()), text=True, strings=strings
            )

    @staticmethod
    def string_input(context: Context, pipeline: Pipeline) -> bool:
        previous = context.listings.get((pipeline.id, pipeline.index - 1))
        return previous is not None and previous.strings

    def listing_before(self, context: Context, pipeline: Pipeline) -> Listing | None:
        """What the pipeline hands the element at *pipeline*, through filters; None if unknown."""
        index = pipeline.index - 1
        text = False
        while index >= 0:
            listing = context.listings.get((pipeline.id, index))
            if listing is None:
                return Listing(text=True) if text else None
            text = text or listing.text
            if not listing.filter:
                return replace(listing, text=text) if listing.roots is not None or text else None
            index -= 1
        return Listing(text=True) if text else None

    def pipeline_targets(self, context: Context, raw: RawCommand, kind: AccessKind) -> None:
        """A command that takes its targets from its input: bounded by the listing before it."""
        if raw.pipeline is None:
            self.unresolve(UNRESOLVED_KIND[kind], raw.source, "it takes its targets from its input")
            return
        listing = self.listing_before(context, raw.pipeline)
        if (
            listing is None
            or listing.roots is None
            or (listing.full_names and (kind != "read" or listing.has_pattern_in_root()))
        ):
            self.unresolve(
                UNRESOLVED_KIND[kind],
                raw.source,
                "it takes its targets from the output of another command",
            )
            return
        self.listed_targets(listing, kind)

    def listed_targets(
        self, listing: Listing, kind: PathAccessKind, *, subtree: bool = False
    ) -> None:
        """Record *kind* for each entry *listing* names; changing a folder reaches below it."""
        for path, source, glob in listing.roots or ():
            below = subtree or listing.recursive or kind == "write"
            self.add(
                kind,
                path,
                source,
                subtree=below,
                glob=glob,
                enumerated=bool(
                    (listing.filesystem_items or listing.full_names) and (glob or listing.recursive)
                ),
            )

    # Words and paths --------------------------------------------------------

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

    def check_environment_assignment(self, name: str, source: str) -> None:
        if controls_command_execution(name):
            self.unresolve(
                "environment",
                source,
                f"the command sets the reserved environment variable {name.upper()}",
            )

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

    def access(
        self,
        context: Context,
        raw: RawCommand,
        kind: PathAccessKind,
        word: Word,
        *,
        glob: bool,
        tier: str,
        subtree: bool = False,
        pruned: tuple[str, ...] = (),
        deep: bool = False,
        work_tree: bool = False,
        git: bool = False,
        every_depth: bool = False,
        mention: bool = False,
    ) -> list[tuple[Path, str]]:
        """Record the access *word* makes from every candidate location; return the paths.

        A wildcard reaches the entries it matches in its literal folder; with
        *deep* (``Get-ChildItem *.md -Recurse``) the whole folder. *glob* says
        whether the program expands a wildcard itself; bash expands an unquoted
        one before any program runs (``python sec*/key.pem``), and so does pwsh
        outside Windows in a native program's argument (``Word.glob``). With
        *every_depth* (cmd's ``/s``: ``del /s *.tmp``) the last name, wildcard
        or not, matches at every depth below its folder. With
        *mention* (tier B of a command without a path spec), a word that is
        not clearly a path but may name one becomes a mention.
        """
        found: list[tuple[Path, str]] = []
        brace = context.shell == "bash"
        windows_switches = context.shell != "bash"
        for item in items(word):
            if tier == "a" and item.target is not None:
                # A listing cmdlet distinguishes Path from LiteralPath. A
                # native program can still interpret an operand as a pattern
                # itself (for example a git pathspec), even on Windows.
                expands_target = glob or raw.binding is None
                listing = _dotnet.target_listing(
                    self,
                    context,
                    raw,
                    item.target,
                    recursive=deep,
                    glob=expands_target,
                )
                if (
                    listing is not None
                    and listing.roots is not None
                    # Loop strings were just resolved with the consumer's glob
                    # semantics. A previously listed FullName was not.
                    and not (
                        expands_target
                        and item.target.kind != "paths"
                        and listing.has_pattern_in_root()
                    )
                    and (kind == "read" or (not listing.full_names and not item.target.capture))
                ):
                    self.listed_targets(listing, kind, subtree=subtree)
                    continue
            for location in context.locations(raw.scope):
                value = self.value(context, item, location)
                if raw.expression is None or not context.local_data:
                    self.collect_urls(value)
                if value.text is None:
                    if tier == "a":
                        self.unresolve(
                            UNRESOLVED_KIND[kind], item.source, "the path is computed when it runs"
                        )
                    continue
                text = value.text
                mentioned = False
                if tier == "b":
                    file_url = _paths.file_url_path(text)
                    if file_url is not None:
                        text = file_url
                    elif not _paths.is_clearly_path(text, windows_switches=windows_switches):
                        if not (
                            mention
                            and _paths.may_name_path(text, windows_switches=windows_switches)
                        ):
                            continue
                        mentioned = True
                elif _paths.is_url(text):
                    continue
                text = _paths.without_long_prefix(text)
                pattern: str | None = None
                reaches_below = subtree
                expands = (
                    item.glob
                    if context.shell == "bash"
                    else glob or (context.shell == "powershell" and item.glob)
                )
                if expands and _paths.has_glob(text, brace=brace):
                    split = _paths.glob_split(text, brace=brace)
                    if isinstance(split, Unresolvable):
                        if not mentioned:
                            self.unresolve(
                                UNRESOLVED_KIND[kind], item.source, f"the path {split.reason}"
                            )
                        continue
                    text, pattern = split
                    if deep:
                        pattern, reaches_below = None, True
                if every_depth:
                    text, pattern = _every_depth(text, pattern)
                    reaches_below = reaches_below or pattern is not None
                path = _paths.resolve(
                    text,
                    location.cwd,
                    self.home,
                    tilde=item.tilde or context.shell == "powershell",
                    msys=self.msys and context.shell == "bash",
                    drives=dict(location.drives),
                )
                if path is None:
                    continue
                if isinstance(path, Unresolvable):
                    if not mentioned and (tier == "a" or location.cwd is None):
                        self.unresolve(
                            UNRESOLVED_KIND[kind], item.source, f"the path {path.reason}"
                        )
                    continue
                if mentioned:
                    key = (path, pattern)
                    if key not in self._mentions:
                        self._mentions[key] = PlannedPathAccess(
                            "read", path, item.source[:SOURCE_LIMIT], glob=pattern
                        )
                    continue
                self.add(
                    kind,
                    path,
                    item.source,
                    subtree=reaches_below,
                    glob=pattern,
                    pruned=pruned,
                    work_tree=work_tree,
                    git=git,
                )
                found.append((path, item.source))
        return found

    def tier_b(
        self, context: Context, raw: RawCommand, words: Iterable[Word], *, mentions: bool = False
    ) -> None:
        """Tier B: words that are clearly paths are reads.

        With *mentions* (a command without a path spec), every other static
        word that may name a path is a mention (``CommandPlan.mentions``).
        """
        location = self.first(context, raw)
        for word in words:
            if word.block:
                continue
            target = word
            text = self.value(context, word, location).text
            if word.parameter is not None:
                if word.argument is None:
                    continue
                target = word.argument
            elif text is not None and re.match(r"^-{0,2}[A-Za-z_][\w.-]*=", text):
                # --output=../x, DESTDIR=/opt
                target = word.part(text.split("=", 1)[1])
            self.access(context, raw, "read", target, glob=True, tier="b", mention=mentions)

    def collect_urls(self, value: Value) -> None:
        text = value.text if value.text is not None else value.source
        for match in _URL.finditer(text):
            token = match.group(0)
            # Embedded source text can separate URLs with literal \n etc. Never
            # shorten a URL operand or discard a possible host after userinfo.
            if (
                value.static
                and match.start() > 0
                and text[match.start() - 1] in " \t\r\n'\""
                and "\\" in token
                and "@" not in token
                and not token.partition("://")[2].startswith("\\")
            ):
                for embedded in _URL.finditer(_ESCAPED_WHITESPACE.sub(" ", token)):
                    self._urls.setdefault(embedded.group(0).rstrip(".,;)"), None)
            else:
                self._urls.setdefault(token.rstrip(".,;)"), None)

    # Output -----------------------------------------------------------------

    def emit(
        self,
        context: Context,
        name: str,
        arguments: Sequence[Word],
        raw: RawCommand,
        *,
        instance_cli: bool = False,
        literal_data: set[int] | None = None,
    ) -> None:
        location = self.first(context, raw)
        words = []
        for word in arguments:
            value = self.value(context, word, location)
            inert = literal_data is not None and id(word) in literal_data
            if not instance_cli and not inert:
                self.collect_urls(value)
            words.append(
                CommandWord(
                    value.text if value.text is not None else word.source, value.static, inert
                )
            )
        self._commands.append(
            SimpleCommand(
                name,
                tuple(words),
                raw.source[:SOURCE_LIMIT] or name,
                context.shell,
                instance_cli,
            )
        )

    def add(
        self,
        kind: PathAccessKind,
        path: Path,
        source: str,
        *,
        subtree: bool = False,
        glob: str | None = None,
        pruned: tuple[str, ...] = (),
        work_tree: bool = False,
        git: bool = False,
        enumerated: bool = False,
    ) -> None:
        whole = (kind, path, None, True, (), False, False, enumerated)
        if whole in self._paths and not work_tree:
            return  # the whole subtree is already in the plan
        key = (kind, path, glob, subtree, pruned, work_tree, git, enumerated)
        if key not in self._paths:
            self._paths[key] = PlannedPathAccess(
                kind, path, source[:SOURCE_LIMIT], subtree, glob, pruned, work_tree, git, enumerated
            )

    def add_url(self, url: str, source: str) -> None:
        """An http(s) URL the command fetches that its words do not spell out."""
        del source
        self._urls.setdefault(url, None)

    def add_host(self, host: str, source: str) -> None:
        """A host the command connects to other than by an http(s) URL."""
        del source
        self._hosts.setdefault(host.strip("[]").lower(), None)

    def unresolve(
        self, kind: UnresolvedKind, source: str, reason: str, *, hint: str | None = None
    ) -> None:
        source = source[:SOURCE_LIMIT]
        self._unresolved.setdefault(
            (kind, source, reason), UnresolvedElement(kind, source, reason, hint)
        )

    def path_or_none(self, text: str | None) -> Path | None:
        if not text:
            return None
        resolved = _paths.resolve(text, None, self.home)
        return resolved if isinstance(resolved, Path) else None

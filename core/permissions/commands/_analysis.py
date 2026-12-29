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
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from core.permissions.commands import _cmdlets, _dotnet, _paths
from core.permissions.commands._access import AccessPlan
from core.permissions.commands._directories import (
    bash_directory,
    change_directory,
    cmd_directory,
    switch_drive,
)
from core.permissions.commands._handlers import HANDLERS, PYTHONS, ProgramInvocation
from core.permissions.commands._interpreters import handle_python
from core.permissions.commands._nesting import nested, nested_shell, unwrap, unwrap_runner
from core.permissions.commands._program_options import (
    apply_global_options,
    apply_spec,
    program_outputs,
)
from core.permissions.commands._specs import (
    CMD_BUILTINS,
    CMD_INTERNALS,
    ELEVATING_WRAPPERS,
    GLOBAL_OPTIONS,
    POSIX_SHELLS,
    POWERSHELLS,
    PROGRAMS,
    RUNNERS,
    TRANSPARENT_WRAPPERS,
)
from core.permissions.commands._state import (
    Context,
    Location,
    environment_key,
    items,
    sibling,
)
from core.permissions.commands._syntax import Part, RawCommand, Script, Word
from core.permissions.commands.commands import (
    MAX_COMMAND_LINE_CHARS,
    MAX_NESTING_DEPTH,
    ShellKind,
)

_DRIVE_FUNCTION = re.compile(r"^([A-Za-z]):$")
# cmd ends a built-in command's name at the first of these (``cd..``, ``cd\``, ``echo.``).
_CMD_NAME_END = re.compile(r"[.\\/:=;,+(]")

type PowerShellParse = Callable[[str], Mapping[str, Any]]


def _location_dependent(word: Word) -> bool:
    return any(
        part.kind == "variable" and part.value.rsplit(":", 1)[-1] == "pwd" for part in word.parts
    ) or any(_location_dependent(child) for child in (word.join or word.items or ()))


class Analysis(AccessPlan):
    """One analysis of a command line; ``plan`` returns what it found."""

    def __init__(
        self, *, env: Mapping[str, str], home: Path, powershell: PowerShellParse | None
    ) -> None:
        super().__init__(env=env, home=home)
        self._powershell = powershell
        self._bound_commands: dict[tuple[str, str], RawCommand] = {}

    @property
    def has_powershell(self) -> bool:
        return self._powershell is not None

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
        self.words_command(context, raw)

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
            _cmdlets.expand_literal_lists(context, script)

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
                self.words_command(context, raw)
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
                if self.is_cmd_switch(context, raw, word):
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
            apply_spec(self, context, raw, lowered, spec, arguments)
            return
        self.program_path(context, raw, raw.words[0])
        self.program(context, raw, _paths.program_name(name), arguments)

    def _cmd_rename(self, context: Context, raw: RawCommand, arguments: Sequence[Word]) -> None:
        """``ren src new``: renaming a folder moves everything below it, as ``move`` does.

        The new name lies in the source's folder.
        """
        operands = [word for word in arguments if not self.is_cmd_switch(context, raw, word)]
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
        self,
        context: Context,
        raw: RawCommand,
        words: Sequence[Word] | None = None,
        *,
        fed: bool = False,
    ) -> None:
        """Dispatch the original program or a replacement command from a wrapper or runner."""
        if words is not None:
            raw = replace(raw, words=list(words))
        name_word = raw.words[0]
        name = self.value(context, name_word, self.first(context, raw)).text
        if name is None:
            self.unresolve("command", raw.source, "the command name is computed when it runs")
            return
        self.program_path(context, raw, name_word)
        self.program(context, raw, _paths.program_name(name), raw.words[1:], fed=fed)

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
            saved = context.locations(raw.scope)
            rest = apply_global_options(self, context, raw, name, options, arguments)
            self._program_body(context, raw, lowered, rest, fed=fed)
            context.states[raw.scope] = saved
            return
        if lowered == "rg":
            # Its pattern words are known only after binding positional and option arguments.
            apply_spec(self, context, raw, name, PROGRAMS[lowered], arguments, fed=fed)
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
            apply_spec(self, context, raw, lowered, spec, arguments, fed=fed)
            return
        if fed:
            # xargs CMD: the program gets operands from its input; unknown ones are only read.
            self.pipeline_targets(context, raw, "read")
        # Unknown programs: their positional paths count as reads (tier B); only
        # the output options OUTPUT_OPTIONS lists are writes.
        program_outputs(self, context, raw, lowered, arguments)

    def is_cmd_switch(self, context: Context, raw: RawCommand, word: Word) -> bool:
        text = self.value(context, word, self.first(context, raw)).text
        if text is None:
            return False
        return bool(re.match(r"^/[A-Za-z?]", text))

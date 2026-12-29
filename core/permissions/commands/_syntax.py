"""The shell-neutral form every parser lowers a command line into.

PowerShell (through the helper), bash (tree-sitter) and cmd lower their syntax
into a ``Script``: its commands in source order, each with its words as
templates of literal text, variable references and parts that are only known
when the command runs. ``_analysis.py`` gives these words meaning.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

type PartKind = Literal["text", "variable", "dynamic"]
type RedirectKind = Literal["read", "write"]
type CallTargetKind = Literal[
    "type",
    "new",
    "command",
    "item",
    "text",
    "variable",
    "property",
    "paths",
    "projected",
    "replacement",
    "other",
]


@dataclass(frozen=True, slots=True)
class Part:
    """Literal ``text``, a ``variable`` reference by normalized name, or ``dynamic`` source text."""

    kind: PartKind
    value: str
    field_split: bool = False  # Bash can split an unquoted expansion within a word.


@dataclass(frozen=True, slots=True)
class Word:
    """One command word as written, lowered into parts.

    ``glob``: an unquoted wildcard may expand it (bash; pwsh outside Windows in
    a native program's argument, while cmdlets decide per parameter).
    ``tilde``: a leading ``~`` expands to the home directory.
    ``items``: the elements of a PowerShell array literal (``a,b``), which a
    native program receives as separate arguments. ``block``: a PowerShell
    script block, whose commands are part of the same lowered script.
    ``parameter``: a PowerShell parameter token (``-Path``), with its attached
    ``argument`` (``-Path:x``). ``target`` traces a bounded iteration item;
    ``join`` is the unevaluated sequence of a constant Join-Path assignment.
    """

    parts: tuple[Part, ...]
    source: str
    glob: bool = False
    tilde: bool = False
    items: tuple[Word, ...] | None = None
    block: bool = False
    splat: bool = False
    parameter: str | None = None
    argument: Word | None = None
    target: CallTarget | None = None
    join: tuple[Word, ...] | None = None
    variable_test: CallTarget | None = None

    @classmethod
    def literal(cls, text: str, *, source: str | None = None, glob: bool = False) -> Word:
        return cls((Part("text", text),), text if source is None else source, glob=glob)

    def part(self, text: str) -> Word:
        """*text*, a piece of this word such as an option's attached value, as a literal.

        It keeps ``glob``: bash expands the whole word, so the piece a program
        reads matches the piece's wildcard (``--file=sec*/k`` becomes
        ``--file=secret/k`` once a folder of that name exists).
        """
        return Word.literal(text, source=self.source, glob=self.glob)


@dataclass(frozen=True, slots=True)
class Redirect:
    kind: RedirectKind
    target: Word


@dataclass(frozen=True, slots=True)
class Pipeline:
    """Position in a pipeline of at least two elements; ``id`` is unique within its ``Script``."""

    id: int
    index: int


@dataclass(slots=True)
class Binding:
    """PowerShell's static parameter binding of one cmdlet or function call."""

    bound: dict[str, Word | None]
    unbound: list[Word]
    errors: list[str]


@dataclass(frozen=True, slots=True)
class CallTarget:
    """What a PowerShell method call is made on, or the paths a listing supplies.

    ``type``: a static call on the .NET type ``type_name`` (``[IO.File]::Delete``);
    ``new``: an object of ``type_name`` built from ``arguments``
    (``[IO.FileInfo]::new(x)``, ``[IO.FileInfo]'x'``); ``command``: the output
    of the command at source ``offset`` (``(Get-Item x).Delete()``); ``item``:
    the pipeline input ``$_`` of the command at ``feed``; ``text``: a string
    literal (``'a'.Replace(...)``); ``other``: anything
    else, such as a variable. ``type_name`` is lower-case without ``system.``.
    """

    kind: CallTargetKind
    type_name: str | None = None
    arguments: tuple[Word, ...] = ()
    offset: int | None = None
    feed: Pipeline | None = None
    variable: str | None = None
    receiver: CallTarget | None = None
    list_variable: str | None = None
    capture: str | None = None  # An assigned intermediate, proven only for reads.
    children: bool = False
    recursive: bool = False


@dataclass(frozen=True, slots=True)
class MemberCall:
    """A PowerShell .NET method call; ``member`` None when the name is computed."""

    member: str | None
    static: bool
    target: CallTarget
    arguments: tuple[Word, ...]


@dataclass(slots=True)
class RawCommand:
    """One simple command (or, without ``words``, a statement that only redirects).

    ``words[0]`` is the command name as written. ``scope`` is the bash subshell
    path the command runs in (directory changes inside a scope stay there).
    PowerShell adds the ``invocation`` operator (``&``, ``.``), the
    ``resolved`` cmdlet or function name with its ``binding``, and whether the
    name is a function the script defines itself.

    PowerShell also lowers what its expressions do into entries without
    ``words``: a .NET method ``call``, an ``expression`` string (a string
    an expression names, not a command word) and an ``item``, the content of
    a provider item a variable path names (``${C:/x}``; a write when assigned
    to). cmd also uses ``item`` for files read by control flow rather than
    redirected into a command. ``offset`` is the PowerShell source position an entry is ordered by.
    ``top_level`` says outer constants can be used here, including conditional
    and loop bodies but excluding deferred functions and traps.
    ``output_text`` and ``output_variable`` describe expression
    pipeline output without executing the expression.
    ``expression_argument`` distinguishes strings passed to .NET methods
    from standalone text when interpreting root-relative Windows paths.
    """

    words: list[Word]
    source: str
    redirects: list[Redirect] = field(default_factory=list)
    pipeline: Pipeline | None = None
    scope: tuple[int, ...] = ()
    invocation: str = ""
    resolved: str | None = None
    binding: Binding | None = None
    script_function: bool = False
    stop_parsing: bool = False
    offset: int = -1
    call: MemberCall | None = None
    expression: Word | None = None
    expression_argument: bool = False
    item: Redirect | None = None
    top_level: bool = False
    output_text: bool = False
    output_variable: str | None = None
    output_from: int | None = None
    passes_item: bool = False  # An identity ForEach-Object block.
    has_redirections: bool = False
    projected: CallTarget | None = None
    # Here-document, here-string or inherited input from a group or parent shell.
    inline_input: bool = False

    @property
    def reads_input(self) -> bool:
        """A pipeline, file redirection, here-document or here-string supplies input."""
        return (
            self.inline_input
            or (self.pipeline is not None and self.pipeline.index > 0)
            or any(redirect.kind == "read" for redirect in self.redirects)
        )


@dataclass(frozen=True, slots=True)
class Assignment:
    """A top-level assignment, after its RHS; only unique writes carry scalar values.

    Text proofs also cover repeated assignments when every write stays text.
    """

    name: str
    offset: int
    value: Word | None = None
    text: bool = False
    text_from: str | None = None
    initial: bool = False
    raw_file: int | None = None


@dataclass(slots=True)
class Script:
    """A lowered command line; ``error`` names why it could not be parsed."""

    commands: list[RawCommand] = field(default_factory=list)
    assigned: set[str] = field(default_factory=set)
    environment_changed: bool = False
    error: str | None = None
    error_hint: str | None = None
    assignments: list[Assignment] = field(default_factory=list)
    functions: frozenset[str] = frozenset()
    literal_cli_syntax: bool = False
    local_data_syntax: bool = False

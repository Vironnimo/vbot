"""Accumulate a command plan from resolved words, pipeline bounds and explicit accesses."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path

from core.permissions.commands import _dotnet, _paths
from core.permissions.commands._environment import controls_command_execution
from core.permissions.commands._paths import Unresolvable
from core.permissions.commands._specs import AccessKind
from core.permissions.commands._state import (
    SOURCE_LIMIT,
    UNRESOLVED_KIND,
    Context,
    Listing,
    Value,
    items,
    joined_path,
    sibling,
)
from core.permissions.commands._syntax import Pipeline, RawCommand, Word
from core.permissions.commands._words import WordResolver
from core.permissions.commands.commands import (
    CommandPlan,
    CommandWord,
    PathAccessKind,
    PlannedPathAccess,
    SimpleCommand,
    UnresolvedElement,
    UnresolvedKind,
)

_URL = re.compile(r"https?://[^\s'\"<>`]+", re.IGNORECASE)
_ESCAPED_WHITESPACE = re.compile(r"\\[nrt]")


def _every_depth(text: str, pattern: str | None) -> tuple[str, str | None]:
    """The folder and the ``**/name`` glob of a path whose name matches at every depth."""
    if pattern is None:
        cut = max(text.rfind("/"), text.rfind("\\"))
        name = text[cut + 1 :]
        if name in ("", ".", "..") or ":" in name:
            return text, None
        text, pattern = text[: cut + 1] or ".", name
    return text, "**/" + pattern


class AccessPlan(WordResolver):
    """Collect ordered commands and conservative access bounds without performing any I/O."""

    def __init__(self, *, env: Mapping[str, str], home: Path) -> None:
        super().__init__(env=env, home=home)
        self._commands: list[SimpleCommand] = []
        self._literal_cli_syntax = False
        self._literal_output_redirects: set[str] = set()
        self._paths: dict[tuple[object, ...], PlannedPathAccess] = {}
        self._mentions: dict[tuple[object, ...], PlannedPathAccess] = {}
        self._unresolved: dict[tuple[str, str, str], UnresolvedElement] = {}
        self._urls: dict[str, None] = {}
        self._hosts: dict[str, None] = {}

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

    def check_environment_assignment(self, name: str, source: str) -> None:
        if controls_command_execution(name):
            self.unresolve(
                "environment",
                source,
                f"the command sets the reserved environment variable {name.upper()}",
            )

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
        resolved = self.resolve_word(context, raw, word, glob=word.glob) if native else None
        if resolved is None:
            self.access(context, raw, "read", word, glob=False, tier="a")
            return
        for path, source, pattern in resolved:
            self._mention(path, source, pattern)

    def _mention(self, path: Path, source: str, pattern: str | None) -> None:
        key = (path, pattern)
        if key not in self._mentions:
            self._mentions[key] = PlannedPathAccess(
                "read", path, source[:SOURCE_LIMIT], glob=pattern
            )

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
                    self._mention(path, item.source, pattern)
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

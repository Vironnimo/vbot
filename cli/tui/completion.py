"""Inline suggestions for `/` commands, `/model` arguments and `@` server files.

The composer suggests while the operator types, as the WebUI does: the popup
offers the values the token under the cursor stands for, filtered as the token
grows, and taking one replaces that token. Recognition and filtering are pure
functions here so the popup's behavior is testable without a terminal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, override

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.content import Content
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from cli.tui.mentions import file_context, mention_at_cursor
from cli.tui.models import model_choices
from cli.tui.rendering import one_line, terminal_text

type JsonObject = dict[str, Any]

# Rows the popup shows at once; matches beyond that stay reachable by scrolling.
MAX_SUGGESTIONS = 8
_COMMAND_MARKER = "/"
_MODEL_COMMAND = "/model "


@dataclass(frozen=True)
class Suggestion:
    """One popup row and what taking it does."""

    label: str
    value: str
    kind: str
    # A no-argument command and a chosen Model are submitted at once, as the
    # WebUI does; everything else only completes the token.
    send: bool = False
    file_root: str | None = None


@dataclass(frozen=True)
class Trigger:
    """The token the popup offers values for, within the draft's line."""

    kind: str
    query: str
    start: int
    end: int


@dataclass
class CompletionState:
    """What the popup shows and which token it replaces."""

    kind: str = ""
    title: str = ""
    suggestions: list[Suggestion] = field(default_factory=list)
    index: int = 0
    trigger: Trigger | None = None
    row: int = 0
    loading: bool = False
    # Escape keeps the popup closed until the composer receives its next edit.
    dismissed: bool = False
    # The cursor is in a token whose catalog is still being read: the popup has
    # nothing to show yet, and Enter waits for it instead of sending the token.
    pending: bool = False

    @property
    def visible(self) -> bool:
        return bool(self.suggestions)

    def selected(self) -> Suggestion | None:
        if not self.suggestions:
            return None
        return self.suggestions[min(self.index, len(self.suggestions) - 1)]


def _token_end(line: str, column: int) -> int:
    while column < len(line) and not line[column].isspace():
        column += 1
    return column


def trigger_for(text: str, row: int, column: int, *, explicit: bool = False) -> Trigger | None:
    """Return the suggestion context at the cursor, or None.

    Mirrors the WebUI composer: `/` commands and the `/model ` argument only at
    the start of the draft, `@` file tokens anywhere.
    """
    lines = text.split("\n")
    line = lines[row] if 0 <= row < len(lines) else ""
    prefix = line[:column]
    if not explicit and row == 0 and prefix.startswith(_MODEL_COMMAND):
        start = len(_MODEL_COMMAND)
        return Trigger("models", prefix[start:], start, _token_end(line, column))
    if "@" in prefix and (context := file_context(text, row, column)):
        ordinary, offset = context
        if mention := mention_at_cursor(ordinary, column - offset):
            start, end, query = mention
            return Trigger("files", query, offset + start, offset + end)
    start = column
    while start > 0 and not line[start - 1].isspace():
        start -= 1
    token = line[start:column]
    if token.startswith(_COMMAND_MARKER) and (explicit or (row, start) == (0, 0)):
        return Trigger("commands", token[1:], start, _token_end(line, column))
    return None


def matching(suggestions: list[Suggestion], query: str) -> list[Suggestion]:
    """Keep the suggestions whose row carries every word of the query."""
    words = query.casefold().split()
    if not words:
        return list(suggestions)
    matches = [item for item in suggestions if all(word in item.label.casefold() for word in words)]
    if matches and matches[0].kind in {"file", "model"}:
        model = matches[0].kind == "model"
        if model and words == ["reset"]:
            return []
        # A typed path (including case and spaces) or complete Model id takes
        # precedence over any partial match, including a Connection pin.
        typed = query.strip() if model else query
        matches.sort(key=lambda item: item.value != typed)
    elif matches and matches[0].kind in {"command", "skill"}:
        # Enter can submit the top row immediately. Prefer the typed name
        # over longer names and descriptions mentioning the same word.
        needle = query.strip().casefold()
        matches.sort(
            key=lambda item: (
                item.value.casefold() != needle,
                not item.value.casefold().startswith(needle),
            )
        )
    return matches


def command_suggestions(items: list[JsonObject]) -> list[Suggestion]:
    """Offer Commands and Skills as `/<name>` with their description.

    A Skill a command shadows (`slash` false) is left out: `/<name>` runs the
    command, so only `$<name>` triggers that Skill.
    """
    result: list[Suggestion] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("name") or item.get("slash") is False:
            continue
        name = str(item["name"]).lstrip(_COMMAND_MARKER)
        kind = str(item.get("type") or "command")
        description = one_line(str(item.get("description") or ""), 58)
        label = f"/{name} · {description}" if description else f"/{name}"
        result.append(Suggestion(label, name, kind, send=item.get("argument") == "none"))
    return result


def model_suggestions(models: list[JsonObject], *, current: str | None = None) -> list[Suggestion]:
    """Offer the chat Models with the reference a `/model` message needs."""
    return [
        Suggestion(label, reference, "model", send=True)
        for label, reference in model_choices(models, current=current)
    ]


def file_suggestions(paths: list[str], root: str | None = None) -> list[Suggestion]:
    """Offer server files by path; taking one mentions it in the draft."""
    return [
        Suggestion(path, path, "file", file_root=root)
        for path in paths
        if isinstance(path, str) and path
    ]


def _format_suggestion(item: Suggestion, col_width: int) -> Content:
    """Two-column typography for docked suggestions without altering `item.label`."""
    label = terminal_text(item.label)
    if item.kind in {"command", "skill"}:
        head, sep, desc = label.partition(" · ")
        head_style = "bold $accent" if item.kind == "command" else "bold $foreground"
        if sep:
            padded = head.ljust(col_width)
            return Content.assemble((padded, head_style), ("  ", ""), (desc, "$text-muted"))
        return Content.assemble((head, head_style))
    if item.kind == "model":
        parts = label.split(" · ")
        if len(parts) >= 2:
            segments: list[str | tuple[str, str]] = [
                (parts[0].ljust(col_width), "$foreground"),
                ("  ", ""),
                (parts[1], "$text-muted"),
            ]
            for extra in parts[2:]:
                style = "bold $accent" if extra == "current" else "$text-dim"
                segments.extend([(" · ", "$text-dim"), (extra, style)])
            return Content.assemble(*segments)
        return Content.assemble((label, "$foreground"))
    if item.kind == "file":
        folder, slash, name = label.rpartition("/")
        if slash:
            return Content.assemble((f"{folder}/", "$text-muted"), (name, "$foreground"))
        return Content.assemble((label, "$foreground"))
    return Content.assemble((label, "$foreground"))


class CompletionBar(Vertical):
    """The suggestion sheet, docked seamlessly above the composer."""

    DEFAULT_CSS = """
    CompletionBar { display: none; height: auto; max-height: 11; margin: 0 1;
        border: none; border-left: heavy $accent; border-bottom: solid $rule;
        background: $surface; padding: 0 1 0 1; }
    CompletionBar.visible { display: block; }
    CompletionBar #completion-title { height: 1; color: $text-dim; padding: 0 1; }
    CompletionBar OptionList { height: auto; max-height: 8; background: transparent;
        border: none; padding: 0; }
    CompletionBar OptionList > .option-list--option { padding: 0 1; }
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._labels: list[str] = []

    @property
    def options(self) -> OptionList:
        return self.query_one("#completion-options", OptionList)

    @override
    def compose(self) -> ComposeResult:
        yield Static("", id="completion-title", markup=False)
        yield OptionList(id="completion-options", markup=False)

    def show(self, title: str, suggestions: list[Suggestion], index: int) -> None:
        """Render the sheet, reusing the option rows when they did not change."""
        self.query_one("#completion-title", Static).update(terminal_text(title), layout=False)
        labels = [item.label for item in suggestions]
        options = self.options
        if labels != self._labels:
            self._labels = labels
            col_width = min(
                24,
                max((len(item.label.partition(" · ")[0]) for item in suggestions), default=12),
            )
            options.clear_options()
            options.add_options(
                Option(_format_suggestion(item, col_width), id=str(position))
                for position, item in enumerate(suggestions)
            )
        options.highlighted = index
        self.add_class("visible")

    def hide(self) -> None:
        self.remove_class("visible")

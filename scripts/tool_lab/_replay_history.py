"""Reconstruct file contents from a Session's Tool history for ``replay``.

A Session's Tool calls are simulated forward in call order. A file's content
becomes known from a complete ``read`` result (gutters stripped; ``read`` shows
CRLF and CR as LF, so its line endings are unknown), from an ``apply_patch``
call that writes the whole file (Add File, or ``path`` with ``content``), or
from the content a read-before-write refusal shows. A recorded successful call
advances the files it names by dispatching it again, through the current
engine, on the simulated contents; the dispatch must end with the recorded
status. Later evidence checks the simulation: ``read`` results (whole or
windowed), the changed regions a successful result shows with gutters, the
excerpts a failure shows, and line counts. Evidence that agrees confirms every
call made on that file since the last check; evidence that contradicts drops
those calls and resynchronizes from a complete view, or leaves the file
unknown. Shell commands, other Sessions and external writes change files
unseen; they show up only as contradictions, or as a result note that the
file changed after the Session last read it.

Paths are keyed per Session: absolute paths by their normalized lowercase
form, relative ones under the Session's working directory when absolute and
relative spellings of the same file reveal it, else by themselves.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.tools._line_diff import line_opcodes
from core.tools._patch_requests import normalize_patch_arguments, patch_operations
from core.tools.arguments import split_text_lines
from core.tools.syntax_check import warning_for_edited_file
from scripts.tool_lab._replay_evidence import (
    HistoryCall,
    Recorded,
    View,
    patch_evidence,
    read_view,
    recorded,
)
from scripts.tool_lab._replay_paths import (
    SessionPaths,
    call_paths,
    infer_cwd,
    rewrite_paths,
)

# Recorded failures that depend on the machine, not on the call and the file text.
ENVIRONMENTAL_CODES = frozenset({"file_write_error", "file_modified_since_read", "file_changed"})
# A later edit this close (in Tool calls) that revises added lines marks a suspect success.
SUSPECT_WINDOW = 6
_FULL_STATUSES = frozenset({"applied", "unchanged"})

# --- Simulation -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Dispatched:
    """One call dispatched in a scratch workspace: its outcome and the files after it."""

    ok: bool
    status: str
    error_code: str | None
    text: str
    files: dict[str, str | None]


type Dispatch = Callable[[Any, dict[str, str | None], set[str]], Awaitable[Dispatched]]


@dataclass(slots=True)
class _File:
    known: bool = False
    content: str | None = None
    source: str = ""
    # Whether the line endings are the file's own; ``read`` shows every line break as LF.
    exact: bool = True
    # Simulated changes since the content was last observed.
    steps: int = 0
    stamped: bool = False
    pending: list[_Case] = field(default_factory=list)
    # Read windows of the unknown file since its last change, until they cover it.
    pieces: View | None = None


@dataclass(slots=True)
class _Case:
    record: dict[str, Any]
    index: int
    run_id: str | None
    keys: dict[str, str]
    checks: dict[str, str] = field(default_factory=dict)
    contradicted: bool = False
    awaiting: set[str] = field(default_factory=set)
    eventual: dict[str, str | None] = field(default_factory=dict)
    between: int = 0
    own: dict[str, str | None] | None = None
    flags: set[str] = field(default_factory=set)


@dataclass(slots=True)
class _Watch:
    case: _Case
    index: int
    after: list[str]
    added: set[int]


@dataclass(slots=True)
class SessionStats:
    calls: int = 0
    cases: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    targets: Counter[str] = field(default_factory=Counter)
    verified: Counter[str] = field(default_factory=Counter)
    contradictions: int = 0
    # Recorded successes on fully known files that the current engine ends differently.
    mismatches: Counter[str] = field(default_factory=Counter)

    def merge(self, other: SessionStats) -> None:
        self.calls += other.calls
        self.cases += other.cases
        self.skipped.update(other.skipped)
        self.targets.update(other.targets)
        self.verified.update(other.verified)
        self.contradictions += other.contradictions
        self.mismatches.update(other.mismatches)


class SessionReplay:
    """Simulate one Session's file history and collect its replayable apply_patch calls."""

    def __init__(
        self,
        calls: list[HistoryCall],
        dispatch: Dispatch,
        *,
        admit: Callable[[HistoryCall], bool],
    ) -> None:
        self._calls = calls
        self._dispatch = dispatch
        self._admit = admit
        self.paths = SessionPaths(infer_cwd(calls))
        self._files: dict[str, _File] = {}
        self._cases: list[_Case] = []
        self._awaiting: list[_Case] = []
        self._watches: dict[str, list[_Watch]] = defaultdict(list)
        self.stats = SessionStats()

    async def run(self) -> list[dict[str, Any]]:
        for index, call in enumerate(self._calls):
            if call.own and index and not self._calls[index - 1].own:
                # Inherit the simulated files without counting the ancestor's diagnostics again.
                self.stats = SessionStats()
            if call.name == "read":
                self._read(call)
            elif call.name == "apply_patch" or (call.name == "write" and call.ok is False):
                await self._patch(index, call)
            elif call.name in {"edit", "write"} and call.ok:
                await self._legacy(index, call)
        return self._records()

    # Observations ------------------------------------------------------------------

    def _file(self, key: str) -> _File:
        return self._files.setdefault(key, _File())

    def _observe(self, key: str, view: View, source: str) -> str | None:
        """Check the file against a view; return the kind of check when they agree."""
        if view.garbled():
            return None
        state = self._file(key)
        kind = "full" if view.full else "window"
        if state.known and view.agrees(state.content):
            for case in state.pending:
                case.checks.setdefault(key, kind)
            state.pending.clear()
            if view.full:
                state.steps = 0
            return kind
        if state.known:
            self.stats.contradictions += 1
        self._lose(key)
        if view.content is not None:
            content = view.content + ("\n" if view.ending_unknown else "")
            state.known, state.content, state.source, state.steps = True, content, source, 0
            state.exact = False
        elif view.absent:
            state.known, state.content, state.source, state.steps = True, None, source, 0
            state.exact = True
        elif source == "read":
            self._piece_together(state, view)
        return None

    def _piece_together(self, state: _File, view: View) -> None:
        """Collect read windows of an unknown file; know it once they cover every line."""
        if view.total is None or not view.lines:
            return
        pieces = state.pieces
        if pieces is None or pieces.total != view.total:
            pieces = state.pieces = View(total=view.total)
        for number, entry in view.lines.items():
            if pieces.lines.setdefault(number, entry) != entry:
                pieces = state.pieces = View(total=view.total, lines=dict(view.lines))
                break
        if view.final_newline is not None:
            pieces.final_newline = view.final_newline
        content = pieces.complete_lines()
        if content is not None:
            state.known, state.content, state.source, state.steps = True, content, "reads", 0
            state.exact = False
            state.pieces = None

    def _lose(self, key: str) -> None:
        """Drop the calls made on this file since its last check; its content is unknown."""
        state = self._file(key)
        for case in state.pending:
            case.contradicted = True
        state.pending.clear()
        state.known, state.content = False, None

    def _read(self, call: HistoryCall) -> None:
        names = call_paths("read", call.arguments())
        key = self.paths.key(names[0]) if names else None
        if key is None:
            return
        envelope = call.envelope()
        if envelope is None or not envelope["ok"]:
            if call.error_code == "file_not_found":
                self._observe(key, View(absent=True), "read")
            return
        data = envelope.get("data")
        text = data.get("content") if isinstance(data, dict) else None
        view = read_view(text) if isinstance(text, str) else None
        if view is not None:
            self._observe(key, view, "read")
            self._file(key).stamped = True

    # apply_patch -----------------------------------------------------------------

    async def _patch(self, index: int, call: HistoryCall) -> None:
        admitted = call.own and call.name == "apply_patch" and self._admit(call)
        if admitted:
            self.stats.calls += 1
        arguments = call.arguments()
        result = recorded(call)
        if not isinstance(arguments, dict):
            if admitted:
                self.stats.skipped["unreadable arguments"] += 1
            return
        names = call_paths(call.name, arguments)
        keys = {name: self.paths.key(name) for name in names}
        known_keys = {key for key in keys.values() if key is not None}
        evidence = patch_evidence(call.envelope())
        resolve = self.paths.label_resolver(keys)
        stale = {key for label in evidence.stale if (key := resolve(label)) is not None}
        if result.error_code == "file_modified_since_read" and len(known_keys) == 1:
            stale.update(known_keys)
        for key in stale:
            self._lose(key)
            state = self._file(key)
            state.pieces = None
            state.stamped = False
            self.stats.contradictions += 1
        # What the result shows of the files as they were when the call ran.
        agreed: dict[str, str] = {}
        for label, view in evidence.before.items():
            if (key := resolve(label)) is not None and not (view.absent and key not in self._files):
                kind = self._observe(key, view, "guard" if label in evidence.guarded else "result")
                if kind:
                    agreed[key] = kind
        if len(known_keys) == 1 and evidence.excerpts.says_anything():
            key = next(iter(known_keys))
            if kind := self._observe(key, evidence.excerpts, "result"):
                agreed.setdefault(key, kind)
        guarded = {key for label in evidence.guarded if (key := resolve(label)) is not None}
        stamped = {key for label in evidence.stamped if (key := resolve(label)) is not None}
        for key in guarded:
            state = self._file(key)
            if state.known and state.content is None:
                self._lose(key)
                self.stats.contradictions += 1
        replaced = {key for label in evidence.replaced if (key := resolve(label)) is not None}
        case = None
        if admitted:
            case = self._case(index, call, result, arguments, keys, guarded, replaced)
        if case is not None:
            case.checks.update((key, kind) for key, kind in agreed.items() if key in case.keys)
        befores = {key: self._file(key).content for key in known_keys if self._file(key).known}
        if result.ok:
            await self._advance(
                index, call, arguments, keys, result, case, befores, guarded=guarded
            )
        for key in known_keys:
            state = self._file(key)
            if key in guarded:
                state.stamped = key in stamped
            elif result.ok and state.known and state.content is not None:
                state.stamped = True
        for label, view in evidence.after.items():
            if (key := resolve(label)) is not None and view.says_anything():
                self._observe(key, view, "result")

    def _case(
        self,
        index: int,
        call: HistoryCall,
        result: Recorded,
        arguments: dict[str, Any],
        keys: dict[str, str | None],
        guarded: set[str],
        replaced: set[str],
    ) -> _Case | None:
        if result.error_code in ENVIRONMENTAL_CODES:
            self.stats.skipped["environmental failure"] += 1
            return None
        if any(key is None for key in keys.values()):
            self.stats.skipped["unsupported path"] += 1
            return None
        first = self._first_actions(arguments)
        workspace: dict[str, str] = {}
        for name, key in keys.items():
            assert key is not None
            state = self._files.get(key)
            if state is None or not state.known:
                missing = first.get(key) == "add" and key not in replaced and key not in guarded
                if not missing and not (result.error_code == "file_not_found" and len(keys) == 1):
                    self.stats.skipped["unknown file state"] += 1
                    return None
                self._files[key] = _File(known=True, source="assumed absent")
            location = self.paths.workspace(name)
            assert location is not None
            workspace.setdefault(key, location)
        replacements = self.paths.replacements(keys, workspace)
        replay_arguments = rewrite_paths(arguments, replacements)
        if not self.paths.rewritten(replay_arguments, set(workspace.values())):
            self.stats.skipped["path rewrite"] += 1
            return None
        files = []
        for key, location in workspace.items():
            state = self._files[key]
            files.append(
                {
                    "path": location,
                    "content": state.content,
                    "read": key not in guarded and (state.stamped or bool(result.ok)),
                    "source": state.source,
                    "endings": "exact" if state.exact else "lf_assumed",
                    "steps": state.steps,
                }
            )
        record = {
            "id": f"{call.session_key}-{call.seq}-{call.ordinal}",
            "session": call.session_id,
            "run": call.run_id,
            "model": call.model,
            "created_at": call.created_at,
            "tool": call.name,
            "arguments": arguments,
            "replay_arguments": replay_arguments,
            "files": files,
            "recorded": result.as_json(),
        }
        case = _Case(record, index, call.run_id, workspace)
        for key in workspace:
            self._files[key].pending.append(case)
        if result.status in {"failed", "partial"}:
            case.awaiting = set(workspace)
            self._awaiting.append(case)
        self._cases.append(case)
        return case

    def _first_actions(self, arguments: Any) -> dict[str, str]:
        """For each file key, how the call first touches it: add, delete, move, update, into."""
        try:
            normalized = normalize_patch_arguments(arguments)
            operations = patch_operations(normalized) if isinstance(normalized, dict) else []
        except Exception:
            return {}
        first: dict[str, str] = {}
        for operation in operations:
            touched = ((operation.path, operation.action), (operation.destination, "into"))
            for name, action in touched:
                key = self.paths.key(name) if name else None
                if key is not None:
                    first.setdefault(key, action)
        return first

    async def _advance(
        self,
        index: int,
        call: HistoryCall,
        arguments: dict[str, Any],
        keys: dict[str, str | None],
        result: Recorded,
        case: _Case | None,
        befores: dict[str, str | None],
        *,
        guarded: set[str] | None = None,
    ) -> None:
        """Apply a recorded successful call to the simulated files with the current engine."""
        workspace: dict[str, str] = {}
        for name, key in keys.items():
            location = self.paths.workspace(name)
            if key is not None and location is not None:
                workspace.setdefault(key, location)
        if len(workspace) < len(set(keys.values())) or any(
            not self._file(key).known for key in guarded or ()
        ):
            for key in workspace:
                self._lose(key)
            return
        first = self._first_actions(arguments)
        for key in workspace:
            self._file(key).pieces = None
        # Files the call creates or removes need no known content beforehand.
        derivable = {
            key
            for key in workspace
            if self._file(key).known or first.get(key) in {"add", "delete", "move"}
        }
        if not derivable:
            for key in workspace:
                self._lose(key)
            self._resolve(index, call, set(workspace), resolved=False)
            return
        replacements = self.paths.replacements(keys, workspace)
        replay_arguments = rewrite_paths(arguments, replacements)
        files: dict[str, str | None] = {}
        for key, location in workspace.items():
            state = self._file(key)
            # A file the call deletes or moves away existed; its content does not matter.
            placeholder = "" if first.get(key) in {"delete", "move"} else None
            files[location] = state.content if state.known else placeholder
        stamped = {
            location
            for key, location in workspace.items()
            if files[location] is not None and (not guarded or key not in guarded)
        }
        try:
            outcome = await self._dispatch(replay_arguments, files, stamped)
        except UnicodeEncodeError:
            outcome = Dispatched(False, "failed", "unwritable", "", {})
        all_known = all(self._file(key).known for key in workspace)
        if outcome.status != result.status and (all_known or not outcome.ok):
            if all_known:
                kind = f"{result.status} -> {outcome.status} {outcome.error_code or ''}"
                self.stats.mismatches[kind.strip()] += 1
            for key in workspace:
                self._lose(key)
            self._resolve(index, call, set(workspace), resolved=False)
            return
        # A file moved here takes the content of its source, which must be known.
        sources_known = all(self._file(k).known for k in workspace if first.get(k) != "into")
        afters: dict[str, str | None] = {}
        for key, location in workspace.items():
            state = self._file(key)
            if key in derivable or (first.get(key) == "into" and sources_known):
                after = outcome.files.get(location)
                if after != state.content or not state.known:
                    state.steps += 1
                state.exact = state.exact or not state.known
                state.known, state.content, state.source = True, after, "simulated"
                afters[key] = after
            else:
                self._lose(key)
        if case is not None and result.status in _FULL_STATUSES and set(case.keys) <= set(afters):
            case.own = {case.keys[key]: afters[key] for key in case.keys}
            self._watch(index, case, befores, afters)
        self._check_watches(index, set(workspace), befores, afters)
        # After a partial success, a later one also holds changes the failed call never meant.
        self._resolve(index, call, set(afters), resolved=result.status in _FULL_STATUSES)

    async def _legacy(self, index: int, call: HistoryCall) -> None:
        """Advance files through a call of the archived edit or write Tool."""
        arguments = call.arguments()
        if not isinstance(arguments, dict):
            return
        names = call_paths(call.name, arguments)
        keys = {name: self.paths.key(name) for name in names}
        befores = {k: self._file(k).content for k in keys.values() if k and self._file(k).known}
        legacy = Recorded(True, "applied", None, "", ())
        await self._advance(index, call, arguments, keys, legacy, None, befores)
        for key in keys.values():
            if key is not None and self._file(key).known:
                self._file(key).stamped = True

    # Targets and suspicion flags -----------------------------------------------------

    def _resolve(self, index: int, call: HistoryCall, keys: set[str], *, resolved: bool) -> None:
        """Give earlier failed calls of the Run the content after this success as target.

        With ``resolved`` false the calls lose their claim on these files instead.
        """
        for case in self._awaiting:
            if case.run_id != call.run_id or case.index >= index:
                continue
            for key in case.awaiting & keys:
                state = self._file(key)
                if resolved and state.known:
                    case.eventual[case.keys[key]] = state.content
                    case.between = max(case.between, index - case.index - 1)
                case.awaiting.discard(key)
        self._awaiting = [case for case in self._awaiting if case.awaiting]

    def _watch(
        self,
        index: int,
        case: _Case,
        befores: dict[str, str | None],
        afters: dict[str, str | None],
    ) -> None:
        for key, location in case.keys.items():
            before, after = befores.get(key), afters.get(key)
            if before is None or after is None or before == after:
                continue
            if Path(location).suffix.lower() in {".py", ".json"}:
                warning = warning_for_edited_file(Path(location), before, after)
                if warning and warning.startswith("Syntax check failed after this edit"):
                    case.flags.add("S")
            old, new = split_text_lines(before), split_text_lines(after)
            added = {
                j
                for tag, _i1, _i2, j1, j2 in line_opcodes(old, new)
                if tag in {"insert", "replace"}
                for j in range(j1, j2)
            }
            if added:
                self._watches[key].append(_Watch(case, index, new, added))

    def _check_watches(
        self,
        index: int,
        keys: set[str],
        befores: dict[str, str | None],
        afters: dict[str, str | None],
    ) -> None:
        """Flag the last successes on these files whose added lines this call revises."""
        for key in keys:
            watches = self._watches.get(key)
            if not watches:
                continue
            before, after = befores.get(key), afters.get(key)
            remaining = []
            for watch in watches:
                if watch.index == index or index - watch.index > SUSPECT_WINDOW:
                    if watch.index == index:
                        remaining.append(watch)
                    continue
                if before is None or after is None:
                    continue
                old = split_text_lines(before)
                mapping = _line_map(watch.after, old)
                removed = {
                    i
                    for tag, i1, i2, _j1, _j2 in line_opcodes(old, split_text_lines(after))
                    if tag in {"delete", "replace"}
                    for i in range(i1, i2)
                }
                revised = {line for line in watch.added if mapping.get(line) in removed}
                if revised:
                    watch.case.flags.add("H2")
                if any(_repeats_neighbor(watch.after, line) for line in revised):
                    watch.case.flags.add("H1")
            self._watches[key] = remaining

    # Output ----------------------------------------------------------------------

    def _records(self) -> list[dict[str, Any]]:
        records = []
        for case in self._cases:
            if case.contradicted:
                self.stats.skipped["contradicted by later evidence"] += 1
                continue
            record = case.record
            checks = [case.checks.get(key) for key in case.keys]
            if checks and all(check == "full" for check in checks):
                verified = "full"
            elif checks and all(checks):
                verified = "window"
            else:
                verified = "none"
            record["verified"] = verified
            record["target"] = None
            if case.own is not None:
                record["target"] = {"label": "self", "files": case.own, "flags": sorted(case.flags)}
            elif case.eventual:
                record["target"] = {
                    "label": "eventual",
                    "files": case.eventual,
                    "between": case.between,
                }
            self.stats.cases += 1
            self.stats.verified[verified] += 1
            self.stats.targets[record["target"]["label"] if record["target"] else "none"] += 1
            records.append(record)
        return records


def _line_map(old: list[str], new: list[str]) -> dict[int, int]:
    """Map line indexes of ``old`` to the equal lines of ``new``."""
    if old == new:
        return {index: index for index in range(len(old))}
    mapping: dict[int, int] = {}
    for tag, i1, i2, j1, _j2 in line_opcodes(old, new):
        if tag == "equal":
            mapping.update((i1 + offset, j1 + offset) for offset in range(i2 - i1))
    return mapping


def _repeats_neighbor(lines: list[str], index: int) -> bool:
    text = lines[index].strip()
    if not text:
        return False
    return any(
        0 <= other < len(lines) and lines[other].strip() == text for other in (index - 1, index + 1)
    )

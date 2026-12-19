"""Built-in memory tool for pinned USER.md and MEMORY.md entries."""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from core.memory import (
    MEMORY_PROMPT_MODE_SCOPES,
    MemoryBudgetError,
    MemoryError,
    MemoryFileError,
    MemoryInputError,
    MemoryMatchError,
    MemoryScope,
    MemoryService,
    MemoryWriter,
)
from core.projects import ProjectError, ProjectStore
from core.tools._tool_display import _builtin_display
from core.tools.availability import MEMORY_TOOL_NAME
from core.tools.call_syntax import (
    SpellingAliases,
    is_placeholder,
    normalize_call_arguments,
    spelling,
)
from core.tools.contracts import ToolContract, ToolContractError, compile_tool_contract
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDefinitionProfile,
    ToolDefinitionProfileContext,
    ToolDisplay,
    ToolDisplayPart,
    ToolRegistry,
    offload_tool_handler,
    tool_failure,
    tool_success,
)

MEMORY_ACTIONS = ("list", "add", "replace", "remove")
MEMORY_SCOPES: tuple[MemoryScope, ...] = ("user", "agent", "project")
_SCOPE_DESCRIPTIONS = {
    "user": "Scope user holds facts about the user and standing preferences not owned by a Skill.",
    "agent": (
        "Scope agent holds stable facts about your environment, hosts, tools and ongoing "
        "working context."
    ),
    "project": (
        "Scope project holds lasting project decisions, user preferences and corrections "
        "shared with other Agents working in that Project."
    ),
}


def _memory_description(scopes: tuple[MemoryScope, ...]) -> str:
    return " ".join(
        (
            "Manage Memory shown to you in future Sessions.",
            *(_SCOPE_DESCRIPTIONS[scope] for scope in scopes),
            "Multi-step task procedures and corrections for an existing Skill belong in that "
            "Skill, not in Memory.",
            "Change or remove an entry by old_text, any unique part of its current text; "
            "a failed match returns the current entries.",
        )
    )


def _scope_parameter(scopes: tuple[MemoryScope, ...]) -> JsonObject:
    if scopes == ("project",):
        description = "Use project for every action unless you supply project_id."
    else:
        personal = "user and agent Memory" if "user" in scopes else "agent Memory"
        add = "For add, supply scope or project_id." if "project" in scopes else "Required for add."
        selection = "Omit both" if "project" in scopes else "Omit"
        description = f"{add} {selection} for list, replace or remove to use {personal}."
    return {"type": "string", "enum": list(scopes), "description": description}


MEMORY_TOOL_DESCRIPTION = _memory_description(MEMORY_SCOPES)
_MEMORY_CONTENT_PARAMETER: JsonObject = {
    "type": "string",
    "minLength": 1,
    "description": (
        "One concise declarative fact: the new entry for add, the complete replacement "
        "entry for replace."
    ),
}
_MEMORY_OLD_TEXT_PARAMETER: JsonObject = {
    "type": "string",
    "minLength": 1,
    "description": "For replace and remove: a unique part of the entry's current text.",
}

MEMORY_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": list(MEMORY_ACTIONS),
            "description": "list shows current entries; add, replace, or remove changes one.",
        },
        "scope": _scope_parameter(MEMORY_SCOPES),
        "project_id": {
            "type": "string",
            "description": (
                "For Project Memory: id of the Working Project or a loaded Project Context. "
                "Omit when only one is active."
            ),
        },
        "content": _MEMORY_CONTENT_PARAMETER,
        "old_text": _MEMORY_OLD_TEXT_PARAMETER,
    },
    "required": ["action"],
}


def _memory_profile(context: ToolDefinitionProfileContext) -> ToolDefinitionProfile | None:
    personal = MEMORY_PROMPT_MODE_SCOPES[context.memory_prompt_mode]
    scopes = tuple(
        scope
        for scope in MEMORY_SCOPES
        if scope in personal or (scope == "project" and context.project_memory_enabled)
    )
    if not scopes:
        return None
    properties = {**MEMORY_TOOL_PARAMETERS["properties"], "scope": _scope_parameter(scopes)}
    if "project" not in scopes:
        del properties["project_id"]
    return ToolDefinitionProfile(
        key=",".join(scopes),
        description=_memory_description(scopes),
        parameters={**MEMORY_TOOL_PARAMETERS, "properties": properties},
    )


# Positional ids from results before entries were addressed by text. Accepted so an
# id copied from older conversation history gets a precise refusal naming the entry
# at that position instead of a generic unknown-parameter error.
_MEMORY_UNADVERTISED_PARAMETERS: JsonObject = {"entry_id": {}}

_MEMORY_FIELD_ALIASES = SpellingAliases(
    {
        "scope": ("target",),
        "project_id": ("project", "project_name"),
        "content": ("new_text", "new_content", "new_string", "text"),
        "old_text": ("old_string", "old_content", "old", "match", "find"),
        "entry_id": ("id", "index"),
    }
)
_ACTION_SYNONYMS: dict[str, tuple[str, ...]] = {
    "add": ("add", "create", "append", "insert", "save", "store", "remember", "write"),
    "replace": ("replace", "update", "edit", "modify", "change"),
    "remove": ("remove", "delete", "forget", "drop", "erase"),
    "list": ("list", "read", "show", "view", "get"),
}
_SCOPE_SYNONYMS: dict[str, tuple[str, ...]] = {
    "user": ("user", "profile", "userprofile", "usermd", "usermemory"),
    "agent": ("agent", "memory", "agentmemory", "memorymd"),
    "project": ("project", "projectmemory"),
}


def is_memory_read_action(arguments: Any) -> bool:
    """Return whether raw JSON or parsed memory arguments request a read-only list."""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return False
    if not isinstance(arguments, Mapping):
        return False
    action = arguments.get("action")
    return isinstance(action, str) and spelling(action) in _ACTION_SYNONYMS["list"]


# Consecutive failed mutations tolerated per run before the tool cuts the loop off.
# Recovery from a full scope is normally a single failure (add rejected → remove
# succeeds → re-add), so a legitimate flow never approaches this; the cap only bites
# a model that keeps re-issuing failing writes and would otherwise loop the turn to
# budget exhaustion, re-sending the whole context each round and starving the reply.
_MAX_MEMORY_FAILURES_PER_RUN = 3
_PREVIEW_CHARS = 200
# How the user sees each scope, the same headings the Memory block shows.
_NAMES = {"agent": "Agent Memory", "user": "User Profile", "project": "Project Memory"}


class _MemoryThrashTracker:
    """Per-run counter of consecutive failed memory mutations (thrash guard).

    Keyed by run id and reset on the first successful mutation of that run. Bounded
    so a long-lived process never accumulates state: a success drops the run's entry,
    and the map evicts oldest-first past a fixed cap. Mutation handlers run in worker
    threads, so the counter is guarded by a lock.
    """

    _MAX_TRACKED_RUNS = 512

    def __init__(self) -> None:
        self._counts: OrderedDict[str, int] = OrderedDict()
        self._lock = threading.Lock()

    def record_failure(self, run_id: str) -> int:
        """Increment and return the run's consecutive-failure count."""
        with self._lock:
            count = self._counts.get(run_id, 0) + 1
            self._counts[run_id] = count
            self._counts.move_to_end(run_id)
            while len(self._counts) > self._MAX_TRACKED_RUNS:
                self._counts.popitem(last=False)
            return count

    def record_success(self, run_id: str) -> None:
        """Reset the run's failure count after a successful mutation."""
        with self._lock:
            self._counts.pop(run_id, None)


class _MemoryRefusalError(Exception):
    """A call whose intended change is unclear; nothing was changed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def make_memory_handler(memory_service: MemoryService, projects: ProjectStore | None = None):
    """Create a memory tool handler bound to a memory service."""

    tracker = _MemoryThrashTracker()

    def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        return memory_handler(context, arguments, memory_service, tracker, projects)

    return offload_tool_handler(handler)


def memory_handler(
    context: ToolContext,
    arguments: JsonObject,
    memory_service: MemoryService,
    tracker: _MemoryThrashTracker | None = None,
    projects: ProjectStore | None = None,
) -> JsonObject:
    """Handle a memory tool call and return a stable vBot result envelope.

    ``tracker`` is the per-run thrash guard the runtime handler supplies; when it is
    absent (direct callers, tests) the guard is simply inert and behavior is unchanged.
    """
    action = arguments.get("action")
    if not isinstance(action, str) or action not in MEMORY_ACTIONS:
        return tool_failure(
            "invalid_arguments",
            f"Nothing was changed. Unknown action {action!r}. Use {', '.join(MEMORY_ACTIONS)}.",
        )
    scope = arguments.get("scope")
    if scope is not None and scope not in MEMORY_SCOPES:
        return tool_failure(
            "invalid_arguments",
            f"Nothing was changed. Unknown scope {scope!r}. Use user, agent or project.",
        )
    selected = arguments.get("project_id")
    if selected is not None:
        if not isinstance(selected, str):
            return tool_failure(
                "invalid_arguments", "Nothing was changed. Supply the active Project's id as text."
            )
        if scope not in (None, "project"):
            return tool_failure(
                "invalid_arguments",
                f"Nothing was changed. project_id {selected!r} selects Project Memory but scope "
                f"is {scope!r}. Omit project_id for {scope} Memory or set scope to project.",
            )
        scope = "project"
    personal = _personal_scopes(context)
    try:
        if scope == "project":
            result = _project_memory_result(context, arguments, memory_service, projects)
        elif not personal or (scope is not None and scope not in personal):
            result = tool_failure(
                "memory_unavailable",
                "Nothing was changed. "
                + (
                    f"Scope {scope!r} is unavailable."
                    if scope
                    else "Personal Memory is unavailable."
                )
                + " "
                + _scope_hint(context, personal, projects, listing=action == "list"),
            )
        elif action == "add" and scope is None:
            result = tool_failure(
                "invalid_arguments",
                "Nothing was changed. add needs scope. " + _scope_hint(context, personal, projects),
            )
        else:
            result = _run_memory_operation(
                context, arguments, memory_service, Path(context.workspace), scope, personal
            )
            if scope is None and not result["ok"] and result["error"]["code"] == "memory_no_match":
                enabled = _enabled_projects(context, projects)
                if enabled:
                    result["error"]["message"] += "\n" + _project_list_hint(context, enabled)
    except MemoryFileError as error:
        result = tool_failure("memory_error", error.tool_message(project=scope == "project"))
    except MemoryInputError as error:
        result = tool_failure("invalid_arguments", str(error))
    except MemoryError as error:
        result = tool_failure("memory_error", str(error))

    if tracker is not None and action != "list":
        if result["ok"]:
            tracker.record_success(context.run_id)
        elif result["error"]["code"] != "invalid_arguments":
            return _mutation_failure(
                tracker, context.run_id, result["error"]["code"], result["error"]["message"]
            )
    return result


def _personal_scopes(context: ToolContext) -> tuple[MemoryScope, ...]:
    if not context.workspace or not Path(context.workspace).parts:
        return ()
    return MEMORY_PROMPT_MODE_SCOPES[context.memory_prompt_mode]


def _active_projects(context: ToolContext) -> set[str]:
    return {p for p in (context.working_project_id, context.skill_project_id) if p}


def _enabled_projects(context: ToolContext, projects: ProjectStore | None) -> list[str]:
    if not context.project_memory_enabled or projects is None:
        return []
    available = []
    for project_id in sorted(_active_projects(context)):
        try:
            with projects.memory_guard(project_id) as (_, enabled):
                if enabled:
                    available.append(project_id)
        except ProjectError, OSError:
            continue
    return available


def _project_list_hint(context: ToolContext, enabled: list[str]) -> str:
    if len(_active_projects(context)) == 1:
        return 'To check Project Memory, call memory with {"action":"list","scope":"project"}.'
    return (
        'To check Project Memory, use action "list" with scope "project" '
        f"and set project_id to {' or '.join(map(_quote, enabled))}."
    )


def _scope_hint(
    context: ToolContext,
    personal: tuple[MemoryScope, ...],
    projects: ProjectStore | None,
    *,
    listing: bool = False,
) -> str:
    enabled = _enabled_projects(context, projects)
    if listing and not personal and enabled:
        return _project_list_hint(context, enabled)
    choices = []
    if "user" in personal:
        choices.append('"user" for facts about the user and their standing preferences')
    if "agent" in personal:
        choices.append('"agent" for stable environment facts')
    if enabled:
        choices.append('"project" for lasting decisions and preferences shared in that Project')
    if choices:
        return "Use " + " or ".join(choices) + "."
    if context.project_memory_enabled and not _active_projects(context):
        return "No Project Context is active. " + _project_context_hint(context)
    return "Ask the user to enable the needed Memory scope."


def _project_context_hint(context: ToolContext) -> str:
    return (
        "Use the project Tool to load the intended Project Context first."
        if context.can_call("project")
        else "Ask the user to open the intended Project."
    )


def _project_memory_result(
    context: ToolContext,
    arguments: JsonObject,
    service: MemoryService,
    projects: ProjectStore | None,
) -> JsonObject:
    """Resolve a live Project target without changing the Session's execution identity."""
    if not context.project_memory_enabled or projects is None:
        return tool_failure(
            "memory_unavailable",
            "Nothing was changed. Project Memory is unavailable for this Agent. "
            "Ask the user to enable Project Memory in the Agent settings.",
        )
    active = _active_projects(context)
    selected = arguments.get("project_id")
    if selected is not None and selected not in active:
        choices = f"Active Project Contexts: {', '.join(sorted(active))}. " if active else ""
        return tool_failure(
            "memory_project_unavailable",
            f"Nothing was changed. Project {selected!r} is not an active Project Context. "
            + choices
            + _project_context_hint(context),
        )
    if selected is None:
        if len(active) != 1:
            return tool_failure(
                "memory_project_ambiguous" if active else "memory_project_unavailable",
                "Nothing was changed. "
                + (
                    f"More than one Project Context is active: {', '.join(sorted(active))}. "
                    "Set project_id to the Project whose Memory you mean."
                    if active
                    else "No Project Context is active. " + _project_context_hint(context)
                ),
            )
        selected = next(iter(active))
    entered = False
    try:
        with projects.memory_guard(selected) as (workspace, enabled):
            if not enabled:
                return tool_failure(
                    "memory_unavailable",
                    f"Nothing was changed. Project Memory is disabled for {selected!r}. "
                    "Ask the user to enable it in that Project's settings.",
                )
            entered = True
            result = _run_memory_operation(
                context, arguments, service, workspace, "project", ("project",), project_id=selected
            )
    except ProjectError, OSError:
        if entered and arguments["action"] != "list":
            return tool_failure(
                "memory_error",
                f"The change to Project {selected!r} could not be confirmed. Ask the user to "
                "restore access, then list its Memory before retrying.",
            )
        return tool_failure(
            "memory_error",
            f"Nothing was changed. Project Memory for {selected!r} is unavailable. "
            "Ask the user to restore access to that Project.",
        )
    if result["ok"]:
        result["data"]["project_id"] = selected
    else:
        result["error"]["message"] += f"\nProject: {selected}"
    return result


def _run_memory_operation(
    context: ToolContext,
    arguments: JsonObject,
    service: MemoryService,
    workspace: Path,
    scope: MemoryScope | None,
    available: tuple[MemoryScope, ...],
    *,
    project_id: str | None = None,
) -> JsonObject:
    action = str(arguments["action"])
    scopes = (scope,) if scope is not None else available
    if action == "list":
        rendered, count = service.render_scopes_with_count(workspace, scopes)
        context.add_display_count(count, "results")
        return tool_success({"content": rendered})
    try:
        data = _mutate(
            service, context, action, scope, arguments, workspace, scopes, project_id=project_id
        )
    except _MemoryRefusalError as refusal:
        return tool_failure(refusal.code, str(refusal))
    except MemoryBudgetError as error:
        return tool_failure("memory_full", _full_message(service, workspace, error))
    except MemoryMatchError as error:
        code = "memory_ambiguous" if error.matches else "memory_no_match"
        return tool_failure(code, _match_message(service, workspace, error, action))
    return tool_success(data)


def _mutation_failure(
    tracker: _MemoryThrashTracker, run_id: str, code: str, message: str
) -> JsonObject:
    failures = tracker.record_failure(run_id)
    if failures > _MAX_MEMORY_FAILURES_PER_RUN:
        return tool_failure(
            "memory_error",
            (message + "\n" if code == "memory_error" else "")
            + f"Memory update failed {failures} times this Run. Stop retrying Memory changes "
            "for this Run and continue the task.",
            retryable=False,
            attempts_made=failures,
        )
    if failures > 1:
        message += (
            f"\n{failures} consecutive Memory updates failed. "
            "Skip the change if the intended entry cannot be identified."
        )
    return tool_failure(code, message)


def _mutate(
    service: MemoryService,
    context: ToolContext,
    action: str,
    scope: MemoryScope | None,
    arguments: JsonObject,
    workspace: Path,
    scopes: tuple[MemoryScope, ...],
    *,
    project_id: str | None = None,
) -> JsonObject:
    """Apply one mutation and show the user the entries it changed."""
    writer = MemoryWriter(
        agent_id=context.agent_id,
        actor="tool",
        session_id=context.session_id,
        run_id=context.run_id,
        run_kind=None if context.run_kind is None else context.run_kind.value,
        project_id=project_id,
    )
    content = arguments.get("content")
    old_text = arguments.get("old_text")
    entry_id = arguments.get("entry_id")
    if action == "add":
        assert scope is not None
        return _add(service, context, scope, content, old_text, entry_id, writer, workspace)
    if action == "remove" and isinstance(content, str):
        if old_text is not None and old_text.strip() == content.strip():
            content = None
        elif old_text is None and entry_id is None:
            old_text, content = content, None
        else:
            hint = " To replace an entry, supply its old_text and the replacement content."
            if old_text and entry_id is None:
                example = _call("replace", scope, old_text, content, project_id=project_id)
                hint = f" To replace the entry instead, call memory with {example}."
            raise _MemoryRefusalError(
                "invalid_arguments",
                "Nothing was changed. remove takes no replacement content. "
                "Omit content to delete the intended entry." + hint,
            )
    if entry_id is not None:
        old_text = _checked_entry_id(
            service,
            workspace,
            action,
            scope,
            scopes,
            entry_id,
            old_text,
            content,
            project_id=project_id,
        )
    if (
        not isinstance(old_text, str)
        or not old_text.strip()
        or (old_text.strip() == "-" and old_text.lstrip() != "-")
    ):
        raise _MemoryRefusalError(
            "invalid_arguments",
            f"Nothing was changed. {action} needs old_text from the intended entry. "
            + _current_entries(service, workspace, scopes, action),
        )
    replacement = None
    if action == "replace":
        if not isinstance(content, str) or not content.strip():
            example = _call("remove", scope, old_text, project_id=project_id)
            raise _MemoryRefusalError(
                "invalid_arguments",
                "Nothing was changed. replace needs content, the complete replacement entry. "
                f"If you intend to delete it, call memory with {example}.",
            )
        replacement = content
    target = (
        scopes[0] if len(scopes) == 1 else _scope_for(service, workspace, scopes, old_text, action)
    )
    if replacement is not None:
        change = service.replace_matching(workspace, target, old_text, replacement, writer=writer)
        if change.current == change.previous:
            context.add_display_notice(
                "info", "The entry already reads this way; nothing changed.", subject=_NAMES[target]
            )
            return {
                "content": f"The {_NAMES[target]} entry already reads that way; nothing changed."
                + _line_note(context, content, change.previous)
            }
        verb = "Merged into an existing entry in" if change.merged else "Replaced in"
        shown = {"op": "replaced", "previous": change.previous, "text": change.current}
    else:
        change = service.remove_matching(workspace, target, old_text, writer=writer)
        verb = "Removed from"
        shown = {"op": "removed", "text": change.previous}
    context.add_display_memory_changes(target, [shown], revision=change.revision)
    assert change.usage is not None
    used, budget = change.usage
    return {
        "content": (
            f"{verb} {_NAMES[target]} ({used}/{budget} chars used). Previous text: "
            + _result_entry(context, change.previous)
            + _line_note(context, content, change.current)
        )
    }


def _result_entry(context: ToolContext, text: str) -> str:
    return _quote(text if context.programmatic else _preview(text))


def _line_note(context: ToolContext, sent: str | None, stored: str | None) -> str:
    if sent is not None and stored is not None and len(sent.splitlines(keepends=True)) > 1:
        return f" Stored on one line: {_result_entry(context, stored)}."
    return ""


def _add(
    service: MemoryService,
    context: ToolContext,
    scope: MemoryScope,
    content: Any,
    old_text: Any,
    entry_id: Any,
    writer: MemoryWriter,
    workspace: Path,
) -> JsonObject:
    if old_text is not None or entry_id is not None:
        located = (
            f"the entry containing {_quote(_preview(str(old_text)))}"
            if old_text
            else f"entry_id {entry_id!r}"
        )
        raise _MemoryRefusalError(
            "invalid_arguments",
            f"Nothing was changed. add saves a new entry and does not address {located}. "
            "To add an entry, omit old_text and entry_id. To change an entry, use action replace "
            "with old_text set to a unique part of its text.",
        )
    if not isinstance(content, str) or not content.strip():
        raise _MemoryRefusalError(
            "invalid_arguments", "Nothing was changed. Supply content, the fact to add."
        )
    entry = service.add_entry(workspace, scope, content, writer=writer)
    if entry.unchanged:
        context.add_display_notice(
            "info", "This entry already exists; nothing changed.", subject=_NAMES[scope]
        )
        return {
            "content": f"{_NAMES[scope]} already has this entry; nothing changed."
            + _line_note(context, content, entry.content)
        }
    context.add_display_memory_changes(
        scope, [{"op": "added", "text": entry.content}], revision=entry.revision
    )
    assert entry.usage is not None
    used, budget = entry.usage
    return {
        "content": f"Added to {_NAMES[scope]} ({used}/{budget} chars used)."
        + _line_note(context, content, entry.content)
    }


def _checked_entry_id(
    service: MemoryService,
    workspace: Path,
    action: str,
    scope: MemoryScope | None,
    scopes: tuple[MemoryScope, ...],
    entry_id: Any,
    old_text: Any,
    content: Any,
    *,
    project_id: str | None = None,
) -> str:
    """Refuse a positional id unless old_text already names the same entry."""
    prefix = "Nothing was changed. Entry positions change. "
    if scope is None:
        raise _MemoryRefusalError(
            "invalid_arguments",
            prefix
            + f"Replace entry_id {entry_id!r} with old_text from the intended scope. "
            + _current_entries(service, workspace, scopes, action),
        )
    entries = [entry.content for entry in service.list_entries(workspace, scope)]
    if type(entry_id) is not int or not 1 <= entry_id <= len(entries):
        raise _MemoryRefusalError(
            "invalid_arguments",
            prefix
            + f"{_NAMES[scope]} has {len(entries)} entries. "
            + f"Replace entry_id {entry_id!r} with old_text. "
            + _current_entries(service, workspace, scopes, action),
        )
    text = entries[entry_id - 1]
    prefix += f"Entry {entry_id} of {_NAMES[scope]} currently reads {_quote(text)}. "
    if entries.count(text) > 1:
        raise _MemoryRefusalError(
            "invalid_arguments",
            prefix + "Multiple entries have this exact text. "
            "Ask the user to edit the intended copy in Memory.",
        )
    if isinstance(old_text, str) and old_text.strip():
        matches = service.find_matches(workspace, scope, old_text)
        if matches == [text]:
            return old_text
        matched = ", ".join(_quote(entry) for entry in matches) if matches else "no entry"
        raise _MemoryRefusalError(
            "invalid_arguments",
            prefix + f"old_text {_quote(old_text)} matched {matched}. "
            "Omit entry_id and copy old_text from the entry you intend to change.",
        )
    if action == "replace" and (not isinstance(content, str) or not content.strip()):
        hint = (
            "Omit entry_id, copy old_text from the intended entry, "
            "and supply the complete replacement content."
        )
    else:
        # A leading "- " in the stored text belongs to the entry, not the list.
        example = _call(action, scope, f"- {_quote(text)}", content, project_id=project_id)
        hint = f"If that is the entry you mean, call memory with {example}."
    raise _MemoryRefusalError("invalid_arguments", prefix + hint)


def _scope_for(
    service: MemoryService,
    workspace: Path,
    scopes: tuple[MemoryScope, ...],
    old_text: str,
    action: str,
) -> MemoryScope:
    """Find the one scope whose entries old_text identifies, or refuse to guess."""
    found = {scope: service.find_matches(workspace, scope, old_text) for scope in scopes}
    hits = [scope for scope, matches in found.items() if matches]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        searched = " or ".join(_NAMES[scope] for scope in scopes)
        raise _MemoryRefusalError(
            "memory_no_match",
            f"Nothing was changed. No entry in {searched} matches old_text "
            f"{_quote(_preview(old_text))}. "
            + _current_entries(service, workspace, scopes, action),
        )
    listing = "\n".join(
        f"{_NAMES[scope]}:\n" + "\n".join(f"- {_quote(entry)}" for entry in found[scope])
        for scope in hits
    )
    raise _MemoryRefusalError(
        "memory_ambiguous",
        f"Nothing was changed. old_text {_quote(_preview(old_text))} matches multiple scopes. "
        f"Set scope to the one you mean:\n{listing}",
    )


def _current_entries(
    service: MemoryService, workspace: Path, scopes: tuple[MemoryScope, ...], action: str
) -> str:
    rendered, count = service.render_scopes_with_count(workspace, scopes)
    if count:
        return f"Copy old_text from a current entry:\n\n{rendered}"
    if action == "replace":
        return "There are no entries here. Use add with scope and content to save a new entry."
    return "There are no entries here to remove."


def _match_message(
    service: MemoryService, workspace: Path, error: MemoryMatchError, action: str
) -> str:
    locator = _quote(_preview(error.old_text))
    if error.matches:
        listing = "\n".join(f"- {_quote(entry)}" for entry in error.matches)
        return (
            f"Nothing was changed. old_text {locator} matches {len(error.matches)} entries in "
            f"{_NAMES[error.scope]}. Use a part that appears in only one of them:\n{listing}"
        )
    return (
        f"Nothing was changed. No entry in {_NAMES[error.scope]} matches old_text {locator}. "
        + _current_entries(service, workspace, (error.scope,), action)
    )


def _full_message(service: MemoryService, workspace: Path, error: MemoryBudgetError) -> str:
    return (
        f"Nothing was changed. {_NAMES[error.scope]} would hold {error.total}/{error.budget} "
        f"characters. Free at least {error.total - error.budget} characters by shortening entries "
        "with replace or deleting them with remove, then retry. Calls in one message run in order. "
        "Current entries:\n\n"
        f"{service.render_scopes(workspace, [error.scope])}"
    )


def _quote(value: str) -> str:
    from core.chat.wire_shaping import quote_external_value

    return quote_external_value(value)


def _call(
    action: str,
    scope: str | None,
    old_text: str,
    content: str | None = None,
    *,
    project_id: str | None = None,
) -> str:
    call: JsonObject = {"action": action}
    if scope is not None:
        call["scope"] = scope
    if project_id is not None:
        call["project_id"] = project_id
    call["old_text"] = old_text
    if content is not None:
        call["content"] = content
    return json.dumps(call, ensure_ascii=False)


def _preview(text: str) -> str:
    compact = " ".join(text.split())
    if len(compact) <= _PREVIEW_CHARS:
        return compact
    return f"{compact[: _PREVIEW_CHARS - 3]}..."


def _synonym(value: Any, table: dict[str, tuple[str, ...]]) -> Any:
    if not isinstance(value, str):
        return value
    key = spelling(value)
    for canonical, spellings in table.items():
        if key in spellings:
            return canonical
    return value


def _normalize_memory_arguments(
    contract: ToolContract, arguments: Any, context: ToolContext | None = None
) -> Any:
    args = normalize_call_arguments(
        contract,
        arguments,
        enum_fields=("action", "scope"),
        field_aliases=_MEMORY_FIELD_ALIASES,
        field_normalizers={
            "action": lambda value: _synonym(value, _ACTION_SYNONYMS),
            "scope": lambda value: _synonym(value, _SCOPE_SYNONYMS),
            "project_id": lambda value: value.strip() if isinstance(value, str) else value,
        },
    )
    if isinstance(args, dict):
        for name in ("scope", "content", "old_text", "entry_id", "project_id"):
            if name in args and args[name] in (None, ""):
                del args[name]
        action = args.get("action")
        scope = args.get("scope")
        if action == "list" and isinstance(scope, str) and spelling(scope) == "all":
            if context and context.project_memory_enabled and not _personal_scopes(context):
                args["scope"] = "project"
            elif "project_id" in args or (
                context is not None and context.project_memory_enabled and _active_projects(context)
            ):
                raise ToolContractError(
                    "Omit scope to list personal Memory. Use scope project to list Project Memory."
                )
            else:
                args.pop("scope")
        if isinstance(scope, str) and (
            not scope.strip()
            or (spelling(scope) and is_placeholder(scope))
            or (action == "list" and spelling(scope) == "both" and "project_id" not in args)
        ):
            del args["scope"]
        if action == "add":
            if isinstance(args.get("old_text"), str) and not args["old_text"].strip():
                del args["old_text"]
            if "entry_id" in args and is_placeholder(args["entry_id"]):
                del args["entry_id"]
    return args


def register_memory_tool(
    registry: ToolRegistry, memory_service: MemoryService, projects: ProjectStore | None = None
) -> None:
    """Register the memory tool with a vBot tool registry."""
    runtime_contract = compile_tool_contract(
        name="memory",
        input_schema={
            **MEMORY_TOOL_PARAMETERS,
            "properties": {
                **MEMORY_TOOL_PARAMETERS["properties"],
                # Repair numbers under older spellings, then let the handler explain
                # text addressing for every position, malformed values included.
                "entry_id": {"type": "integer"},
            },
        },
        require_closed_input=False,
    )
    registry.register(
        MEMORY_TOOL_NAME,
        MEMORY_TOOL_DESCRIPTION,
        MEMORY_TOOL_PARAMETERS,
        make_memory_handler(memory_service, projects),
        summary="Save lasting facts for future Sessions.",
        definition_profile_resolver=_memory_profile,
        activation="memory_mode",
        open_input_schema=True,
        unadvertised_parameters=_MEMORY_UNADVERTISED_PARAMETERS,
        argument_normalizer=lambda arguments: _normalize_memory_arguments(
            runtime_contract, arguments
        ),
        contextual_argument_normalizer=lambda context, arguments: _normalize_memory_arguments(
            runtime_contract, arguments, context
        ),
        announce_changes=("description", "parameters.scope", "parameters.project_id"),
        # Same-turn Memory calls apply in the order written, so "free space, then add"
        # works within one message and text addressing never races a sibling change.
        parallel_safe=False,
        result_schema={"type": "object", "required": ["content"]},
        display=_builtin_display(
            ToolDisplay(
                parts_builder=_memory_display_parts,
                hidden_argument_keys=("content", "old_text"),
                details=True,
            ),
            "arguments_only",
        ),
        family="vbot",
    )


def _memory_display_parts(arguments: JsonObject) -> tuple[ToolDisplayPart, ...]:
    action = arguments.get("action")
    if not isinstance(action, str) or action not in MEMORY_ACTIONS:
        return ()
    parts = [ToolDisplayPart(action, truncate="never", tooltip="none")]
    scope = arguments.get("scope")
    if isinstance(scope, str) and scope:
        parts.append(ToolDisplayPart(scope))
    return tuple(parts)


__all__ = [
    "MEMORY_TOOL_DESCRIPTION",
    "MEMORY_TOOL_NAME",
    "MEMORY_TOOL_PARAMETERS",
    "make_memory_handler",
    "memory_handler",
    "register_memory_tool",
]

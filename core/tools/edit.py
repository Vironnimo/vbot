"""edit and write: the replacement dialect of the file edit Tools.

``apply_patch`` (V4A patches) is the file edit capability the user configures.
``edit`` (exact old/new text replacement, several edits per call) and ``write``
(create a file or replace all of its content) follow it: they are active exactly
when ``apply_patch`` is, and a denial of ``apply_patch`` removes them.

Chat offers one dialect per prompt epoch. ``edit_dialect`` picks it from the
primary route's Model family: GPT families were trained on V4A and get
``apply_patch``; every other Model gets ``edit`` and ``write``. A call to a
sibling the route did not offer still runs under that Tool's own contract, so
Chat's dispatch allowlist carries ``edit_tool_siblings`` of an offered edit Tool.

All three run on the same change pipeline (``_file_changes.py``) and engine
(``_edit_engine.py``). A canonical ``edit`` call applies its edits in order, each to the
text the edits before it left, and writes the file once: an edit that fails is
skipped and reported by its number, and the others are written. A problem of
the whole call, such as a missing file, writes nothing. The explicit per-item
path dialect runs each item in order under all of the call's file locks.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any, Literal

from core.tools._edit_arguments import (
    _PAGE_ID,
    _REFUSED,
    _edit_for_target,
    _page_id_refusal,
    _refusing,
    normalize_edit_arguments,
    normalize_write_arguments,
)
from core.tools._edit_arguments import EDIT_TOOL_NAME as EDIT_TOOL_NAME
from core.tools._edit_arguments import EDIT_TOOL_PARAMETERS as EDIT_TOOL_PARAMETERS
from core.tools._edit_arguments import WRITE_TOOL_NAME as WRITE_TOOL_NAME
from core.tools._edit_arguments import WRITE_TOOL_PARAMETERS as WRITE_TOOL_PARAMETERS
from core.tools._file_changes import cancelled_paths, change_batch, file_reports, run_operations
from core.tools._patch_entries import _resolve
from core.tools._patch_report import EQUAL_TEXT, _StepResult, failure_text, patch_result
from core.tools._patch_requests import APPLY_PATCH_TOOL_NAME
from core.tools._patch_syntax import _EditRef, _Operation, _PatchError
from core.tools._permission_preflight import authorize_paths
from core.tools._replacement_requests import content_operation, replacement_operation
from core.tools._ssh_files import FileTarget, SshFiles, file_access
from core.tools._tool_display import _builtin_display
from core.tools.availability import TOOL_ACTIVATION_FOLLOWS
from core.tools.file_state import FileReadState
from core.tools.model_names import model_tool_name
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolDisplayPart,
    ToolHandler,
    ToolRegistry,
    offload_tool_handler,
    tool_failure,
)

# The file edit Tools of both dialects; ``apply_patch`` is the configurable one.
EDIT_TOOL_NAMES = (APPLY_PATCH_TOOL_NAME, EDIT_TOOL_NAME, WRITE_TOOL_NAME)
_REPLACE_TOOLS = frozenset({EDIT_TOOL_NAME, WRITE_TOOL_NAME})

EditDialect = Literal["patch", "replace"]

EDIT_TOOL_DESCRIPTION = (
    "Replace text in a file. Send changes to different files in the same response "
    "when none needs another call's result."
)

WRITE_TOOL_DESCRIPTION = (
    "Create a file or replace all of its content. To replace an existing file, read it first."
)


# Shared failures in the words of each Tool; see ``_patch_syntax._MESSAGES``.
_EDIT_TEMPLATES = {
    "file_exists": (
        "{where}: old_string is empty, which creates a file, but the file already has "
        "content. Put the current text to replace in old_string, or call write to replace "
        "the whole file."
    ),
    "binary_file": (
        "{path} is a binary file, so edit cannot change its text. "
        "Use a binary-capable editor to change this file."
    ),
    "file_changed": (
        "{path} changed on disk while this edit ran. Read it, then send the edits it still needs."
    ),
}
# Said by an edit not found after an earlier edit of the call failed (see ``apply_hunks``).
_PRECISE_AFTER_FAILURE = (
    "After an earlier edit of this call failed, old_string must match the file exactly "
    "(up to whitespace)."
)
_WRITE_TEMPLATES = {
    "file_changed": (
        "{path} changed on disk while this write ran. Read it before writing it again."
    ),
    "partial_change": f"call {model_tool_name(EDIT_TOOL_NAME)} to change only part of it",
}
# A call that names a Swarm Wiki page as page_id and no path; the handler refuses it.


def edit_dialect(family: str) -> EditDialect:
    """Return the edit dialect a Model family is offered.

    GPT families (``gpt...`` except ``gpt-oss``, and the ``o`` reasoning
    families) get ``patch``: ``apply_patch``. Every other family, and an
    unknown one, gets ``replace``: ``edit`` and ``write``.
    """
    family = family.strip().casefold()
    if family.startswith("gpt") and not family.startswith("gpt-oss"):
        return "patch"
    if family == "o" or family.startswith("o-"):
        return "patch"
    return "replace"


def known_edit_dialect(names: Collection[str]) -> EditDialect | None:
    """Return the dialect of the edit Tools among ``names``, ``None`` when there are none.

    A prompt epoch keeps the dialect its Model was first shown, also after a
    Model change.
    """
    if APPLY_PATCH_TOOL_NAME in names:
        return "patch"
    if any(name in _REPLACE_TOOLS for name in names):
        return "replace"
    return None


def offer_edit_dialect(definitions: list[JsonObject], dialect: EditDialect) -> list[JsonObject]:
    """Keep the edit Tool definitions of ``dialect`` and drop those of the other one.

    ``replace`` needs ``edit``; without it, as under a policy that denies ``edit``,
    ``apply_patch`` stays. Definitions without ``apply_patch`` stay as they are.
    """
    names = {definition.get("name") for definition in definitions}
    if dialect == "replace" and EDIT_TOOL_NAME not in names:
        dialect = "patch"
    if dialect == "patch" and APPLY_PATCH_TOOL_NAME not in names:
        return definitions
    dropped = _REPLACE_TOOLS if dialect == "patch" else {APPLY_PATCH_TOOL_NAME}
    return [definition for definition in definitions if definition.get("name") not in dropped]


def edit_tool_siblings(names: Collection[str]) -> tuple[str, ...]:
    """Return the edit Tools missing from ``names`` when ``names`` holds one of them."""
    if not any(name in EDIT_TOOL_NAMES for name in names):
        return ()
    return tuple(name for name in EDIT_TOOL_NAMES if name not in names)


def offered_edit_tool(context: ToolContext) -> str | None:
    """Return the Tool the Agent sees for changing part of a file, if any.

    Without a Model request (every callable Tool counts as shown) that is
    ``apply_patch``, the one the user configures.
    """
    for name in (APPLY_PATCH_TOOL_NAME, EDIT_TOOL_NAME):
        if context.offers(name):
            return name
    return None


# --- Execution --------------------------------------------------------------------------


def _edit_operations(
    context: ToolContext,
    path: str,
    edits: Sequence[JsonObject],
    *,
    ssh: SshFiles | None = None,
    combine: bool = True,
) -> tuple[list[_Operation], list[_StepResult]]:
    """Return creations and replacements, combining one-file calls into a single write.

    A refused edit gets its own result. Replacements after it match precisely only,
    as after any failed edit (see ``apply_hunks``).
    """
    total = len(edits)
    operations: list[_Operation] = []
    refusals: list[_StepResult] = []
    refused: set[FileTarget | str] = set()
    identities: dict[str, FileTarget | str] = {}
    for number, edit in enumerate(edits, 1):
        target = edit.get("path", path)
        if target not in identities:
            try:
                identities[target] = _resolve(context, target, access="write", ssh=ssh)
            except _PatchError:
                # The pipeline reports an invalid path; it cannot alias a valid one.
                identities[target] = target
        identity = identities[target]
        ref = _EditRef(number, total)
        if _REFUSED in edit:
            refused.add(identity)
            shown = edit.get("path", "")
            refusals.append(
                _StepResult(
                    "update",
                    shown,
                    shown,
                    (ref,),
                    error={"code": "invalid_arguments", "message": edit[_REFUSED]},
                )
            )
            continue
        operation = replacement_operation(target, edit, ref=ref, precise_only=identity in refused)
        if combine and operations and operations[-1].action == operation.action == "update":
            operations[-1].hunks.extend(operation.hunks)
        else:
            operations.append(operation)
    return operations, refusals


def _edit_numbers(numbers: Sequence[int]) -> str:
    """Name edits by number: ``edit 3``, ``edits 1 and 3``, ``edits 1-4 and 6``."""
    runs: list[list[int]] = []
    for number in sorted(numbers):
        if runs and number == runs[-1][-1] + 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    parts: list[str] = []
    for run in runs:
        parts.extend([f"{run[0]}-{run[-1]}"] if len(run) > 2 else map(str, run))
    if len(numbers) == 1:
        return f"edit {parts[0]}"
    return "edits " + (", ".join(parts[:-1]) + f" and {parts[-1]}" if len(parts) > 1 else parts[0])


def _failed_edit(entry: _StepResult, idle: Collection[int], *, written: bool) -> None:
    """Prepare a failed edit's report: it saw the text the earlier applied edits left.

    ``idle`` holds the edits that left the text as it was: the failed ones and
    those whose new text equals the text they matched. ``written`` says the
    call's other edits were written, so an earlier edit that replaced this
    one's old text stays applied.
    """
    error = entry.error
    edit = entry.single_edit
    if error.get("content_from_earlier_edit"):
        where = f"{error['path_label']}, {edit.label}"
        error["message"] = (
            f"{where}: old_string is empty, which creates a file, but an earlier edit "
            "in this call already supplies its content. For later changes, use a "
            "nonempty old_string containing the current text to replace."
        )
    earlier = [n for n in range(1, edit.number) if n not in idle]
    if earlier:
        error["after"] = _edit_numbers(earlier)
        if error.get("replaced_by"):
            error["replaced_kept"] = written


def _edit_failure(
    context: ToolContext,
    failed: Sequence[_StepResult],
    total: int,
    in_place: Mapping[int, str] | None = None,
    *,
    whole: JsonObject | None = None,
    statuses: Sequence[str] = (),
) -> JsonObject:
    """Say that no edit was applied, why each failed edit failed, and which to correct.

    ``in_place`` says, by edit number, which other edits changed nothing:
    they need no other call.
    """
    in_place = in_place or {}
    numbers = [entry.single_edit.number for entry in failed]
    idle = {*numbers, *in_place}
    errors = [whole] if whole is not None else []
    for entry in failed:
        _failed_edit(entry, idle, written=False)
        errors.append(entry.error)
    failures = []
    for error in errors:
        context.add_display_notice("error", str(error["message"]))
        failures.append(failure_text(error))
    if total == 1:
        lines = ["No file was changed.", *statuses, *failures]
    else:
        none, every = (
            ("Neither edit was", "both edits")
            if total == 2
            else (f"None of the {total} edits were", f"all {total} edits")
        )
        lines = [f"{none} applied; no file was changed.", *statuses, *failures, *in_place.values()]
        if len(numbers) == total:
            lines.append(f"Send {every} again, each corrected or left out.")
        elif numbers and len(numbers) + len(in_place) == total:
            missed = _edit_numbers(numbers)
            each = "each " if len(numbers) > 1 else ""
            lines.append(f"Send only {missed} again, {each}corrected or left out.")
        elif numbers:
            lines.append(f"Send {every} again with {_edit_numbers(numbers)} corrected or left out.")
    first = errors[0]
    return tool_failure(
        str(first["code"]),
        "\n".join(lines),
        retryable=first.get("retryable"),
        attempts_made=first.get("attempts_made"),
    )


def _partial_lead(failed: Sequence[int], applied: Sequence[int], *, confirmed: bool = True) -> str:
    """Name the written edits and the failed ones, requesting retries only after confirmation.

    Edits that matched but changed nothing have their own notes.
    """
    done = _edit_numbers(applied).capitalize()
    verb = "was" if len(applied) == 1 else "were"
    if not confirmed:
        lead = f"{done} {verb} written but not confirmed."
        if failed:
            missed = _edit_numbers(failed).capitalize()
            lead += f" {missed} {'was' if len(failed) == 1 else 'were'} not applied."
        return lead
    missed = _edit_numbers(failed)
    return (
        f"{done} {verb} applied; "
        f"{missed} {'was' if len(failed) == 1 else 'were'} not. Send only {missed} again, "
        f"{'each ' if len(failed) > 1 else ''}corrected or left out."
    )


def _execute_edit(
    context: ToolContext, arguments: JsonObject, state: FileReadState, ssh: SshFiles | None = None
) -> JsonObject:
    edits = arguments["edits"]
    if any("path" in edit for edit in edits):
        return _execute_multi_edit(context, arguments, state, ssh)
    total = len(edits)
    # Edits that leave the file as it was, such as a change and its reversal.
    result = "these edits would leave it" if total > 1 else "this edit would leave it"
    already = {"already_applied": f"{{where}} already reads as {result}."}
    batch = change_batch(context, {**_EDIT_TEMPLATES, **already}, ssh=ssh)
    operations, refusals = _edit_operations(context, arguments["path"], edits, ssh=ssh)
    interrupted = run_operations(context, state, batch, operations, one_write=True)
    if interrupted is not None:
        return interrupted
    [outcome] = batch.results
    applied = outcome.written_edits
    files = file_reports(context, batch, edits=len(applied))
    if outcome.status == "failed" and not outcome.failures:
        # A problem of the whole call, such as a missing file.
        return _edit_failure(context, refusals, total, whole=outcome.error)
    failures = [
        _StepResult("update", outcome.path, outcome.where, (ref,), error=error)
        for ref, error in outcome.failures.items()
    ]
    failures.extend(refusals)
    failures.sort(key=lambda entry: entry.single_edit.number)
    in_place: dict[int, str] = {}
    no_ops: list[_StepResult] = []
    for ref, reason in outcome.unchanged.items():
        where = f"{outcome.where}, {ref.label}" if ref.label else outcome.where
        note = f"{where}: {reason or EQUAL_TEXT}"
        in_place[ref.number] = note
        if outcome.status in {"applied", "partial"}:
            no_ops.append(
                _StepResult("update", outcome.path, where, (ref,), status="unchanged", note=note)
            )
    if outcome.status == "already_applied" and len(in_place) == total:
        # Nothing to write: say why for each edit, naming where new text already stood.
        outcome.note = " ".join(in_place.values())
    for entry in failures[1:]:
        # Matched precisely only, so that no other text stands in for a failed edit's.
        if entry.error["code"] == "text_not_found":
            entry.error["message"] += " " + _PRECISE_AFTER_FAILURE
    if not failures and outcome.status != "partial":
        return patch_result(context, files, [outcome, *no_ops], cancelled_paths(batch))
    if outcome.status not in {"applied", "partial"}:
        # The edits that did not fail left the file as it was.
        return _edit_failure(context, failures, total, in_place)
    failed = [entry.single_edit.number for entry in failures]
    idle = {*failed, *in_place}
    for entry in failures:
        _failed_edit(entry, idle, written=True)
    lead = _partial_lead(failed, applied, confirmed=outcome.status == "applied")
    return patch_result(
        context, files, [outcome, *no_ops, *failures], cancelled_paths(batch), lead=lead
    )


def _execute_multi_edit(
    context: ToolContext, arguments: JsonObject, state: FileReadState, ssh: SshFiles | None = None
) -> JsonObject:
    """Apply explicit per-item targets in input order under the shared path locks."""
    edits = arguments["edits"]
    total = len(edits)
    batch = change_batch(
        context,
        {
            **_EDIT_TEMPLATES,
            "already_applied": "{where} already reads as this edit would leave it.",
        },
        ssh=ssh,
    )
    operations, refusals = _edit_operations(
        context, arguments["path"], edits, ssh=ssh, combine=False
    )
    interrupted = run_operations(context, state, batch, operations)
    if interrupted is not None:
        return interrupted
    for entry, operation in zip(batch.results, operations, strict=True):
        entry.where = f"{entry.path}, {entry.single_edit.label}"
        if entry.error.get("code") == "text_not_found" and any(
            hunk.precise_only for hunk in operation.hunks
        ):
            entry.error["message"] += " " + _PRECISE_AFTER_FAILURE

    entries = sorted([*batch.results, *refusals], key=lambda entry: entry.single_edit.number)
    statuses: list[str] = []
    failed: list[_StepResult] = []
    unchanged: dict[int, str] = {}
    applied: list[int] = []
    for entry in entries:
        ref = entry.single_edit
        if entry.failed:
            if not entry.error.get("label"):
                entry.error["message"] = f"{ref.label.capitalize()}: {entry.error['message']}"
            failed.append(entry)
            effect = "written but not confirmed" if entry.status == "partial" else "not applied"
        elif entry.status in {"unchanged", "already_applied"}:
            unchanged[ref.number] = f"{entry.where}: {EQUAL_TEXT}"
            effect = "nothing to change"
        else:
            applied.append(ref.number)
            effect = "applied"
        target = f" ({entry.path})" if entry.path else ""
        statuses.append(f"{ref.label.capitalize()}{target}: {effect}.")
    files = file_reports(context, batch, edits=len(applied))
    lead = None
    if failed and not any(entry.status == "partial" for entry in failed):
        if applied:
            lead = _partial_lead([entry.single_edit.number for entry in failed], applied)
        elif not files:
            return _edit_failure(context, failed, total, unchanged, statuses=statuses)
    return patch_result(
        context, files, entries, cancelled_paths(batch), lead=lead, statuses=statuses
    )


def _execute_write(
    context: ToolContext, arguments: JsonObject, state: FileReadState, ssh: SshFiles | None = None
) -> JsonObject:
    batch = change_batch(context, _WRITE_TEMPLATES, ssh=ssh)
    operation = content_operation(arguments["path"], arguments["content"])
    interrupted = run_operations(context, state, batch, [operation])
    if interrupted is not None:
        return interrupted
    return patch_result(
        context, file_reports(context, batch), batch.results, cancelled_paths(batch)
    )


def make_edit_handler(file_state: FileReadState) -> ToolHandler:
    def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        if _PAGE_ID in arguments:
            return _page_id_refusal(context, EDIT_TOOL_NAME, arguments[_PAGE_ID])
        with file_access(context) as ssh:
            return _execute_edit(context, arguments, file_state, ssh)

    return handler


def make_write_handler(file_state: FileReadState) -> ToolHandler:
    def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        if _PAGE_ID in arguments:
            return _page_id_refusal(context, WRITE_TOOL_NAME, arguments[_PAGE_ID])
        with file_access(context) as ssh:
            return _execute_write(context, arguments, file_state, ssh)

    return handler


def _path_parts(normalizer: Any, arguments: JsonObject) -> tuple[ToolDisplayPart, ...]:
    try:
        normalized = normalizer(arguments)
    except ValueError:
        normalized = arguments
    path = normalized.get("path") if isinstance(normalized, dict) else None
    if not isinstance(path, str) or not path:
        return ()
    return (
        ToolDisplayPart(value=path, kind="path", truncate="start", tooltip="always", copyable=True),
    )


def _edit_display_parts(arguments: JsonObject) -> tuple[ToolDisplayPart, ...]:
    try:
        normalized = normalize_edit_arguments(arguments)
    except ValueError:
        normalized = None
    if isinstance(normalized, dict) and any("path" in edit for edit in normalized.get("edits", [])):
        paths = dict.fromkeys(
            edit["path"] for edit in normalized["edits"] if isinstance(edit.get("path"), str)
        )
        return tuple(
            ToolDisplayPart(
                value=path, kind="path", truncate="start", tooltip="always", copyable=True
            )
            for path in paths
        )
    return _path_parts(normalize_edit_arguments, arguments)


def _write_display_parts(arguments: JsonObject) -> tuple[ToolDisplayPart, ...]:
    return _path_parts(normalize_write_arguments, arguments)


_EDIT_HIDDEN_ARGUMENT_KEYS = (
    "edits",
    "old_string",
    "new_string",
    "oldString",
    "newString",
    "old_str",
    "new_str",
    "oldText",
    "newText",
    "old_text",
    "new_text",
)
_WRITE_HIDDEN_ARGUMENT_KEYS = ("content", "contents", "text", "file_text")
_RESULT_SCHEMA: JsonObject = {"type": "object", "required": ["content"]}


async def _preflight_change(context: ToolContext, arguments: JsonObject) -> None:
    if context.ssh_directory is not None:
        context.permissions.require_ssh_access()
        return
    if _PAGE_ID in arguments:
        return
    path = arguments.get("path")
    edits = arguments.get("edits")
    if isinstance(edits, list):
        paths = [edit.get("path", path) for edit in edits if isinstance(edit, dict)]
    else:
        paths = [path]
    targets = [target for target in paths if isinstance(target, str) and target]
    await authorize_paths(
        context, [(target, "write", {}) for target in targets], arguments=arguments
    )


def register_edit_tools(registry: ToolRegistry, *, file_state: FileReadState) -> None:
    """Register ``edit`` and ``write``, which follow ``apply_patch``."""
    for name, description, parameters, handler, normalizer, parts, hidden, sinks in (
        (
            EDIT_TOOL_NAME,
            EDIT_TOOL_DESCRIPTION,
            EDIT_TOOL_PARAMETERS,
            make_edit_handler(file_state),
            normalize_edit_arguments,
            _edit_display_parts,
            _EDIT_HIDDEN_ARGUMENT_KEYS,
            # old_string too, so an edit around a masked line still matches.
            {"edits": "files"},
        ),
        (
            WRITE_TOOL_NAME,
            WRITE_TOOL_DESCRIPTION,
            WRITE_TOOL_PARAMETERS,
            make_write_handler(file_state),
            normalize_write_arguments,
            _write_display_parts,
            _WRITE_HIDDEN_ARGUMENT_KEYS,
            {"content": "files"},
        ),
    ):
        registry.register(
            name,
            description,
            parameters,
            offload_tool_handler(handler),
            catalog_visible=False,
            family="files",
            activation=TOOL_ACTIVATION_FOLLOWS,
            activation_source=APPLY_PATCH_TOOL_NAME,
            open_input_schema=True,
            argument_normalizer=_refusing(normalizer),
            contextual_argument_normalizer=_edit_for_target if name == EDIT_TOOL_NAME else None,
            preflight=_preflight_change,
            unadvertised_parameters={_PAGE_ID: {}},
            secret_sinks=sinks,
            result_schema=_RESULT_SCHEMA,
            display=_builtin_display(
                ToolDisplay(parts_builder=parts, hidden_argument_keys=hidden, details=True),
                "argument_paths",
            ),
        )


__all__ = [
    "EDIT_TOOL_DESCRIPTION",
    "EDIT_TOOL_NAME",
    "EDIT_TOOL_NAMES",
    "EDIT_TOOL_PARAMETERS",
    "WRITE_TOOL_DESCRIPTION",
    "WRITE_TOOL_NAME",
    "WRITE_TOOL_PARAMETERS",
    "EditDialect",
    "edit_dialect",
    "edit_tool_siblings",
    "known_edit_dialect",
    "make_edit_handler",
    "make_write_handler",
    "offer_edit_dialect",
    "offered_edit_tool",
    "register_edit_tools",
]

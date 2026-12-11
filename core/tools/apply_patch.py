"""apply_patch: the V4A patch Tool.

``_patch_requests.py`` turns a call in any accepted shape into ordered
operations, ``_file_changes.py`` plans and commits them (``_edit_engine.py``
places each text change), and ``_patch_report.py`` renders the result. This
module owns the Tool's definition, its request failures, display and
registration.
"""

from __future__ import annotations

from core.permissions import PermissionDenied
from core.tools._edit_engine import file_excerpt
from core.tools._file_changes import (
    ChangeBatch,
    cancelled_paths,
    change_batch,
    decode_text,
    file_reports,
    run_operations,
)
from core.tools._patch_entries import _resolve
from core.tools._patch_report import _excerpts, patch_result
from core.tools._patch_requests import (
    APPLY_PATCH_TOOL_NAME,
    PATCH_HIDDEN_PARAMETERS,
    normalize_patch_arguments,
    patch_operations,
)
from core.tools._patch_syntax import _HEADER, _Operation, _PatchError, quoted
from core.tools._permission_preflight import authorize_paths
from core.tools._ssh_files import SshFile, SshFiles, file_access
from core.tools._tool_display import _builtin_display
from core.tools.arguments import TEXT_LINE_BREAK, split_text_lines
from core.tools.contracts import ToolContractError
from core.tools.file_state import FileReadState
from core.tools.fuzzy_match import FuzzyReplacement, replace_fuzzy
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

APPLY_PATCH_TOOL_DESCRIPTION = "Edit, create, replace, delete or move files with a patch."
APPLY_PATCH_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "patch": {
            "type": "string",
            "description": "Patch text from *** Begin Patch to *** End Patch.",
        },
    },
    "required": ["patch"],
}

_CONTEXT_SEARCH_MAX_BYTES = 2 * 1024 * 1024
# A context-only patch shows this many file lines above and below where its lines are.
_CONTEXT_EXCERPT_LINES = 2


def _locate_context(
    context: ToolContext, batch: ChangeBatch, name: str, lines: list[str]
) -> list[str]:
    """Show where the lines of a context-only hunk are in the file, if they are there."""
    try:
        path = _resolve(context, name, access="read", ssh=batch.ssh)
        if (
            path.info().size if isinstance(path, SshFile) else path.stat().st_size
        ) > _CONTEXT_SEARCH_MAX_BYTES:
            return []
        content = decode_text(path.read_bytes(), path)
    except OSError, _PatchError, PermissionDenied:
        # A refused read shows no excerpt; the failure itself still reports.
        return []
    text = "\n".join(lines)
    found = replace_fuzzy(
        content,
        text,
        text,
        replace_all=True,
        whole_lines=True,
        typographic=True,
    )
    file_lines = split_text_lines(content)
    if not isinstance(found, FuzzyReplacement):
        # A line the file lacks is usually a new line written without its +.
        present = {line.strip() for line in file_lines}
        absent = next((line for line in lines if line.strip() not in present), None)
        if absent is None:
            return []
        shown = absent if len(absent) <= 80 else absent[:77] + "..."
        return [
            f"The patch line {quoted(shown)} is not in {batch.shown(path)}. "
            "That patch line has no + prefix, so it must already be in the file; if it is "
            "new, start it with +."
        ]
    spans = [
        (
            len(TEXT_LINE_BREAK.findall(content, 0, start)) + 1,
            len(TEXT_LINE_BREAK.findall(content, 0, max(start, end - 1))) + 1,
        )
        for start, end in found.before_spans[:3]
    ]
    around = _CONTEXT_EXCERPT_LINES
    excerpts = [
        file_excerpt(file_lines, max(1, first - around), min(len(file_lines), last + around))
        for first, last in spans
    ]
    label = batch.shown(path)
    if len(spans) == 1:
        first, last = spans[0]
        where = f"line {first}" if first == last else f"lines {first}-{last}"
        return [
            f"The unchanged lines match {label} {where}:",
            *_excerpts(excerpts, label if batch.offers("read") else None),
        ]
    shown = "" if found.replacements <= 3 else ", the first 3 of them"
    return [
        f"The unchanged lines occur {found.replacements} times in {label}{shown}:",
        *_excerpts(excerpts, label if batch.offers("read") else None),
        "Add unchanged lines until they occur only at the place you mean.",
    ]


def _request_failure(context: ToolContext, batch: ChangeBatch, error: _PatchError) -> JsonObject:
    message = [batch.error_text(error)]
    context.add_display_notice("error", message[0])
    for name, lines in error.details.get("context_only", [])[:3]:
        message.extend(_locate_context(context, batch, name, lines))
    return tool_failure(error.code, "\n".join(["No file was changed.", *message]))


def _label_hunks(operations: list[_Operation]) -> None:
    for operation in operations:
        if operation.action == "update" and len(operation.hunks) > 1:
            for number, hunk in enumerate(operation.hunks, 1):
                hunk.label = hunk.label or f"hunk {number}"


def _execute(
    context: ToolContext, arguments: JsonObject, state: FileReadState, ssh: SshFiles | None = None
) -> JsonObject:
    batch = change_batch(context, ssh=ssh)
    try:
        arguments = normalize_patch_arguments(arguments)
    except ValueError as error:
        return tool_failure("invalid_arguments", f"No file was changed.\n{error}")
    try:
        operations = (
            patch_operations(arguments, windows=ssh.directory.platform == "windows")
            if ssh
            else patch_operations(arguments)
        )
    except _PatchError as error:
        return _request_failure(context, batch, error)
    _label_hunks(operations)
    interrupted = run_operations(context, state, batch, operations)
    if interrupted is not None:
        return interrupted
    # Each hunk, Add, Delete and Move that took effect is one edit.
    edits = sum(outcome["status"] == "applied" for outcome in batch.results)
    return patch_result(
        context, file_reports(context, batch, edits=edits), batch.results, cancelled_paths(batch)
    )


def _display_parts(arguments: JsonObject) -> tuple[ToolDisplayPart, ...]:
    path = None
    try:
        normalized = normalize_patch_arguments(arguments)
        if isinstance(normalized, dict):
            path = normalized.get("path")
            if not isinstance(path, str):
                path = patch_operations(normalized)[0].path
    except ValueError, _PatchError:
        patch = (
            arguments.get("patch", arguments.get("input")) if isinstance(arguments, dict) else None
        )
        header = (
            next(filter(None, map(_HEADER.fullmatch, patch.split("\n"))), None)
            if isinstance(patch, str)
            else None
        )
        path = header[2].strip() if header else None
    if not isinstance(path, str) or not path:
        return ()
    return (
        ToolDisplayPart(value=path, kind="path", truncate="start", tooltip="always", copyable=True),
    )


def patch_targets(arguments: JsonObject) -> list[str]:
    """Return every path an apply_patch call names, for callers that vet targets first."""
    operations = patch_operations(normalize_patch_arguments(arguments))
    return [
        name
        for operation in operations
        for name in (operation.path, operation.destination)
        if name is not None
    ]


def _normalize_call(arguments: object) -> object:
    """Normalize a call before dispatch; a refused call also says no file changed."""
    try:
        return normalize_patch_arguments(arguments)
    except ValueError as error:
        raise ToolContractError(f"No file was changed.\n{error}") from error


def make_apply_patch_handler(file_state: FileReadState) -> ToolHandler:
    def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        with file_access(context) as ssh:
            return _execute(context, arguments, file_state, ssh)

    return handler


_HIDDEN_ARGUMENT_KEYS = (
    "patch",
    "input",
    "patchText",
    "diff",
    "old_string",
    "new_string",
    "oldString",
    "newString",
    "old_str",
    "new_str",
    "content",
    "file_text",
    "edits",
)


async def _preflight_patch(context: ToolContext, arguments: JsonObject) -> None:
    if context.ssh_directory is not None:
        context.permissions.require_ssh_access()
        return
    try:
        paths = patch_targets(arguments)
    except ValueError, _PatchError:
        # The handler reports malformed patches without touching any file.
        return
    await authorize_paths(context, [(path, "write", {}) for path in paths], arguments=arguments)


def register_apply_patch_tool(registry: ToolRegistry, *, file_state: FileReadState) -> None:
    registry.register(
        APPLY_PATCH_TOOL_NAME,
        APPLY_PATCH_TOOL_DESCRIPTION,
        APPLY_PATCH_TOOL_PARAMETERS,
        offload_tool_handler(make_apply_patch_handler(file_state)),
        family="files",
        open_input_schema=True,
        argument_normalizer=_normalize_call,
        preflight=_preflight_patch,
        unadvertised_parameters=PATCH_HIDDEN_PARAMETERS,
        secret_sinks={"patch": "files", "edits": "files", "content": "files"},
        result_schema={"type": "object", "required": ["content"]},
        display=_builtin_display(
            ToolDisplay(
                parts_builder=_display_parts,
                hidden_argument_keys=_HIDDEN_ARGUMENT_KEYS,
                details=True,
            ),
            "arguments_only",
        ),
    )


__all__ = [
    "APPLY_PATCH_TOOL_DESCRIPTION",
    "APPLY_PATCH_TOOL_NAME",
    "APPLY_PATCH_TOOL_PARAMETERS",
    "make_apply_patch_handler",
    "patch_targets",
    "register_apply_patch_tool",
]

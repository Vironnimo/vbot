"""The ``show_widget`` Tool: an Agent-authored interactive widget inline in the chat.

The widget's HTML is kept as this call's result payload, so it lives exactly as
long as the Tool Result in the Session's history. The server serves it by
capability in a sandboxed document and the WebUI renders it after the call's
row; values the user sends back arrive as a note before their message
(``.vorch/domain-maps/tools/show_widget.md``).
"""

from __future__ import annotations

import json
import stat
from functools import cache
from pathlib import Path
from typing import Any

from core.computers.ssh import SshError
from core.permissions import PermissionDenied
from core.tools._permission_preflight import authorize_paths
from core.tools._ssh_files import FileTarget, file_access
from core.tools._tool_context import UnusablePathError
from core.tools._tool_display import display_text
from core.tools._tool_workers import run_tool_worker_guarded
from core.tools._widget_markup import inspect_widget
from core.tools.arguments import invalid_unicode_arguments
from core.tools.call_syntax import SpellingAliases, normalize_call_arguments, spelling
from core.tools.contracts import ToolContract, ToolContractError, compile_tool_contract
from core.tools.file_state import os_error_reason
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolRegistry,
    run_tool_worker,
    tool_failure,
    tool_success,
)
from core.utils.surrogates import without_lone_surrogates

SHOW_WIDGET_TOOL_NAME = "show_widget"
# The stored payload of one widget: ``{"title": str, "widget_code": str}``.
WIDGET_PAYLOAD_TITLE = "title"
WIDGET_PAYLOAD_CODE = "widget_code"
MAX_WIDGET_CODE_BYTES = 1024 * 1024
MAX_WIDGET_TITLE_LENGTH = 120
_SOURCES = frozenset({WIDGET_PAYLOAD_CODE, "path"})
REFUSAL_PREFIX = "show_widget was not run: "
_ARGUMENT_OBJECT_HINT = "send title and either widget_code or path in one argument object."

SHOW_WIDGET_DESCRIPTION = (
    "Show design options, UI previews, charts, diagrams or interactive explanations directly "
    "in the chat. For several designs, make one call with one <vbot-compare>; the host "
    "supplies A/B/C navigation. A single design needs no <vbot-compare>. Pass either "
    "widget_code or path."
)
SHOW_WIDGET_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Short label above the visual."},
        "widget_code": {
            "type": "string",
            "description": 'HTML fragment. Use <script type="application/json" data-vega-lite> '
            'for a chart, <pre class="mermaid"> for a diagram, and <vbot-compare> with a short '
            'data-variant name on each design, such as "Timeline", for alternatives. Named '
            "controls send their values with "
            "the user's next message. Embed data or use cdnjs, jsdelivr, unpkg or esm.sh for "
            "scripts, styles, fonts and data. Google Fonts also serves styles and fonts. Images "
            "can use any HTTPS URL.",
        },
        "path": {
            "type": "string",
            "description": "Snapshot a UTF-8 HTML file.",
        },
    },
    "required": ["title"],
}

_FIELD_ALIASES = SpellingAliases(
    {
        WIDGET_PAYLOAD_CODE: ("html", "code", "content", "widget_html", "markup", "body"),
        WIDGET_PAYLOAD_TITLE: ("name", "label", "heading"),
        "path": ("file_path", "filepath", "file", "filename", "html_path", "html_file"),
    }
)


@cache
def _repair_contract() -> ToolContract:
    return compile_tool_contract(
        name=SHOW_WIDGET_TOOL_NAME, input_schema=SHOW_WIDGET_PARAMETERS, require_closed_input=False
    )


def _normalize_arguments(arguments: Any) -> Any:
    try:
        normalized = normalize_call_arguments(
            _repair_contract(),
            arguments,
            field_aliases=_FIELD_ALIASES,
            field_normalizers={
                WIDGET_PAYLOAD_TITLE: lambda value: (
                    " ".join(value.split()) if isinstance(value, str) else value
                )
            },
        )
    except ToolContractError:
        raise
    except (ValueError, RecursionError) as error:
        raise ToolContractError(
            f"{REFUSAL_PREFIX}unreadable argument JSON; {_ARGUMENT_OBJECT_HINT}"
        ) from error
    if not isinstance(normalized, dict):
        return normalized
    if any(spelling(field) in {"request", "arguments"} for field in normalized):
        raise ToolContractError(f"{REFUSAL_PREFIX}{_ARGUMENT_OBJECT_HINT}")
    if without_lone_surrogates(normalized) is not normalized:
        raise ToolContractError(invalid_unicode_arguments(SHOW_WIDGET_TOOL_NAME))
    title = normalized.get(WIDGET_PAYLOAD_TITLE)
    if isinstance(title, str):
        normalized[WIDGET_PAYLOAD_TITLE] = title[:MAX_WIDGET_TITLE_LENGTH]
        if not normalized[WIDGET_PAYLOAD_TITLE]:
            raise ToolContractError(f"{REFUSAL_PREFIX}title is empty; pass a short label.")
    has_both_sources = normalized.keys() >= _SOURCES
    for field in (WIDGET_PAYLOAD_CODE, "path"):
        # A source left empty or null beside the other one is a placeholder.
        value = normalized.get(field)
        if value is None or (has_both_sources and isinstance(value, str) and not value.strip()):
            normalized.pop(field, None)
    if not _SOURCES & normalized.keys():
        raise ToolContractError(
            f"{REFUSAL_PREFIX}pass widget_code with the HTML, or path for an HTML file."
        )
    if normalized.keys() >= _SOURCES:
        raise ToolContractError(f"{REFUSAL_PREFIX}pass widget_code or path, not both.")
    if "path" in normalized and not str(normalized["path"]).strip():
        raise ToolContractError(f"{REFUSAL_PREFIX}path is empty; pass an HTML file.")
    code = normalized.get(WIDGET_PAYLOAD_CODE)
    if isinstance(code, str):
        if not code.strip():
            raise ToolContractError(f"{REFUSAL_PREFIX}widget_code is empty; pass the HTML.")
        size = len(code.encode("utf-8"))
        if size > MAX_WIDGET_CODE_BYTES:
            raise ToolContractError(
                f"{REFUSAL_PREFIX}widget_code has {-(-size // 1024)} KiB; the limit is "
                f"{MAX_WIDGET_CODE_BYTES // 1024} KiB. Shorten the HTML, such as by building "
                "repeated elements with a script."
            )
    return normalized


async def _preflight(context: ToolContext, arguments: JsonObject) -> None:
    if "path" not in arguments:
        return
    if context.ssh_directory is not None:
        context.permissions.require_ssh_access()
        return
    await authorize_paths(context, [(arguments["path"], "read", {})], arguments=arguments)


def _read_html(context: ToolContext, name: str) -> tuple[str, Path | None]:
    path: FileTarget
    with file_access(context) as ssh:
        if ssh is None:
            path = context.resolve_path(name, access="read")
            mode = path.stat().st_mode
        else:
            path = ssh.resolve(name)
            mode = path.info().mode
        if not stat.S_ISREG(mode):
            raise ToolContractError(f"{name} is not a regular file; pass an HTML file.")
        with path.open("rb") as source:
            raw = source.read(MAX_WIDGET_CODE_BYTES + 1)
        if len(raw) > MAX_WIDGET_CODE_BYTES:
            raise ToolContractError(
                f"{name} has more than {MAX_WIDGET_CODE_BYTES // 1024} KiB. Shorten the HTML, "
                "such as by aggregating the data or building repeated elements with a script."
            )
        try:
            code = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ToolContractError(f"{name} is not UTF-8; save it as UTF-8.") from None
        if not code.strip():
            raise ToolContractError(f"{name} is empty; write the HTML into it first.")
        return code, path if isinstance(path, Path) else None


def _refusal(error: OSError | ValueError, arguments: JsonObject) -> str:
    name = arguments.get("path", "The widget file")
    if isinstance(error, UnusablePathError):
        return f'Cannot use path "{name}": {error.reason}.'
    if not isinstance(error, OSError):
        return str(error)
    if isinstance(error, FileNotFoundError):
        return f"{name} does not exist; pass the path of the HTML file you wrote."
    return (
        f"{name} could not be read: {os_error_reason(error)}. Pass the HTML as widget_code instead."
    )


def _letter(index: int) -> str:
    label = ""
    while True:
        index, digit = divmod(index, 26)
        label = chr(65 + digit) + label
        if not index:
            return label
        index -= 1


def register_show_widget_tool(registry: ToolRegistry) -> None:
    """Register ``show_widget``; it needs nothing beyond the calling Session."""

    async def handler(context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        title = arguments[WIDGET_PAYLOAD_TITLE]
        if not context.result_payloads_available:
            return tool_failure(
                "session_required",
                "Nothing was shown. Widgets show in a chat Session, and this call runs "
                "outside one.",
            )
        local_path = None
        try:
            if "path" in arguments:

                async def check() -> None:
                    await context.revalidate_permissions(force_refresh=True)

                code, local_path = await run_tool_worker_guarded(
                    check, _read_html, context, arguments["path"]
                )
            else:
                code = arguments[WIDGET_PAYLOAD_CODE]
            markup = await run_tool_worker(inspect_widget, code)
            if "path" in arguments:
                await context.revalidate_permissions(force_refresh=True)
                if local_path is not None and context.permissions.restricted:
                    refusal = context.permission_access.check_path(local_path, "read")
                    if refusal is not None:
                        raise PermissionDenied(refusal)
        except SshError:
            raise  # Report the connection failure at the SSH boundary.
        except (OSError, ValueError) as error:
            return tool_failure(
                "invalid_arguments", f"Nothing was shown. {_refusal(error, arguments)}"
            )
        widget_id = context.attach_result_payload(
            {WIDGET_PAYLOAD_TITLE: title, WIDGET_PAYLOAD_CODE: code, "runtime_version": 2}
        )
        context.show_display_widget(widget_id, title)
        content = _shown_text(title, context)
        for names in markup.comparisons:
            mapping = {_letter(i): name for i, name in enumerate(names)}
            content += "\nVariants: " + json.dumps(mapping, ensure_ascii=False)
        if markup.loose_variants and not markup.comparisons:
            content += (
                "\nNo A/B/C tabs were added: data-variant outside <vbot-compare> is plain markup."
            )
        return tool_success({"content": content})

    registry.register(
        SHOW_WIDGET_TOOL_NAME,
        SHOW_WIDGET_DESCRIPTION,
        SHOW_WIDGET_PARAMETERS,
        handler,
        summary="Show design options, UI previews, charts or diagrams directly in the chat.",
        family="media",
        open_input_schema=True,
        argument_normalizer=_normalize_arguments,
        preflight=_preflight,
        result_schema={"type": "object", "required": ["content"]},
        display=ToolDisplay(
            summary_fields=(WIDGET_PAYLOAD_TITLE,),
            hidden_argument_keys=(WIDGET_PAYLOAD_CODE,),
            detail_builder=_details,
        ),
    )


def _shown_text(title: str, context: ToolContext) -> str:
    text = (
        f'Showed the widget "{title}" in the chat. When the user changes it and sends a '
        "message, its values arrive with that message. You cannot see the widget; if it fails "
        "to render, the user sees the error, and it arrives with their next message as "
        '"widget_error".'
    )
    surface = context.reply_surface
    if surface is None or surface.kind == "webui":
        return text
    where = surface.platform_display_name if surface.kind == "channel" else "the terminal"
    return (
        f"{text} The user is using {where}, where widgets do not show; they see it when they "
        "open this Session in the vBot app."
    )


def _details(arguments: JsonObject, _result: JsonObject | None) -> list[JsonObject]:
    if WIDGET_PAYLOAD_CODE not in arguments:
        return []
    return [display_text("content", source="arguments", path=(WIDGET_PAYLOAD_CODE,))]

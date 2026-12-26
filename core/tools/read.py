"""Built-in read tool: text files, directories, and image/audio/video media."""

from __future__ import annotations

import codecs
import hashlib
import io
import json
import os
import stat
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from core.attachments import AttachmentError, AttachmentTooLargeError, sniff_media_type
from core.computers.ssh import SshError
from core.storage.layout import DataDirectoryLayout
from core.tools import _programmatic_results as bridge
from core.tools import _read_programmatic as program
from core.tools._path_suggestions import missing_file_message
from core.tools._permission_preflight import authorize_paths
from core.tools._read_arguments import (
    READ_HIDDEN_PARAMETERS,
    change_command_refusal,
    message_id_refusal,
    normalize_read_arguments,
)
from core.tools._read_directory import _list_directory, _list_ssh_directory
from core.tools._read_listing import _size_text
from core.tools._read_media import (
    _attachment_input_limit,
    _FileInputTooLargeError,
    _media_size_problem,
    _PreparedAudio,
    _read_audio,
    _read_extracted_document,
    _read_file_bytes_with_limit,
    _read_visual_media,
    _transcription_page,
)
from core.tools._read_observations import _checked, _RemoteObservation
from core.tools._read_pattern import render_matching_path
from core.tools._read_text import (
    DEFAULT_LINE_LIMIT,
    MAX_FILE_BYTES,
    render_text_file,
    render_text_path,
)
from core.tools._ssh_files import (
    MAX_EDIT_BYTES,
    FileTarget,
    SshFile,
    SshFiles,
    content_stamp,
    file_access,
)
from core.tools._swarm_references import wiki_page_call
from core.tools._tool_display import _builtin_display
from core.tools._tool_workers import run_tool_worker_guarded
from core.tools.contracts import ToolContractError
from core.tools.edit import offered_edit_tool
from core.tools.file_state import FileReadState, _call_cwd, os_error_reason
from core.tools.model_names import BASH_TOOL_NAME, READ_TOOL_NAME
from core.tools.read_extract import (
    ExtractionLimitExceededError,
    detect_extractable_document,
    ensure_document_input_size,
    extract_document_text,
    identifies_document,
)
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolDisplayPart,
    ToolHandler,
    ToolRegistry,
    run_tool_worker,
    tool_failure,
    tool_success,
)
from core.utils.file_status import stat_or_none
from core.utils.paths import display_path

# A NUL byte within this leading window marks a file as binary (the classic
# heuristic): text — even non-UTF-8 text shown with replacement chars — has none.
_BINARY_DETECTION_BYTES = 8192
_FILE_PROBE_BYTES = 64 * 1024

READ_TOOL_DESCRIPTION = (
    "Read a text file, list a directory, view an image or video, transcribe audio, "
    "or extract text from PDF, DOCX, XLSX or IPYNB files. "
    'Text file lines start with "N| " (line number, not file content).'
)
READ_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "minLength": 1,
        },
        "offset": {
            "type": "integer",
            "description": (
                "First line or directory entry, counting from 1. "
                "Negative offsets count from the end: "
                "-50 shows the last 50. Omit to start at the beginning."
            ),
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "description": (
                "Maximum lines or directory entries to show. Omit for up to 2000. "
                "Text pages are capped at 50 KB."
            ),
        },
        "encoding": {
            "type": "string",
            "description": (
                "Read as text in a specific encoding, such as utf-16 or cp1252. "
                "Omit unless automatic decoding misreads the file."
            ),
        },
    },
    "required": ["path"],
}


def make_read_handler(
    attachment_store: Any,
    speech_service: Any,
    file_state: FileReadState,
    *,
    speech_max_size_bytes: int,
) -> ToolHandler:
    """Create a read handler bound to the attachment store and speech service.

    Closes over the services so the text path stays dependency-free while images
    and videos are passed in memory and audio is transcribed via speech-to-text.
    Mirrors the image-generation tool's factory pattern. ``file_state`` records
    each read so the write guard can detect unread or externally-changed
    files (see ``file_state.py``). Reads take no part in change statistics:
    the tracker diffs every mutation against actual on-disk content.
    """

    if (
        not isinstance(speech_max_size_bytes, int)
        or isinstance(speech_max_size_bytes, bool)
        or speech_max_size_bytes <= 0
    ):
        raise ValueError("speech_max_size_bytes must be a positive integer")

    # Recent paged transcripts keep a continuation on the same recognition result.
    # Only the same Session and identical recording bytes can reuse one.
    transcripts: OrderedDict[tuple[str, str, bytes], str] = OrderedDict()

    def prepare_read(
        context: ToolContext, arguments: JsonObject, observation: _RemoteObservation | None = None
    ) -> JsonObject | _PreparedAudio:
        try:
            with file_access(context) as ssh:
                result = prepare_file(context, arguments, ssh, observation)
                if ssh is not None and not isinstance(result, _PreparedAudio):
                    return _checked(context, result)
                return result
        except program.ReadTooLargeError:
            return bridge.result_too_large()
        except OSError as error:
            if observation is None:
                raise
            reason = os_error_reason(error).rstrip(".")
            if isinstance(error, PermissionError):
                return tool_failure(
                    "permission_denied",
                    f"Could not read {arguments['path']} over SSH: {reason}. "
                    "Check the SSH account's access to this path.",
                    retryable=False,
                )
            return tool_failure(
                "file_read_error",
                f"Could not read {arguments['path']} over SSH: {reason}. "
                "Check the SSH connection before retrying.",
            )

    def prepare_file(
        context: ToolContext,
        arguments: JsonObject,
        ssh: SshFiles | None,
        observation: _RemoteObservation | None,
    ) -> JsonObject | _PreparedAudio:
        encoding = arguments.get("encoding")
        if encoding is not None:
            try:
                # TextIOWrapper accepts only byte-to-text codecs. Validate against
                # an empty in-memory stream before opening the requested path.
                with io.TextIOWrapper(io.BytesIO(), encoding=encoding):
                    pass
                encoding = codecs.lookup(encoding).name
                # The UTF-8 renderer handles the signature itself. The utf-8-sig
                # decoder silently drops a file ending partway through that BOM.
                if encoding == "utf-8-sig":
                    encoding = "utf-8"
            except LookupError, ValueError:
                return tool_failure(
                    "invalid_arguments",
                    f"Unknown text encoding {arguments['encoding']!r}. "
                    'Use a text encoding such as "utf-8", "utf-16", "utf-16-le" or "utf-16-be".',
                )
            arguments = {**arguments, "encoding": encoding}
        if ssh is not None:
            remote = None
            try:
                remote = ssh.resolve(arguments["path"])
                info = remote.info()
                assert observation is not None
                observation.resolved = remote
                label = ssh.shown(remote)
                if stat.S_ISDIR(info.mode):
                    if arguments.get("pattern") is not None:
                        return tool_failure(
                            "invalid_arguments", f"{label} is a directory. Omit pattern to list it."
                        )
                    return _list_ssh_directory(remote, arguments, label, context)
                if not stat.S_ISREG(info.mode):
                    return tool_failure("not_a_file", f"{label} is neither a file nor a directory.")
                # Render and stamp the very same bytes. SFTP v3 timestamps have
                # one-second resolution, insufficient for detecting external edits.
                if info.size <= MAX_EDIT_BYTES:
                    remote.read_snapshot = remote.read_bytes()
                    observation.stamp = content_stamp(remote.read_snapshot)
                return read_resolved(context, arguments, remote, label, observation.media)
            except FileNotFoundError:
                parent = ssh.shown(remote.parent) if remote is not None else "."
                parent_arg = json.dumps(parent, ensure_ascii=False)
                return tool_failure(
                    "file_not_found",
                    f"File not found: {arguments['path']}. "
                    f"Check its directory with read(path={parent_arg}).",
                )
            except ValueError as error:
                return tool_failure("invalid_path", str(error))
            except PermissionError:
                raise  # Report access failures at the SSH boundary.
            except SshError:
                raise  # Report the connection failure at the SSH boundary.
            except OSError as error:
                return tool_failure(
                    "file_read_error",
                    f"Could not read {arguments['path']} over SSH: {os_error_reason(error)}. "
                    "Check that the SSH account can read this path and try again.",
                )
        try:
            resolved = context.resolve_path(arguments["path"], access="read")
        except RuntimeError as error:
            return tool_failure("invalid_path", str(error))
        cwd = _call_cwd(context)
        label = display_path(resolved, cwd=cwd)

        try:
            status = stat_or_none(resolved)
        except OSError as error:
            return tool_failure(
                "file_read_error",
                f"Could not read {label}: {os_error_reason(error)}. "
                "Check that the file is accessible, then retry.",
            )
        if status is None:
            if any(char in arguments["path"] for char in "*?"):
                return tool_failure("file_not_found", _glob_help(arguments["path"], context))
            positions = {
                name: arguments[name]
                for name in ("offset", "limit")
                if isinstance(arguments.get(name), int) and arguments[name] > 0
            }
            page = wiki_page_call(resolved, cwd, context.offers, positions=positions)
            return tool_failure(
                "file_not_found",
                missing_file_message(
                    resolved, cwd, permissions=context.permissions, elsewhere=page
                ),
            )
        context.record_worked_paths(resolved)
        if stat.S_ISDIR(status.st_mode):
            if arguments.get("pattern") is not None:
                advice = (
                    f"Search the directory with rg in {context.model_tool_name(BASH_TOOL_NAME)}."
                    if context.offers(BASH_TOOL_NAME)
                    else "Omit pattern to list the directory, then read a file from the list."
                )
                return tool_failure("invalid_arguments", f"{label} is a directory. {advice}")
            return _checked(
                context, _list_directory(resolved, arguments, label, context, os.scandir)
            )
        if not stat.S_ISREG(status.st_mode):
            return tool_failure("not_a_file", f"{label} is neither a file nor a directory.")

        # Capture the stamp before reading bytes, but record it only after a
        # successful read: an external write landing during the read leaves the
        # stamp older than the new content, so the next full-file write errs toward
        # a (harmless) re-read, while a failed read never counts as seen.
        stamp = file_state.stamp(resolved)
        result = read_resolved(context, arguments, resolved, label, context.result_media)
        if isinstance(result, _PreparedAudio):
            return replace(result, stamp=stamp)
        result = _checked(context, result)
        if result.get("ok") is True and stamp is not None:
            file_state.record_tool_read(context, resolved, stamp)
        return result

    def read_resolved(
        context: ToolContext,
        arguments: JsonObject,
        resolved: FileTarget,
        label: str,
        media: list[JsonObject],
    ) -> JsonObject | _PreparedAudio:
        def read_error(error: OSError) -> JsonObject:
            reason = os_error_reason(
                error, reading=resolved if isinstance(resolved, Path) else None
            )
            return tool_failure(
                "file_read_error",
                f"Could not read {label}: {reason}. Check that the file is accessible, then retry.",
            )

        filtering = arguments.get("pattern") is not None

        def read_text(*, command_log: bool) -> JsonObject:
            try:
                if filtering:
                    content = render_matching_path(
                        resolved,
                        arguments,
                        label,
                        command_log=command_log,
                        programmatic=context.programmatic,
                    )
                elif context.programmatic:
                    return tool_success(
                        program.read_path(resolved, arguments, command_log=command_log)
                    )
                else:
                    content = render_text_path(resolved, arguments, command_log=command_log)
                    if not content.content:
                        return tool_success({"content": f"[{label} is empty.]"})
            except UnicodeError:
                return tool_failure(
                    "invalid_arguments",
                    f"Could not decode {label} using encoding={arguments.get('encoding')!r}. "
                    "Pass the file's text encoding, including its byte order "
                    '(such as "utf-16-le") when it has no byte order mark.',
                )
            except ValueError as error:
                return tool_failure("invalid_arguments", str(error))
            except OSError as error:
                return read_error(error)
            return tool_success(content.data())

        # A command's log holds what its programs wrote: text, whatever its first
        # bytes look like, also when they start like an image or a PDF.
        if arguments.get("encoding") is not None:
            return read_text(command_log=False)
        if isinstance(resolved, Path) and _is_command_log(context, resolved):
            return read_text(command_log=True)

        try:
            file_size = (
                resolved.info().size if isinstance(resolved, SshFile) else resolved.stat().st_size
            )
            with resolved.open("rb") as handle:
                probe = handle.read(_FILE_PROBE_BYTES)
        except OSError as error:
            return read_error(error)

        # Test UTF-32 first because its little-endian BOM begins with the UTF-16 BOM.
        bom_encoding = next(
            (
                encoding
                for marks, encoding in (
                    ((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE), "utf-32"),
                    ((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE), "utf-16"),
                )
                if probe.startswith(marks)
            ),
            None,
        )
        if bom_encoding is not None:
            arguments = {**arguments, "encoding": bom_encoding}
            return read_text(command_log=False)

        media_type = sniff_media_type(probe, resolved.name)
        kind = detect_extractable_document(resolved.name, media_type)
        if filtering and media_type.startswith(("image/", "audio/", "video/")):
            return tool_failure(
                "invalid_arguments",
                f"pattern selects text lines, but {label} is not a text file ({media_type}). "
                f"Read it without pattern.",
            )
        if media_type.startswith(("image/", "video/")):
            media_kind = media_type.partition("/")[0]
            if any(key in arguments for key in ("offset", "limit", "character")):
                description = "an image" if media_kind == "image" else "a video"
                return tool_failure(
                    "invalid_arguments",
                    f"{label} is {description}. "
                    f"Omit offset and limit to view the whole {media_kind}.",
                )
            try:
                input_limit = _attachment_input_limit(attachment_store, file_size)
                raw = _read_file_bytes_with_limit(resolved, input_limit)
            except AttachmentTooLargeError:
                return tool_failure(
                    "attachment_error",
                    _media_size_problem(
                        label, media_kind, file_size, attachment_store.max_size_bytes
                    ),
                )
            except AttachmentError as error:
                return tool_failure(
                    "attachment_error",
                    f"Could not read {label} ({_size_text(file_size)}): {str(error).rstrip('.')}. "
                    f"Ask the user to check the {media_kind} and attachment settings.",
                )
            except _FileInputTooLargeError as error:
                return tool_failure(
                    "attachment_error",
                    _media_size_problem(
                        label, media_kind, error.max_bytes + 1, error.max_bytes, at_least=True
                    ),
                )
            except OSError as error:
                return read_error(error)
            return _read_visual_media(context, resolved, raw, media_type, media, label)
        if media_type.startswith("audio/"):
            if file_size > speech_max_size_bytes:
                return tool_failure(
                    "audio_too_large",
                    _media_size_problem(label, "audio", file_size, speech_max_size_bytes),
                )
            try:
                raw = _read_file_bytes_with_limit(resolved, speech_max_size_bytes)
            except _FileInputTooLargeError:
                return tool_failure(
                    "audio_too_large",
                    _media_size_problem(
                        label,
                        "audio",
                        speech_max_size_bytes + 1,
                        speech_max_size_bytes,
                        at_least=True,
                    ),
                )
            except OSError as error:
                return read_error(error)
            return _PreparedAudio(
                resolved=resolved,
                label=label,
                digest=hashlib.sha256(raw).digest(),
                raw=raw,
                media_type=media_type,
            )
        # PDF/Office/notebook extraction runs before the binary check: pdf/docx/xlsx
        # are full of NUL bytes that would otherwise be dismissed as binary, and
        # ipynb is JSON that would dump as unreadable raw text.
        if kind is not None:
            try:
                input_limit = ensure_document_input_size(file_size)
                raw = _read_file_bytes_with_limit(resolved, input_limit)
            except _FileInputTooLargeError as error:
                return tool_failure(
                    "document_too_large",
                    f"Could not extract {label}: the file grew beyond the "
                    f"{_size_text(error.max_bytes)} extraction limit while reading. "
                    "Split the document or provide a smaller copy.",
                )
            except ExtractionLimitExceededError as error:
                return tool_failure(
                    "document_too_large",
                    f"Could not extract {label} ({_size_text(file_size)}): {error}. "
                    "Split the document or provide a smaller copy.",
                )
            except OSError as error:
                return read_error(error)
            extracted = _read_extracted_document(
                raw,
                kind,
                arguments,
                label,
                extract=extract_document_text,
                identified=identifies_document(media_type) or _looks_binary(probe),
                programmatic=context.programmatic,
            )
            if extracted is not None:
                return extracted
            del raw
        if _looks_binary(probe):
            if filtering:
                advice = (
                    f"Search it with rg -a in {context.model_tool_name(BASH_TOOL_NAME)}."
                    if context.offers(BASH_TOOL_NAME)
                    else "To search it, use a text export."
                )
                return tool_failure(
                    "invalid_arguments",
                    f"pattern selects text lines, but {label} is a binary file. {advice}",
                )
            return _read_binary_notice(context, label)
        return read_text(command_log=False)

    async def read_handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        if "command" in arguments:
            return tool_failure(
                "invalid_arguments",
                change_command_refusal(arguments["command"], offered_edit_tool(context)),
            )
        if "message_id" in arguments:
            return tool_failure(
                "invalid_arguments", message_id_refusal(arguments["message_id"], context.offers)
            )

        async def check_ssh_access() -> None:
            await context.revalidate_permissions(force_refresh=True)

        # Line 1 addresses an existing transcript, but has no effect on the
        # file read itself (even a whole-file media read or directory listing).
        positioned = "offset" in arguments or "character" in arguments
        if arguments.get("offset") == 1:
            arguments = arguments.copy()
            del arguments["offset"]

        async def look() -> tuple[JsonObject | _PreparedAudio, _RemoteObservation | None]:
            if context.ssh_directory is None:
                return await run_tool_worker(prepare_read, context, arguments), None
            observation = _RemoteObservation()
            prepared = await run_tool_worker_guarded(
                check_ssh_access, prepare_read, context, arguments, observation
            )
            await check_ssh_access()
            return prepared, observation

        # A Model often sends the command that creates a file and the read of
        # it together. Asked before looking: a command that ends in between
        # can have created the file after the look.
        earlier_commands = context.unfinished_earlier_calls(BASH_TOOL_NAME)
        prepared, observation = await look()
        if earlier_commands is not None and _is_missing(prepared):
            await earlier_commands()
            await context.revalidate_permissions()
            prepared, observation = await look()
        if isinstance(prepared, _PreparedAudio):
            key = (
                context.session_generation_id or context.session_id,
                prepared.label,
                prepared.digest,
            )
            transcript = transcripts.get(key) if positioned else None
            fresh = transcript is None
            if transcript is None:
                recognized = await _read_audio(speech_service, prepared)
                if isinstance(recognized, str):
                    transcript = recognized
                else:
                    if observation is not None:
                        await check_ssh_access()
                    return recognized
            else:
                transcripts.move_to_end(key)
            result = await run_tool_worker(
                _transcription_page, prepared, transcript, arguments, context
            )
            if observation is not None:
                await check_ssh_access()
            if not result.get("ok"):
                return result
            if fresh:
                # A completed read supersedes an older paged version too. A
                # continuation still rendering that version must not restore it.
                transcripts.pop(key, None)
                if len(transcript) <= 2_000_000:
                    transcripts[key] = transcript
                    if len(transcripts) > 8:
                        transcripts.popitem(last=False)
            if result.get("ok") is True and prepared.stamp is not None:
                file_state.record_tool_read(context, prepared.resolved, prepared.stamp)
        else:
            result = prepared
        if observation is not None:
            observation.publish(context, result, file_state)
        return result

    return read_handler


def _is_missing(prepared: JsonObject | _PreparedAudio) -> bool:
    error = None if isinstance(prepared, _PreparedAudio) else prepared.get("error")
    return error is not None and error["code"] == "file_not_found"


def _is_command_log(context: ToolContext, resolved: Path) -> bool:
    """Whether *resolved* is a command's log, which holds what its programs wrote."""
    try:
        logs = DataDirectoryLayout(context.data_root).command_temporary.resolve()
    except OSError, RuntimeError:
        return False
    return resolved.is_relative_to(logs)


def _looks_binary(raw: bytes) -> bool:
    """Return whether the leading bytes contain a NUL, marking the file binary.

    Checked only after media routing, so image/audio/video files (which contain
    NUL bytes) are still handled by their own branches. A NUL is the reliable
    text/binary signal: text has none, binaries almost always do — including
    files that decode as valid UTF-8 but are really data.
    """
    return b"\x00" in raw[:_BINARY_DETECTION_BYTES]


def _read_binary_notice(context: ToolContext, label: str) -> JsonObject:
    """Return a short notice for a binary file instead of decoding it to garbage.

    The notice points to the shell only when the Agent has it.
    """
    notice = f"{label} is a binary file, so it is not shown as text."
    if context.offers(BASH_TOOL_NAME):
        shell = context.model_tool_name(BASH_TOOL_NAME)
        notice += f" A {shell} command for this file type can inspect it."
    return tool_success({"content": f"[{notice}]"})


def _normalized_for_display(arguments: Any) -> JsonObject:
    """Return the arguments the handler would see, or the raw call if they are invalid."""
    try:
        normalized = normalize_read_arguments(arguments)
    except ToolContractError, ValueError:
        normalized = arguments
    return normalized if isinstance(normalized, dict) else {}


def _display_parts(arguments: JsonObject) -> list[ToolDisplayPart]:
    path = _normalized_for_display(arguments).get("path")
    if not isinstance(path, str) or not path.strip():
        return []
    return [ToolDisplayPart(path, kind="path", truncate="start", tooltip="always", copyable=True)]


def _read_line_range_facts(
    arguments: JsonObject, _result: JsonObject | None
) -> tuple[JsonObject, ...]:
    """Describe an explicitly bounded read without coupling the UI to read arguments."""
    arguments = _normalized_for_display(arguments)
    if arguments.get("offset", 1) == 1 and "limit" not in arguments and "lines" not in arguments:
        return ()

    raw_offset = arguments.get("offset", 1)
    if isinstance(raw_offset, str) and ":" in raw_offset:
        raw_offset = raw_offset.partition(":")[0]
    start = _display_line_number(raw_offset)
    limit = _display_line_number(arguments.get("limit", DEFAULT_LINE_LIMIT))
    if start is None or limit is None:
        return ()
    window = arguments.get("lines")
    end = start + limit - 1
    if isinstance(window, list) and len(window) == 2:
        end = _display_line_number(window[1]) or end
    return ({"kind": "line_range", "start": start, "end": end},)


def _display_line_number(value: object) -> int | None:
    """Accept canonical integers and their pre-normalization decimal spelling."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 1 else None
    if isinstance(value, str) and value.isdecimal():
        parsed = int(value)
        return parsed if parsed >= 1 else None
    return None


def _glob_help(path: str, context: ToolContext) -> str:
    windows = (
        context.ssh_directory.platform == "windows" if context.ssh_directory else os.name == "nt"
    )
    kind = PureWindowsPath if windows else PurePosixPath
    directory = kind(path).parent
    while any(c in directory.as_posix() for c in "*?") and directory != directory.parent:
        directory = directory.parent
    listed = json.dumps(directory.as_posix(), ensure_ascii=False)
    return (
        f"read takes one literal path. To find files matching {path!r}, "
        f"list the directory with read(path={listed}) and read a matching file."
    )


async def _preflight_read(context: ToolContext, arguments: JsonObject) -> None:
    path = arguments.get("path")
    if (
        isinstance(path, str)
        and any(char in path for char in "*?")
        and not path.replace("\\", "/").startswith("//?/")
        and (
            context.ssh_directory.platform == "windows"
            if context.ssh_directory
            else os.name == "nt"
        )
    ):
        raise ToolContractError(_glob_help(path, context))
    if context.ssh_directory is not None:
        context.permissions.require_ssh_access()
        return
    if isinstance(path, str) and path:
        await authorize_paths(context, [(path, "read", {})], arguments=arguments)


def register_read_tool(
    registry: ToolRegistry,
    *,
    attachment_store: Any,
    speech_service: Any,
    file_state: FileReadState,
    speech_max_size_bytes: int,
) -> None:
    """Register the read tool with a vBot tool registry."""
    registry.register(
        READ_TOOL_NAME,
        READ_TOOL_DESCRIPTION,
        READ_TOOL_PARAMETERS,
        make_read_handler(
            attachment_store,
            speech_service,
            file_state,
            speech_max_size_bytes=speech_max_size_bytes,
        ),
        summary="Read files, list directories, view images and videos, and transcribe audio.",
        family="files",
        result_schema={"type": "object", "required": ["content"]},
        display=_builtin_display(
            ToolDisplay(parts_builder=_display_parts, fact_builder=_read_line_range_facts),
            "argument_paths",
        ),
        parallel_safe=True,
        open_input_schema=True,
        # A command that changes a file, or a Swarm Board post in place of a path,
        # reaches the handler, which refuses it.
        unadvertised_parameters={**READ_HIDDEN_PARAMETERS, "command": {}, "message_id": {}},
        argument_normalizer=normalize_read_arguments,
        preflight=_preflight_read,
    )


__all__ = [
    "DEFAULT_LINE_LIMIT",
    "MAX_FILE_BYTES",
    "render_text_file",
    "READ_TOOL_DESCRIPTION",
    "READ_TOOL_NAME",
    "READ_TOOL_PARAMETERS",
    "make_read_handler",
    "register_read_tool",
]

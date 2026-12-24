"""Skill package paging, activation payloads, and read failures."""

from __future__ import annotations

import json
import mimetypes
import re
from collections.abc import Callable, Iterator, Sequence
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

from core.skills import resolve_package_resource
from core.skills.skill_validator import split_skill_document
from core.skills.skills import (
    format_skill_activation_context,
    scan_skill_resources,
)
from core.tools import _read_programmatic
from core.tools._read_text import DEFAULT_LINE_LIMIT, ReadPosition, render_text_window
from core.tools.shell import format_shell_env_usage
from core.tools.tools import (
    JsonObject,
    tool_failure,
    tool_success,
)
from core.utils.file_status import exists_strict, is_dir_strict, is_file_strict

# Marks a Skill in a background Run's list that the Run cannot change.
SKILL_READ_ONLY_MARKS = {
    "pinned": "read-only here: pinned by the user",
    "unknown": "read-only here: its history cannot be read",
}
# Opens a background Run's load of a Skill it cannot change. ``{mark}`` is a
# read-only mark or ``read-only here`` for a Skill that is not the Agent's own.
SKILL_READ_ONLY_NOTE = (
    "Skill '{name}' is {mark}. Do not change it; name a needed change in your reply."
)

# A name whose Skill was deleted into the archive. ``{date}`` is YYYY-MM-DD.
SKILL_ARCHIVED_MESSAGE = (
    "Skill '{name}' was {reason} on {date} and cannot be loaded. The user can restore it "
    "in the Skill controls. Call skill without arguments to list the available Skills."
)
SKILL_ABSORBED_NOTE = (
    "Skill '{name}' was merged into Skill '{target}' on {date}; these are the instructions "
    "of '{target}'."
)
SKILL_ABSORBED_FILE_MESSAGE = (
    "Skill '{name}' was merged into Skill '{target}' on {date} and has no files of its own "
    "anymore. Load '{target}' with skill and read its files instead."
)
_ARCHIVE_REASONS = {
    "deleted": "deleted",
    "inactive": "retired after a long time without use",
    "published": "made a global Skill",
}

SKILL_TOOL_NAME = "skill"
SKILL_TOOL_DESCRIPTION = "List available Skills, load one Skill, or read one file from it."
SKILL_STATUS_LOADED = "loaded"
SKILL_SSH_ENVIRONMENT_NOTE = "SSH commands use the remote account's environment."
SKILL_STATUS_ALREADY_ACTIVE = "already_active"
SKILL_STATUS_FILE_LOADED = "file_loaded"
SKILL_STATUS_CONTINUED = "continued"
# OpenClaw-compatible marker skill authors may use in the body to reference bundled
# files (e.g. ``python {baseDir}/scripts/run.py``); replaced with the absolute skill
# directory at activation time.
SKILL_BASE_DIR_MARKER = "{baseDir}"
SKILL_RESOURCE_FILES_GUIDANCE = (
    "Paths are relative to the Skill directory below. Read text with skill using this name "
    "and file_path when needed for the task. "
    "Use scripts and assets as directed by the instructions."
)
# Leads a Skill's instructions that exceed one ``read``-sized page (50 KB or
# 2000 lines); the page ends with the exact call that continues it.
SKILL_PARTIAL_INSTRUCTIONS_NOTE = (
    "[Only the first part of these instructions is below. Before you follow them, "
    "read the rest with the call at the end.]"
)
# Invocation marks a Model copies from a user's `/name` or `$name` Skill request.
_SKILL_NAME_MARKS = "/$@"


def clean_skill_file_path(path: str, *, literal: bool = False) -> str:
    """Normalize separators and leading ``./``; defer unquoting a literal file name."""
    text = path if literal else path.strip()
    if not literal and len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"', "`"):
        text = text[1:-1].strip()
    text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text if text.strip() else ""


def skill_name_key(name: str) -> str:
    """Comparison key that ignores case, separators, quotes and invocation marks."""
    text = name.strip().strip("'\"`").lstrip(_SKILL_NAME_MARKS)
    return re.sub(r"[\s_-]+", "-", text.casefold()).strip("-")


def load_skill_content(
    skill_name: str,
    skill_file: Path,
    *,
    env_keys: Sequence[str] = (),
    resource_directory: str | None = None,
    limit: int | None = None,
    shell: Literal["local", "ssh"] | None = "local",
    programmatic: bool = False,
) -> JsonObject:
    """Load the instruction body and activation metadata for one Skill file.

    Instructions longer than one page (50 KB or 2000 lines, as ``read`` pages a
    file) load as their first page, led by ``SKILL_PARTIAL_INSTRUCTIONS_NOTE`` and
    ended by the ``skill`` call that continues them. Python gets the requested
    body from the same read. Its separate activation note stays on the first page.
    """
    skill_directory = skill_file.resolve().parent
    directory = resource_directory or skill_directory.as_posix()
    instructions = _read_skill_body(skill_name, skill_file, directory)
    body, partial = _skill_page(skill_name, instructions, ReadPosition(1), limit)
    if partial:
        body = f"{SKILL_PARTIAL_INSTRUCTIONS_NOTE}\n\n{body}"
    resources, warning = _resource_listing(skill_name, skill_directory)
    presented_resources = [_present_resource_path(resource, directory) for resource in resources]
    guidance = SKILL_RESOURCE_FILES_GUIDANCE if resources else ""
    if warning:
        guidance = f"{warning} {guidance}".rstrip()
    environment_access = ""
    if env_keys and shell == "ssh":
        environment_access = SKILL_SSH_ENVIRONMENT_NOTE
    elif env_keys and shell == "local":
        environment_access = format_shell_env_usage(
            env_keys,
            intro=(
                "Loading this Skill makes these additional environment credentials "
                "available to shell commands."
            ),
        )
    activation_content = format_skill_activation_context(
        skill_name,
        body,
        resource_files=presented_resources,
        resource_guidance=guidance,
        resource_directory=directory,
        environment_access=environment_access,
    )
    result: JsonObject = {
        "content": _read_programmatic.read_text(instructions, {"limit": limit})["content"]
        if programmatic and partial
        else body,
        "activation_content": activation_content,
    }
    if guidance:
        result["resource_files"] = {
            "guidance": guidance,
            "directory": directory,
            "files": presented_resources,
        }
    if environment_access:
        result["environment_access"] = environment_access
    return result


def load_skill_instructions_page(
    skill_name: str,
    skill_file: Path,
    position: ReadPosition,
    resource_directory: str | None = None,
    limit: int | None = None,
    *,
    python_notes: list[str] | None = None,
) -> str:
    """Return the page of a Skill's instructions that starts at *position*."""
    directory = resource_directory or skill_file.resolve().parent.as_posix()
    body = _read_skill_body(skill_name, skill_file, directory)
    if python_notes is not None:
        selected = _read_programmatic.read_text(
            body, {"offset": position.line, "character": position.character, "limit": limit}
        )
        return _selected_content(selected, python_notes)
    page, _ = _skill_page(skill_name, body, position, limit)
    return page


def _selected_content(selected: JsonObject, notes: list[str]) -> str:
    """Keep the offset repair note outside the text a program processes."""
    if note := selected.get("note"):
        notes.append(note)
    return str(selected["content"])


def _skill_page(
    skill_name: str,
    text: str,
    position: ReadPosition,
    limit: int | None,
    file_path: str | None = None,
) -> tuple[str, bool]:
    """Render a Model page with the exact next call for this body or file."""
    return render_text_window(
        text,
        position.line,
        limit,
        number=False,
        max_page_lines=DEFAULT_LINE_LIMIT,
        start_character=position.character,
        continuation=_continuation_call(skill_name, file_path, limit),
    )


def skill_read_call(
    name: str, file_path: str | None = None, offset: str | None = None, limit: int | None = None
) -> str:
    fields = {"name": name, "file_path": file_path, "offset": offset, "limit": limit}
    arguments = ", ".join(
        f"{key}={json.dumps(value, ensure_ascii=False)}"
        for key, value in fields.items()
        if value is not None
    )
    return f"skill({arguments})"


def _continuation_call(
    name: str, file_path: str | None, limit: int | None
) -> Callable[[int | str], str]:
    return lambda offset: f"Continue with {skill_read_call(name, file_path, str(offset), limit)}."


def position_argument(position: ReadPosition) -> str | None:
    if position.character != 1:
        return f"{position.line}:{position.character}"
    return str(position.line) if position.line != 1 else None


def load_skill_file(
    skill_name: str,
    skill_file: Path,
    file_path: str,
    position: ReadPosition | None = None,
    resource_directory: str | None = None,
    limit: int | None = None,
    *,
    python_notes: list[str] | None = None,
) -> JsonObject:
    """Read a UTF-8 package file by skill-relative path.

    A file longer than one page (50 KB or 2000 lines) returns the page that starts
    at *position* (default: the first line), ended by the ``skill`` call that
    continues it. Python reads the selected range without the Model page limit.
    """
    normalized = package_relative_path(file_path, skill_name, skill_file.parent, resource_directory)
    start = position or ReadPosition(1)
    skill_directory = skill_file.resolve().parent
    try:
        candidate = resolve_package_resource(skill_directory, normalized.removesuffix("/"))
    except ValueError as error:
        raise ValueError(_invalid_file_message(skill_name, file_path)) from error
    if not is_file_strict(candidate):
        if not is_dir_strict(candidate):
            raise ValueError(
                _missing_file_message(
                    skill_name, skill_directory, normalized, start, limit, resource_directory
                )
            )

        files, warning = _resource_listing(skill_name, skill_directory, normalized.rstrip("/"))
        detail = " ".join(filter(None, (warning, _file_choices(files) if files else "")))
        if not detail:
            detail = "This directory contains no Skill resources."
        raise ValueError(f"Skill '{skill_name}' path '{normalized}' is a directory. {detail}")
    try:
        if python_notes is None:
            page, _ = _skill_page(
                skill_name, candidate.read_text(encoding="utf-8"), start, limit, normalized
            )
        else:
            with candidate.open(encoding="utf-8", newline="") as file:

                def chunks() -> Iterator[str]:
                    # The offset repair can revisit the start of this same file.
                    file.seek(0)
                    while chunk := file.read(64 * 1024):
                        yield chunk

                selected = _read_programmatic.window(chunks, start, limit)
            page = _selected_content(selected, python_notes)
    except UnicodeDecodeError as error:
        displayed = (
            f"{resource_directory}/{normalized}" if resource_directory else candidate.as_posix()
        )
        raise ValueError(
            f"Skill '{skill_name}' file '{normalized}' is not UTF-8 text. "
            "skill reads UTF-8 text only. For a binary asset, use the file at "
            f"'{displayed}' as directed by the Skill; "
            "for a text file, save it as UTF-8 before reading it again."
        ) from error
    return {"name": skill_name, "file_path": normalized, "content": page}


def _loaded_skill_result(skill_name: str, loaded: JsonObject, notes: list[str]) -> JsonObject:
    """Success envelope of a fresh activation — the tool result IS the content carrier.

    The raw SKILL.md instruction body rides in ``data.content`` while optional
    resource files and environment access stay in sibling fields. The sessions
    domain parses this envelope shape (``skill_tool_activation``) for dedup,
    statistics, and post-compaction re-injection — keep
    ``name``/``status``/``content`` stable.
    """
    data: JsonObject = {"name": skill_name, "status": SKILL_STATUS_LOADED}
    # Notes precede the instructions, like in the other load results.
    if notes:
        data["note"] = " ".join(notes)
    data["content"] = loaded["content"]
    resource_files = loaded.get("resource_files")
    if isinstance(resource_files, dict):
        data["resource_files"] = resource_files
    environment_access = loaded.get("environment_access")
    if isinstance(environment_access, str) and environment_access:
        data["environment_access"] = environment_access
    return tool_success(data)


def _loaded_skill_file_result(
    skill_name: str,
    file_path: str,
    content: str,
    notes: list[str],
) -> JsonObject:
    data: JsonObject = {
        "name": skill_name,
        "status": SKILL_STATUS_FILE_LOADED,
        "file_path": file_path,
    }
    if notes:
        data["note"] = " ".join(notes)
    data["content"] = content
    return tool_success(data)


def _continued_skill_result(skill_name: str, content: str, notes: list[str]) -> JsonObject:
    """A later page of a Skill's instructions; it activates nothing."""
    data: JsonObject = {"name": skill_name, "status": SKILL_STATUS_CONTINUED}
    if notes:
        data["note"] = " ".join(notes)
    data["content"] = content
    return tool_success(data)


def _already_active_result(
    skill_name: str, notes: list[str], *, content: str | None = None
) -> JsonObject:
    data: JsonObject = {
        "name": skill_name,
        "status": SKILL_STATUS_ALREADY_ACTIVE,
        "message": (
            f"Skill '{skill_name}' is already active in this session; "
            "its instructions are already in context."
        ),
    }
    if notes:
        data["note"] = " ".join(notes)
    if content is not None:
        data["content"] = content
    return tool_success(data)


def absolute_package_path(path: str, directory: str) -> str | None:
    """Relativize an absolute path using the package host's path conventions."""
    path_type = PureWindowsPath if PureWindowsPath(directory).drive else PurePosixPath
    candidate = path_type(path)
    root = path_type(directory)
    if candidate.is_absolute() and candidate.is_relative_to(root):
        return candidate.relative_to(root).as_posix()
    return None


def package_relative_path(
    file_path: str, skill_name: str, skill_directory: Path, resource_directory: str | None = None
) -> str:
    file_path = file_path.replace("\\", "/")
    directory = skill_directory
    cleaned = clean_skill_file_path(file_path)
    if cleaned != file_path:
        try:
            literal = resolve_package_resource(directory, file_path)
        except ValueError:
            # An absolute path or a leading ./ needs normalization first.
            pass
        else:
            if exists_strict(literal):
                return file_path
        file_path = cleaned
    base = resource_directory or directory.as_posix()
    if (relative := absolute_package_path(file_path, base)) is not None:
        return relative
    first, _, rest = file_path.partition("/")
    if (
        rest
        and skill_name_key(first) == skill_name_key(skill_name)
        and not is_file_strict(directory / file_path)
        and is_file_strict(directory / rest)
    ):
        return rest
    return file_path


def _read_skill_body(skill_name: str, skill_file: Path, directory: str) -> str:
    try:
        content = skill_file.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(
            f"Skill '{skill_name}' SKILL.md is not UTF-8 text. "
            "Save SKILL.md as UTF-8 before loading it again."
        ) from error
    _, body, _ = split_skill_document(content)
    return body.strip().replace(SKILL_BASE_DIR_MARKER, directory)


def _invalid_file_message(skill_name: str, file_path: str) -> str:
    return (
        f"Cannot read '{file_path}' from Skill '{skill_name}': "
        "use a path from this Skill's resource list, relative to its directory, "
        "without '..' or internal files. To read its instructions, call "
        f'skill(name={json.dumps(skill_name)}, file_path="SKILL.md").'
    )


def _resource_listing(name: str, directory: Path, folder: str = "") -> tuple[list[str], str]:
    """Keep a partial listing useful without claiming that unscanned paths are empty."""
    unreadable: list[str] = []
    files = scan_skill_resources(directory, unreadable=unreadable)
    if folder:
        selected = PurePosixPath(folder)
        files = [path for path in files if PurePosixPath(path).is_relative_to(selected)]
        unreadable = [
            path
            for path in unreadable
            if selected.is_relative_to(path) or PurePosixPath(path).is_relative_to(selected)
        ]
    if not unreadable:
        return files, ""
    paths = ", ".join(json.dumps(path, ensure_ascii=False) for path in sorted(unreadable))
    return files, (
        f"Resource list incomplete: could not check {paths}. "
        f"Retry once with {skill_read_call(name, folder or None)}."
    )


def _file_choices(files: Sequence[str]) -> str:
    more = " See this Skill's resource list for more." if len(files) > 8 else ""
    return f"Available files: {', '.join(files[:8])}. Use one as file_path with this name.{more}"


def _missing_file_message(
    skill_name: str,
    directory: Path,
    file_path: str,
    position: ReadPosition,
    limit: int | None,
    resource_directory: str | None,
) -> str:
    lead = f"Skill '{skill_name}' file not found: {file_path}."
    candidates, warning = _resource_listing(skill_name, directory)
    if warning:
        lead += f" {warning}"
    if is_file_strict(directory / "SKILL.md"):
        candidates.insert(0, "SKILL.md")
    requested = PurePosixPath(file_path)
    if (
        not warning
        and candidates == ["SKILL.md"]
        and (
            requested.parent != PurePosixPath(".")
            or SequenceMatcher(None, requested.name.casefold(), "skill.md").ratio() < 0.8
        )
    ):
        return (
            f"{lead} This Skill has no files besides SKILL.md. "
            "Use its instructions where they cover the task."
        )
    # Compare the distinctive filename, not the shared directory or extension.
    scored = []
    for candidate in candidates:
        path = PurePosixPath(candidate)
        similarity = SequenceMatcher(None, requested.stem.casefold(), path.stem.casefold()).ratio()
        if similarity >= 0.8:
            scored.append(
                (
                    -similarity,
                    path.name != requested.name,
                    path.parent != requested.parent,
                    candidate,
                )
            )
    suggestions = [entry[-1] for entry in sorted(scored)[:3]]
    if len(suggestions) == 1:
        suggestion = suggestions[0]
        lead += f" Did you mean '{suggestion}'?"
        media_type, encoding = mimetypes.guess_file_type(suggestion)
        if (
            encoding
            or media_type in ("application/pdf", "application/zip", "application/octet-stream")
            or (
                media_type
                and media_type.startswith(("audio/", "video/", "font/", "image/"))
                and media_type != "image/svg+xml"
            )
        ):
            base = resource_directory or directory.as_posix()
            return f"{lead} Use the asset at '{base}/{suggestion}' as directed by the Skill."
        call = skill_read_call(skill_name, suggestion, position_argument(position), limit)
        return f"{lead} For UTF-8 text, read it with {call}."
    if suggestions:
        return (
            f"{lead} Similar files: {', '.join(suggestions)}. Use one as file_path with this name."
        )
    if candidates:
        return f"{lead} {_file_choices(candidates)}"
    if warning:
        return lead
    return (
        f"{lead} No readable files were found in this package. "
        "Restore the Skill's files before retrying."
    )


def _skill_read_failure(skill_name: str, file_path: str, error: OSError) -> JsonObject:
    lead = f"Cannot read Skill '{skill_name}' file '{file_path}': "
    if getattr(error, "winerror", None) in {32, 33}:
        detail = "the file is locked. Close the program using it, then retry."
    elif isinstance(error, PermissionError):
        detail = "access was denied. Restore read access to the Skill's files before retrying."
    elif isinstance(error, FileNotFoundError):
        detail = (
            "the file is missing. Restore it or call skill without arguments "
            "to choose another Skill."
        )
    elif isinstance(error, IsADirectoryError):
        detail = "the path is a directory. Choose a file from the Skill's resource paths."
    else:
        detail = (
            "a filesystem error prevented the read. Retry once; "
            "if it persists, report the unreadable file to the user."
        )
    return tool_failure("skill_read_error", lead + detail)


def _present_resource_path(resource: str, directory: str) -> str:
    if PurePosixPath(resource).parts[0] == "scripts":
        return f"{directory}/{resource}"
    return resource

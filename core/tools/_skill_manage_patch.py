"""Skill package edit application and tolerant patch matching."""

from __future__ import annotations

import re
from dataclasses import replace
from os.path import commonprefix
from pathlib import Path

from core.skills.authoring import (
    SkillAuthoringError,
    SkillAuthoringService,
    SkillFileExistsError,
    SkillReference,
    SkillWriter,
    SkillWriteResult,
)
from core.skills.skill_validator import parse_skill_front_matter, split_skill_document
from core.skills.skills import (
    RESOURCE_DIRECTORIES,
    SKILL_FILENAME,
    find_skill_package_dir,
)
from core.tools._edit_diagnostics import _ambiguity, _not_found
from core.tools._edit_locations import _GUTTER_WARNING, _new_text_line, _poststate
from core.tools._edit_replacement import _keep_final_break, _new_text_in_place, _refuse_join
from core.tools._fuzzy_text import TypographyMatchError
from core.tools._patch_report import failure_text
from core.tools._patch_syntax import _Hunk, _PatchError, _Replacement
from core.tools._skill_manage_calls import (
    _assemble,
    _Call,
    _complete_document,
    _read_hint,
    _RefusalError,
)
from core.tools.arguments import strip_line_number_gutters
from core.tools.copy_match import copy_warnings, replace_copied
from core.tools.fuzzy_match import (
    AmbiguousFuzzyMatch,
    FuzzyReplacement,
    replace_fuzzy,
)

# Results of a delete, which moves the Skill into the archive of its home.
SKILL_MANAGE_DELETED = (
    "Deleted Skill '{name}'. Its files are kept in the archive, where the user can restore it."
)
SKILL_MANAGE_ABSORBED = (
    "Deleted Skill '{name}'; its instructions now live in Skill '{target}'. Its files are "
    "kept in the archive, where the user can restore it."
)
_JSON_ESCAPE = re.compile(r'\\(["\\/nrt])')
_JSON_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "n": "\n", "r": "\r", "t": "\t"}


def _apply(
    authoring: SkillAuthoringService,
    target_root: Path,
    call: _Call,
    writer: SkillWriter,
    followed: tuple[SkillReference, ...] = (),
) -> tuple[SkillWriteResult, str]:
    name = call.name
    if call.action == "create":
        result = authoring.create(target_root, name, call.content or "", writer=writer)
        return result, f"Created Skill '{name}'."
    if call.action == "edit":
        if call.content is None and call.description is not None:
            return _edit_description(authoring, target_root, call, writer)
        result = authoring.edit(target_root, name, call.content or "", writer=writer)
        if _same_text(result):
            return result, f"SKILL.md of Skill '{name}' already had that text."
        return result, f"Replaced SKILL.md of Skill '{name}'."
    if call.action == "patch":
        return _patch(authoring, target_root, call, writer)
    file_path = call.file_path or ""
    if call.action == "write_file":
        try:
            result = authoring.write_file(
                target_root,
                name,
                file_path,
                call.content or "",
                writer=writer,
                create_only=call.create_only,
            )
        except SkillFileExistsError as error:
            raise _RefusalError(
                "file_exists",
                f"Nothing was changed. {error.relative_path} already exists in Skill "
                f"'{error.skill_name}'. Use action patch to change part of it, or "
                "write_file to replace it.",
            ) from error
        verb = "Created" if call.create_only else "Wrote"
        if _same_text(result):
            return result, f"{file_path} of Skill '{name}' already had that text."
        return result, f"{verb} {file_path} of Skill '{name}'."
    if call.action == "remove_file":
        result = authoring.remove_file(target_root, name, file_path, writer=writer)
        return result, f"Removed {file_path} from Skill '{name}'."
    if call.absorbed_into is not None:
        result = authoring.delete(
            target_root, name, writer=writer, absorbed_into=call.absorbed_into, followed=followed
        )
        return result, SKILL_MANAGE_ABSORBED.format(name=name, target=call.absorbed_into)
    result = authoring.delete(target_root, name, writer=writer)
    return result, SKILL_MANAGE_DELETED.format(name=name)


def _same_text(result: SkillWriteResult) -> bool:
    return any(
        change.change == "updated" and change.before is not None and change.before == change.after
        for change in result.changes
    )


def _edit_description(
    authoring: SkillAuthoringService, target_root: Path, call: _Call, writer: SkillWriter
) -> tuple[SkillWriteResult, str]:
    changed = False

    def edit(current: str) -> str:
        nonlocal changed
        front, body, diagnostics = split_skill_document(current)
        fields, parse_diagnostics = parse_skill_front_matter(front)
        if diagnostics or parse_diagnostics or not isinstance(fields, dict):
            raise _RefusalError(
                "invalid_arguments",
                "Nothing changed. SKILL.md has invalid front matter; read it and use edit "
                "with the complete corrected document.",
            )
        if str(fields.get("name", "")).strip() != call.name:
            raise _RefusalError(
                "invalid_arguments",
                "Nothing changed. The name in SKILL.md differs from name; read the Skill "
                "and use its declared name.",
            )
        wanted = (call.description or "").strip()
        if fields.get("description") == wanted:
            return current
        changed = True
        return _complete_document(call, patched=_assemble(dict(fields), wanted, body))

    result = authoring.rewrite(target_root, call.name, SKILL_FILENAME, edit, writer=writer)
    message = (
        f"Updated description of Skill '{call.name}'."
        if changed
        else f"Skill '{call.name}' already has that description; nothing changed."
    )
    return result, message


def _patch(
    authoring: SkillAuthoringService, target_root: Path, call: _Call, writer: SkillWriter
) -> tuple[SkillWriteResult, str]:
    """Patch the named file, else SKILL.md or the one support file holding old_string.

    Without file_path, a patch whose old_string is not in SKILL.md but matches
    once in exactly one support file changes that file, with a note: the text
    names its place. A named file_path is never exchanged for another file;
    there, and when the text is in several places, the miss names the file.
    """
    file_path = call.file_path or SKILL_FILENAME
    try:
        return _patch_file(authoring, target_root, call, writer, file_path)
    except _RefusalError as refusal:
        if refusal.code != "text_not_found" or file_path != SKILL_FILENAME:
            raise
        holders = _support_files_holding(authoring, target_root, call)
        if len(holders) != 1:
            raise
        holder, once = holders[0]
        if call.file_path is None and once:
            patched = _patch_file(authoring, target_root, call, writer, holder)
            call.notes.append(
                f"old_string was not in SKILL.md but in {holder}, the only file of the Skill "
                "that holds it, so this call used that file."
            )
            return patched
        hint = f'The text is in {holder}; to patch it there, add "file_path": "{holder}".'
        raise _RefusalError(refusal.code, f"{refusal.message}\n{hint}") from None


def _patch_file(
    authoring: SkillAuthoringService,
    target_root: Path,
    call: _Call,
    writer: SkillWriter,
    file_path: str,
) -> tuple[SkillWriteResult, str]:
    found: list[FuzzyReplacement] = []
    unchanged: list[bool] = []

    def edit(current: str) -> str:
        try:
            replacement, notes = _replace(current, call, file_path)
        except TypographyMatchError:
            raise _RefusalError(
                "typography_mismatch",
                "Nothing was changed. Copy the exact quote and dash "
                "characters from the file into old_string, or patch a smaller passage.",
            ) from None
        if (
            replacement.strategy == "already_applied"
            and call.file_path is None
            and file_path == SKILL_FILENAME
            and _support_files_holding(authoring, target_root, call)
        ):
            # A copy in the main document cannot hide an old_string in a support file.
            raise _RefusalError("text_not_found", _not_found_message(current, call, file_path))
        if call.description is not None:
            document = (
                replacement.new_content
                if file_path == SKILL_FILENAME
                else authoring.read_text(target_root, call.name, SKILL_FILENAME)
            )
            front, _, _ = split_skill_document(document)
            fields, _ = parse_skill_front_matter(front)
            declared = fields.get("description") if isinstance(fields, dict) else None
            if not isinstance(declared, str) or declared.strip() != call.description.strip():
                raise _RefusalError(
                    "invalid_arguments",
                    "Nothing changed. description differs from the description SKILL.md "
                    "would have after this patch. Omit description, or make it match the "
                    "patched document.",
                )
        found.append(replacement)
        unchanged.append(replacement.new_content == current)
        call.notes.extend(notes)
        if file_path == SKILL_FILENAME and current != replacement.new_content:
            return _complete_document(call, patched=replacement.new_content)
        return replacement.new_content

    result = authoring.rewrite(target_root, call.name, file_path, edit, writer=writer)
    replacement = found[0]
    where = f"{file_path} of Skill '{call.name}'"
    if unchanged[0]:
        return result, (
            f"{where} already reads as new_string at line {replacement.first_changed_line}; "
            "nothing changed."
        )
    if replacement.replacements > 1:
        return result, f"Replaced {replacement.replacements} occurrences in {where}."
    lines = (
        f"line {replacement.first_changed_line}"
        if replacement.first_changed_line == replacement.last_changed_line
        else f"lines {replacement.first_changed_line}-{replacement.last_changed_line}"
    )
    return result, f"Patched {where} at {lines}."


def _replace(current: str, call: _Call, file_path: str) -> tuple[FuzzyReplacement, list[str]]:
    old = _lf(call.old_string or "")
    new = _lf(call.new_string or "")
    notes: list[str] = []
    copied = False
    found = _find(current, old, new, call.replace_all)
    if found is None:
        escapes = {match[1] for match in _JSON_ESCAPE.finditer(old)}
        decoded_old = _json_unescaped(old, escapes)
        if decoded_old != old:
            decoded_new = _json_unescaped(new, escapes)
            decoded = _find(current, decoded_old, decoded_new, call.replace_all)
            if decoded is not None:
                if isinstance(decoded, FuzzyReplacement) and decoded_new != new:
                    # An escape introduced inside the changed text can be literal data,
                    # for example the start of a Windows folder named "new".
                    prefix = len(commonprefix((old, new)))
                    suffix = len(new) - len(commonprefix((old[::-1], new[::-1])))
                    if any(
                        match[1] in escapes and match.end() > prefix and match.start() < suffix
                        for match in _JSON_ESCAPE.finditer(new)
                    ):
                        raise _RefusalError(
                            "invalid_arguments",
                            "Nothing was changed. new_string introduces an escape that can also "
                            "be literal text. Copy old_string with its actual characters and "
                            "send new_string exactly as intended.",
                        )
                old, new, found = decoded_old, decoded_new, decoded
                notes.append(
                    "old_string matched after removing one level of JSON escaping. "
                    "Only matching escapes copied from old_string were decoded in new_string."
                )
    if found is None:
        stripped_old = strip_line_number_gutters(old)
        if stripped_old is not None:
            stripped_new = strip_line_number_gutters(new)
            new_text = new if stripped_new is None else stripped_new
            found = _find(current, stripped_old, new_text, call.replace_all, whole_lines=True)
            if isinstance(found, FuzzyReplacement):
                old, new = stripped_old, new_text
                notes.append(_GUTTER_WARNING)
    if found is None and not call.replace_all and old != new:
        if _new_text_in_place(current, old, new) is not None:
            present = _poststate(current, new)
            assert isinstance(present, FuzzyReplacement)
            return replace(present, new_content=current, strategy="already_applied"), notes
        if not new.strip() or _new_text_line(current, new) is None:
            found = replace_copied(current, old, new)
            if isinstance(found, FuzzyReplacement):
                notes.extend(copy_warnings(found))
            copied = True
    if found is None:
        raise _RefusalError("text_not_found", _not_found_message(current, call, file_path))
    if isinstance(found, AmbiguousFuzzyMatch):
        details, values = _ambiguity(current, found)
        where = f"{file_path} of Skill '{call.name}' ({values['lines']})"
        message = (
            f"old_string resembles {found.occurrences} places in {where}. "
            "Copy the intended passage with enough surrounding text to identify it."
            if copied
            else f"old_string matches {found.occurrences} places in {where}. "
            "Include more surrounding text or set replace_all to true to change every occurrence."
        )
        raise _RefusalError(
            "ambiguous_match",
            failure_text(
                {"message": f"Nothing was changed. {message}", "code": "ambiguous_match", **details}
            ),
        )
    if old == new:
        return replace(found, new_content=current, after_spans=found.before_spans), notes
    hunk = _Hunk(replacement=_Replacement(old, new, call.replace_all))
    try:
        _refuse_join(current, found, hunk, file_path)
    except _PatchError as error:
        raise _RefusalError(error.code, f"Nothing was changed. {error.text()}") from None
    if found.strategy == "rewrapped":
        notes.append(
            "old_string matched across different line breaks. "
            "new_string was written with its own line breaks."
        )
    found, kept = _keep_final_break(current, found, hunk)
    return found, [*notes, *kept]


def _find(
    current: str, old: str, new: str, replace_all: bool, *, whole_lines: bool = False
) -> FuzzyReplacement | AmbiguousFuzzyMatch | None:
    return replace_fuzzy(
        current,
        old,
        new,
        replace_all=replace_all,
        typographic=True,
        rewrapped=True,
        preserve_glyphs=True,
        whole_lines=whole_lines,
    )


def _not_found_message(current: str, call: _Call, file_path: str) -> str:
    old = _lf(call.old_string or "")
    new = _lf(call.new_string or "")
    details = _not_found(current, old, source="old_string")
    if new.strip() and new.strip() not in old:
        details["already_present"] = _new_text_line(current, new)
    message = failure_text(
        {
            "message": f"Nothing was changed. old_string was not found in "
            f"{file_path} of Skill '{call.name}'.",
            "code": "text_not_found",
            **details,
        }
    )
    hint = _read_hint(call.name, file_path, can_read=call.can_read)
    return f"{message}\nCopy the current passage into old_string. {hint}".rstrip()


def _support_files_holding(
    authoring: SkillAuthoringService, target_root: Path, call: _Call
) -> list[tuple[str, bool]]:
    """The support files old_string matches in, each with whether it matches once."""
    package = find_skill_package_dir(target_root, call.name)
    if package is None:
        return []
    old = _lf(call.old_string or "")
    holders: list[tuple[str, bool]] = []
    for directory in RESOURCE_DIRECTORIES:
        # Path.walk never enters a link, Windows junctions included.
        walk = (package / directory).walk()
        for path in sorted(base / name for base, _, names in walk for name in names):
            if not path.is_file():
                continue
            relative = path.relative_to(package).as_posix()
            try:
                text = authoring.read_text(target_root, call.name, relative)
            except SkillAuthoringError, OSError:
                continue
            found = _find(text, old, old, False)
            if found is not None:
                holders.append((relative, isinstance(found, FuzzyReplacement)))
    return holders


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _json_unescaped(text: str, escapes: set[str]) -> str:
    return _JSON_ESCAPE.sub(
        lambda match: _JSON_ESCAPES[match[1]] if match[1] in escapes else match[0], text
    )

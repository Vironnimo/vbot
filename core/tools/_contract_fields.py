"""Classify unknown arguments and suggest declared parameter names."""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable, Mapping
from typing import Any

from core.tools._schema_reading import object_fields

# Words in the name of an unknown field that make ignoring it unsafe: the field
# reads as a mode, condition or safety switch of the call, or as a target or
# content of its own. The call without it could have an effect the Agent did not
# ask for: dryRun on edit would write for real, mode on write would overwrite
# instead of append, thread_id on channel_send would post to the channel.
_DECISIVE_WORDS = frozenset(
    {
        # The operation itself, modes, states, formats, conditions and safety switches.
        "action",
        "all",
        "allow",
        "append",
        "atomic",
        "backup",
        "base64",
        "binary",
        "check",
        "chmod",
        "condition",
        "confirm",
        "country",
        "create",
        "delete",
        "depth",
        "draft",
        "dry",
        "dryrun",
        "encoded",
        "encoding",
        "escaped",
        "etag",
        "executable",
        "exist",
        "exists",
        "expect",
        "expected",
        "force",
        "if",
        "insert",
        "isolated",
        "isolation",
        "keep",
        "language",
        "lock",
        "method",
        "mode",
        "no",
        "notification",
        "notify",
        "only",
        "op",
        "operation",
        "overwrite",
        "permission",
        "prepend",
        "preview",
        "private",
        "public",
        "raw",
        "recursive",
        "remove",
        "replace",
        "require",
        "revision",
        "safe",
        "sandbox",
        "sandboxed",
        "silent",
        "simulate",
        "skip",
        "state",
        "status",
        "strict",
        "topic",
        "unless",
        "validate",
        "verify",
        "version",
        "visibility",
        "whatif",
        "when",
        # Targets.
        "account",
        "address",
        "agent",
        "branch",
        "channel",
        "chat",
        "cwd",
        "workdir",
        "workingdirectory",
        "dest",
        "destination",
        "dir",
        "directory",
        "discussion",
        "email",
        "file",
        "folder",
        "id",
        "into",
        "key",
        "name",
        "page",
        "parent",
        "path",
        "post",
        "project",
        "recipient",
        "ref",
        "reply",
        "session",
        "target",
        "thread",
        "to",
        "uri",
        "url",
        "user",
        # Contents.
        "attachment",
        "body",
        "caption",
        "code",
        "command",
        "content",
        "data",
        "description",
        "diff",
        "heading",
        "image",
        "input",
        "instruction",
        "message",
        "new",
        "old",
        "patch",
        "payload",
        "prompt",
        "replacement",
        "script",
        "subject",
        "summary",
        "text",
        "title",
        "value",
    }
)
_NAME_WORDS = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
# The longest text an unknown field can hold and still read as a label of the
# call ("support wiring", "Check working directory") rather than content.
_LABEL_LENGTH = 80


def _closed_root_parameters(
    schema: Any, supplied: Any = None, *, matches: Callable[[Any], bool] | None = None
) -> tuple[str, ...] | None:
    """Return a Tool input schema's complete top-level parameter names.

    Model-facing schemas omit ``additionalProperties``, so a Tool's declared
    root properties are its complete parameter list: an omitted keyword closes
    the root like ``false``. A root composed with ``allOf`` (or a ``$ref``)
    declares its branches' properties too. An explicit open schema, an
    unconditional ``patternProperties`` or an unreadable branch keeps it open
    (``None``). Alternative patterns admit only matching supplied names.
    """
    if not isinstance(schema, Mapping):
        return None
    # This schema explicitly decides which fields successful branches cover.
    # Do not strip even seemingly inert inputs before that decision.
    if "unevaluatedProperties" in schema:
        return None
    fields = object_fields(
        schema, schema, matches=matches, supplied=supplied if isinstance(supplied, dict) else None
    )
    if fields is None or not fields.declared or fields.open:
        return None
    return tuple(fields.properties)


def _similar_name(key: str, candidates: list[str]) -> str | None:
    """Suggest a parameter for an unknown name; the suggestion is never applied."""
    containing = _contained_names(key, candidates)
    if len(containing) == 1:
        return containing[0]
    close = _typo_names(key, candidates)
    return close[0] if close else None


def _similar_names(key: str, candidates: list[str]) -> list[str]:
    """Return the parameters an unknown name contains or misspells."""
    return [*_contained_names(key, candidates), *_typo_names(key, candidates)]


def _contained_names(key: str, candidates: list[str]) -> list[str]:
    """Return the parameters that are a word of ``key`` (``path`` in ``file_path``)."""
    tokens = {token for token in re.split(r"[^a-z0-9]+", key.casefold()) if token}
    return [name for name in candidates if name.casefold() in tokens]


def _typo_names(key: str, candidates: list[str]) -> list[str]:
    """Return the names a typo away from ``key``, the closest first."""
    # A typo keeps the length; "country" is another word, not a misspelled "count".
    by_fold: dict[str, str] = {}
    for name in candidates:
        by_fold.setdefault(name.casefold(), name)
    return [
        by_fold[folded]
        for folded in difflib.get_close_matches(key.casefold(), list(by_fold), n=3, cutoff=0.75)
        if abs(len(by_fold[folded]) - len(key)) <= max(1, len(by_fold[folded]) // 4)
    ]


def _decisive(key: str) -> bool:
    """Return whether an unknown field's name reads as a switch, target or content."""
    words = [word.casefold() for word in _NAME_WORDS.findall(key)]
    compact = "".join(words)
    return compact in _DECISIVE_WORDS or any(
        word in _DECISIVE_WORDS or word.removesuffix("s") in _DECISIVE_WORDS for word in words
    )


def _label_value(value: Any) -> bool:
    """Return whether an unknown field's value reads as a label, not as content."""
    if isinstance(value, str):
        return "\n" not in value and len(value) <= _LABEL_LENGTH
    if isinstance(value, list):
        return all(not isinstance(item, (dict, list)) and _label_value(item) for item in value)
    return not isinstance(value, dict)

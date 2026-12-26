"""Shell environment variables, granted credentials and Agent Secret sources."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping
from typing import Any

from core.secrets.agent_secrets import (
    REFERENCE_PATTERN,
    SecretEnvironmentTargets,
    find_references,
    has_reference,
    unescape_references,
)

from ._shell_dialects import _call_error, _not_run

# A count, such as MAX_TOKENS=4096: these parts also name quantities.
_COUNTED_NAME_PARTS = frozenset({"TOKENS", "KEYS"})
_COUNT_MARKERS = frozenset({"MAX", "MIN", "COUNT", "LIMIT", "NUM"})
_COUNT = re.compile(r"\d{1,9}", re.ASCII)
_CREDENTIAL_NAME_PARTS = frozenset(
    {
        "KEY",
        "KEYS",
        "APIKEY",
        "TOKEN",
        "TOKENS",
        "SECRET",
        "SECRETS",
        "PASSWORD",
        "PASSWORDS",
        "PASSWD",
        "CREDENTIAL",
        "CREDENTIALS",
    }
)


def split_env_object(
    env: Mapping[str, Any] | None, granted: frozenset[str]
) -> tuple[dict[str, str], list[str], dict[str, str]]:
    """Split env into literals, names requested from the environment and Secret references.

    A granted credential named with an empty value or a reference to itself
    becomes a credential request; a value that is exactly a Secret reference
    (``{{secret:DB.password}}``) becomes that Secret's value; any credential
    value written in the call is refused, so a secret never travels through
    Tool arguments into a process.
    """
    variables: dict[str, str] = {}
    requested_names: list[str] = []
    secret_references: dict[str, str] = {}
    granted_slots: dict[str, str] = {}
    for key in sorted(granted):
        granted_slots.setdefault(environment_name(key), key)
    for name, raw in (env or {}).items():
        if not isinstance(name, str) or not name or "=" in name or "\x00" in name:
            raise ValueError(_not_run(f"env has an invalid variable name: {name!r}."))
        if name.upper().startswith("VBOT_"):
            raise ValueError(_not_run(f"env cannot set {name}; vBot sets VBOT_ variables itself."))
        if isinstance(raw, bool):
            value = json.dumps(raw)
        elif isinstance(raw, (str, int, float)):
            value = str(raw)
        else:
            raise ValueError(_not_run(f"env value for {name} must be a string."))
        if "\x00" in value:
            raise ValueError(
                _not_run(
                    f"env value for {name} contains a NUL character, which an environment "
                    "variable cannot hold. Pass the value without NUL characters; for binary "
                    "data, write it to a file in the command and pass the file's path in env "
                    "instead."
                )
            )
        if REFERENCE_PATTERN.fullmatch(value.strip()):
            secret_references[name] = value.strip()
            continue
        if has_reference(value):
            raise ValueError(_secret_in_text_message(f"env value for {name}"))
        granted_name = name if name in granted else granted_slots.get(environment_name(name))
        if _references(value, name) or (value == "" and granted_name is not None):
            requested_names.append(granted_name or name)
            continue
        if granted_name is not None or _holds_credential(name, value):
            raise ValueError(_literal_credential_message(granted_name or name, granted))
        if environment_name(name) == "PATH" and _PATH_REFERENCE.search(environment_name(value)):
            raise ValueError(
                _not_run(
                    "env takes a literal PATH. To extend the existing PATH, set it inside command."
                )
            )
        variables[name] = unescape_references(value)
    return variables, requested_names, secret_references


def _secret_in_text_message(place: str) -> str:
    return _not_run(
        f"{place} contains a Secret reference, and vBot puts Secret values only into a "
        'command environment. Pass the Secret name in env_keys (env_keys: ["NAME"]) and use '
        "its variable in the command, or set an env variable to the reference alone "
        '(env: {"VARIABLE": "{{secret:NAME.field}}"}).'
    )


def environment_name(name: str) -> str:
    """Names identify the same environment slot regardless of case only on Windows."""
    return name.upper() if sys.platform == "win32" else name


_PATH_REFERENCE = re.compile(
    r"(?:^|[:;])(?:\$PATH|\$\{PATH\}|\$(?i:env):PATH|\$\{(?i:env):PATH\}|%PATH%)(?=$|[:;/\\])"
)


def _references(value: str, name: str) -> bool:
    forms = {f"${name}", f"${{{name}}}", f"$env:{name}", f"${{env:{name}}}", f"%{name}%"}
    return environment_name(value.strip()) in {environment_name(form) for form in forms}


def _holds_credential(name: str, value: str) -> bool:
    """Whether env names a credential; ``MAX_TOKENS`` with a plain number is a setting."""
    words = set(re.split(r"[_\-.]+", name.upper()))
    parts = _CREDENTIAL_NAME_PARTS & words
    return bool(parts) and not (
        parts <= _COUNTED_NAME_PARTS and words & _COUNT_MARKERS and _COUNT.fullmatch(value)
    )


def _literal_credential_message(name: str, granted: frozenset[str]) -> str:
    message = (
        f"env sets {name} to a value written in the call, and vBot does not pass credential "
        "values written in Tool calls."
    )
    if name in granted:
        return _not_run(
            f'{message} {name} is a granted credential: pass env_keys: ["{name}"] and leave '
            "it out of env."
        )
    available = (
        f"Granted credentials for env_keys: {', '.join(sorted(granted))}."
        if granted
        else "No credentials are granted to this Agent; ask the user if the command needs one."
    )
    return _not_run(
        f"{message} {available} If {name} is not a secret, set it inside the command instead."
    )


def unknown_env_keys_message(names: list[str], granted: frozenset[str]) -> str:
    """Name the env_keys that are neither granted nor set in the command environment."""
    listed = ", ".join(names)
    subject = f"env_keys names {listed}, which {'is' if len(names) == 1 else 'are'}"
    if granted:
        return _not_run(
            f"{subject} not granted to this Agent. Granted credentials: "
            f"{', '.join(sorted(granted))}. Call again with only those names, or omit env_keys."
        )
    return _not_run(
        f"{subject} not granted to this Agent, and no credentials are granted. Omit env_keys; "
        "if the command needs a credential, ask the user to grant it."
    )


def inherited_env_keys_note(names: list[str]) -> str:
    listed = ", ".join(names)
    verb = "is" if len(names) == 1 else "are"
    return (
        f"{listed} {verb} not a granted credential, so the command sees the value it "
        "inherits; env_keys is only for granted credentials."
    )


def _check_env_sources(
    variables: Mapping[str, str],
    environment_keys: list[str],
    references: Mapping[str, str],
    secret_keys: list[str],
    targets: SecretEnvironmentTargets,
) -> None:
    """Overlapping assignments must identify the same source without reading Secret values."""
    seen: dict[str, tuple[str, str]] = {}

    def claim(name: str, kind: str, label: str) -> None:
        key = environment_name(name)
        source = (kind, label)
        if seen.setdefault(key, source) != source:
            raise _call_error(
                f"more than one source sets {name}. Choose one source for this variable "
                "in env and env_keys."
            )

    for name, literal in variables.items():
        claim(name, "literal", literal)
    for name in environment_keys:
        claim(name, "environment", name)
    for name, reference in references.items():
        ref = find_references(reference)[0]
        fields = targets.get(ref.name, {})
        label = next(
            (labels[0] for labels in fields.values() if ref.text_name in labels), ref.text_name
        )
        claim(name, "secret", label)
    for key in secret_keys:
        for name, labels in targets[key.upper()].items():
            claim(name, "secret", labels[0])

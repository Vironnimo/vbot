"""Conservative, offline recognition of complete API keys in human input.

The same rule data drives browser storage protection. These are format checks,
not credential verification; unfamiliar formats and ordinary assignments remain
literal text. Prefix detection is only for keeping unfinished drafts off disk.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DetectedApiKey:
    start: int
    end: int
    value: str
    name: str
    provider: str


_SPEC = json.loads(Path(__file__).with_name("api_key_rules.json").read_text(encoding="utf-8"))
_TOKEN = _SPEC["token_characters"]


def _prefix_expression(prefixes: list[str]) -> str:
    if not prefixes or any(not prefix for prefix in prefixes):
        raise ValueError("API key rules require nonempty literal prefixes")
    return "(?:" + "|".join(re.escape(prefix) for prefix in prefixes) + ")"


_RULES = tuple(
    (
        re.compile(
            rf"(?<![{_TOKEN}]){_prefix_expression(rule['prefixes'])}(?:{rule['body']})(?![{_TOKEN}])"
        ),
        re.compile(rf"{_prefix_expression(rule['prefixes'])}(?:{rule['body']})"),
        frozenset(rule["prefixes"]),
        rule["name"],
        rule["provider"],
    )
    for rule in _SPEC["rules"]
)
_LITERALS = list(dict.fromkeys(prefix for rule in _SPEC["rules"] for prefix in rule["prefixes"]))
_PREFIXES = re.compile(rf"(?<![{_TOKEN}]){_prefix_expression(_LITERALS)}")
_GROWING_KEY = re.compile(rf"{_PREFIXES.pattern}[{_TOKEN}]*\Z")


def _has_prefix(text: str) -> bool:
    # Every complete rule is constructed with one of these literal prefixes.
    return any(prefix in text for prefix in _LITERALS)


def complete_output_prefix(text: str) -> str:
    """Hold back a possible API key at the open end of a live output snapshot.

    A final Tool Result still goes through complete detection unchanged. Live
    output must wait for a delimiter before capturing a variable-length key.
    """
    match = _GROWING_KEY.search(text) if _has_prefix(text) else None
    return text if match is None else text[: match.start()]


def detect_api_keys(text: str, *, terminal: bool = False) -> list[DetectedApiKey]:
    """Return complete recognized values in text order, with exact source spans."""
    present = {prefix for prefix in _LITERALS if prefix in text}
    if not present:
        return []
    found = []
    for strict, embedded, prefixes, name, provider in _RULES:
        pattern = embedded if terminal else strict
        if present.isdisjoint(prefixes):
            continue
        for match in pattern.finditer(text):
            body = match.group(1)
            # Obvious repeated placeholder bodies are not credentials to capture.
            if _entropy(body) < _SPEC["minimum_entropy"]:
                continue
            found.append(DetectedApiKey(match.start(), match.end(), match.group(), name, provider))
    return sorted(found, key=lambda item: item.start)


def contains_potential_api_key(text: str) -> bool:
    """Whether a draft has a key prefix, even before its value is complete.

    Never use this more cautious predicate to change submitted message content.
    """
    return _has_prefix(text) and _PREFIXES.search(text) is not None


def _entropy(value: str) -> float:
    size = len(value)
    return -sum((count / size) * math.log2(count / size) for count in Counter(value).values())

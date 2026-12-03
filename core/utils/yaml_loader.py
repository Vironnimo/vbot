"""Safe YAML parsing with Python-compatible diagnostics and optional mapping validation.

Import this module only at a YAML read: server startup also loads the modules
that advertise Skills, source adapters and file Tools.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import cache
from typing import Any, cast

import yaml

# SafeConstructor also raises ordinary value errors for invalid tagged scalars
# (for example a date outside the calendar or an unparseable !!timestamp).
YAML_PARSE_ERRORS = (
    yaml.YAMLError,
    ValueError,
    TypeError,
    AttributeError,
    OverflowError,
)
YAML_READ_ERRORS = (*YAML_PARSE_ERRORS, RecursionError)

_LibyamlEventLoader: type | None = None
if yaml.__with_libyaml__:

    class _LibyamlEventLoader(  # type: ignore[no-redef]
        yaml.composer.Composer,
        yaml.cyaml.CParser,
        yaml.constructor.SafeConstructor,
        yaml.resolver.Resolver,
    ):
        """``yaml.SafeLoader`` with libyaml's scanner and parser.

        Only reading the events moves to C: composing and constructing stay
        PyYAML's Python code, so nesting still ends in ``RecursionError`` at the
        same depth and the constructed values are the same.
        """

        def __init__(self, stream: str) -> None:
            yaml.cyaml.CParser.__init__(self, stream)
            yaml.composer.Composer.__init__(self)
            yaml.constructor.SafeConstructor.__init__(self)
            yaml.resolver.Resolver.__init__(self)


# libyaml accepts some front matter the pure-Python scanner rejects, or reads
# it differently: tabs as separators, a byte order mark after the start, tags,
# a comment right after a block scalar header, and ``?`` in flow collections.
# Such text goes straight to the pure-Python loader, which stays the reference.
_PURE_LOADER_TEXT = re.compile(r"[\t﻿]|(?:^|[\s\[\]{},:?-])!|[|>][-+0-9]*#")


def load_yaml(
    text: str, *, mapping: Callable[[list[tuple[Any, Any]]], dict[str, Any]] | None = None
) -> Any:
    """``yaml.safe_load`` with the same results, several times faster where it can be.

    The pure-Python loader decides every document the libyaml reader is not
    known to read alike, and every document libyaml fails on.
    """
    if _LibyamlEventLoader is not None and not (
        _PURE_LOADER_TEXT.search(text) or ("?" in text and ("[" in text or "{" in text))
    ):
        try:
            return yaml.load(text, Loader=_loader(_LibyamlEventLoader, mapping))
        except Exception:
            pass  # The pure-Python loader below decides how this document fails.
    return yaml.load(text, Loader=_loader(yaml.SafeLoader, mapping))


@cache
def _loader(
    base: type,
    mapping: Callable[[list[tuple[Any, Any]]], dict[str, Any]] | None,
) -> type:
    if mapping is None:
        return base
    # Each strict schema gets its own constructor table, leaving ordinary YAML intact.
    loader = type("MappingLoader", (base,), {})
    cast(Any, loader).add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
        lambda reader, node: mapping(reader.construct_pairs(node, deep=True)),
    )
    return loader

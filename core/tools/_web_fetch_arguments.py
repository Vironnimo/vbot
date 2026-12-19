"""Interpret web_fetch arguments, including the shapes other harnesses use.

Everything here runs before validation: field aliases, URL cleanup, URLs
named inside a prompt, ``next`` objects copied from a result, and the legacy
output switches. A value either has one clear meaning or the call is rejected
with the reason; nothing is guessed.
"""

from __future__ import annotations

import contextlib
import json
import re
from typing import Any

from core.tools._argument_repair import json_argument_decoder
from core.tools._web_fetch_find import MAX_FIND_TERMS
from core.tools._web_fetch_pages import REF_IN_TEXT
from core.tools.call_syntax import SpellingAliases, normalize_call_arguments, spelling
from core.tools.contracts import ToolContract, ToolContractError
from core.utils.surrogates import without_lone_surrogates

MAX_URLS = 5
_MAX_URL_CHARS = 8192
EMPTY_FIND = "Pass one or more non-empty search terms, or omit find to read the page."
OUTPUTS = ("markdown", "text", "raw")

_MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\((\S+?)\)")
_HAS_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*://", re.I)
_BROKEN_WEB_SCHEME = re.compile(r"(https?):/*(?=[^/])", re.I)
_HOST_START = re.compile(
    r"(?:(?:[a-z0-9-]+\.)+[a-z]{2,63}|localhost|\d{1,3}(?:\.\d{1,3}){3})(?::\d+)?(?:[/?#]|$)",
    re.I,
)
_WEB_URL = re.compile(r"https?://\S+", re.I)
_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"'`]+", re.I)
_WRAPPERS = {("<", ">"), ('"', '"'), ("'", "'"), ("`", "`")}
_OUTPUT_VALUES = {
    **dict.fromkeys(("markdown", "md"), "markdown"),
    **dict.fromkeys(("text", "txt", "plain", "plaintext"), "text"),
    **dict.fromkeys(("raw", "html", "rawhtml", "source"), "raw"),
}
_NEXT_KEYS = frozenset({"next", "nextpage", "nextcall", "more"})
_CONTINUATION_PREFIX = re.compile(
    r"(?:[0-9]+ more characters\. Continue with |More matches\. Continue with |Read on with "
    r"|Continue each search from its first unshown match:\n)(?=\{)"
)


# Names other fetch Tools and Agents use for the same fields.
FIELD_ALIASES = SpellingAliases(
    {
        "url": (
            "uri",
            "link",
            "href",
            "address",
            "website",
            "webpage",
            "page_url",
            "target_url",
            "source_url",
            "site_url",
            "fetch_url",
        ),
        "urls": ("links", "uris", "hrefs", "url_list", "addresses"),
        "ref": ("reference", "page_ref", "ref_id", "cursor", "continuation", "saved_page"),
        "find": (
            "search",
            "search_text",
            "find_text",
            "search_for",
            "look_for",
            "keyword",
            "keywords",
            "search_terms",
            "text_to_find",
        ),
        "prompt": ("question", "query", "instruction", "instructions", "task", "objective"),
        "max_chars": (
            "max_length",
            "length",
            "limit",
            "max_characters",
            "char_limit",
            "characters",
            "max_content_length",
            "context_max_characters",
        ),
        "output": (
            "format",
            "output_format",
            "extract_mode",
            "return_format",
            "content_format",
        ),
        "offset": ("start", "start_index", "start_char", "position"),
    }
)


class ScalarFind(str):
    """A single string supplied for find, as distinct from a list containing that string."""

    def encoded_terms(self) -> list[str] | None:
        if not self.lstrip().startswith("["):
            return None
        try:
            terms = json.loads(self)
        except ValueError, RecursionError:
            return None
        if (
            isinstance(terms, list)
            and 1 <= len(terms) <= MAX_FIND_TERMS
            and all(isinstance(term, str) and term.strip() for term in terms)
            and without_lone_surrogates(terms) is terms
        ):
            return terms
        return None


def _find_input(value: Any) -> Any:
    if isinstance(value, str):
        return [ScalarFind(value)]
    if isinstance(value, list) and (
        not value or any(not isinstance(term, str) or not term.strip() for term in value)
    ):
        raise ToolContractError(EMPTY_FIND)
    return value


def clean_url(value: Any) -> Any:
    """Return the address a copied URL clearly means, or the value unchanged."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    link = _MARKDOWN_LINK.fullmatch(text)
    if link is not None:
        text = link[1]
    while len(text) >= 2 and (text[0], text[-1]) in _WRAPPERS:
        text = text[1:-1].strip()
    if text.startswith("//"):
        return "https:" + text
    if _HAS_SCHEME.match(text):
        return text
    broken = _BROKEN_WEB_SCHEME.match(text)
    if broken is not None:
        return f"{broken[1].lower()}://{text[broken.end() :]}"
    if _HOST_START.match(text):
        return "https://" + text
    return text


def urls_in_text(text: str) -> list[str]:
    """Return the http(s) URLs a prose prompt names, in order."""
    found = []
    for match in _URL_IN_TEXT.finditer(text):
        url = match[0]
        while url and url[-1] in ".,;:!?":
            url = url[:-1]
        for opening, closing in (("(", ")"), ("[", "]")):
            while url.endswith(closing) and url.count(opening) < url.count(closing):
                url = url[:-1]
        if url:
            found.append(url)
    return list(dict.fromkeys(found))


def _clean_urls(value: Any) -> Any:
    if isinstance(value, list):
        return [clean_url(item) for item in value]
    return clean_url(value)


def _clean_ref(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    text = value.strip()
    while len(text) >= 2 and (text[0], text[-1]) in _WRAPPERS:
        text = text[1:-1].strip()
    if text.startswith("[ref ") and text.endswith("]"):
        ref = text[5:-1].strip()
        if REF_IN_TEXT.fullmatch(ref):
            return ref
    return text


def _output_value(value: Any) -> Any:
    return _OUTPUT_VALUES.get(spelling(value), value) if isinstance(value, str) else value


def _copied_continuation(text: str) -> Any:
    """Recover the complete call in a result's continuation, including its search."""
    text = text.strip()
    prefix = _CONTINUATION_PREFIX.match(text)
    if prefix is None and not text.startswith("{"):
        ref = _clean_ref(text)
        return {"ref": ref} if REF_IN_TEXT.fullmatch(ref) else None
    try:
        decoder = json_argument_decoder(allow_equal_duplicates=True)
        call, end = decoder.raw_decode(text, prefix.end() if prefix else 0)
    except ToolContractError:
        raise
    except ValueError:
        return None
    if not isinstance(call, dict) or set(call) not in ({"ref"}, {"ref", "find"}):
        return None
    rest = text[end:].strip()
    if rest in {"", "."}:
        return call
    base_ref = str(call.get("ref", "")).partition(".")[0]
    example = json.dumps({"ref": base_ref, "find": "..."})
    if rest == f", or search the page with {example}.":
        return call
    raise ToolContractError(
        "Pass one complete continuation call from the result, including find when shown."
    )


def _is_continuation(key: str, value: Any) -> bool:
    if spelling(key) in _NEXT_KEYS:
        return True
    if FIELD_ALIASES.get(key, spelling(key)) != "ref":
        return False
    if isinstance(value, str):
        text = value.lstrip()
        return text.startswith("{") or _CONTINUATION_PREFIX.match(text) is not None
    return isinstance(value, dict)


def _lift_next(arguments: dict[str, Any]) -> dict[str, Any]:
    """Accept the continuation object of a result as the call's own fields."""
    keys = [key for key, value in arguments.items() if _is_continuation(key, value)]
    lifted = {key: value for key, value in arguments.items() if key not in keys}
    sources = {key: (key, value) for key, value in lifted.items()}
    for key in keys:
        value = arguments[key]
        if isinstance(value, str):
            value = _copied_continuation(value)
        if not isinstance(value, dict) or {
            FIELD_ALIASES.get(name, spelling(name)) for name in value
        } not in ({"ref"}, {"ref", "find"}):
            raise ToolContractError(
                f"Pass one saved-page continuation from the result as {key}, "
                "including its ref and any find terms."
            )
        for inner_key, inner in value.items():
            if FIELD_ALIASES.get(inner_key, spelling(inner_key)) == "ref" and (
                not isinstance(inner, str) or not REF_IN_TEXT.fullmatch(_clean_ref(inner))
            ):
                raise ToolContractError(
                    f"Pass the saved-page ref from the result as {key}, "
                    "including its view and position."
                )
            if inner_key in lifted and lifted[inner_key] != inner:
                raise ToolContractError.conflicting_values(
                    inner_key,
                    sources[inner_key],
                    (f"{key}.{inner_key}", inner),
                    tool_name="web_fetch",
                )
            lifted[inner_key] = inner
            sources.setdefault(inner_key, (f"{key}.{inner_key}", inner))
    return lifted


def _checked_urls(value: Any, field: str) -> list[str]:
    """Keep the caller's field and position before blank and duplicate URLs disappear."""
    items = value if isinstance(value, list) else [value]
    for index, url in enumerate(items, start=1):
        if not isinstance(url, str):
            raise ToolContractError("url must be a URL string, or urls a list of URL strings.")
        if len(url) > _MAX_URL_CHARS:
            target = f"Entry {index} in {field}" if isinstance(value, list) else field
            raise ToolContractError(
                f"{target} has {len(url)} characters. "
                f"Use a URL of at most {_MAX_URL_CHARS} characters."
            )
    return items


def _settle_targets(arguments: dict[str, Any]) -> None:
    """Resolve url, urls, a URL passed as ref, or URLs named in a prompt."""
    urls: list[str] = []
    for key in ("url", "urls"):
        if key in arguments:
            urls.extend(_checked_urls(arguments.pop(key), key))
    ref = arguments.get("ref")
    if isinstance(ref, str) and _WEB_URL.fullmatch(ref):
        del arguments["ref"]
        urls.extend(_checked_urls(ref, "ref"))
    urls = list(dict.fromkeys(url for url in urls if url.strip()))
    if not urls and "ref" not in arguments and isinstance(arguments.get("prompt"), str):
        urls = _checked_urls(urls_in_text(arguments["prompt"]), "prompt")
    if len(urls) > MAX_URLS:
        raise ToolContractError(
            f"web_fetch reads at most {MAX_URLS} URLs per call; received {len(urls)}. "
            f"Split them across calls of up to {MAX_URLS} URLs each."
        )
    if len(urls) == 1:
        arguments["url"] = urls[0]
    elif urls:
        arguments["urls"] = urls


def _settle_output(arguments: dict[str, Any]) -> None:
    """Intersect the legacy raw/include_links switches with output."""
    raw_present = "raw" in arguments
    links_present = "include_links" in arguments
    raw = arguments.pop("raw", None)
    links = arguments.pop("include_links", None)
    if raw_present and not isinstance(raw, bool):
        raise ToolContractError(
            "raw must indicate true or false; use output to select markdown, text, or raw."
        )
    if links_present and not isinstance(links, bool):
        raise ToolContractError(
            "include_links must indicate true or false; use output markdown or text."
        )
    output = arguments.get("output")
    if "output" in arguments and output not in OUTPUTS:
        raise ToolContractError("output must be markdown, text, or raw.")
    # Raw HTML preserves links; it cannot also promise link-target removal.
    modes = set(OUTPUTS)
    if output is not None:
        modes.intersection_update({output})
    if raw_present:
        modes.intersection_update({"raw"} if raw else {"markdown", "text"})
    if links_present:
        modes.intersection_update({"markdown", "raw"} if links else {"text"})
    if not modes:
        raise ToolContractError(
            "raw, include_links, and output conflict; provide one consistent output choice."
        )
    if raw_present or links_present or output is not None:
        arguments["output"] = next(mode for mode in OUTPUTS if mode in modes)


def normalize_web_fetch_arguments(contract: ToolContract, arguments: Any) -> Any:
    """Repair one web_fetch call into its canonical fields."""
    if isinstance(arguments, str):
        # The shared repair reports an unreadable argument object.
        with contextlib.suppress(ValueError):
            arguments = json.loads(arguments)
    if isinstance(arguments, dict):
        arguments = _lift_next(arguments)
    find_inputs: list[Any] = []

    def normalize_find(value: Any) -> Any:
        find_inputs.append(value)
        return _find_input(value)

    repaired = normalize_call_arguments(
        contract,
        arguments,
        enum_fields=("scope",),
        field_aliases=FIELD_ALIASES,
        empty_as_omitted=("ref", "find", "prompt", "output", "scope"),
        field_normalizers={
            "url": _clean_urls,
            "urls": _clean_urls,
            "ref": _clean_ref,
            "find": normalize_find,
            "output": _output_value,
        },
    )
    if not isinstance(repaired, dict):
        return repaired
    # Shared alias repair accepts equal JSON values. Here a scalar can also
    # mean several terms, while the same text in an explicit list is one term.
    if any(isinstance(value, list) for value in find_inputs) and any(
        isinstance(value, str) and ScalarFind(value).encoded_terms() for value in find_inputs
    ):
        raise ToolContractError(
            "find gives both a JSON-encoded search list and a literal search for its text. "
            "Pass find once as a list of the terms you want to search for."
        )
    _settle_targets(repaired)
    _settle_output(repaired)
    return repaired

"""web_fetch saved pages: bounded parts, continuations and search without fetching
again, and refs owned by one Agent in one Session for a limited time."""

import json
import re
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from core.storage.temp_files import artifact_owner
from core.tools import _web_fetch_pages as pages
from core.tools.contracts import ToolContractError
from core.utils.tokens import estimate_json_tokens, estimate_tokens
from tests.core.tools.web_fetch_test_support import (
    fetch,
    install_http_get,
    make_context,
    make_result,
    web_fetch_registry,
)
from tests.core.tools.web_fetch_test_support import stub_dns_resolution as stub_dns_resolution
from tests.core.tools.web_fetch_test_support import stub_http_session as stub_http_session


def continuation(data):
    """The follow-up call a result's more line offers first."""
    match = re.search(r"Continue with (\{.*?\})[,.]", data["more"])
    assert match is not None, data["more"]
    return json.loads(match[1])


def read_on_calls(content):
    """The read-on calls that end the passages of a find result."""
    return [json.loads(call) for call in re.findall(r"^Read on with (\{.*\})$", content, re.M)]


def shown_range(data):
    match = re.fullmatch(r"characters (\d+)-(\d+) of (\d+)(?: of the whole page)?", data["shown"])
    assert match is not None, data["shown"]
    return int(match[1]), int(match[2]), int(match[3])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "factor",
    [
        pytest.param(None, id="uncalibrated"),
        # The calling Model counts twice the shared estimate, so parts hold half.
        pytest.param(2.0, id="calibrated-model"),
    ],
)
async def test_continuations_recover_all_unicode_text_with_one_fetch(tmp_path, monkeypatch, factor):
    body = "日本語 🧭 café\n" * 2500 + "THE END"
    calls = []

    def respond(url):
        calls.append(url)
        return make_result(text=body, headers={"content-type": "text/plain"}, url=url)

    install_http_get(monkeypatch, respond)
    calibration = {} if factor is None else {"input_estimate_factor": {"p/model": factor}.get}
    tool = web_fetch_registry(**calibration)
    context = replace(make_context(tmp_path), agent_model="p/model")
    max_tokens = pages.MAX_CONTENT_TOKENS / (factor or 1.0)
    response = await tool.dispatch(context, {"url": "https://example.com/long"})
    parts = []
    while True:
        data = response["data"]
        assert response["ok"] and estimate_tokens(data["content"])[0] <= max_tokens
        assert estimate_json_tokens(response)[0] < 4500
        start, end, total = shown_range(data)
        assert start == sum(map(len, parts)) + 1
        assert end - start + 1 == len(data["content"]) and total == len(body)
        parts.append(data["content"])
        if "more" not in data:
            break
        if len(data["content"]) < pages.DEFAULT_MAX_CHARS:
            assert data.get("note")
        assert data["more"].startswith(f"{total - end} more characters. Continue with ")
        assert f'search the page with {{"ref": "{data["ref"]}", "find": "..."}}' in data["more"]
        follow_up = continuation(data)
        assert set(follow_up) == {"ref"}
        # A copied continuation object under "next" is accepted as the call itself.
        response = await tool.dispatch(context, {"next": follow_up})
    assert "".join(parts) == body
    python = replace(context, programmatic=True)
    full = (await tool.dispatch(python, {"ref": data["ref"]}))["data"]
    assert full["content"] == body and "more" not in full
    selected = await tool.dispatch(python, {"ref": data["ref"], "offset": 3, "max_chars": 7})
    assert selected["data"]["content"] == body[3:10]
    assert continuation(selected["data"]) == {"ref": data["ref"] + ".m.10"}
    assert len(calls) == 1 and len(parts) > 1


@pytest.mark.asyncio
async def test_find_searches_full_page_and_match_reference_reads_more(tmp_path, monkeypatch):
    html = (
        "<main>Short article</main><footer>"
        + "Policy details. " * 2500
        + "ZEBRA42 license"
        + " Terms apply." * 200
        + "</footer>"
    )
    install_http_get(monkeypatch, lambda url: make_result(text=html, url=url))
    tool, context = web_fetch_registry(), make_context(tmp_path)
    first = await tool.dispatch(context, {"url": "https://example.com/"})
    assert first["data"]["content"] == "Short article"
    assert "Only the main content" in first["data"]["note"]
    monkeypatch.setattr(
        "core.tools._public_http._http_get",
        AsyncMock(side_effect=AssertionError("ref must not fetch")),
    )
    whole = await tool.dispatch(context, {"ref": first["data"]["ref"], "scope": "page"})
    assert "Policy details" in whole["data"]["content"]
    assert "Only the main content" not in whole["data"].get("note", "")
    found = await tool.dispatch(context, {"ref": first["data"]["ref"], "find": "zebra42"})
    passage, _, _ = found["data"]["content"].partition("\nRead on with ")
    assert "ZEBRA42 license" in passage
    # The passage's read-on call continues the page right where the passage stopped.
    (read_on,) = read_on_calls(found["data"]["content"])
    following = await tool.dispatch(context, read_on)
    assert "ZEBRA42" not in following["data"]["content"]
    assert "ZEBRA42 license" + " Terms apply." * 200 in passage + following["data"]["content"]
    # The ref copied with the main content's letter names the call that reads on
    # (an Agent sent .m. for a passage's .p. ref, 2026-10-13).
    slipped = await tool.dispatch(context, {"ref": read_on["ref"].replace(".p.", ".m.")})
    assert slipped["error"]["code"] == "invalid_arguments"
    assert json.dumps(read_on) in slipped["error"]["message"]


@pytest.mark.asyncio
async def test_find_in_code_shows_nearby_matches_once_and_reads_on_after_each_passage(
    tmp_path, monkeypatch
):
    lines = [f"int line{i:03d} = {i};" for i in range(400)]
    for i in (100, 103, 110, 300):
        lines[i] += " /* needle */"
    install_http_get(
        monkeypatch,
        lambda url: make_result(text="\n".join(lines), headers={"content-type": "text/plain"}),
    )
    tool, context = web_fetch_registry(), make_context(tmp_path)

    found = await tool.dispatch(context, {"url": "https://example.com/a.c", "find": "needle"})

    data = found["data"]
    # Matches a few lines apart share one passage; no line is shown twice.
    assert data["shown"].startswith("2 passages")
    shown = [line for line in data["content"].split("\n") if line.startswith("int ")]
    assert len(shown) == len(set(shown)) and lines[110] in shown and lines[300] in shown
    # Each passage ends with the call that reads on from the next whole line.
    for call in read_on_calls(data["content"]):
        following = await tool.dispatch(context, call)
        assert following["data"]["content"].split("\n")[0] in lines
    # A plain text page has no navigation or footers to name when nothing matches.
    missing = await tool.dispatch(context, {"ref": data["ref"], "find": "absent"})
    assert "navigation" not in missing["data"]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("repeated", [False, True], ids=["single-match", "next-match-is-cut"])
async def test_tight_find_budget_keeps_the_match_and_the_read_on_call(
    tmp_path, monkeypatch, repeated
):
    needle = "identifier" * 18
    body = "prefix " * 12 + needle + " suffix" * 50
    if repeated:
        body = body.replace(needle, needle + " " + needle)
    install_http_get(
        monkeypatch,
        lambda url: make_result(text=body, headers={"content-type": "text/plain"}, url=url),
    )
    tool, context = web_fetch_registry(), make_context(tmp_path)

    found = await tool.dispatch(
        context, {"url": "https://example.com/", "find": needle, "max_chars": 200}
    )

    assert found["ok"]
    passage = found["data"]["content"]
    assert needle in passage and len(passage) <= 200
    (read_on,) = read_on_calls(found["data"]["more"])
    following = await tool.dispatch(context, read_on)
    assert passage + following["data"]["content"] == body[body.index(passage) :]
    if repeated:
        resumed = await tool.dispatch(context, continuation(found["data"]))
        assert resumed["data"]["content"].startswith(needle)


@pytest.mark.asyncio
async def test_find_terms_shares_overlapping_excerpts_and_resumes_at_first_omission(
    tmp_path, monkeypatch
):
    html = (
        "<main><p>Cost <b>per</b> day and sales tax.</p>"
        + "".join(f"<p>Sales tax on service {i}.</p>" for i in range(120))
        + '<p>Literal ["cost","tax"]</p></main><footer>Rare footer clause.</footer>'
    )
    install_http_get(monkeypatch, lambda url: make_result(text=html, url=url))
    tool, context = web_fetch_registry(), make_context(tmp_path)
    args = {
        "url": "https://example.com/",
        "find": ["rare footer", "COST per day", "sales tax", "missing"],
        "max_chars": 200,
    }
    result = await tool.dispatch(context, args)
    data = result["data"]
    assert result["ok"] and len(data["content"]) <= 200
    assert data["content"].count("Cost **per** day and sales tax.") == 1
    assert "Rare footer clause." in data["content"]
    assert '"missing": no match' in data["shown"]

    monkeypatch.setattr(
        "core.tools._public_http._http_get",
        AsyncMock(side_effect=AssertionError("unexpected fetch")),
    )
    assert '"COST per day": 1 of 1' in data["shown"]
    assert '"rare footer": 1 of 1' in data["shown"]
    visible = data["content"].lower().count("sales tax")
    assert 0 < visible < 121
    assert f'"sales tax": {visible} of 121' in data["shown"]
    [resume] = [json.loads(line) for line in data["more"].splitlines() if line.startswith("{")]
    assert resume["find"] == "sales tax"
    read = await tool.dispatch(context, {"ref": resume["ref"]})
    assert read["data"]["content"].startswith(f"Sales tax on service {visible - 1}.")
    remaining = await tool.dispatch(context, resume)
    assert f"Sales tax on service {visible - 1}." in remaining["data"]["content"]

    # An offset applies to every term, so a term before that position is absent.
    tail = await tool.dispatch(
        context, {"ref": data["ref"] + ".p.100", "find": ["cost per day", "rare footer"]}
    )
    assert '"cost per day": no match' in tail["data"]["shown"]
    assert "Rare footer clause." in tail["data"]["content"]

    # JSON-looking source sent as the old scalar still searches for the literal.
    literal = await tool.dispatch(context, {"ref": data["ref"], "find": '["cost","tax"]'})
    assert 'Literal ["cost","tax"]' in literal["data"]["content"]
    assert "note" not in literal["data"]
    encoded = json.dumps(args["find"])
    recovered = await tool.dispatch(
        context, {"ref": data["ref"], "find": encoded, "max_chars": 200}
    )
    assert recovered["data"]["shown"] == data["shown"]
    assert recovered["data"]["content"] == data["content"]
    assert recovered["data"]["more"] == data["more"]
    assert recovered["data"]["note"]
    for aliases in ({"find": encoded, "search": [encoded]}, {"search": [encoded], "find": encoded}):
        with pytest.raises(ToolContractError):
            await tool.dispatch(context, {"ref": data["ref"], **aliases})
    for term in ([encoded], '["rare footer", false]', json.dumps(["rare footer"] * 13)):
        exact = await tool.dispatch(context, {"ref": data["ref"], "find": term})
        assert "shown" not in exact["data"] and "note" not in exact["data"]
    # Only the individual terms count toward their length limit.
    long_list = json.dumps(["rare footer", "x" * 195])
    long_result = await tool.dispatch(context, {"ref": data["ref"], "find": long_list})
    assert '"rare footer": 1 of 1' in long_result["data"]["shown"]
    misses = ["no such phrase", "also absent"]
    absent = await tool.dispatch(context, {"ref": data["ref"], "find": misses})
    assert absent["ok"] and all(term in absent["data"]["content"] for term in misses)
    assert "no match" in absent["data"]["content"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(("common", "factor"), [(2, 1), (20, 1), (20, 4)])
async def test_multi_term_budget_keeps_matches_fairly_and_reports_every_omission(
    tmp_path, monkeypatch, common, factor
):
    counts = {"Tara": common, "Vera": common, "Mira": 2, "Nova": 2}
    gap = " filler" * 260
    body = gap.join(f"{term}{i:02}" for term, count in counts.items() for i in range(count))
    network = AsyncMock(return_value=make_result(text=body, headers={"content-type": "text/plain"}))
    monkeypatch.setattr("core.tools._public_http._http_get", network)
    tool = web_fetch_registry(input_estimate_factor=lambda _: factor)
    context = replace(make_context(tmp_path), agent_model="p/model")
    result = await tool.dispatch(context, {"url": "https://example.com/", "find": list(counts)})
    data = result["data"]

    assert len(data["content"]) <= pages.DEFAULT_MAX_CHARS
    assert estimate_tokens(data["content"])[0] <= pages.MAX_CONTENT_TOKENS / factor
    calls = [json.loads(line) for line in data.get("more", "").splitlines() if line.startswith("{")]
    if len(calls) > 1:
        with pytest.raises(ToolContractError):
            await tool.dispatch(context, {"more": data["more"]})
    follow_ups = {call["find"]: call for call in calls}
    visible = {}
    for term, count in counts.items():
        markers = re.findall(term + r"\d\d", data["content"])
        visible[term] = len(markers)
        assert markers == [f"{term}{i:02}" for i in range(len(markers))]
        assert f'"{term}": {len(markers)} of {count}' in data["shown"]
        assert (term in follow_ups) == (len(markers) < count)
        if term in follow_ups:
            remaining = await tool.dispatch(context, follow_ups[term])
            assert f"{term}{len(markers):02}" in remaining["data"]["content"]
    if common == 2:
        assert visible == counts and "more" not in data
    else:
        assert follow_ups and min(visible.values()) > 0
        assert abs(visible["Tara"] - visible["Vera"]) <= 1
        assert min(visible["Mira"], visible["Nova"]) >= min(2, max(visible.values()) - 1)
    network.assert_awaited_once()


_ELEMENT_PAGE = """<main>
<p><b>Iron</b> is a <a href="/wiki/Element">chemical element</a>; it has symbol Fe.</p>
<table>
<tr><th>Property</th><th>Value</th></tr>
<tr><td><b>Discovery date</b></td><td>approx 3500BC</td></tr>
<tr><td><a href="/n">Name</a>, <a href="/s">Symbol</a>, <a href="/z">Ordnungszahl</a></td>
<td>Eisen, Fe, 26</td></tr>
<tr><td><b>Density</b></td><td>7.87</td></tr>
</table>
<ul>
<li><a href="/group">Group name</a>: Lanthanoid</li>
<li><a href="/melting"><img src="data:image/png;base64,AA" alt="spark table">
 Melting point</a>: 1811 K</li>
<li>Density of solid: 968&nbsp;kg&#8239;m&#8209;3,
 measured by &ldquo;Smith&rdquo; at &minus;5&nbsp;&deg;C</li>
<li>Isotope <sup>56</sup>Fe at 3.0&times;10<sup>5</sup> K in H<sub>2</sub>O</li>
</ul>
</main>"""


@pytest.mark.parametrize(
    ("find", "place"),
    [
        ("Iron is a chemical element", "**Iron** is a [chemical element]"),
        ("Discovery date approx 3500BC", "| **Discovery date** | approx 3500BC |"),
        ("name, symbol, ordnungszahl eisen", "[Name](/n), [Symbol]"),
        ("Group name: Lanthanoid", "[Group name](/group): Lanthanoid"),
        ("Melting point: 1811", "Melting point](/melting): 1811"),
        # Superscripts and subscripts match written either way.
        ("56Fe at 3.0×105 K in H2O", "⁵⁶Fe at 3.0×10⁵ K in H₂O"),
        ("⁵⁶Fe at 3.0×10^5 K in H₂O", "⁵⁶Fe at 3.0×10⁵ K in H₂O"),
        ('968 kg m-3, measured by "Smith" at -5 °C', "968 kg"),
        # Markdown copied from a result finds its place in the readable text too.
        ("| **Density** | 7.87 |", "| **Density** | 7.87 |"),
        ("**Density** 7.87", "| **Density** | 7.87 |"),
        ("[Group name](/group): Lanthanoid", "Group name](/group)"),
        # A link of the page's own site, named with the site.
        ("[Group name](https://example.com/group): Lanthanoid", "Group name](/group)"),
        # Every other character still counts.
        ("Discovery date approx 3600BC", None),
        ("Iron is a chemical elements", None),
        ("Density 7.871", None),
        ("[Group name](https://example.com/other): Lanthanoid", None),
        ("[Group name](https://other.example/group): Lanthanoid", None),
        ("[Group name](http://example.com/group): Lanthanoid", None),
        ("[Group name](/grou): Lanthanoid", None),
        ("[Group name](https://[): Lanthanoid", None),
        ("968kg", None),
        ("57Fe", None),
    ],
)
@pytest.mark.asyncio
async def test_find_reads_the_page_text_past_its_markdown(tmp_path, monkeypatch, find, place):
    install_http_get(monkeypatch, lambda url: make_result(text=_ELEMENT_PAGE, url=url))

    found = await fetch(tmp_path, {"url": "https://example.com/iron", "find": find})

    data = found["data"]
    if place is None:
        assert "shown" not in data and "Read on with" not in data["content"]
    else:
        assert data["shown"].startswith("1 passage") and place in data["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("programmatic", [False, True])
async def test_find_respects_link_target_case_regardless_of_label_formatting(
    tmp_path, monkeypatch, programmatic
):
    target = "https://docs.example/Mai?sku=Ab#Pos_A"
    body = (
        f"[Plan]({target}) and [**Map**]({target}) and <{target}> for **details**\n\n"
        "[North](/A) and [West](/a)\n\n[**East**](/e) and [South](/s)\n\n"
        "[![Plan](/west)](/east)"
    )
    install_http_get(
        monkeypatch,
        lambda url: make_result(text=body, headers={"content-type": "text/markdown"}, url=url),
    )
    tool = web_fetch_registry()
    context = replace(make_context(tmp_path), programmatic=programmatic)
    ref = (await tool.dispatch(context, {"url": "https://example.com/"}))["data"]["ref"]
    for query in ("[PLAN]({})", "[MAP]({})", "<{}>", "<{}> for details"):
        for part in ("https://docs.example", "Mai", "sku", "Ab", "Pos_A"):
            address = target.replace(part, part.swapcase())
            result = await tool.dispatch(context, {"ref": ref, "find": query.format(address)})
            assert result["ok"]
            assert ("shown" in result["data"]) == (part == "https://docs.example")
    for term, expected in (
        ("[North](/A) and [West](/a)", True),
        ("[North](/a) and [West](/A)", False),
        ("[North](/A) and [West](/A)", False),
        ("[East](/e) and [South](/s)", True),
        ("[East](/s) and [South](/e)", False),
        ("East and [South](/s)", True),
        ("East and [South](/e)", False),
        ("[![Plan](/west)](/east)", True),
        ("[![**Plan**](/west)](/east)", True),
        ("[![Plan](/east)](/west)", False),
        ("[![Plan](/west)](/west)", False),
    ):
        result = await tool.dispatch(context, {"ref": ref, "find": [term]})
        assert result["ok"]
        assert ("shown" in result["data"]) == expected, term


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", ["text/html", "text/markdown"])
async def test_find_fragment_matches_only_the_saved_page(tmp_path, monkeypatch, media_type):
    url = "https://example.com/iron?lang=en&utm_source=mail"
    other = url.replace("lang=en", "lang=de")
    body = (
        f'<main><p><a href="{url}#history">History</a> and '
        f'<a href="{other}#history">Translation</a></p></main>'
        if media_type == "text/html"
        else f"[History]({url}#history) and [Translation]({other}#history)"
    )
    install_http_get(
        monkeypatch,
        lambda url: make_result(text=body, headers={"content-type": media_type}, url=url),
    )
    tool, context = web_fetch_registry(), make_context(tmp_path)
    page = await tool.dispatch(context, {"url": url})
    ref = page["data"]["ref"]
    found = await tool.dispatch(context, {"ref": ref, "find": "[History](#history)"})
    assert found["data"]["shown"].startswith("1 passage")
    absolute = await tool.dispatch(context, {"ref": ref, "find": f"[History]({url}#history)"})
    assert absolute["data"]["shown"].startswith("1 passage")
    missing = await tool.dispatch(context, {"ref": ref, "find": "[Translation](#history)"})
    assert "shown" not in missing["data"]


_FILLER = "<p>" + "Filler sentence. " * 40 + "</p>"
_WORDS_PAGE = _FILLER.join(
    [
        "<main><p>Anemias are caused by iron deficiency.</p>",
        "<p>The environment changes.</p>",
        "<p>Magnetic fields.</p>",
        "<p>鉄は元素です。</p></main>",
    ]
)


@pytest.mark.parametrize(
    ("find", "places", "named"),
    [
        # Found only inside a longer word, which the result names (Swarm run 2026-10-12).
        ("used by", ["caused by"], "caused by"),
        # A match inside a word counts, so stems and compounds are found.
        ("iron", ["iron deficiency", "environment"], None),
        ("magnet", ["Magnetic"], None),
        # Scripts without spaces between words have no longer words to name.
        ("元素です", ["鉄は元素です"], None),
    ],
)
@pytest.mark.asyncio
async def test_find_names_the_longer_words_that_hold_every_match(
    tmp_path, monkeypatch, find, places, named
):
    install_http_get(monkeypatch, lambda url: make_result(text=_WORDS_PAGE, url=url))

    found = await fetch(tmp_path, {"url": "https://example.com/words", "find": find})

    data = found["data"]
    assert data["shown"].startswith(f"{len(places)} passage")
    assert all(place in data["content"] for place in places)
    if named is not None:
        assert f'"{named}"' in data["shown"]
    else:
        assert data["shown"].count('"') == 2  # only the search text itself is quoted


_RULES_PAGE = _FILLER.join(
    [
        "<main><p>Every request needs approval first.</p>",
        "<p>Use mode=read|write for files.</p>",
        "<p>Rules deny network access.</p></main>",
    ]
)


@pytest.mark.parametrize(
    ("find", "places", "alternatives"),
    [
        # "|" between words separates alternatives, as in the regular expressions
        # of search Tools; an Agent sent 7 such finds that all missed (2026-10-21).
        ("approval|deny", ["needs approval", "deny network"], ["approval", "deny"]),
        ("absent|missing", [], ["absent", "missing"]),
        # Text the page holds with its "|" is found as written.
        ("read|write", ["mode=read|write"], []),
        # Between spaces, "|" separates table cells.
        ("approval | deny", [], []),
    ],
)
@pytest.mark.asyncio
async def test_find_reads_a_pipe_between_words_as_alternatives(
    tmp_path, monkeypatch, find, places, alternatives
):
    install_http_get(monkeypatch, lambda url: make_result(text=_RULES_PAGE, url=url))

    found = await fetch(tmp_path, {"url": "https://example.com/rules", "find": find})

    data = found["data"]
    if places:
        assert data["shown"].startswith(f"{len(places)} passage")
        assert all(place in data["content"] for place in places)
    else:
        assert "shown" not in data
    # The result names each alternative it searched for.
    named = data.get("shown", data["content"])
    assert all(f'"{alternative}"' in named for alternative in alternatives)
    assert (f'"{find}"' in named) == (not alternatives)


@pytest.mark.asyncio
async def test_find_keeps_unpaired_markers_in_markdown_and_search_terms(tmp_path, monkeypatch):
    page = (
        "# *Menu\nMilk* costs 5. Token` is active.\n\n"
        "- *Menu\n- Cake* costs 3.\n\n1. *Menu\n2. Bread* costs 2.\n\n"
        "*Menu\n  \t\nJam* costs 1.\n\n"
        "A *fresh\nMint* costs 2. **Tea** costs 4. `*Text*` is code.\n"
        "Try _Mint_ and __Tea__. Use mint_tea_id or `_iced_` or \\_hot\\_.\n"
        "Delivery _Gate __North___ is open. At ___Gate__ West_ wait.\n"
        "Order __Tea___ now. Use _A!__!B_ here."
    )
    install_http_get(
        monkeypatch,
        lambda url: make_result(text=page, url=url, headers={"content-type": "text/markdown"}),
    )
    tool, context = web_fetch_registry(), make_context(tmp_path)
    ref = (await tool.dispatch(context, {"url": "https://example.com/menu"}))["data"]["ref"]
    for term in (
        "Milk* costs",
        "Token` is active",
        "fresh Mint costs",
        "Tea costs",
        "*Text* is code",
        "Try Mint and Tea.",
        "Try _Mint_ and __Tea__.",
        "mint_tea_id or _iced_ or _hot_",
        "Delivery Gate North is open.",
        "At Gate West wait.",
        "Order Tea_ now.",
        "Use A!__!B here.",
    ):
        assert "shown" in (await tool.dispatch(context, {"ref": ref, "find": term}))["data"]
    for term in (
        "Milk costs",
        "Cake costs",
        "Bread costs",
        "Jam costs",
        "Token is active",
        "Tea* costs",
        "Text is code",
        "mintteaid",
        "or iced or",
        "or hot.",
        "Order Tea now.",
        "Use A!!B here.",
    ):
        assert "shown" not in (await tool.dispatch(context, {"ref": ref, "find": term}))["data"]


@pytest.mark.asyncio
async def test_find_in_plain_text_keeps_its_asterisks_and_pipes(tmp_path, monkeypatch):
    code = "def call(x, **kwargs):\n    return x | kwargs\n"
    install_http_get(
        monkeypatch,
        lambda url: make_result(text=code, url=url, headers={"content-type": "text/plain"}),
    )
    tool, context = web_fetch_registry(), make_context(tmp_path)
    ref = (await tool.dispatch(context, {"url": "https://example.com/a.py"}))["data"]["ref"]

    spaced = await tool.dispatch(context, {"ref": ref, "find": "return  x |\tkwargs"})
    unmarked = await tool.dispatch(context, {"ref": ref, "find": "x, kwargs"})

    assert spaced["data"]["shown"].startswith("1 passage")
    assert "shown" not in unmarked["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["main", "page"])
async def test_search_continuations_recover_all_matches_without_fetching(
    tmp_path, monkeypatch, scope
):
    body = "\n".join("Filler " * 220 + f"Needle{i:02d}" for i in range(30))
    network = AsyncMock(return_value=make_result(text=body))
    monkeypatch.setattr("core.tools._public_http._http_get", network)
    tool, context = web_fetch_registry(), make_context(tmp_path)
    response = await tool.dispatch(
        context, {"url": "https://example.com/", "find": "Needle", "scope": scope}
    )
    found = set()
    cursors = set()
    while True:
        assert response["ok"]
        data = response["data"]
        found.update(re.findall(r"Needle[0-9]{2}", data["content"]))
        assert 'matching "Needle"' in data["shown"]
        if "more" not in data:
            break
        assert data["more"].startswith("More matches. Continue with ")
        assert "4,000 tokens" not in data.get("note", "")
        follow_up = continuation(data)
        assert set(follow_up) == {"ref", "find"}
        assert follow_up["ref"] not in cursors
        cursors.add(follow_up["ref"])
        response = await tool.dispatch(context, {"more": data["more"]})
    assert found == {f"Needle{i:02d}" for i in range(30)}
    python = replace(context, programmatic=True)
    for query in ("Needle", ["Needle", "Needle28"], "Needle|Missing"):
        full = await tool.dispatch(python, {"ref": data["ref"], "find": query, "scope": scope})
        assert "more" not in full["data"]
        assert sorted(found) == re.findall(r"Needle[0-9]{2}", full["data"]["content"])
        assert not read_on_calls(full["data"]["content"])
    network.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("find", [None, "Needle"])
@pytest.mark.parametrize("extra", [0, 1])
async def test_a_reference_at_or_beyond_the_end_has_no_readable_content(
    tmp_path, monkeypatch, find, extra
):
    body = "Needle\n" * 10
    network = AsyncMock(return_value=make_result(text=body, headers={"content-type": "text/plain"}))
    monkeypatch.setattr("core.tools._public_http._http_get", network)
    tool, context = web_fetch_registry(), make_context(tmp_path)
    page = await tool.dispatch(context, {"url": "https://example.com/"})
    ref = page["data"]["ref"]
    args = {"ref": f"{ref}.m.{len(body) + extra}"}
    if find:
        args["find"] = find
    result = await tool.dispatch(context, args)
    assert not result["ok"]
    assert result["error"]["code"] == "invalid_arguments"
    # Its suggested restart is usable even when both views end at this position.
    restart = json.loads(re.search(r"(\{.*\})", result["error"]["message"])[1])
    read = await tool.dispatch(context, restart)
    assert read["ok"] and read["data"]["content"] == body
    network.assert_awaited_once()


@pytest.mark.asyncio
async def test_redundant_url_must_name_the_saved_page(tmp_path, monkeypatch):
    final_url = "https://example.com/reference"
    network = AsyncMock(return_value=make_result(text="Needle fact. " * 1500, url=final_url))
    monkeypatch.setattr("core.tools._public_http._http_get", network)
    tool, context = web_fetch_registry(), make_context(tmp_path)
    first = await tool.dispatch(context, {"url": "https://example.com/redirect"})
    ref = first["data"]["ref"]
    found = await tool.dispatch(context, {"url": final_url, "ref": ref, "find": "Needle"})
    assert found["ok"] and "Needle fact" in found["data"]["content"]
    continued = await tool.dispatch(context, {"url": final_url, **continuation(first["data"])})
    assert continued["ok"] and shown_range(continued["data"])[0] > 1
    # The address that was requested names the same saved page as its final URL.
    requested = await tool.dispatch(context, {"url": "https://example.com/redirect", "ref": ref})
    assert requested["ok"]
    rejected = await tool.dispatch(context, {"url": "https://example.com/other", "ref": ref})
    assert rejected["error"]["code"] == "invalid_arguments"
    assert rejected["error"]["message"] == (
        f"ref {ref} is the saved page of {final_url}, not https://example.com/other. Pass "
        "only ref to read the saved page, or only url to fetch the other address."
    )
    # An unknown field fetches nothing again; the result says it had no effect.
    stale = await tool.dispatch(context, {"url": final_url, "ref": ref, "fresh": True})
    assert stale["data"]["note"].startswith('"fresh" had no effect')
    network.assert_awaited_once()


def mistyped(ref):
    """The ref with one character changed, as a copy slip makes."""
    return "tmp_" + ("b" if ref[4] == "a" else "a") + ref[5:]


# Redirects by what the final page is: another page than the requested one, the
# requested page at a new address or perhaps another (named only), or the same page.
_REDIRECTS = {
    "other": [
        # The site root, a parent path, a requested parameter dropped.
        ("https://www.example.org/table/element/26/iron", "https://table.example.org/"),
        ("https://example.com/docs/guide/install", "https://example.com/docs/guide"),
        ("https://example.com/docs/page?id=26", "https://example.com/docs/page"),
        # A shallower page of another name: a section's or site's index.
        (
            "https://example.org/history/journal/m11/01launch.html",
            "https://example.org/history/journals/",
        ),
        # A not-found or login page.
        ("https://example.com/docs/setup", "https://example.com/errors/page-not-found"),
        ("https://example.com/account/orders", "https://example.com/users/sign_in"),
    ],
    "named": [
        # Moved to another section, renamed around its id, or under another name at
        # the same or a deeper level, as documentation sites move pages (2026-10-21).
        (
            "https://example.eu/en/getting-started/api-service_en",
            "https://example.eu/en/using-the-tool/api-service_en",
        ),
        ("https://shop.example/p/old-name/1283/", "https://shop.example/p/new-name/1283/"),
        (
            "https://docs.example.com/api/rest/add-order",
            "https://example.com/reference/add-order.md",
        ),
        ("https://docs.example.com/tool/windows", "https://learn.example.com/docs/windows/sandbox"),
        ("https://example.com/manual/chapter-3", "https://example.com/tools/overview"),
        ("https://example.com/view.php?id=26", "https://example.com/articles/26-iron"),
    ],
    "same": [
        ("http://example.com/Docs/A%20B/", "https://www.example.com/docs/a b"),
        ("https://example.com/docs/", "https://example.com/docs/index.html"),
        ("https://example.com/r/x/", "https://example.com/r/x/?rdt=5&utm_source=feed"),
    ],
}


@pytest.mark.asyncio
async def test_a_redirect_names_the_requested_url_and_says_when_it_is_another_page(
    tmp_path, monkeypatch
):
    finals = {requested: final for cases in _REDIRECTS.values() for requested, final in cases}
    install_http_get(monkeypatch, lambda url: make_result(text="Landing page", url=finals[url]))
    tool, context = web_fetch_registry(), make_context(tmp_path)

    # One note per kind, naming the requested url; the same page gets none.
    notes: dict[str, set[str]] = {kind: set() for kind in _REDIRECTS}
    for kind, cases in _REDIRECTS.items():
        for requested, final in cases:
            fetched = await tool.dispatch(context, {"url": requested})
            saved = await tool.dispatch(context, {"url": requested, "ref": fetched["data"]["ref"]})
            for data in (fetched["data"], saved["data"]):
                assert data["url"] == final
                note = data.get("note", "")
                assert (requested in note) is (kind != "same"), (requested, note)
                notes[kind].add(note.replace(requested, "<url>"))

    assert notes["same"] == {""}
    assert len(notes["other"]) == len(notes["named"]) == 1
    assert notes["other"] != notes["named"]


@pytest.mark.asyncio
async def test_refs_are_refused_across_sessions_agents_projects_expiry_and_traversal(
    tmp_path, monkeypatch
):
    install_http_get(monkeypatch, lambda url: make_result(text="A real page", url=url))
    tool = web_fetch_registry()
    context = replace(make_context(tmp_path), session_generation_id="original")
    first = await tool.dispatch(context, {"url": "https://example.com/"})
    ref = first["data"]["ref"]
    assert (await tool.dispatch(replace(context, run_id="run-2"), {"ref": ref}))["ok"]
    for changed in (
        replace(context, session_id="other"),
        replace(context, agent_id="other"),
        replace(context, project_id="other"),
        replace(context, session_generation_id="replacement"),
        replace(context, session_generation_id=None),
    ):
        result = await tool.dispatch(changed, {"ref": ref, "find": "real"})
        assert result["error"]["code"] == "invalid_ref"
        # Another conversation's page is never offered or named.
        assert "example.com" not in result["error"]["message"]
        unknown = await tool.dispatch(changed, {"ref": mistyped(ref)})
        assert unknown["error"]["code"] == "invalid_ref"
        assert ref not in unknown["error"]["message"]
        assert "example.com" not in unknown["error"]["message"]
    result = await tool.dispatch(context, {"ref": "../settings"})
    assert result["error"]["code"] == "invalid_ref"
    # A mistyped ref offers the conversation's page with the closest ref as a ready call.
    searches = ("real", '["real","page"]', ['["real","page"]'])
    for find in searches:
        unknown = await tool.dispatch(context, {"ref": mistyped(ref) + ".m.5", "find": find})
        assert unknown["error"]["code"] == "invalid_ref"
        assert json.dumps({"ref": ref + ".m.5", "find": find}) in unknown["error"]["message"]
    now = pages.time.time()
    monkeypatch.setattr(pages.time, "time", lambda: now + 73 * 3600)
    # An expired page of this conversation names the call that fetches it again.
    for find in searches:
        expired = await tool.dispatch(context, {"ref": ref, "find": find})
        assert expired["error"]["code"] == "page_expired"
        assert (
            json.dumps({"url": "https://example.com/", "find": find}) in expired["error"]["message"]
        )
    # Nor is an expired page offered for a mistyped ref.
    unknown = await tool.dispatch(context, {"ref": mistyped(ref)})
    assert unknown["error"]["code"] == "invalid_ref" and ref not in unknown["error"]["message"]


@pytest.mark.asyncio
async def test_an_unusable_ref_beside_url_fetches_the_url_and_says_why(tmp_path, monkeypatch):
    network = AsyncMock(
        side_effect=lambda session, url, max_bytes, **options: make_result(
            text="Iron page", url=url
        )
    )
    monkeypatch.setattr("core.tools._public_http._http_get", network)
    tool, context = web_fetch_registry(), make_context(tmp_path)
    url = "https://example.com/iron"
    ref = (await tool.dispatch(context, {"url": url}))["data"]["ref"]

    for unusable in (mistyped(ref), "not-a-ref"):
        found = await tool.dispatch(context, {"ref": unusable, "url": url, "find": "iron"})
        assert found["ok"] and "Iron page" in found["data"]["content"]
        assert found["data"]["ref"] != ref and unusable in found["data"]["note"]
    assert network.await_count == 3
    # A usable ref still reads the saved page without fetching.
    saved = await tool.dispatch(context, {"ref": ref, "url": url})
    assert saved["data"]["ref"] == ref and "note" not in saved["data"]
    assert network.await_count == 3

    path = context.data_root / "artifacts" / "temp" / "web_fetch" / f"{ref}.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    # An address-only snapshot from before generation binding cannot establish ownership.
    old_owner = artifact_owner(context.project_id, context.agent_id, context.session_id)
    path.write_text(json.dumps({**snapshot, "owner": old_owner}), encoding="utf-8")
    for reader in (context, replace(context, session_generation_id="current")):
        rejected = await tool.dispatch(reader, {"ref": ref})
        assert rejected["error"]["code"] == "invalid_ref"
        assert url not in rejected["error"]["message"]
    for bad_field in (
        {"ref": mistyped(ref)},
        {"content": "\ud800"},
        {"fetched_at": float("inf")},
        {"fetched_at": 10**400},
        {"warnings": [None]},
        {"source": {}},
        {"requested_url": []},
    ):
        path.write_text(json.dumps({**snapshot, **bad_field}), encoding="utf-8")
        failed = await tool.dispatch(context, {"ref": ref, "find": "iron"})
        assert failed["error"]["code"] == "storage_error"
    assert network.await_count == 3
    recovered = await tool.dispatch(context, {"ref": ref, "url": url})
    assert recovered["ok"] and recovered["data"]["ref"] != ref
    assert network.await_count == 4


@pytest.mark.asyncio
async def test_saved_limit_is_reported_without_claiming_completeness(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "MAX_SAVED_CHARS", 1500)
    install_http_get(monkeypatch, lambda url: make_result(text="Text " * 1000, url=url))
    tool, context = web_fetch_registry(), make_context(tmp_path)
    result = await tool.dispatch(context, {"url": "https://example.com/"})
    assert len(result["data"]["content"]) == 1500 and "more" not in result["data"]
    assert "Saved content is partial" in result["data"]["note"]
    # A search covers only the saved part and says so.
    ref = result["data"]["ref"]
    missing = await tool.dispatch(context, {"ref": ref, "find": "Absent"})
    assert missing["data"]["content"].startswith(
        'No word-for-word match for "Absent" in the saved part of the page (1500 characters)'
    )
    found = await tool.dispatch(context, {"ref": ref, "find": "Text"})
    assert found["data"]["shown"].endswith('matching "Text" in the saved part of the page')


@pytest.mark.asyncio
async def test_the_user_sees_the_page_text_or_the_passages_and_whether_more_remains(
    tmp_path, monkeypatch
):
    body = "\n".join("Filler " * 100 + f"Needle{i:02d}" for i in range(30))
    install_http_get(
        monkeypatch, lambda url: make_result(text=body, headers={"content-type": "text/plain"})
    )
    tool, context = web_fetch_registry(), make_context(tmp_path)
    content = {"type": "text", "source": {"from": "result", "path": ["data", "content"]}}

    read = {"url": "https://example.com/"}
    page = await tool.dispatch(context, read)
    found = {"ref": page["data"]["ref"], "find": "Needle"}
    passages = await tool.dispatch(context, found)

    # The text is read from the result, not copied; refs and follow-up calls stay raw.
    assert tool.display_for_call("web_fetch", read, result=page)["details"] == [
        {**content, "label": "page"},
        {"type": "notice", "level": "info", "text": f"Shows {page['data']['shown']}."},
    ]
    assert tool.display_for_call("web_fetch", found, result=passages)["details"] == [
        {**content, "label": "results"},
        {"type": "notice", "level": "info", "text": "More matches follow on the page."},
    ]
    multi = {"ref": page["data"]["ref"], "find": ["Needle01", "Needle29"]}
    result = await tool.dispatch(context, multi)
    details = tool.display_for_call("web_fetch", multi, result=result)["details"]
    assert [(block["label"], block["source"]["path"]) for block in details] == [
        ("results", ["data", "shown"]),
        ("content", ["data", "content"]),
    ]

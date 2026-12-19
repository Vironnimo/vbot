"""The show_widget built-in Tool: what it stores, shows and tells the Agent."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from core.chat import ReplySurface
from core.tools.show_widget import (
    MAX_WIDGET_CODE_BYTES,
    REFUSAL_PREFIX,
    SHOW_WIDGET_TOOL_NAME,
    register_show_widget_tool,
)
from core.tools.tools import ToolRegistry
from tests.core.tools.image_test_support import make_context
from tests.core.tools.tools_test_support import dispatch_as_executor


class _Payloads:
    """Stands in for the Session that keeps a call's result payloads."""

    def __init__(self) -> None:
        self.stored: list[tuple[str, Any]] = []

    def __call__(self, _call_id: str, tool_name: str, payload: Any) -> str:
        self.stored.append((tool_name, payload))
        return "res_widget"


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    register_show_widget_tool(registry)
    return registry


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("surface", "elsewhere"),
    [(None, None), (ReplySurface.webui(), None), (ReplySurface.tui(), "the terminal")]
    + [
        (
            ReplySurface.channel(
                platform="telegram", platform_display_name="Telegram", channel_id="c"
            ),
            "Telegram",
        )
    ],
    ids=["no-surface", "webui", "tui", "channel"],
)
async def test_a_widget_is_kept_with_its_result_and_shown_after_the_call(
    tmp_path: Path, surface: ReplySurface | None, elsewhere: str | None
) -> None:
    registry = _registry()
    payloads = _Payloads()
    context = make_context(
        tmp_path, SHOW_WIDGET_TOOL_NAME, result_payload_hook=payloads, reply_surface=surface
    )
    # Spellings from other harnesses work; the title becomes one short line, and
    # an empty second source is a placeholder.
    arguments = {
        "name": "  Text\n spacing ",
        "title": "Text spacing",
        "html": "<input type=range name=gap>",
        "file_path": " \t",
    }

    result = await dispatch_as_executor(registry, context, arguments)

    assert result["ok"] is True
    assert payloads.stored == [
        (
            SHOW_WIDGET_TOOL_NAME,
            {
                "title": "Text spacing",
                "widget_code": "<input type=range name=gap>",
                "runtime_version": 2,
            },
        )
    ]
    content = result["data"]["content"]
    assert '"Text spacing"' in content
    if elsewhere is None:
        assert "do not show" not in content
    else:
        assert f"using {elsewhere}, where widgets do not show" in content
    display = registry.display_for_call(
        SHOW_WIDGET_TOOL_NAME,
        {"title": "Text spacing", "widget_code": "<input type=range name=gap>"},
        context=context,
        result=result,
    )
    assert display["widget_reference"] == {"id": "res_widget", "title": "Text spacing"}
    # The HTML shows as a detail block, not as a raw argument.
    assert "widget_code" not in str(display.get("arguments", {}))
    assert display["details"] == [
        {
            "type": "text",
            "label": "content",
            "source": {"from": "arguments", "path": ["widget_code"]},
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "named"),
    [
        ({"title": "T", "path": None}, "pass widget_code with the HTML, or path"),
        ({"title": "T", "path": "source.html", "widget_code": "x"}, "not both"),
        ({"title": " ", "widget_code": "<p>x</p>"}, "title is empty"),
        ({"title": "T", "widget_code": "  \n"}, "widget_code is empty"),
        ({"title": "T", "widget_code": "<p>\ud800</p>"}, "Unicode"),
        ({"title": "\ud800", "widget_code": "<p>ok</p>"}, "Unicode"),
        (
            {"title": "T", "html": "<p>A</p>", "arguments": json.dumps(json.dumps({"html": "B"}))},
            "one argument object",
        ),
        ({"title": "T", "html": "<p>A</p>", "request": '{"html":"B",}'}, "one argument object"),
        (
            {"title": "T", "widget_code": "x" * (MAX_WIDGET_CODE_BYTES + 1)},
            "has 1025 KiB; the limit is 1024 KiB",
        ),
    ],
    ids=[
        "missing-source",
        "ambiguous-source",
        "empty-title",
        "empty-code",
        "invalid-code-text",
        "invalid-title-text",
        "unreadable-wrapper",
        "malformed-json-wrapper",
        "oversized-code",
    ],
)
async def test_an_unusable_widget_is_refused_before_anything_is_kept(
    tmp_path: Path, arguments: dict[str, Any], named: str
) -> None:
    payloads = _Payloads()
    context = make_context(tmp_path, SHOW_WIDGET_TOOL_NAME, result_payload_hook=payloads)

    result = await dispatch_as_executor(_registry(), context, arguments)

    assert result["error"]["code"] == "invalid_arguments"
    assert result["error"]["message"].startswith(REFUSAL_PREFIX)
    assert named in result["error"]["message"]
    assert payloads.stored == []


@pytest.mark.asyncio
async def test_outside_a_session_nothing_is_shown(tmp_path: Path) -> None:
    context = make_context(tmp_path, SHOW_WIDGET_TOOL_NAME)

    result = await dispatch_as_executor(
        _registry(), context, {"title": "T", "widget_code": "<p>x</p>"}
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "session_required"
    assert result["error"]["message"].startswith("Nothing was shown.")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        ("<vbot-compare>", "</vbot-compare>"),
        ("<div>", "</div>"),
        # Closing the outer group also closes the comparison. The following
        # design is outside it and must not become a third tab.
        ("<vbot-tabs><vbot-compare>", '</vbot-tabs><div data-variant="Outside"></div>'),
    ],
)
async def test_file_backed_comparison_keeps_the_shown_revision(
    tmp_path: Path, opening: str, closing: str
) -> None:
    code = (
        f'{opening}<template><section data-variant="Unused"></section></template>'
        '<section data-variant="Timeline" data-variant="Ignored">'
        '<button data-variant="primary">Open</button></section>'
        '<section data-variant="Cards"><button data-variant="primary">Open</button></section>'
        f"{closing}"
    )
    code = '<button data-variant="primary">Save</button>' + code
    source = tmp_path / "preview.html"
    source.write_text(code, encoding="utf-8")
    payloads = _Payloads()
    context = make_context(tmp_path, SHOW_WIDGET_TOOL_NAME, result_payload_hook=payloads)
    result = await dispatch_as_executor(
        _registry(), context, {"title": "Agenda", "file_path": str(source), "widget_code": " \n"}
    )
    source.write_text("revised", encoding="utf-8")
    assert result["ok"], result
    assert '{"A": "Timeline", "B": "Cards"}' in result["data"]["content"]
    assert "No A/B/C tabs" not in result["data"]["content"]
    assert payloads.stored[0][1]["widget_code"] == code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("closing", "panels"),
    [
        (
            "</li>",
            '<ul><li data-variant="List"><ul><li data-variant="nested">Child</ul>'
            '{end}<li data-variant="Cards">Cards{end}</ul>',
        ),
        (
            "</p>",
            '<p data-variant="List"><br/><button data-variant="primary">Open</button>'
            '{end}<p data-variant="Cards">Cards{end}',
        ),
        (
            "</p>",
            '<div><p data-variant="List">List{end}</div>'
            '<button data-variant="Cards">Cards</button>',
        ),
        (
            "</dt>",
            '<dl><dt data-variant="List">List{end}<dd>A'
            '<dt data-variant="Cards">Cards{end}<dd>B</dl>',
        ),
        (
            "</th>",
            '<table><tr><th data-variant="List"><table><tr><td data-variant="nested">Child</table>'
            '{end}<td data-variant="Cards">Cards</table>',
        ),
        (
            "</td></tr>",
            '<table><tr data-variant="List"><td>List{end}'
            '<tr data-variant="Cards"><td>Cards{end}</table>',
        ),
    ],
    ids=["list", "paragraph", "parent-end", "description-list", "table-cell", "table-row"],
)
async def test_optional_end_tags_keep_the_same_design_labels(
    tmp_path: Path, closing: str, panels: str
) -> None:
    for end in ("", closing):
        markup = panels.format(end=end)
        context = make_context(tmp_path, SHOW_WIDGET_TOOL_NAME, result_payload_hook=_Payloads())
        result = await dispatch_as_executor(
            _registry(),
            context,
            {"title": "Agenda", "widget_code": f"<vbot-compare>{markup}</vbot-compare>"},
        )
        assert result["ok"], result
        assert '{"A": "List", "B": "Cards"}' in result["data"]["content"]


@pytest.mark.asyncio
async def test_designs_outside_a_comparison_are_reported_as_plain_markup(tmp_path: Path) -> None:
    # Sections in different parents form no comparison; the Agent learns that
    # the user sees no A/B/C tabs.
    code = '<div><section data-variant="Timeline"></section></div><section data-variant="Cards">'
    context = make_context(tmp_path, SHOW_WIDGET_TOOL_NAME, result_payload_hook=_Payloads())
    result = await dispatch_as_executor(
        _registry(), context, {"title": "Agenda", "widget_code": code}
    )
    assert result["ok"], result
    assert "Variants" not in result["data"]["content"]
    assert "No A/B/C tabs were added" in result["data"]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "named"),
    [
        (
            '<script type="application/json" data-vega-lite>\n{"mark": }\n</script>',
            "line 2: Invalid chart JSON",
        ),
        (
            '<p>x</p>\n<vbot-range name="accent" min="0" max="1">',
            'line 2: vbot-range name "accent" would replace the theme value --accent',
        ),
        (
            '<section data-variant="Cards"></section><section data-variant=" Cards">',
            'Two designs are named "Cards"',
        ),
        (
            "<vbot-compare><section>One</section><section>Two</section></vbot-compare>",
            "<vbot-compare> holds no design with a data-variant name",
        ),
        (
            '<vbot-tabs><vbot-compare></vbot-tabs><div data-variant="Outside"></div>',
            "<vbot-compare> holds no design with a data-variant name",
        ),
        ("<p>x</p>\n<script>draw(", "line 2: Close the <script> with </script>."),
    ],
    ids=[
        "chart-json",
        "theme-range-name",
        "duplicate-design-name",
        "comparison-without-names",
        "implicitly-closed-empty-comparison",
        "unclosed-script",
    ],
)
async def test_bad_markup_names_its_line_without_publishing(
    tmp_path: Path, code: str, named: str
) -> None:
    payloads = _Payloads()
    context = make_context(tmp_path, SHOW_WIDGET_TOOL_NAME, result_payload_hook=payloads)
    result = await dispatch_as_executor(
        _registry(), context, {"title": "Trend", "widget_code": code}
    )
    assert result["error"]["code"] == "invalid_arguments"
    assert result["error"]["message"].startswith("Nothing was shown.")
    assert named in result["error"]["message"]
    assert not payloads.stored

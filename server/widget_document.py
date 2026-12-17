"""The document an Agent widget renders in: base styles plus the parent bridge.

``show_widget`` stores only the Agent's HTML. The server wraps it here on every
request, so all widgets get the current base styles and bridge. The bridge
reports the widget's state and height to the WebUI frame host
(``.vorch/domain-maps/tools/show_widget.md`` -> Widget document and bridge).
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from functools import cache
from pathlib import Path
from threading import Lock

# The WebUI's dark theme, as the plain names the Tool description promises.
_BASE_STYLE = """<style>
:root {
  color-scheme: dark;
  --bg: #15130f;
  --surface: #1e1b17;
  --surface-2: #26231e;
  --text: #f1ede6;
  --muted: #b3aa9e;
  --border: #423c35;
  --accent: #e8870a;
  font-family: system-ui, -apple-system, 'Segoe UI', sans-serif;
  font-size: 14px;
  line-height: 1.5;
  color: var(--text);
  background: transparent;
}
*, *::before, *::after { box-sizing: border-box; }
body { margin: 0; padding: 12px; }
input, select, textarea, button { font: inherit; color: inherit; }
input:not([type=range], [type=checkbox], [type=radio], [type=color]), select, textarea {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 4px 8px;
}
button {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 4px 12px;
  cursor: pointer;
}
button:hover { border-color: var(--accent); }
input[type=range], input[type=checkbox], input[type=radio] { accent-color: var(--accent); }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
a { color: var(--accent); }
</style>"""

_ROOT = Path(__file__).resolve().parents[1]
_WEBUI_DIST = _ROOT / "webui/dist"
_LIBRARY_MARKERS = {"chart": "data-vega-lite", "mermaid": "mermaid", "icons": "data-lucide"}
_INLINE_CACHE_MAX_FILE_SIZE = 8 * 1024 * 1024
_INLINE_CACHE: dict[str, tuple[bytes, str]] = {}
_INLINE_LOCKS = {name: Lock() for name in _LIBRARY_MARKERS}


@cache
def _asset(name: str) -> str:
    return (_ROOT / "resources" / "widgets" / name).read_text(encoding="utf-8")


def _manifest() -> dict[str, str]:
    try:
        manifest = json.loads((_WEBUI_DIST / "widget-libraries.json").read_bytes())
    except OSError, ValueError:
        return {}
    return manifest if isinstance(manifest, dict) else {}


def _libraries(manifest: dict[str, str]) -> dict[str, str]:
    return {
        name: "/assets/widgets/" + filename
        for name, filename in manifest.items()
        if name in _LIBRARY_MARKERS
        and isinstance(filename, str)
        and re.fullmatch(r"[a-z]+-[a-f0-9]{8}\.js", filename)
    }


def _font_face(manifest: dict[str, str]) -> str:
    # The chat's typeface, so widgets without their own fonts match the chat.
    # On an IPv6 literal CSP cannot name the asset host; text falls back to system-ui.
    filename = manifest.get("font")
    if not isinstance(filename, str) or not re.fullmatch(r"font-[a-f0-9]{8}\.woff2", filename):
        return ""
    return (
        "@font-face{font-family:'Geist';font-style:normal;font-weight:100 900;"
        f"font-display:swap;src:url(/assets/widgets/{filename}) format('woff2')}}"
    )


# A whole document starts with its <html> tag, after an optional BOM, doctype
# and comments; "<html>" elsewhere, such as in a script string, is content.
# A quoted attribute can contain '>'. Consume each leading comment only
# through its first terminator, even when the following tag is not <html>.
_ATTRIBUTES = r"""(?:\s(?:[^>"']++|"[^"]*"|'[^']*')*)?"""
_SKIPPED = rf"(?:\s++|<!--.*?-->|<!doctype{_ATTRIBUTES}>)*+"
_HTML_OPEN = re.compile(rf"\ufeff?{_SKIPPED}<html{_ATTRIBUTES}>", re.IGNORECASE | re.DOTALL)
_HEAD_OPEN = re.compile(rf"{_SKIPPED}<head{_ATTRIBUTES}>", re.IGNORECASE | re.DOTALL)
_UNAVAILABLE = (
    '<!doctype html><html><head><meta charset="utf-8"></head>'
    '<body style="margin:0;padding:12px;font:14px system-ui,sans-serif;color:#b3aa9e;'
    'background:transparent">This widget is no longer available.</body></html>'
)


def _escape_library(source: bytes) -> str:
    # Match the universal newlines of the widget's UTF-8 text assets.
    code = source.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    return json.dumps(code, ensure_ascii=False).replace("<", "\\u003c")


def _inline_library(name: str, path: Path) -> str:
    source = path.read_bytes()
    if len(source) > _INLINE_CACHE_MAX_FILE_SIZE:
        return _escape_library(source)
    # Some filesystems give two writes the same stat revision. Reuse an
    # escaped fragment only after comparing the actual content revision.
    revision = hashlib.sha256(source).digest()
    with _INLINE_LOCKS[name]:
        cached = _INLINE_CACHE.get(name)
        if cached is not None and cached[0] == revision:
            return cached[1]
        fragment = _escape_library(source)
        _INLINE_CACHE[name] = (revision, fragment)
        return fragment


def _inline_libraries(code: str, libraries: dict[str, str]) -> str:
    # CSP cannot express an IPv6 literal as a host source. Embed only declared
    # libraries in that case. Inert JSON keeps execution lazy in hidden panels.
    entries = []
    lowered = code.lower()
    for name, url in libraries.items():
        if _LIBRARY_MARKERS[name] not in lowered:
            continue
        path = _WEBUI_DIST / url.lstrip("/")
        try:
            fragment = _inline_library(name, path)
        except OSError, UnicodeError:
            continue  # A stale build: the runtime reports the library as missing.
        entries.append(f'"{name}": {fragment}')
    data = "{" + ", ".join(entries) + "}"
    return f'<script type="application/json" id="vbot-local-libraries">{data}</script>'


def widget_document(
    title: str, widget_code: str, *, components: bool = False, inline_libraries: bool = False
) -> bytes:
    """Return the complete document for one widget's stored HTML."""
    shell = _BASE_STYLE
    if components:
        manifest = _manifest()
        assets = _libraries(manifest)
        embedded = _inline_libraries(widget_code, assets) if inline_libraries else ""
        font = "" if inline_libraries else _font_face(manifest)
        libraries = html.escape(json.dumps(assets), quote=True)
        shell = (
            f"<style>{font}{_asset('theme.css')}</style>{embedded}"
            f'<script data-libraries="{libraries}">{_asset("runtime.js")}</script>'
        )
    shell += f"<script>{_asset('bridge.js')}</script>"
    document = _HTML_OPEN.match(widget_code)
    if document is not None:
        # The Agent wrote a whole document: keep it, adding the shell first.
        at = document.end()
        head = _HEAD_OPEN.match(widget_code, at)
        at = head.end() if head is not None else at
        return (widget_code[:at] + shell + widget_code[at:]).encode("utf-8")
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{html.escape(title)}</title>{shell}</head><body>{widget_code}</body></html>"
    ).encode()


def unavailable_widget_document() -> bytes:
    """Return the document shown once a widget's Session no longer keeps it."""
    return _UNAVAILABLE.encode("utf-8")

# Agent widgets (`show_widget`)

An Agent can show a single preview, a comparison or an interactive widget inline in the Chat timeline. Users can refer to a labeled design in an ordinary reply. For settings the user adjusts, values travel with their next message so they can say "take it like this". User decisions of 2026-10-21: the return path below (composer chips, a quoted note before the User message, a visible row) and free HTML from the Agent, so it picks the fitting control per value.

The bundled `chat-visuals` Skill routes Agents to examples for mockups, charts, diagrams, adjustable controls and the component/style reference.

## Interfaces

- Tool `show_widget` (`core/tools/show_widget.py`, registered in `core/runtime/_bootstrap.py`, family `media`, always listed by default, with a summary for custom On-demand Tool lists): required `title` (whitespace collapsed, cut to 120 characters) and exactly one of `widget_code` or `path` (local or SSH UTF-8 HTML, at most 1 MiB; file reads use the calling Session's live read permissions). Aliases: `html`, `code`, `content`, `widget_html`, `markup`, `body` -> `widget_code`; `name`, `label`, `heading` -> `title`. An empty title or code and oversized code are refused in the argument normalizer (`show_widget was not run: ...`, `invalid_arguments`). Outside a Session it fails with `session_required`, since nothing could keep the widget.
- Storage: the handler attaches an immutable `{title, widget_code, runtime_version: 2}` snapshot as the call's Tool result payload under owner `tool:show_widget` (`builtin_payload_owner`, `sessions/runs.md` -> Tool result payloads), so the widget lives exactly as long as its Tool Result: deleted with it, inherited by forks, copied on materialization. The payload id is the widget id; Tool-call ids repeat within a Session and cannot serve.
- Display: `ToolContext.show_display_widget(id, title)` records an internal `widget_reference`; public projection (`server/file_delivery.py::project_message`) replaces it with `widget: {id, title, url}`, the URL minted per projection like media URLs. `widget_code` is hidden from the raw arguments and shown as a `content` detail block.
- Serving: `GET /api/widgets/{token}` (`server/_widget_routes.py`, capability domain `widget:` over the payload id, `server/browser-capabilities.md`). The route loads the payload by id from any Session (`tool_result_payload_by_id_async`) and answers `server/widget_document.py`'s document, or a 404 "no longer available" page.
- Return path: `chat.send`/`chat.stream` accept `widget_states: [{widget_id, state}]` (`server/rpc/validation.py::_optional_widget_states`: 1-8 entries, unique safe ids, each state a JSON object of at most 8 KiB compact JSON). `server/rpc/chat_methods.py` resolves each id through the Session's current view (`tool_result_payload_async`, title from the payload), drops ids it no longer shows (an edit removed the widget's Run), ignores the list for a command, and refuses it for a new Session. The remaining widgets become the Run request's `context_note`: `core/chat/widget_states.py::widget_state_note` builds one note with a `widget_states` display record (`WidgetState(widget_id, title, state)`, table `note_widget_states`), stored right before the User message. A request with a context note is not steerable, so a send during an active Run queues and keeps the note.
- History and live: the note shows as public role `widget_state` (`server/chat-rpcs.md`), timeline item `widget_state` (`chat/timeline.md`), live event `widget_state_recorded`; the TUI renders "Widget values sent". Tests: `tests/core/tools/test_show_widget.py`, `tests/server/test_widgets.py`, plus the record, storage, timeline and History cases next to goal and Sub-Agent rows.

## Widget document and bridge

Fragments and full documents receive the shell before authored scripts. Version 2 uses `resources/widgets/`: CSS and accessible panels, named ranges/presets, tooltips and icons. The Chat frame supplies computed WebUI tokens at initialization. Multiple alternatives in a comparison receive stable letters in document order, also returned to the Agent. A single panel has no navigation. Browsing changes only the locally restored view. The HTML parser checks comparison names, unfinished blocks and the JSON/shape of Vega-Lite specs before storage. Browser rendering errors are visible and reported as a bounded `widget_error` value with the next send.

The WebUI build publishes content-addressed Vega-Lite (Vega expression interpreter), Mermaid and Lucide classic scripts with a manifest. The frame requests only the libraries used, and defers hidden charts/diagrams until visible. Version 2's CSP permits inline code and scripts from the local widget-asset path; embedded images, no data connections or downloads. On an IPv6 literal, CSP cannot name the asset host, so the document embeds the declared local libraries as inert JSON for lazy execution. Historical snapshots without the version retain the former styles, HTTPS asset policy and custom-state precedence. Both versions use an opaque sandbox, same-origin frame ancestors, no referrer and no caching of the Session document.

Bridge protocol (plain objects; the parent posts only to the frame's window, the frame only to `window.parent`):
- frame -> parent `{type: "vbot-widget-hello"}` once parsed, repeated every 500 ms (at most 20 times) until an init arrives; only the first init counts.
- parent -> frame `{type: "vbot-widget-init", nonce, state, theme, lang, view}`: `state` is the stored state to restore or `null`. Named fields get their values and bubbling `input`/`change` events; other keys become custom state; `window` receives a `vbot-restore` event with `detail: state`.
- frame -> parent `{type: "vbot-widget-state", nonce, state, view, initial}`: one flat object of every named `input`/`select`/`textarea` (range and number as numbers, a single checkbox as boolean, several of one name as the checked values, radio as the checked value, multi-select as an array; buttons, files and passwords skipped) and compatible custom values; named controls win in version 2. The separate view array never goes to the Agent. `initial` only for the first report; later reports follow field changes, panel changes, diagnostics and compatible custom updates, one per animation frame.
- frame -> parent `{type: "vbot-widget-size", nonce, height}` on every height change.
- The WebUI side (validation, nonce, store, chips) is in `webui/chat.md` -> Agent widgets.

## Constraints & Gotchas

- Widget HTML is Agent-authored code and its state comes from the user's browser: titles and values reach the Model only quoted with `quote_external_value` under kernel-authored framing, never as raw text.
- Values become durable only when sent. Before that they live in the browser's origin storage, so another device does not see unsent changes.
- Capability URLs are process-local; after a restart History projection mints new ones and the WebUI follows a new URL only until the frame has connected.
- Channels and the TUI show no widget. The Tool result says so for those reply surfaces, so the Agent can tell the user to open the Session in the app.
- Not built: opening a widget in the second Chat area, updating a widget in place, widgets reading live data (Portals show running apps, `tools/portal.md`), widgets on Channels.

## Agent-facing text

| Text | Reason |
|---|---|
| Description and summary name concrete visual requests; the definition calls for one comparison per call and describes host A/B/C navigation | Keeps a three-option request in one compact widget. In Sidebar Evals one Agent stacked three mockups and another published its comparison twice. |
| HTML, named controls and embedded data; optional file path | Gives the minimum usable syntax. Iterated files yield independent snapshots. The sandbox cannot fetch live data. |
| Variant mapping and source-line errors | A short chat reply refers to the labels actually shown. Invalid chart JSON has an actionable location before publication. |
| Result: `Showed the widget "<title>" in the chat. When the user changes it and sends a message, its values arrive with that message.` | Tells the Agent the turn is done and that it need not ask for the values or poll for them. |
| Result addition: `The user is using <Telegram / the terminal>, where widgets do not show; they see it when they open this Session in the vBot app.` | Without it the Agent assumes the user sees the widget on a surface that cannot show it. |
| `session_required`: `Nothing was shown. Widgets show in a chat Session, and this call runs outside one.` | States the outcome and why, so the Agent stops retrying. |
| Refusals: `show_widget was not run: title is empty; pass a short label.` / `widget_code is empty; pass the HTML.` / `widget_code has <n> KiB; the limit is 1024 KiB. Shorten the HTML, such as by building repeated elements with a script.` | Name the field and the fix; the size refusal offers the usual way to shrink generated markup. |
| Note (`core/chat/widget_states.py`): `The user sent the current values of widgets you showed along with the message that follows. Each line is a widget's title and its values, as JSON:` then `"<title>": {<values>}` per widget | Labels the values as data the user sent with the next message, from widgets the Agent made, so the user's words ("take it like this") resolve to them; quoting keeps widget-supplied text from passing as instructions. |

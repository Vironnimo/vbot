---
name: chat-visuals
description: Show UI designs, compare visual options, plot data, sketch a flow or explain something the user can try. Use for requests like “show me three layouts”, “wie würde das aussehen?” or “zeig mir den Verlauf”.
compatibility: Requires the show_widget Tool.
---

# Chat visuals

Choose the form by what the user wants to see. A fact or short answer fits in prose. A Markdown table works for exact lookups. An inline visual helps when position, shape, change or interaction carries the answer. A request to implement a design also needs the product change.

Use the user's language and recognizable sample content. Pick the guide for the visual you need:

- [UI previews and alternatives](references/mockups.md) — one design or several labeled layouts.
- [Charts](references/charts.md) — Vega-Lite with embedded data and the app palette.
- [Diagrams](references/diagrams.md) — Mermaid for flows, relationships and sequences.
- [Interactive explanations](references/interactive.md) — controls, presets and live effects.
- [Style and components](references/components.md) — classes, status colors, tabs and icons.

Pass a short title and the HTML fragment to `show_widget`. For a design you expect to revise, write the HTML file and show it once with `path`. If the user later asks for changes, edit that file and show the new snapshot. Each call keeps its own snapshot. Size content to the chat width and let the document grow vertically. Avoid viewport heights, fixed positioning and nested scroll panes.

Keep the interpretation in your reply. If the user says “B”, use the label from the Tool result. In a Channel or terminal, include the information the user needs on that surface.

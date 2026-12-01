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

Pass a short title and the HTML fragment to `show_widget`. For a design you expect to revise, write the HTML file and show it once with `path`. If the user later asks for changes, edit that file and show the new snapshot. Each call keeps its own snapshot. Avoid viewport heights, fixed positioning and nested scroll panes.

The frame is as wide as the chat column, phone width on mobile, and grows with its content. Text uses the chat's typeface and colors unless you set your own; your CSS and libraries take precedence, so a mockup of another product uses that product's style. Embed data or use cdnjs, jsdelivr, unpkg or esm.sh for scripts, styles, fonts and data. Google Fonts also serves styles and fonts. Images can use any HTTPS URL. The host's components, charts and diagrams need no render test of your own. You cannot see the widget: rendering errors show to the user and arrive with their next message as `widget_error`.

Your reply carries the interpretation, such as what differs between the designs and which you recommend. If the user says “B”, use the label from the Tool result. On a Channel or in the terminal the user sees no widget: describe each option in your reply.

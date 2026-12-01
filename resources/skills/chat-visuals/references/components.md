# Style and components

Use semantic HTML and the app's styles. Content can grow and wrap at phone width.

| Markup | Behavior |
| --- | --- |
| `.stack`, `.row`, `.grid` | Vertical rhythm, wrapping horizontal items, or responsive columns |
| `.card`, `.stat`, `.muted` | Group related content, emphasize one number, or soften secondary information |
| `.controls`, native buttons, inputs, select | A wrapping row and themed keyboard-accessible controls |
| `table`, `progress` | Themed data table and native progress indicator |
| `.badge[data-status="success"]` | Status with a text label. Also `warning` and `error` |
| `<i data-lucide="clock" aria-hidden="true"></i>` | Local icon. Label the button when the icon is its only content |
| `data-tooltip="Explanation"` | Extra context on hover or keyboard focus |
| `<vbot-tabs><section data-tab="Today">…</section><section data-tab="Week">…</section></vbot-tabs>` | Named panels with keyboard navigation |
| `vbot-compare`, `vbot-range` | See the mockups and interactive guides |

The host passes `--text`, `--muted`, `--bg`, `--surface`, `--surface-2`, `--accent`, `--border`, status colors and six categorical colors `--series-1` through `--series-6`. These are defaults: your own CSS overrides them, such as for a mockup in another product's style. Embed your data. The host loads its own libraries on demand. Load other libraries, styles and fonts from cdnjs, jsdelivr, unpkg, esm.sh or Google Fonts, and images from any HTTPS URL; the sandbox blocks every other request.

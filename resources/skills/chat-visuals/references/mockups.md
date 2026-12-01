# UI previews and alternatives

Show one design directly as HTML. Give the chat frame its short title. Put only the actual interface in the preview. Use the screenshot's content and hierarchy to make changes recognizable.

For a request like “show me three options”, put the three designs inside one `vbot-compare` and call the Tool once. This applies to file-backed HTML too. The host supplies letters and keyboard navigation. Keep the same records and scale across designs. Changing the visible panel is browsing. A reply like “B, but smaller” identifies the design.

```html
<vbot-compare aria-label="Agenda layouts">
  <section data-variant="Timeline" class="stack">
    <div><strong>09:30</strong> · Draft review</div>
    <div><strong>14:00</strong> · Planning</div>
  </section>
  <section data-variant="Cards" class="grid">
    <article class="card"><strong>Draft review</strong><time>09:30</time></article>
    <article class="card"><strong>Planning</strong><time>14:00</time></article>
  </section>
</vbot-compare>
```

Give each section a short distinct name without the letter. Keep the same order and names in follow-ups. A solitary design needs only its content.

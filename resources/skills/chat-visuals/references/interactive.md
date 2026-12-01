# Interactive explanations

Use a labeled `vbot-range` when seeing the effect of an adjustment is the point. Its input, numeric readout, presets, reported value and CSS property use the same source. Give it a unique CSS-safe name that is not a theme name such as `accent` or `text`. Use the CSS property inside the preview. This needs no script.

```html
<div class="stack">
  <vbot-range name="spacing" label="Task spacing" min="4" max="24" value="12" unit="px" presets="4,12,24"></vbot-range>
  <div class="card" style="gap:var(--spacing,12px)">
    <span>Draft</span><span>Review</span><span>Approve</span>
  </div>
</div>
```

For calculations or a simulation, use ordinary inline JavaScript and update the preview on the native input event. A named input, select or textarea restores its value and sends changes alongside the user's next message. Use unnamed controls for purely local experiments. A preset you implement yourself must change the actual input and dispatch a bubbling input event. Use `vbot-tabs` for navigation. No submit button is needed.

For a custom setting without a native field, publish a small JSON object with `vbot.setState({mode})`. On the window’s `vbot-restore` event, redraw from `event.detail.mode`. Prefer the host comparison component when the user is just browsing alternatives.

---
name: chat-visuals
description: Show visual previews in the chat. Use when seeing a proposed design, comparing layouts or adjusting a value to see its effect would help the user decide or understand.
compatibility: Requires the show_widget Tool.
---

# Chat visuals

Use `show_widget` for the part of an answer the user needs to see or try. A request to build or edit the actual product still calls for work in that product.

In a Channel or the terminal, describe the design in your reply so the user can see it there. If they ask for a widget to open in the vBot app, show it there as well.

1. Pick the smallest preview that answers the question. Use the user's content and language. Give the widget a short `title` and pass the HTML fragment as `widget_code`.
2. Choose the interaction that fits. The examples below are complete fragments. Adapt the layout to the width of the chat.
3. Continue the conversation from the user's reply. Keep the same letters and names when referring to alternatives. If the user changed a named control and says “like this”, use the values that arrived with the message.

## Show one thing

Show the proposed design on its own. For example, a preview titled “Upcoming appointment” can show the appointment itself:

```html
<article style="border-inline-start:3px solid var(--accent); padding-inline-start:12px">
  <strong>Design review</strong><br>
  <span style="color:var(--muted)">Thursday, 14:00–14:30</span>
</article>
```

## Compare alternatives

Give each design a visible, stable label so the user can reply “B”. Use the same sample content to make the differences visible. These two agenda layouts can be compared directly:

```html
<style>
  .layouts { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,14rem),1fr)); gap:1rem }
  .layouts h3 { font:inherit; font-weight:600; margin:0 0 .5rem }
  .layouts article { background:var(--surface); border:1px solid var(--border); border-radius:.5rem; padding:.6rem }
  .layouts time { color:var(--muted) }
</style>
<div class="layouts">
  <section><h3>A · Schedule list</h3>
    <article><time>09:00</time> Design review<br><time>11:00</time> Planning</article>
  </section>
  <section><h3>B · Appointment cards</h3>
    <article><strong>Design review</strong><br><time>09:00</time></article>
    <article><strong>Planning</strong><br><time>11:00</time></article>
  </section>
</div>
```

## Try a value

Use a labeled, named input for a setting the user might want to keep. Show its effect and units as it changes. Draw the preview from the input on startup and on `input` so restoring the field also restores what the user sees.

```html
<label for="radius">Corner radius</label>
<input id="radius" name="radius_px" type="range" min="0" max="32" value="8">
<output for="radius" id="value"></output>
<div id="sample" style="padding:1rem; margin-top:.5rem; background:var(--surface); border:1px solid var(--accent)">Design review</div>
<script>
  const radius = document.getElementById('radius');
  const value = document.getElementById('value');
  const sample = document.getElementById('sample');
  function draw() {
    value.value = radius.value + ' px';
    sample.style.borderRadius = radius.value + 'px';
  }
  radius.addEventListener('input', draw);
  draw();
</script>
```

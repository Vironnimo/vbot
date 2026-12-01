# Charts

Place a Vega-Lite specification in a JSON script. The host supplies the renderer, axes, legend, SVG accessibility, tooltips and theme. Embed the actual values. Give quantities units, preserve meaningful order and describe what the chart measures.

```html
<script type="application/json" data-vega-lite>
{
  "description": "Completed runs per weekday",
  "data": {"values": [{"day":"Mon","runs":8},{"day":"Tue","runs":12},{"day":"Wed","runs":7}]},
  "mark": {"type":"bar","tooltip":true},
  "encoding": {
    "x": {"field":"day","type":"ordinal","sort":null,"title":"Weekday"},
    "y": {"field":"runs","type":"quantitative","title":"Completed runs"}
  }
}
</script>
```

Use a bar for comparing categories, a line for an ordered series and a point for paired measurements. Simple and layered charts fit the available width automatically; for facet, repeat or concat, set `"width"` on each chart. `data.url` works only for files on the CDNs the sandbox allows; embed other data. Use a concise title in the chat frame. For a small set of exact values, a Markdown table may answer the question directly. If the Tool reports invalid JSON, correct the indicated line and call again.

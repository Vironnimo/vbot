# Diagrams

Use a Mermaid block to show connections, branching or order. The host loads the renderer locally. Prefer a vertical flow in a narrow chat. Keep labels short, name each decision and put its outcomes on the branches. Escape HTML text such as `&` as `&amp;`. Mermaid is checked only when it renders, and an error shows to the user: put labels with punctuation in quotes, such as `A["Save (draft)"]`.

```html
<pre class="mermaid">
flowchart TD
  draft[Draft] --> review{Approved?}
  review -->|Yes| publish[Publish]
  review -->|No| revise[Revise]
  revise --> review
</pre>
```

A sequence diagram works for a handoff between actors. For a simple sequence that reads equally well as a sentence or numbered list, use the chat reply.

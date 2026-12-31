<script>
  import DebugJsonValue from './DebugJsonValue.svelte';
  import { debugJsonEntries } from '$lib/debugView.js';
  import { t } from '$lib/i18n.js';
  import {
    MAX_DEPTH,
    readableFields,
    readableValue,
  } from './readableSearch.js';
  let { value, name = '', depth = 0, focus = null } = $props();
  let open = $state(false);
  let visibleCount = $state(50);
  let entries = $derived(debugJsonEntries(value));
  let next = $derived(focus?.path[depth + 1]);
  let fields = $derived(readableFields(entries, visibleCount, next));
  $effect(() => {
    if (focus?.path[depth + 1] !== undefined) open = true;
  });
  let summary = $derived(
    entries
      ? Array.isArray(value)
        ? `[${entries.length}]`
        : `{${entries.length}}`
      : '',
  );
  // Whitespace-free strings are tokens such as Model ids, ids, URLs, paths,
  // and enum values: code-like, so Mono. Strings with spaces or line breaks
  // are prose and keep the readable Sans treatment.
  let codeString = $derived(typeof value === 'string' && !/\s/.test(value));
  let label = $derived(
    entries && !Array.isArray(value)
      ? [value.role, value.type, value.name ?? value.function?.name]
          .filter((item) => typeof item === 'string')
          .join(' · ')
      : '',
  );
</script>

{#snippet highlight(text, key)}
  {#if focus && next === undefined && focus.key === key}
    {text.slice(0, focus.start)}<mark>{text.slice(focus.start, focus.end)}</mark
    >{text.slice(focus.end)}
  {:else}
    {text}
  {/if}
{/snippet}

{#if entries && depth < MAX_DEPTH}
  <details bind:open class="json-node">
    <summary
      ><span class="json-key">{@render highlight(name, true)}</span>
      <span class="json-count">{summary}</span><span class="json-label"
        >{label}</span
      ></summary
    >
    {#if open}
      <div class="json-children">
        {#each fields as [key, child] (key)}
          <DebugJsonValue
            value={child}
            name={key}
            depth={depth + 1}
            focus={next === key ? focus : null}
          />
        {/each}
        {#if entries.length > fields.length}
          <button type="button" onclick={() => (visibleCount += 50)}
            >{t('debug.showMoreFields', {
              count: entries.length - fields.length,
            })}</button
          >
        {/if}
      </div>
    {/if}
  </details>
{:else}
  <div class="json-leaf">
    <span class="json-key">{@render highlight(name, true)}</span>
    <pre
      class:json-string={typeof value === 'string'}
      class:json-string--code={codeString}>{#if value === ''}<em
          >{t('debug.emptyString')}</em
        >{:else}{@render highlight(readableValue(value), false)}{/if}</pre>
  </div>
{/if}

<style>
  .json-node,
  .json-leaf {
    border-bottom: 1px solid var(--border);
  }
  summary {
    display: list-item;
    cursor: pointer;
    padding: 10px 4px;
    overflow-wrap: anywhere;
    color: var(--text-med);
  }
  summary:focus-visible,
  button:focus-visible {
    outline: 2px solid var(--accent);
  }
  .json-key {
    color: var(--text-hi);
    font: var(--fs-mono-body) var(--font-mono);
  }
  .json-count {
    color: var(--text-lo);
    margin-left: 8px;
    font: var(--fs-mono-body) var(--font-mono);
  }
  /* The label repeats verbatim role/type/name values (for example a function
     name), so it shares the Mono treatment of token values. */
  .json-label {
    margin-left: 12px;
    color: var(--text-med);
    font: var(--fs-mono-sm) var(--font-mono);
  }
  .json-children {
    margin-left: 10px;
    padding-left: 14px;
    border-left: 1px solid var(--border-2);
  }
  .json-leaf {
    padding: 10px 4px;
  }
  pre {
    margin: 6px 0 2px;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    color: var(--text-med);
    font: var(--fs-mono-body)/1.7 var(--font-mono);
  }
  pre.json-string {
    color: var(--text-hi);
    font: var(--fs-body-lg)/1.7 var(--font-ui);
  }
  pre.json-string--code {
    font: var(--fs-mono-body)/1.7 var(--font-mono);
  }
  button {
    min-height: 32px;
    margin: 12px 0;
    padding: 6px 12px;
    background: var(--surface-2);
    color: var(--text-hi);
    border: 1px solid var(--border-2);
    border-radius: var(--r-md);
    font-size: var(--fs-body-sm);
    font-weight: 500;
    cursor: pointer;
  }
  button:hover {
    background: var(--surface-3);
  }
</style>

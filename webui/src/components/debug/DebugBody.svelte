<script>
  import { tick } from 'svelte';
  import { t, activeLocaleTag } from '$lib/i18n.js';
  import { isImeComposing } from '$lib/keyboard.js';
  import { bodyMatchOffsets, debugJsonEntries } from '$lib/debugView.js';
  import Toggle from '../ui/Toggle.svelte';
  import TabList from '../ui/TabList.svelte';
  import CopyButton from '../ui/CopyButton.svelte';
  import Button from '../ui/Button.svelte';
  import DebugJsonValue from './DebugJsonValue.svelte';
  import { readableFields, readableMatches } from './readableSearch.js';

  let { inspection, idPrefix = 'debug-body' } = $props();
  let view = $state('readable');
  let wrap = $state(true);
  let query = $state('');
  let content = $state(null);
  let visibleCount = $state(50);
  let raw = $derived(inspection.raw);
  let parsed = $derived(inspection.parsed);
  let parseable = $derived(parsed !== undefined);
  let entries = $derived(debugJsonEntries(parsed));
  let effectiveView = $derived(parseable ? view : 'raw');
  let text = $derived(
    effectiveView === 'formatted' ? inspection.formatted : raw,
  );
  let reading = $derived(effectiveView === 'readable');
  let matches = $derived(
    reading && query
      ? readableMatches(parsed, query)
      : bodyMatchOffsets(text, query),
  );
  let match = $derived({ index: 0, target: matches.at(0) });
  let offset = $derived(reading ? -1 : (match.target ?? -1));
  let focus = $derived(reading ? match.target : null);
  let fields = $derived(readableFields(entries, visibleCount, focus?.path[0]));
  let tabs = $derived([
    { id: 'readable', label: t('debug.readable') },
    { id: 'formatted', label: t('debug.formatted') },
    { id: 'raw', label: t('debug.streamRaw') },
  ]);

  async function find(event) {
    query = event.currentTarget.value;
    await revealMatch();
  }
  async function revealMatch() {
    await tick();
    content
      ?.querySelector('mark')
      ?.scrollIntoView?.({ block: 'center', inline: 'nearest' });
  }
  function nextMatch(direction) {
    if (!matches.length) return;
    const index = (match.index + direction + matches.length) % matches.length;
    // Even the only match might have been folded since it was revealed.
    match = { index, target: matches.at(index) };
    void revealMatch();
  }
  function changeView(value) {
    view = value;
    query = '';
  }
</script>

<section class="debug-body debug-view__detail-section">
  <div class="body-toolbar">
    <h4 class="debug-view__detail-heading">{t('debug.requestBody')}</h4>
    <span class="body-size"
      >{t('debug.bodyBytes', {
        count: new Intl.NumberFormat(activeLocaleTag()).format(
          inspection.bytes,
        ),
      })}</span
    >
    {#if parseable}
      <TabList
        items={tabs}
        value={effectiveView}
        ariaLabel={t('debug.bodyView')}
        appearance="segmented"
        density="compact"
        {idPrefix}
        class="debug-view__body-tab-list"
        onChange={changeView}
      />
    {/if}
    <CopyButton text={raw} label={t('debug.copyRawBody')} />
  </div>
  <div class="body-search">
    <input
      type="search"
      value={query}
      oninput={find}
      onkeydown={(event) => {
        if (event.key === 'Enter' && !isImeComposing(event)) {
          event.preventDefault();
          nextMatch(event.shiftKey ? -1 : 1);
        }
      }}
      aria-label={t('debug.findBody')}
      placeholder={t('debug.findBody')}
    />
    {#if query}
      <span aria-live="polite"
        >{t('debug.matchCount', {
          current: matches.length ? match.index + 1 : 0,
          total: matches.length,
        })}</span
      >
      <Button
        variant="tertiary"
        icon
        ariaLabel={t('debug.previousMatch')}
        tooltip={t('debug.previousMatchShortcut')}
        disabled={!matches.length}
        onClick={() => nextMatch(-1)}>↑</Button
      >
      <Button
        variant="tertiary"
        icon
        ariaLabel={t('debug.nextMatch')}
        tooltip={t('debug.nextMatchShortcut')}
        disabled={!matches.length}
        onClick={() => nextMatch(1)}>↓</Button
      >
    {/if}
    {#if effectiveView !== 'readable'}
      <label class="body-wrap"
        ><Toggle
          size="sm"
          checked={wrap}
          onChange={(value) => (wrap = value)}
          ariaLabel={t('debug.wrapLines')}
        />{t('debug.wrapLines')}</label
      >
    {/if}
  </div>
  <!-- svelte-ignore a11y_no_noninteractive_tabindex (The scrollable payload must be keyboard reachable, including non-JSON bodies.) -->
  <div
    aria-label={parseable ? undefined : t('debug.requestBody')}
    bind:this={content}
    class="body-content"
    role={parseable ? 'tabpanel' : 'region'}
    id={parseable ? `${idPrefix}-panel-${effectiveView}` : undefined}
    aria-labelledby={parseable ? `${idPrefix}-tab-${effectiveView}` : undefined}
    tabindex="0"
  >
    {#if !raw}
      <p class="body-note">{t('debug.emptyBody')}</p>
    {:else if effectiveView === 'readable'}
      <p class="body-note">
        {#if entries}
          {@const count = new Intl.NumberFormat(activeLocaleTag()).format(
            entries.length,
          )}
          <strong
            >{Array.isArray(parsed)
              ? t('debug.arrayRoot', { count })
              : t('debug.objectRoot', { count })}</strong
          >
        {/if}
        {t('debug.readableHint')}
      </p>
      {#if entries}
        {#each fields as [key, value] (key)}
          <DebugJsonValue
            {value}
            name={key}
            focus={focus?.path[0] === key ? focus : null}
          />
        {/each}
        {#if entries.length > fields.length}
          <Button variant="tertiary" onClick={() => (visibleCount += 50)}
            >{t('debug.showMoreFields', {
              count: entries.length - fields.length,
            })}</Button
          >
        {/if}
      {:else}
        <DebugJsonValue value={parsed} {focus} />
      {/if}
    {:else}
      <pre
        class="debug-view__code-block"
        class:debug-view__code-block--raw={effectiveView === 'raw'}
        class:debug-view__code-block--formatted={effectiveView === 'formatted'}
        class:body-wrapped={wrap}>{#if offset >= 0}{text.slice(0, offset)}<mark
            >{text.slice(offset, offset + query.length)}</mark
          >{text.slice(offset + query.length)}{:else}{text}{/if}</pre>
    {/if}
  </div>
</section>

<style>
  .debug-body {
    display: flex;
    flex-direction: column;
    min-height: 0;
    flex: 1;
  }
  .body-toolbar,
  .body-search {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 10px 18px;
    flex-wrap: wrap;
    border-bottom: 1px solid var(--border);
  }
  .body-toolbar h4 {
    font-size: var(--fs-body-md);
    font-weight: 500;
  }
  .body-size {
    color: var(--text-lo);
    font-size: var(--fs-label-sm);
    font-variant-numeric: tabular-nums;
    margin-right: auto;
  }
  .body-search {
    gap: 6px;
    padding-block: 8px;
  }
  .body-search > input {
    min-width: 120px;
    flex: 1;
    padding: 6px 0;
    border: 0;
    background: transparent;
    color: var(--text-hi);
    font: var(--fs-body-sm) var(--font-ui);
  }
  .body-search input::placeholder {
    color: var(--text-med);
  }
  .body-search > span,
  .body-wrap {
    color: var(--text-med);
    font-size: var(--fs-label-sm);
  }
  .body-wrap {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .body-content {
    min-height: 0;
    flex: 1;
    overflow: auto;
    padding: 16px 20px 28px;
    background: var(--bg);
    user-select: text;
  }
  .body-note {
    color: var(--text-med);
    font-size: var(--fs-body-sm);
    line-height: 1.6;
    margin: 0 0 14px;
  }
  pre {
    margin: 0;
    color: var(--text-hi);
    font: var(--fs-mono-body)/1.75 var(--font-mono);
    white-space: pre;
    tab-size: 2;
  }
  pre.body-wrapped {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  .body-content :global(mark) {
    color: var(--on-accent);
    background: var(--accent);
    outline: 2px solid var(--accent);
  }
  input:focus-visible,
  .body-content:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: -2px;
  }
</style>

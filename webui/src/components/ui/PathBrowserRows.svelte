<script>
  import { t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';
  let { browser, multiple, rowId, focusList } = $props();
</script>

{#each browser.rows as row, index (row.key)}
  {#if row.group && row.group !== browser.rows[index - 1]?.group}
    <div class="path-browser__group" aria-hidden="true">
      {row.group === 'projects'
        ? t('pathPicker.projects')
        : t('pathPicker.locations')}
    </div>
  {/if}
  <button
    id={rowId(index)}
    type="button"
    tabindex="-1"
    class="path-browser__row"
    class:active={multiple
      ? browser.selectedKeys.includes(row.key)
      : index === browser.activeIndex}
    class:path-browser__cursor={multiple && index === browser.activeIndex}
    class:path-browser__row--hidden={row.entry?.hidden}
    role="option"
    aria-selected={multiple
      ? browser.selectedKeys.includes(row.key)
      : index === browser.activeIndex}
    aria-label={row.entry
      ? row.entry.kind === 'directory'
        ? t('pathPicker.folder', { name: row.label })
        : t('pathPicker.file', { name: row.label })
      : undefined}
    onclick={(event) => {
      const enterFolder = Boolean(
        event.target.closest?.('.path-browser__open'),
      );
      browser.pick(row, {
        extend: event.shiftKey,
        toggle:
          event.ctrlKey ||
          event.metaKey ||
          (event.pointerType === 'touch' && multiple && !enterFolder),
        enterFolder,
      });
      focusList();
    }}
    ondblclick={(event) => {
      if (!event.ctrlKey && !event.metaKey && !event.shiftKey)
        browser.open(row);
    }}
  >
    {#if row.entry?.kind === 'file'}
      <svg
        class="path-browser__icon"
        viewBox="0 0 16 16"
        width="14"
        height="14"
        aria-hidden="true"
      >
        <path
          d="M3.5 1.75h6l3 3v9.5h-9z M9.5 1.75v3h3"
          fill="none"
          stroke="currentColor"
          stroke-width="1.2"
          stroke-linejoin="round"
        />
      </svg>
    {:else}
      <svg
        class="path-browser__icon"
        viewBox="0 0 16 16"
        width="14"
        height="14"
        aria-hidden="true"
      >
        <path
          d="M1.75 3.5h4.1l1.5 1.6h6.9v7.4H1.75z"
          fill="none"
          stroke="currentColor"
          stroke-width="1.3"
          stroke-linejoin="round"
        />
      </svg>
    {/if}
    <span
      class="path-browser__name"
      class:path-browser__name--code={Boolean(row.entry) ||
        row.key.startsWith('root:')}>{row.label}</span
    >
    {#if row.detail}
      <span class="path-browser__detail">{row.detail}</span>
    {/if}
    {#if row.entry?.link}
      <span class="path-browser__badge">{t('pathPicker.link')}</span>
    {/if}
    {#if row.entry?.kind === 'directory'}
      <span
        class="path-browser__open"
        use:tooltip={{ text: t('pathPicker.openFolder') }}
        aria-hidden="true"
        ><svg
          width="14"
          height="14"
          viewBox="0 0 16 16"
          fill="none"
          stroke="currentColor"
          stroke-width="1.5"><path d="m6 3 5 5-5 5" /></svg
        ></span
      >
    {/if}
  </button>
{/each}

<style>
  .path-browser__open {
    display: grid;
    place-items: center;
    align-self: stretch;
    margin-left: auto;
    min-width: 32px;
    color: var(--text-med);
  }
  .path-browser__open:hover {
    background: var(--surface-3);
    color: var(--text-hi);
  }
  .path-browser__group {
    padding: 8px 8px 4px;
    color: var(--text-lo);
    font-size: var(--fs-label-sm);
    font-weight: 600;
  }

  .path-browser__group:not(:first-child) {
    margin-top: 6px;
  }

  /* Rows open on a double click, which must not select their text. */
  .path-browser__row {
    display: flex;
    width: 100%;
    min-width: 0;
    min-height: 30px;
    align-items: center;
    gap: 8px;
    padding: 4px 8px;
    border: 0;
    border-radius: var(--r-sm);
    color: var(--text-hi);
    background: transparent;
    font-size: var(--fs-body-md);
    text-align: left;
    user-select: none;
  }

  .path-browser__row:hover {
    background: var(--surface-3);
  }

  .path-browser__row.active {
    color: var(--text-hi);
    background: var(--accent-12);
    box-shadow: inset 3px 0 var(--accent);
  }

  .path-browser__row--hidden {
    color: var(--text-lo);
  }

  .path-browser__icon {
    flex: none;
    color: var(--text-lo);
  }

  .path-browser__name {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .path-browser__name--code {
    font-family: var(--font-mono);
    font-size: var(--fs-mono-body);
  }

  .path-browser__detail {
    min-width: 0;
    flex: 1;
    overflow: hidden;
    color: var(--text-lo);
    font-family: var(--font-mono);
    font-size: var(--fs-mono-xs);
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .path-browser__badge {
    flex: none;
    margin-left: auto;
    color: var(--text-lo);
    font-size: var(--fs-label-sm);
  }
</style>

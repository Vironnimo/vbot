<script>
  // "All" and "None" for a selection list's head line (`.s-check-panel`),
  // after its count: two joined buttons with an icon each. They act on what
  // the list shows, so a filtered list names that in their labels. The
  // owner decides what selecting everything means.
  import { t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';

  const noop = () => {};

  let {
    filtered = false,
    disabled = false,
    onAll = noop,
    onNone = noop,
  } = $props();

  let allLabel = $derived(
    filtered ? t('common.selection.allShown') : t('common.selection.allHint'),
  );
  let noneLabel = $derived(
    filtered ? t('common.selection.noneShown') : t('common.selection.noneHint'),
  );
</script>

<div
  class="selection-actions"
  role="group"
  aria-label={t('common.selection.group')}
>
  <button
    type="button"
    class="selection-actions__button"
    aria-label={allLabel}
    data-select-all
    {disabled}
    use:tooltip={allLabel}
    onclick={() => onAll()}
    ><svg
      width="14"
      height="14"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      stroke-width="1.6"
      stroke-linecap="round"
      stroke-linejoin="round"
      aria-hidden="true"
      ><path d="M1.5 8.5l3 3 6-7" /><path d="M8.5 11.5l6-7" /></svg
    >{t('common.selection.all')}</button
  >
  <button
    type="button"
    class="selection-actions__button"
    aria-label={noneLabel}
    data-select-none
    {disabled}
    use:tooltip={noneLabel}
    onclick={() => onNone()}
    ><svg
      width="14"
      height="14"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      stroke-width="1.6"
      stroke-linecap="round"
      aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8" /></svg
    >{t('common.selection.none')}</button
  >
</div>

<style>
  .selection-actions {
    display: inline-flex;
    flex: none;
    border: 1px solid var(--border-2);
    border-radius: var(--r-md);
    overflow: hidden;
  }

  .selection-actions__button {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    min-height: 26px;
    padding: 0 9px;
    border: 0;
    color: var(--text-med);
    background: transparent;
    font: 500 var(--fs-body-sm) / 1 var(--font-ui);
    cursor: pointer;
  }

  .selection-actions__button + .selection-actions__button {
    border-left: 1px solid var(--border-2);
  }

  .selection-actions__button:hover:not(:disabled) {
    color: var(--text-hi);
    background: var(--surface-2);
  }

  .selection-actions__button:focus-visible {
    position: relative;
    outline: none;
    box-shadow: var(--focus-ring);
  }

  .selection-actions__button:disabled {
    cursor: default;
    opacity: 0.5;
  }
</style>

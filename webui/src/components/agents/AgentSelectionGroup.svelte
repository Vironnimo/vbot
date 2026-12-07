<script module>
  // The filter every selection list applies to its rows: all members whose
  // name or detail contains the text.
  export function filterSelectionItems(list, text) {
    const needle = text.trim().toLocaleLowerCase();
    if (!needle) return list;
    return list.filter((item) =>
      [
        item.name,
        item.detailTitle,
        item.detail,
        ...(item.detailRows ?? []).map((row) => row.value),
      ]
        .filter(Boolean)
        .join(' ')
        .toLocaleLowerCase()
        .includes(needle),
    );
  }
</script>

<script>
  // One selection list (Skills, Identity Agents, Project Agents, Skill access)
  // as a shared Checkbox group (styles/settings/sections.css): a head with the
  // group checkbox, the title and the selection count, then one single-line
  // row per member. The caller owns the selection policy (wildcards and what
  // selecting a whole group means) and the filter text shared by the groups
  // of a section.
  //
  // A row shows the member's name and at most one short state at its end
  // (`{text, tone}`). The member's `detail` (a description) is never rendered
  // inline: it appears only in the row's tooltip on hover or keyboard focus,
  // headed by an optional `detailTitle` (a display name beside an id) and
  // followed by optional `detailRows` (`{label, value, mono}`) and
  // `lockedReason` for a locked member (a fixed grant: shown, not
  // changeable). The filter matches all of them. A member may carry one inline action. With `onOpen`, the
  // member's name opens it elsewhere and only the box toggles. With
  // `onContextMenu(item, event)`, a right click on the row or the context
  // menu key on its controls asks the caller for the member's menu (the
  // event's default is already prevented); a member with `menuButton`
  // (`{ariaLabel, tooltip}`) also gets a "⋯" button at the row end that asks for the
  // same menu, shown while the row is hovered or focused (always on touch
  // screens).
  //
  // `layout="chips"` draws a short target set (Sub-Agent targets, Used by)
  // as one `.cfg-row` of a `.cfg-rows` list (styles/settings/cards.css): the
  // title, count and optional group checkbox on the left, one chip per
  // member on the right (webui/design.md -> Configuration page design
  // requirement). It has no inline actions, or menus.
  import { isContextMenuKey } from '../ui/contextMenu.js';
  import { tooltip } from '$lib/tooltip.js';
  import Button from '../ui/Button.svelte';
  import Checkbox from '../ui/Checkbox.svelte';
  import { t } from '$lib/i18n.js';

  const noop = () => {};
  const uid = $props.id();

  let {
    title = '',
    titleId,
    items = [],
    query = '',
    allLabel = '',
    toggleLabel = (name) => name,
    emptyLabel = '',
    contentId = undefined,
    groupToggle = true,
    onToggle = noop,
    onSetAll = noop,
    onOpen = null,
    onAction = noop,
    onContextMenu = null,
    layout = 'list',
    class: className = '',
  } = $props();

  // A row may count differently from its checkbox (a Skill shared with an Agent
  // whose own selection blocks it is checked but not counted).
  let selectedCount = $derived(
    items.filter((item) => item.counted ?? item.allowed).length,
  );
  let changeable = $derived(items.filter((item) => !item.locked));
  let changeableSelected = $derived(
    changeable.filter((item) => item.allowed).length,
  );
  let groupState = $derived(
    changeable.length > 0 && changeableSelected === changeable.length
      ? 'on'
      : changeableSelected > 0
        ? 'mixed'
        : 'off',
  );
  let visibleItems = $derived(filterSelectionItems(items, query));

  function stateId(index) {
    return `${uid}-state-${index}`;
  }

  // At the cursor: a card headed by the member's complete name (or its
  // display name) with the description, detail rows and why a locked member
  // cannot change; a member without details shows only a clipped name.
  function rowTooltip(item, alignTo = '.s-check-row__name') {
    const text = item.detail || '';
    const rows = [
      ...(item.detailRows ?? []),
      ...(item.locked && item.lockedReason
        ? [{ value: item.lockedReason }]
        : []),
    ];
    const placement = { placement: 'pointer', alignTo };
    if (!item.detailTitle && !text && rows.length === 0) {
      return {
        text: item.name,
        whenTruncated: true,
        ...placement,
      };
    }
    return { title: item.detailTitle || item.name, text, rows, ...placement };
  }

  function rowContextMenu(item) {
    if (!onContextMenu) return undefined;
    return (event) => {
      event.preventDefault();
      onContextMenu(item, event);
    };
  }

  function controlKeydown(item) {
    if (!onContextMenu) return undefined;
    return (event) => {
      if (!isContextMenuKey(event)) return;
      event.preventDefault();
      onContextMenu(item, event);
    };
  }
</script>

{#snippet memberName(item)}
  <span class="s-check-row__name">{item.name}</span>
{/snippet}

{#snippet memberMenu(item)}
  {#if onContextMenu && item.menuButton}
    <Button
      variant="tertiary"
      icon
      class="s-check-item__menu"
      ariaLabel={item.menuButton.ariaLabel}
      tooltip={item.menuButton.tooltip}
      aria-haspopup="menu"
      onClick={(event) => onContextMenu(item, event)}
      ><svg
        width="16"
        height="16"
        viewBox="0 0 16 16"
        fill="currentColor"
        aria-hidden="true"
        ><circle cx="3.5" cy="8" r="1.25" /><circle
          cx="8"
          cy="8"
          r="1.25"
        /><circle cx="12.5" cy="8" r="1.25" /></svg
      ></Button
    >
  {/if}
{/snippet}

{#snippet memberState(item, index)}
  {#if item.state?.text}
    <span
      id={stateId(index)}
      class="s-check-row__state"
      class:s-check-row__state--warn={item.state.tone === 'warn'}
      >{item.state.text}</span
    >
  {/if}
{/snippet}

{#if layout === 'chips'}
  <div
    class={['cfg-row', 'agents-selection--chips', className]
      .filter(Boolean)
      .join(' ')}
    role="group"
    aria-labelledby={titleId}
  >
    <div class="cfg-row__label agents-selection__label">
      {#if groupToggle && changeable.length > 1}
        <Checkbox
          checked={groupState === 'on'}
          indeterminate={groupState === 'mixed'}
          ariaLabel={allLabel}
          onChange={onSetAll}
        />
      {:else if groupToggle}
        <!-- Keeps the title on the column of the titles beside a Checkbox. -->
        <span class="agents-selection__box-space" aria-hidden="true"></span>
      {/if}
      <span id={titleId}>{title}</span>
      <span class="cfg-count">{selectedCount}/{items.length}</span>
    </div>
    <div class="cfg-chips" id={contentId}>
      {#if items.length === 0}
        <span class="agents-selection__note">{emptyLabel}</span>
      {:else if visibleItems.length === 0}
        <span class="agents-selection__note">{t('access.noMatches')}</span>
      {:else}
        {#each visibleItems as item, index (item.key ?? item.name)}
          <span
            class="agents-selection__chip"
            use:tooltip={rowTooltip(item, '.checkbox__label')}
          >
            <Checkbox
              variant="chip"
              checked={item.allowed}
              locked={item.locked}
              ariaLabel={toggleLabel(item.name, item)}
              aria-describedby={item.state?.text ? stateId(index) : undefined}
              onChange={(next) => onToggle(item.name, next, item)}
            >
              {item.name}
              {@render memberState(item, index)}
            </Checkbox>
          </span>
        {/each}
      {/if}
    </div>
  </div>
{:else}
  <section
    class={['s-group', 's-check-group', className].filter(Boolean).join(' ')}
    aria-labelledby={titleId}
  >
    <div class="s-check-group__head">
      {#if groupToggle && changeable.length > 0}
        <Checkbox
          checked={groupState === 'on'}
          indeterminate={groupState === 'mixed'}
          ariaLabel={allLabel}
          onChange={onSetAll}
        />
      {:else if groupToggle}
        <span class="s-check-group__head-space" aria-hidden="true"></span>
      {/if}
      <h4 class="s-check-group__title" id={titleId}>{title}</h4>
      <span class="s-check-group__count">
        {selectedCount}/{items.length}
      </span>
    </div>
    <div class="s-check-group__rows" id={contentId}>
      {#if items.length === 0}
        <p class="s-check-group__note">{emptyLabel}</p>
      {:else if visibleItems.length === 0}
        <p class="s-check-group__note">
          {t('access.noMatches')}
        </p>
      {:else}
        {#each visibleItems as item, index (item.key ?? item.name)}
          <!-- svelte-ignore a11y_no_static_element_interactions (Right click anywhere on the row, including a locked row's disabled box; the context menu key on the row's controls is the keyboard path.) -->
          <div
            class="s-check-item"
            class:s-check-item--inert={item.locked && !onOpen && !item.action}
            use:tooltip={rowTooltip(item)}
            oncontextmenu={rowContextMenu(item)}
          >
            {#if onOpen}
              <Checkbox
                class="s-check-item__box"
                checked={item.allowed}
                disabled={item.locked}
                ariaLabel={toggleLabel(item.name, item)}
                aria-describedby={item.state?.text ? stateId(index) : undefined}
                onkeydown={controlKeydown(item)}
                onChange={(next) => onToggle(item.name, next, item)}
              />
              <button
                type="button"
                class="s-check-item__open"
                data-item-key={item.key ?? item.name}
                onclick={() => onOpen(item)}
                onkeydown={controlKeydown(item)}
              >
                {@render memberName(item)}
              </button>
              {@render memberState(item, index)}
              {@render memberMenu(item)}
            {:else}
              <Checkbox
                class="s-check-row"
                checked={item.allowed}
                disabled={item.locked}
                ariaLabel={toggleLabel(item.name, item)}
                aria-describedby={item.state?.text ? stateId(index) : undefined}
                onkeydown={controlKeydown(item)}
                onChange={(next) => onToggle(item.name, next, item)}
              >
                {@render memberName(item)}
                {@render memberState(item, index)}
              </Checkbox>
              {#if item.action}
                <Button
                  variant="tertiary"
                  class="s-check-item__action"
                  ariaLabel={item.action.ariaLabel || undefined}
                  onClick={() => onAction(item)}>{item.action.label}</Button
                >
              {/if}
              {@render memberMenu(item)}
            {/if}
          </div>
        {/each}
      {/if}
    </div>
  </section>
{/if}

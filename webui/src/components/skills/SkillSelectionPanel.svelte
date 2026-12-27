<script>
  // The Skills of one Agent or Project as selection groups (one
  // AgentSelectionGroup per group) in one panel whose head carries the active
  // count, an optional "add new skills automatically" switch and an optional
  // filter; `columns` flows the groups through columns, else one column.
  // Callers own what toggling means; the Skills manager, the Agent editor and
  // the Project editor share this one presentation. `onContextMenu(groupId,
  // item, event)` offers a row's context menu (see AgentSelectionGroup), also
  // from a "⋯" button on every row, so a Skill's actions are found where it
  // is seen. With `onSetItems(items, on)` the head offers All / None for the
  // changeable Skills the filter shows. Its layout comes
  // from the shared `.s-check-panel` styles
  // (styles/settings/sections.css).
  import { t } from '$lib/i18n.js';
  import AgentSelectionGroup, {
    filterSelectionItems,
  } from '../agents/AgentSelectionGroup.svelte';
  import SelectionActions from '../ui/SelectionActions.svelte';
  import EmptyState from '../ui/EmptyState.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import TextField from '../ui/TextField.svelte';
  import Toggle from '../ui/Toggle.svelte';

  const noop = () => {};
  const uid = $props.id();

  let {
    groups = [],
    active = 0,
    total = 0,
    query = '',
    showFilter = false,
    onQuery = noop,
    autoAdd = null,
    onToggle = noop,
    onSetAll = noop,
    onSetItems = null,
    onOpen = null,
    onContextMenu = null,
    columns = false,
    emptyTitle = '',
    emptyHelp = '',
    class: className = '',
  } = $props();

  let menuGroups = $derived(
    onContextMenu
      ? groups.map((group) => ({
          ...group,
          items: group.items.map((item) => ({
            ...item,
            menuButton: {
              ariaLabel: t('skills.menu.label', { name: item.name }),
              tooltip: t('skills.menu.more'),
            },
          })),
        }))
      : groups,
  );

  let visibleGroups = $derived(
    query.trim()
      ? menuGroups.filter(
          (group) => filterSelectionItems(group.items, query).length > 0,
        )
      : menuGroups,
  );
  // Every changeable Skill the filter shows, once (a Skill can appear in
  // more than one group).
  let shownItems = $derived([
    ...new Map(
      visibleGroups
        .flatMap((group) => filterSelectionItems(group.items, query))
        .filter((item) => !item.locked)
        .map((item) => [item.name, item]),
    ).values(),
  ]);
</script>

<div
  class={['skills-selection', 's-check-panel', className]
    .filter(Boolean)
    .join(' ')}
>
  {#if total > 0 || autoAdd}
    <div class="s-check-panel__head">
      <div class="s-check-panel__line">
        <span class="s-check-panel__meta" aria-live="polite"
          >{t('skills.panel.count', { active, total })}</span
        >
        {#if onSetItems && total > 0}
          <SelectionActions
            filtered={Boolean(query.trim())}
            disabled={shownItems.length === 0}
            onAll={() => onSetItems(shownItems, true)}
            onNone={() => onSetItems(shownItems, false)}
          />
        {/if}
        {#if autoAdd}
          <label class="skills-selection__auto">
            <Toggle
              size="sm"
              checked={autoAdd.checked}
              ariaLabel={t('skills.panel.autoAdd')}
              onChange={autoAdd.onChange}
            />
            <span>{t('skills.panel.autoAdd')}</span>
          </label>
          <InfoHint text={t('skills.panel.autoAddHelp')} />
        {/if}
        {#if showFilter && (total > 1 || query)}
          <TextField
            type="search"
            class="s-check-panel__filter"
            value={query}
            placeholder={t('skills.panel.filterPlaceholder')}
            ariaLabel={t('skills.panel.filter')}
            onInput={onQuery}
          />
        {/if}
      </div>
    </div>
  {/if}
  {#if groups.length === 0}
    <div class="s-check-panel__empty">
      <EmptyState
        density="compact"
        title={emptyTitle}
        description={emptyHelp}
      />
    </div>
  {:else if visibleGroups.length === 0}
    <div class="s-check-panel__empty">
      <EmptyState density="compact" title={t('skills.noMatches')} />
    </div>
  {:else}
    <div
      class="s-check-groups"
      style={columns ? undefined : '--s-check-columns: 1'}
    >
      {#each visibleGroups as group (group.id)}
        <AgentSelectionGroup
          title={group.title}
          titleId={`${uid}-${group.id}`}
          items={group.items}
          {query}
          allLabel={group.allLabel}
          toggleLabel={(name) => t('skills.panel.toggle', { name })}
          onToggle={(name, next, item) => onToggle(group.id, name, next, item)}
          onSetAll={(next) => onSetAll(group.id, next)}
          {onOpen}
          onContextMenu={onContextMenu &&
            ((item, event) => onContextMenu(group.id, item, event))}
        />
      {/each}
    </div>
  {/if}
</div>

<style>
  .skills-selection__auto {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    color: var(--text-med);
    font: 500 var(--fs-body-sm) / 1.4 var(--font-ui);
    cursor: pointer;
  }
</style>

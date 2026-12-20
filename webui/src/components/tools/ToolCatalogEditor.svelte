<script>
  import Checkbox from '../ui/Checkbox.svelte';
  import EmptyState from '../ui/EmptyState.svelte';
  import SelectionActions from '../ui/SelectionActions.svelte';
  import ToolReadinessNotice from '../ui/ToolReadinessNotice.svelte';
  import { EXTENSIONS_TOOL_GROUP, groupToolCatalog } from '$lib/toolAccess.js';
  import { t } from '$lib/i18n.js';
  import { floatingHoverCard, tooltip } from '$lib/tooltip.js';

  // Presentation only: each owner supplies its policy projection and mutations.
  // The list is one panel (`.s-check-panel`): `intro` renders a line of the
  // owner's settings at the top of its head, above the selection line: the
  // count, All / None, `toolbar` and the search. All / None act on the Tools
  // the search shows, through `onSetAll(enabled, members)` or else
  // `onToggleGroup`; without either they are left out.
  // `rowAction(tool)` renders one compact control at the end of each Tool row,
  // outside the row's hover card; without it the rows have no action column.
  // An owner whose checkboxes mean something other than access names the
  // count with `summaryLabel` and leaves out the access fact of each card.
  let {
    items = [],
    disabled = false,
    onToggle,
    onToggleGroup,
    onSetAll,
    toggleLabel = (tool) => tool.name,
    summaryLabel = (enabled, total) =>
      t('toolAccess.selectionCount', { enabled, total }),
    intro,
    toolbar,
    details,
    rowAction,
    onOpenExtensions,
  } = $props();
  const catalogId = $props.id();
  let search = $state('');
  // The Live call Tools lead because only the Live voice editors list them.
  // Families of Extensions follow the built-in ones, then the Extensions
  // group, then Individual Tools.
  const order = [
    'live',
    'files',
    'execution',
    'web',
    'sessions',
    'planning',
    'skills',
    'media',
    'vbot',
  ];
  let allGroups = $derived(
    groupToolCatalog(items).sort((a, b) => rank(a.id) - rank(b.id)),
  );
  let groups = $derived(
    allGroups
      .map((group) => ({
        ...group,
        members: group.members.filter((tool) =>
          [
            tool.name,
            toolDescription(tool),
            toolExtension(tool),
            familyLabel(group),
          ]
            .join(' ')
            .toLocaleLowerCase()
            .includes(search.trim().toLocaleLowerCase()),
        ),
      }))
      .filter((group) => group.members.length),
  );
  let enabledCount = $derived(items.filter((tool) => tool.allowed).length);
  let visibleMembers = $derived(groups.flatMap((group) => group.members));
  let setAll = $derived(
    onSetAll ??
      (onToggleGroup && ((next, members) => onToggleGroup(members, next))),
  );

  function toolDescription(tool) {
    if (!tool.is_app) return tool.description;
    return tool.summary === tool.name ? '' : tool.summary;
  }

  function rank(id) {
    const i = order.indexOf(id);
    if (i >= 0) return i;
    if (!id) return order.length + 2;
    return order.length + (id === EXTENSIONS_TOOL_GROUP ? 1 : 0);
  }
  function familyLabel(group) {
    const labels = {
      live: t('toolAccess.family.live'),
      files: t('toolAccess.family.files'),
      execution: t('toolAccess.family.execution'),
      web: t('toolAccess.family.web'),
      sessions: t('toolAccess.family.sessions'),
      planning: t('toolAccess.family.planning'),
      skills: t('toolAccess.family.skills'),
      media: t('toolAccess.family.media'),
      vbot: t('toolAccess.family.vbot'),
      [EXTENSIONS_TOOL_GROUP]: t('toolAccess.family.extensions'),
    };
    return !group.family
      ? t('toolAccess.family.individual')
      : (labels[group.id] ??
          group.members.find((tool) => tool.family_label)?.family_label ??
          group.id);
  }
  // One short state per row, most important first; the full story lives in
  // the hover card. Unavailable is an amber mark whose reason the hover card
  // gives. A family whose Tools are all unavailable marks its header instead.
  function toolStatus(tool, group) {
    if (tool.ready === false && !familyUnavailable(group))
      return {
        text: t('toolAccess.unavailable'),
        unavailable: true,
      };
    if (tool.automatic) return { text: t('toolAccess.automatic') };
    return null;
  }
  // Facts every Tool card states: who provides the Tool (built in, or the
  // id of its Extension).
  function toolExtension(tool) {
    return typeof tool.extension === 'string' ? tool.extension : '';
  }
  function familyUnavailable(group) {
    return group.members.every((tool) => tool.ready === false);
  }
  // The header mark's tooltip: the state, and the reason when every Tool of
  // the family gives the same one.
  function familyUnavailableHint(group) {
    const hints = new Set(
      group.members.map((tool) =>
        typeof tool.readiness_hint === 'string'
          ? tool.readiness_hint.trim()
          : '',
      ),
    );
    const [hint] = hints;
    return hints.size === 1 && hint
      ? { title: t('toolAccess.unavailable'), text: hint }
      : t('toolAccess.unavailable');
  }
  // Automatic Tools follow other choices, so they decide a Checkbox's state
  // only where nothing else does.
  function selectionState(tools) {
    const ordinary = tools.filter((tool) => !tool.automatic);
    const members = ordinary.length ? ordinary : tools;
    const count = members.filter((tool) => tool.allowed).length;
    return members.length && count === members.length
      ? 'on'
      : count
        ? 'mixed'
        : 'off';
  }
  function familyState(group) {
    return selectionState(group.members);
  }
</script>

<!-- The amber mark of an unavailable Tool or family. -->
{#snippet unavailableMark()}
  <svg
    class="tool-catalog-unavailable__mark"
    width="14"
    height="14"
    viewBox="0 0 16 16"
    fill="none"
    stroke="currentColor"
    stroke-width="1.4"
    stroke-linecap="round"
    aria-hidden="true"
    ><circle cx="8" cy="8" r="6.3" /><path d="M8 4.8v3.6" /><circle
      cx="8"
      cy="11"
      r="0.4"
      fill="currentColor"
    /></svg
  >
{/snippet}

<!-- The Tool's Checkbox row; the wrapper anchors its hover card. -->
{#snippet toolRow(tool, status, source)}
  {@const description = toolDescription(tool)}
  <div
    class="tool-access-chip-wrap"
    class:is-unavailable={tool.ready === false}
  >
    <Checkbox
      class="s-check-row tool-access-chip"
      checked={tool.allowed}
      ariaLabel={toggleLabel(tool)}
      aria-describedby={status ? `${catalogId}-${tool.name}-status` : undefined}
      data-tool-name={tool.name}
      data-tool-access-toggle
      {disabled}
      onChange={(next) => onToggle(tool, next)}
    >
      <span class="s-check-row__name">{tool.name}</span>
      {#if source}<span class="tool-catalog-source">{source}</span>{/if}
      {#if status?.unavailable}
        <span
          id="{catalogId}-{tool.name}-status"
          class="s-check-row__state tool-catalog-unavailable"
          role="img"
          aria-label={status.text}>{@render unavailableMark()}</span
        >
      {:else if status}
        <span id="{catalogId}-{tool.name}-status" class="s-check-row__state"
          >{status.text}</span
        >
      {/if}
    </Checkbox>
    <div class="floating-card tool-access-tip" use:floatingHoverCard>
      <strong>{tool.name}</strong>
      {#if description}<p>{description}</p>{/if}
      {#if tool.is_app}<p>{t('toolAccess.activation.app')}</p>{/if}
      <dl class="tool-access-facts">
        <div>
          <dt>{t('toolAccess.facts.source')}</dt>
          <dd>
            {#if toolExtension(tool)}
              {t('toolAccess.source.extension')}
              <code>{toolExtension(tool)}</code>
            {:else}
              {t('toolAccess.source.builtIn')}
            {/if}
          </dd>
        </div>
      </dl>
      {#each tool.notes ?? [] as note, index (`${tool.name}-${index}`)}<p>
          {note}
        </p>{/each}
      {@render details?.(tool)}
      <ToolReadinessNotice
        ready={tool.ready}
        readinessHint={tool.readiness_hint}
        extension={tool.extension}
        {onOpenExtensions}
      />
    </div>
  </div>
{/snippet}

<div class="tool-catalog s-check-panel">
  <div class="s-check-panel__head">
    {#if intro}<div class="s-check-panel__line">{@render intro()}</div>{/if}
    <div class="s-check-panel__line">
      <span class="s-check-panel__meta">
        {summaryLabel(enabledCount, items.length)}
      </span>
      {#if setAll}
        <SelectionActions
          filtered={Boolean(search.trim())}
          disabled={disabled || visibleMembers.length === 0}
          onAll={() => setAll(true, visibleMembers)}
          onNone={() => setAll(false, visibleMembers)}
        />
      {/if}
      {#if toolbar}
        <div class="tool-catalog-actions">{@render toolbar()}</div>
      {/if}
      <label class="s-check-panel__filter tool-catalog-search">
        <input
          type="search"
          bind:value={search}
          placeholder={t('toolAccess.searchPlaceholder')}
          aria-label={t('toolAccess.searchLabel')}
        />
      </label>
    </div>
  </div>
  {#if groups.length === 0}
    <div class="s-check-panel__empty">
      <EmptyState density="compact" title={t('toolAccess.empty')} />
    </div>
  {/if}
  <div
    class="s-check-groups"
    hidden={groups.length === 0}
    style="--s-check-columns: 3; --s-check-column-min: 200px"
  >
    {#each groups as group (group.id ?? 'individual')}
      {@const state = familyState(group)}
      <section class="s-group s-check-group">
        <header class="s-check-group__head">
          {#if group.family && onToggleGroup}
            <Checkbox
              class="tool-access-family-toggle"
              checked={state === 'on'}
              indeterminate={state === 'mixed'}
              ariaLabel={t('toolAccess.family.all', {
                family: familyLabel(group),
              })}
              data-tool-family={group.id}
              {disabled}
              onChange={(next) => onToggleGroup(group.members, next)}
            />
          {:else if onToggleGroup}
            <span class="s-check-group__head-space" aria-hidden="true"></span>
          {/if}
          <h4 class="s-check-group__title">{familyLabel(group)}</h4>
          <span class="s-check-group__count"
            >{group.members.filter((tool) => tool.allowed).length}/{group
              .members.length}</span
          >
          {#if familyUnavailable(group)}
            <span
              class="tool-catalog-unavailable"
              role="img"
              aria-label={t('toolAccess.unavailable')}
              use:tooltip={familyUnavailableHint(group)}
              >{@render unavailableMark()}</span
            >
          {/if}
        </header>
        <div class="s-check-group__rows">
          {#each group.members as tool (tool.name)}
            {@const status = toolStatus(tool, group)}
            {@const source =
              group.id === EXTENSIONS_TOOL_GROUP ? toolExtension(tool) : ''}
            {#if rowAction}
              <div class="s-check-item tool-catalog-row">
                {@render toolRow(tool, status, source)}
                {@render rowAction(tool)}
              </div>
            {:else}
              {@render toolRow(tool, status, source)}
            {/if}
          {/each}
        </div>
      </section>
    {/each}
  </div>
</div>

<style>
  /* The panel, its head and the filter's place come from sections.css
     (`.s-check-panel`). */
  .tool-catalog-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px;
  }
  .tool-catalog-search input {
    width: 100%;
    box-sizing: border-box;
    min-height: 32px;
    padding: 6px 12px;
    border: 1px solid var(--border-2);
    border-radius: var(--r-md);
    background: var(--field-surface);
    color: var(--text-hi);
    font: inherit;
    font-size: var(--fs-body-sm);
  }
  .tool-catalog-search input::placeholder {
    color: var(--text-lo);
  }
  .tool-catalog-search input:focus-visible {
    border-color: var(--accent);
    outline: none;
    box-shadow: var(--field-focus-ring);
  }
  /* Each family is a Checkbox group (styles/settings/sections.css); the
     wrapper anchors the row's hover card. */
  .tool-access-chip-wrap {
    min-width: 0;
  }
  /* With a row action the shared `.s-check-item` band covers the whole row;
     the Checkbox keeps the remaining width. */
  .tool-catalog-row > .tool-access-chip-wrap {
    flex: 1;
  }
  .tool-access-chip-wrap.is-unavailable .s-check-row__name {
    color: var(--text-med);
  }
  .tool-catalog-unavailable {
    display: inline-flex;
    align-items: center;
    color: var(--amber);
  }
  .tool-catalog-unavailable__mark {
    display: block;
    flex-shrink: 0;
  }
  /* The providing Extension in the Extensions group, quieter than the name. */
  .tool-catalog-source {
    min-width: 0;
    overflow: hidden;
    padding-left: 8px;
    color: var(--text-lo);
    font-size: var(--fs-label-sm);
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  /* Full Tool details use the shared floating card (styles/app/hints.css);
     long descriptions get a wider measure. */
  .tool-access-tip {
    max-width: min(400px, calc(100vw - 16px));
    color: var(--text-med);
  }
  .tool-access-tip strong {
    color: var(--text-hi);
    font-weight: 600;
  }
  .tool-access-tip p {
    margin: 6px 0 0;
    white-space: pre-wrap;
  }
  /* Source and access as aligned label/value rows, like a details tooltip. */
  .tool-access-facts {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr);
    gap: 3px 12px;
    margin: 8px 0 0;
    padding-top: 8px;
    border-top: 1px solid var(--border);
  }
  .tool-access-facts div {
    display: contents;
  }
  .tool-access-facts dt {
    color: var(--text-lo);
  }
  .tool-access-facts dd {
    margin: 0;
    color: var(--text-hi);
  }
  .tool-access-facts code {
    font-family: var(--font-mono);
    font-size: var(--fs-mono-sm);
  }
</style>

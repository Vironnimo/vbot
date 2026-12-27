<script>
  import { SvelteSet } from 'svelte/reactivity';
  import { skillActivity } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';
  import { LIBRARIAN_AGENT_ID, librarianName } from '$lib/librarian.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import {
    formatSkillTime,
    skillActorLabel,
    skillRevisionText,
  } from './skillRecords.js';
  import { agentDisplayName } from './skillsView.js';

  const uid = $props.id();
  const initialRows = 5;
  const noop = () => {};
  let {
    actions,
    inventory = [],
    archived = [],
    agents = [],
    refreshToken,
    onOpenSkill = noop,
    onOpenArchive = noop,
    onOpenSession = noop,
    onActivity = noop,
  } = $props();

  const expanded = new SvelteSet();
  let showAll = $state(false);
  let groups = $state.raw(null);
  let retry = $state(0);
  let failed = $state(false);
  let incomplete = $state(false);
  let loading = $state(false);
  let visible = $derived(showAll ? groups : groups?.slice(0, initialRows));

  // A Skill write invalidates the inventory. A Reflection finishing without
  // another write doesn't, so keep watching only while an undo awaits it.
  $effect(() => {
    void refreshToken;
    void retry;
    let cancelled = false;
    let timer;
    loading = true;
    failed = false;
    async function read() {
      try {
        const result = await skillActivity();
        if (cancelled) return;
        if (!Array.isArray(result?.groups))
          throw new Error('Invalid Skill activity');
        groups = result.groups;
        incomplete = result.history_incomplete === true;
        onActivity(result);
        if (groups.some((group) => group.active))
          timer = setTimeout(() => retry++, 5000);
      } catch {
        if (!cancelled) {
          failed = true;
          onActivity(null);
        }
      } finally {
        if (!cancelled) loading = false;
      }
    }
    void read();
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  });

  function groupLabel(group) {
    const actor =
      group.kind === 'librarian'
        ? librarianName()
        : t('skills.activity.reflection');
    return group.agent_id
      ? `${actor} · ${agentDisplayName(group.agent_id, agents)}`
      : actor;
  }

  function summary(changes) {
    if (changes.length > 1)
      return t('skills.activity.changes', { count: changes.length });
    const [item] = changes;
    // Keep planned reference moves in the expanded history only.
    return `${item.skill} · ${skillRevisionText({ ...item, followed: [] })}`;
  }

  function origin(change, group) {
    const owner =
      change.scope === 'global'
        ? t('skills.library.global')
        : agentDisplayName(change.scope.slice('agent:'.length), agents);
    if (group.kind !== 'single') return owner;
    const author =
      change.actor === 'agent' && group.agent_id
        ? agentDisplayName(group.agent_id, agents)
        : skillActorLabel(change.actor);
    return change.actor === 'agent' &&
      change.scope === `agent:${group.agent_id}`
      ? author
      : `${author} · ${owner}`;
  }

  // Only link live history when the server identifies the current lineage.
  // Reusing a Skill's name or folder never redirects an old archive link.
  function targetFor(change) {
    if (change.current) {
      const entry = inventory.find(
        (item) =>
          item.editable_scope === change.scope &&
          item.package?.name === change.package,
      );
      if (entry)
        return {
          label: t('skills.librarian.openHistory', { name: change.skill }),
          open: () => onOpenSkill(entry, 'history'),
        };
    } else if (
      change.archive_id &&
      archived.some(
        (item) =>
          item.scope === change.scope && item.archive_id === change.archive_id,
      )
    ) {
      return {
        label: t('skills.librarian.openArchived', { name: change.skill }),
        open: () => onOpenArchive(change.skill),
      };
    }
    return null;
  }

  function undoGroup(group) {
    if (group.kind === 'librarian')
      actions.requestRevertPass(group.agent_id, group.started_at);
    else actions.requestRevertReflection(group);
  }
</script>

{#snippet revision(change, group)}
  {@const target = targetFor(change)}
  <div class="activity-row">
    <div class="details">
      <div class="headline">
        {#if target}
          <button
            type="button"
            class="name"
            aria-label={target.label}
            onclick={target.open}>{change.skill}</button
          >
        {:else}
          <span class="name">{change.skill}</span>
        {/if}
        <span>{skillRevisionText(change)}</span>
      </div>
      <span class="meta"
        >{origin(change, group)} · {formatSkillTime(change.at)}</span
      >
    </div>
    {#if group.active}
      {#if group.kind === 'single'}
        <span class="meta">{t('skills.activity.running')}</span>
      {/if}
    {:else if change.undone}
      <span class="meta">{t('skills.overview.undone')}</span>
    {:else if change.action === 'restore'}
      <Button
        variant="tertiary"
        disabled={actions.busy || loading}
        ariaLabel={t('skills.activity.restore', { name: change.skill })}
        onClick={() =>
          actions.restoreArchived({
            scope: change.scope,
            archive_id: change.archive_id,
            name: change.skill,
          })}>{t('skills.archived.restore')}</Button
      >
    {:else if change.action === 'revert'}
      <Button
        variant="tertiary"
        disabled={actions.busy || loading}
        ariaLabel={t('skills.activity.undoRevision', {
          revision: change.id,
          name: change.skill,
        })}
        onClick={() =>
          actions.requestRevert(
            { editable_scope: change.scope, name: change.skill },
            change,
          )}>{t('skills.overview.undo')}</Button
      >
    {/if}
  </div>
{/snippet}

<section class="skills-overview__section" aria-labelledby={`${uid}-title`}>
  <h2 id={`${uid}-title`}>
    {t('skills.activity.title')}
  </h2>
  {#if failed || incomplete}
    <Banner variant={failed ? 'error' : 'warn'} role="alert">
      {failed ? t('skills.activity.error') : t('skills.activity.incomplete')}
      <Button variant="secondary" disabled={loading} onClick={() => retry++}
        >{t('common.retry')}</Button
      >
    </Banner>
  {/if}
  {#if !failed && (!incomplete || groups?.length)}
    <div class="skills-overview__panel">
      {#if groups === null}
        <p class="skills-overview__empty loading-delayed">
          {t('common.loading')}
        </p>
      {:else if !groups.length}
        <p class="skills-overview__empty">{t('skills.activity.empty')}</p>
      {:else}
        <ol id={`${uid}-events`}>
          {#each visible as group, index (group.key)}
            <li>
              {#if group.kind === 'single'}
                {@render revision(group.changes[0], group)}
              {:else}
                {@const open = expanded.has(group.key)}
                {@const label = groupLabel(group)}
                {@const description = summary(group.changes)}
                {@const time = formatSkillTime(group.at)}
                {@const session = group.changes.find(
                  (item) => item.session_id,
                )?.session_id}
                {@const sessionAgent =
                  group.kind === 'librarian'
                    ? LIBRARIAN_AGENT_ID
                    : group.agent_id}
                <div class="activity-row">
                  <button
                    type="button"
                    class="activity-disclosure"
                    aria-expanded={open}
                    aria-controls={`${uid}-group-${index}`}
                    onclick={() =>
                      open
                        ? expanded.delete(group.key)
                        : expanded.add(group.key)}
                  >
                    <span class="details">
                      <span class="name">{label}</span>
                      <span class="meta summary">
                        <span
                          use:tooltip={{
                            text: description,
                            whenTruncated: true,
                          }}>{description}</span
                        >
                        <time datetime={group.at}>{time}</time>
                      </span>
                    </span>
                    <span
                      class="disclosure-chevron"
                      class:disclosure-chevron--open={open}
                      aria-hidden="true"
                    ></span>
                  </button>
                  {#if group.active}
                    <span class="meta">{t('skills.activity.running')}</span>
                  {:else if group.can_undo}
                    <Button
                      variant="tertiary"
                      disabled={actions.busy || loading}
                      ariaLabel={t('skills.activity.undoGroup', {
                        group: label,
                        time,
                      })}
                      onClick={() => undoGroup(group)}
                      >{t('skills.overview.undo')}</Button
                    >
                  {:else if group.undone}
                    <span class="meta">{t('skills.overview.undone')}</span>
                  {/if}
                </div>
                <div
                  class="changes"
                  id={`${uid}-group-${index}`}
                  hidden={!open}
                >
                  {#if open}
                    <ol>
                      {#each group.changes as change (`${change.scope}:${change.id}`)}
                        <li>{@render revision(change, group)}</li>
                      {/each}
                    </ol>
                    {#if session && sessionAgent}
                      <Button
                        variant="tertiary"
                        onClick={() => onOpenSession(sessionAgent, session)}
                        >{t('skills.librarian.openSession')}</Button
                      >
                    {/if}
                  {/if}
                </div>
              {/if}
            </li>
          {/each}
        </ol>
        {#if groups.length > initialRows}
          <Button
            variant="tertiary"
            class="skills-overview__more"
            aria-expanded={showAll}
            aria-controls={`${uid}-events`}
            onClick={() => (showAll = !showAll)}
            >{showAll
              ? t('skills.overview.less')
              : t('skills.activity.more', { count: groups.length })}</Button
          >
        {/if}
      {/if}
    </div>
  {/if}
</section>

<style>
  ol {
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .activity-row {
    padding-block: 10px;
    color: var(--text-med);
    font: 400 var(--fs-body-sm)/1.45 var(--font-ui);
  }
  .skills-overview__panel > ol {
    margin-inline: var(--s-group-inset);
  }
  li + li {
    border-top: 1px solid var(--border);
  }
  .activity-row,
  .activity-disclosure {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .details,
  .activity-disclosure {
    min-width: 0;
    flex: 1;
    overflow-wrap: anywhere;
  }
  .details {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 1px;
  }
  .headline,
  .summary {
    display: flex;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 0 8px;
  }
  .summary > span {
    max-width: 100%;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .name {
    color: var(--text-hi);
    font: 500 var(--fs-body-md)/1.5 var(--font-ui);
  }
  .meta {
    color: var(--text-lo);
    font-size: var(--fs-label-sm);
    font-variant-numeric: tabular-nums;
  }
  button {
    border: 0;
    padding: 0;
    background: transparent;
    color: inherit;
    font: inherit;
    text-align: left;
    cursor: pointer;
    border-radius: var(--r-sm);
  }
  button.name {
    overflow-wrap: anywhere;
  }
  button.name:hover,
  .activity-disclosure:hover .name {
    text-decoration: underline;
    text-underline-offset: 3px;
  }
  button:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }
  .changes {
    margin: 0 0 10px;
    padding-left: var(--s-group-inset);
    border-left: 2px solid var(--border-2);
  }
  .changes .activity-row {
    padding-block: 6px;
  }
</style>

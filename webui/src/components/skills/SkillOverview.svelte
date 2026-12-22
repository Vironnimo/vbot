<script>
  import { activeLocaleTag, t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';
  import InfoHint from '../ui/InfoHint.svelte';
  import Button from '../ui/Button.svelte';
  import SkillActivity from './SkillActivity.svelte';
  import LibrarianOverview from './LibrarianOverview.svelte';
  import { skillRowDetails } from './skillAccess.js';
  import {
    agentDisplayName,
    skillSourceLabel,
    skillSourceDetail,
  } from './skillsView.js';
  import './skillOverview.css';

  let {
    inventory,
    schedule,
    archived,
    archiveIncomplete = false,
    agents,
    projects,
    actions,
    refreshToken,
    usagePending,
    usageError,
    onOpenSkill,
    onOpenArchive,
    onOpenSession,
    onOpenCollection,
  } = $props();

  let activityPasses = $state([]);
  let showLearning = $state(false);
  let issues = $derived(
    inventory.filter(
      (entry) =>
        !entry.disabled && ['invalid', 'unavailable'].includes(entry.status),
    ),
  );
  // Inventory and usage arrive independently. A missing row never counts as
  // a zero-use package, even when the corresponding Skill was just created.
  let measured = $derived(
    !usagePending &&
      !usageError &&
      inventory.every((entry) => Number.isInteger(entry.uses_30d)),
  );
  let popular = $derived(
    inventory
      .filter((entry) => entry.uses_30d > 0)
      .sort((a, b) => b.uses_30d - a.uses_30d || a.name.localeCompare(b.name)),
  );
  let learned = $derived(
    inventory
      .filter((entry) => ['agent', 'reflection'].includes(entry.created_by))
      .sort((a, b) => (b.created_at ?? '').localeCompare(a.created_at ?? '')),
  );
  let tracked = $derived(
    learned.filter((entry) => typeof entry.reused === 'boolean'),
  );
  let reused = $derived(tracked.filter((entry) => entry.reused));
  const number = (value) => value.toLocaleString(activeLocaleTag());

  function source(entry) {
    if (entry.owner_id) return agentDisplayName(entry.owner_id, agents);
    if (entry.project_id) return skillSourceDetail(entry, agents, projects);
    return skillSourceLabel(entry);
  }
</script>

{#snippet metric(label, count)}
  <div>
    <dt>{label}</dt>
    <dd>{count == null ? '—' : number(count)}</dd>
  </div>
{/snippet}

{#snippet measurement()}
  <p class="skills-overview__empty">
    {usagePending ? t('common.loading') : t('skills.overview.incomplete')}
  </p>
{/snippet}

{#snippet skillRow(entry, ranking)}
  <button
    type="button"
    class="skills-overview__skill"
    use:tooltip={skillRowDetails(entry, agents, projects)}
    onclick={() => onOpenSkill(entry)}
  >
    <span class="skills-row-name">{entry.name}</span>
    <span class="skills-overview__source">{source(entry)}</span>
    {#if ranking}
      <strong
        >{entry.uses_30d === 1
          ? t('skills.overview.oneSession')
          : t('skills.overview.sessions', {
              count: number(entry.uses_30d),
            })}</strong
      >
      <span class="skills-overview__bar" aria-hidden="true">
        <span style:width={(100 * entry.uses_30d) / popular[0].uses_30d + '%'}
        ></span>
      </span>
    {:else}
      <span class="skills-overview__reuse" class:reused={entry.reused}>
        {entry.reused == null
          ? t('skills.overview.unknown')
          : entry.reused
            ? t('skills.overview.reused')
            : t('skills.overview.unused')}
      </span>
    {/if}
  </button>
{/snippet}

<div class="skills-overview skills-panel-scroll">
  <dl class="skills-overview__panel skills-overview__stats">
    {@render metric(t('skills.overview.library'), inventory.length)}
    {@render metric(
      t('skills.overview.used'),
      measured ? popular.length : null,
    )}
    {@render metric(
      t('skills.overview.created'),
      measured ? inventory.filter((entry) => entry.created_30d).length : null,
    )}
    {@render metric(
      t('skills.library.archived'),
      archiveIncomplete ? null : archived.length,
    )}
  </dl>
  <div class="skills-overview__columns">
    <div class="skills-overview__column">
      <LibrarianOverview
        {schedule}
        {agents}
        {projects}
        {issues}
        {onOpenSkill}
        {activityPasses}
        {refreshToken}
        {actions}
        {onOpenSession}
        {onOpenCollection}
      />
      <SkillActivity
        {actions}
        {inventory}
        {archived}
        {agents}
        {refreshToken}
        {onOpenSkill}
        {onOpenSession}
        {onOpenArchive}
        onActivity={(result) => (activityPasses = result?.passes ?? [])}
      />
    </div>

    <div class="skills-overview__column">
      <section class="skills-overview__section">
        <h2>
          {t('skills.overview.mostUsed')}
          <span>{t('skills.overview.month')}</span>
        </h2>
        <div class="skills-overview__panel">
          {#if !measured}
            {@render measurement()}
          {:else if !popular.length}
            <p class="skills-overview__empty">{t('skills.overview.noUse')}</p>
          {:else}
            <div class="skills-overview__skills">
              {#each popular.slice(0, 5) as entry (entry.id)}
                {@render skillRow(entry, true)}
              {/each}
            </div>
          {/if}
        </div>
      </section>

      <section class="skills-overview__section">
        <h2>
          {t('skills.overview.learning')}
          <InfoHint text={t('skills.overview.learningHint')} />
        </h2>
        <div class="skills-overview__panel">
          {#if !learned.length}
            <p class="skills-overview__empty">
              {t('skills.overview.noLearning')}
            </p>
          {:else if !measured}
            {@render measurement()}
          {:else}
            <p class="skills-overview__learning">
              {#if tracked.length}
                <strong
                  >{t('skills.overview.ratio', {
                    count: number(reused.length),
                    total: number(tracked.length),
                  })}</strong
                >
                {t('skills.overview.reusedLater')}
              {:else}
                {t('skills.overview.noEvidence')}
              {/if}
            </p>
            <div class="skills-overview__skills">
              {#each showLearning ? learned : learned.slice(0, 5) as entry (entry.id)}
                {@render skillRow(entry, false)}
              {/each}
            </div>
            {#if learned.length > 5}
              <Button
                variant="tertiary"
                class="skills-overview__more"
                aria-expanded={showLearning}
                onClick={() => (showLearning = !showLearning)}
              >
                {showLearning
                  ? t('skills.overview.less')
                  : t('skills.overview.allLearned', {
                      count: number(learned.length),
                    })}
              </Button>
            {/if}
          {/if}
        </div>
      </section>
    </div>
  </div>
</div>

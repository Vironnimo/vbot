<script>
  import { t } from '$lib/i18n.js';
  import { librarianOverview } from '$lib/api.js';
  import {
    LIBRARIAN_AGENT_ID,
    librarianName,
    librarianProblemText,
    librarianTriggerText,
  } from '$lib/librarian.js';
  import { tooltip } from '$lib/tooltip.js';
  import Button from '../ui/Button.svelte';
  import Banner from '../ui/Banner.svelte';
  import {
    agentDisplayName,
    skillSourceDetail,
    skillStatusLabel,
  } from './skillsView.js';
  import { skillRowDetails } from './skillAccess.js';
  import { formatSkillTime } from './skillRecords.js';

  let {
    agents,
    projects,
    issues,
    onOpenSkill,
    activityPasses,
    schedule,
    refreshToken,
    actions,
    onOpenSession,
    onOpenCollection,
  } = $props();
  let overview = $state(null);
  let failed = $state(false);
  let retry = $state(0);
  let expanded = $state(false);
  let allIssues = $state(false);
  let passes = $derived(overview?.passes ?? []);
  // Settings can change in another window without a Skill write.
  let settings = $derived(overview && { ...overview.settings, ...schedule });
  let running = $derived(overview?.running);
  // An older failed pass is no longer actionable once a newer one succeeded.
  let failures = $derived(
    passes.filter(
      (pass, index) =>
        stopped(pass) &&
        running !== pass.agent_id &&
        passes.findIndex((other) => other.agent_id === pass.agent_id) === index,
    ),
  );

  $effect(() => {
    void refreshToken;
    void retry;
    let current = true;
    failed = false;
    librarianOverview().then(
      (result) => {
        if (current) overview = result;
      },
      () => {
        if (current) {
          failed = true;
          overview = null;
        }
      },
    );
    return () => {
      current = false;
    };
  });

  function stopped(pass) {
    return (
      pass.outcome === 'failed' ||
      pass.outcome === 'interrupted' ||
      pass.consolidation === 'failed'
    );
  }

  function resultText(pass) {
    const parts = [];
    if (stopped(pass))
      parts.push(
        pass.outcome === 'interrupted'
          ? t('skills.overview.interrupted')
          : t('skills.overview.failed'),
      );
    if (pass.created)
      parts.push(t('skills.overview.createdCount', { count: pass.created }));
    if (pass.changed)
      parts.push(t('skills.overview.changedCount', { count: pass.changed }));
    if (pass.merged)
      parts.push(t('skills.overview.mergedCount', { count: pass.merged }));
    if (pass.archived)
      parts.push(t('skills.overview.archivedCount', { count: pass.archived }));
    if (pass.history_incomplete)
      parts.push(t('skills.librarian.incompleteHistory'));
    return parts.join(' · ') || t('skills.overview.noChanges');
  }

  function name(id) {
    return agentDisplayName(id, agents);
  }
</script>

{#if issues.length || failures.length || overview?.available === false}
  <section class="skills-overview__section skills-overview__attention">
    <h2>{t('skills.filter.attention')}</h2>
    <div class="skills-overview__panel">
      {#each allIssues ? issues : issues.slice(0, 3) as entry (entry.id)}
        <Button
          variant="tertiary"
          tooltip={skillRowDetails(entry, agents, projects)}
          onClick={() => onOpenSkill(entry)}
        >
          <span class="skills-row-name">{entry.name}</span>
          <span class="skills-overview__source"
            >{skillSourceDetail(entry, agents, projects)}</span
          >
          <span class="skills-overview__issue">{skillStatusLabel(entry)}</span>
        </Button>
      {/each}
      {#if issues.length > 3}
        <Button
          variant="tertiary"
          aria-expanded={allIssues}
          onClick={() => (allIssues = !allIssues)}
        >
          {allIssues
            ? t('skills.overview.less')
            : t('skills.overview.issues', { count: issues.length })}
        </Button>
      {/if}
      {#if overview?.available === false}
        <p class="skills-overview__empty">
          {librarianProblemText(overview.problem)}
        </p>
      {/if}
      {#each failures as pass (pass.agent_id)}
        <Button
          variant="tertiary"
          onClick={() => onOpenCollection('agent:' + pass.agent_id)}
        >
          {t('skills.overview.stopped', { name: name(pass.agent_id) })}
        </Button>
      {/each}
    </div>
  </section>
{/if}

<section class="skills-overview__section skills-overview__librarian">
  <h2>
    {librarianName()}
    {#if typeof settings?.enabled === 'boolean' && overview.available !== false}
      <span class="skills-overview__schedule" class:enabled={settings.enabled}>
        {settings.enabled
          ? settings.interval_days === 1
            ? t('skills.overview.daily')
            : t('skills.overview.interval', { days: settings.interval_days })
          : t('skills.overview.scheduleOff')}
      </span>
    {/if}
  </h2>
  {#if failed}
    <Banner variant="error" role="alert">
      {t('skills.librarian.loadError')}
      <Button variant="secondary" onClick={() => retry++}
        >{t('common.retry')}</Button
      >
    </Banner>
  {:else}
    <div class="skills-overview__panel">
      {#if !overview}
        <p class="skills-overview__empty">
          {t('settings.librarian.passesLoading')}
        </p>
      {:else if !running && !passes.length}
        <p class="skills-overview__empty">{t('skills.librarian.never')}</p>
      {/if}
      {#if running}
        <div class="skills-overview__pass">
          <button
            type="button"
            class="skills-overview__agent"
            onclick={() => onOpenCollection('agent:' + running)}
          >
            {t('settings.librarian.running', { name: name(running) })}
          </button>
          {#if overview.running_session_id}
            <Button
              variant="tertiary"
              ariaLabel={t('settings.librarian.openRunningSessionLabel', {
                name: name(running),
              })}
              onClick={() =>
                onOpenSession(LIBRARIAN_AGENT_ID, overview.running_session_id)}
            >
              {t('skills.librarian.openSession')}
            </Button>
          {/if}
        </div>
      {/if}
      {#each expanded ? passes : passes.slice(0, 3) as pass, index (pass.agent_id + ':' + (pass.pass_id ?? index))}
        {@const state = activityPasses.find(
          (item) =>
            item.agent_id === pass.agent_id &&
            (pass.pass_id
              ? item.pass_id === pass.pass_id
              : !item.pass_id &&
                !pass.ambiguous_start &&
                item.started_at === pass.started_at),
        )}
        {@const agent = name(pass.agent_id)}
        {@const time = formatSkillTime(pass.finished_at)}
        <div class="skills-overview__pass">
          <div class="skills-overview__facts">
            <div class="skills-overview__when">
              <button
                type="button"
                class="skills-overview__agent"
                onclick={() => onOpenCollection('agent:' + pass.agent_id)}
                >{agent}</button
              >
              <time
                datetime={pass.finished_at}
                use:tooltip={librarianTriggerText(pass)}>{time}</time
              >
            </div>
            <div class:stopped={stopped(pass)}>
              {resultText(pass)}
              {#if state?.undone}
                · {t('skills.overview.undone')}{/if}
            </div>
          </div>
          {#if pass.session_id}
            <Button
              variant="tertiary"
              ariaLabel={t('settings.librarian.openSessionLabel', {
                name: agent,
                time,
              })}
              onClick={() => onOpenSession(LIBRARIAN_AGENT_ID, pass.session_id)}
            >
              {t('skills.librarian.openSession')}
            </Button>
          {/if}
          {#if state?.can_undo && !state.undone}
            <Button
              variant="tertiary"
              disabled={actions.busy}
              ariaLabel={t('skills.overview.undoPass', { name: agent, time })}
              onClick={() => actions.requestRevertPass(pass.agent_id, pass)}
            >
              {t('skills.overview.undo')}
            </Button>
          {/if}
        </div>
      {/each}
      {#if passes.length > 3}
        <Button
          variant="tertiary"
          class="skills-overview__more"
          aria-expanded={expanded}
          onClick={() => (expanded = !expanded)}
        >
          {expanded
            ? t('skills.overview.less')
            : t('skills.overview.morePasses', { count: passes.length })}
        </Button>
      {/if}
    </div>
  {/if}
</section>

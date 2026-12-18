<script>
  // The Session's plan above the composer (`currentPlan`): how many
  // steps are done, the step in progress, and on request every step with its
  // status (`PlanSteps`).
  import { untrack } from 'svelte';
  import { t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import PlanSteps from './PlanSteps.svelte';

  let { plan, scopeKey = '' } = $props();

  let expanded = $state(false);
  let activeScope = untrack(() => scopeKey);
  $effect(() => {
    const scope = scopeKey;
    const hasPlan = Boolean(plan);
    if (scope !== activeScope || !hasPlan) {
      activeScope = scope;
      expanded = false;
    }
  });
  let current = $derived(plan?.current?.step ?? t('chat.plan.allDone'));
</script>

{#if plan}
  <Banner
    appearance="tray"
    class="composer-plan"
    role="region"
    aria-label={t('chat.plan.label')}
  >
    <svg
      class="tray-icon"
      width="14"
      height="14"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      stroke-width="1.5"
      aria-hidden="true"
      ><path d="M4 6l1.5 1.5L8 5M4 12l1.5 1.5L8 11M4 18l1.5 1.5L8 17" /><path
        d="M11 6h9M11 12h9M11 18h9"
      /></svg
    >
    <span class="composer-plan__progress">
      {t('chat.plan.progress', { done: plan.done, total: plan.steps.length })}
    </span>
    <span class="composer-plan__current" use:tooltip={current}>{current}</span>
    <Button
      variant="tertiary"
      aria-expanded={expanded}
      onClick={() => (expanded = !expanded)}
    >
      {expanded ? t('chat.plan.hide') : t('chat.plan.show')}
    </Button>
    {#if expanded}
      <PlanSteps steps={plan.steps} class="composer-plan__steps" />
    {/if}
  </Banner>
{/if}

<style>
  /* Give the checklist the remaining space in the tray, keeping the
     progress and toggle visible even when the draft grows. */
  :global(.composer-tray > .composer-plan) {
    display: grid;
    grid-template-columns: auto auto minmax(0, 1fr) auto;
    grid-template-rows: auto minmax(0, 1fr);
    flex-shrink: 1;
    max-height: calc(32px + 30cqh);
  }

  :global(.composer-plan:has(.composer-plan__steps)) {
    min-height: min(64px, 22cqh);
  }

  .composer-plan__progress {
    font-weight: 600;
    color: var(--text-med);
  }

  .composer-plan__current {
    min-width: 0;
    overflow: hidden;
    color: var(--text-hi);
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  :global(.composer-plan__steps) {
    grid-column: 1 / -1;
    align-self: stretch;
    min-height: 0;
    overflow-y: auto;
    padding-bottom: 4px;
  }
</style>

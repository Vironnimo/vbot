<script>
  // An Agent's plan as a checklist: each step with a marker for its status,
  // completed steps struck through and the step in progress highlighted.
  // Shared by the plan above the composer and the expanded `update_plan` call;
  // steps come from `toolDetailBlocks` / `currentRunPlan`.
  import { t } from '$lib/i18n.js';

  let { steps, class: className = '' } = $props();

  const STATUS_LABELS = {
    pending: () => t('chat.plan.status.pending'),
    in_progress: () => t('chat.plan.status.in_progress'),
    completed: () => t('chat.plan.status.completed'),
  };
</script>

<ol class={`plan-steps ${className}`.trim()}>
  {#each steps as step, index (index)}
    <li class="plan-steps__step plan-steps__step--{step.status}">
      <span
        class="plan-steps__marker"
        role="img"
        aria-label={STATUS_LABELS[step.status]()}
      ></span>
      <span class="plan-steps__text">{step.step}</span>
    </li>
  {/each}
</ol>

<style>
  .plan-steps {
    display: flex;
    flex-direction: column;
    gap: 2px;
    margin: 0;
    padding: 0;
    list-style: none;
  }

  .plan-steps__step {
    display: flex;
    align-items: baseline;
    gap: 8px;
    min-width: 0;
    color: var(--text-hi);
    overflow-wrap: anywhere;
  }

  .plan-steps__marker {
    flex-shrink: 0;
    width: 8px;
    height: 8px;
    border: 1.5px solid var(--text-lo);
    border-radius: 50%;
  }

  .plan-steps__step--in_progress .plan-steps__marker {
    border-color: var(--accent);
    background: var(--accent);
  }

  .plan-steps__step--completed .plan-steps__marker {
    border-color: var(--text-lo);
    background: var(--text-lo);
  }

  .plan-steps__step--completed .plan-steps__text {
    color: var(--text-lo);
    text-decoration: line-through;
  }
</style>

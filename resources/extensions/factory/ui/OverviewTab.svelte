<script>
  import { untrack } from 'svelte';
  import { t } from '@vbot/extension-sdk/lib/i18n.js';
  import Button from '@vbot/extension-sdk/ui/Button.svelte';
  import TextField from '@vbot/extension-sdk/ui/TextField.svelte';
  import FactoryChat from './FactoryChat.svelte';
  import {
    assignmentRoute,
    memberLabel,
    replyKey,
    replyToJob,
    runStateLabel,
    summaryPreview,
    timestamp,
    workStateLabel,
  } from './presentation.js';

  let { model, onNavigate, openSetup } = $props();
  let showChat = $state(untrack(() => !model.factory));
  const required = $derived(model.decisions.filter((item) => item.required));
  const optional = $derived(model.decisions.filter((item) => !item.required));
  const running = $derived(
    model.assignments.filter(
      (item) => item.state === 'active' && !item.waiting_reason,
    ),
  );
  const waiting = $derived(
    model.assignments.filter(
      (item) =>
        item.state === 'paused' ||
        (item.state === 'active' && item.waiting_reason),
    ),
  );
  const recent = $derived(
    model.assignments.filter((item) =>
      ['done', 'stopped'].includes(item.state),
    ),
  );
  const blockedReviews = $derived(
    model.reviews.filter((item) => item.state === 'blocked'),
  );
  const pendingReviews = $derived(
    model.reviews.filter((item) => item.state !== 'blocked'),
  );
  const attentionCount = $derived(
    required.length +
      model.approvals.length +
      model.needsAttention.length +
      model.blockedAssignments.length +
      blockedReviews.length,
  );
  const openRun = (id) => onNavigate('/job-run/' + encodeURIComponent(id));
  const assignmentName = (id) =>
    model.assignments.find((item) => item.id === id)?.title || id;
</script>

{#snippet decisionRow(item)}
  <li class="factory-dash-item">
    <div class="factory-dash-row">
      <span class="factory-subtle">{assignmentName(item.assignment_id)}</span>
      <span class="factory-subtle">{timestamp(item.created_at)}</span>
    </div>
    <strong>{item.question}</strong>
    {#if item.recommendation || item.assumption}
      <p class="factory-dash-detail factory-dash-detail--clamped">
        {summaryPreview(item.recommendation || item.assumption)}
      </p>
    {/if}
    <div class="factory-dash-row">
      <Button
        variant={item.required ? 'primary' : 'secondary'}
        onClick={() =>
          onNavigate(
            assignmentRoute(item.assignment_id, { decision: item.id }),
          )}
      >
        {t('factory.decision.review')}
      </Button>
    </div>
  </li>
{/snippet}

{#snippet reviewRow(review)}
  <li class="factory-dash-item">
    <div class="factory-dash-row">
      <strong>{t('factory.review.title')}</strong>
      <span class="factory-badge factory-badge--{review.state}"
        >{workStateLabel(review.state)}</span
      >
      <Button variant="tertiary" onClick={() => openRun(review.job_run_id)}
        >{t('factory.dashboard.inspect')}</Button
      >
      {#if review.state === 'blocked'}
        <Button
          disabled={Boolean(model.pending) || model.factory.state !== 'active'}
          onClick={() =>
            model.mutate('review.resume', {
              job_run_id: review.job_run_id,
            })}
        >
          {t('factory.review.resume')}
        </Button>
      {/if}
    </div>
    <p class="factory-dash-detail">
      {review.reason || summaryPreview(review.summary)}
    </p>
  </li>
{/snippet}

{#snippet assignmentRow(item)}
  <li class="factory-dash-item">
    <div class="factory-dash-row">
      <Button
        variant="tertiary"
        class="factory-assignment-link"
        onClick={() => onNavigate(assignmentRoute(item.id))}
      >
        {item.title || item.id}
      </Button>
      <span class="factory-badge factory-badge--{item.state}"
        >{workStateLabel(item.state)}</span
      >
    </div>
    {#if item.waiting_reason || item.outcome || item.brief}
      <p class="factory-dash-detail factory-dash-detail--clamped">
        {summaryPreview(item.waiting_reason || item.outcome || item.brief)}
      </p>
    {/if}
    <div class="factory-dash-row factory-subtle">
      {#if item.next_member_id && item.next_participant_id && item.state === 'active'}
        <Button
          variant="tertiary"
          onClick={() =>
            onNavigate(
              assignmentRoute(item.id, {
                participant: item.next_participant_id,
              }),
            )}
          >{t('factory.assignment.next', {
            name: memberLabel(model.members, item.next_member_id),
          })}</Button
        >
      {/if}
      <span>{timestamp(item.updated_at)}</span>
    </div>
  </li>
{/snippet}

<div
  class="factory-overview"
  class:show-chat={showChat}
  class:setup={!model.factory}
>
  {#if model.factory}
    <div class="mobile-view">
      <Button
        variant={!showChat ? 'secondary' : 'tertiary'}
        aria-pressed={!showChat}
        onClick={() => (showChat = false)}
        >{t('factory.dashboard.title')}</Button
      >
      <Button
        variant={showChat ? 'secondary' : 'tertiary'}
        aria-pressed={showChat}
        onClick={() => (showChat = true)}
        >{t('factory.assignment.leaderChat')}</Button
      >
    </div>
  {/if}
  <div class="factory-overview-chat">
    {#key model.projectId}
      <FactoryChat
        {model}
        projectId={model.projectId}
        inactive={Boolean(model.factory && model.factory.state !== 'active')}
        onSent={() => model.refresh()}
      />
    {/key}
  </div>

  {#if !model.factory}
    <section class="factory-setup-empty">
      <p>{t('factory.noFactory')}</p>
      <Button variant="primary" onClick={openSetup}
        >{t('factory.setup.button')}</Button
      >
    </section>
  {:else}
    <div class="factory-dashboard">
      <section
        class="factory-dash-panel"
        aria-label={t('factory.dashboard.needsAttention')}
      >
        <header class="factory-dash-header">
          <h2>{t('factory.dashboard.needsAttention')}</h2>
          <span class="factory-count">{attentionCount}</span>
        </header>
        {#if !attentionCount}
          <p class="factory-empty">{t('factory.dashboard.noNeedsAttention')}</p>
        {:else}
          <ul class="factory-dash-list">
            {#each required as item (item.id)}
              {@render decisionRow(item)}
            {/each}
            {#each model.blockedAssignments as item (item.id)}
              {@render assignmentRow(item)}
            {/each}
            {#each blockedReviews as review (review.job_run_id)}
              {@render reviewRow(review)}
            {/each}
            {#each model.approvals as approval (approval.run_id)}
              <li class="factory-dash-item">
                <strong
                  >{t('factory.dashboard.permission', {
                    name: approval.agent_id,
                  })}</strong
                >
                <div class="factory-dash-row">
                  <Button onClick={() => model.openSession(approval)}
                    >{t('factory.run.openInChat')}</Button
                  >
                  {#if approval.assignment_id}
                    <span class="factory-subtle"
                      >{assignmentName(approval.assignment_id)}</span
                    >
                  {/if}
                </div>
              </li>
            {/each}
            {#each model.needsAttention as run (run.id)}
              {@const key = replyKey(run)}
              <li class="factory-dash-item">
                <div class="factory-dash-row">
                  <strong>{run.job_name || run.job_id}</strong>
                  <span class="factory-badge factory-badge--{run.state}"
                    >{runStateLabel(run.state)}</span
                  >
                  <Button variant="tertiary" onClick={() => openRun(run.id)}
                    >{t('factory.dashboard.inspect')}</Button
                  >
                  {#if run.state === 'failed' && !run.finishing}
                    <Button
                      variant="tertiary"
                      disabled={Boolean(model.pending)}
                      onClick={() =>
                        model.mutate('job_run.dismiss', { run_id: run.id })}
                      >{t('factory.dashboard.dismiss')}</Button
                    >
                  {/if}
                </div>
                {#if run.question || run.reason}
                  <p class="factory-dash-detail">
                    {run.question || run.reason}
                  </p>
                {/if}
                {#if !run.finishing && run.attempt}
                  <form
                    class="factory-inline-reply"
                    onsubmit={(event) => {
                      event.preventDefault();
                      void replyToJob(model, run);
                    }}
                  >
                    <TextField
                      id={'reply-' + run.id}
                      ariaLabel={t('factory.dashboard.replyPlaceholder')}
                      placeholder={t('factory.dashboard.replyPlaceholder')}
                      value={model.draft(key)}
                      onInput={(value) => model.editDraft(key, value)}
                    />
                    <Button
                      variant="primary"
                      type="submit"
                      disabled={!model.draft(key).trim() ||
                        Boolean(model.pending)}
                      >{t('factory.dashboard.reply')}</Button
                    >
                  </form>
                {/if}
              </li>
            {/each}
          </ul>
        {/if}
      </section>

      <section
        class="factory-dash-panel"
        aria-label={t('factory.dashboard.running')}
      >
        <header class="factory-dash-header">
          <h2>{t('factory.dashboard.running')}</h2>
          {#if model.factory.state === 'active'}
            <Button
              onClick={() =>
                onNavigate(
                  '/factory/' +
                    encodeURIComponent(model.factory.id) +
                    '/assignment/new',
                )}
            >
              {t('factory.assignment.new')}
            </Button>
          {/if}
        </header>
        {#if !model.running.length && !running.length && !pendingReviews.length}
          <p class="factory-empty">{t('factory.dashboard.noRunning')}</p>
        {:else}
          <ul class="factory-dash-list">
            {#each running as item (item.id)}
              {@render assignmentRow(item)}
            {/each}
            {#each model.running as run (run.id)}
              <li class="factory-dash-item">
                <div class="factory-dash-row">
                  <strong>{run.job_name || run.job_id}</strong>
                  <span class="factory-badge factory-badge--{run.state}">
                    {run.finishing
                      ? t('factory.run.finishing')
                      : runStateLabel(run.state)}
                  </span>
                  <span class="factory-subtle"
                    >{memberLabel(model.members, run.member_id)}</span
                  >
                  <span class="factory-subtle">{timestamp(run.created_at)}</span
                  >
                  <div class="factory-dash-actions">
                    <Button variant="tertiary" onClick={() => openRun(run.id)}
                      >{t('factory.dashboard.inspect')}</Button
                    >
                    {#if !run.finishing}
                      <Button
                        variant="danger"
                        disabled={Boolean(model.pending)}
                        onClick={() =>
                          model.mutate('job_run.cancel', { run_id: run.id })}
                        >{t('factory.dashboard.cancel')}</Button
                      >
                    {/if}
                  </div>
                </div>
              </li>
            {/each}
            {#each pendingReviews as review (review.job_run_id)}
              {@render reviewRow(review)}
            {/each}
          </ul>
        {/if}
      </section>

      {#if optional.length}
        <section class="factory-dash-panel">
          <header class="factory-dash-header">
            <h2>{t('factory.decision.optional')}</h2>
          </header>
          <ul class="factory-dash-list">
            {#each optional as item (item.id)}
              {@render decisionRow(item)}
            {/each}
          </ul>
        </section>
      {/if}
      {#if waiting.length}
        <section class="factory-dash-panel">
          <header class="factory-dash-header">
            <h2>{t('factory.assignment.waiting')}</h2>
          </header>
          <ul class="factory-dash-list">
            {#each waiting as item (item.id)}
              {@render assignmentRow(item)}
            {/each}
          </ul>
        </section>
      {/if}
      {#if recent.length || model.moreAssignments}
        <section class="factory-dash-panel">
          <header class="factory-dash-header">
            <h2>{t('factory.assignment.recent')}</h2>
          </header>
          <ul class="factory-dash-list">
            {#each recent as item (item.id)}
              {@render assignmentRow(item)}
            {/each}
          </ul>
          {#if model.moreAssignments}
            <Button variant="tertiary" onClick={model.loadMoreAssignments}
              >{t('factory.assignment.more')}</Button
            >
          {/if}
        </section>
      {/if}

      <section
        class="factory-dash-panel"
        aria-label={t('factory.dashboard.upcoming')}
      >
        <header class="factory-dash-header">
          <h2>{t('factory.dashboard.upcoming')}</h2>
          <span class="factory-count">{model.upcoming.length}</span>
        </header>
        {#if !model.upcoming.length}
          <p class="factory-empty">{t('factory.dashboard.noUpcoming')}</p>
        {:else}
          <ul class="factory-dash-list">
            {#each model.upcoming as item (item.job_id + ':' + item.trigger_id)}
              <li class="factory-dash-item">
                <div class="factory-dash-row">
                  <strong>{item.job_name}</strong>
                  <span class="factory-mono">{item.schedule}</span>
                  <span class="factory-subtle">{timestamp(item.next_fire)}</span
                  >
                </div>
              </li>
            {/each}
          </ul>
        {/if}
      </section>

      <section
        class="factory-dash-panel"
        aria-label={t('factory.dashboard.recent')}
      >
        <header class="factory-dash-header">
          <h2>{t('factory.dashboard.recent')}</h2>
          <span class="factory-count">{model.recentRuns.length}</span>
        </header>
        {#if !model.recentRuns.length}
          <p class="factory-empty">{t('factory.dashboard.noRecent')}</p>
        {:else}
          <ul class="factory-dash-list">
            {#each model.recentRuns as run (run.id)}
              <li class="factory-dash-item">
                <div class="factory-dash-row">
                  <Button variant="tertiary" onClick={() => openRun(run.id)}
                    >{run.job_name || run.job_id}</Button
                  >
                  <span class="factory-badge factory-badge--{run.state}"
                    >{runStateLabel(run.state)}</span
                  >
                  <span class="factory-subtle">{timestamp(run.created_at)}</span
                  >
                </div>
                {#if run.summary || run.reason}
                  <p class="factory-dash-detail factory-dash-detail--clamped">
                    {summaryPreview(run.summary || run.reason)}
                  </p>
                {/if}
              </li>
            {/each}
          </ul>
        {/if}
      </section>
    </div>
  {/if}
</div>

<style>
  .factory-overview {
    flex: 1;
    min-height: 0;
    display: grid;
    grid-template-columns: minmax(0, 1.15fr) minmax(0, 1fr);
    gap: 20px;
    align-items: stretch;
  }
  .mobile-view {
    display: none;
  }
  .factory-overview-chat {
    display: flex;
    flex-direction: column;
    min-width: 0;
    min-height: 0;
  }
  .factory-dashboard {
    display: flex;
    flex-direction: column;
    gap: 14px;
    min-width: 0;
    min-height: 0;
    overflow-y: auto;
    padding-right: 2px;
    overflow-wrap: anywhere;
  }
  @media (max-width: 900px) {
    .factory-overview {
      grid-template-columns: minmax(0, 1fr);
      gap: 12px;
    }
    .mobile-view {
      display: flex;
      gap: 6px;
    }
    .factory-overview:not(.show-chat, .setup) .factory-overview-chat,
    .show-chat .factory-dashboard {
      display: none;
    }
    .factory-overview-chat {
      height: clamp(24rem, 62dvh, 42rem);
    }
    .factory-dashboard {
      overflow: visible;
      padding-right: 0;
    }
  }
  .factory-dash-panel {
    border: 1px solid var(--border);
    border-radius: var(--r-lg);
    background: var(--surface);
    padding: 14px 16px;
    min-width: 0;
  }
  .factory-dash-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 6px;
    margin-bottom: 10px;
  }
  .factory-dash-header h2 {
    margin: 0;
    font-size: 15px;
    font-weight: 650;
  }
  .factory-empty,
  .factory-dash-detail {
    margin: 0;
    color: var(--text-med);
    font-size: 13px;
    line-height: 1.5;
  }
  .factory-dash-list {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    grid-template-columns: minmax(0, 1fr);
  }
  .factory-dash-item {
    display: grid;
    gap: 6px;
    min-width: 0;
    grid-template-columns: minmax(0, 1fr);
  }
  .factory-dash-item + .factory-dash-item {
    border-top: 1px solid var(--border);
    margin-top: 12px;
    padding-top: 12px;
  }
  .factory-dash-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  .factory-dash-actions {
    margin-left: auto;
    display: flex;
    gap: 6px;
  }
  .factory-dash-detail--clamped {
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }
  .factory-inline-reply {
    display: flex;
    gap: 8px;
    align-items: center;
  }
  .factory-dash-row :global(.factory-assignment-link) {
    text-align: left;
    white-space: normal;
    max-width: 100%;
    height: auto;
    padding-inline: 4px;
    margin-left: -4px;
    font-weight: 600;
  }
</style>

<script>
  import { t } from '@vbot/extension-sdk/lib/i18n.js';
  import Button from '@vbot/extension-sdk/ui/Button.svelte';
  import MarkdownContent from '@vbot/extension-sdk/ui/MarkdownContent.svelte';
  import SessionEmbed from '@vbot/extension-sdk/ui/SessionEmbed.svelte';
  import TextArea from '@vbot/extension-sdk/ui/TextArea.svelte';
  import {
    assignmentRoute,
    evidenceLinks,
    memberLabel,
    replyKey,
    replyToJob,
    runOriginLabel,
    runStateLabel,
    timestamp,
    workStateLabel,
  } from './presentation.js';

  let { model, onNavigate } = $props();
  const run = $derived(model.selectedRun);
  const review = $derived(run?.review);
  const canReply = $derived(
    Boolean(
      run?.attempt &&
      !run.finishing &&
      ['needs_attention', 'failed'].includes(run.state),
    ),
  );
  const canCancel = $derived(
    Boolean(
      run &&
      !run.finishing &&
      ['queued', 'running', 'needs_attention'].includes(run.state),
    ),
  );
  const canDismiss = $derived(
    Boolean(
      run && run.state === 'failed' && !run.acknowledged && !run.finishing,
    ),
  );

  async function cancelRun() {
    if (!run) return;
    await model.mutate('job_run.cancel', { run_id: run.id });
  }

  async function dismissRun() {
    if (!run) return;
    await model.mutate('job_run.dismiss', { run_id: run.id });
  }
</script>

{#if !run}
  <p class="factory-empty-state">{t('factory.run.missing')}</p>
{:else}
  <section class="factory-run-detail" aria-label={run.job_name || run.id}>
    <header class="factory-run-header">
      <Button
        variant="tertiary"
        onClick={() =>
          onNavigate(`/factory/${encodeURIComponent(run.factory_id)}`)}
        >{t('factory.run.back')}</Button
      >
      <div class="factory-run-title">
        <h2>{run.job_name || run.job_id || run.id}</h2>
        <span class="factory-badge factory-badge--{run.state}"
          >{run.finishing
            ? t('factory.run.finishing')
            : runStateLabel(run.state)}</span
        >
        <span class="factory-subtle">{runOriginLabel(run.origin)}</span>
        <span class="factory-subtle"
          >{memberLabel(model.members, run.member_id)}</span
        >
        <span class="factory-subtle"
          >{t('factory.run.created', { time: timestamp(run.created_at) })}</span
        >
        {#if run.finished_at}
          <span class="factory-subtle"
            >{t('factory.run.finished', {
              time: timestamp(run.finished_at),
            })}</span
          >
        {/if}
      </div>
      <div class="factory-run-actions">
        {#if run.assignment_id}
          <Button
            onClick={() => onNavigate(assignmentRoute(run.assignment_id))}
          >
            {t('factory.assignment.open')}
          </Button>
        {:else if run.activate_leader && !review}
          <span class="factory-subtle">{t('factory.jobs.reviewEnabled')}</span>
        {/if}
        {#if run.session_address}
          <Button
            variant="secondary"
            onClick={() => model.openSession(run.session_address)}
            >{t('factory.run.openInChat')}</Button
          >
        {/if}
        {#if canDismiss}
          <Button
            variant="secondary"
            disabled={Boolean(model.pending)}
            onClick={dismissRun}>{t('factory.run.dismiss')}</Button
          >
        {/if}
        {#if canCancel}
          <Button
            variant="danger"
            disabled={Boolean(model.pending)}
            onClick={cancelRun}>{t('factory.run.cancel')}</Button
          >
        {/if}
      </div>
    </header>

    <div
      class="factory-run-body md-chat"
      use:evidenceLinks={model.openExternal}
    >
      {#if review}
        <section class="factory-panel" aria-label={t('factory.review.title')}>
          <div class="factory-run-actions">
            <h3>{t('factory.review.title')}</h3>
            <span class="factory-badge factory-badge--{review.state}"
              >{workStateLabel(review.state)}</span
            >
          </div>
          {#if review.disposition}
            <MarkdownContent class="msg-markdown" source={review.disposition} />
          {/if}
          {#if review.reason}<p>{review.reason}</p>{/if}
          {#if review.transferred_to}
            <div class="factory-run-actions">
              <span
                >{t('factory.review.transferred', {
                  name:
                    model.assignments.find(
                      (item) => item.id === review.transferred_to,
                    )?.title || review.transferred_to,
                })}</span
              >
              <Button
                onClick={() =>
                  onNavigate(assignmentRoute(review.transferred_to))}
              >
                {t('factory.assignment.open')}
              </Button>
            </div>
          {:else if review.state === 'blocked'}
            <div class="factory-run-actions">
              <Button
                disabled={Boolean(model.pending) ||
                  model.factory?.state !== 'active'}
                onClick={() =>
                  model.mutate('review.resume', { job_run_id: run.id })}
              >
                {t('factory.review.resume')}
              </Button>
            </div>
          {/if}
        </section>
      {/if}
      {#if run.question}
        <section class="factory-panel factory-panel--attention">
          <h3>{t('factory.run.question')}</h3>
          <MarkdownContent class="msg-markdown" source={run.question} />
        </section>
      {/if}

      {#if run.reason}
        <section class="factory-panel">
          <h3>{t('factory.run.reason')}</h3>
          <p>{run.reason}</p>
        </section>
      {/if}

      {#if run.summary}
        <section class="factory-panel">
          <h3>{t('factory.run.summary')}</h3>
          <MarkdownContent class="msg-markdown" source={run.summary} />
        </section>
      {/if}

      {#if canReply}
        {@const key = replyKey(run)}
        <form
          class="factory-panel factory-form"
          onsubmit={(event) => {
            event.preventDefault();
            void replyToJob(model, run);
          }}
        >
          <label for="job-run-reply">{t('factory.run.reply')}</label>
          <TextArea
            id="job-run-reply"
            rows={3}
            autoGrow
            value={model.draft(key)}
            onInput={(value) => model.editDraft(key, value)}
          />
          <div>
            <Button
              variant="primary"
              type="submit"
              disabled={!model.draft(key).trim() || Boolean(model.pending)}
              >{t('factory.run.sendReply')}</Button
            >
          </div>
        </form>
      {/if}

      {#if run.prompt}
        <section class="factory-panel">
          <h3>{t('factory.run.prompt')}</h3>
          <MarkdownContent class="msg-markdown" source={run.prompt} />
        </section>
      {/if}

      {#if run.input_note}
        <section class="factory-panel">
          <h3>{t('factory.run.inputNote')}</h3>
          <MarkdownContent class="msg-markdown" source={run.input_note} />
        </section>
      {/if}

      {#if run.session_address && run.group_id && run.participant_id}
        <section class="factory-panel">
          <h3>{t('factory.run.session')}</h3>
          <div class="factory-session-slot">
            <SessionEmbed
              client={model.client}
              groupId={run.group_id}
              participantId={run.participant_id}
              presentation="conversation"
            />
          </div>
        </section>
      {:else if run.state === 'queued'}
        <section class="factory-panel">
          <h3>{t('factory.run.session')}</h3>
          <p class="factory-subtle">{t('factory.run.sessionPending')}</p>
        </section>
      {/if}
    </div>
  </section>
{/if}

<style>
  .factory-run-detail {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    overflow-wrap: anywhere;
    gap: 16px;
  }
  .factory-run-header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 12px;
  }
  .factory-run-title {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
    flex: 1 1 320px;
  }
  .factory-run-title h2 {
    margin: 0;
    font-size: 18px;
  }
  .factory-run-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  .factory-run-body {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 14px;
  }
  .factory-panel {
    grid-template-columns: minmax(0, 1fr);
    border: 1px solid var(--border);
    border-radius: 12px;
    background: var(--surface);
    padding: 16px;
    display: grid;
    gap: 8px;
  }
  .factory-panel--attention {
    border-color: var(--accent);
  }
  .factory-panel h3 {
    margin: 0;
    font-size: 14px;
    font-weight: 650;
  }
  .factory-session-slot {
    height: clamp(320px, 60dvh, 840px);
  }
</style>

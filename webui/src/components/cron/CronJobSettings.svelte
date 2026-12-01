<script>
  import { t } from '$lib/i18n.js';
  import { canWatch } from '$lib/cronView.js';
  import Button from '../ui/Button.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import Banner from '../ui/Banner.svelte';
  import TextField from '../ui/TextField.svelte';
  import TextArea from '../ui/TextArea.svelte';
  import NotificationPolicySelect from '../sessions/NotificationPolicySelect.svelte';
  import CronTimingSettings from './CronTimingSettings.svelte';
  import CronExecutionSettings from './CronExecutionSettings.svelte';
  import CronDeliverySettings from './CronDeliverySettings.svelte';
  import CronWatchSettings from './CronWatchSettings.svelte';
  import CronWebhookSettings from './CronWebhookSettings.svelte';
  import {
    displayValue,
    nextRunText,
    scheduleSummary,
    scheduleTechnicalValue,
    sessionSummary,
    lastResultSupport,
    remainingRunsLabel,
    outcomeLabel,
  } from './presentation.js';

  let {
    editor,
    systemTimezone,
    channels,
    agents,
    projects,
    agentOptions,
    agentLabel,
    onRepairDelivery,
  } = $props();
</script>

<form onsubmit={editor.submitForm}>
  {#if !editor.isCreating && editor.selectedJob}
    <div class="s-group cron-overview">
      <div class="cron-summary" aria-label={t('cron.detail.summary')}>
        <div class="cron-summary-item">
          <span class="cron-summary-label">
            {t('cron.detail.nextFire')}
          </span>
          <strong class="cron-summary-value">
            {nextRunText(editor.selectedJob)}
          </strong>
          <span class="cron-summary-support">
            {systemTimezone}
          </span>
        </div>
        <div class="cron-summary-item">
          <span class="cron-summary-label">
            {t('cron.detail.cadence')}
          </span>
          <strong class="cron-summary-value cron-summary-value--wrap">
            {scheduleSummary(editor.selectedJob)}
          </strong>
          {#if scheduleTechnicalValue(editor.selectedJob)}
            <span
              class="cron-summary-support"
              class:cron-summary-support--mono={editor.selectedJob
                .schedule_type === 'cron'}
            >
              {scheduleTechnicalValue(editor.selectedJob)}
            </span>
          {/if}
        </div>
        <div class="cron-summary-item">
          <span class="cron-summary-label">
            {t('cron.detail.lastResult')}
          </span>
          <strong class="cron-summary-value">
            {outcomeLabel(
              editor.selectedJob.last_outcome,
              editor.selectedJob.last_run_silent,
            )}
          </strong>
          <span class="cron-summary-support">
            {lastResultSupport(editor.selectedJob)}
          </span>
        </div>
        <div class="cron-summary-item">
          <span class="cron-summary-label">
            {t('cron.detail.target')}
          </span>
          <strong class="cron-summary-value">
            {agentLabel(editor.selectedJob.agent_id)}
          </strong>
          <span class="cron-summary-support">
            {sessionSummary(editor.selectedJob)}
          </span>
        </div>
      </div>

      <details class="s-disclosure cron-execution-details">
        <summary>
          {t('cron.detail.executionDetails')}
        </summary>
        <dl class="s-disclosure__body cron-execution-grid">
          <div>
            <dt>{t('cron.detail.lastAttempt')}</dt>
            <dd>
              {displayValue(editor.selectedJob.last_attempt_at_display)}
            </dd>
          </div>
          <div>
            <dt>{t('cron.detail.lastFired')}</dt>
            <dd>
              {displayValue(editor.selectedJob.last_fired_at_display)}
            </dd>
          </div>
          <div>
            <dt>
              {t('cron.detail.lastCompleted')}
            </dt>
            <dd>
              {displayValue(editor.selectedJob.last_completed_at_display)}
            </dd>
          </div>
          <div>
            <dt>{t('cron.detail.lastRun')}</dt>
            <dd class="cron-execution-grid__id">
              {displayValue(editor.selectedJob.last_run_id)}
            </dd>
          </div>
          {#if editor.selectedJob.watch}
            <div>
              <dt>{t('cron.detail.lastCheck')}</dt>
              <dd>
                {displayValue(editor.selectedJob.last_checked_at_display)}
              </dd>
            </div>
            <div>
              <dt>{t('cron.detail.lastChange')}</dt>
              <dd>
                {displayValue(editor.selectedJob.last_changed_at_display)}
              </dd>
            </div>
          {/if}
          <div>
            <dt>{t('cron.detail.failures')}</dt>
            <dd>{editor.selectedJob.consecutive_failures}</dd>
          </div>
          <div>
            <dt>
              {t('cron.detail.remainingRuns')}
            </dt>
            <dd>{remainingRunsLabel(editor.selectedJob)}</dd>
          </div>
          <div>
            <dt>{t('cron.detail.scheduleId')}</dt>
            <dd class="cron-execution-grid__id">
              {editor.selectedJob.id}
            </dd>
          </div>
        </dl>
      </details>

      <!-- The latest answer that was not silent; a silent Run
         keeps the one before it. -->
      {#if editor.selectedJob.last_result}
        <details class="s-disclosure cron-last-answer">
          <summary>
            {t('cron.detail.lastAnswer')}
            {#if editor.selectedJob.last_result.at_display}
              <span class="s-disclosure__meta cron-last-answer__time">
                {editor.selectedJob.last_result.at_display}
              </span>
            {/if}
          </summary>
          <p class="s-disclosure__body cron-last-answer__text">
            {editor.selectedJob.last_result.text}
          </p>
        </details>
      {/if}
    </div>

    {#if editor.selectedJob.unread_alert}
      <!-- Stays until marked read, or the job's next success (or retried delivery). -->
      <Banner variant="error" role="alert" data-testid="cron-unread-alert">
        <div>
          <p>{editor.selectedJob.unread_alert.message}</p>
          {#if editor.selectedJob.unread_alert.at_display}
            <p class="cron-alert-time">
              {t('cron.alert.at', {
                time: editor.selectedJob.unread_alert.at_display,
              })}
            </p>
          {/if}
        </div>
        <Button
          disabled={Boolean(editor.mutatingJobId)}
          onClick={() => editor.acknowledgeAlert(editor.selectedJob)}
        >
          {t('cron.alert.acknowledge')}
        </Button>
      </Banner>
    {/if}
    {#if editor.selectedJob.delivery_progress.waiting}
      <Banner
        variant={editor.selectedJob.delivery_progress.uncertain
          ? 'error'
          : 'warn'}
        role="status"
        data-testid="cron-delivery-progress"
      >
        <div>
          <p>
            {t('cron.delivery.waiting', {
              count: editor.selectedJob.delivery_progress.waiting,
            })}
          </p>
          {#if editor.selectedJob.delivery_progress.uncertain}
            <p>{t('cron.delivery.uncertain')}</p>
          {:else if editor.selectedJob.delivery_progress.error}
            <p>{editor.selectedJob.delivery_progress.error}</p>
          {/if}
          {#if editor.selectedJob.delivery_progress.platform_blocked}
            <p>
              {t('cron.delivery.platformBlocked', {
                count: editor.selectedJob.delivery_progress.platform_blocked,
              })}
            </p>
          {/if}
          {#if editor.selectedJob.delivery_progress.dropped}
            <p>
              {t('cron.delivery.dropped', {
                count: editor.selectedJob.delivery_progress.dropped,
              })}
            </p>
          {/if}
        </div>
        <Button
          disabled={Boolean(editor.mutatingJobId)}
          onClick={() => editor.retryDelivery(editor.selectedJob)}
        >
          {editor.selectedJob.delivery_progress.uncertain
            ? t('cron.delivery.checkedRetry')
            : t('cron.delivery.retry')}
        </Button>
        {#if editor.selectedJob.delivery_progress.platform_blocked}
          <Button
            disabled={Boolean(editor.mutatingJobId)}
            onClick={() => onRepairDelivery(editor.selectedJob)}
          >
            {t('cron.delivery.chooseTarget')}
          </Button>
        {/if}
      </Banner>
    {/if}
    {#if editor.selectedJob.last_error}
      <Banner variant="error" role="status">
        {editor.selectedJob.last_error}
      </Banner>
    {/if}
    <!-- Cleared by the next successful check. -->
    {#if editor.selectedJob.watch && editor.selectedJob.last_check_error}
      <Banner variant="error" role="status" data-testid="cron-check-error">
        {editor.selectedJob.last_check_error}
      </Banner>
    {/if}
  {/if}

  <CronTimingSettings {editor} {channels} {systemTimezone} />
  <CronExecutionSettings {editor} {agentOptions} {agents} {projects}>
    {#snippet taskSection()}
      <section
        class="s-section cron-task-section"
        aria-labelledby="cron-section-task"
      >
        <header class="s-section__head">
          <h3 class="s-section__title" id="cron-section-task">
            {t('cron.sections.task')}
          </h3>
        </header>
        <p class="s-section__desc">
          {t('cron.sections.taskSubtitle')}
        </p>
        <div class="s-section__body">
          <div class="s-group">
            <div class="s-row">
              <div class="s-row-info">
                <label class="s-row-label" for="cron-job-name">
                  {t('cron.form.name')}
                </label>
              </div>
              <div class="s-row-control">
                <TextField
                  id="cron-job-name"
                  value={editor.formValues.name}
                  placeholder={t('cron.form.namePlaceholder')}
                  disabled={editor.isCreating && editor.submittingForm}
                  onInput={(value) => editor.updateFormField('name', value)}
                />
              </div>
            </div>

            {#if editor.isTaskSchedule}
              <p class="s-row-desc">
                {t('automation.programPrompt')}
              </p>
            {:else}
              <div class="s-row s-row--stacked cron-prompt-row">
                <label class="s-row-label" for="cron-job-prompt">
                  {t('cron.form.prompt')}
                  <span class="cron-required" aria-hidden="true">*</span>
                </label>
                <TextArea
                  id="cron-job-prompt"
                  class="cron-prompt-editor"
                  value={editor.formValues.prompt}
                  rows={8}
                  placeholder={t('cron.form.promptPlaceholder')}
                  disabled={editor.isCreating && editor.submittingForm}
                  onInput={(value) => editor.updateFormField('prompt', value)}
                />
              </div>
              {#if editor.isWebhookSchedule || editor.isEmailSchedule || editor.isEventSchedule}
                <p class="s-row-desc">{t('automation.eventData')}</p>
              {/if}
            {/if}
          </div>
        </div>
      </section>
    {/snippet}
    {#snippet resultSection()}
      <CronDeliverySettings {editor} {channels} />

      <section class="s-section" aria-labelledby="cron-notifications-title">
        <header class="s-section__head">
          <h3 class="s-section__title" id="cron-notifications-title">
            {t('notifications.label')}
          </h3>
        </header>
        <div class="s-section__body">
          <div class="s-group">
            <div class="s-row">
              <div class="s-row-info">
                <p class="s-row-desc">
                  {t('notifications.scheduleHelp')}
                </p>
              </div>
              <div class="s-row-control">
                <NotificationPolicySelect
                  value={editor.formValues.notification_policy}
                  onChange={(value) =>
                    editor.updateFormField('notification_policy', value)}
                />
              </div>
            </div>
          </div>
        </div>
      </section>
    {/snippet}
    {#snippet advancedSettings()}
      {#if canWatch(editor.formValues.schedule_type)}
        <CronWatchSettings {editor} />
      {/if}
    {/snippet}
  </CronExecutionSettings>
  {#if editor.isWebhookSchedule || editor.isTaskSchedule}
    <CronWebhookSettings {editor} {systemTimezone} />
  {/if}

  <!-- Identifier and deletion close the page, after everything the
     user edits. -->
  {#if !editor.isCreating && editor.selectedJob}
    <div class="s-group cron-technical-group">
      <details class="s-disclosure cron-technical-details">
        <summary>
          {t('cron.detail.technicalDetails')}
        </summary>
        <div class="s-disclosure__body cron-technical-content">
          <div class="cron-technical-id">
            <span class="cron-technical-label">
              {t('cron.detail.scheduleId')}
            </span>
            <code>{editor.selectedJob.id}</code>
          </div>
          <Button
            variant="danger"
            ariaLabel={t('cron.actions.deleteJob', {
              id: editor.selectedJob.id,
            })}
            data-testid={`cron-delete-${editor.selectedJob.id}`}
            disabled={editor.submittingForm ||
              editor.mutatingJobId === editor.selectedJob.id}
            onClick={() => editor.deleteJob(editor.selectedJob)}
          >
            {t('common.delete')}
          </Button>
        </div>
      </details>
    </div>
  {/if}

  {#if editor.formErrorMessage}
    <div class="cron-form-error">
      <Banner variant="error" role="alert">
        {editor.formErrorMessage}
      </Banner>
    </div>
  {/if}

  <div class="cron-detail-footer">
    {#if editor.isCreating}
      <Button
        variant="secondary"
        disabled={editor.submittingForm}
        onClick={editor.cancelCreate}
      >
        {t('common.cancel')}
      </Button>
      <Button variant="primary" type="submit" disabled={editor.submittingForm}>
        {editor.submittingForm ? t('common.saving') : t('common.save')}
      </Button>
    {:else}
      <SaveStatus
        type="submit"
        saving={editor.submittingForm}
        pending={editor.isDirty}
      />
    {/if}
  </div>
</form>

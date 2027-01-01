<script>
  // The Agent jobs of one calendar event: the Cron jobs bound to it as a
  // compact list (when each runs relative to the event, its Agent and state;
  // the instruction, next Run and last result in its details card), each with
  // a row menu to open its Session, edit or delete it. Adding or editing a job
  // opens its own dialog above the event's card; an existing job saves itself
  // while it is edited, a new one when it is added.
  import { onDestroy, onMount } from 'svelte';
  import Button from './ui/Button.svelte';
  import Banner from './ui/Banner.svelte';
  import ConfirmDialog from './ui/ConfirmDialog.svelte';
  import ContextMenu from './ui/ContextMenu.svelte';
  import { contextMenuAnchor, isContextMenuKey } from './ui/contextMenu.js';
  import FormField from './ui/FormField.svelte';
  import InfoHint from './ui/InfoHint.svelte';
  import Modal from './ui/Modal.svelte';
  import SaveStatus from './ui/SaveStatus.svelte';
  import StatusChip from './ui/StatusChip.svelte';
  import TextArea from './ui/TextArea.svelte';
  import TextField from './ui/TextField.svelte';
  import {
    createDebouncedAutosave,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import { portal } from '$lib/dropdownPanel.js';
  import { tooltip } from '$lib/tooltip.js';
  import Dropdown from './Dropdown.svelte';
  import CronSessionSettings from './cron/CronSessionSettings.svelte';
  import { t, activeLocaleTag } from '$lib/i18n.js';
  import {
    createCronJob,
    updateCronJob,
    deleteCronJob,
    listAgents,
    listProjects,
  } from '$lib/api.js';
  import {
    buildAgentTargetOptions,
    createAgentTargetCatalogLoader,
  } from '$lib/agentTargetOptions.js';
  import {
    CRON_DELIVERY_APP,
    applySavedCronSession,
    cronAgentSelection,
    cronSessionFields,
    renameCronAgent,
    trackCronRequest,
    updateCronFormField,
    cronSessionPayload,
    eventTimeFields,
    eventTimeText,
  } from '$lib/cronView.js';
  import { eventJobDueAt, eventJobs } from '$lib/calendarView.js';
  import {
    compactTimestamp,
    cronSessionError,
    eventDirectionOptions,
    eventEdgeOptions,
    eventTimeLabel,
    eventUnitOptions,
    outcomeLabel,
    reportCronChange,
    statusChipVariant,
    statusLabel,
  } from './cron/presentation.js';

  let {
    eventId,
    // The shown occurrence: its due times are listed.
    occurrence,
    // Every Agent job (Cron jobs of schedule type event); this event's show.
    jobs = [],
    // Why the jobs could not be read, or ''.
    jobsError = '',
    jobsComplete = true,
    onRetry,
    timeZone = 'UTC',
    serverUnavailable = false,
    // Bumped when the Agents change, such as a new name.
    agentsRefreshToken = 0,
    projectsRefreshToken = 0,
    subscribeAgentRenames = null,
    onToast = () => {},
    onChanged = () => {},
    onOpenSession = null,
  } = $props();
  // Independent reads keep one roster change from superseding the other.
  let targetAgents = $state.raw([]);
  let targetTeams = $state.raw([]);
  let options = $derived(buildAgentTargetOptions(targetAgents, targetTeams));
  let agentsRequested = 0;
  let agentsShown = 0;
  let initialTargets;
  let projects = $state.raw([]);
  let projectError = $state('');
  let agentError = $state('');
  // The job in the dialog: null while it is closed, without an id while it
  // is being added.
  let editor = $state(null);
  // Why the Agents could not be listed; shown with the list.
  let catalogError = $derived(agentError || projectError);
  // Why the job in the dialog could not be saved; shown in the dialog.
  let error = $state('');
  let busy = $state(false);
  let saving = $state(false);
  let baseline = $state.raw(null);
  let pendingSave = null;
  // The job whose deletion waits for confirmation, and why it failed.
  let deleting = $state(null);
  let deleteError = $state('');
  // The open row menu (./ui/ContextMenu.svelte), or null.
  let menu = $state(null);
  const autosaveContext = useAutosaveContext();
  const autosave = createDebouncedAutosave({
    getSnapshot: () => ({ eventId, ...editor }),
    hasChanges: () =>
      Boolean(editor?.id) && Object.keys(jobChanges(editor)).length > 0,
    save,
  });
  const unregister = autosaveContext.register(autosave.participant);
  $effect(() => {
    if (saving || serverUnavailable || !autosave.participant.hasChanges())
      return;
    autosave.scheduleRun();
    return autosave.cancelPendingTimer;
  });
  onDestroy(() => {
    unregister();
    autosave.cancelPendingTimer();
  });

  // Only submit what the user edited. In particular, resending a blank
  // Session id by itself would tell Cron to start fresh on every Run.
  function jobChanges(values) {
    const changes = cronSessionPayload(values, baseline);
    const prompt = values.prompt.trim();
    if (!baseline || prompt !== baseline.prompt.trim()) changes.prompt = prompt;
    const time = eventTimeText(values);
    if (!baseline || time !== eventTimeText(baseline))
      changes.event_time = time;
    return changes;
  }

  function updateField(field, value) {
    updateCronFormField(editor, field, value, targetAgents);
    error = '';
  }

  let shownJobs = $derived(eventJobs(jobs, eventId));
  // Keep the stored Agent address when the target catalog is incomplete.
  let targetOptions = $derived(
    editor?.agent_id &&
      !options.some((option) => option.value === editor.agent_id)
      ? [
          {
            value: editor.agent_id,
            label: t('calendar.jobs.unavailableAgent', {
              agent: editor.agent_id,
            }),
            disabled: true,
          },
          ...options,
        ]
      : options,
  );
  const directionOptions = eventDirectionOptions();
  const unitOptions = eventUnitOptions();
  const edgeOptions = eventEdgeOptions();

  const targetCatalog = createAgentTargetCatalogLoader({ listProjects });
  $effect(() => {
    void projectsRefreshToken;
    void targetCatalog.load().then((catalog) => {
      if (!catalog) return;
      projects = catalog.projects;
      targetTeams = catalog.projectTeams;
      projectError = catalog.projectError
        ? (catalog.projectError.message ?? String(catalog.projectError))
        : catalog.failedProjects.length
          ? t('calendar.jobs.targetsPartial')
          : '';
    });
  });

  onMount(() => {
    const unsubscribe = subscribeAgentRenames?.((oldId, newId) => {
      baseline = renameCronAgent(editor, baseline, oldId, newId);
      pendingSave?.renameAgent(oldId, newId);
    });
    return () => {
      unsubscribe?.();
      targetCatalog.dispose();
    };
  });

  $effect(() => {
    void agentsRefreshToken;
    const read = reloadAgents();
    initialTargets ??= read;
  });

  async function reloadAgents() {
    const request = ++agentsRequested;
    try {
      const result = await listAgents();
      if (request < agentsShown) return;
      targetAgents = result?.agents ?? [];
      agentError =
        result?.complete === false ? t('calendar.jobs.targetsPartial') : '';
    } catch (failure) {
      if (request < agentsShown) return;
      agentError = failure.message ?? String(failure);
    }
    agentsShown = request;
  }

  function agentLabel(target) {
    return options.find((option) => option.value === target)?.label ?? target;
  }

  // A menu or transition may outlive the row that opened it.
  function withJob(id, action) {
    return autosaveContext.requestTransition(() => {
      const current = shownJobs.find((job) => job.id === id);
      if (current) return action(current);
    });
  }

  async function editJob(id) {
    // The row can appear before the roster supplies its Identity Agent's stamp.
    if (!agentsShown) await initialTargets;
    if (agentsShown) return withJob(id, beginNow);
  }

  // A new job runs 30 minutes before the event starts.
  function beginNow(job) {
    const time = job
      ? eventTimeFields(job.event_edge, job.event_offset_minutes)
      : eventTimeFields('start', -30);
    editor = {
      id: job?.id ?? '',
      prompt: job?.prompt ?? '',
      ...cronSessionFields(job, targetAgents),
      ...time,
    };
    if (!job) updateField('agent_id', options[0]?.value ?? '');
    baseline = job ? { ...editor } : null;
    error = '';
  }

  // Closing the dialog keeps an existing job's last edit: the pending save
  // runs first. A job being added is discarded.
  function close() {
    return autosaveContext.requestTransition(() => {
      editor = null;
      error = '';
    });
  }

  async function save() {
    if (!editor || busy || saving) return false;
    const eventTime = eventTimeText(editor);
    if (!editor.agent_id || !editor.prompt.trim() || !eventTime) {
      error = t('calendar.jobs.required');
      return false;
    }
    const sessionError = cronSessionError(editor, baseline);
    if (sessionError) {
      error = sessionError;
      return false;
    }
    const submitted = { ...editor };
    pendingSave = trackCronRequest(submitted);
    const submittedEventId = eventId;
    const fields = jobChanges(submitted);
    if (submitted.id) saving = true;
    else busy = true;
    error = '';
    try {
      let saved;
      if (submitted.id) {
        saved = await updateCronJob({ id: submitted.id, ...fields });
      } else {
        // Automations can change where answers go.
        saved = await createCronJob({
          ...fields,
          schedule_type: 'event',
          event_id: submittedEventId,
          delivery: { kind: CRON_DELIVERY_APP },
        });
      }
      reportCronChange(onToast, saved);
      saved = pendingSave.resolveJob(saved);
      const fresh = pendingSave.renamed
        ? await onChanged(saved.id, saved, { waitForJobs: true })
        : await onChanged(saved.id, saved);
      saved = fresh ?? pendingSave.resolveJob(saved);
      if (editor?.id === submitted.id && eventId === submittedEventId) {
        if (submitted.id) {
          baseline = {
            ...submitted,
            ...applySavedCronSession(editor, submitted, saved, targetAgents),
          };
        } else editor = null;
      }
      return true;
    } catch (e) {
      error = e.message ?? String(e);
      return false;
    } finally {
      pendingSave = null;
      busy = false;
      saving = false;
    }
  }

  function requestRemove(job) {
    deleteError = '';
    deleting = job;
  }

  async function removeNow() {
    const id = deleting?.id;
    if (!id || busy) return;
    busy = true;
    deleteError = '';
    try {
      const result = await deleteCronJob(id);
      reportCronChange(onToast, result, { id });
      deleting = null;
      if (editor?.id === id) editor = null;
      await onChanged(id, null);
    } catch (e) {
      deleteError = e.message ?? String(e);
    } finally {
      busy = false;
    }
  }

  // A job is named by when it runs; its instruction can be long.
  function jobName(job) {
    return eventTimeLabel(job.event_edge, job.event_offset_minutes);
  }

  function jobMenu(job) {
    const blocked = busy || serverUnavailable;
    return {
      label: t('calendar.jobs.actions', { name: jobName(job) }),
      items: [
        ...(job.session_id && onOpenSession
          ? [
              {
                id: 'session',
                label: t('calendar.jobs.openSession'),
                group: 'open',
                onSelect: () =>
                  withJob(job.id, (current) => {
                    if (current.session_id)
                      return onOpenSession?.(
                        current.target,
                        current.session_id,
                      );
                  }),
              },
            ]
          : []),
        {
          id: 'edit',
          label: t('common.edit'),
          group: 'open',
          disabled: blocked,
          onSelect: () => editJob(job.id),
        },
        {
          id: 'delete',
          label: t('calendar.jobs.delete'),
          danger: true,
          group: 'delete',
          disabled: blocked,
          onSelect: () => withJob(job.id, requestRemove),
        },
      ],
    };
  }

  function openMenu(job, event) {
    event.preventDefault();
    menu = { ...contextMenuAnchor(event), ...jobMenu(job) };
  }

  // When the job is due for the shown occurrence: the time alone on the
  // occurrence's own day, else with its date.
  function dueText(job) {
    const due = occurrence ? eventJobDueAt(job, occurrence) : null;
    if (!due) return '';
    const sameDay =
      dayInZone(due) === dayInZone(new Date(occurrence.start_utc));
    return new Intl.DateTimeFormat(activeLocaleTag(), {
      timeZone,
      ...(sameDay ? {} : { weekday: 'short', day: 'numeric', month: 'short' }),
      hour: 'numeric',
      minute: '2-digit',
    }).format(due);
  }

  function dayInZone(date) {
    return new Intl.DateTimeFormat('en-CA', {
      timeZone,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).format(date);
  }

  // The next Run and the last result, in the server zone.
  function runText(job) {
    const parts = [
      job.next_fire_at
        ? t('calendar.jobs.next', {
            time: compactTimestamp(job.next_fire_at, timeZone),
          })
        : t('calendar.jobs.noNext'),
    ];
    if (job.last_outcome) {
      const at = job.last_completed_at || job.last_fired_at;
      parts.push(
        at
          ? t('calendar.jobs.lastAt', {
              outcome: outcomeLabel(job.last_outcome),
              time: compactTimestamp(at, timeZone),
            })
          : t('calendar.jobs.last', {
              outcome: outcomeLabel(job.last_outcome),
            }),
      );
    }
    return parts.join(' · ');
  }

  // A row's details card: the whole instruction and how the job runs.
  function jobDetails(job) {
    return {
      title: eventTimeLabel(job.event_edge, job.event_offset_minutes),
      text: job.prompt,
      rows: [
        { label: t('calendar.jobs.agent'), value: agentLabel(job.target) },
        { label: t('calendar.jobs.runs'), value: runText(job) },
      ],
    };
  }
</script>

<section class="calendar-jobs" aria-labelledby="calendar-jobs-heading">
  <div class="calendar-jobs-heading">
    <h3 id="calendar-jobs-heading">{t('calendar.jobs.heading')}</h3>
    <InfoHint text={t('calendar.jobs.help')} />
  </div>
  {#if jobsError || jobsComplete === false}
    <Banner variant={jobsError ? 'error' : 'warn'} role="status">
      <span
        >{jobsError
          ? t('calendar.jobs.loadError')
          : t('calendar.jobs.incomplete')}
        {jobsError}</span
      >
      <Button variant="tertiary" onClick={onRetry}>{t('common.retry')}</Button>
    </Banner>
  {:else if jobsComplete && shownJobs.length === 0}
    <p class="calendar-jobs-empty">{t('calendar.jobs.empty')}</p>
  {/if}
  {#if shownJobs.length > 0}
    <ul class="calendar-job-list">
      {#each shownJobs as job (job.id)}
        {@const due = dueText(job)}
        <li
          class="calendar-job-row"
          class:calendar-job-row--inactive={job.status !== 'active'}
          data-testid={`calendar-job-${job.id}`}
        >
          <button
            type="button"
            class="calendar-job-main"
            use:tooltip={() => jobDetails(job)}
            onclick={() => {
              if (!busy && !serverUnavailable) editJob(job.id);
            }}
            oncontextmenu={(event) => openMenu(job, event)}
            onkeydown={(event) => {
              if (isContextMenuKey(event)) openMenu(job, event);
            }}
          >
            <span class="calendar-job-summary">
              <strong
                >{eventTimeLabel(
                  job.event_edge,
                  job.event_offset_minutes,
                )}</strong
              >
              {#if due}<span class="calendar-job-due">{due}</span>{/if}
            </span>
            <span class="calendar-job-agent"
              >{agentLabel(job.target)} · {job.prompt}</span
            >
            {#if job.last_error}
              <span class="calendar-job-error">
                {t('calendar.jobs.error', { reason: job.last_error })}
              </span>
            {/if}
          </button>
          <StatusChip variant={statusChipVariant(job)}
            >{statusLabel(job.status)}</StatusChip
          >
          <Button
            variant="tertiary"
            icon
            class="calendar-job-menu"
            ariaLabel={t('calendar.jobs.actions', { name: jobName(job) })}
            aria-haspopup="menu"
            onClick={(event) => openMenu(job, event)}
            ><svg
              width="16"
              height="16"
              viewBox="0 0 16 16"
              fill="currentColor"
              aria-hidden="true"
              ><circle cx="3.5" cy="8" r="1.25" /><circle
                cx="8"
                cy="8"
                r="1.25"
              /><circle cx="12.5" cy="8" r="1.25" /></svg
            ></Button
          >
        </li>
      {/each}
    </ul>
  {/if}
  {#if catalogError}
    <p class="calendar-jobs-notice" role="status">{catalogError}</p>
  {/if}
  <div>
    <Button
      variant="tertiary"
      class="calendar-jobs-add"
      disabled={busy || serverUnavailable || editor !== null}
      onClick={() => autosaveContext.requestTransition(() => beginNow(null))}
      ><svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"
        ><path
          d="M8 3.25v9.5M3.25 8h9.5"
          fill="none"
          stroke="currentColor"
          stroke-width="1.5"
          stroke-linecap="round"
        /></svg
      >{t('calendar.jobs.add')}</Button
    >
  </div>
</section>

<ContextMenu {menu} onClose={() => (menu = null)} />

<!-- The dialogs leave the event's card, which floats on its own layer. -->
{#if editor || deleting}
  <div class="calendar-job-dialogs" use:portal>
    {#if editor}
      <Modal
        title={editor.id
          ? t('calendar.jobs.editTitle')
          : t('calendar.jobs.add')}
        description={occurrence?.recurring
          ? t('calendar.jobs.leadSeries', { title: occurrence?.title ?? '' })
          : t('calendar.jobs.lead', { title: occurrence?.title ?? '' })}
        size="md"
        class="calendar-job-dialog"
        closeDisabled={busy}
        onClose={close}
      >
        {#snippet body()}
          <form
            class="calendar-job-editor"
            onsubmit={(event) => {
              event.preventDefault();
              if (editor.id) autosave.participant.runSave('manual');
              else save();
            }}
          >
            <div class="modal-body">
              <FormField
                label={t('calendar.jobs.agent')}
                controlId="calendar-job-target"
              >
                <Dropdown
                  id="calendar-job-target"
                  value={cronAgentSelection(editor, targetAgents)}
                  options={targetOptions}
                  placeholder={t('calendar.jobs.chooseAgent')}
                  ariaLabel={t('calendar.jobs.agent')}
                  disabled={busy}
                  onValueChange={(next) => updateField('agent_id', next)}
                />
              </FormField>
              <CronSessionSettings
                calendar
                values={editor}
                {baseline}
                {projects}
                disabled={busy}
                onChange={updateField}
              />
              <div class="calendar-job-timing">
                <FormField
                  label={t('cron.eventTime.when')}
                  controlId="calendar-job-direction"
                >
                  <div class="calendar-job-pair">
                    <Dropdown
                      id="calendar-job-direction"
                      value={editor.event_direction}
                      options={directionOptions}
                      ariaLabel={t('cron.eventTime.when')}
                      disabled={busy}
                      onValueChange={(next) => (editor.event_direction = next)}
                    />
                    <Dropdown
                      id="calendar-job-edge"
                      value={editor.event_edge}
                      options={edgeOptions}
                      ariaLabel={t('cron.eventTime.edge')}
                      disabled={busy}
                      onValueChange={(next) => (editor.event_edge = next)}
                    />
                  </div>
                </FormField>
                {#if editor.event_direction !== 'at'}
                  <FormField
                    label={t('cron.eventTime.offset')}
                    controlId="calendar-job-amount"
                  >
                    <div class="calendar-job-pair">
                      <TextField
                        id="calendar-job-amount"
                        class="calendar-job-amount"
                        type="number"
                        min="1"
                        value={editor.event_amount}
                        ariaLabel={t('cron.eventTime.amount')}
                        disabled={busy}
                        onInput={(value) => (editor.event_amount = value)}
                      />
                      <Dropdown
                        id="calendar-job-unit"
                        value={editor.event_unit}
                        options={unitOptions}
                        ariaLabel={t('cron.eventTime.unit')}
                        disabled={busy}
                        onValueChange={(next) => (editor.event_unit = next)}
                      />
                    </div>
                  </FormField>
                {/if}
              </div>
              <FormField
                label={t('calendar.jobs.instruction')}
                controlId="calendar-job-prompt"
                ><TextArea
                  id="calendar-job-prompt"
                  disabled={busy}
                  value={editor.prompt}
                  onInput={(value) => (editor.prompt = value)}
                  rows={4}
                  placeholder={t('calendar.jobs.instructionPlaceholder')}
                /></FormField
              >
              {#if error}<Banner variant="error">{error}</Banner>{/if}
            </div>
            <div class="modal-footer">
              {#if editor.id}
                <div class="modal-footer__start">
                  <SaveStatus
                    {saving}
                    pending={autosave.participant.hasChanges()}
                    onClick={() => autosave.participant.runSave('manual')}
                  />
                </div>
                <Button variant="primary" onClick={close}
                  >{t('calendar.jobs.done')}</Button
                >
              {:else}
                <Button variant="secondary" disabled={busy} onClick={close}>
                  {t('common.cancel')}
                </Button>
                <Button
                  variant="primary"
                  type="submit"
                  loading={busy}
                  disabled={serverUnavailable}
                >
                  {t('calendar.jobs.create')}
                </Button>
              {/if}
            </div>
          </form>
        {/snippet}
      </Modal>
    {/if}
    {#if deleting}
      <ConfirmDialog
        title={t('calendar.jobs.deleteTitle', { name: jobName(deleting) })}
        body={t('calendar.jobs.deleteBody')}
        confirmLabel={t('common.delete')}
        {busy}
        error={deleteError}
        onConfirm={removeNow}
        onCancel={() => (deleting = null)}
      />
    {/if}
  </div>
{/if}

import { onDestroy, untrack } from 'svelte';
import {
  createCronFormValues,
  cronFormFingerprint,
  cronRepeatChanged,
  updateCronFormField,
  cronIntervalSeconds,
  CRON_DELIVERY_CHAT,
  CRON_FREQUENCY_CUSTOM,
  CRON_SCHEDULE_TYPE_CRON,
  CRON_SCHEDULE_TYPE_EVENT,
  CRON_SCHEDULE_TYPE_INTERVAL,
  CRON_SCHEDULE_TYPE_ONCE,
  CRON_SCHEDULE_TYPE_WEBHOOK,
  CRON_SCHEDULE_TYPE_EMAIL,
  CRON_WATCH_COMMAND,
  CRON_WATCH_URL,
  applyCronListResponse,
  applySavedCronSession,
  renameCronAgent,
  renameCronJob,
  trackCronRequest,
  canWatch,
  eventTimeText,
  updateCronSchedule,
  buildCreateCronPayload,
  buildUpdateCronPayload,
  CRON_STATUS_ACTIVE,
} from '$lib/cronView.js';
import { useAutosaveContext, createDebouncedAutosave } from '$lib/autosave.js';
import { t } from '$lib/i18n.js';
import {
  createCronJob,
  updateCronJob,
  disableCronJob,
  enableCronJob,
  retryCronDelivery,
  markCronRead,
  convertCronToReminder,
  deleteCronJob,
  getCronWebhookSecret,
  rotateCronWebhookSecret,
} from '$lib/api.js';
import {
  cronSessionError,
  describeCron,
  isTerminalJob,
} from './presentation.js';
import { automationPlace } from './navigation.js';

// The place segment of a new job's form; any other segment is a job id.
export const NEW_JOB_PLACE = 'new';

export function createCronEditor(context) {
  const initialFormValues = createCronFormValues();

  // The detail pane edits either an existing job (a selected id) or a fresh
  // create draft (`isCreating`). Its form + validation state is panel-local; the
  // list is the master. Selecting a row, or starting a job, reseeds these.
  let selectedJobId = $state('');

  let isCreating = $state(false);
  let createParentPlace = [];

  let formValues = $state(initialFormValues);

  let formBaseline = $state(cronFormFingerprint(initialFormValues));
  let savedValues = $derived(isCreating ? null : JSON.parse(formBaseline));

  let formErrorMessage = $state('');

  let submittingForm = $state(false);

  // The id of the job whose enable/disable/delete mutation is in flight, so its
  // controls disable without freezing the whole pane.
  let mutatingJobId = $state('');
  let convertingJobId = $state('');
  let convertingSelected = $derived(
    Boolean(convertingJobId) && convertingJobId === selectedJobId,
  );

  // The cron job awaiting delete confirmation (null = dialog closed).
  let deleteConfirmJob = $state(null);

  let pendingDiscardAction = null;

  // The shown webhook job's secret once the user asked to see it; '' while
  // hidden. It is never kept beyond the shown job.
  let webhookSecret = $state('');

  let webhookSecretBusy = $state(false);
  let secretRevision = 0;

  function forgetSecret() {
    secretRevision++;
    webhookSecret = '';
    showRotateConfirm = false;
  }

  let showRotateConfirm = $state(false);

  let showDiscardConfirm = $state(false);

  let pendingJobsResult = null;
  let pendingSave = null;

  let selectedJob = $derived(
    context.jobs.find((job) => job.id === selectedJobId) ?? null,
  );

  // The detail form is shown when creating, or when a real job is selected.
  let showDetailForm = $derived(isCreating || Boolean(selectedJob));

  let isDirty = $derived(
    showDetailForm && cronFormFingerprint(formValues) !== formBaseline,
  );

  const autosaveContext = useAutosaveContext();

  const autosave = createDebouncedAutosave({
    getSnapshot: () => ({ jobId: selectedJobId, values: formValues }),
    hasChanges: () => !isCreating && isDirty,
    save: () => persistForm(),
  });

  const unregisterAutosave = autosaveContext.register(autosave.participant);

  $effect(() => {
    if (isCreating || !isDirty || submittingForm || convertingSelected) return;
    autosave.scheduleRun();
    return autosave.cancelPendingTimer;
  });
  onDestroy(() => {
    unregisterAutosave();
    autosave.cancelPendingTimer();
  });

  // A new job is created only by Save, so its changed form is kept outside
  // the view (`context.newJobDraft`): leaving it by any navigation keeps the
  // draft, and opening the new job's form again continues it. Only Cancel,
  // a reset and a successful Save discard it.
  $effect(() => {
    if (!isCreating) return;
    const draft = isDirty ? $state.snapshot(formValues) : null;
    untrack(() => {
      context.newJobDraft = draft;
    });
  });

  function submitForm(event) {
    event.preventDefault();
    if (isCreating) return persistForm();
    return autosave.participant.runSave('manual');
  }

  let isCronSchedule = $derived(
    formValues.schedule_type === CRON_SCHEDULE_TYPE_CRON,
  );

  let isIntervalSchedule = $derived(
    formValues.schedule_type === CRON_SCHEDULE_TYPE_INTERVAL,
  );

  let isOnceSchedule = $derived(
    formValues.schedule_type === CRON_SCHEDULE_TYPE_ONCE,
  );

  // A job bound to a calendar event keeps its event; its event time is
  // editable.
  let isEventSchedule = $derived(
    formValues.schedule_type === CRON_SCHEDULE_TYPE_EVENT,
  );

  let isWebhookSchedule = $derived(
    formValues.schedule_type === CRON_SCHEDULE_TYPE_WEBHOOK,
  );

  let isTaskSchedule = $derived(formValues.schedule_type === 'task');
  let isStartupSchedule = $derived(formValues.schedule_type === 'startup');

  let isEmailSchedule = $derived(
    formValues.schedule_type === CRON_SCHEDULE_TYPE_EMAIL,
  );

  // The readable sentence for the cron expression being edited; empty for
  // one-time and interval schedules, which describe themselves.
  let scheduleDescription = $derived(
    isCronSchedule ? describeCron(formValues.cron_expression) : '',
  );

  // The generated expression is shown next to its sentence for the planner
  // frequencies; Custom edits it in its own field.
  let showsGeneratedExpression = $derived(
    isCronSchedule &&
      formValues.frequency !== CRON_FREQUENCY_CUSTOM &&
      Boolean(formValues.cron_expression),
  );

  let detailTitle = $derived(
    isCreating
      ? isWebhookSchedule
        ? t('cron.detail.createWebhookTitle')
        : t('cron.detail.createTitle')
      : selectedJob?.name || t('cron.detail.editTitle'),
  );

  // Selecting another job is a step; the view shows the job once the place
  // names it. A changed new job's form stays kept for its return.
  function selectJob(job) {
    if (!job?.id) {
      return;
    }
    if (!isCreating && job.id === selectedJobId) {
      return;
    }
    context.navigation.navigate(automationPlace(job));
  }

  function selectJobNow(job) {
    if (job.id !== selectedJobId) {
      forgetSecret();
    }
    isCreating = false;
    selectedJobId = job.id;
    formValues = createCronFormValues(
      job,
      context.viewState.systemTimezone,
      context.viewState.agents,
    );
    if (!formValues.agent_id) {
      updateCronFormField(
        formValues,
        'agent_id',
        context.viewState.agents[0]?.id ?? '',
        context.viewState.agents,
      );
    }
    formBaseline = cronFormFingerprint(formValues);
    formErrorMessage = '';
    context.loadProjectTeams();
  }

  // Opening the new job's form is a step that continues a kept draft; a
  // second Create resets the open form in place.
  function startCreate() {
    if (isCreating) {
      requestDraftDiscard(startCreateNow);
      return;
    }
    createParentPlace = [...context.navigation.place];
    context.navigation.navigate([NEW_JOB_PLACE]);
  }

  function startCreateNow() {
    forgetSecret();
    isCreating = true;
    const blank = createCronFormValues(null, context.viewState.systemTimezone);
    updateCronFormField(
      blank,
      'agent_id',
      context.viewState.agents[0]?.id ?? '',
      context.viewState.agents,
    );
    const draft = context.newJobDraft;
    formValues = draft ? $state.snapshot(draft) : blank;
    formBaseline = cronFormFingerprint(blank);
    formErrorMessage = '';
    context.loadProjectTeams();
  }

  // Cancel a create draft and go up to the job it was opened from; without
  // one, return to Overview.
  function cancelCreate() {
    if (submittingForm) {
      return;
    }
    requestDraftDiscard(() => {
      context.navigation.up(selectedJob ? createParentPlace : []);
    });
  }

  // Cancel and a reset discard a changed new job's form, so they ask first.
  // An existing job's edits are saved by the navigation's autosave gate.
  function requestDraftDiscard(action) {
    if (!isCreating || !isDirty) {
      action();
      return;
    }
    pendingDiscardAction = action;
    showDiscardConfirm = true;
  }

  function cancelDiscard() {
    pendingDiscardAction = null;
    showDiscardConfirm = false;
  }

  function confirmDiscard() {
    const action = pendingDiscardAction;
    pendingDiscardAction = null;
    showDiscardConfirm = false;
    context.newJobDraft = null;
    applyPendingJobs();
    action?.();
  }

  function applyPendingJobs() {
    if (pendingJobsResult) applyJobs(pendingJobsResult);
  }

  function applyJobs(result) {
    pendingJobsResult = null;
    applyCronListResponse(context.viewState, result);
    if (!isCreating && selectedJob && !submittingForm && !isDirty)
      reconcileForm(selectedJob, savedValues);
  }

  // An edit can also end by typing the original value again.
  $effect(() => {
    if (!isCreating && !isDirty && !submittingForm) untrack(applyPendingJobs);
  });

  function renameAgent(oldId, newId) {
    pendingSave?.renameAgent(oldId, newId);
    const renamed = (job) => renameCronJob(job, oldId, newId);
    context.viewState.jobs = context.viewState.jobs.map(renamed);
    if (pendingJobsResult?.jobs)
      pendingJobsResult = {
        ...pendingJobsResult,
        jobs: pendingJobsResult.jobs.map(renamed),
      };
    formBaseline = JSON.stringify(
      renameCronAgent(formValues, JSON.parse(formBaseline), oldId, newId),
    );
    if (context.newJobDraft?.agent_id === oldId)
      context.newJobDraft = { ...context.newJobDraft, agent_id: newId };
  }

  // A Run can consume a slot while this editor has other unsaved changes.
  // Keep the live count even when the rest of the list refresh is deferred.
  function refreshRepeat(jobs) {
    if (isCreating || !selectedJobId || submittingForm) return;
    const job = jobs?.find((item) => item.id === selectedJobId);
    if (!job || job.schedule_type !== savedValues.schedule_type) return;
    const repeat = String(job.remaining_runs ?? '');
    if (repeat === savedValues.repeat) return;
    if (!cronRepeatChanged(formValues, savedValues)) formValues.repeat = repeat;
    formBaseline = JSON.stringify({ ...savedValues, repeat });
  }

  // Compare the same normalized values as autosave. Only replace a control
  // when the server actually changed its value and the user did not edit it
  // during the request. Amount and unit, for instance, must move together.
  function reconcileForm(job, submitted) {
    const current = JSON.parse(cronFormFingerprint(formValues));
    const savedForm = createCronFormValues(
      job,
      context.viewState.systemTimezone,
    );
    const binding = applySavedCronSession(
      formValues,
      submitted,
      job,
      context.viewState.agents,
    );
    if (
      Object.keys(binding).some((key) => binding[key] !== submitted[key]) ||
      savedForm.schedule_type !== submitted.schedule_type
    )
      forgetSecret();
    formBaseline = cronFormFingerprint({ ...savedForm, ...binding });
    const saved = savedValues;
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    function adopt(keys, fields = keys) {
      if (
        keys.every((key) => same(current[key], submitted[key])) &&
        keys.some((key) => !same(saved[key], submitted[key]))
      )
        for (const field of fields) formValues[field] = savedForm[field];
    }
    for (const key of [
      'name',
      'prompt',
      'notification_policy',
      'permission_rules',
    ])
      adopt([key]);
    adopt(
      ['delivery'],
      [
        'delivery_kind',
        'delivery_channel_id',
        'delivery_platform',
        'delivery_platform_target',
        'delivery_thread_id',
      ],
    );
    adopt(['watch'], ['watch_kind', 'watch_target', 'watch_always']);
    adopt(['email'], ['email_channel_id', 'email_senders', 'email_subject']);
    adopt(
      [
        'schedule_type',
        'startup_mode',
        'cron_expression',
        'interval_seconds',
        'run_at',
        'event_id',
        'event_time',
      ],
      [
        'schedule_type',
        'startup_mode',
        'frequency',
        'cron_expression',
        'time',
        'minute',
        'weekdays',
        'month_day',
        'interval_unit',
        'interval_value',
        'run_at',
        'event_id',
        'event_title',
        'event_edge',
        'event_direction',
        'event_amount',
        'event_unit',
      ],
    );
    if (
      current.repeat !== saved.repeat &&
      !cronRepeatChanged(current, submitted)
    )
      formValues.repeat = saved.repeat;
    for (const key of ['model', 'thinking_effort']) {
      if (current.run_overrides[key] === submitted.run_overrides[key])
        formValues[`${key}_override`] = savedForm[`${key}_override`];
    }
    formValues.original_run_at = savedForm.original_run_at;
    formValues.system_timezone = savedForm.system_timezone;
    formValues.original_run_overrides = savedForm.original_run_overrides;
    formValues.original_permission_rules = savedForm.original_permission_rules;
  }

  function updateFormField(fieldName, value) {
    if (
      [
        'agent_id',
        'working_project_choice',
        'session_mode',
        'session_id',
      ].includes(fieldName) &&
      value !== formValues[fieldName]
    )
      forgetSecret();
    updateCronFormField(formValues, fieldName, value, context.viewState.agents);
    formErrorMessage = '';
  }

  // Every planner edit (frequency, time, days, interval, custom expression)
  // goes through the pure schedule update, which keeps the persisted schedule
  // fields in step.
  function updateSchedule(patch) {
    if (patch.frequency && patch.frequency !== formValues.frequency)
      forgetSecret();
    updateCronSchedule(formValues, patch);
    formErrorMessage = '';
  }

  function toggleWeekday(day) {
    const weekdays = formValues.weekdays.includes(day)
      ? formValues.weekdays.filter((entry) => entry !== day)
      : [...formValues.weekdays, day];
    updateSchedule({ weekdays });
  }

  function validateFormValues() {
    const sessionError = cronSessionError(formValues, savedValues);
    if (sessionError) {
      formErrorMessage = sessionError;
      return false;
    }
    const hasCoreValues =
      formValues.agent_id.trim().length > 0 &&
      (isTaskSchedule
        ? formValues.name.trim().length > 0
        : formValues.prompt.trim().length > 0);
    let hasScheduleValue = formValues.run_at.trim().length > 0;
    if (isCronSchedule) {
      hasScheduleValue = formValues.cron_expression.trim().length > 0;
    } else if (isIntervalSchedule) {
      hasScheduleValue = cronIntervalSeconds(formValues) > 0;
    } else if (isEventSchedule) {
      hasScheduleValue =
        formValues.event_id.trim().length > 0 &&
        eventTimeText(formValues) !== '';
    } else if (isWebhookSchedule || isTaskSchedule || isStartupSchedule) {
      // Requests start its Runs; it keeps no time.
      hasScheduleValue = true;
    } else if (isEmailSchedule) {
      if (!(formValues.email_channel_id ?? '').trim()) {
        formErrorMessage = t('cron.errors.emailChannel');
        return false;
      }
      hasScheduleValue = true;
    }
    const repeat = formValues.repeat.trim();
    const repeatValue = Number(repeat);
    const hasValidRepeat =
      (!isCreating && !cronRepeatChanged(formValues, savedValues)) ||
      (repeat.length === 0 && (isCreating || !isOnceSchedule)) ||
      (Number.isInteger(repeatValue) &&
        repeatValue > 0 &&
        (!isOnceSchedule || repeatValue === 1));

    if (!hasCoreValues || !hasScheduleValue || !hasValidRepeat) {
      formErrorMessage = t('cron.errors.missingRequired');
      return false;
    }
    // A chat delivery names its Channel and chat; the thread is optional.
    if (
      formValues.delivery_kind === CRON_DELIVERY_CHAT &&
      (!(formValues.delivery_channel_id ?? '').trim() ||
        !(formValues.delivery_platform_target ?? '').trim())
    ) {
      formErrorMessage = t('cron.errors.chatDelivery');
      return false;
    }
    if (!hasValidWatch()) {
      formErrorMessage = t('cron.errors.watch');
      return false;
    }

    return true;
  }

  // A check names its command, or a URL with its http(s) scheme; a schedule
  // that cannot watch drops the check when it saves.
  function hasValidWatch() {
    if (!canWatch(formValues.schedule_type)) {
      return true;
    }
    const target = (formValues.watch_target ?? '').trim();
    if (formValues.watch_kind === CRON_WATCH_COMMAND) {
      return target.length > 0;
    }
    if (formValues.watch_kind === CRON_WATCH_URL) {
      return /^https?:\/\/\S+$/i.test(target);
    }
    return true;
  }

  async function persistForm(event = null) {
    event?.preventDefault();

    const onlyPolicyChanged =
      !isCreating &&
      selectedJob &&
      cronFormFingerprint({
        ...formValues,
        notification_policy: savedValues.notification_policy,
      }) === formBaseline;
    if (submittingForm || (!onlyPolicyChanged && !validateFormValues())) {
      return false;
    }

    if (!isCreating && !isDirty) return true;
    const submitted = JSON.parse(cronFormFingerprint(formValues));
    pendingSave = trackCronRequest(submitted);
    const creating = isCreating;
    const submittedForm = formValues;
    const createRevision = context.navigation.revision;
    const stillEditing = () =>
      !context.destroyed &&
      formValues === submittedForm &&
      (creating
        ? isCreating && context.navigation.revision === createRevision
        : !isCreating && selectedJobId === submittedForm.id);
    submittingForm = true;
    formErrorMessage = '';

    try {
      let created = null;
      let targetJobId = selectedJobId;
      if (creating) {
        created = await createCronJob(buildCreateCronPayload(formValues));
        targetJobId = typeof created?.id === 'string' ? created.id : '';
        // Created, also when the view closed meanwhile: nothing to continue.
        context.newJobDraft = null;
        context.showToast(t('cron.messages.created'));
      } else {
        const updated = await updateCronJob(
          buildUpdateCronPayload(formValues, savedValues),
        );
        // A failed or superseded list refresh must not restore the old binding.
        if (!context.destroyed && updated?.id === targetJobId) {
          context.viewState.jobs = context.viewState.jobs.map((job) =>
            job.id === targetJobId ? pendingSave.resolveJob(updated) : job,
          );
        }
      }

      if (context.destroyed) {
        return;
      }

      // Only a list requested after this acknowledgement can supersede it.
      // A newer external refresh may finish before our own read returns.
      pendingJobsResult = null;
      await context.loadJobs({ silent: true });
      // A released save may finish after another Automation has opened.
      if (!stillEditing()) return true;
      applyPendingJobs();
      isCreating = false;
      if (targetJobId) selectedJobId = targetJobId;
      // Keep the acknowledged creation visible if the first list read lags behind it.
      if (created?.id && !context.jobs.some((job) => job.id === created.id)) {
        context.viewState.jobs = [
          ...context.viewState.jobs,
          pendingSave.resolveJob(created),
        ];
      }
      const savedJob = context.jobs.find((job) => job.id === targetJobId);
      if (creating && savedJob) {
        selectJobNow(savedJob);
      } else if (savedJob) {
        reconcileForm(savedJob, submitted);
      } else {
        formBaseline = JSON.stringify(submitted);
      }
      if (creating && targetJobId)
        context.navigation.replace([targetJobId, 'settings']);
      return true;
    } catch (error) {
      if (stillEditing())
        formErrorMessage = `${t('cron.errors.save')} ${context.errorMessageText(error, t('common.unknown'))}`;
      else if (!context.destroyed)
        context.showToast(t('cron.errors.save'), 'error', error);
      return false;
    } finally {
      pendingSave = null;
      if (!context.destroyed) {
        submittingForm = false;
      }
    }
  }

  // Show the shown webhook job's secret, or hide it again.
  async function toggleWebhookSecret() {
    if (webhookSecret) {
      webhookSecret = '';
      return;
    }
    const jobId = selectedJobId;
    const revision = secretRevision;
    if (!jobId || webhookSecretBusy) return;
    webhookSecretBusy = true;
    try {
      const result = await getCronWebhookSecret(jobId);
      if (
        !context.destroyed &&
        jobId === selectedJobId &&
        secretRevision === revision
      ) {
        webhookSecret = typeof result?.secret === 'string' ? result.secret : '';
      }
    } catch (error) {
      context.showToast(t('cron.errors.secret'), 'error', error);
    } finally {
      webhookSecretBusy = false;
    }
  }

  function requestRotateSecret() {
    if (selectedJobId && !webhookSecretBusy) showRotateConfirm = true;
  }

  function cancelRotateSecret() {
    showRotateConfirm = false;
  }

  // Replace the secret and show the new one, which the caller needs next.
  async function confirmRotateSecret() {
    showRotateConfirm = false;
    const jobId = selectedJobId;
    const revision = secretRevision;
    if (!jobId || webhookSecretBusy) return;
    webhookSecretBusy = true;
    try {
      const result = await rotateCronWebhookSecret(jobId);
      if (
        !context.destroyed &&
        jobId === selectedJobId &&
        secretRevision === revision
      ) {
        webhookSecret = typeof result?.secret === 'string' ? result.secret : '';
      }
      context.showToast(t('cron.webhook.rotated'));
    } catch (error) {
      context.showToast(t('cron.errors.rotate'), 'error', error);
    } finally {
      webhookSecretBusy = false;
    }
  }

  async function retryDelivery(job, delivery = null) {
    if (!job?.id || mutatingJobId) return false;
    mutatingJobId = job.id;
    try {
      if (delivery) {
        const result = await retryCronDelivery(job.id, { delivery });
        context.showToast(
          t('cron.delivery.rebound', {
            count: result.rebound_notifications ?? 0,
          }),
          'success',
        );
      } else await retryCronDelivery(job.id);
      await context.loadJobs({ silent: true });
      return true;
    } catch (error) {
      context.showToast(t('cron.delivery.retryError'), 'error', error);
      return false;
    } finally {
      mutatingJobId = '';
    }
  }

  async function acknowledgeAlert(job) {
    if (!job?.id || !job.unread_alert?.at || mutatingJobId) return;
    mutatingJobId = job.id;
    try {
      // A newer alert may already be waiting while the list refreshes.
      await markCronRead(job.id, { alert_at: job.unread_alert.at });
      await context.loadJobs({ silent: true });
    } catch (error) {
      context.showToast(t('cron.alert.acknowledgeError'), 'error', error);
    } finally {
      mutatingJobId = '';
    }
  }

  async function toggleJob(job) {
    if (!job?.id || isTerminalJob(job)) return;

    mutatingJobId = job.id;

    try {
      if (job.status === CRON_STATUS_ACTIVE) {
        await disableCronJob(job.id);
        context.showToast(t('cron.messages.disabled'));
      } else {
        await enableCronJob(job.id);
        context.showToast(t('cron.messages.enabled'));
      }

      await context.loadJobs({ silent: true });
    } catch (error) {
      context.showToast(t('cron.errors.toggle'), 'error', error);
    } finally {
      mutatingJobId = '';
    }
  }

  function convertToReminder(job) {
    if (!job?.can_convert_to_reminder || mutatingJobId) return;
    return autosaveContext.requestTransition(async () => {
      if (
        mutatingJobId ||
        !context.jobs.find((item) => item.id === job.id)
          ?.can_convert_to_reminder
      )
        return;
      mutatingJobId = job.id;
      convertingJobId = job.id;
      try {
        const { job: converted } = await convertCronToReminder(job.id);
        if (!context.destroyed && !isCreating && selectedJobId === job.id)
          selectJobNow(converted);
        await context.loadJobs({ silent: true, external: true });
        context.showToast(t('calendar.converted'));
      } catch (error) {
        context.showToast(t('calendar.errors.convert'), 'error', error);
      } finally {
        convertingJobId = '';
        mutatingJobId = '';
      }
    });
  }

  function deleteJob(job) {
    if (!job?.id) {
      return;
    }
    deleteConfirmJob = job;
  }

  function cancelDeleteJob() {
    deleteConfirmJob = null;
  }

  async function confirmDeleteJob() {
    const job = deleteConfirmJob;
    deleteConfirmJob = null;
    if (!job?.id) {
      return;
    }

    mutatingJobId = job.id;

    try {
      await deleteCronJob(job.id);
      context.showToast(t('cron.messages.deleted'));
      await context.loadJobs({ silent: true });
      // Removing the selected job returns to Overview.
      if (!isCreating && selectedJobId === job.id) {
        selectedJobId = '';
        context.navigation.replace([]);
      }
    } catch (error) {
      context.showToast(t('cron.errors.delete'), 'error', error);
    } finally {
      mutatingJobId = '';
    }
  }
  return {
    convertToReminder,
    get executionDisabled() {
      // Terminal history still accepts notification policy changes.
      return isCreating ? submittingForm : isTerminalJob(selectedJob);
    },
    get convertingSelected() {
      return convertingSelected;
    },
    renameAgent,
    refreshRepeat,
    applyJobs,
    applyPendingJobs,
    get selectedJobId() {
      return selectedJobId;
    },
    set selectedJobId(value) {
      if (value !== selectedJobId) forgetSecret();
      selectedJobId = value;
    },
    get isCreating() {
      return isCreating;
    },
    set isCreating(value) {
      isCreating = value;
    },
    get formValues() {
      return formValues;
    },
    set formValues(value) {
      formValues = value;
    },
    get savedValues() {
      return savedValues;
    },
    get formErrorMessage() {
      return formErrorMessage;
    },
    set formErrorMessage(value) {
      formErrorMessage = value;
    },
    get submittingForm() {
      return submittingForm;
    },
    set submittingForm(value) {
      submittingForm = value;
    },
    get mutatingJobId() {
      return mutatingJobId;
    },
    set mutatingJobId(value) {
      mutatingJobId = value;
    },
    get deleteConfirmJob() {
      return deleteConfirmJob;
    },
    set deleteConfirmJob(value) {
      deleteConfirmJob = value;
    },
    get showDiscardConfirm() {
      return showDiscardConfirm;
    },
    set showDiscardConfirm(value) {
      showDiscardConfirm = value;
    },
    set pendingJobsResult(value) {
      pendingJobsResult = value;
    },
    get selectedJob() {
      return selectedJob;
    },
    set selectedJob(value) {
      selectedJob = value;
    },
    get showDetailForm() {
      return showDetailForm;
    },
    set showDetailForm(value) {
      showDetailForm = value;
    },
    get isDirty() {
      return isDirty;
    },
    set isDirty(value) {
      isDirty = value;
    },
    get submitForm() {
      return submitForm;
    },
    get isCronSchedule() {
      return isCronSchedule;
    },
    set isCronSchedule(value) {
      isCronSchedule = value;
    },
    get isIntervalSchedule() {
      return isIntervalSchedule;
    },
    set isIntervalSchedule(value) {
      isIntervalSchedule = value;
    },
    get isOnceSchedule() {
      return isOnceSchedule;
    },
    get isEventSchedule() {
      return isEventSchedule;
    },
    get isWebhookSchedule() {
      return isWebhookSchedule;
    },
    get isTaskSchedule() {
      return isTaskSchedule;
    },
    get isStartupSchedule() {
      return isStartupSchedule;
    },
    get isEmailSchedule() {
      return isEmailSchedule;
    },
    get webhookSecret() {
      return webhookSecret;
    },
    get webhookSecretBusy() {
      return webhookSecretBusy;
    },
    get showRotateConfirm() {
      return showRotateConfirm;
    },
    get toggleWebhookSecret() {
      return toggleWebhookSecret;
    },
    get requestRotateSecret() {
      return requestRotateSecret;
    },
    get cancelRotateSecret() {
      return cancelRotateSecret;
    },
    get confirmRotateSecret() {
      return confirmRotateSecret;
    },
    set isOnceSchedule(value) {
      isOnceSchedule = value;
    },
    get scheduleDescription() {
      return scheduleDescription;
    },
    get showsGeneratedExpression() {
      return showsGeneratedExpression;
    },
    get isCustomSchedule() {
      return formValues.frequency === CRON_FREQUENCY_CUSTOM;
    },
    get detailTitle() {
      return detailTitle;
    },
    set detailTitle(value) {
      detailTitle = value;
    },
    get selectJob() {
      return selectJob;
    },
    get selectJobNow() {
      return selectJobNow;
    },
    get startCreate() {
      return startCreate;
    },
    get startCreateNow() {
      return startCreateNow;
    },
    get cancelCreate() {
      return cancelCreate;
    },
    get cancelDiscard() {
      return cancelDiscard;
    },
    get confirmDiscard() {
      return confirmDiscard;
    },
    get updateFormField() {
      return updateFormField;
    },
    get updateSchedule() {
      return updateSchedule;
    },
    get toggleWeekday() {
      return toggleWeekday;
    },
    get retryDelivery() {
      return retryDelivery;
    },
    get acknowledgeAlert() {
      return acknowledgeAlert;
    },
    get toggleJob() {
      return toggleJob;
    },
    get deleteJob() {
      return deleteJob;
    },
    get cancelDeleteJob() {
      return cancelDeleteJob;
    },
    get confirmDeleteJob() {
      return confirmDeleteJob;
    },
  };
}

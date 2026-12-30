<script>
  import '../styles/settings.css';
  import '$lib/i18n/installViews.js';
  import '../styles/cron.css';
  import CronJobSettings from './cron/CronJobSettings.svelte';
  import CronDashboard from './cron/CronDashboard.svelte';
  import TabList from './ui/TabList.svelte';
  import SecondaryPane from './ui/SecondaryPane.svelte';
  import CronRunHistory from './cron/CronRunHistory.svelte';
  import CronDeliveryRetryDialog from './cron/CronDeliveryRetryDialog.svelte';
  import {
    headerStatusVisible,
    compactTimestamp,
    scheduleSummary,
    scheduleRowDetails,
    statusLabel,
    statusChipVariant,
    isTerminalJob,
  } from './cron/presentation.js';

  import { t } from '$lib/i18n.js';
  import Button from './ui/Button.svelte';
  import Banner from './ui/Banner.svelte';
  import ContextMenu from './ui/ContextMenu.svelte';
  import { contextMenuAnchor, isContextMenuKey } from './ui/contextMenu.js';
  import EmptyState from './ui/EmptyState.svelte';
  import { tooltip } from '$lib/tooltip.js';
  import StatusChip from './ui/StatusChip.svelte';
  import Toggle from './ui/Toggle.svelte';
  import {
    CRON_STATUS_ACTIVE,
    CRON_STATUS_COMPLETED,
    applyAgentListResponse,
    buildCronAgentDropdownOptions,
    buildCronAgentOptions,
    createCronViewState,
    trackCronRequest,
    visibleCronJobs,
  } from '$lib/cronView.js';
  import ConfirmDialog from './ui/ConfirmDialog.svelte';
  import { onMount, untrack } from 'svelte';
  import { createStandaloneNavigation } from '$lib/navigation.svelte.js';
  import {
    listAgents,
    listChannels,
    listCronJobs,
    listProjects,
  } from '$lib/api.js';
  import { createAgentTargetCatalogLoader } from '$lib/agentTargetOptions.js';
  import { createCronEditor, NEW_JOB_PLACE } from './cron/editor.svelte.js';
  import { readAutomationPlace } from './cron/navigation.js';
  import { useViewMemory } from '$lib/viewMemory.svelte.js';

  const noop = () => {};

  let {
    // Overview, a job's Runs or Settings, or Create. Older categorized links still resolve.
    navigation = createStandaloneNavigation(),
    // The changed new job's form values, kept while the view is closed; null
    // without one.
    newJobDraft = $bindable(null),
    onToast = noop,
    serverUnavailable = false,
    cronRefreshToken = 0,
    modelsRefreshToken = 0,
    scheduleActivity = {},
    activityError = '',
    onOpenSession = noop,
    onRefreshActivity = noop,
    subscribeAgentRenames = null,
    agentsRefreshToken = 0,
    projectsRefreshToken = 0,
  } = $props();
  const editor = createCronEditor({
    get navigation() {
      return navigation;
    },
    get newJobDraft() {
      return newJobDraft;
    },
    set newJobDraft(value) {
      newJobDraft = value;
    },
    get jobs() {
      return jobs;
    },
    get viewState() {
      return viewState;
    },
    get loadProjectTeams() {
      return loadProjectTeams;
    },
    get destroyed() {
      return destroyed;
    },
    get loadJobs() {
      return loadJobs;
    },
    get onToast() {
      return onToast;
    },
    get showToast() {
      return showToast;
    },
    get errorMessageText() {
      return errorMessageText;
    },
  });

  // A revisit starts from the Automations, Agents and Channels this view
  // showed last and refreshes them silently (lib/viewMemory.svelte.js).
  const memory = useViewMemory('automations');
  const remembered = memory.read();
  let viewState = $state({
    ...createCronViewState(),
    ...(remembered
      ? {
          agents: remembered.agents,
          jobs: remembered.jobs,
          jobsIncomplete: remembered.jobsIncomplete,
          systemTimezone: remembered.systemTimezone,
        }
      : {}),
  });
  const detailTabs = [
    { id: 'runs', label: t('cron.runs.title') },
    { id: 'settings', label: t('cron.settings.title') },
  ];
  let detailTab = $derived(
    navigation.place.at(-1) === 'settings' && navigation.place.length > 1
      ? 'settings'
      : 'runs',
  );
  let showRunHistory = $derived(
    !editor.isCreating && editor.selectedJob && detailTab === 'runs',
  );
  let deliveryRepairJob = $state(null);

  // Project teams power the project-agent options in the cron dropdown. They are
  // loaded lazily the first time the detail pane renders a form (one
  // `project.list` with the cached Teams) and kept for the lifetime of the
  // view, so they are never read again on every render.
  let projectTeams = $state([]);
  let projectCatalog = $state([]);
  let projectTeamsLoaded = false;
  const targetCatalog = createAgentTargetCatalogLoader({
    listProjects,
  });

  // The Channels a job can deliver to, from `channel.list`. Loaded with the
  // view; without them the chat delivery offers no Channel.
  let channels = $state(remembered?.channels ?? []);

  let destroyed = false;
  // Set once the first job and agent lists arrived, so the place can be
  // checked against them (a new job's form needs the agents).
  let jobsLoaded = $state(Boolean(remembered));
  let agentsLoaded = $state(Boolean(remembered));
  let placeReady = $derived(jobsLoaded && agentsLoaded);

  $effect(() => {
    if (!placeReady) return;
    memory.write({
      agents: viewState.agents,
      jobs: viewState.jobs,
      jobsIncomplete: viewState.jobsIncomplete,
      systemTimezone: viewState.systemTimezone,
      channels,
    });
  });
  let jobsRequest = null;
  let agentsRequestId = 0;
  let lastCronRefreshToken = 0;
  let lastAgentsRefreshToken = 0;
  let lastProjectsRefreshToken = 0;

  let hasAgents = $derived(
    viewState.agents.length > 0 ||
      projectTeams.some((project) => project.team.length > 0),
  );
  let isLoading = $derived(viewState.loadingAgents || viewState.loadingJobs);
  let jobs = $derived(
    visibleCronJobs(viewState.jobs, viewState.systemTimezone),
  );
  // A partial catalog cannot prove that a linked Automation was deleted.
  let unresolvedPlace = $derived.by(() => {
    if (!viewState.jobsIncomplete) return false;
    const target = readAutomationPlace(navigation.place);
    return Boolean(
      target &&
      target !== NEW_JOB_PLACE &&
      !jobs.some((job) => job.id === target),
    );
  });
  let currentJobs = $derived(jobs.filter((job) => !isTerminalJob(job)));
  let finishedJobs = $derived(jobs.filter(isTerminalJob));
  const finishedPreference = 'vbot.automations.finishedExpanded';
  let finishedExpanded = $state(true);

  function toggleFinished() {
    finishedExpanded = !finishedExpanded;
    try {
      localStorage.setItem(finishedPreference, String(finishedExpanded));
    } catch {
      // The group remains usable when browser storage is unavailable.
    }
  }

  const createTitle = t('cron.detail.createTitle');

  // Identity agents (bare ids, unchanged) plus project agents addressed as
  // `agent@project`. A project option's value IS the address, so saving sends it
  // straight through as the `agent_id` param. Group headers are inserted only
  // when project agents exist, so the identity-only dropdown is unchanged.
  let agentOptions = $derived(
    buildCronAgentDropdownOptions(viewState.agents, projectTeams, {
      identityGroupLabel: t('cron.form.agentGroup.identity'),
      projectGroupLabel: t('cron.form.agentGroup.project'),
    }),
  );
  // Map every selectable option value (bare id or address) to its label so the
  // job list can render a readable target. Built from the header-free options so
  // the group separators never enter the map; an identity agent maps to its name
  // as before, a project agent to its `agent@project` address.
  let agentLabelByValue = $derived(
    new Map(
      buildCronAgentOptions(viewState.agents, projectTeams).map((option) => [
        option.value,
        option.label,
      ]),
    ),
  );
  onMount(() => {
    try {
      finishedExpanded = localStorage.getItem(finishedPreference) !== 'false';
    } catch {
      // Keep the default open group.
    }
    loadInitialData();
    const unsubscribe = subscribeAgentRenames?.((oldId, newId) => {
      jobsRequest?.renameAgent(oldId, newId);
      editor.renameAgent(oldId, newId);
    });

    return () => {
      unsubscribe?.();
      destroyed = true;
      targetCatalog.dispose();
    };
  });

  // The empty place is Overview. Old category-prefixed links still name a job.
  $effect(() => {
    const place = navigation.place;
    if (!placeReady) return;
    const unresolved = unresolvedPlace;
    untrack(() => {
      const target = readAutomationPlace(place);
      if (target === NEW_JOB_PLACE && hasAgents) {
        if (!editor.isCreating) editor.startCreateNow();
        if (place.length !== 1) navigation.replace([NEW_JOB_PLACE]);
        return;
      }
      if (editor.isCreating) editor.applyPendingJobs();
      const job = jobs.find((item) => item.id === target);
      if (job) {
        if (
          editor.isCreating ||
          editor.selectedJobId !== target ||
          (detailTab === 'settings' && !editor.isDirty)
        )
          editor.selectJobNow(job);
        const canonical =
          detailTab === 'settings' ? [job.id, 'settings'] : [job.id];
        if (place.join('/') !== canonical.join('/'))
          navigation.replace(canonical);
      } else {
        editor.isCreating = false;
        editor.selectedJobId = '';
        if (place.length && !unresolved) navigation.replace([]);
      }
    });
  });

  $effect(() => {
    const listed = jobs;
    const selected = editor.selectedJobId;
    if (
      !placeReady ||
      unresolvedPlace ||
      editor.isCreating ||
      !selected ||
      editor.submittingForm
    )
      return;
    if (!listed.some((job) => job.id === selected)) navigation.replace([]);
  });

  $effect(() => {
    const token = cronRefreshToken;
    if (token === lastCronRefreshToken) {
      return;
    }
    lastCronRefreshToken = token;
    loadJobs({ silent: true, external: true });
  });

  $effect(() => {
    const token = agentsRefreshToken;
    if (token === lastAgentsRefreshToken) {
      return;
    }
    lastAgentsRefreshToken = token;
    loadAgents();
  });

  $effect(() => {
    const token = projectsRefreshToken;
    if (token === lastProjectsRefreshToken) {
      return;
    }
    lastProjectsRefreshToken = token;
    projectTeamsLoaded = false;
    loadProjectTeams();
  });

  async function loadInitialData() {
    await Promise.all([loadAgents(), loadJobs(), loadChannels()]);
  }

  // A failure leaves the chat delivery without Channels to offer; the rest of
  // the view does not depend on them.
  async function loadChannels() {
    try {
      const result = await listChannels();
      if (destroyed) return;
      channels = Array.isArray(result?.channels) ? result.channels : [];
    } catch {
      // Nothing to offer; a saved chat delivery still shows its Channel id.
    }
  }

  async function loadAgents() {
    const requestId = agentsRequestId + 1;
    agentsRequestId = requestId;
    viewState.loadingAgents = true;
    viewState.agentsError = '';

    try {
      const result = await listAgents();
      if (destroyed || requestId !== agentsRequestId) {
        return;
      }

      applyAgentListResponse(viewState, result);
      if (viewState.agents.length === 0) await loadProjectTeams();
    } catch (error) {
      if (destroyed || requestId !== agentsRequestId) {
        return;
      }

      viewState.agentsError = `${t('cron.errors.loadAgents')} ${errorMessageText(error, t('common.unknown'))}`;
    } finally {
      if (!destroyed && requestId === agentsRequestId) {
        viewState.loadingAgents = false;
        agentsLoaded = true;
      }
    }
  }

  async function loadJobs(options = {}) {
    const request = trackCronRequest();
    jobsRequest = request;

    if (options.silent !== true) {
      viewState.loadingJobs = true;
    }
    viewState.jobsError = '';

    try {
      const result = await listCronJobs();
      if (destroyed || request !== jobsRequest) {
        return;
      }
      if (request.renamed) return loadJobs(options);
      editor.refreshRepeat(result?.jobs);
      if (options.external === true && editor.isDirty) {
        editor.pendingJobsResult = result;
        return;
      }
      editor.applyJobs(result);
      jobsLoaded = true;
    } catch (error) {
      if (destroyed || request !== jobsRequest) {
        return;
      }

      viewState.jobsError = `${t('cron.errors.loadJobs')} ${errorMessageText(error, t('common.unknown'))}`;
    } finally {
      if (!destroyed && request === jobsRequest) {
        jobsRequest = null;
        viewState.loadingJobs = false;
      }
    }
  }

  // Lazily load project teams the first time the cron detail form renders (and
  // keep the result), so the dropdown can offer project agents as
  // `agent@project` without a read per render. A failure is non-fatal: the
  // dropdown still shows identity agents, and the load can be retried on the
  // next render.
  async function loadProjectTeams() {
    if (projectTeamsLoaded) return;
    const catalog = await targetCatalog.load();
    if (!catalog) return;
    projectTeams = catalog.projectTeams;
    projectCatalog = catalog.projects;
    projectTeamsLoaded = !catalog.projectError;
  }

  // `target` is the readable cron target: a bare agent name for an identity job,
  // the `agent@project` address for a project job (normalizeCronJob put the full
  // address on `job.agent_id`). When the agent is in the loaded options we show
  // its friendly label; otherwise the address itself is already readable.
  function agentLabel(target) {
    return agentLabelByValue.get(target) || target || t('common.unknown');
  }

  // Route a message to the app-level toast stack. Error toasts are sticky by
  // default at the app level; when an error object is passed its message is
  // appended so transport failures stay diagnosable.
  function showToast(title, variant = 'success', error = null) {
    const message =
      variant === 'error' && error
        ? errorMessageText(error, t('common.unknown'))
        : '';
    onToast({ title, message, variant });
  }

  function errorMessageText(error, fallback) {
    if (typeof error?.message === 'string' && error.message.trim()) {
      return error.message.trim();
    }

    if (typeof error === 'string' && error.trim()) {
      return error.trim();
    }

    return fallback;
  }

  // The open row context menu (./ui/ContextMenu.svelte), or null.
  let menu = $state(null);

  // Enable or Disable (not for a completed or missed job) | Delete...
  function jobMenu(job) {
    const busy =
      editor.mutatingJobId === job.id ||
      (job.id === editor.selectedJobId && editor.submittingForm);
    const items = [];
    if (!isTerminalJob(job))
      items.push({
        id: 'toggle',
        label:
          job.status === CRON_STATUS_ACTIVE
            ? t('cron.menu.disable')
            : t('cron.menu.enable'),
        group: 'job',
        disabled: busy,
        onSelect: () => editor.toggleJob(job),
      });
    if (job.can_convert_to_reminder)
      items.push({
        id: 'reminder',
        label: job.reminder_fixed_timezone
          ? t('calendar.convertFixedZone', {
              zone: job.reminder_fixed_timezone,
            })
          : t('calendar.convert'),
        group: 'job',
        disabled: busy || Boolean(editor.mutatingJobId),
        onSelect: () => editor.convertToReminder(job),
      });
    items.push({
      id: 'delete',
      label: t('cron.menu.delete'),
      danger: true,
      group: 'delete',
      disabled: busy,
      onSelect: () => editor.deleteJob(job),
    });
    return {
      label: t('cron.menu.label', { name: job.name }),
      items,
      wrapLabels: true,
    };
  }

  function openMenu(job, event) {
    event.preventDefault();
    menu = { ...contextMenuAnchor(event), ...jobMenu(job) };
  }
</script>

{#snippet jobRows(items)}
  {#each items as job (job.id)}
    <li>
      <button
        type="button"
        class="cron-item secondary-list__item"
        class:active={!editor.isCreating && job.id === editor.selectedJobId}
        aria-current={!editor.isCreating && job.id === editor.selectedJobId
          ? 'page'
          : undefined}
        data-testid={`cron-item-${job.id}`}
        use:tooltip={() =>
          scheduleRowDetails(job, {
            agentLabel,
            timezone: viewState.systemTimezone,
          })}
        onclick={() => editor.selectJob(job)}
        oncontextmenu={(event) => openMenu(job, event)}
        onkeydown={(event) => {
          if (isContextMenuKey(event)) openMenu(job, event);
        }}
      >
        <span class="cron-item-name">{job.name}</span>
        {#if job.status !== CRON_STATUS_ACTIVE && job.status !== CRON_STATUS_COMPLETED}<span
            class="cron-row-state">{statusLabel(job.status)}</span
          >{/if}
        {#if job.unread_alert || (scheduleActivity[job.id]?.visible_unread_count ?? scheduleActivity[job.id]?.unread_count) > 0}
          <span
            class="cron-item-alert"
            role="img"
            aria-label={job.unread_alert
              ? t('cron.alert.unread')
              : t('notifications.unread')}
            data-testid={`cron-item-alert-${job.id}`}
          ></span>
        {/if}
      </button>
    </li>
  {/each}
{/snippet}

<section class="cron-view view active" aria-labelledby="cron-list-title">
  <div class="cron-layout">
    <SecondaryPane
      paneKey="automations"
      class="cron-list-pane"
      aria-labelledby="cron-list-title"
    >
      <div class="pane-header secondary-pane__header">
        <span id="cron-list-title" class="secondary-pane__title">
          {t('cron.title')}
        </span>
        <div class="pane-header-actions">
          <Button
            variant="tertiary"
            icon
            ariaLabel={createTitle}
            tooltip={createTitle}
            disabled={!hasAgents}
            onClick={editor.startCreate}
          >
            <svg viewBox="0 0 14 14" width="14" height="14" aria-hidden="true">
              <path d="M7 1.5v11M1.5 7h11" />
            </svg>
          </Button>
        </div>
      </div>

      <div class="cron-dashboard-link secondary-list">
        <button
          type="button"
          class="cron-item secondary-list__item"
          class:active={!editor.isCreating && !editor.selectedJobId}
          aria-current={!editor.isCreating && !editor.selectedJobId
            ? 'page'
            : undefined}
          onclick={() => navigation.navigate([])}
          >{t('cron.dashboard.title')}</button
        >
      </div>
      <div class="cron-list-scroll secondary-pane__scroll secondary-list">
        {#if activityError && !serverUnavailable}
          <Banner variant="error">{activityError}</Banner>
          <Button variant="tertiary" onClick={onRefreshActivity}
            >{t('common.retry')}</Button
          >
        {/if}
        {#if viewState.agentsError && !serverUnavailable}
          <div class="cron-load-error">
            <Banner variant="error" role="alert">
              {viewState.agentsError}
            </Banner>
            <Button variant="secondary" onClick={loadAgents}>
              {t('common.retry')}
            </Button>
          </div>
        {:else if !serverUnavailable && !hasAgents && !viewState.loadingAgents}
          <p class="cron-list-state cron-list-state--warn" role="status">
            {t('cron.noAgents')}
          </p>
        {/if}

        {#if viewState.jobsIncomplete && !viewState.jobsError && !serverUnavailable}
          <Banner variant="warn" role="status">
            <span>{t('cron.list.incomplete')}</span>
            <Button
              variant="tertiary"
              onClick={() => loadJobs({ external: true })}
            >
              {t('common.retry')}
            </Button>
          </Banner>
        {/if}
        {#if isLoading && !placeReady && !serverUnavailable}
          <p class="cron-list-state loading-delayed" role="status">
            {t('cron.loading')}
          </p>
        {:else if viewState.jobsError && !serverUnavailable}
          <div class="cron-load-error">
            <Banner variant="error" role="alert">
              {viewState.jobsError}
            </Banner>
            <Button variant="secondary" onClick={() => loadJobs()}>
              {t('common.retry')}
            </Button>
          </div>
        {:else if jobs.length === 0 && !viewState.jobsIncomplete}
          <EmptyState density="compact" description={t('cron.emptyTitle')} />
        {:else}
          {#if currentJobs.length}
            <ul class="cron-list" aria-label={t('cron.list.ariaLabel')}>
              {@render jobRows(currentJobs)}
            </ul>
          {/if}
          {#if finishedJobs.length}
            <div class="cron-finished-group">
              <button
                type="button"
                id="cron-finished-toggle"
                class="cron-finished-toggle secondary-list__item"
                aria-expanded={finishedExpanded}
                aria-controls="cron-finished-list"
                onclick={toggleFinished}
              >
                <svg
                  viewBox="0 0 16 16"
                  width="12"
                  height="12"
                  aria-hidden="true"
                >
                  <path
                    d="m6 4 4 4-4 4"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="1.5"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                  />
                </svg>
                {t('cron.list.finished', { count: finishedJobs.length })}
              </button>
              <div id="cron-finished-list" hidden={!finishedExpanded}>
                {#if finishedExpanded}
                  <ul class="cron-list" aria-labelledby="cron-finished-toggle">
                    {@render jobRows(finishedJobs)}
                  </ul>
                {/if}
              </div>
            </div>
          {/if}
        {/if}
      </div>
    </SecondaryPane>

    {#if !editor.showDetailForm && !serverUnavailable && jobsLoaded && !viewState.jobsError && (!viewState.jobsIncomplete || jobs.length)}
      <div class="cron-detail-pane">
        <CronDashboard
          {jobs}
          jobsIncomplete={viewState.jobsIncomplete}
          timezone={viewState.systemTimezone}
          {scheduleActivity}
          onSelect={editor.selectJob}
          onSettings={(job) => navigation.navigate([job.id, 'settings'])}
          {onOpenSession}
        />
      </div>
    {:else if !editor.showDetailForm}
      <div class="cron-detail-pane">
        <div class="page-scroll" aria-busy={isLoading && !serverUnavailable}>
          <h2 class="view-header__title">{t('cron.dashboard.title')}</h2>
        </div>
      </div>
    {:else}
      {#key editor.isCreating ? 'cron-create' : editor.selectedJobId}
        <div class="cron-detail-pane">
          <div class="cron-detail-scroll page-scroll">
            <div class="detail-top">
              <div>
                <h2 class="detail-heading view-header__title">
                  {editor.detailTitle}
                </h2>
                {#if showRunHistory}
                  <div class="detail-sub">
                    {agentLabel(editor.selectedJob.agent_id)} · {scheduleSummary(
                      editor.selectedJob,
                    )}
                  </div>
                  {#if editor.selectedJob.status === CRON_STATUS_ACTIVE && editor.selectedJob.next_fire_at}
                    <div class="detail-sub">
                      {t('cron.detail.nextFire')} · {compactTimestamp(
                        editor.selectedJob.next_fire_at,
                        viewState.systemTimezone,
                      )}
                    </div>
                  {/if}
                {:else if editor.isCreating}
                  <div class="detail-sub">
                    {t('cron.detail.createSubtitle')}
                  </div>
                {/if}
                {#if !editor.isCreating && editor.selectedJob?.can_convert_to_reminder && editor.selectedJob.reminder_fixed_timezone}
                  <div class="detail-sub">
                    {t('calendar.conversionZoneNotice', {
                      zone: editor.selectedJob.reminder_fixed_timezone,
                    })}
                  </div>
                {/if}
              </div>

              <div class="detail-btns">
                {#if !editor.isCreating && editor.selectedJob}
                  <!-- The Enabled switch already says active or paused; the
                       chip only names states the switch cannot. -->
                  {#if editor.selectedJob.can_convert_to_reminder}
                    <Button
                      variant="secondary"
                      disabled={editor.submittingForm ||
                        Boolean(editor.mutatingJobId)}
                      onClick={() =>
                        editor.convertToReminder(editor.selectedJob)}
                    >
                      {t('calendar.convert')}
                    </Button>
                  {/if}
                  {#if headerStatusVisible(editor.selectedJob)}
                    <StatusChip variant={statusChipVariant(editor.selectedJob)}>
                      {statusLabel(editor.selectedJob.status)}
                    </StatusChip>
                  {/if}
                  {#if !isTerminalJob(editor.selectedJob)}
                    <label class="cron-enabled-control">
                      <span>{t('cron.actions.enabled')}</span>
                      <Toggle
                        checked={editor.selectedJob.status ===
                          CRON_STATUS_ACTIVE}
                        ariaLabel={editor.selectedJob.status ===
                        CRON_STATUS_ACTIVE
                          ? t('cron.actions.disableJob', {
                              id: editor.selectedJob.id,
                            })
                          : t('cron.actions.enableJob', {
                              id: editor.selectedJob.id,
                            })}
                        disabled={editor.submittingForm ||
                          editor.mutatingJobId === editor.selectedJob.id}
                        data-testid={`cron-toggle-${editor.selectedJob.id}`}
                        onChange={() => editor.toggleJob(editor.selectedJob)}
                      />
                    </label>
                  {/if}
                {/if}
              </div>
            </div>

            {#if !editor.isCreating && editor.selectedJob}
              <TabList
                idPrefix="cron-detail"
                items={detailTabs}
                value={detailTab}
                ariaLabel={editor.detailTitle}
                onChange={(tab) =>
                  navigation.navigate(
                    tab === 'settings'
                      ? [editor.selectedJobId, tab]
                      : [editor.selectedJobId],
                  )}
              />
              <div
                role="tabpanel"
                id="cron-detail-panel-runs"
                aria-labelledby="cron-detail-tab-runs"
                hidden={!showRunHistory}
              >
                {#if showRunHistory}
                  <CronRunHistory
                    jobId={editor.selectedJobId}
                    activity={scheduleActivity[editor.selectedJobId]}
                    {onOpenSession}
                    onRead={onRefreshActivity}
                    {onToast}
                  />
                {/if}
              </div>
            {/if}
            <div
              role={editor.isCreating ? undefined : 'tabpanel'}
              inert={editor.convertingSelected}
              aria-busy={editor.convertingSelected}
              hidden={showRunHistory}
              id="cron-detail-panel-settings"
              aria-labelledby={editor.isCreating
                ? undefined
                : 'cron-detail-tab-settings'}
            >
              {#if !showRunHistory}
                <CronJobSettings
                  {editor}
                  {modelsRefreshToken}
                  systemTimezone={viewState.systemTimezone}
                  {channels}
                  agents={viewState.agents}
                  projects={projectCatalog}
                  {agentOptions}
                  {agentLabel}
                  onRepairDelivery={(job) => (deliveryRepairJob = job)}
                />
              {/if}
            </div>
          </div>
        </div>
      {/key}
    {/if}
  </div>

  {#if deliveryRepairJob}
    <CronDeliveryRetryDialog
      job={deliveryRepairJob}
      onRetry={(delivery) => editor.retryDelivery(deliveryRepairJob, delivery)}
      onClose={() => (deliveryRepairJob = null)}
    />
  {/if}

  {#if editor.deleteConfirmJob}
    <ConfirmDialog
      title={t('cron.deleteConfirmTitle', {
        name: editor.deleteConfirmJob.name,
      })}
      body={t('cron.deleteConfirm')}
      confirmLabel={t('common.delete')}
      onConfirm={editor.confirmDeleteJob}
      onCancel={editor.cancelDeleteJob}
    />
  {/if}

  {#if editor.showRotateConfirm}
    <ConfirmDialog
      title={t('cron.webhook.rotateConfirmTitle')}
      body={t('cron.webhook.rotateConfirm')}
      confirmLabel={t('cron.webhook.rotateConfirmLabel')}
      onConfirm={editor.confirmRotateSecret}
      onCancel={editor.cancelRotateSecret}
    />
  {/if}

  {#if editor.showDiscardConfirm}
    <ConfirmDialog
      title={t('cron.discardConfirmTitle')}
      body={t('cron.discardConfirm')}
      confirmLabel={t('common.discard')}
      onConfirm={editor.confirmDiscard}
      onCancel={editor.cancelDiscard}
    />
  {/if}

  <ContextMenu {menu} onClose={() => (menu = null)} />
</section>

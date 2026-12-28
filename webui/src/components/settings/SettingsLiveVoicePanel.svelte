<script>
  import { onDestroy, onMount, untrack } from 'svelte';

  import AgentModelSettings from '../agents/AgentModelSettings.svelte';
  import DesktopLiveVoiceShortcut from './DesktopLiveVoiceShortcut.svelte';
  import Dropdown from '../Dropdown.svelte';
  import { formatSkillTime } from '../skills/skillRecords.js';
  import ToolAccessEditor from '../tools/ToolAccessEditor.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import SegmentedControl from '../ui/SegmentedControl.svelte';
  import SettingsSpecializedModelsPanel from './SettingsSpecializedModelsPanel.svelte';
  import { createBuiltinAgentEditor } from './builtinAgentEditor.svelte.js';
  import { isChatAgent } from '$lib/agentPlacement.js';
  import {
    getSettings,
    listSessions,
    listTools,
    updateSettings,
  } from '$lib/api.js';
  import {
    createAutosaveParticipant,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import { t } from '$lib/i18n.js';
  import { createModelCatalog } from '$lib/modelCatalog.svelte.js';
  import { modelSelectionParts } from '$lib/modelSelection.js';
  import { createSettingsEditorDraft } from '$lib/settingsEditorDraft.svelte.js';
  import {
    LIVE_BACKEND_AGENT_ID,
    LIVE_VOICE_AGENT_ID,
  } from '$lib/liveAgents.js';
  import {
    groupToolCatalog,
    toolAccessPreferenceEnabled,
    toolCatalogForEditor,
  } from '$lib/toolAccess.js';

  const noop = () => {};
  const CALL_LIMIT = 10;

  let {
    settings = null,
    agents = [],
    active = true,
    onCommit = noop,
    onError = noop,
    onOpenSession = noop,
    onToast = noop,
    shortcutAvailable = false,
    modelsRefreshToken = 0,
    agentsRefreshToken = 0,
    sessionsRefreshToken = 0,
  } = $props();

  function assistantSettings(raw) {
    return {
      agent_id: raw?.live_assistant?.agent_id ?? '',
      session_mode: raw?.live_assistant?.session_mode ?? 'fixed',
    };
  }

  let assistant = $state.raw(untrack(() => assistantSettings(settings)));
  let assistantSaving = $state(false);
  let chatAgents = $derived(
    agents.filter(
      (agent) => !agent.builtin && !agent.extension_owner && isChatAgent(agent),
    ),
  );
  let available = $derived(
    chatAgents.some(({ id }) => id === assistant.agent_id),
  );
  let agentOptions = $derived([
    { value: '', label: t('settings.liveVoice.noAssistant') },
    ...chatAgents.map(({ id, name }) => ({
      value: id,
      label: name || id,
      secondaryLabel: name && name !== id ? id : '',
    })),
    ...(assistant.agent_id && !available
      ? [
          {
            value: assistant.agent_id,
            label: t('settings.liveVoice.agentMissing', {
              id: assistant.agent_id,
            }),
            disabled: true,
          },
        ]
      : []),
  ]);
  const sessionModes = [
    { value: 'fixed', label: t('settings.liveVoice.fixed') },
    { value: 'active', label: t('settings.liveVoice.active') },
    { value: 'new', label: t('settings.liveVoice.new') },
  ];

  // The assistant applies to every voice target, including fallbacks.
  // Publish its changes independently of the Task Model's autosave.
  const assistantDraft = createSettingsEditorDraft({
    reload: getSettings,
    submit: updateSettings,
    getSettings: () => settings,
    onError: (message) => onError(message),
    fromSettings: assistantSettings,
    read: () => assistant,
    write: (next) => (assistant = next),
    toPayload: (values, origin) => ({
      live_assistant: Object.fromEntries(
        Object.entries(values).filter(
          ([key, value]) => value !== origin?.[key],
        ),
      ),
    }),
  });
  const assistantSave = createAutosaveParticipant({
    getSnapshot: () => assistant,
    hasChanges: () => {
      const saved = assistantSettings(settings);
      return (
        saved.agent_id !== assistant.agent_id ||
        saved.session_mode !== assistant.session_mode
      );
    },
    save: () =>
      assistantDraft.save({
        onCommit: (next) => onCommit(next, 'live_assistant'),
        onError,
        setSaving: (value) => (assistantSaving = value),
      }),
  });
  onDestroy(useAutosaveContext().register(assistantSave));

  function changeAssistant(change) {
    assistant = { ...assistant, ...change };
    void assistantSave.runSave();
  }

  const voiceAgent = createBuiltinAgentEditor({
    agentId: LIVE_VOICE_AGENT_ID,
    builtin: 'live_voice',
    onError: (message) => onError(message),
  });
  const backendAgent = createBuiltinAgentEditor({
    agentId: LIVE_BACKEND_AGENT_ID,
    builtin: 'live_backend',
    onError: (message) => onError(message),
  });

  const catalog = createModelCatalog(
    () => modelsRefreshToken,
    (message) => onError(message),
  );
  // Null until the Tool catalog arrives.
  let tools = $state(null);
  let toolsError = $state('');
  // Null until the first list arrives.
  let calls = $state(null);
  let callsError = $state('');
  let toolsVersion = 0;
  let callsVersion = 0;
  let disposed = false;

  onMount(() => {
    void loadAgents();
    void loadCalls();
    return () => {
      disposed = true;
    };
  });

  watchToken(
    () => agentsRefreshToken,
    () => void loadAgents(),
  );
  watchToken(
    () => sessionsRefreshToken,
    () => void loadCalls(),
  );

  // Runs `reload` when the token changes after mount.
  function watchToken(read, reload) {
    let last = null;
    $effect(() => {
      const token = read();
      if (last === null) {
        last = token;
        return;
      }
      if (token !== last) {
        last = token;
        untrack(reload);
      }
    });
  }

  // The Live Agents with the Tool catalog their editors list.
  async function loadAgents() {
    const current = ++toolsVersion;
    void voiceAgent.load();
    void backendAgent.load();
    try {
      const result = await listTools();
      if (disposed || current !== toolsVersion) return;
      tools = Array.isArray(result?.tools) ? result.tools : [];
      toolsError = '';
    } catch (error) {
      if (!disposed && current === toolsVersion)
        toolsError = error?.message || String(error);
    }
  }

  async function loadCalls() {
    const current = ++callsVersion;
    try {
      const result = await listSessions(LIVE_VOICE_AGENT_ID, {
        limit: CALL_LIMIT,
      });
      if (disposed || current !== callsVersion) return;
      calls = Array.isArray(result?.sessions)
        ? result.sessions.filter(
            (session) => typeof session?.id === 'string' && session.id,
          )
        : [];
      callsError = '';
    } catch (error) {
      if (!disposed && current === callsVersion)
        callsError = error?.message || String(error);
    }
  }

  function callTitle(session) {
    return (
      session.title || session.auto_title || formatSkillTime(session.created_at)
    );
  }

  // The closed Recent calls row names how many calls it lists.
  function callsSummary() {
    if (callsError) return '';
    if (calls === null) return t('settings.liveVoice.callsLoading');
    if (calls.length === 0) return t('settings.liveVoice.callsEmpty');
    return String(calls.length);
  }

  // The closed Tools row counts the allowed Tools as the editor does.
  function toolsSummary(editor) {
    if (!editor.agent || !tools) return '';
    const items = groupToolCatalog(
      toolCatalogForEditor(tools, { liveCall: true }),
    ).flatMap((group) => group.members);
    return t('toolAccess.selectionCount', {
      enabled: items.filter((tool) =>
        toolAccessPreferenceEnabled(editor.form.tool_access, tool),
      ).length,
      total: items.length,
    });
  }

  // The closed Agent for requests row names the Model it answers with.
  function backendSummary() {
    if (!backendAgent.agent) return '';
    const { model, connection } = modelSelectionParts(
      backendAgent.form.model || backendAgent.inheritDisplayValue('model'),
      catalog.connections,
    );
    return connection ? `${model} · ${connection}` : model;
  }

  // Each target can use different Tools. Only hide an editor when no
  // configured route uses it, including fallbacks and schema defaults.
  function builtinControls(editor) {
    if (assistant.agent_id) return { voice: false, backend: false };
    const task = 'live_voice';
    const keys = [
      task,
      ...(editor.binding(task).fallbacks ?? []).map(({ target }) =>
        editor.fallbackKey(task, target),
      ),
    ];
    const controls = { voice: false, backend: false };
    for (const key of keys) {
      const id = editor.binding(key).target;
      const target = editor.targets(task).find((entry) => entry.id === id);
      const field = editor
        .visibleFields(key)
        .find(({ name }) => name === 'backend');
      // An unset target or a missing catalog must not take away either editor.
      if (!target?.providerId || !field) return { voice: true, backend: true };
      const backend = editor.optionValue(key, field);
      if (!field.options.some(({ value }) => value === backend))
        return { voice: true, backend: true };
      // OpenAI with vBot delegates every request. Other wires can also
      // use the voice Agent's Tools directly.
      controls.voice ||= target.providerId !== 'openai' || backend !== 'vbot';
      controls.backend ||= backend === 'vbot';
    }
    return controls;
  }

  function saveNow() {
    void assistantSave.runSave('manual');
    void voiceAgent.participant.runSave('manual');
    void backendAgent.participant.runSave('manual');
  }
</script>

<!-- The personal assistant replaces the Backend and built-in Agent settings.
     Keep their drafts and saved choices intact when switching back. -->
<SettingsSpecializedModelsPanel
  {active}
  taskTypes={['live_voice']}
  hiddenOptions={assistant.agent_id ? ['backend', 'openai_backend_model'] : []}
  showTaskLabels={false}
  {settings}
  onCommit={(next) => onCommit(next, 'model_tasks.live_voice')}
  {onError}
  {modelsRefreshToken}
  children={liveControls}
>
  {#snippet footer(binding)}
    <div class="s-footer">
      <SaveStatus
        saving={binding.saving ||
          assistantSaving ||
          voiceAgent.saving ||
          backendAgent.saving}
        pending={binding.pending ||
          assistantSave.hasChanges() ||
          voiceAgent.participant.hasChanges() ||
          backendAgent.participant.hasChanges()}
        onClick={() => {
          void binding.save();
          saveNow();
        }}
      />
    </div>
  {/snippet}
</SettingsSpecializedModelsPanel>

{#snippet liveControls(editor)}
  {@const controls = builtinControls(editor)}
  {#if shortcutAvailable}
    <DesktopLiveVoiceShortcut {onToast} />
  {/if}
  <div class="s-row" data-setting-path="live_assistant.agent_id">
    <div class="s-row-info">
      <div class="s-row-label">
        <label for="settings-live-assistant"
          >{t('settings.liveVoice.assistant')}</label
        >
        <InfoHint
          text={t('settings.liveVoice.assistantHelp')}
          ariaLabel={t('settings.specializedModels.aboutAria', {
            name: t('settings.liveVoice.assistant'),
          })}
        />
      </div>
      <div class="s-row-desc">
        {assistant.agent_id
          ? t('settings.liveVoice.assistantDescription')
          : t('settings.liveVoice.noAssistantDescription')}
      </div>
    </div>
    <div class="s-row-control">
      <Dropdown
        id="settings-live-assistant"
        value={assistant.agent_id}
        options={agentOptions}
        ariaLabel={t('settings.liveVoice.assistant')}
        onValueChange={(agent_id) => changeAssistant({ agent_id })}
      />
    </div>
  </div>
  <div
    class="s-row"
    data-setting-path="live_assistant.session_mode"
    hidden={!assistant.agent_id}
  >
    <div class="s-row-info">
      <div class="s-row-label">{t('settings.liveVoice.sessionMode')}</div>
      <div class="s-row-desc">
        {#if assistant.session_mode === 'active'}
          {t('settings.liveVoice.activeDescription')}
        {:else if assistant.session_mode === 'new'}
          {t('settings.liveVoice.newDescription')}
        {:else}
          {t('settings.liveVoice.fixedDescription')}
        {/if}
      </div>
    </div>
    <div class="s-row-control">
      <SegmentedControl
        id="settings-live-session-mode"
        fill
        value={assistant.session_mode}
        options={sessionModes}
        disabled={!available}
        ariaLabel={t('settings.liveVoice.sessionMode')}
        onChange={(session_mode) => changeAssistant({ session_mode })}
      />
    </div>
  </div>
  {@render toolsDisclosure(
    voiceAgent,
    'voice',
    t('settings.liveVoice.voiceTools'),
    !controls.voice,
  )}
  <details
    class="s-disclosure"
    data-live-backend
    hidden={!controls.backend}
    open={Boolean(
      backendAgent.loadError || (backendAgent.loaded && !backendAgent.agent),
    )}
  >
    <summary>
      <span class="s-row-label">
        {t('settings.liveVoice.backend')}
        <InfoHint
          text={t('settings.liveVoice.backendDescription')}
          ariaLabel={t('settings.specializedModels.aboutAria', {
            name: t('settings.liveVoice.backend'),
          })}
        />
      </span>
      <span class="s-disclosure__meta">{backendSummary()}</span>
    </summary>
    {#if backendAgent.agent}
      <AgentModelSettings
        nested
        bind:formValues={backendAgent.form}
        availableModels={catalog.models}
        availableConnections={catalog.connections}
        onModelDropdownOpenChange={catalog.trackPickerOpen}
        formErrors={backendAgent.formErrors}
        fieldError={backendAgent.fieldError}
        inheritSource={backendAgent.inheritSource}
        inheritDisplayValue={backendAgent.inheritDisplayValue}
        inheritedValue={backendAgent.inheritedValue}
        idPrefix="settings-live-backend"
      >
        {@render toolsDisclosure(
          backendAgent,
          'backend',
          t('settings.liveVoice.backendTools'),
        )}
      </AgentModelSettings>
    {:else}
      <div class="s-group__rows agent-model-settings">
        {@render toolsDisclosure(
          backendAgent,
          'backend',
          t('settings.liveVoice.backendTools'),
        )}
      </div>
    {/if}
  </details>
  <details class="s-disclosure" data-live-calls open={Boolean(callsError)}>
    <summary>
      <span class="s-row-label">{t('settings.liveVoice.calls')}</span>
      <span class="s-disclosure__meta">{callsSummary()}</span>
    </summary>
    {@render recentCalls()}
  </details>
{/snippet}

{#snippet recentCalls()}
  {#if callsError}
    <div class="s-disclosure__body">
      <Banner variant="error"
        >{t('settings.liveVoice.callsError')} {callsError}</Banner
      >
    </div>
  {:else if calls === null}
    <p class="s-disclosure__body live-voice-more__note">
      {t('settings.liveVoice.callsLoading')}
    </p>
  {:else if calls.length === 0}
    <p class="s-disclosure__body live-voice-more__note">
      {t('settings.liveVoice.callsEmpty')}
    </p>
  {:else}
    <div class="s-group__rows live-voice-more__rows">
      {#each calls as call (call.id)}
        <div class="s-row s-row--compact" data-live-call={call.id}>
          <div class="s-row-info">
            <div class="s-row-label">{callTitle(call)}</div>
            {#if call.has_active_run}
              <div class="s-row-desc">
                {t('settings.liveVoice.callRunning')}
              </div>
            {/if}
          </div>
          <div class="s-row-control">
            <Button
              variant="secondary"
              ariaLabel={t('settings.liveVoice.openSessionLabel', {
                title: callTitle(call),
              })}
              onClick={() => onOpenSession(LIVE_VOICE_AGENT_ID, call.id)}
              >{t('live.activity.voiceSession')}</Button
            >
            {#if call.live_backend_session_id}
              <Button
                variant="secondary"
                ariaLabel={`${t('live.activity.backendSession')}: ${callTitle(call)}`}
                onClick={() =>
                  onOpenSession(
                    LIVE_BACKEND_AGENT_ID,
                    call.live_backend_session_id,
                  )}>{t('live.activity.backendSession')}</Button
              >
            {/if}
          </div>
        </div>
      {/each}
    </div>
  {/if}
{/snippet}

<!-- One Live Agent's Tools behind a disclosure row whose head counts the
     allowed ones. The editor stays mounted while closed, so its filter
     survives closing it; a load problem opens the row to show it. -->
{#snippet toolsDisclosure(editor, kind, label, hidden = false)}
  <details
    class="s-disclosure"
    data-live-tools={kind}
    {hidden}
    open={Boolean(
      editor.loadError || toolsError || (editor.loaded && !editor.agent),
    )}
  >
    <summary>
      <span class="s-row-label">
        {label}
        {#if kind === 'voice'}
          <InfoHint
            text={`${t('settings.liveVoice.voiceToolsDescription')}

${t('settings.liveVoice.voiceToolsHint')}`}
            ariaLabel={t('settings.specializedModels.aboutAria', {
              name: label,
            })}
          />
        {/if}
      </span>
      <span class="s-disclosure__meta">{toolsSummary(editor)}</span>
    </summary>
    <div class="s-disclosure__body">
      {@render agentTools(editor)}
    </div>
  </details>
{/snippet}

<!-- One Live Agent's Tools: only the configurable ones, the Live call Tools
     among them, because its policy is its whole Tool set. -->
{#snippet agentTools(editor)}
  {#if editor.loadError}
    <Banner variant="error"
      >{t('settings.liveVoice.agentLoadError')} {editor.loadError}</Banner
    >
  {:else if toolsError}
    <Banner variant="error"
      >{t('settings.liveVoice.toolsLoadError')} {toolsError}</Banner
    >
  {:else if editor.agent && tools}
    <ToolAccessEditor
      liveCall
      value={editor.form.tool_access}
      {tools}
      onChange={(next) => (editor.form.tool_access = next)}
    />
  {:else if editor.loaded && !editor.agent}
    <Banner variant="warn">{t('settings.liveVoice.agentUnavailable')}</Banner>
  {/if}
{/snippet}

<style>
  .live-voice-more__note {
    color: var(--text-lo);
    font-size: var(--fs-body-sm);
  }

  .live-voice-more__rows {
    border-top: 1px solid var(--border);
  }
</style>

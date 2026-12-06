<script>
  import { onMount, untrack } from 'svelte';

  import AgentModelSettings from '../agents/AgentModelSettings.svelte';
  import DesktopLiveVoiceShortcut from './DesktopLiveVoiceShortcut.svelte';
  import { formatSkillTime } from '../skills/skillRecords.js';
  import ToolAccessEditor from '../tools/ToolAccessEditor.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import SettingsSpecializedModelsPanel from './SettingsSpecializedModelsPanel.svelte';
  import { createBuiltinAgentEditor } from './builtinAgentEditor.svelte.js';
  import {
    listConnections,
    listModels,
    listSessions,
    listTools,
  } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import { modelSelectionParts } from '$lib/modelSelection.js';
  import {
    LIVE_BACKEND_AGENT_ID,
    LIVE_VOICE_AGENT_ID,
  } from '$lib/liveAgents.js';
  import {
    groupToolCatalog,
    toolAccessPreferenceEnabled,
    toolCatalogForEditor,
  } from '$lib/toolAccess.js';

  // Live voice as one group: the `live_voice` Task Model binding (the voice
  // model and its options, among them who answers its requests), the
  // Desktop's global shortcut where the Desktop offers it, the Tools of the
  // built-in voice Agent, the Agent for requests (the Model and Tools of the
  // built-in vBot backend Agent; both Agents save with `agent.update`), and
  // the recent calls, each opening its voice recording and, when used, its
  // backend Session.

  const noop = () => {};
  const CALL_LIMIT = 10;

  let {
    settings = null,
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

  let availableModels = $state([]);
  let availableConnections = $state([]);
  // Null until the Tool catalog arrives.
  let tools = $state(null);
  let toolsError = $state('');
  // Null until the first list arrives.
  let calls = $state(null);
  let callsError = $state('');
  let modelsVersion = 0;
  let toolsVersion = 0;
  let callsVersion = 0;
  let disposed = false;

  onMount(() => {
    void loadModelCatalogs();
    void loadAgents();
    void loadCalls();
    return () => {
      disposed = true;
    };
  });

  watchToken(
    () => modelsRefreshToken,
    () => void loadModelCatalogs(),
  );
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

  async function loadModelCatalogs() {
    const current = ++modelsVersion;
    try {
      const [modelsResult, connectionsResult] = await Promise.all([
        listModels(),
        listConnections(),
      ]);
      if (disposed || current !== modelsVersion) return;
      availableModels = modelsResult.models;
      availableConnections = connectionsResult.connections;
    } catch (error) {
      if (!disposed && current === modelsVersion)
        onError(`${t('settings.models.loadError')} ${error.message}`);
    }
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
      availableConnections,
    );
    return connection ? `${model} · ${connection}` : model;
  }

  function saveNow() {
    void voiceAgent.participant.runSave('manual');
    void backendAgent.participant.runSave('manual');
  }
</script>

<!-- One group for everything Live voice: the binding's row, the shortcut,
     then the closed rows for the voice model's Tools, the Agent for requests
     and the recent calls. One save state on the section heading covers the
     binding and both Agents. -->
<SettingsSpecializedModelsPanel
  {active}
  taskTypes={['live_voice']}
  showTaskLabels={false}
  {settings}
  {onCommit}
  {onError}
  {modelsRefreshToken}
>
  {#if shortcutAvailable}
    <DesktopLiveVoiceShortcut {onToast} />
  {/if}
  {@render toolsDisclosure(
    voiceAgent,
    'voice',
    t('settings.liveVoice.voiceTools'),
  )}
  <details
    class="s-disclosure"
    data-live-backend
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
        {availableModels}
        {availableConnections}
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

  {#snippet footer(binding)}
    <div class="s-footer">
      <SaveStatus
        saving={binding.saving || voiceAgent.saving || backendAgent.saving}
        pending={binding.pending ||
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
{#snippet toolsDisclosure(editor, kind, label)}
  <details
    class="s-disclosure"
    data-live-tools={kind}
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

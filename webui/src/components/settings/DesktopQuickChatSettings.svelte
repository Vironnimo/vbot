<script>
  import { onDestroy } from 'svelte';
  import { isChatAgent } from '$lib/agentPlacement.js';
  import {
    createAutosaveParticipant,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import {
    getDesktopQuickChat,
    isDesktopDeclined,
    setDesktopQuickChat,
  } from '$lib/desktopBridge.js';
  import { shortcutErrorMessage } from '$lib/globalShortcut.js';
  import { t } from '$lib/i18n.js';
  import { rebaseDraft, sameSettingsSections } from '$lib/settingsSave.js';
  import Dropdown from '../Dropdown.svelte';
  import SessionPicker from '../sessions/SessionPicker.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import SegmentedControl from '../ui/SegmentedControl.svelte';
  import Toggle from '../ui/Toggle.svelte';
  import ShortcutCombination from './ShortcutCombination.svelte';

  let { agents = [], projects = [], revision = 0 } = $props();
  let loadedRevision = $state(-1);
  let request = 0;
  let baseline = $state.raw(null);
  let draft = $state.raw(null);
  let loadError = $state(false);
  let saveError = $state(false);
  let shortcutError = $state('');
  let saving = $state(false);
  let disposed = false;

  // Choosing Fixed only opens the picker. Keep the saved destination intact
  // until the user chooses the Session belonging to this Agent.
  let pickingSession = $state(false);
  let mode = $derived(pickingSession ? 'fixed' : draft?.target.mode);
  let agent = $derived(draft?.target.agent);
  let chatAgents = $derived(agents.filter(isChatAgent));
  let available = $derived(chatAgents.some((row) => row.id === agent));
  let agentOptions = $derived([
    ...chatAgents.map(({ id, name }) => ({ value: id, label: name || id })),
    ...(agent && !available
      ? [
          {
            value: agent,
            label: t('settings.quickChat.agentUnavailable', { id: agent }),
            disabled: true,
          },
        ]
      : []),
  ]);
  const modes = [
    { value: 'ephemeral', label: t('settings.quickChat.ephemeral') },
    { value: 'new', label: t('settings.quickChat.new') },
    { value: 'fixed', label: t('settings.quickChat.fixed') },
  ];

  function apply(status, submitted = null) {
    const { enabled, hover, hotkey, agent, mode, session, error_code } = status;
    shortcutError = shortcutErrorMessage(error_code);
    // Either a refresh or an in-flight write can first report a rename.
    // Keep an explicit new choice, but carry mode edits to the renamed Agent.
    if (
      submitted &&
      submitted.target.agent === baseline.target.agent &&
      draft.target.agent === submitted.target.agent &&
      agent !== submitted.target.agent
    ) {
      draft = { ...draft, target: { ...draft.target, agent } };
    }
    // Merge the shortcut and destination as units. A late reply must never
    // pair an Agent from one edit with a Session from another.
    baseline = { enabled, hover, hotkey, target: { agent, mode, session } };
    draft = submitted
      ? rebaseDraft(draft, submitted, baseline, {
          leafDepth: 1,
          draftWins: true,
        }).value
      : baseline;
  }

  async function load() {
    const loading = revision;
    const read = ++request;
    loadError = false;
    try {
      const status = await getDesktopQuickChat();
      if (disposed || read !== request || revision !== loading) return;
      apply(status, baseline);
    } catch {
      if (!disposed && read === request && revision === loading)
        loadError = true;
    } finally {
      if (!disposed && read === request) loadedRevision = loading;
    }
  }

  function changes() {
    if (!draft) return {};
    return {
      ...(draft.enabled !== baseline.enabled && { enabled: draft.enabled }),
      ...(draft.hover !== baseline.hover && { hover: draft.hover }),
      ...(!sameSettingsSections(draft, baseline, ['hotkey']) && draft.hotkey),
      // Only a deliberate change of Agent can write its id. A mode update
      // racing a rename must never put the former Agent back.
      ...(draft.target.agent !== baseline.target.agent && {
        agent: draft.target.agent,
      }),
      ...(!sameSettingsSections(draft, baseline, ['target']) && {
        mode: draft.target.mode,
        session: draft.target.session,
      }),
    };
  }

  const autosave = createAutosaveParticipant({
    getSnapshot: () => draft,
    hasChanges: () => Object.keys(changes()).length > 0,
    save: async () => {
      if (disposed) return false;
      const submitted = draft;
      request++;
      saving = true;
      saveError = false;
      try {
        const status = await setDesktopQuickChat(changes());
        if (!disposed) apply(status, submitted);
        return true;
      } catch (error) {
        if (disposed) return false;
        if (isDesktopDeclined(error)) {
          draft = baseline;
          pickingSession = false;
          return true;
        }
        saveError = true;
        return false;
      } finally {
        saving = false;
      }
    },
  });
  const unregister = useAutosaveContext().register(autosave);
  // Renames are persisted once by the Desktop even when this editor is not
  // mounted. Refresh from the same profile after any local write settles.
  $effect(() => {
    if (!saving && loadedRevision !== revision) void load();
  });
  onDestroy(() => {
    disposed = true;
    unregister();
  });

  function edit(update) {
    draft = { ...draft, ...update };
    saveError = false;
    void autosave.runSave();
  }

  function setTarget(agent, mode, session = '') {
    pickingSession = mode === 'fixed' && !session;
    if (!pickingSession) edit({ target: { agent, mode, session } });
  }
</script>

{#if loadError}
  <Banner variant="error" role="alert">
    {t('settings.quickChat.loadError')}
    <Button variant="secondary" onClick={load}>{t('common.retry')}</Button>
  </Banner>
{:else if draft}
  <div class="s-group">
    <div class="s-row">
      <div class="s-row-info">
        <label class="s-row-label" for="quick-chat-agent"
          >{t('settings.quickChat.agent')}</label
        >
        {#if !available}
          <div class="s-row-desc">{t('settings.quickChat.needsAgent')}</div>
        {/if}
      </div>
      <div class="s-row-control">
        <Dropdown
          id="quick-chat-agent"
          value={agent}
          options={agentOptions}
          placeholder={t('settings.quickChat.chooseAgent')}
          ariaLabel={t('settings.quickChat.agent')}
          onValueChange={(id) => {
            if (id !== agent)
              setTarget(id, mode === 'fixed' ? 'ephemeral' : mode);
          }}
        />
      </div>
    </div>
    <div class="s-row">
      <div class="s-row-info">
        <div class="s-row-label">{t('settings.quickChat.mode')}</div>
        <div class="s-row-desc">
          {#if pickingSession}
            {t('settings.quickChat.selectSession')}
          {:else if mode === 'ephemeral'}
            {t('settings.quickChat.ephemeralDescription')}
          {:else if mode === 'fixed'}
            {t('settings.quickChat.fixedDescription')}
          {:else}
            {t('settings.quickChat.newDescription')}
          {/if}
        </div>
      </div>
      <div class="s-row-control">
        <SegmentedControl
          fill
          value={mode}
          options={modes}
          disabled={!available}
          ariaLabel={t('settings.quickChat.mode')}
          onChange={(value) => setTarget(agent, value)}
        />
      </div>
    </div>
    <div class="s-row" hidden={mode !== 'fixed'}>
      <div class="s-row-info">
        <label class="s-row-label" for="quick-chat-session"
          >{t('sessionPicker.label')}</label
        >
      </div>
      <div class="s-row-control">
        <SessionPicker
          {projects}
          id="quick-chat-session"
          chatOnly
          agentId={mode === 'fixed' && available ? agent : ''}
          value={draft.target.session || null}
          onValueChange={(session) => setTarget(agent, 'fixed', session)}
        />
      </div>
    </div>
    <div class="s-row s-row--compact">
      <div class="s-row-info">
        <div class="s-row-label">{t('settings.quickChat.shortcut')}</div>
        <div class="s-row-desc">
          {t('settings.quickChat.shortcutDescription')}
        </div>
      </div>
      <div class="s-row-control">
        <Toggle
          checked={draft.enabled}
          disabled={!draft.enabled && (!available || pickingSession)}
          ariaLabel={t('settings.quickChat.shortcut')}
          onChange={(enabled) => edit({ enabled })}
        />
      </div>
    </div>
    <ShortcutCombination
      hotkey={draft.hotkey}
      onChange={(hotkey) => edit({ hotkey })}
    />
    {#if shortcutError}
      <div class="s-group__block s-group__block--attached">
        <Banner variant="warn" role="status">{shortcutError}</Banner>
      </div>
    {/if}
    <div class="s-row s-row--compact">
      <div class="s-row-info">
        <div class="s-row-label">{t('settings.quickChat.hover')}</div>
        <div class="s-row-desc">{t('settings.quickChat.hoverDescription')}</div>
      </div>
      <div class="s-row-control">
        <Toggle
          checked={draft.hover}
          disabled={!draft.hover && (!available || pickingSession)}
          ariaLabel={t('settings.quickChat.hover')}
          onChange={(hover) => edit({ hover })}
        />
      </div>
    </div>
  </div>
  {#if saveError}
    <Banner variant="error" role="alert"
      >{t('settings.quickChat.saveError')}</Banner
    >
  {/if}
  <div class="s-footer">
    <SaveStatus
      {saving}
      pending={autosave.hasChanges()}
      onClick={() => autosave.runSave('manual')}
    />
  </div>
{/if}

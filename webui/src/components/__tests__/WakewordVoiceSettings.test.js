// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';

import { init, t } from '../../lib/i18n.js';
import { errorMessage } from '../voice/voiceLabels.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/desktopBridge.js', async (importOriginal) => ({
  desktopErrorCode: (await importOriginal()).desktopErrorCode,
  isDesktopDeclined: (await importOriginal()).isDesktopDeclined,
  isDesktopAccessor: vi.fn(() => true),
  setVoiceEnabled: vi.fn(),
  updateVoiceConfig: vi.fn(),
  listWakewordModels: vi.fn(),
  addWakewordModel: vi.fn(),
  cancelWakewordModelDownload: vi.fn(),
  openDesktopExternalUrl: vi.fn(),
  importWakewordModel: vi.fn(),
  deleteWakewordModel: vi.fn(),
  retryVoice: vi.fn(),
  startVoiceCalibration: vi.fn(),
  restartVoiceCalibration: vi.fn(),
  stopVoiceCalibration: vi.fn(),
}));
vi.mock('$lib/api.js', async (importOriginal) => ({
  ...(await importOriginal()),
  listSessions: vi.fn(),
  getSession: vi.fn(),
}));
const desktopBridge = await import('$lib/desktopBridge.js');
const api = await import('$lib/api.js');
const { default: WakewordVoiceSettings } =
  await import('../WakewordVoiceSettings.svelte');

const NABU = 'builtin/okay_nabu';
const HEY_NABU = 'builtin/hey_nabu';
const JARVIS = 'builtin/hey_jarvis';
const LABELS = {
  [NABU]: 'Okay Nabu',
  [HEY_NABU]: 'Hey Nabu',
  [JARVIS]: 'Hey Jarvis',
};
const MODELS = [
  { id: NABU, label: 'Okay Nabu', source: 'built_in', removable: false },
  { id: HEY_NABU, label: 'Hey Nabu', source: 'built_in', removable: false },
  { id: JARVIS, label: 'Hey Jarvis', source: 'built_in', removable: false },
].map((model) => ({ ...model, format: 'tflite', overlaps: [] }));
const AGENTS = [
  { id: 'main', name: 'Main' },
  { id: 'writer', name: 'Writer' },
];
const DEFAULT_COMMAND = {
  type: 'command',
  agent_id: null,
  session_behavior: null,
};
const SESSIONS = [
  { id: 'ses-notes', auto_title: 'Morning notes' },
  { id: 'ses-lights', auto_title: 'Lights', working_project_id: 'home' },
];
const WITH_FIXED_SESSIONS = { session_behaviors: ['active', 'new', 'fixed'] };

function phrase(modelId, overrides = {}) {
  const action = overrides.action ?? DEFAULT_COMMAND;
  return {
    model_id: modelId,
    label: LABELS[modelId] ?? modelId,
    sensitivity: 0.5,
    action,
    effective:
      action.type === 'live_voice'
        ? action
        : {
            type: 'command',
            agent_id: action.agent_id ?? 'main',
            session_behavior: action.session_behavior ?? 'active',
          },
    problem: null,
    ...overrides,
  };
}

function voiceStatus(overrides = {}) {
  return {
    enabled: true,
    mode: 'real',
    state: 'listening',
    error_code: null,
    sequence: 1,
    active_microphone: null,
    echo_cancellation: { enabled: true, state: 'active' },
    default_agent_id: 'main',
    default_session_behavior: 'active',
    phrases: [phrase(NABU), phrase(HEY_NABU)],
    selected_phrases: overrides.phrases ?? [phrase(NABU), phrase(HEY_NABU)],
    recording: null,
    commands: [],
    calibration: null,
    limits: {
      max_active_phrases: 2,
      min_sensitivity: 0.05,
      max_sensitivity: 0.95,
    },
    ...overrides,
  };
}

// What the Desktop does with an `updateVoiceConfig` change.
function applyChanges(status, changes) {
  let phrases = status.selected_phrases ?? status.phrases;
  if (changes.active_model_ids)
    phrases = changes.active_model_ids.map(
      (modelId) =>
        phrases.find((entry) => entry.model_id === modelId) ?? phrase(modelId),
    );
  phrases = phrases.map((entry) => {
    let next = entry;
    const sensitivity = changes.model_sensitivities?.[entry.model_id];
    if (sensitivity !== undefined) next = { ...next, sensitivity };
    if (changes.phrase_actions && entry.model_id in changes.phrase_actions) {
      const action = changes.phrase_actions[entry.model_id];
      next = phrase(entry.model_id, {
        sensitivity: next.sensitivity,
        action:
          action?.type === 'live_voice'
            ? action
            : { ...DEFAULT_COMMAND, ...(action ?? {}) },
      });
    }
    return next;
  });
  return {
    ...status,
    sequence: status.sequence + 1,
    phrases,
    selected_phrases: (
      changes.selected_model_ids ??
      status.selected_phrases.map((entry) => entry.model_id)
    ).map(
      (id) =>
        phrases.find((entry) => entry.model_id === id) ??
        status.selected_phrases.find((entry) => entry.model_id === id) ??
        phrase(id),
    ),
    default_agent_id:
      'default_agent_id' in changes
        ? changes.default_agent_id
        : status.default_agent_id,
    default_session_behavior:
      changes.default_session_behavior ?? status.default_session_behavior,
    default_session_id:
      'default_session_behavior' in changes
        ? (changes.default_session_id ?? null)
        : status.default_session_id,
  };
}

// The app-level Voice owner the panel edits against.
function createVoiceOwner(status, { available = true } = {}) {
  const owner = reactiveProps({ available, status });
  owner.adopt = vi.fn((snapshot) => {
    if (owner.status && snapshot.sequence < owner.status.sequence) return false;
    owner.status = snapshot;
    return true;
  });
  owner.refresh = vi.fn(async () => owner.status);
  return owner;
}

describe('WakewordVoiceSettings', () => {
  let mountedComponent;
  let panelProps;
  let owner;

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    mountedComponent = null;
    vi.clearAllMocks();
    desktopBridge.isDesktopAccessor.mockReturnValue(true);
    desktopBridge.listWakewordModels.mockResolvedValue(MODELS);
    desktopBridge.updateVoiceConfig.mockImplementation(async (changes) =>
      applyChanges(owner.status, changes),
    );
    desktopBridge.setVoiceEnabled.mockImplementation(async (enabled) => ({
      enabled,
      error_code: null,
    }));
    desktopBridge.deleteWakewordModel.mockResolvedValue({ deleted: true });
    api.listSessions.mockResolvedValue({
      sessions: SESSIONS,
      next_cursor: null,
    });
    api.getSession.mockImplementation(async (_agentId, sessionId) => ({
      session: SESSIONS.find((session) => session.id === sessionId) ?? null,
    }));
    desktopBridge.retryVoice.mockResolvedValue(undefined);
    desktopBridge.stopVoiceCalibration.mockImplementation(async () => ({
      ...owner.status,
      sequence: owner.status.sequence + 1,
      calibration: null,
    }));
  });

  afterEach(async () => {
    vi.useRealTimers();
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }
    owner = null;
    document.body.innerHTML = '';
  });

  async function mountPanel({ status = voiceStatus(), ...props } = {}) {
    owner ??= createVoiceOwner(status);
    panelProps = reactiveProps({
      agents: AGENTS,
      wakewordAvailable: true,
      desktopVoice: owner,
      ...props,
    });
    mountedComponent = mount(WakewordVoiceSettings, {
      target: document.body,
      props: panelProps,
    });
    flushSync();
    await settle();
    await settle();
  }

  describe('availability', () => {
    it.each([
      [
        'outside the Desktop app',
        'settings.voice.desktopOnly',
        () => {
          desktopBridge.isDesktopAccessor.mockReturnValue(false);
          return { desktopVoice: null, wakewordAvailable: false };
        },
      ],
      [
        'in a Desktop app with an older Voice bridge',
        'settings.voice.desktopUpdateRequired',
        () => {
          owner = createVoiceOwner(null, { available: false });
          return {};
        },
      ],
    ])('explains why Voice cannot be set up %s', async (_label, key, setup) => {
      await mountPanel(setup());

      expect(document.body.textContent).toContain(t(key));
      expect(switchByLabel('Enable wakeword listening')).toBeNull();
      expect(document.querySelector('.voice-model-card')).toBeNull();
      expect(desktopBridge.listWakewordModels).not.toHaveBeenCalled();
    });

    it('waits for the first status and retries loading the lists', async () => {
      vi.useFakeTimers();
      owner = createVoiceOwner(null);
      desktopBridge.listWakewordModels.mockRejectedValueOnce(
        new Error('bridge starting'),
      );
      await mountPanel();

      expect(document.body.textContent).toContain(
        t('settings.voice.statusUnavailableTitle'),
      );
      expect(switchByLabel('Enable wakeword listening').disabled).toBe(true);

      owner.status = voiceStatus();
      await vi.advanceTimersByTimeAsync(3000);
      await settle();

      expect(desktopBridge.listWakewordModels).toHaveBeenCalledTimes(2);
      expect(document.body.textContent).not.toContain(
        t('settings.voice.statusUnavailableTitle'),
      );
      expect(
        switchByLabel('Enable wakeword listening').getAttribute('aria-checked'),
      ).toBe('true');
      expect(document.querySelectorAll('.voice-model-card')).toHaveLength(2);
    });
  });

  describe('listening', () => {
    it('enables Voice and reads the status again', async () => {
      await mountPanel({
        status: voiceStatus({ enabled: false, state: 'off' }),
      });

      switchByLabel('Enable wakeword listening').click();
      await settle();

      expect(desktopBridge.setVoiceEnabled).toHaveBeenCalledWith(true);
      expect(owner.refresh).toHaveBeenCalledOnce();
    });

    it('keeps Voice off and explains why the Desktop refused', async () => {
      desktopBridge.setVoiceEnabled.mockResolvedValue({
        enabled: false,
        error_code: 'speech_to_text_unconfigured',
      });
      await mountPanel({
        status: voiceStatus({ enabled: false, state: 'off' }),
      });

      switchByLabel('Enable wakeword listening').click();
      await settle();

      expect(
        switchByLabel('Enable wakeword listening').getAttribute('aria-checked'),
      ).toBe('false');
      const banner = document.querySelector(
        '.voice-attention-banner.banner--error[role="alert"]',
      );
      expect(banner.textContent).toContain(
        errorMessage('speech_to_text_unconfigured'),
      );
    });

    it('shows a warning and retries a disconnected microphone', async () => {
      await mountPanel({
        status: voiceStatus({
          state: 'microphone_disconnected',
          error_code: 'microphone_read_failed',
        }),
      });

      const warning = document.querySelector('.banner--warn');
      expect(warning.getAttribute('role')).toBe('status');
      expect(document.querySelector('.banner--error')).toBeNull();

      buttonByText(retryLabel()).click();
      await settle();

      expect(desktopBridge.retryVoice).toHaveBeenCalledOnce();
      expect(owner.refresh).toHaveBeenCalledOnce();
    });

    it('shows a Voice failure with a retry', async () => {
      await mountPanel({
        status: voiceStatus({ state: 'error', error_code: 'pipeline_failed' }),
      });

      const banner = document.querySelector('.banner--error[role="alert"]');
      expect(banner.textContent).toContain(errorMessage('pipeline_failed'));
      expect(buttonByText(retryLabel())).not.toBeUndefined();
    });

    it('explains a Desktop without the Voice components', async () => {
      await mountPanel({
        status: voiceStatus({
          enabled: false,
          state: 'off',
          mode: 'unavailable',
        }),
      });

      expect(document.body.textContent).toContain(
        errorMessage('voice_stack_unavailable'),
      );
      expect(buttonByText(retryLabel())).toBeUndefined();
      expect(switchByLabel('Enable wakeword listening').disabled).toBe(true);
    });
  });

  describe('wake phrases', () => {
    it('bounds the active phrases by the Desktop limit', async () => {
      await mountPanel({
        status: voiceStatus({
          selected_phrases: [phrase(NABU), phrase(HEY_NABU), phrase(JARVIS)],
        }),
      });

      expect(document.body.textContent).toContain(
        t('settings.voice.phraseLimit', { count: 2, max: 2 }),
      );
      expect(switchByLabel('Listen for Hey Jarvis').disabled).toBe(true);

      switchByLabel('Listen for Hey Nabu').click();
      await settle();
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        active_model_ids: [NABU],
      });
      // Selected phrases remain visible when switched off.
      expect(switchByLabel('Listen for Okay Nabu').disabled).toBe(false);
      expect(switchByLabel('Listen for Hey Jarvis').disabled).toBe(false);

      switchByLabel('Listen for Hey Jarvis').click();
      await settle();
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        active_model_ids: [NABU, JARVIS],
      });
      expect(
        document.querySelectorAll('.voice-model-card--active'),
      ).toHaveLength(2);
    });

    it('offers no activation or sensitivity the Desktop reports no limits for', async () => {
      await mountPanel({
        status: voiceStatus({
          selected_phrases: [phrase(NABU), phrase(HEY_NABU), phrase(JARVIS)],
          limits: {
            max_active_phrases: null,
            min_sensitivity: null,
            max_sensitivity: null,
          },
        }),
      });

      expect(switchByLabel('Listen for Hey Jarvis').disabled).toBe(true);
      expect(document.body.textContent).not.toContain(
        t('settings.voice.phraseLimit', { count: 2, max: 2 }),
      );
      expect(slider(NABU).disabled).toBe(true);
    });

    it('saves the sensitivity of one phrase within the Desktop limits', async () => {
      await mountPanel();

      expect(slider(NABU).min).toBe('0.05');
      expect(slider(NABU).max).toBe('0.95');
      setSlider(NABU, '0.8');
      await settle();

      expect(desktopBridge.updateVoiceConfig).toHaveBeenCalledExactlyOnceWith({
        model_sensitivities: { [NABU]: 0.8 },
      });
      expect(owner.adopt).toHaveBeenCalled();
      expect(
        document.querySelector('.save-status [role="status"]').textContent,
      ).toContain(t('common.saved'));
    });

    it('sends a phrase to its own Agent and Session', async () => {
      await mountPanel();

      // The default Agent and Session behavior show as their own options.
      const mainDefault = t('common.defaultOption', { label: 'Main' });
      const activeDefault = t('common.defaultOption', {
        label: t('settings.voice.sessionBehaviorActive'),
      });
      expect(buttonByLabel('Agent for Okay Nabu').textContent).toContain(
        mainDefault,
      );
      expect(buttonByLabel('Session for Okay Nabu').textContent).toContain(
        activeDefault,
      );
      await choose('Agent for Okay Nabu', 'Writer');
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        phrase_actions: { [NABU]: { type: 'command', agent_id: 'writer' } },
      });

      await choose(
        'Session for Okay Nabu',
        t('settings.voice.sessionBehaviorNew'),
      );
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        phrase_actions: {
          [NABU]: {
            type: 'command',
            agent_id: 'writer',
            session_behavior: 'new',
          },
        },
      });

      await choose('Agent for Okay Nabu', mainDefault);
      await choose('Session for Okay Nabu', activeDefault);
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        phrase_actions: { [NABU]: null },
      });
    });

    it('sends a phrase to its own fixed Session', async () => {
      await mountPanel({
        projects: [{ project_id: 'home', display_name: 'Lamp control' }],
        status: voiceStatus({
          ...WITH_FIXED_SESSIONS,
          default_session_behavior: 'fixed',
          default_session_id: 'ses-notes',
        }),
      });
      const calls = desktopBridge.updateVoiceConfig.mock.calls.length;
      const fixedDefault = t('common.defaultOption', {
        label: t('sessionPicker.choice'),
      });

      expect(api.listSessions).toHaveBeenCalledTimes(1);
      expect(api.getSession).toHaveBeenCalledTimes(1);
      const page = Promise.withResolvers();
      api.listSessions.mockReturnValueOnce(page.promise);
      api.getSession.mockRejectedValueOnce(new Error('lookup failed'));
      phraseCard(NABU).querySelector('button[aria-expanded]').click();
      flushSync();

      // The phrase follows the default's fixed Session until it picks another.
      expect(buttonByLabel('Session for Okay Nabu').textContent).toContain(
        fixedDefault,
      );
      await waitForCondition(() =>
        phraseCard(NABU).querySelector('[role="alert"]'),
      );
      expect(
        phraseCard(NABU).querySelector('[role="alert"]').textContent,
      ).toContain('lookup failed');
      page.resolve({ sessions: SESSIONS, next_cursor: null });
      await waitForCondition(() =>
        buttonByLabel('Fixed Session for Okay Nabu').textContent.includes(
          'Morning notes',
        ),
      );
      expect(phraseCard(NABU).querySelector('[role="alert"]')).toBeNull();
      await pickSession(
        buttonByLabel('Fixed Session for Okay Nabu'),
        'Lights',
        'Lamp control',
      );
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        phrase_actions: {
          [NABU]: {
            type: 'command',
            session_behavior: 'fixed',
            session_id: 'ses-lights',
          },
        },
      });

      // Picking the default's Session follows the default again.
      await pickSession(
        buttonByLabel('Fixed Session for Okay Nabu'),
        'Morning notes',
      );
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        phrase_actions: { [NABU]: null },
      });
      expect(desktopBridge.updateVoiceConfig).toHaveBeenCalledTimes(calls + 2);
    });

    it('lets an active phrase whose model is gone be removed even when it is the last one', async () => {
      const GONE = 'custom/gone';
      await mountPanel({
        status: voiceStatus({
          phrases: [
            phrase(GONE, {
              sensitivity: 0.7,
              action: { type: 'live_voice', mode: 'start' },
            }),
            phrase(NABU),
          ],
        }),
      });

      const card = phraseCard(GONE);
      expect(card.querySelector('.voice-model-card__name').textContent).toBe(
        GONE,
      );
      expect(card.querySelector('.badge--warn').textContent).toContain(
        t('settings.voice.phraseUnavailable'),
      );
      expect(card.textContent).toContain(
        errorMessage('wakeword_model_unavailable'),
      );
      expect(document.querySelectorAll('.voice-model-card')).toHaveLength(2);

      buttonByLabel(`Remove ${GONE} from your wakewords`).click();
      await settle();

      expect(desktopBridge.updateVoiceConfig).toHaveBeenCalledExactlyOnceWith({
        active_model_ids: [NABU],
        selected_model_ids: [NABU],
      });
      expect(phraseCard(GONE)).toBeNull();

      owner.status = voiceStatus({ sequence: 10, phrases: [phrase(GONE)] });
      flushSync();
      expect(buttonByLabel(`Remove ${GONE} from your wakewords`).disabled).toBe(
        false,
      );
    });

    it('marks a phrase Agent that is not on this server', async () => {
      await mountPanel({
        status: voiceStatus({
          phrases: [
            phrase(NABU, {
              action: { ...DEFAULT_COMMAND, agent_id: 'retired' },
              problem: 'target_agent_unavailable',
            }),
            phrase(HEY_NABU),
          ],
        }),
      });

      const card = phraseCard(NABU);
      expect(buttonByLabel('Agent for Okay Nabu').textContent).toContain(
        'retired',
      );
      expect(card.querySelector('.badge--warn').textContent).toContain(
        t('settings.voice.phraseNotReady'),
      );
      expect(card.textContent).toContain(
        errorMessage('target_agent_unavailable'),
      );
    });

    it('lets a phrase start Live voice instead of sending a command', async () => {
      await mountPanel();

      expect(buttonByLabel('When Hey Nabu is heard').textContent).toContain(
        t('settings.voice.actionCommand'),
      );
      await choose(
        'When Hey Nabu is heard',
        t('settings.voice.actionLiveStart'),
      );
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        phrase_actions: { [HEY_NABU]: { type: 'live_voice', mode: 'start' } },
      });
      expect(buttonByLabel('Agent for Hey Nabu')).toBeNull();

      await choose(
        'When Hey Nabu is heard',
        t('settings.voice.actionLiveToggle'),
      );
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        phrase_actions: { [HEY_NABU]: { type: 'live_voice', mode: 'toggle' } },
      });

      await choose('When Hey Nabu is heard', t('settings.voice.actionCommand'));
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        phrase_actions: { [HEY_NABU]: null },
      });
      expect(buttonByLabel('Agent for Hey Nabu')).not.toBeNull();
    });

    it('warns about overlapping phrases that do different things', async () => {
      desktopBridge.listWakewordModels.mockResolvedValue(
        MODELS.map((model) =>
          model.id === NABU ? { ...model, overlaps: [HEY_NABU] } : model,
        ),
      );
      await mountPanel({
        status: voiceStatus({
          phrases: [
            phrase(NABU),
            phrase(HEY_NABU, {
              action: { type: 'live_voice', mode: 'toggle' },
            }),
          ],
        }),
      });

      expect(phraseCard(NABU).textContent).toContain(
        t('settings.voice.overlapWarning', {
          name: 'Okay Nabu',
          others: '“Hey Nabu”',
        }),
      );
      expect(phraseCard(HEY_NABU).textContent).toContain(
        t('settings.voice.overlapWarning', {
          name: 'Hey Nabu',
          others: '“Okay Nabu”',
        }),
      );

      await choose('When Hey Nabu is heard', t('settings.voice.actionCommand'));
      expect(
        document.querySelector('.voice-model-card__notice--warn'),
      ).toBeNull();
    });
  });

  describe('defaults and audio input', () => {
    it('saves the default Agent and Session behavior for this server', async () => {
      await mountPanel();

      expect(buttonByLabel('Default Agent').textContent).toContain('Main');
      await choose('Default Agent', 'Writer');
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        default_agent_id: 'writer',
      });

      await choose(
        'Default Session behavior',
        t('settings.voice.sessionBehaviorNew'),
      );
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        default_session_behavior: 'new',
      });

      await choose('Default Agent', t('settings.voice.noDefaultAgent'));
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        default_agent_id: null,
      });
    });

    it('saves a fixed default Session only once one is picked', async () => {
      await mountPanel({
        projects: [{ project_id: 'home', display_name: 'Lamp control' }],
      });

      // A Desktop that names no fixed Session behavior does not offer it.
      buttonByLabel('Default Session behavior').click();
      flushSync();
      expect(option(t('sessionPicker.choice'))).toBeUndefined();
      document.body.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
      owner.status = voiceStatus({ sequence: 2, ...WITH_FIXED_SESSIONS });
      await settle();

      await choose('Default Session behavior', t('sessionPicker.choice'));
      expect(desktopBridge.updateVoiceConfig).not.toHaveBeenCalled();
      // The listed Session has been removed by the time its selection is confirmed.
      api.getSession.mockResolvedValueOnce({ session: null });
      await pickSession(
        'voice-default-fixed-session',
        'Lights',
        'Lamp control',
      );
      await waitForCondition(() =>
        document
          .getElementById('voice-default-fixed-session')
          .textContent.includes(t('sessionPicker.unavailable')),
      );

      expect(api.listSessions).toHaveBeenCalledWith(
        'main',
        expect.objectContaining({ limit: 100 }),
      );
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        default_session_behavior: 'fixed',
        default_session_id: 'ses-lights',
      });

      await choose(
        'Default Session behavior',
        t('settings.voice.sessionBehaviorNew'),
      );
      expect(desktopBridge.updateVoiceConfig).toHaveBeenLastCalledWith({
        default_session_behavior: 'new',
      });
      expect(document.getElementById('voice-default-fixed-session')).toBeNull();
    });

    it('shows the microphone the running capture uses', async () => {
      await mountPanel();
      expect(document.querySelector('.voice-active-microphone')).toBeNull();

      owner.status = voiceStatus({
        sequence: 2,
        active_microphone: {
          index: 4,
          name: 'Studio microphone',
          host_api: 'Windows WASAPI',
          sample_rate: 48000,
        },
      });
      flushSync();

      expect(
        document.querySelector('.voice-active-microphone').textContent.trim(),
      ).toBe('Studio microphone');
    });

    it.each([
      [{ enabled: true, state: 'starting' }, 'Starting', true],
      [{ enabled: true, state: 'active' }, 'Active', false],
      [{ enabled: true, state: 'no_reference' }, 'NoReference', true],
      [{ enabled: true, state: 'unavailable' }, 'Unavailable', true],
      // Turned off in the shared microphone settings.
      [{ enabled: false, state: 'off' }, 'Off', true],
    ])('shows the echo cancellation state %o', async (echo, key, explained) => {
      await mountPanel({
        status: voiceStatus({ echo_cancellation: echo }),
      });

      const control = document.querySelector('.voice-echo-control');
      expect(control.querySelector('.chip').textContent).toContain(
        t(`settings.voice.echo${key}`),
      );
      // Only a state that lets speaker output through is explained.
      const detail = control.closest('.s-row').querySelector('.s-row-desc');
      if (explained) {
        expect(detail.textContent).toContain(
          t(`settings.voice.echo${key}Detail`),
        );
      } else {
        expect(detail).toBeNull();
      }
    });

    it('keeps unsaved edits when the Desktop pushes a newer status', async () => {
      await mountPanel();

      slider(NABU).value = '0.8';
      slider(NABU).dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      owner.status = voiceStatus({ sequence: 5, default_agent_id: 'writer' });
      flushSync();

      expect(slider(NABU).value).toBe('0.8');
      expect(buttonByLabel('Default Agent').textContent).toContain('Writer');
    });

    it.each([
      [
        'with an error code by its explanation',
        new Error('voice_config_invalid'),
        () => errorMessage('voice_config_invalid'),
      ],
      [
        'without an error code by its own message',
        new Error('Desktop bridge not available'),
        () => 'Desktop bridge not available',
      ],
    ])(
      'keeps the edit and reports a rejected save %s',
      async (_label, error, message) => {
        const onToast = vi.fn();
        desktopBridge.updateVoiceConfig.mockRejectedValue(error);
        await mountPanel({ onToast });

        switchByLabel('Listen for Hey Nabu').click();
        await settle();

        expect(onToast).toHaveBeenCalledWith({
          title: t('errors.generic'),
          message: message(),
          variant: 'error',
        });
        // The unsaved edit offers Save again as its retry.
        expect(
          document.querySelector('.save-status button').textContent.trim(),
        ).toBe(t('common.save'));
        expect(
          switchByLabel('Listen for Hey Nabu').getAttribute('aria-checked'),
        ).toBe('false');
      },
    );
  });

  describe('calibration', () => {
    function calibration(overrides = {}) {
      return {
        model_id: NABU,
        phase: 'ready',
        score: 0.3,
        peak: 0.7,
        noise_level: 0.03,
        noise_high: false,
        sample_count: 3,
        required_samples: 3,
        recommended_sensitivity: 0.65,
        noise_seconds_remaining: 0,
        ...overrides,
      };
    }

    function startWith(calibrationState) {
      desktopBridge.startVoiceCalibration.mockImplementation(async () => ({
        ...owner.status,
        sequence: owner.status.sequence + 1,
        calibration: calibrationState,
      }));
    }

    it('calibrates one active phrase and saves the result after confirmation', async () => {
      const onToast = vi.fn();
      startWith(calibration());
      await mountPanel({ onToast });

      expect(buttonByLabel('Tune sensitivity for Hey Jarvis')).toBeNull();
      buttonByLabel('Tune sensitivity for Okay Nabu').click();
      await settle();

      expect(desktopBridge.startVoiceCalibration).toHaveBeenCalledWith(NABU);
      const panel = phraseCard(NABU).querySelector('.voice-calibration-panel');
      expect(panel.textContent).toContain(
        t('settings.voice.calibrationHeading', { name: 'Okay Nabu' }),
      );
      expect(panel.textContent).toContain(
        t('settings.voice.calibrationRecommendation', { value: 65 }),
      );
      expect(buttonByLabel('Tune sensitivity for Hey Nabu').disabled).toBe(
        true,
      );
      expect(slider(NABU).disabled).toBe(true);
      expect(desktopBridge.updateVoiceConfig).not.toHaveBeenCalled();

      buttonByText(t('settings.voice.calibrationApply')).click();
      await waitForCondition(
        () => desktopBridge.updateVoiceConfig.mock.calls.length === 1,
      );

      expect(
        desktopBridge.stopVoiceCalibration.mock.invocationCallOrder[0],
      ).toBeLessThan(
        desktopBridge.updateVoiceConfig.mock.invocationCallOrder[0],
      );
      expect(desktopBridge.updateVoiceConfig).toHaveBeenCalledWith({
        model_sensitivities: { [NABU]: 0.65 },
      });
      await waitForCondition(() =>
        onToast.mock.calls.some(([toast]) => toast.variant === 'success'),
      );
      expect(document.querySelector('.voice-calibration-panel')).toBeNull();
    });

    it.each([
      { enabled: false, state: 'off' },
      { recording: { command_id: 'recording-1', model_id: NABU } },
    ])(
      'calibrates only while listening without a recording: %o',
      async (overrides) => {
        await mountPanel({
          status: voiceStatus(overrides),
        });

        expect(buttonByLabel('Tune sensitivity for Okay Nabu').disabled).toBe(
          true,
        );
      },
    );

    it('restarts and discards a calibration without saving', async () => {
      startWith(calibration({ phase: 'phrases', sample_count: 1 }));
      desktopBridge.restartVoiceCalibration.mockImplementation(async () => ({
        ...owner.status,
        sequence: owner.status.sequence + 1,
        calibration: calibration({
          phase: 'noise',
          sample_count: 0,
          recommended_sensitivity: null,
          noise_seconds_remaining: 3,
        }),
      }));
      await mountPanel();
      buttonByLabel('Tune sensitivity for Okay Nabu').click();
      await settle();

      expect(buttonByText(t('settings.voice.calibrationApply')).disabled).toBe(
        true,
      );
      expect(
        document.querySelector('.voice-calibration-steps li:nth-child(2)')
          .dataset.state,
      ).toBe('current');

      buttonByText(t('settings.voice.calibrationReset')).click();
      await settle();
      expect(desktopBridge.restartVoiceCalibration).toHaveBeenCalledOnce();
      expect(
        document.querySelector('.voice-calibration-steps li:first-child')
          .dataset.state,
      ).toBe('current');

      const discard = t('settings.voice.calibrationDiscard');
      buttonByText(discard).click();
      await waitForCondition(
        () => document.querySelector('.voice-calibration-panel') === null,
      );

      expect(desktopBridge.stopVoiceCalibration).toHaveBeenCalledOnce();
      expect(desktopBridge.updateVoiceConfig).not.toHaveBeenCalled();
      expect(slider(NABU).value).toBe('0.5');
    });

    it.each([
      ['running', 'unmount'],
      ['starting', 'unmount'],
      ['pushed', 'unmount'],
      ['running', 'hide'],
      ['starting', 'hide'],
    ])('ends a %s calibration on %s', async (stage, close) => {
      let resolveStart;
      const snapshot = voiceStatus({
        sequence: 2,
        calibration: calibration(),
      });
      desktopBridge.startVoiceCalibration.mockImplementation(
        () =>
          new Promise((resolve) => {
            resolveStart = resolve;
          }),
      );
      await mountPanel({
        status: stage === 'running' ? snapshot : voiceStatus(),
      });
      if (stage !== 'running') {
        buttonByLabel('Tune sensitivity for Okay Nabu').click();
        await settle();
        expect(slider(NABU).disabled).toBe(true);
        expect(switchByLabel('Enable wakeword listening').disabled).toBe(true);
      }
      if (stage === 'pushed') {
        // The Desktop starts calibration before the start call returns.
        owner.adopt(snapshot);
        await settle();
      }

      if (close === 'unmount') {
        await unmount(mountedComponent);
        mountedComponent = null;
      } else {
        panelProps.active = false;
        await settle();
      }
      if (stage === 'starting') {
        owner.status = snapshot;
        await settle();
      } else if (stage === 'pushed') {
        await settle();
        expect(owner.status).toMatchObject({ sequence: 3, calibration: null });
      }
      if (stage !== 'running') {
        resolveStart(snapshot);
        await settle();
      }

      expect(desktopBridge.stopVoiceCalibration).toHaveBeenCalledOnce();
    });

    it('keeps sensitivity unchanged when calibration cannot recommend a value', async () => {
      startWith(
        calibration({
          recommended_sensitivity: null,
          issue: 'insufficient_separation',
        }),
      );
      await mountPanel();
      buttonByLabel('Tune sensitivity for Okay Nabu').click();
      await settle();

      const panel = document.querySelector('.voice-calibration-panel');
      expect(panel.querySelector('.chip--success')).toBeNull();
      expect(panel.querySelector('details').open).toBe(false);
      expect(buttonByText(t('settings.voice.calibrationApply')).disabled).toBe(
        true,
      );
      buttonByText(t('settings.voice.calibrationDiscard')).click();
      await settle();

      expect(desktopBridge.updateVoiceConfig).not.toHaveBeenCalled();
      expect(document.querySelector('.voice-calibration-panel')).toBeNull();
      expect(slider(NABU).value).toBe('0.5');
    });
  });

  describe('models', () => {
    it('shows shared download progress after reopening and lets the user cancel', async () => {
      await mountPanel({
        status: voiceStatus({
          model_download: { model_id: JARVIS, completed: 100, total: 200 },
        }),
      });
      buttonByText(t('settings.voice.addWakeword')).click();
      await settle();
      expect(
        document
          .querySelector('[role="progressbar"]')
          .getAttribute('aria-valuenow'),
      ).toBe('50');
      buttonByText(t('common.cancel')).click();
      await settle();
      expect(desktopBridge.cancelWakewordModelDownload).toHaveBeenCalledOnce();
      owner.adopt({ ...owner.status, sequence: 2, model_download: null });
      await settle();
      expect(document.querySelector('[role="progressbar"]')).toBeNull();
      expect(desktopBridge.listWakewordModels).toHaveBeenCalledTimes(2);
    });

    it.each([false, true])(
      'adds from the searchable catalog only after a successful download (failure=%s)',
      async (failed) => {
        desktopBridge.listWakewordModels.mockResolvedValue(
          MODELS.map((model) => ({ ...model, installed: model.id !== JARVIS })),
        );
        await mountPanel();
        expect(phraseCard(JARVIS)).toBeNull();
        const before = owner.status;
        desktopBridge.addWakewordModel.mockImplementation(async (id) => {
          if (failed) throw new Error('wakeword_model_download_failed');
          desktopBridge.listWakewordModels.mockResolvedValue(MODELS);
          owner.adopt({
            ...owner.status,
            sequence: 2,
            selected_phrases: [...owner.status.selected_phrases, phrase(id)],
          });
          return { id, activated: false };
        });
        buttonByText(t('settings.voice.addWakeword')).click();
        await settle();
        const search = document.querySelector('input[type="search"]');
        search.value = 'jarvis';
        search.dispatchEvent(new Event('input', { bubbles: true }));
        await settle();
        expect(
          document.querySelectorAll('[data-catalog-model-id]'),
        ).toHaveLength(1);
        buttonByText(t('settings.voice.downloadAndAdd')).click();
        await waitForCondition(
          () => desktopBridge.addWakewordModel.mock.calls.length === 1,
        );
        await settle();
        expect(desktopBridge.addWakewordModel).toHaveBeenCalledWith(JARVIS);
        if (failed) {
          expect(owner.status).toEqual(before);
          expect(phraseCard(JARVIS)).toBeNull();
          expect(
            document.querySelector('[role="alert"]').textContent,
          ).toContain(t('settings.voice.error.modelDownloadFailed'));
        } else {
          expect(phraseCard(JARVIS)).not.toBeNull();
          expect(buttonByText(t('settings.voice.added')).disabled).toBe(true);
          document.querySelector('[aria-label="Close"]').click();
          await settle();
          phraseCard(JARVIS)
            .querySelector(
              '[aria-label="Remove Hey Jarvis from your wakewords"]',
            )
            .click();
          await settle();
          expect(phraseCard(JARVIS)).toBeNull();
          expect(desktopBridge.deleteWakewordModel).not.toHaveBeenCalled();
        }
      },
    );

    it('imports a TFLite model without activating it', async () => {
      const onToast = vi.fn();
      const importedModel = {
        id: 'custom/computer',
        label: 'Hey Computer',
        source: 'imported',
        format: 'tflite',
        removable: true,
        overlaps: [],
      };
      desktopBridge.importWakewordModel.mockResolvedValue({
        ...importedModel,
        activated: false,
      });
      desktopBridge.listWakewordModels
        .mockResolvedValueOnce(MODELS)
        .mockResolvedValue([...MODELS, importedModel]);
      await mountPanel({ onToast });
      owner.refresh.mockImplementation(async () => {
        const next = voiceStatus({
          sequence: 2,
          selected_phrases: [
            ...owner.status.selected_phrases,
            phrase(importedModel.id),
          ],
        });
        owner.adopt(next);
        return next;
      });

      const fileInput = document.body.querySelector('input[type="file"]');
      expect(fileInput.accept).toContain('.tflite');
      Object.defineProperty(fileInput, 'files', {
        configurable: true,
        value: [new File(['model'], 'hey_computer.tflite')],
      });
      fileInput.dispatchEvent(new Event('change', { bubbles: true }));
      await waitForCondition(() => onToast.mock.calls.length > 0);

      expect(desktopBridge.importWakewordModel).toHaveBeenCalledWith(
        'hey_computer.tflite',
        'bW9kZWw=',
      );
      expect(onToast).toHaveBeenCalledWith({
        title: t('settings.voice.importSuccessInactive'),
        variant: 'success',
      });
      expect(owner.refresh).toHaveBeenCalledOnce();
      expect(switchByLabel('Listen for Hey Computer')).not.toBeNull();
      expect(desktopBridge.updateVoiceConfig).not.toHaveBeenCalled();
    });

    it('stays quiet when the user declines the install in the Desktop', async () => {
      const onToast = vi.fn();
      desktopBridge.importWakewordModel.mockRejectedValueOnce(
        new Error('declined'),
      );
      await mountPanel({ onToast });
      const fileInput = document.body.querySelector('input[type="file"]');
      Object.defineProperty(fileInput, 'files', {
        configurable: true,
        value: [new File(['model'], 'hey_computer.tflite')],
      });

      fileInput.dispatchEvent(new Event('change', { bubbles: true }));
      await waitForCondition(
        () => desktopBridge.importWakewordModel.mock.calls.length === 1,
      );
      await settle();

      expect(onToast).not.toHaveBeenCalled();
    });

    it('rejects oversized model files before reading or bridging them', async () => {
      const onToast = vi.fn();
      await mountPanel({ onToast });
      const fileInput = document.body.querySelector('input[type="file"]');
      const file = new File(['model'], 'too_large.tflite');
      Object.defineProperty(file, 'size', { value: 20 * 1024 * 1024 + 1 });
      Object.defineProperty(fileInput, 'files', {
        configurable: true,
        value: [file],
      });

      fileInput.dispatchEvent(new Event('change', { bubbles: true }));
      await settle();

      expect(desktopBridge.importWakewordModel).not.toHaveBeenCalled();
      expect(onToast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: t('settings.voice.importTooLargeTitle'),
          variant: 'error',
        }),
      );
    });

    it('removes only an inactive imported model after confirmation', async () => {
      const customModel = {
        id: 'custom/computer',
        label: 'Hey Computer',
        source: 'imported',
        format: 'tflite',
        removable: true,
        overlaps: [],
      };
      desktopBridge.listWakewordModels.mockResolvedValue([
        ...MODELS,
        customModel,
      ]);
      await mountPanel();

      buttonByText(t('settings.voice.addWakeword')).click();
      await settle();
      // Only imported model files can be permanently deleted.
      const remove = t('settings.voice.removeModel');
      expect(
        [...document.querySelectorAll('button')].filter(
          (button) => button.textContent.trim() === remove,
        ),
      ).toHaveLength(1);
      buttonByText(remove).click();
      flushSync();
      const dialog = [...document.querySelectorAll('[role="dialog"]')].at(-1);
      expect(dialog.textContent).toContain('Hey Computer');
      buttonByText(t('common.delete')).click();
      await settle();

      expect(desktopBridge.deleteWakewordModel).toHaveBeenCalledWith(
        customModel.id,
      );
      expect(desktopBridge.updateVoiceConfig).not.toHaveBeenCalled();
    });
  });
});

// The English catalog has no entry for this label yet.
const retryLabel = () => t('settings.voice.retry');

function buttonByText(text) {
  return [...document.body.querySelectorAll('button')].find(
    (button) => button.textContent.trim() === text,
  );
}

function buttonByLabel(label) {
  return document.body.querySelector(`button[aria-label="${label}"]`);
}

function switchByLabel(label) {
  return document.body.querySelector(
    `button[role="switch"][aria-label="${label}"]`,
  );
}

function option(label) {
  return [...document.body.querySelectorAll('[role="option"]')].find(
    (element) =>
      element
        .querySelector('.dropdown-primitive__option-label')
        ?.textContent.trim() === label,
  );
}

async function choose(dropdownLabel, optionLabel) {
  buttonByLabel(dropdownLabel).click();
  flushSync();
  option(optionLabel).click();
  await settle();
}

function phraseCard(modelId) {
  return document.querySelector(
    `.voice-model-card[data-model-id="${modelId}"]`,
  );
}

function slider(modelId) {
  return document.getElementById(`voice-sensitivity-${modelId}`);
}

function setSlider(modelId, value) {
  const input = slider(modelId);
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.dispatchEvent(new Event('change', { bubbles: true }));
}

// Opens the Session picker (its id or trigger) and picks the Session titled so.
async function pickSession(trigger, title, search = '') {
  const button =
    typeof trigger === 'string' ? document.getElementById(trigger) : trigger;
  await waitForCondition(() => !button.disabled);
  button.click();
  flushSync();
  if (search) {
    const input = document.querySelector(
      'input[aria-label="' + t('sessionPicker.search') + '"]',
    );
    input.value = search;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    await settle();
    expect([...document.querySelectorAll('[role="option"]')]).toHaveLength(1);
  }
  await waitForCondition(() =>
    [...document.querySelectorAll('[role="option"]')].some((item) =>
      item.textContent.trim().startsWith(title),
    ),
  );
  [...document.querySelectorAll('[role="option"]')]
    .find((item) => item.textContent.trim().startsWith(title))
    .click();
  await settle();
}

async function settle() {
  await tick();
  await Promise.resolve();
  await Promise.resolve();
  flushSync();
}

async function waitForCondition(predicate) {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    flushSync();
    if (predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 0));
    await tick();
  }
  throw new Error('Condition was not met before timeout');
}

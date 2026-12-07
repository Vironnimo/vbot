import { describe, expect, it } from 'vitest';

import {
  ACTION_CHOICE_COMMAND,
  ACTION_CHOICE_LIVE_START,
  ACTION_CHOICE_LIVE_TOGGLE,
  buildVoiceConfigChanges,
  cloneVoiceConfig,
  liveWakePhrases,
  overlappingPhraseConflicts,
  rebaseVoiceConfig,
  voiceActionChoice,
  voiceActionForChoice,
  voiceConfigFromStatus,
} from '../wakewordSettings.js';

const NABU = 'builtin/okay_nabu';
const HEY_NABU = 'builtin/hey_nabu';
const JARVIS = 'builtin/hey_jarvis';
const DEFAULT_COMMAND = {
  type: 'command',
  agent_id: null,
  session_behavior: null,
  session_id: null,
};

function phrase(modelId, overrides = {}) {
  return {
    model_id: modelId,
    label: modelId,
    sensitivity: 0.5,
    action: DEFAULT_COMMAND,
    effective: {
      type: 'command',
      agent_id: 'main',
      session_behavior: 'active',
    },
    problem: null,
    ...overrides,
  };
}

function status(overrides = {}) {
  return {
    enabled: true,
    state: 'listening',
    sequence: 1,
    echo_cancellation: { enabled: true, state: 'active' },
    default_agent_id: 'main',
    default_session_behavior: 'active',
    phrases: [phrase(NABU), phrase(HEY_NABU, { sensitivity: 0.7 })],
    ...overrides,
  };
}

describe('voiceConfigFromStatus', () => {
  it('projects the editable configuration out of a snapshot', () => {
    const config = voiceConfigFromStatus(
      status({
        default_session_behavior: 'fixed',
        default_session_id: 'ses-default',
        phrases: [
          phrase(NABU, {
            action: {
              type: 'command',
              agent_id: 'writer',
              session_behavior: 'fixed',
              session_id: 'ses-writer',
            },
          }),
          phrase(JARVIS, {
            sensitivity: null,
            action: { type: 'live_voice', mode: 'start' },
          }),
        ],
      }),
    );

    expect(config).toEqual({
      active_model_ids: [NABU, JARVIS],
      selected_model_ids: [NABU, JARVIS],
      model_sensitivities: { [NABU]: 0.5 },
      default_agent_id: 'main',
      default_session_behavior: 'fixed',
      default_session_id: 'ses-default',
      phrase_actions: {
        [NABU]: {
          type: 'command',
          agent_id: 'writer',
          session_behavior: 'fixed',
          session_id: 'ses-writer',
        },
        [JARVIS]: { type: 'live_voice', mode: 'start' },
      },
    });
  });

  it('reads a missing snapshot as an empty configuration', () => {
    expect(voiceConfigFromStatus(null)).toEqual({
      active_model_ids: [],
      selected_model_ids: [],
      model_sensitivities: {},
      default_agent_id: null,
      default_session_behavior: 'active',
      default_session_id: null,
      phrase_actions: {},
    });
  });

  it('isolates the copy from the source', () => {
    const config = voiceConfigFromStatus(status());
    const copy = cloneVoiceConfig(config);

    copy.active_model_ids.pop();
    copy.model_sensitivities[NABU] = 0.9;
    copy.phrase_actions[NABU].agent_id = 'writer';

    expect(config.active_model_ids).toEqual([NABU, HEY_NABU]);
    expect(config.model_sensitivities[NABU]).toBe(0.5);
    expect(config.phrase_actions[NABU]).toEqual(DEFAULT_COMMAND);
  });
});

describe('buildVoiceConfigChanges', () => {
  it('sends only the changed values and phrases', () => {
    const baseline = voiceConfigFromStatus(
      status({
        phrases: [
          phrase(NABU, {
            action: { type: 'live_voice', mode: 'toggle' },
          }),
          phrase(HEY_NABU, {
            action: {
              type: 'command',
              agent_id: 'writer',
              session_behavior: null,
            },
          }),
        ],
      }),
    );
    const draft = cloneVoiceConfig(baseline);
    expect(buildVoiceConfigChanges(draft, baseline)).toEqual({});

    draft.active_model_ids = [NABU, HEY_NABU, JARVIS];
    draft.model_sensitivities[HEY_NABU] = 0.8;
    draft.model_sensitivities[JARVIS] = 0.6;
    draft.default_agent_id = 'writer';
    draft.default_session_behavior = 'new';
    // Back to the default command: removes the stored action.
    draft.phrase_actions[NABU] = DEFAULT_COMMAND;
    // Only the Session override is left.
    draft.phrase_actions[HEY_NABU] = {
      type: 'command',
      agent_id: null,
      session_behavior: 'new',
    };
    draft.phrase_actions[JARVIS] = { type: 'live_voice', mode: 'start' };

    expect(buildVoiceConfigChanges(draft, baseline)).toEqual({
      active_model_ids: [NABU, HEY_NABU, JARVIS],
      model_sensitivities: { [HEY_NABU]: 0.8, [JARVIS]: 0.6 },
      default_agent_id: 'writer',
      default_session_behavior: 'new',
      phrase_actions: {
        [NABU]: null,
        [HEY_NABU]: { type: 'command', session_behavior: 'new' },
        [JARVIS]: { type: 'live_voice', mode: 'start' },
      },
    });
  });

  it('sends a Session behavior together with its fixed Session', () => {
    const baseline = voiceConfigFromStatus(status());
    const fixed = cloneVoiceConfig(baseline);
    fixed.default_session_behavior = 'fixed';
    fixed.default_session_id = 'ses-default';
    fixed.phrase_actions[NABU] = {
      type: 'command',
      agent_id: null,
      session_behavior: 'fixed',
      session_id: 'ses-nabu',
    };
    // A fixed behavior without its Session is no choice.
    fixed.phrase_actions[HEY_NABU] = {
      type: 'command',
      agent_id: null,
      session_behavior: 'fixed',
      session_id: null,
    };

    expect(buildVoiceConfigChanges(fixed, baseline)).toEqual({
      default_session_behavior: 'fixed',
      default_session_id: 'ses-default',
      phrase_actions: {
        [NABU]: {
          type: 'command',
          session_behavior: 'fixed',
          session_id: 'ses-nabu',
        },
      },
    });

    const otherSession = cloneVoiceConfig(fixed);
    otherSession.default_session_id = 'ses-other';
    expect(buildVoiceConfigChanges(otherSession, fixed)).toEqual({
      default_session_behavior: 'fixed',
      default_session_id: 'ses-other',
    });

    // Leaving the fixed Session sends only the behavior; the Desktop drops
    // the id, and a Desktop without fixed Sessions never sees the key.
    const left = cloneVoiceConfig(fixed);
    left.default_session_behavior = 'new';
    left.default_session_id = null;
    expect(buildVoiceConfigChanges(left, fixed)).toEqual({
      default_session_behavior: 'new',
    });
  });

  it('treats a missing action and the default command as the same', () => {
    const baseline = voiceConfigFromStatus(status());
    const draft = cloneVoiceConfig(baseline);
    draft.active_model_ids = [NABU, HEY_NABU, JARVIS];
    draft.phrase_actions[JARVIS] = DEFAULT_COMMAND;

    expect(buildVoiceConfigChanges(draft, baseline)).toEqual({
      active_model_ids: [NABU, HEY_NABU, JARVIS],
    });
  });

  it('compares phrase actions by what they do', () => {
    const baseline = voiceConfigFromStatus(
      status({
        phrases: [
          phrase(NABU),
          phrase(HEY_NABU, { action: { type: 'live_voice', mode: 'toggle' } }),
        ],
      }),
    );
    const draft = cloneVoiceConfig(baseline);
    // An empty Agent override is the default command the phrase already has.
    draft.phrase_actions[NABU] = { type: 'command', agent_id: '' };
    draft.phrase_actions[HEY_NABU] = { type: 'live_voice', mode: 'start' };

    expect(buildVoiceConfigChanges(draft, baseline)).toEqual({
      phrase_actions: { [HEY_NABU]: { type: 'live_voice', mode: 'start' } },
    });
  });
});

describe('rebaseVoiceConfig', () => {
  it('keeps unsaved edits and takes everything else from the newer snapshot', () => {
    const previous = voiceConfigFromStatus(status());
    const draft = cloneVoiceConfig(previous);
    draft.model_sensitivities[NABU] = 0.9;
    draft.phrase_actions[HEY_NABU] = { type: 'live_voice', mode: 'start' };
    draft.default_session_behavior = 'fixed';
    draft.default_session_id = 'ses-draft';

    const next = voiceConfigFromStatus(
      status({
        default_agent_id: 'writer',
        default_session_behavior: 'new',
        phrases: [
          phrase(NABU, { sensitivity: 0.3 }),
          phrase(HEY_NABU, { sensitivity: 0.4 }),
        ],
      }),
    );

    expect(rebaseVoiceConfig(draft, previous, next)).toEqual({
      ...next,
      // Behavior and Session id stay together as the unsaved choice.
      default_session_behavior: 'fixed',
      default_session_id: 'ses-draft',
      model_sensitivities: { [NABU]: 0.9, [HEY_NABU]: 0.4 },
      phrase_actions: {
        [NABU]: DEFAULT_COMMAND,
        [HEY_NABU]: { type: 'live_voice', mode: 'start' },
      },
    });
  });

  it('drops entries of phrases the newer snapshot no longer has', () => {
    const previous = voiceConfigFromStatus(status());
    const next = voiceConfigFromStatus(status({ phrases: [phrase(NABU)] }));

    const rebased = rebaseVoiceConfig(
      cloneVoiceConfig(previous),
      previous,
      next,
    );

    expect(rebased.active_model_ids).toEqual([NABU]);
    expect(rebased.model_sensitivities).toEqual({ [NABU]: 0.5 });
    expect(rebased.phrase_actions).toEqual({ [NABU]: DEFAULT_COMMAND });
  });
});

describe('phrase actions', () => {
  it('maps actions to select values and back', () => {
    const override = {
      type: 'command',
      agent_id: 'writer',
      session_behavior: 'new',
      session_id: null,
    };
    expect(voiceActionChoice(undefined)).toBe(ACTION_CHOICE_COMMAND);
    expect(voiceActionChoice(override)).toBe(ACTION_CHOICE_COMMAND);
    expect(voiceActionChoice({ type: 'live_voice', mode: 'start' })).toBe(
      ACTION_CHOICE_LIVE_START,
    );
    expect(voiceActionChoice({ type: 'live_voice', mode: 'toggle' })).toBe(
      ACTION_CHOICE_LIVE_TOGGLE,
    );

    expect(voiceActionForChoice(ACTION_CHOICE_LIVE_START, override)).toEqual({
      type: 'live_voice',
      mode: 'start',
    });
    expect(voiceActionForChoice(ACTION_CHOICE_LIVE_TOGGLE, override)).toEqual({
      type: 'live_voice',
      mode: 'toggle',
    });
    // Choosing "command" again keeps the command's overrides.
    expect(voiceActionForChoice(ACTION_CHOICE_COMMAND, override)).toEqual(
      override,
    );
    expect(
      voiceActionForChoice(ACTION_CHOICE_COMMAND, {
        type: 'live_voice',
        mode: 'start',
      }),
    ).toEqual(DEFAULT_COMMAND);
  });
});

describe('overlappingPhraseConflicts', () => {
  const models = [
    { id: NABU, overlaps: [HEY_NABU] },
    { id: HEY_NABU, overlaps: [] },
    { id: JARVIS, overlaps: [] },
  ];

  it('flags overlapping active phrases that do different things', () => {
    const config = voiceConfigFromStatus(
      status({
        phrases: [
          phrase(NABU),
          phrase(HEY_NABU, { action: { type: 'live_voice', mode: 'toggle' } }),
          phrase(JARVIS, { action: { type: 'live_voice', mode: 'start' } }),
        ],
      }),
    );

    const conflicts = overlappingPhraseConflicts(config, models);

    expect(Object.fromEntries(conflicts)).toEqual({
      [NABU]: [HEY_NABU],
      [HEY_NABU]: [NABU],
    });
  });

  it.each([
    [
      'overlapping phrases with the same effective action',
      [
        phrase(NABU),
        // The explicit defaults do the same as no override.
        phrase(HEY_NABU, {
          action: {
            type: 'command',
            agent_id: 'main',
            session_behavior: 'active',
          },
        }),
      ],
    ],
    ['an inactive overlapping phrase', [phrase(NABU)]],
  ])('accepts %s', (_label, phrases) => {
    const config = voiceConfigFromStatus(
      status({ default_agent_id: 'main', phrases }),
    );

    expect(overlappingPhraseConflicts(config, models).size).toBe(0);
  });
});

describe('liveWakePhrases', () => {
  const command = {
    type: 'command',
    agent_id: 'main',
    session_behavior: 'active',
  };

  it('lists the command phrases, including those with a problem', () => {
    expect(
      liveWakePhrases(
        status({
          phrases: [
            phrase(NABU, { label: 'Okay Nabu', effective: command }),
            phrase(JARVIS, {
              label: 'Hey Jarvis',
              effective: { type: 'live_voice', mode: 'toggle' },
            }),
            phrase(HEY_NABU, {
              label: 'Hey Nabu',
              effective: command,
              problem: 'speech_to_text_unconfigured',
            }),
          ],
        }),
      ),
    ).toEqual(['Okay Nabu', 'Hey Nabu']);
  });

  it('lists the phrases whenever Voice is enabled, whatever its state', () => {
    const phrases = [phrase(NABU, { label: 'Okay Nabu', effective: command })];
    expect(liveWakePhrases(null)).toEqual([]);
    expect(liveWakePhrases(status({ enabled: false, phrases }))).toEqual([]);
    for (const state of ['off', 'starting', 'microphone_disconnected', 'error'])
      expect(
        liveWakePhrases(
          status({ state, error_code: 'engine_start_failed', phrases }),
        ),
      ).toEqual(['Okay Nabu']);
  });

  it('cleans, shortens, deduplicates and bounds the labels', () => {
    const long = 'x'.repeat(70);
    const phrases = [
      phrase('a', { label: ' Okay​  Nabu\n', effective: command }),
      phrase('b', { label: 'OKAY NABU', effective: command }),
      phrase('c', { label: '\u0007', effective: command }),
      phrase('d', { label: long, effective: command }),
      ...Array.from({ length: 10 }, (_, index) =>
        phrase(`m${index}`, { label: `Phrase ${index}`, effective: command }),
      ),
    ];

    const result = liveWakePhrases(status({ phrases }));

    expect(result).toHaveLength(8);
    expect(result[0]).toBe('Okay Nabu');
    expect(result[1]).toBe('x'.repeat(60));
    expect(result.slice(2)).toEqual([
      'Phrase 0',
      'Phrase 1',
      'Phrase 2',
      'Phrase 3',
      'Phrase 4',
      'Phrase 5',
    ]);
  });
});

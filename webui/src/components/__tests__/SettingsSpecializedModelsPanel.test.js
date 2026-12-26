// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync } from 'svelte';

import { t } from '../../lib/i18n.js';
import { createAutosaveCoordinator } from '../../lib/autosave.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import {
  api,
  button,
  cleanupSpecializedModelsHarness,
  deferred,
  mountPanel,
  optionLabels,
  resetSpecializedModelsHarness,
  selectTarget,
  settle,
  targetsFor,
  unmountPanel,
  waitForCondition,
} from './SettingsSpecializedModelsPanel.support.js';

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

// Settings props whose onCommit feeds the saved response back, as the host does.
function committingProps(initial) {
  const props = reactiveProps(initial);
  props.onCommit = (settings) => {
    props.settings = settings;
  };
  return props;
}

function echoSavedModelTasks() {
  api.updateTaskModelSettings.mockImplementation(async (model_tasks) => ({
    model_tasks,
  }));
}

describe('SettingsSpecializedModelsPanel', () => {
  beforeEach(() => {
    resetSpecializedModelsHarness();
  });

  afterEach(async () => {
    await cleanupSpecializedModelsHarness();
  });

  it.each(['success', 'failure'])(
    'ignores a target catalog %s after leaving the panel',
    async (outcome) => {
      const catalog = deferred();
      api.listTaskModelTargets.mockReturnValueOnce(catalog.promise);
      const onError = vi.fn();
      mountPanel({
        taskTypes: ['decision'],
        settings: { model_tasks: { decision: { target: 'test/decision' } } },
        onError,
      });
      expect(api.listTaskModelTargets).toHaveBeenCalledWith('decision');
      await unmountPanel();
      onError.mockClear();

      catalog.resolve(
        outcome === 'success'
          ? { targets: [] }
          : Promise.reject(new Error('catalog unavailable')),
      );
      await settle();

      expect(api.getTaskModelOptions).not.toHaveBeenCalled();
      expect(onError).not.toHaveBeenCalled();
    },
  );

  it('keeps incomplete JSON input across a target catalog refresh', async () => {
    const target = 'test/image';
    targetsFor('image_generation', [
      { id: target, label: 'Image', facts: { zdr: true } },
    ]);
    api.getTaskModelOptions.mockResolvedValue({
      fields: [{ name: 'layout', type: 'json' }],
    });
    const props = reactiveProps({
      taskTypes: ['image_generation'],
      settings: { model_tasks: { image_generation: { target } } },
      modelsRefreshToken: 0,
    });
    mountPanel(props);
    const field = () => document.querySelector('.text-area--code');
    await waitForCondition(field);
    field().value = '[{"text":';
    field().dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(field().getAttribute('aria-invalid')).toBe('true');

    const picker = document.getElementById(
      'settings-specialized-image_generation',
    );
    document.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }),
    );
    picker.focus();
    const hint = () =>
      document.querySelector('#app-tooltip[data-floating-open="true"]')
        ?.textContent ?? '';
    expect(hint()).toContain(t('models.zdr'));
    targetsFor('image_generation', [{ id: target, label: 'Image' }]);
    props.modelsRefreshToken += 1;
    flushSync();
    expect(hint()).not.toContain(t('models.zdr'));
    await waitForCondition(
      () => api.getTaskModelOptions.mock.calls.length === 2,
    );
    await settle();
    expect(field().value).toBe('[{"text":');
    expect(field().getAttribute('aria-invalid')).toBe('true');
  });

  it('preserves exact option numbers and resets only one route at a time', async () => {
    const target = 'test/image';
    const backup = 'test/backup';
    targetsFor('image_generation', [
      { id: target, label: 'Image' },
      { id: backup, label: 'Backup' },
    ]);
    api.getTaskModelOptions.mockResolvedValue({
      fields: [
        { name: 'seed', type: 'number', step: 1 },
        { name: 'extra', type: 'json' },
      ],
    });
    echoSavedModelTasks();
    const coordinator = createAutosaveCoordinator();
    const fallback = {
      target: backup,
      options: { extra: { version: 2 }, seed: 17 },
    };
    mountPanel(
      committingProps({
        taskTypes: ['image_generation'],
        settings: {
          model_tasks: {
            image_generation: {
              target,
              options: { seed: 42 },
              fallbacks: [fallback],
            },
          },
        },
      }),
      coordinator,
    );
    const seed = () =>
      document.getElementById('task-model-image_generation-seed');
    await waitForCondition(
      () =>
        seed() && document.querySelectorAll('.text-area--code').length === 2,
    );
    const extra = document.querySelectorAll('.text-area--code')[1];
    function edit(field, text) {
      field.value = text;
      field.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      expect(field.value).toBe(text);
    }
    edit(seed(), '900719925474099');
    expect(coordinator.hasPending()).toBe(true);
    const badInput = vi
      .spyOn(seed().validity, 'badInput', 'get')
      .mockReturnValue(true);
    edit(seed(), '');
    badInput.mockRestore();
    expect(seed().getAttribute('aria-invalid')).toBe('true');
    expect(document.body.textContent).toContain(
      t('settings.specializedModels.numberSyntax'),
    );
    expect(coordinator.hasPending()).toBe(false);
    for (const rounded of ['9007199254740993', '9007199254740990.9']) {
      edit(seed(), rounded);
      expect(seed().getAttribute('aria-invalid')).toBe('true');
      expect(document.body.textContent).toContain(
        t('settings.specializedModels.numberInvalid'),
      );
      expect(coordinator.hasPending()).toBe(false);
    }
    edit(extra, '');
    expect(coordinator.hasPending()).toBe(true);
    edit(extra, '{"seed":-9007199254740993}');
    expect(extra.getAttribute('aria-invalid')).toBe('true');
    await expect(coordinator.flushPending()).resolves.toBe(true);
    expect(api.updateTaskModelSettings).not.toHaveBeenCalled();
    expect(button('Save')).toBeUndefined();
    edit(seed(), '9007199254740994');
    await expect(coordinator.flushPending()).resolves.toBe(true);
    flushSync();
    expect(
      api.updateTaskModelSettings.mock.calls[0][0].image_generation,
    ).toEqual({
      target,
      options: { seed: 9007199254740994 },
      fallbacks: [fallback],
    });
    const [resetPrimary, resetFallback] = document.querySelectorAll(
      '.s-task-model-reset',
    );
    resetPrimary.click();
    flushSync();
    expect(extra.value).toBe('{"seed":-9007199254740993}');
    expect(extra.getAttribute('aria-invalid')).toBe('true');
    resetFallback.click();
    flushSync();
    expect(extra.value).toBe('');
    expect(extra.getAttribute('aria-invalid')).toBe('false');
  });

  it('shows the saved JSON when a conflict replaces the binding', async () => {
    const target = 'test/image';
    const image = (text) => ({ target, options: { layout: [{ text }] } });
    const settings = (text) => ({
      model_tasks: { image_generation: image(text) },
    });
    targetsFor('image_generation', [{ id: target, label: 'Image' }]);
    api.getTaskModelOptions.mockResolvedValue({
      fields: [{ name: 'layout', type: 'json' }],
    });
    api.updateTaskModelSettings.mockRejectedValueOnce(
      Object.assign(new Error('concurrent write'), {
        code: 'settings_conflict',
      }),
    );
    api.getSettings.mockResolvedValue(settings('saved elsewhere'));
    const props = committingProps({
      taskTypes: ['image_generation'],
      settings: settings('initial'),
    });
    mountPanel(props);
    const field = () => document.querySelector('.text-area--code');
    await waitForCondition(field);
    field().value = '[{"text":"draft"}]';
    field().dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    button('Save').click();
    await waitForCondition(() => api.getSettings.mock.calls.length === 1);
    await settle();

    expect(props.settings).toEqual(settings('saved elsewhere'));
    expect(JSON.parse(field().value)).toEqual([{ text: 'saved elsewhere' }]);
  });

  it('adds, edits, reorders and removes fallbacks while preserving each model options', async () => {
    const primary = 'test/primary::test:key';
    const backup = 'test/backup::test:key';
    const last = 'test/last::key';
    targetsFor('text_to_speech', [
      { id: 'test/primary::key', label: 'Primary' },
      { id: 'test/backup::key', label: 'Backup' },
      { id: last, label: 'Last' },
    ]);
    api.getTaskModelOptions.mockResolvedValue({
      fields: [{ name: 'voice', type: 'text', label: 'Voice' }],
    });
    echoSavedModelTasks();
    const props = committingProps({
      taskTypes: ['text_to_speech'],
      settings: {
        model_tasks: {
          text_to_speech: {
            target: primary,
            options: { voice: 'first' },
            fallbacks: [{ target: backup, options: { voice: 'second' } }],
          },
        },
      },
    });
    mountPanel(props);
    await waitForCondition(() =>
      document.getElementById(
        `task-model-text_to_speech::fallback::${backup}-voice`,
      ),
    );
    expect(api.updateTaskModelSettings).not.toHaveBeenCalled();
    document.getElementById('settings-specialized-text_to_speech').click();
    flushSync();
    expect(optionLabels()).toEqual([
      'Not configured',
      'Primary',
      'Backup',
      'Last',
    ]);
    document.querySelectorAll('[role="option"]')[1].click();
    await settle();
    expect(button('Save')).toBeUndefined();
    document.getElementById('settings-fallback-text_to_speech').click();
    flushSync();
    expect(optionLabels()).toEqual(['Last']);
    document.querySelector('[role="option"]').click();
    await waitForCondition(() =>
      document.getElementById(
        `task-model-text_to_speech::fallback::${last}-voice`,
      ),
    );
    const input = document.getElementById(
      `task-model-text_to_speech::fallback::${last}-voice`,
    );
    input.value = 'third';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    const row = [...document.querySelectorAll('[data-sortable-key]')].find(
      (element) => element.dataset.sortableKey === last,
    );
    row.dispatchEvent(
      new KeyboardEvent('keydown', {
        key: 'ArrowUp',
        altKey: true,
        bubbles: true,
      }),
    );
    await settle();
    button('Save').click();
    await waitForCondition(
      () => api.updateTaskModelSettings.mock.calls.length === 1,
    );
    expect(api.updateTaskModelSettings.mock.calls[0][0].text_to_speech).toEqual(
      {
        target: primary,
        options: { voice: 'first' },
        fallbacks: [
          { target: last, options: { voice: 'third' } },
          { target: backup, options: { voice: 'second' } },
        ],
      },
    );
    await settle();
    document.querySelector('[aria-label="Remove fallback Backup"]').click();
    flushSync();
    button('Save').click();
    await waitForCondition(
      () => api.updateTaskModelSettings.mock.calls.length === 2,
    );
    expect(
      api.updateTaskModelSettings.mock.calls[1][0].text_to_speech.fallbacks,
    ).toEqual([{ target: last, options: { voice: 'third' } }]);

    await settle();
    selectTarget('text_to_speech', 'Last');
    button('Save').click();
    await waitForCondition(
      () => api.updateTaskModelSettings.mock.calls.length === 3,
    );
    expect(api.updateTaskModelSettings.mock.calls[2][0].text_to_speech).toEqual(
      { target: last, options: { voice: 'third' }, fallbacks: [] },
    );
  });

  it('waits for a new fallback schema until retry or removal', async () => {
    const task = 'text_to_speech';
    const primary = 'test/primary::key';
    const backup = 'test/backup::key';
    const coordinator = createAutosaveCoordinator();
    targetsFor(task, [
      { id: primary, label: 'Primary' },
      { id: backup, label: 'Backup' },
    ]);
    echoSavedModelTasks();
    mountPanel(
      committingProps({
        taskTypes: [task],
        settings: {
          model_tasks: { [task]: { target: primary } },
        },
      }),
      coordinator,
    );
    await settle();

    function addBackup() {
      api.getTaskModelOptions.mockRejectedValueOnce(new Error('offline'));
      document.getElementById('settings-fallback-text_to_speech').click();
      flushSync();
      document.querySelector('[role="option"]').click();
      flushSync();
    }

    addBackup();
    await expect(coordinator.flushPending()).resolves.toBe(false);
    await settle();
    expect(api.updateTaskModelSettings).not.toHaveBeenCalled();
    document.querySelector('[aria-label="Remove fallback Backup"]').click();
    await settle();
    expect(coordinator.hasPending()).toBe(false);

    addBackup();
    await settle();
    button(t('common.retry')).click();
    await expect(coordinator.flushPending()).resolves.toBe(true);
    expect(
      api.updateTaskModelSettings.mock.calls[0][0][task].fallbacks,
    ).toEqual([{ target: backup, options: {} }]);
  });

  it('updates known Decision Model facts when the selection changes', async () => {
    const clef = 'ollama-cloud/clef:27b::api-key';
    const luna = 'openai/gpt-6-luna::api-key';
    targetsFor('decision', [
      {
        id: clef,
        label: 'Clef 27B',
        facts: {
          question_types: ['yes_no', 'choice', 'score'],
          max_input_tokens: 65_536,
          max_questions: 64,
          max_choices: 255,
          max_levels: 10,
          input_price_per_million: 0.24,
        },
      },
      { id: luna, label: 'GPT-6 Luna', facts: { max_questions: 400 } },
    ]);
    mountPanel({
      taskTypes: ['decision'],
      settings: { model_tasks: { decision: { target: clef, options: {} } } },
    });
    const facts = () => document.querySelector('[data-decision-target-facts]');
    await waitForCondition(() => facts());

    expect(facts().textContent).toContain('65,536');
    expect(facts().textContent).toContain('$0.24');
    expect(api.updateTaskModelSettings).not.toHaveBeenCalled();

    selectTarget('decision', 'GPT-6 Luna');
    await settle();
    expect(facts().textContent).toContain('400');
    expect(facts().textContent).not.toContain('65,536');
    expect(facts().textContent).not.toContain('$');

    selectTarget('decision', 'Not configured');
    await settle();
    expect(facts()).toBeNull();
  });

  it.each([
    ['speech_to_text', 'text_embedding'],
    ['text_embedding', 'image_generation'],
    ['image_generation', 'speech_to_text'],
    ['decision', 'text_to_speech'],
  ])(
    'keeps %s edits isolated when another page updates %s',
    async (taskType, otherTask) => {
      const binding = {
        target: 'test/owned',
        options: { stale_option: 'remove-me' },
      };
      const otherBinding = { target: 'test/other-before', options: {} };
      const props = committingProps({
        taskTypes: [taskType],
        settings: {
          model_tasks: { [taskType]: binding, [otherTask]: otherBinding },
        },
      });
      mountPanel(props);
      await waitForCondition(
        () => button('Reset options') && !button('Reset options').disabled,
      );
      expect(api.listTaskModelTargets.mock.calls.map(([task]) => task)).toEqual(
        [taskType],
      );
      expect(
        document.getElementById('settings-specialized-' + otherTask),
      ).toBeNull();
      if (taskType !== 'speech_to_text')
        expect(api.getLocalSpeechMemory).not.toHaveBeenCalled();

      button('Reset options').click();
      flushSync();
      // An independent page publishes its result while this page has a draft.
      const changedOtherBinding = {
        target: 'test/other-after',
        options: { temperature: 0.4 },
      };
      props.settings = {
        model_tasks: {
          [taskType]: binding,
          [otherTask]: changedOtherBinding,
        },
      };
      api.updateTaskModelSettings.mockResolvedValue({
        model_tasks: {
          [taskType]: { ...binding, options: {} },
          [otherTask]: changedOtherBinding,
        },
      });
      flushSync();
      button('Save').click();
      await waitForCondition(
        () => api.updateTaskModelSettings.mock.calls.length === 1,
      );
      expect(api.updateTaskModelSettings.mock.calls[0][0]).toEqual({
        [taskType]: { target: binding.target, options: {} },
      });
      expect(props.settings.model_tasks[otherTask]).toEqual(
        changedOtherBinding,
      );
      expect(button('Reset options')).toBeUndefined();
    },
  );

  describe('when the bindings changed elsewhere since they were read', () => {
    const listener = { target: 'test/stt-a', options: {} };
    const voice = { target: 'test/tts-a', options: { voice: 'a' } };
    const edited = { target: 'test/tts-c', options: {} };
    const newerListener = { target: 'test/stt-b', options: {} };
    const newerVoice = { target: voice.target, options: { voice: 'b' } };

    it.each([
      {
        scenario: 'retries the edit over the newer bindings',
        saved: { speech_to_text: newerListener, text_to_speech: voice },
        retried: true,
        shown: ['Listener B', 'Voice C'],
      },
      {
        // The draft's target with the other side's options would be invalid.
        scenario: 'keeps a binding changed on both sides as saved, as a whole',
        saved: { speech_to_text: listener, text_to_speech: newerVoice },
        retried: false,
        shown: ['Listener A', 'Voice A'],
      },
    ])('$scenario', async ({ saved, retried, shown }) => {
      const targets = {
        speech_to_text: [
          { id: listener.target, label: 'Listener A' },
          { id: newerListener.target, label: 'Listener B' },
        ],
        text_to_speech: [
          { id: voice.target, label: 'Voice A' },
          { id: edited.target, label: 'Voice C' },
        ],
      };
      api.listTaskModelTargets.mockImplementation(async (taskType) => ({
        targets: targets[taskType],
      }));
      api.getSettings.mockResolvedValue({ model_tasks: saved });
      api.updateTaskModelSettings
        .mockRejectedValueOnce(
          Object.assign(new Error('Settings changed since they were read'), {
            code: 'settings_conflict',
          }),
        )
        .mockImplementation(async (model_tasks) => ({
          model_tasks: { ...saved, ...model_tasks },
        }));
      const onError = vi.fn();
      const props = committingProps({
        taskTypes: ['speech_to_text', 'text_to_speech'],
        settings: {
          model_tasks: { speech_to_text: listener, text_to_speech: voice },
        },
        onError,
      });
      mountPanel(props);
      await waitForCondition(
        () =>
          !document.getElementById('settings-specialized-text_to_speech')
            ?.disabled,
      );

      selectTarget('text_to_speech', 'Voice C');
      button('Save').click();
      await waitForCondition(() => api.getSettings.mock.calls.length === 1);
      await settle();

      const writes = api.updateTaskModelSettings.mock.calls;
      // Only the edited binding is written, based on the values it was read from.
      expect(writes[0]).toEqual([
        { text_to_speech: edited },
        { base: { speech_to_text: listener, text_to_speech: voice } },
      ]);
      expect(writes.slice(1)).toEqual(
        retried ? [[{ text_to_speech: edited }, { base: saved }]] : [],
      );
      expect(props.settings.model_tasks).toEqual(
        retried ? { ...saved, text_to_speech: edited } : saved,
      );
      expect(
        ['speech_to_text', 'text_to_speech'].map((taskType) =>
          document
            .getElementById(`settings-specialized-${taskType}`)
            .textContent.trim(),
        ),
      ).toEqual(shown);
      expect(onError.mock.calls.at(-1)).toEqual([
        retried ? '' : t('settings.saveConflict'),
      ]);
    });
  });

  it('loads every task type including image understanding, reports a failed load, and reloads on modelsRefreshToken', async () => {
    api.listTaskModelTargets.mockRejectedValueOnce(
      new Error('targets offline'),
    );
    const props = reactiveProps({
      settings: {},
      modelsRefreshToken: 0,
    });
    mountPanel(props);
    await waitForCondition(() =>
      api.listTaskModelTargets.mock.calls.some(
        ([taskType]) => taskType === 'image_understanding',
      ),
    );
    expect(
      document.querySelector('#settings-specialized-image_understanding'),
    ).toBeTruthy();
    await waitForCondition(() => button(t('common.retry')));
    expect(document.querySelector('[role="alert"]').textContent).toContain(
      'targets offline',
    );
    const before = api.listTaskModelTargets.mock.calls.length;

    // The form is idle, so the queued reload runs immediately.
    props.modelsRefreshToken = 1;
    flushSync();
    await waitForCondition(
      () => api.listTaskModelTargets.mock.calls.length > before,
    );
    expect(button(t('common.retry'))).toBeUndefined();
  });

  it.each([
    ['speech_to_text', 'targets'],
    ['text_to_speech', 'targets'],
    ['speech_to_text', 'options'],
    ['text_to_speech', 'options'],
  ])('isolates and retries only failed %s %s reads', async (failed, part) => {
    const tasks = ['speech_to_text', 'text_to_speech'];
    const healthy = tasks.find((task) => task !== failed);
    let offline = true;
    api.listTaskModelTargets.mockImplementation(async (task) => {
      if (task === failed && part === 'targets' && offline)
        throw new Error('test-failure');
      return { targets: [{ id: `test/${task}`, label: `Target ${task}` }] };
    });
    api.getTaskModelOptions.mockImplementation(async (task) => {
      if (task === failed && part === 'options' && offline)
        throw new Error('test-failure');
      return { fields: [{ name: 'setting', type: 'text' }] };
    });
    mountPanel({
      taskTypes: tasks,
      settings: {
        model_tasks: Object.fromEntries(
          tasks.map((task) => [task, { target: `test/${task}` }]),
        ),
      },
    });
    await settle();
    const checkLoaded = (task) => {
      expect(
        document.getElementById(`settings-specialized-${task}`).textContent,
      ).toContain(`Target ${task}`);
      expect(
        document.getElementById(`task-model-${task}-setting`),
      ).toBeTruthy();
    };
    checkLoaded(healthy);
    expect(document.querySelector('[role="alert"]').textContent).toContain(
      'test-failure',
    );
    api.listTaskModelTargets.mockClear();
    api.getTaskModelOptions.mockClear();
    offline = false;
    button(t('common.retry')).click();
    await settle();
    expect(api.listTaskModelTargets.mock.calls).toEqual(
      part === 'targets' ? [[failed]] : [],
    );
    expect(api.getTaskModelOptions.mock.calls).toEqual(
      part === 'options' ? [[failed, `test/${failed}`]] : [],
    );
    checkLoaded(failed);
    expect(button(t('common.retry'))).toBeUndefined();
  });

  it('renders every task-model target picker as searchable and filters by target id', async () => {
    api.listTaskModelTargets.mockResolvedValue({
      targets: [
        {
          id: 'openrouter/google/gemini-specialized::api-key',
          label: 'Gemini Specialized',
          kind: 'provider',
        },
        {
          id: 'openai/specialized-model::api-key',
          label: 'OpenAI Specialized',
          kind: 'provider',
        },
      ],
    });
    mountPanel({ settings: {}, modelsRefreshToken: 0 });

    const taskTypes = [
      'speech_to_text',
      'text_to_speech',
      'image_understanding',
      'image_generation',
      'video_generation',
      'music_generation',
      'text_embedding',
    ];
    await waitForCondition(() =>
      taskTypes.every((taskType) => {
        const trigger = document.getElementById(
          `settings-specialized-${taskType}`,
        );
        return trigger && !trigger.disabled;
      }),
    );
    for (const taskType of taskTypes) {
      const trigger = document.getElementById(
        `settings-specialized-${taskType}`,
      );
      expect(trigger.closest('.searchable-dropdown')).toBeTruthy();
      expect(trigger.closest('.dropdown-primitive')).toBeNull();
    }

    document
      .getElementById('settings-specialized-speech_to_text')
      .dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();
    await waitForCondition(() =>
      document.body.querySelector('.searchable-dropdown__search input'),
    );
    const searchInput = document.body.querySelector(
      '.searchable-dropdown__search input',
    );
    searchInput.value = 'google/gemini';
    searchInput.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();

    const visibleOptions = Array.from(
      document.body.querySelectorAll('.searchable-dropdown__option'),
    );
    expect(visibleOptions).toHaveLength(1);
    expect(visibleOptions[0].textContent).toContain('Gemini Specialized');
  });

  it('ignores a late option schema response for a previously selected model', async () => {
    const staleSchema = deferred();
    targetsFor('speech_to_text', [
      { id: 'provider/first', label: 'First model' },
      { id: 'provider/second', label: 'Second model' },
    ]);
    api.getTaskModelOptions.mockImplementation((_taskType, target) => {
      if (target === 'provider/first') {
        return staleSchema.promise;
      }
      return Promise.resolve({
        fields: [
          {
            name: 'new_option',
            type: 'string',
            label: 'Newest option',
            default: 'new',
          },
        ],
      });
    });
    mountPanel({ settings: {}, modelsRefreshToken: 0 });
    await waitForCondition(
      () =>
        !document.getElementById('settings-specialized-speech_to_text')
          ?.disabled,
    );

    selectTarget('speech_to_text', 'First model');
    await waitForCondition(() =>
      api.getTaskModelOptions.mock.calls.some(
        ([, target]) => target === 'provider/first',
      ),
    );
    selectTarget('speech_to_text', 'Second model');
    await waitForCondition(() =>
      document.body.textContent.includes('Newest option'),
    );

    staleSchema.resolve({
      fields: [
        {
          name: 'stale_option',
          type: 'string',
          label: 'Stale option',
          default: 'stale',
        },
      ],
    });
    await Promise.resolve();
    await Promise.resolve();
    flushSync();
    expect(document.body.textContent).toContain('Newest option');
    expect(document.body.textContent).not.toContain('Stale option');
  });

  describe('options', () => {
    it('keeps a pending option when returning to the saved target before the schema resolves', async () => {
      const task = 'text_to_speech';
      const coordinator = createAutosaveCoordinator();
      const targets = [
        { id: 'test/a', label: 'Voice A' },
        { id: 'test/b', label: 'Voice B' },
      ];
      targetsFor(task, targets);
      const schema = {
        fields: [{ name: 'speed', type: 'number', default: 1 }],
      };
      api.getTaskModelOptions.mockResolvedValue(schema);
      echoSavedModelTasks();
      const props = committingProps({
        taskTypes: [task],
        settings: {
          model_tasks: { [task]: { target: 'test/a', options: {} } },
        },
        modelsRefreshToken: 0,
      });
      mountPanel(props, coordinator);
      await settle();
      const speed = document.getElementById('task-model-text_to_speech-speed');
      speed.value = '1.75';
      speed.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      const returning = deferred();
      api.getTaskModelOptions
        .mockResolvedValueOnce(schema)
        .mockReturnValueOnce(returning.promise);
      selectTarget(task, 'Voice B');
      selectTarget(task, 'Voice A');
      expect(coordinator.hasPending()).toBe(true);
      const transition = coordinator.flushPending();
      returning.resolve(Promise.reject(new Error('options unavailable')));
      await expect(transition).resolves.toBe(false);
      props.modelsRefreshToken += 1;
      await settle();
      expect(api.listTaskModelTargets).toHaveBeenCalledTimes(1);
      expect(coordinator.hasPending()).toBe(true);
      expect(api.updateTaskModelSettings).not.toHaveBeenCalled();
      button(t('common.retry')).click();
      await expect(coordinator.flushPending()).resolves.toBe(true);
      expect(api.updateTaskModelSettings.mock.calls[0][0][task]).toEqual({
        target: 'test/a',
        options: { speed: 1.75 },
      });
    });

    it.each([
      {
        target: 'local/qwen3-tts-1.7b',
        name: 'instructions',
        type: 'textarea',
        value: 'test-owned style',
      },
      {
        target: 'local/chatterbox',
        name: 'exaggeration',
        type: 'number',
        value: 0.7,
      },
      {
        target: 'local/chatterbox',
        name: 'model_path',
        type: 'text',
        server_path: 'directory',
        value: 'C:/models/voice',
      },
    ])(
      'shows $target $name before the preview once its row opens and autosaves edits',
      async (scenario) => {
        targetsFor('text_to_speech', [
          {
            id: scenario.target,
            label: 'Test voice',
            kind: 'local',
            usable: true,
          },
        ]);
        api.getTaskModelOptions.mockResolvedValue({
          fields: [
            {
              name: scenario.name,
              type: scenario.type,
              label: 'Test option',
              default: scenario.type === 'number' ? 0.5 : '',
              ...(scenario.server_path
                ? { server_path: scenario.server_path }
                : {}),
            },
          ],
        });
        echoSavedModelTasks();
        mountPanel(
          committingProps({
            settings: {
              model_tasks: {
                text_to_speech: { target: scenario.target, options: {} },
              },
            },
          }),
        );
        await waitForCondition(() =>
          document.querySelector('.speech-preview textarea'),
        );
        const input = document.getElementById(
          `task-model-text_to_speech-${scenario.name}`,
        );
        const preview = document.querySelector('.speech-preview textarea');
        // The row shows only its target until its disclosure button opens
        // the options.
        const toggle = document.querySelector('.s-disclosure-btn');
        expect(toggle.getAttribute('aria-expanded')).toBe('false');
        expect(input.closest('[hidden]')).not.toBeNull();
        toggle.click();
        flushSync();
        expect(input.closest('[hidden]')).toBeNull();
        // A server path option completes and browses the server's folders.
        expect(Boolean(input.closest('.path-field'))).toBe(
          Boolean(scenario.server_path),
        );
        expect(
          input.compareDocumentPosition(preview) &
            Node.DOCUMENT_POSITION_FOLLOWING,
        ).toBeTruthy();
        expect(api.updateTaskModelSettings).not.toHaveBeenCalled();

        input.value = String(scenario.value);
        input.dispatchEvent(new Event('input', { bubbles: true }));
        flushSync();
        // Real autosave debounce (800 ms).
        await waitForCondition(
          () => api.updateTaskModelSettings.mock.calls.length > 0,
          20,
          100,
        );
        expect(
          api.updateTaskModelSettings.mock.calls[0][0].text_to_speech,
        ).toEqual({
          target: scenario.target,
          options: { [scenario.name]: scenario.value },
        });
      },
    );

    it('shows the new model options immediately when switching local TTS engines', async () => {
      const targets = [
        { id: 'local/qwen3-tts-1.7b', label: 'Qwen3-TTS', kind: 'local' },
        { id: 'local/chatterbox', label: 'Chatterbox', kind: 'local' },
      ];
      targetsFor('text_to_speech', targets);
      api.getTaskModelOptions.mockImplementation(async (_taskType, target) => ({
        fields: [
          target === targets[0].id
            ? {
                name: 'instructions',
                type: 'textarea',
                label: 'Style',
                default: '',
              }
            : {
                name: 'exaggeration',
                type: 'number',
                label: 'Expression',
                default: 0.5,
              },
        ],
      }));
      mountPanel({
        settings: {
          model_tasks: {
            text_to_speech: { target: targets[0].id, options: {} },
          },
        },
      });
      await waitForCondition(() =>
        document.getElementById('task-model-text_to_speech-instructions'),
      );

      selectTarget('text_to_speech', 'Chatterbox');
      await waitForCondition(() =>
        document.getElementById('task-model-text_to_speech-exaggeration'),
      );
      expect(
        document.getElementById('task-model-text_to_speech-instructions'),
      ).toBeNull();
      const field = document.getElementById(
        'task-model-text_to_speech-exaggeration',
      );
      expect(field.closest('[hidden]')).toBeNull();
      expect(field.value).toBe('0.5');
      expect(
        field.compareDocumentPosition(
          document.querySelector('.speech-preview'),
        ) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
    });

    it('autosaves a boolean toggle without replaying stale siblings or displayed defaults', async () => {
      // The boolean option is the shared Toggle (role="switch"); flipping it
      // arms the same autosave as the other option controls.
      const model_tasks = {
        speech_to_text: {
          target: 'openrouter/transcribe::api-key',
          options: {},
        },
        text_to_speech: {
          target: 'openrouter/voice::api-key',
          options: { retired: true },
        },
      };
      api.getTaskModelOptions.mockImplementation((taskType) =>
        Promise.resolve({
          fields: [
            {
              name: 'temperature',
              type: 'number',
              label: 'Temperature',
              default: 0,
            },
            ...(taskType === 'speech_to_text'
              ? [
                  {
                    name: 'translate',
                    type: 'boolean',
                    label: 'Translate',
                    default: false,
                  },
                ]
              : []),
          ],
        }),
      );
      mountPanel({ settings: { model_tasks } });
      await waitForCondition(() =>
        document.querySelector('button[role="switch"]'),
      );
      expect(api.updateTaskModelSettings).not.toHaveBeenCalled();

      document.querySelector('button[role="switch"]').click();
      flushSync();
      // Real autosave debounce (800 ms).
      await waitForCondition(
        () => api.updateTaskModelSettings.mock.calls.length > 0,
        20,
        100,
      );
      expect(api.updateTaskModelSettings.mock.calls[0][0]).toEqual({
        speech_to_text: {
          target: model_tasks.speech_to_text.target,
          options: { translate: true },
        },
      });
    });

    it('edits a JSON option as a parsed structure and never saves invalid text', async () => {
      const target = 'openrouter/recraft/recraft-v3::api-key';
      targetsFor('image_generation', [
        { id: target, kind: 'provider', label: 'Recraft v3', usable: true },
      ]);
      api.getTaskModelOptions.mockResolvedValue({
        fields: [
          {
            name: 'text_layout',
            type: 'json',
            label: 'Text layout',
            default: [],
            placeholder: '[{"text": "..."}]',
          },
        ],
      });
      echoSavedModelTasks();
      mountPanel(
        committingProps({ taskTypes: ['image_generation'], settings: {} }),
      );
      await waitForCondition(
        () =>
          !document.getElementById('settings-specialized-image_generation')
            ?.disabled,
      );
      selectTarget('image_generation', 'Recraft v3');
      await waitForCondition(() => document.querySelector('.text-area--code'));

      const textarea = document.querySelector('.text-area--code');
      // JSON options live behind the closed advanced disclosure.
      const advanced = textarea.closest('details');
      expect(advanced.open).toBe(false);
      advanced.querySelector('summary').click();
      expect(advanced.open).toBe(true);
      // An empty default leaves the field blank behind the schema's example.
      expect(textarea.value).toBe('');
      expect(textarea.placeholder).toBe('[{"text": "..."}]');
      expect(textarea.getAttribute('aria-invalid')).toBe('false');

      const setText = (value) => {
        textarea.value = value;
        textarea.dispatchEvent(new Event('input', { bubbles: true }));
        flushSync();
      };
      const lastSavedLayout = () =>
        api.updateTaskModelSettings.mock.calls.at(-1)[0].image_generation;

      setText('[{"text": "hi"');
      expect(textarea.getAttribute('aria-invalid')).toBe('true');
      expect(document.querySelector('.form-field__error')).toBeTruthy();
      button('Save').click();
      await waitForCondition(
        () => api.updateTaskModelSettings.mock.calls.length === 1,
      );
      // The malformed text never reaches the binding.
      expect(lastSavedLayout().target).toBe(target);
      expect(lastSavedLayout().options?.text_layout ?? []).toEqual(
        expect.any(Array),
      );

      const layout = [
        {
          text: 'hi',
          bbox: [
            [0, 0],
            [1, 1],
          ],
        },
      ];
      setText(JSON.stringify(layout));
      expect(textarea.getAttribute('aria-invalid')).toBe('false');
      expect(document.querySelector('.form-field__error')).toBeNull();
      button('Save').click();
      await waitForCondition(
        () => api.updateTaskModelSettings.mock.calls.length === 2,
      );
      expect(lastSavedLayout()).toEqual({
        target,
        options: { text_layout: layout },
      });

      // Emptying the field clears the stored value; the text stays as typed.
      setText(' ');
      expect(textarea.value).toBe(' ');
      expect(textarea.getAttribute('aria-invalid')).toBe('false');
      button('Save').click();
      await waitForCondition(
        () => api.updateTaskModelSettings.mock.calls.length === 3,
      );
      expect(lastSavedLayout()).toEqual({ target, options: {} });
    });

    it('offers provider default, on and off for a switch without a default', async () => {
      const target = 'openrouter/video/model::api-key';
      targetsFor('video_generation', [
        { id: target, kind: 'provider', label: 'Video model', usable: true },
      ]);
      api.getTaskModelOptions.mockResolvedValue({
        fields: [
          {
            name: 'generate_audio',
            type: 'boolean',
            label: 'Generate audio',
            default: null,
          },
        ],
      });
      echoSavedModelTasks();
      mountPanel(
        committingProps({
          taskTypes: ['video_generation'],
          settings: {
            model_tasks: {
              video_generation: { target, options: { generate_audio: true } },
            },
          },
        }),
      );
      const controlId = 'task-model-video_generation-generate_audio';
      await waitForCondition(() => document.getElementById(controlId));
      const control = document.getElementById(controlId);
      expect(document.querySelector('button[role="switch"]')).toBeNull();
      expect(control.textContent).toContain('On');

      const choose = async (label, calls) => {
        control.click();
        flushSync();
        [...document.querySelectorAll('[role="option"]')]
          .find((option) => option.textContent.trim() === label)
          .click();
        flushSync();
        button('Save').click();
        await waitForCondition(
          () => api.updateTaskModelSettings.mock.calls.length === calls,
        );
        return api.updateTaskModelSettings.mock.calls.at(-1)[0].video_generation
          .options;
      };
      expect(await choose('Off', 1)).toEqual({ generate_audio: false });
      expect(await choose('Provider default', 2)).toEqual({});
    });

    it.each(['direct', 'delayed', 'overlap', 'retry'])(
      'keeps compatible options when saving a target change (%s)',
      async (scenario) => {
        const delayed = scenario === 'delayed';
        let offline = scenario === 'retry';
        const schemaReady = deferred();
        const targets = [
          { id: 'openai/gpt-image-1::api-key', label: 'GPT Image 1' },
          { id: 'openai/gpt-image-1.5::api-key', label: 'GPT Image 1.5' },
          { id: 'test/intermediate', label: 'Intermediate' },
        ].map((target) => ({ ...target, kind: 'provider', usable: true }));
        targetsFor('image_generation', targets);
        const quality = (values) => ({
          name: 'quality',
          type: 'select',
          label: 'Quality',
          default: '',
          options: values.map((value) => ({ value, label: value })),
        });
        api.getTaskModelOptions.mockImplementation(
          async (_taskType, target) => {
            if (target === targets[2].id) await schemaReady.promise;
            if (offline && target === targets[1].id)
              throw new Error('schema offline');
            if (delayed && target === targets[1].id) await schemaReady.promise;
            return {
              fields:
                target === targets[0].id
                  ? [
                      quality(['', 'low', 'high']),
                      { name: 'n', type: 'number' },
                    ]
                  : [
                      quality(['', 'high']),
                      { name: 'n', type: 'number', min: 1, max: 4 },
                    ],
            };
          },
        );
        echoSavedModelTasks();
        mountPanel(
          committingProps({
            taskTypes: ['image_generation'],
            settings: {
              model_tasks: {
                image_generation: {
                  target: targets[0].id,
                  options: { quality: 'high', n: 8, style: 'vivid' },
                },
              },
            },
          }),
        );
        await waitForCondition(() =>
          document.getElementById('task-model-image_generation-quality'),
        );

        if (scenario === 'overlap') {
          selectTarget('image_generation', 'Intermediate');
          button('Save').click();
          await settle();
        }
        selectTarget('image_generation', 'GPT Image 1.5');
        if (offline) {
          await settle();
          button('Save').click();
          await settle();
          expect(api.updateTaskModelSettings).not.toHaveBeenCalled();
          offline = false;
          button(t('common.retry')).click();
        }
        if (delayed) {
          expect(
            document.getElementById('task-model-image_generation-quality'),
          ).toBeNull();
          button('Save').click();
          await settle();
          expect(api.updateTaskModelSettings).not.toHaveBeenCalled();
          schemaReady.resolve();
        }
        await waitForCondition(
          () =>
            api.getTaskModelOptions.mock.calls.some(
              ([, target]) => target === targets[1].id,
            ) &&
            document
              .getElementById('task-model-image_generation-quality')
              ?.textContent.includes('high'),
        );
        if (scenario === 'direct') {
          // With no saved binding for the new target, withdrawing a prefix
          // must not restore the previous target's incompatible count.
          const count = document.getElementById(
            'task-model-image_generation-n',
          );
          for (const value of ['2', '20000000000000001']) {
            count.value = value;
            count.dispatchEvent(new Event('input', { bubbles: true }));
            flushSync();
          }
          expect(count.getAttribute('aria-invalid')).toBe('true');
        }
        if (!delayed && scenario !== 'overlap') button('Save').click();
        await waitForCondition(
          () => api.updateTaskModelSettings.mock.calls.length === 1,
        );
        schemaReady.resolve();
        await settle();
        // The count is out of the new range and the other Model's option is unknown.
        expect(api.updateTaskModelSettings.mock.calls[0][0]).toEqual({
          image_generation: {
            target: targets[1].id,
            options: { quality: 'high' },
          },
        });
      },
    );

    it.each([{ retired: true }, { voice: 'removed' }])(
      'resets stale options without changing the target: %j',
      async (options) => {
        const target = 'openrouter/voice::openrouter:api-key';
        targetsFor('text_to_speech', [
          { id: 'openrouter/voice::api-key', label: 'Voice model' },
        ]);
        api.getTaskModelOptions.mockResolvedValue({
          fields: [
            {
              name: 'voice',
              type: 'select',
              label: 'Voice',
              default: '',
              required: true,
              options: [{ value: 'available', label: 'Available' }],
            },
          ],
        });
        mountPanel({
          settings: { model_tasks: { text_to_speech: { target, options } } },
        });
        await waitForCondition(
          () =>
            button('Reset options') &&
            !document.getElementById('settings-specialized-text_to_speech')
              ?.disabled,
        );
        const reads = api.getTaskModelOptions.mock.calls.length;
        selectTarget('text_to_speech', 'Voice model');
        await settle();
        expect(api.getTaskModelOptions).toHaveBeenCalledTimes(reads);
        expect(button('Save')).toBeUndefined();
        button('Reset options').click();
        flushSync();
        document.getElementById('task-model-text_to_speech-voice').click();
        flushSync();
        document.querySelector('[role="option"]').click();
        flushSync();
        button('Save').click();
        await waitForCondition(
          () => api.updateTaskModelSettings.mock.calls.length,
        );
        expect(api.updateTaskModelSettings.mock.calls[0][0]).toEqual({
          text_to_speech: { target, options: { voice: 'available' } },
        });
      },
    );

    // GPT-Live's options: who answers its requests, and OpenAI's backend
    // model, which only the OpenAI backend uses.
    function gptLiveFields() {
      return [
        {
          name: 'backend',
          type: 'select',
          label: 'Backend',
          default: 'vbot',
          required: true,
          options: [
            { value: 'vbot', label: 'vBot (the Live backend Agent)' },
            { value: 'openai', label: 'OpenAI' },
          ],
        },
        {
          name: 'openai_backend_model',
          type: 'select',
          label: 'OpenAI backend model',
          default: 'gpt-6-luna',
          options: [
            { value: 'gpt-6-luna', label: 'gpt-6-luna' },
            { value: 'gpt-6-sol', label: 'gpt-6-sol' },
          ],
          options_by: { field: 'backend', values: { vbot: [] } },
        },
      ];
    }
    const target = 'openai/gpt-live-1::api-key';
    const backendId = 'task-model-live_voice-backend';
    const backendModelId = 'task-model-live_voice-openai_backend_model';

    function choose(fieldId, label) {
      document.getElementById(fieldId).click();
      flushSync();
      [...document.querySelectorAll('[role="option"]')]
        .find((option) => option.textContent.trim() === label)
        .click();
      flushSync();
    }

    it('offers a dependent field only for the value that uses it', async () => {
      api.getTaskModelOptions.mockResolvedValue({ fields: gptLiveFields() });
      mountPanel({
        taskTypes: ['live_voice'],
        settings: { model_tasks: { live_voice: { target, options: {} } } },
      });
      await waitForCondition(() => document.getElementById(backendId));
      expect(document.getElementById(backendModelId)).toBeNull();

      choose(backendId, 'OpenAI');
      expect(document.getElementById(backendModelId).textContent.trim()).toBe(
        'gpt-6-luna',
      );
      document.getElementById(backendModelId).click();
      flushSync();
      expect(optionLabels()).toEqual(['gpt-6-luna', 'gpt-6-sol']);
      document.getElementById(backendModelId).click();
      flushSync();
      choose(backendModelId, 'gpt-6-sol');

      button('Save').click();
      await waitForCondition(
        () => api.updateTaskModelSettings.mock.calls.length,
      );
      expect(api.updateTaskModelSettings.mock.calls[0][0]).toEqual({
        live_voice: {
          target,
          options: { backend: 'openai', openai_backend_model: 'gpt-6-sol' },
        },
      });
    });

    it('keeps the value of a hidden field until it shows again', async () => {
      api.getTaskModelOptions.mockResolvedValue({ fields: gptLiveFields() });
      mountPanel({
        taskTypes: ['live_voice'],
        settings: {
          model_tasks: {
            live_voice: {
              target,
              options: { backend: 'vbot', openai_backend_model: 'gpt-6-sol' },
            },
          },
        },
      });
      await waitForCondition(() => document.getElementById(backendId));

      expect(document.getElementById(backendModelId)).toBeNull();
      choose(backendId, 'OpenAI');
      expect(document.getElementById(backendModelId).textContent.trim()).toBe(
        'gpt-6-sol',
      );
    });
  });
});

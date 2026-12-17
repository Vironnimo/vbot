// @vitest-environment jsdom

// The save lifecycle every Settings editor shares, exercised through the
// sub-agent limits: debounced autosave, manual Save, and the transition flush.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount } from 'svelte';

import { dateTimePrefs } from '../../lib/dateTimePrefs.svelte.js';
import { appearancePrefs } from '../../lib/appearancePrefs.svelte.js';
import { notifyServerReady, onServerReady } from '../../lib/connectionState.js';

import { createAutosaveCoordinator } from '../../lib/autosave.js';
import {
  cleanupSettingsViewHarness,
  buttonByText,
  createSettingsRpcMock,
  flushAsyncUpdates,
  getButton,
  getSettingsUpdateCalls,
  openSearchableDropdown,
  openSimpleDropdown,
  selectSimpleOption,
  openSettingsSection,
  openSubAgentsPanel,
  openWebSearchPanel,
  resetSettingsViewHarness,
  rpcMock,
  selectSearchableOption,
  setInputValue,
  settingsPayload,
  waitForCondition,
} from './SettingsView.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

const { default: SettingsView } = await import('../SettingsView.svelte');
const { default: SettingsGeneralPanel } =
  await import('../settings/SettingsGeneralPanel.svelte');
const { default: TimezoneSetting } =
  await import('../settings/TimezoneSetting.svelte');
const { default: AutosaveContextHost } =
  await import('./AutosaveContextHost.support.svelte');

const DEPTH = '#settings-subagents-max-depth';

function subagents(depth) {
  return {
    subagents: {
      max_subagent_depth: depth,
      max_active_subagents: 8,
      max_active_subagents_total: 50,
    },
  };
}

// Holds the first settings.update open until the test releases it.
function holdFirstSave() {
  const control = { release: null };
  let count = 0;
  control.backend = createSettingsRpcMock({
    settingsUpdate: async () => {
      count += 1;
      if (count === 1) {
        await new Promise((resolve) => {
          control.release = resolve;
        });
      }
      return null;
    },
  });
  return control;
}

describe('SettingsView editor saving', () => {
  let mountedComponent;

  beforeEach(() => {
    resetSettingsViewHarness();
    mountedComponent = null;
  });

  afterEach(async () => {
    mountedComponent = await cleanupSettingsViewHarness(mountedComponent);
  });

  async function mountSubAgents(backend = createSettingsRpcMock(), props = {}) {
    const coordinator = createAutosaveCoordinator(onServerReady);
    rpcMock.mockImplementation(backend);
    mountedComponent = mount(AutosaveContextHost, {
      target: document.body,
      props: {
        component: SettingsView,
        componentProps: props,
        coordinator,
      },
    });
    flushSync();
    await openSubAgentsPanel();
    return coordinator;
  }

  it.each([
    ['trace_limit', '#settings-debug-trace-limit', 50],
    ['speech_recording_limit', '#settings-debug-speech-limit', 10],
  ])(
    'validates Debug %s and preserves a newer limit through a slow save',
    async (field, selector, initial) => {
      const held = holdFirstSave();
      const onToast = vi.fn();
      rpcMock.mockImplementation(held.backend);
      mountedComponent = mount(SettingsView, {
        target: document.body,
        props: { onToast },
      });
      await openSettingsSection('Debug', 'debug_capture');
      vi.useFakeTimers();
      const input = document.querySelector(selector);
      expect(input.value).toBe(String(initial));
      expect(input.closest('.s-row').hidden).toBe(false);
      setInputValue(selector, '501');
      getButton('Save').click();
      await flushAsyncUpdates();
      expect(getSettingsUpdateCalls()).toHaveLength(0);
      expect(onToast).toHaveBeenCalledWith(
        expect.objectContaining({ variant: 'error' }),
      );

      setInputValue(selector, '75');
      getButton('Save').click();
      await flushAsyncUpdates();
      expect(getSettingsUpdateCalls()[0][1]).toEqual({
        debug: {
          enabled: false,
          trace_limit: 50,
          speech_recording_limit: 10,
          [field]: 75,
        },
        base: {
          debug: {
            enabled: false,
            trace_limit: 50,
            speech_recording_limit: 10,
          },
        },
      });
      setInputValue(selector, '90');
      held.release();
      await flushAsyncUpdates();
      expect(input.value).toBe('90');
      expect(document.querySelector(selector)).toBe(input);
      getButton('Save').click();
      await flushAsyncUpdates();
      expect(getSettingsUpdateCalls().at(-1)[1].debug[field]).toBe(90);
      expect(
        document.querySelector(
          '[data-settings-section="debug_capture"] .save-status button',
        ),
      ).toBeNull();
    },
  );

  it('auto-saves 800 ms after the last change and restarts the interval on every edit', async () => {
    await mountSubAgents();
    vi.useFakeTimers();

    setInputValue(DEPTH, '6');
    await vi.advanceTimersByTimeAsync(600);
    setInputValue(DEPTH, '7');
    await vi.advanceTimersByTimeAsync(799);
    await flushAsyncUpdates();
    expect(getSettingsUpdateCalls()).toHaveLength(0);

    await vi.advanceTimersByTimeAsync(1);
    await flushAsyncUpdates();
    expect(getSettingsUpdateCalls()).toHaveLength(1);
    // The write names the values it replaces, so a newer save is not lost.
    expect(getSettingsUpdateCalls()[0][1]).toEqual({
      ...subagents(7),
      base: subagents(4),
    });
  });

  it('keeps a focused number editable through pauses and saves on blur', async () => {
    await mountSubAgents();
    vi.useFakeTimers();
    const input = document.querySelector(DEPTH);
    input.focus();
    setInputValue(DEPTH, '6');
    await vi.advanceTimersByTimeAsync(1600);
    expect(getSettingsUpdateCalls()).toHaveLength(0);
    expect(document.activeElement).toBe(input);
    expect(input.disabled).toBe(false);

    input.blur();
    await flushAsyncUpdates();
    expect(getSettingsUpdateCalls()).toHaveLength(1);
  });

  it.each([
    ['not committed', null],
    ['committed', null],
    ['committed', '7'],
    ['committed', '4'],
    ['invalid', null],
  ])(
    'reconciles a %s failed save including later input %s on reconnect',
    async (outcome, later) => {
      const backend = createSettingsRpcMock();
      let first = true;
      const coordinator = await mountSubAgents(async (method, params) => {
        if (method === 'settings.update' && first) {
          first = false;
          if (outcome === 'committed') await backend(method, params);
          throw Object.assign(new Error('save failure'), {
            code: outcome === 'invalid' ? 'invalid_params' : 'network_error',
          });
        }
        return backend(method, params);
      });
      vi.useFakeTimers();
      setInputValue(DEPTH, '6');
      await vi.advanceTimersByTimeAsync(800);
      await flushAsyncUpdates();
      expect(getSettingsUpdateCalls()).toHaveLength(1);
      if (later) setInputValue(DEPTH, later);
      if (later === '4') {
        // Even an apparent revert to the old base must survive navigation:
        // the unacknowledged write may already have changed the server.
        expect(coordinator.hasPending()).toBe(true);
        expect(await coordinator.flushPending()).toBe(true);
      }
      notifyServerReady();
      await flushAsyncUpdates();
      notifyServerReady();
      await flushAsyncUpdates();
      expect(getSettingsUpdateCalls()).toHaveLength(
        outcome === 'not committed' || later ? 2 : 1,
      );
      expect(document.querySelector(DEPTH).value).toBe(later ?? '6');
      if (later)
        expect(getSettingsUpdateCalls().at(-1)[1].base).toEqual(subagents(6));
      if (outcome !== 'invalid') expect(buttonByText('Save')).toBeFalsy();
    },
  );

  it('saves every edited field manually and confirms it in the save state', async () => {
    await mountSubAgents();
    const inputs = document.querySelectorAll(
      '[data-settings-section="subagents"] input.s-input',
    );
    expect(Array.from(inputs, (input) => input.value)).toEqual([
      '4',
      '8',
      '50',
    ]);
    const saveState = inputs[0]
      .closest('.settings-editor')
      .querySelector('.save-status');
    expect(saveState.querySelector('button')).toBeNull();

    for (const [index, value] of [
      [0, '5'],
      [1, '12'],
    ]) {
      inputs[index].value = value;
      inputs[index].dispatchEvent(new Event('input', { bubbles: true }));
    }
    flushSync();
    saveState.querySelector('button').click();
    flushSync();

    expect(getSettingsUpdateCalls()).toEqual([
      [
        'settings.update',
        {
          subagents: {
            max_subagent_depth: 5,
            max_active_subagents: 12,
            max_active_subagents_total: 50,
          },
          base: subagents(4),
        },
      ],
    ]);
    await waitForCondition(
      () =>
        saveState.querySelector('[role="status"]').textContent.trim() ===
        'Saved',
    );
    expect(saveState.querySelector('button')).toBeNull();
  });

  it('cancels a pending debounce timer on manual save', async () => {
    const held = holdFirstSave();
    await mountSubAgents(held.backend);
    vi.useFakeTimers();

    setInputValue(DEPTH, '6');
    getButton('Save').click();
    flushSync();
    expect(getSettingsUpdateCalls()).toHaveLength(1);

    setInputValue(DEPTH, '7');
    vi.advanceTimersByTime(799);
    await flushAsyncUpdates();
    held.release();
    await flushAsyncUpdates();
    vi.advanceTimersByTime(1);
    await flushAsyncUpdates();
    expect(getSettingsUpdateCalls()).toHaveLength(1);

    vi.advanceTimersByTime(799);
    await flushAsyncUpdates();
    expect(getSettingsUpdateCalls()).toHaveLength(2);
    expect(getSettingsUpdateCalls()[1][1]).toEqual({
      ...subagents(7),
      base: subagents(6),
    });
  });

  it('keeps in-progress values while an auto-save request is in flight', async () => {
    const held = holdFirstSave();
    await mountSubAgents(held.backend);
    vi.useFakeTimers();

    setInputValue(DEPTH, '6');
    vi.advanceTimersByTime(800);
    await flushAsyncUpdates();
    expect(getSettingsUpdateCalls()).toHaveLength(1);

    setInputValue(DEPTH, '7');
    held.release();
    await flushAsyncUpdates();
    expect(document.querySelector(DEPTH).value).toBe('7');

    vi.advanceTimersByTime(800);
    await flushAsyncUpdates();
    expect(getSettingsUpdateCalls()).toHaveLength(2);
    expect(getSettingsUpdateCalls()[1][1]).toEqual({
      ...subagents(7),
      base: subagents(6),
    });
  });

  it('rebases onto a value saved elsewhere instead of writing it back', async () => {
    // The backend refuses a write whose base no longer matches, like the server.
    const backend = createSettingsRpcMock({
      settingsUpdate: (params, current) => {
        const stale =
          params.base &&
          JSON.stringify(params.base.subagents) !==
            JSON.stringify(current.subagents);
        if (stale) {
          throw Object.assign(new Error('Settings changed'), {
            code: 'settings_conflict',
          });
        }
        return null;
      },
    });
    await mountSubAgents(backend);
    // Another window (or a save left running when the user navigated away)
    // lands after this editor loaded its values.
    await backend('settings.update', {
      subagents: { ...subagents(4).subagents, max_active_subagents: 10 },
    });

    setInputValue(DEPTH, '6');
    getButton('Save').click();
    await waitForCondition(() => getSettingsUpdateCalls().length === 2);
    await flushAsyncUpdates();

    expect(getSettingsUpdateCalls()[1][1]).toEqual({
      subagents: {
        max_subagent_depth: 6,
        max_active_subagents: 10,
        max_active_subagents_total: 50,
      },
      base: {
        subagents: {
          max_subagent_depth: 4,
          max_active_subagents: 10,
          max_active_subagents_total: 50,
        },
      },
    });
    const inputs = document.querySelectorAll(
      '[data-settings-section="subagents"] input.s-input',
    );
    expect(Array.from(inputs, (input) => input.value)).toEqual([
      '6',
      '10',
      '50',
    ]);
  });

  it('shows an Agent setting change in place and keeps a different unsaved edit', async () => {
    const backend = createSettingsRpcMock();
    let publish;
    await mountSubAgents(backend, {
      subscribeExtensionInvalidations: (listener) => {
        publish = listener;
        return () => {};
      },
    });
    const inputs = document.querySelectorAll(
      '[data-settings-section="subagents"] input.s-input',
    );
    setInputValue(DEPTH, '6');
    await backend('settings.update', {
      subagents: { ...subagents(4).subagents, max_active_subagents: 10 },
    });
    publish({ owner: null, change: { resource: 'settings' } });
    await waitForCondition(() => inputs[1].value === '10');
    expect(inputs[0]).toBe(document.querySelector(DEPTH));
    expect(inputs[0].value).toBe('6');
    expect(getSettingsUpdateCalls()).toHaveLength(0);

    getButton('Save').click();
    await waitForCondition(() => getSettingsUpdateCalls().length === 1);
    expect(getSettingsUpdateCalls()[0][1].subagents).toMatchObject({
      max_active_subagents: 10,
      max_subagent_depth: 6,
    });
  });

  it.each(['no event', 'own event', 'pending read', 'remote writer'])(
    'reconciles a save with its Settings invalidation (%s)',
    async (order) => {
      const backend = createSettingsRpcMock();
      let release;
      let reads = 0;
      let publish;
      const readGate = Promise.withResolvers();
      const transport = async (method, params) => {
        if (method === 'settings.get') reads++;
        const result = await backend(method, params);
        if (
          method === 'settings.get' &&
          reads === 2 &&
          order === 'pending read'
        )
          await readGate.promise;
        if (method === 'settings.update')
          await new Promise((resolve) => {
            release = resolve;
          });
        return result;
      };
      await mountSubAgents(transport, {
        subscribeExtensionInvalidations: (listener) => {
          publish = listener;
          return () => {};
        },
      });
      setInputValue(DEPTH, '6');
      getButton('Save').click();
      await waitForCondition(() => Boolean(release));
      if (order !== 'no event') {
        publish({ owner: null, change: { resource: 'settings' } });
        await flushAsyncUpdates();
      }
      if (order === 'remote writer') {
        await backend('settings.update', subagents(7));
        publish({ owner: null, change: { resource: 'settings' } });
        await flushAsyncUpdates();
      }
      release();
      await flushAsyncUpdates();
      readGate.resolve();
      await waitForCondition(
        () =>
          document.querySelector(DEPTH).value ===
          (order === 'remote writer' ? '7' : '6'),
      );
      await flushAsyncUpdates();
      if (order !== 'remote writer')
        expect(reads).toBe(order === 'no event' ? 1 : 2);
      expect(getSettingsUpdateCalls()).toHaveLength(1);
    },
  );

  it.each(['appearance', 'timezone'])(
    'keeps independent Settings saves when the %s response arrives last',
    async (late) => {
      const settings = settingsPayload();
      settings.general.timezone = 'UTC';
      const backend = createSettingsRpcMock({
        settings,
        settingsUpdate: (params, current) =>
          params.server
            ? { ...current, general: { ...current.general, ...params.server } }
            : null,
      });
      const pending = Promise.withResolvers();
      const onSettingsCommit = vi.fn();
      let held = false;
      rpcMock.mockImplementation(async (method, params) => {
        const result = await backend(method, params);
        if (
          method === 'settings.update' &&
          (late === 'appearance' ? params.appearance : params.server?.timezone)
        ) {
          held = true;
          await pending.promise;
        }
        return result;
      });
      mountedComponent = mount(SettingsView, {
        target: document.body,
        props: { onSettingsCommit },
      });
      flushSync();
      await openSettingsSection('General', 'appearance');
      vi.useFakeTimers();
      const chooseAppearance = async () => {
        openSimpleDropdown('settings-appearance-chat-width');
        selectSimpleOption('settings-appearance-chat-width', 'Wide');
        await vi.advanceTimersByTimeAsync(800);
        await flushAsyncUpdates();
      };
      const chooseTimezone = async () => {
        await flushAsyncUpdates();
        const opening = openSearchableDropdown('settings-general-timezone');
        await vi.advanceTimersByTimeAsync(0);
        await opening;
        selectSearchableOption('settings-general-timezone', 'Europe/Berlin');
        await flushAsyncUpdates();
      };
      const first = late === 'appearance' ? chooseAppearance : chooseTimezone;
      const second = late === 'appearance' ? chooseTimezone : chooseAppearance;
      await first();
      expect(held).toBe(true);
      await second();
      expect(onSettingsCommit).toHaveBeenCalledTimes(1);
      pending.resolve();
      await flushAsyncUpdates();
      expect(onSettingsCommit).toHaveBeenCalledTimes(2);
      const saved = onSettingsCommit.mock.lastCall[0];
      expect(saved.general.timezone).toBe('Europe/Berlin');
      expect(saved.appearance.chat_width).toBe('wide');
      expect(dateTimePrefs.timeZone).toBe('Europe/Berlin');
      expect(appearancePrefs.chatWidth).toBe('wide');
      expect(
        document.querySelector('#settings-general-timezone').textContent,
      ).toContain('Europe/Berlin');
      await vi.advanceTimersByTimeAsync(800);
      expect(getSettingsUpdateCalls()).toHaveLength(2);
      expect((await backend('settings.get')).general.timezone).toBe(
        'Europe/Berlin',
      );
    },
  );

  it.each([
    ['keep_awake', 'response', 'system', false, true],
    ['keep_awake', 'invalidation', 'system', false, true],
    ['keep_awake', 'lost response', 'system', false, true],
    ['timezone', 'response', 'preferences', 'UTC', 'Europe/Berlin'],
    ['timezone', 'invalidation', 'preferences', 'UTC', 'Europe/Berlin'],
    ['timezone', 'lost response', 'preferences', 'UTC', 'Europe/Berlin'],
  ])(
    'saves a reverted %s choice through a delayed write (%s)',
    async (field, firstEvent, page, initial, firstChoice) => {
      const settings = settingsPayload();
      settings.general[field] = initial;
      const firstSave = Promise.withResolvers();
      let writeCount = 0;
      const backend = createSettingsRpcMock({
        settings,
        settingsUpdate: async (params, current) => {
          if (++writeCount === 1) await firstSave.promise;
          return {
            ...current,
            general: { ...current.general, ...params.server },
          };
        },
      });
      let disconnected = false;
      rpcMock.mockImplementation(async (method, params) => {
        const result = await backend(method, params);
        if (
          firstEvent === 'lost response' &&
          method === 'settings.update' &&
          writeCount === 1
        )
          disconnected = true;
        if (disconnected)
          throw Object.assign(new Error('offline'), {
            code: method === 'settings.get' ? 'http_error' : 'network_error',
          });
        return result;
      });
      const props = reactiveProps({
        settings,
        page,
        onCommit: (next) => (props.settings = next),
      });
      const coordinator = createAutosaveCoordinator(onServerReady);
      mountedComponent = mount(AutosaveContextHost, {
        target: document.body,
        props: {
          // The time zone row lives in Appearance as its own editor.
          component:
            field === 'timezone' ? TimezoneSetting : SettingsGeneralPanel,
          componentProps: props,
          coordinator,
        },
      });
      flushSync();
      const displayedValue = () =>
        field === 'timezone'
          ? document
              .querySelector('#settings-general-timezone')
              .textContent.trim()
          : document
              .querySelector('[role="switch"]')
              .getAttribute('aria-checked') === 'true';
      const choose = async (value) => {
        if (field === 'timezone') {
          await openSearchableDropdown('settings-general-timezone');
          selectSearchableOption('settings-general-timezone', value);
        } else {
          document.querySelector('[role="switch"]').click();
          flushSync();
        }
      };

      await choose(firstChoice);
      await waitForCondition(() => getSettingsUpdateCalls().length === 1);
      await choose(initial);
      expect(displayedValue()).toBe(initial);
      expect(getSettingsUpdateCalls()).toHaveLength(1);

      // An invalidation can publish the first write before its response. It
      // must not mistake the user's newer revert for an untouched field.
      if (firstEvent === 'invalidation') {
        props.settings = {
          ...settings,
          general: { ...settings.general, [field]: firstChoice },
        };
        flushSync();
        expect(displayedValue()).toBe(initial);
      }
      firstSave.resolve();
      if (firstEvent === 'lost response') {
        await flushAsyncUpdates(16);
        // A failed read during recovery cannot resolve the ambiguous write.
        await expect(coordinator.flushPending()).resolves.toBe(false);
        expect(coordinator.hasPending()).toBe(true);
        disconnected = false;
        props.settings = await backend('settings.get');
        flushSync();
        expect(displayedValue()).toBe(initial);
        notifyServerReady();
      }
      await waitForCondition(() => !coordinator.hasPending());
      expect(getSettingsUpdateCalls().map(([, params]) => params)).toEqual([
        { server: { [field]: firstChoice } },
        { server: { [field]: initial } },
      ]);
      expect((await backend('settings.get')).general[field]).toBe(initial);
      expect(displayedValue()).toBe(initial);
      await expect(coordinator.flushPending()).resolves.toBe(true);
      expect(getSettingsUpdateCalls()).toHaveLength(2);

      // Once clean, another writer's change still rebases the visible field
      // without producing an unsolicited write back to the server.
      props.settings = {
        ...props.settings,
        general: { ...props.settings.general, [field]: firstChoice },
      };
      flushSync();
      expect(displayedValue()).toBe(firstChoice);
      expect(coordinator.hasPending()).toBe(false);
      expect(getSettingsUpdateCalls()).toHaveLength(2);
    },
  );

  // A cleared number field falls back to its default. It writes only when the
  // stored value differs, and never leaves a pending draft that blocks
  // navigation.
  const clearedFields = {
    'sub-agent depth': {
      open: openSubAgentsPanel,
      selector: DEPTH,
      store: (settings, value) => {
        settings.subagents.max_subagent_depth = value;
      },
      saved: (write) => write.subagents.max_subagent_depth,
      fallback: 2,
    },
    'Web Search result count': {
      open: openWebSearchPanel,
      selector: '#settings-web-search-default-count',
      store: (settings, value) => {
        settings.web_search.default_count = value;
      },
      saved: (write) => write.web_search.default_count,
      fallback: 12,
    },
  };

  it.each([
    ['sub-agent depth', 6, 1],
    ['sub-agent depth', 2, 0],
    ['Web Search result count', 7, 1],
    ['Web Search result count', 12, 0],
  ])(
    'settles a cleared %s stored as %i with %i writes',
    async (fieldName, storedValue, expectedWrites) => {
      const { open, selector, store, saved, fallback } =
        clearedFields[fieldName];
      const settings = settingsPayload();
      store(settings, storedValue);
      rpcMock.mockImplementation(createSettingsRpcMock({ settings }));
      const coordinator = createAutosaveCoordinator();
      mountedComponent = mount(AutosaveContextHost, {
        target: document.body,
        props: { component: SettingsView, coordinator },
      });
      flushSync();
      await open();
      vi.useFakeTimers();

      setInputValue(selector, '');
      await vi.advanceTimersByTimeAsync(800);
      await flushAsyncUpdates();

      const writes = getSettingsUpdateCalls();
      expect(writes).toHaveLength(expectedWrites);
      if (expectedWrites > 0) {
        expect(saved(writes[0][1])).toBe(fallback);
        // The field shows what was saved rather than staying blank.
        expect(document.querySelector(selector).value).toBe(String(fallback));
      }
      expect(coordinator.hasPending()).toBe(false);
      await expect(coordinator.flushPending()).resolves.toBe(true);
      expect(getSettingsUpdateCalls()).toHaveLength(expectedWrites);
    },
  );
});

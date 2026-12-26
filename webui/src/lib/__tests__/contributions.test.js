// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  bindContributionParams,
  composeContributions,
  contributionContext,
  contributionData,
  contributionMatches,
  normalizeContributionItems,
} from '../contributions.js';
import {
  ApiClientError,
  RPC_ERROR_NETWORK,
  RPC_ERROR_RESPONSE,
} from '../apiErrors.js';
import { createContributions } from '../contributions.svelte.js';
import { createLayoutSetup } from './contributions.support.svelte.js';

const settingsApi = vi.hoisted(() => ({
  getSettings: vi.fn(),
  updateSettings: vi.fn(),
}));
vi.mock('../api.js', () => settingsApi);

vi.mock(
  'svelte',
  async () => import('../../../node_modules/svelte/src/index-client.js'),
);
afterEach(() => {
  localStorage.clear();
  vi.restoreAllMocks();
});

describe('public UI contribution composition', () => {
  const surface = 'chat.composer.actions';
  const core = [
    { id: 'core:send', order: 0 },
    { id: 'core:stop', order: 1 },
  ];
  const replacement = {
    id: 'extension:a:send',
    surface,
    replaces: 'core:send',
    when: { has_session: true },
  };
  const addition = { id: 'extension:a:extra', surface, order: 20 };
  const ids = (entries, context, layout) =>
    composeContributions(core, entries, surface, context, layout).map(
      (entry) => entry.id,
    );

  it('selects replacements only with user choice and restores core when a replacement is unavailable', () => {
    const layout = {
      replacements: { 'core:send': replacement.id },
      order: [replacement.id, 'extension:missing:item', 'core:stop'],
    };
    expect(ids([replacement, addition], { has_session: true })).toEqual([
      'core:send',
      'core:stop',
      addition.id,
    ]);
    expect(ids([replacement, addition], { has_session: true }, layout)).toEqual(
      [replacement.id, 'core:stop', addition.id],
    );
    expect(ids([addition], { has_session: true }, layout)).toEqual([
      'core:stop',
      'core:send',
      addition.id,
    ]);
    expect(ids([replacement], { has_session: false }, layout)).toEqual([
      'core:stop',
      'core:send',
    ]);
    expect(
      ids(
        [replacement],
        { has_session: true },
        { ...layout, hidden: [replacement.id] },
      ),
    ).toEqual(['core:stop', 'core:send']);
  });

  it('uses deterministic ordering, known context predicates and bounded public data', () => {
    expect(
      ids([{ ...addition, id: 'extension:b:extra' }, addition], {}),
    ).toEqual(['core:send', 'core:stop', addition.id, 'extension:b:extra']);
    expect(
      ids([{ ...addition, when: { private: true } }], { private: true }),
    ).toEqual(['core:send', 'core:stop']);
    const context = contributionContext({
      session_id: 'one',
      context_tokens: 42,
      draft: 'secret',
      agent: { id: 'private' },
    });
    expect(context).toEqual({ session_id: 'one', context_tokens: 42 });
    expect(
      bindContributionParams(
        { session: { context: 'session_id' }, literal: 3 },
        context,
      ),
    ).toEqual({ session: 'one', literal: 3 });
    expect(() =>
      bindContributionParams({ session: { context: 'draft' } }, context),
    ).toThrow('UI context unavailable');
    expect(
      normalizeContributionItems(
        {
          id: 'extension:a:tokens',
          title: 'Tokens',
          text: { context: 'context_tokens' },
        },
        null,
        context,
      )[0].text,
    ).toBe('42');
    expect(contributionData({ result: 'x'.repeat(256 * 1024) })).toEqual({
      truncated: true,
    });
  });

  it('evaluates bounded structured conditions without coercion or invalid negation', () => {
    const context = {
      message_role: 'assistant',
      context_tokens: 80,
      run_active: false,
    };
    const when = {
      all: [
        { field: 'message_role', op: 'in', value: ['assistant', 'user'] },
        {
          any: [
            { field: 'context_tokens', op: 'gte', value: 80 },
            { run_active: true },
          ],
        },
        { not: { run_active: true } },
        { field: 'message_id', op: 'exists', value: false },
      ],
    };
    expect(contributionMatches({ when }, context)).toBe(true);
    expect(
      contributionMatches({ when }, { ...context, context_tokens: '80' }),
    ).toBe(false);
    for (const invalid of [
      { not: { private: true } },
      { not: null },
      { any: Array(65).fill({}) },
    ]) {
      expect(contributionMatches({ when: invalid }, context)).toBe(false);
    }
    expect(
      contributionMatches(
        { when: { field: 'message_id', op: 'ne', value: null } },
        context,
      ),
    ).toBe(false);
    expect(
      contributionContext({ message_id: 'm1', session_cost: Infinity }),
    ).toEqual({ message_id: 'm1' });
  });

  it('saves shared layouts with a Settings base and preserves unavailable IDs and future fields', async () => {
    const initial = {
      [surface]: {
        hidden: ['extension:removed:item'],
        future: { mode: 'new' },
      },
      'future.surface': { order: ['future:item'] },
    };
    const writeSettings = vi.fn(async (params) => ({
      appearance: params.appearance,
    }));
    const registry = createContributions({
      settings: { appearance: { ui_layout: initial } },
      writeSettings,
    });
    await registry.save(surface, {
      order: ['core:stop', 'extension:removed:item'],
    });
    expect(writeSettings.mock.calls[0][0].base).toEqual({
      appearance: { ui_layout: initial },
    });
    expect(
      writeSettings.mock.calls[0][0].appearance.ui_layout['future.surface'],
    ).toEqual(initial['future.surface']);
    expect(registry.layout(surface)).toEqual({
      ...initial[surface],
      order: ['core:stop', 'extension:removed:item'],
    });
    await registry.reset(surface);
    expect(registry.layout(surface)).toEqual({
      hidden: [],
      order: [],
      replacements: {},
      future: { mode: 'new' },
    });
    expect(registry.pending).toBe(false);
  });

  it('requires an explicit legacy migration, keeps its backup on failure, and honors an existing server layout', async () => {
    const legacy = { [surface]: { hidden: ['core:send'], future: 'retained' } };
    localStorage.setItem('vbot.ui-layout.v1', JSON.stringify(legacy));
    const writeSettings = vi
      .fn()
      .mockRejectedValueOnce(new Error('offline'))
      .mockImplementation(async (params) => ({
        appearance: params.appearance,
      }));
    const registry = createContributions({
      settings: { appearance: { ui_layout: null } },
      writeSettings,
    });
    expect(registry.migrationPending).toBe(true);
    expect(await registry.save(surface, { hidden: [] })).toBe(false);
    expect(await registry.migrate(true)).toBe(false);
    expect(registry.pending).toBe(true);
    expect(registry.error).toContain('offline');
    expect(JSON.parse(localStorage.getItem('vbot.ui-layout.v1'))).toEqual(
      legacy,
    );
    expect(await registry.retry()).toBe(true);
    expect(registry.layout(surface).future).toBe('retained');
    expect(localStorage.getItem('vbot.ui-layout.v1')).toBeNull();
    localStorage.setItem('vbot.ui-layout.v1', JSON.stringify(legacy));
    const anotherBrowser = createContributions({
      settings: { appearance: { ui_layout: {} } },
      writeSettings,
    });
    expect(anotherBrowser.migrationPending).toBe(false);
    expect(anotherBrowser.layout(surface)).toEqual({});
  });

  it('serializes newer edits and recovers cold-load failures and remote invalidations', async () => {
    let saved = { appearance: { ui_layout: {} } };
    let listener;
    let finishFirst;
    const readSettings = vi
      .fn()
      .mockRejectedValueOnce(new Error('offline'))
      .mockImplementation(async () => saved);
    const writeSettings = vi.fn(async (params) => {
      if (writeSettings.mock.calls.length === 1)
        await new Promise((resolve) => {
          finishFirst = resolve;
        });
      saved = { appearance: params.appearance };
      return saved;
    });
    const unsubscribe = vi.fn();
    const registry = createContributions({
      readSettings,
      writeSettings,
      subscribe: (fn) => {
        listener = fn;
        return unsubscribe;
      },
    });
    expect(await registry.refresh()).toBe(false);
    expect(registry.ready).toBe(false);
    expect(await registry.retry()).toBe(true);
    const disconnect = registry.connect();
    const first = registry.save(surface, { hidden: ['core:send'] });
    const second = registry.save(surface, { order: ['core:stop'] });
    expect(writeSettings).toHaveBeenCalledTimes(1);
    finishFirst();
    expect(await first).toBe(true);
    expect(await second).toBe(true);
    expect(saved.appearance.ui_layout[surface]).toEqual({
      hidden: ['core:send'],
      order: ['core:stop'],
    });
    expect(registry.pending).toBe(false);
    saved = {
      appearance: { ui_layout: { [surface]: { hidden: ['core:stop'] } } },
    };
    listener({ owner: null, change: { resource: 'settings' } });
    await registry.refresh();
    expect(registry.layout(surface)).toEqual({ hidden: ['core:stop'] });
    disconnect();
    expect(unsubscribe).toHaveBeenCalledOnce();
  });

  it.each([true, false])(
    'reconciles a lost layout reply before saving an undo (committed: %s)',
    async (committed) => {
      const initial = {
        appearance: { ui_layout: { [surface]: { hidden: [] } } },
      };
      let saved = initial;
      let offline = true;
      const firstWrite = Promise.withResolvers();
      const writeSettings = vi.fn(async ({ appearance }) => {
        if (writeSettings.mock.calls.length === 1) {
          await firstWrite.promise;
          if (committed) saved = { appearance };
          throw new ApiClientError(RPC_ERROR_NETWORK, 'lost reply');
        }
        return (saved = { appearance });
      });
      const readSettings = vi.fn(async () => {
        if (offline) throw new ApiClientError(RPC_ERROR_NETWORK, 'offline');
        return saved;
      });
      const registry = createContributions({
        settings: initial,
        readSettings,
        writeSettings,
      });
      const hide = registry.save(surface, { hidden: ['core:send'] });
      const undo = registry.save(surface, { hidden: [] });
      firstWrite.resolve();
      await expect(hide).resolves.toBe(false);
      await expect(undo).resolves.toBe(false);
      expect(registry.pending).toBe(true);
      expect(registry.layout(surface).hidden).toEqual([]);
      expect(writeSettings).toHaveBeenCalledOnce();
      offline = false;
      await registry.refresh();
      expect(registry.layout(surface).hidden).toEqual([]);
      await registry.participant.recover(() => true);
      expect(registry.pending).toBe(false);
      expect(registry.error).toBe('');
      expect(saved).toEqual(initial);
      expect(writeSettings).toHaveBeenCalledTimes(committed ? 2 : 1);
      if (committed)
        expect(
          writeSettings.mock.calls[1][0].base.appearance.ui_layout[surface]
            .hidden,
        ).toEqual(['core:send']);
    },
  );

  it('reads after the interrupted write even while App still loads the previous layout', async () => {
    const { setup, dispose } = createLayoutSetup();
    const initial = {
      appearance: { ui_layout: { [surface]: { hidden: [] } } },
    };
    const oldRead = Promise.withResolvers();
    const recovery = Promise.withResolvers();
    const otherEditor = {
      general: { timezone: 'UTC' },
      appearance: { ...initial.appearance, language: 'en' },
    };
    const commits = [];
    let saved = initial;
    settingsApi.getSettings
      .mockReturnValueOnce(oldRead.promise)
      .mockReturnValueOnce(recovery.promise)
      .mockImplementation(async () => ({
        ...otherEditor,
        appearance: { ...otherEditor.appearance, ...saved.appearance },
      }));
    const writeSettings = vi.fn(async ({ appearance }) => {
      saved = { appearance };
      if (writeSettings.mock.calls.length === 1)
        throw new ApiClientError(RPC_ERROR_RESPONSE, 'lost reply');
      return saved;
    });
    try {
      const registry = createContributions({
        settings: initial,
        writeSettings,
        readSettings: setup.readSettings,
        reloadSettings: settingsApi.getSettings,
        onSettingsCommit(settings) {
          setup.acceptLayoutSettings(settings);
          commits.push(setup.settings);
        },
      });
      const startup = setup.readSettings();
      const refreshing = registry.refresh();
      const hide = registry.save(surface, { hidden: ['core:send'] });
      const undo = registry.save(surface, { hidden: [] });
      await expect(hide).resolves.toBe(false);
      setup.acceptEditorSettings(otherEditor);
      recovery.resolve(saved);
      oldRead.resolve(initial);
      await Promise.all([startup, refreshing, undo]);
      expect(writeSettings).toHaveBeenCalledTimes(2);
      expect(registry.pending).toBe(false);
      expect(registry.layout(surface).hidden).toEqual([]);
      expect(saved).toEqual(initial);
      expect(commits).toEqual([
        {
          ...otherEditor,
          appearance: {
            ...otherEditor.appearance,
            ui_layout: { [surface]: { hidden: ['core:send'] } },
          },
        },
        otherEditor,
      ]);
      expect(setup.settings).toEqual(otherEditor);
    } finally {
      dispose();
    }
  });

  it('adopts a newer layout invalidation during recovery without another write', async () => {
    const recovery = Promise.withResolvers();
    const confirmed = { hidden: ['core:send'] };
    const newer = { ...confirmed, order: ['core:stop'] };
    const readSettings = vi
      .fn()
      .mockReturnValueOnce(recovery.promise)
      .mockResolvedValue({
        appearance: { ui_layout: { [surface]: newer } },
      });
    const writeSettings = vi
      .fn()
      .mockRejectedValue(new ApiClientError(RPC_ERROR_NETWORK, 'lost'));
    const registry = createContributions({
      settings: { appearance: { ui_layout: { [surface]: { hidden: [] } } } },
      readSettings,
      writeSettings,
    });
    await registry.save(surface, confirmed);
    const recovering = registry.participant.recover(() => true);
    const refreshing = registry.refresh();
    recovery.resolve({ appearance: { ui_layout: { [surface]: confirmed } } });
    await Promise.all([recovering, refreshing]);
    expect(writeSettings).toHaveBeenCalledOnce();
    expect(registry.layout(surface)).toEqual(newer);
    expect(registry.pending).toBe(false);
  });

  it.each([true, false])(
    'retires the local layout only for a confirmed migration (matched: %s)',
    async (matched) => {
      const legacy = { [surface]: { hidden: ['core:send'] } };
      localStorage.setItem('vbot.ui-layout.v1', JSON.stringify(legacy));
      const writeSettings = vi
        .fn()
        .mockRejectedValue(new ApiClientError(RPC_ERROR_RESPONSE, 'lost'));
      const readSettings = vi.fn(async () => ({
        appearance: {
          ui_layout: matched
            ? writeSettings.mock.calls[0][0].appearance.ui_layout
            : {},
        },
      }));
      const registry = createContributions({
        settings: { appearance: { ui_layout: null } },
        readSettings,
        writeSettings,
      });
      await expect(registry.migrate(true)).resolves.toBe(false);
      expect(localStorage.getItem('vbot.ui-layout.v1')).toBeTruthy();
      // A refresh started before recovery must not undo the confirmed decision.
      const stale = Promise.withResolvers();
      readSettings.mockReturnValueOnce(stale.promise);
      const refreshing = registry.refresh();
      await registry.retry();
      stale.resolve({ appearance: { ui_layout: null } });
      await refreshing;
      expect(writeSettings).toHaveBeenCalledOnce();
      expect(registry.pending).toBe(false);
      expect(registry.migrationPending).toBe(false);
      expect(registry.layout(surface).hidden).toEqual(
        matched ? ['core:send'] : undefined,
      );
      expect(localStorage.getItem('vbot.ui-layout.v1')).toBe(
        matched ? null : JSON.stringify(legacy),
      );
    },
  );

  it('drains a queued invalidation even after a lost write reply', async () => {
    const write = Promise.withResolvers();
    const readSettings = vi.fn().mockResolvedValue({
      appearance: {
        ui_layout: {
          [surface]: { hidden: ['core:send'], order: ['core:stop'] },
        },
      },
    });
    const registry = createContributions({
      settings: { appearance: { ui_layout: { [surface]: { hidden: [] } } } },
      writeSettings: () => write.promise,
      readSettings,
    });
    const saving = registry.save(surface, { hidden: ['core:send'] });
    await registry.refresh();
    expect(readSettings).not.toHaveBeenCalled();
    write.reject(new ApiClientError(RPC_ERROR_NETWORK, 'lost'));
    await expect(saving).resolves.toBe(false);
    expect(readSettings).toHaveBeenCalledOnce();
    expect(registry.error).toContain('lost');
    expect(registry.layout(surface).order).toEqual(['core:stop']);
  });

  it('honors a new preferences invalidation when the current read fails', async () => {
    let rejectRead;
    let invalidate;
    const remote = { [surface]: { hidden: ['core:stop'] } };
    const readSettings = vi
      .fn()
      .mockImplementationOnce(
        () => new Promise((_resolve, reject) => (rejectRead = reject)),
      )
      .mockResolvedValue({ appearance: { ui_layout: remote } });
    const registry = createContributions({
      settings: { appearance: { ui_layout: {} } },
      readSettings,
      subscribe: (listener) => {
        invalidate = listener;
        return () => {};
      },
    });
    const disconnect = registry.connect();
    try {
      const first = registry.refresh();
      invalidate({ owner: null, change: { resource: 'settings' } });
      rejectRead(new Error('offline'));
      expect(await first).toBe(true);
      expect(readSettings).toHaveBeenCalledTimes(2);
      expect(registry.layout(surface)).toEqual(remote[surface]);
      expect(registry.error).toBe('');
    } finally {
      disconnect();
    }
  });

  it('rebases competing browser edits with saved conflicts winning and unrelated draft edits retained', async () => {
    const initial = { [surface]: { hidden: [], order: [] } };
    const remote = {
      [surface]: { hidden: ['core:stop'], order: [] },
      'future.surface': { future: true },
    };
    settingsApi.getSettings.mockResolvedValue({
      appearance: { ui_layout: remote },
    });
    const writeSettings = vi
      .fn()
      .mockRejectedValueOnce(
        Object.assign(new Error('conflict'), { code: 'settings_conflict' }),
      )
      .mockImplementation(async (params) => ({
        appearance: params.appearance,
      }));
    const registry = createContributions({
      settings: { appearance: { ui_layout: initial } },
      writeSettings,
    });
    await registry.save(surface, {
      hidden: ['core:send'],
      order: ['core:send'],
    });
    expect(registry.layout(surface)).toEqual({
      hidden: ['core:stop'],
      order: ['core:send'],
    });
    expect(writeSettings.mock.calls[1][0].base.appearance.ui_layout).toEqual(
      remote,
    );
    expect(
      writeSettings.mock.calls[1][0].appearance.ui_layout['future.surface'],
    ).toEqual({ future: true });
    expect(registry.error).toBeTruthy();
    expect(registry.pending).toBe(false);
  });

  it('only invokes explicit local or global commands with copied parameter objects', async () => {
    const global = vi.fn();
    const local = vi.fn((params) => {
      params.text = 'changed';
      return { applied: true };
    });
    const registry = createContributions({
      commands: { 'navigation.open': global },
    });
    const params = { text: 'hello' };
    await expect(
      registry.command('composer.insert', params, { 'composer.insert': local }),
    ).resolves.toEqual({ applied: true });
    expect(params.text).toBe('hello');
    await registry.command('navigation.open', { view: 'chat' });
    expect(global).toHaveBeenCalledExactlyOnceWith({ view: 'chat' });
    await expect(registry.command('toString')).rejects.toThrow();
    await expect(registry.command('composer.insert', {}, {})).rejects.toThrow();
  });
});

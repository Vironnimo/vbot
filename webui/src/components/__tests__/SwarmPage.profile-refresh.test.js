// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';
import {
  button,
  callsTo,
  createBridge,
  fill,
  overrideOperations,
  profile,
  render,
  settle,
  swarm,
  tick,
} from './SwarmPage.support.js';
import { t } from '../../lib/i18n.js';

const row = (id) => document.querySelector(`[data-profile-id="${id}"]`);

async function refreshProfiles(bridge, id = profile.id) {
  bridge.invalidate({ resource: 'profiles', ids: [id] });
  await vi.advanceTimersByTimeAsync(100);
}

async function startRun(operation, id, revision) {
  overrideOperations(operation, {
    'swarms.start': () => ({ swarm_id: swarm.id }),
  });
  fill('swarm-goal', 'Inspect the change');
  button(t('swarm.startButton')).click();
  await settle();
  expect(callsTo(operation, 'swarms.start')[0][1]).toMatchObject({
    profile_id: id,
    expected_profile_revision: revision,
  });
}

describe('Swarm profile refresh during navigation', () => {
  it.each(['updated', 'deleted'])(
    'resolves the profile again after it was %s while the catalog loaded',
    async (change) => {
      const { bridge, operation } = createBridge();
      await render(bridge);
      const catalog = Promise.withResolvers();
      const updated = { ...profile, revision: 2, name: 'Latest name' };
      overrideOperations(operation, {
        catalog: async (_args, fallback) => {
          await catalog.promise;
          return fallback();
        },
        'profiles.list': () => ({
          entries: change === 'updated' ? [updated] : [],
        }),
      });
      vi.useFakeTimers();
      row(profile.id).click();
      await settle();
      expect(callsTo(operation, 'catalog')).toHaveLength(1);
      await refreshProfiles(bridge);
      catalog.resolve();
      await settle();
      vi.useRealTimers();
      await vi.dynamicImportSettled();
      await settle();
      const name = document.getElementById('swarm-profile-name');
      if (change === 'deleted') {
        expect(name).toBeNull();
        expect(bridge.route).toBe('');
        expect(row(profile.id)).toBeNull();
        return;
      }
      expect(name.value).toBe(updated.name);
      button(t('swarm.newRun')).click();
      await settle();
      await startRun(operation, profile.id, 2);
    },
  );

  it('uses the autosaved revision for a Run started from a direct profile route', async () => {
    const { bridge, operation } = createBridge();
    const direct = { ...profile, id: 'prf-later', name: 'Other' };
    overrideOperations(operation, {
      'profiles.get': () => ({ profile: direct }),
    });
    await render(bridge);
    bridge.goTo(`/profiles/${direct.id}`);
    await settle();
    await vi.dynamicImportSettled();
    await settle();
    fill('swarm-directory', 'D:/changed');
    await tick();
    row(direct.id).dispatchEvent(
      new KeyboardEvent('keydown', {
        key: 'F10',
        shiftKey: true,
        bubbles: true,
        cancelable: true,
      }),
    );
    await tick();
    const start = [...document.querySelectorAll('[role="menuitem"]')].find(
      (item) => item.textContent.includes(t('swarm.sidebar.startRun')),
    );
    start.click();
    await settle();
    expect(document.getElementById('swarm-start-directory').value).toBe(
      'D:/changed',
    );
    await startRun(operation, direct.id, 2);
  });

  it.each(['profiles.get', 'catalog'])(
    'reads through an updated profile on a later page while %s is pending',
    async (waiting) => {
      const { bridge, operation } = createBridge();
      const direct = {
        ...profile,
        id: 'prf-later',
        name: 'Other',
        revision: 3,
      };
      const updated = { ...direct, revision: 4, name: 'Updated' };
      const pending = Promise.withResolvers();
      const firstPage = Promise.withResolvers();
      await render(bridge);
      overrideOperations(operation, {
        'profiles.get': async () => {
          if (waiting === 'profiles.get') await pending.promise;
          return { profile: direct };
        },
        'profiles.list': ({ cursor }) =>
          cursor ? { entries: [updated] } : firstPage.promise,
        catalog: async (_args, fallback) => {
          if (waiting === 'catalog') await pending.promise;
          return fallback();
        },
      });
      vi.useFakeTimers();
      await refreshProfiles(bridge, direct.id);
      bridge.goTo(`/profiles/${direct.id}`);
      await settle();
      firstPage.resolve({ entries: [profile], cursor: 'later' });
      await settle();
      expect(operation).toHaveBeenCalledWith('profiles.list', {
        limit: 100,
        cursor: 'later',
      });
      vi.useRealTimers();
      pending.resolve();
      await settle();
      await vi.dynamicImportSettled();
      await settle();
      expect(document.getElementById('swarm-profile-name').value).toBe(
        updated.name,
      );
      button(t('swarm.newRun')).click();
      await settle();
      await startRun(operation, updated.id, updated.revision);
    },
  );

  it.each(['direct read', 'reload'])(
    'drops a deleted profile outside the first page when the %s finishes first',
    async (first) => {
      const { bridge, operation } = createBridge();
      const direct = { ...profile, id: 'prf-later', name: 'Other' };
      const read = Promise.withResolvers();
      const reload = Promise.withResolvers();
      overrideOperations(operation, {
        'profiles.get': () => read.promise,
        'profiles.list': () => ({ entries: [profile], cursor: 'later' }),
      });
      await render(bridge);
      overrideOperations(operation, {
        'profiles.list': ({ cursor }) =>
          cursor ? { entries: [] } : reload.promise,
      });
      const firstPage = { entries: [profile], cursor: 'later' };
      vi.useFakeTimers();
      bridge.goTo(`/profiles/${direct.id}`);
      await refreshProfiles(bridge, direct.id);
      expect(callsTo(operation, 'profiles.get')).toHaveLength(1);
      expect(callsTo(operation, 'profiles.list')).toHaveLength(2);
      vi.useRealTimers();
      if (first === 'direct read') {
        read.resolve({ profile: direct });
        await settle();
        await vi.dynamicImportSettled();
        await settle();
        expect(row(direct.id).getAttribute('aria-current')).toBe('page');
        reload.resolve(firstPage);
      } else {
        reload.resolve(firstPage);
        await settle();
        read.resolve({ profile: direct });
      }
      await settle();
      expect(operation).toHaveBeenCalledWith('profiles.list', {
        limit: 100,
        cursor: 'later',
      });
      expect(row(direct.id)).toBeNull();
      if (bridge.route) {
        button(t('swarm.newRun')).click();
        await settle();
      }
      await startRun(operation, profile.id, profile.revision);
    },
  );

  it.each(['save', 'reload'])(
    'keeps a deleted profile absent when the %s finishes first',
    async (first) => {
      const { bridge, operation } = createBridge();
      await render(bridge);
      row(profile.id).click();
      await settle();
      await vi.dynamicImportSettled();
      await settle();
      const save = Promise.withResolvers();
      const reload = Promise.withResolvers();
      overrideOperations(operation, {
        'profiles.save': () => save.promise,
        'profiles.list': () => reload.promise,
      });
      vi.useFakeTimers();
      fill('swarm-profile-name', 'Last edit');
      await tick();
      const flush = bridge.autosave.flush();
      await refreshProfiles(bridge);
      expect(callsTo(operation, 'profiles.list')).toHaveLength(2);
      const saved = { profile: { ...profile, revision: 2, name: 'Last edit' } };
      if (first === 'save') {
        save.resolve(saved);
        await flush;
        reload.resolve({ entries: [] });
      } else {
        reload.resolve({ entries: [] });
        await settle();
        save.resolve(saved);
      }
      await expect(flush).resolves.toBe(true);
      await settle();
      expect(row(profile.id)).toBeNull();
      button(t('swarm.newRun')).click();
      await settle();
      expect(document.getElementById('swarm-start-directory').disabled).toBe(
        true,
      );
    },
  );
});

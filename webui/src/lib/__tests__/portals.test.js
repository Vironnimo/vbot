// @vitest-environment jsdom

import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync } from 'svelte';
import { closePortal as closeRpc, listPortals } from '../api.js';
import {
  closePortal,
  invalidatePortals,
  sessionPortals,
  watchPortals,
} from '../portals.svelte.js';
import { watchAsCard } from './portals.support.svelte.js';

vi.mock(
  'svelte',
  () => import('../../../node_modules/svelte/src/index-client.js'),
);
vi.mock('../api.js', () => ({ closePortal: vi.fn(), listPortals: vi.fn() }));

const address = ['builder@shop', 'session'];
const scope = {
  agent_id: 'builder',
  project_id: 'shop',
  session_id: 'session',
};
const running = { portals: [{ id: 'preview', listening: true }] };
const closed = { portals: [] };

function nextRead() {
  const pending = Promise.withResolvers();
  listPortals.mockReturnValueOnce(pending.promise);
  return pending;
}

const settle = (...reads) =>
  Promise.allSettled(reads.map((read) => read.promise));

describe('Session Portals', () => {
  const releases = [];

  function watch(subscribe = watchPortals) {
    const release = subscribe(...address);
    releases.push(release);
    return release;
  }

  afterEach(() => {
    for (const release of releases.splice(0)) release();
    invalidatePortals(null);
    vi.resetAllMocks();
  });

  it.each([
    ['a Session change', () => invalidatePortals(scope)],
    ['a replay gap', () => invalidatePortals(null)],
    ['closing the Portal', () => closePortal(...address, 'preview')],
  ])(
    'retires the first read of a released card on %s',
    async (_, invalidate) => {
      const old = nextRead();
      const release = watch();
      release();
      await invalidate();
      old.resolve(running);
      await settle(old);
      expect(sessionPortals(...address)).toBeNull();

      const fresh = nextRead();
      watch();
      expect(listPortals).toHaveBeenCalledTimes(2);
      fresh.resolve(closed);
      await settle(fresh);
      expect(sessionPortals(...address).portals).toEqual({});
    },
  );

  it('keeps the replacement read shared through late success, failure and cleanup', async () => {
    const old = nextRead();
    const failing = nextRead();
    const fresh = nextRead();
    watch();
    invalidatePortals(scope);
    invalidatePortals(null);
    old.resolve(running);
    failing.reject(new Error('offline'));
    await settle(old, failing);
    expect(sessionPortals(...address)).toBeNull();

    watch();
    expect(listPortals).toHaveBeenCalledTimes(3);
    fresh.resolve(running);
    await settle(fresh);
    expect(sessionPortals(...address).portals.preview.listening).toBe(true);

    const refresh = nextRead();
    await closePortal(...address, 'preview');
    expect(closeRpc).toHaveBeenCalledWith('preview');
    expect(listPortals).toHaveBeenCalledTimes(4);
    expect(sessionPortals(...address).portals).toEqual({});
    refresh.resolve(closed);
    await settle(refresh);
  });

  it('retries a failed refresh on remount even with a cached result', async () => {
    const first = nextRead();
    const release = watch();
    first.resolve(running);
    await settle(first);

    const refresh = nextRead();
    invalidatePortals(scope);
    release();
    refresh.reject(new Error('offline'));
    await settle(refresh);
    expect(sessionPortals(...address)).toMatchObject({
      loaded: true,
      error: 'offline',
      portals: { preview: { listening: true } },
    });

    const retry = nextRead();
    watch(watchAsCard);
    flushSync();
    expect(listPortals).toHaveBeenCalledTimes(3);
    retry.resolve(closed);
    await settle(retry);
    flushSync();
    expect(sessionPortals(...address).portals).toEqual({});
    expect(listPortals).toHaveBeenCalledTimes(3);
  });

  it('keeps an error visible until the next refresh', async () => {
    const first = nextRead();
    const retry = nextRead();
    watch(watchAsCard);
    flushSync();
    expect(listPortals).toHaveBeenCalledTimes(1);
    first.reject(new Error('offline'));
    await settle(first);
    flushSync();
    expect(sessionPortals(...address)).toMatchObject({
      loaded: false,
      error: 'offline',
    });
    expect(listPortals).toHaveBeenCalledTimes(1);
    invalidatePortals(scope);
    retry.resolve(closed);
    await settle(retry);
    expect(sessionPortals(...address)).toMatchObject({
      loaded: true,
      error: '',
    });
  });
});
